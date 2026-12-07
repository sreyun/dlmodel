"""Offline bundles: export from the mirror, verify, import into a registry / onto disk."""

import asyncio
import io
import json
import tarfile
from pathlib import Path

import respx
from fake_registry import FakeRegistry, digest_of
from fastapi.testclient import TestClient

from app.sync import refs

TOKEN = "test-admin-token-123456"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
COMMIT = "c" * 40
FILE_URL = "https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX = "application/vnd.oci.image.index.v1+json"


def _app(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    from app.main import create_app

    return create_app()


def _wait(client, job_id):
    for _ in range(400):
        jobs = client.get("/api/bundles", headers=AUTH).json()["jobs"]
        job = next(j for j in jobs if j["id"] == job_id)
        if job["status"] not in ("queued", "running"):
            return job
        asyncio.run(asyncio.sleep(0.03))
    raise AssertionError(job)


def _seed_mirror(reg: FakeRegistry, ns: str = "ns") -> dict:
    """One artifact of every kind, laid out like docker-registry-mirrors does."""
    # Multi-arch image.
    repo = f"{ns}/docker.io/library/nginx"
    children = []
    for arch in ("amd64", "arm64"):
        cfg = reg.add_blob(repo, json.dumps({"architecture": arch}).encode())
        layer_data = f"layer-{arch}".encode() * 20
        layer = reg.add_blob(repo, layer_data)
        body = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": DOCKER_MANIFEST,
                "config": {
                    "mediaType": "x",
                    "digest": cfg,
                    "size": len(f'{{"architecture": "{arch}"}}'),
                },
                "layers": [{"mediaType": "y", "digest": layer, "size": len(layer_data)}],
            }
        ).encode()
        digest = reg.add_manifest(repo, digest_of(body), body, DOCKER_MANIFEST)
        children.append(
            {
                "mediaType": DOCKER_MANIFEST,
                "digest": digest,
                "size": len(body),
                "platform": {"os": "linux", "architecture": arch},
            }
        )
    index = json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": children}).encode()
    reg.add_manifest(repo, "1.27", index, INDEX)
    # HF snapshot.
    hf_repo = f"{ns}/models/huggingface.co/org/tiny"
    files = {"config.json": b'{"model_type":"tiny"}', "sub/w.safetensors": b"\x01" * 3000}
    layers = []
    for path, data in files.items():
        layers.append(
            {
                "mediaType": "application/octet-stream",
                "digest": reg.add_blob(hf_repo, data),
                "size": len(data),
                "annotations": {"org.opencontainers.image.title": path},
            }
        )
    reg.add_blob(hf_repo, refs.EMPTY_CONFIG_BYTES)
    hf = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.HF_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": layers,
        "annotations": {
            "org.opencontainers.image.source": "https://huggingface.co/org/tiny",
            "org.opencontainers.image.revision": COMMIT,
        },
    }
    reg.add_manifest(hf_repo, "main", json.dumps(hf).encode(), hf["mediaType"])
    # Release file.
    _, file_repo, file_tag, _ = refs.file(FILE_URL)
    data = b"\x7fELF" + b"\0" * 500
    reg.add_blob(f"{ns}/{file_repo}", refs.EMPTY_CONFIG_BYTES)
    file_doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.FILE_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": [
            {
                "mediaType": "application/octet-stream",
                "digest": reg.add_blob(f"{ns}/{file_repo}", data),
                "size": len(data),
                "annotations": {"org.opencontainers.image.title": "jq-linux-amd64"},
            }
        ],
        "annotations": {"org.opencontainers.image.source": FILE_URL},
    }
    reg.add_manifest(
        f"{ns}/{file_repo}", file_tag, json.dumps(file_doc).encode(), file_doc["mediaType"]
    )
    # Ollama model.
    o_repo = f"{ns}/registry.ollama.ai/library/smollm"
    o_cfg = reg.add_blob(o_repo, b'{"model_format":"gguf"}')
    o_layer = reg.add_blob(o_repo, b"GGUF" + b"\2" * 800)
    o_doc = {
        "schemaVersion": 2,
        "mediaType": DOCKER_MANIFEST,
        "config": {"mediaType": "c", "digest": o_cfg, "size": 23},
        "layers": [
            {"mediaType": "application/vnd.ollama.image.model", "digest": o_layer, "size": 804}
        ],
    }
    reg.add_manifest(o_repo, "135m", json.dumps(o_doc).encode(), DOCKER_MANIFEST)
    return {"files": files, "file_data": data}


ITEMS = [
    {"kind": "image", "ref": "nginx:1.27"},
    {"kind": "hf", "ref": "org/tiny"},
    {"kind": "file", "ref": FILE_URL},
    {"kind": "ollama", "ref": "smollm:135m"},
]


class FakeDocker:
    loaded: list[bytes] = []

    def __init__(self, **_kw):
        pass

    async def info(self):
        return {"Architecture": "aarch64"}

    async def load_image(self, chunks):
        FakeDocker.loaded.append(b"".join([c async for c in chunks]))

    async def aclose(self):
        return None


def test_export_then_import_every_kind(monkeypatch, tmp_path):
    from app.downloaders import image as image_dl

    mirror = FakeRegistry("mirror.test")
    seeded = _seed_mirror(mirror)
    harbor = FakeRegistry("harbor.test")
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="mirror.test/ns")

    async def fake_docker():
        return FakeDocker()

    monkeypatch.setattr(image_dl, "docker_client_or_hint", fake_docker)
    FakeDocker.loaded = []
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        harbor.mount(router)
        with TestClient(app) as client:
            resp = client.post(
                "/api/bundles/export", headers=AUTH, json={"items": ITEMS, "name": "kit.tar"}
            )
            assert resp.status_code == 202, resp.text
            job = _wait(client, resp.json()["id"])
            assert job["status"] == "succeeded", job["message"]
            assert [d["ref"] for d in job["detail"]] == [
                refs.target(i["kind"], i["ref"]).ref for i in ITEMS
            ]

            path = tmp_path / "models" / "bundles" / "kit.tar"
            with tarfile.open(path) as tar:
                names = tar.getnames()
                index = json.loads(tar.extractfile("index.json").read())
            assert "oci-layout" in names and "dlmodel-bundle.json" in names
            ref_names = [
                m["annotations"]["org.opencontainers.image.ref.name"] for m in index["manifests"]
            ]
            assert "docker.io/library/nginx:1.27" in ref_names

            listing = client.get("/api/bundles", headers=AUTH).json()
            assert listing["files"][0]["name"] == "kit.tar"
            info = client.get("/api/bundles/files/kit.tar", headers=AUTH).json()
            assert len(info["items"]) == 4 and info["source"] == "mirror.test/ns"

            # Air-gapped side: into the local Harbor and onto disk.
            monkeypatch.setenv("SWR_MIRROR", "harbor.test/mirror")
            monkeypatch.setenv("SWR_MIRROR_USERNAME", "pusher")
            monkeypatch.setenv("SWR_MIRROR_PASSWORD", "pw")
            resp = client.post(
                "/api/bundles/import",
                headers=AUTH,
                json={"file": "kit.tar", "to": ["registry", "local"]},
            )
            assert resp.status_code == 202, resp.text
            job = _wait(client, resp.json()["id"])
    assert job["status"] == "succeeded", job["detail"]
    assert len(job["detail"]) == 8 and all(d["ok"] for d in job["detail"])

    # Registry: every kind, plus the HF commit tag.
    assert ("mirror/docker.io/library/nginx", "1.27") in harbor.manifests
    assert ("mirror/models/huggingface.co/org/tiny", "main") in harbor.manifests
    assert ("mirror/models/huggingface.co/org/tiny", COMMIT) in harbor.manifests
    assert ("mirror/registry.ollama.ai/library/smollm", "135m") in harbor.manifests

    models = tmp_path / "models"
    hf_dir = models / "hf" / "org" / "tiny"
    for rel, data in seeded["files"].items():
        assert (hf_dir / rel).read_bytes() == data
    jq = models / "files" / "github.com" / "jqlang" / "jq" / "jq-1.7.1" / "jq-linux-amd64"
    assert jq.read_bytes() == seeded["file_data"]
    ollama = models / "ollama" / "models"
    assert (ollama / "manifests" / "registry.ollama.ai" / "library" / "smollm" / "135m").is_file()
    assert len(list((ollama / "blobs").glob("sha256-*"))) == 2

    # docker load got a docker-archive of the host's platform (arm64), tagged nginx:1.27.
    with tarfile.open(fileobj=io.BytesIO(FakeDocker.loaded[0])) as tar:
        manifest = json.loads(tar.extractfile("manifest.json").read())
        config = json.loads(tar.extractfile(manifest[0]["Config"]).read())
    assert manifest[0]["RepoTags"] == ["nginx:1.27"]
    assert config == {"architecture": "arm64"}


def test_corrupted_bundle_is_refused(monkeypatch, tmp_path):
    mirror = FakeRegistry("mirror.test")
    seeded = _seed_mirror(mirror)
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="mirror.test/ns")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        with TestClient(app) as client:
            job = _wait(
                client,
                client.post(
                    "/api/bundles/export",
                    headers=AUTH,
                    json={"items": [{"kind": "file", "ref": FILE_URL}], "name": "f.tar"},
                ).json()["id"],
            )
            assert job["status"] == "succeeded", job["message"]
            path = tmp_path / "models" / "bundles" / "f.tar"
            raw = bytearray(path.read_bytes())
            at = raw.find(seeded["file_data"])
            raw[at + 10] ^= 0xFF  # flip one byte of the file inside the bundle
            path.write_bytes(bytes(raw))
            job = _wait(
                client,
                client.post(
                    "/api/bundles/import", headers=AUTH, json={"file": "f.tar", "to": ["local"]}
                ).json()["id"],
            )
    assert job["status"] == "failed"
    assert "校验失败" in job["detail"][0]["message"]
    target = tmp_path / "models" / "files" / "github.com" / "jqlang" / "jq" / "jq-1.7.1"
    assert not any(target.glob("*")) if target.exists() else True


def test_export_reports_what_the_mirror_lacks(monkeypatch, tmp_path):
    mirror = FakeRegistry("mirror.test")
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="mirror.test/ns")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        with TestClient(app) as client:
            job = _wait(
                client,
                client.post(
                    "/api/bundles/export",
                    headers=AUTH,
                    json={
                        "items": [{"kind": "image", "ref": "busybox:1.36"}],
                        "sync_missing": False,
                    },
                ).json()["id"],
            )
    assert (
        job["status"] == "failed"
        and "镜像仓库中没有：docker.io/library/busybox:1.36" in job["message"]
    )
    assert not list((tmp_path / "models" / "bundles").glob("*"))


def test_names_links_and_uploads_are_guarded(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="off")
    with TestClient(app) as client:
        assert client.get("/api/bundles/files/..%2Fx.tar", headers=AUTH).status_code in (400, 404)
        assert client.get("/api/bundles/files/bad name.tar", headers=AUTH).status_code == 400
        assert (
            client.post(
                "/api/bundles/upload?name=x.tar", headers=AUTH, content=b"not a tar"
            ).status_code
            == 400
        )
        assert not (tmp_path / "models" / "bundles" / "x.tar").exists()

        # A real (tiny) bundle uploads, links and downloads.
        bundle = _tiny_bundle()
        up = client.post("/api/bundles/upload?name=t.tar", headers=AUTH, content=bundle)
        assert up.status_code == 201, up.text
        assert (
            client.post("/api/bundles/upload?name=t.tar", headers=AUTH, content=bundle).status_code
            == 409
        )
        url = client.post("/api/bundles/files/t.tar/link", headers=AUTH).json()["url"]
        got = client.get(url)
        assert got.status_code == 200 and got.content == bundle
        assert client.get(url.replace("sig=", "sig=0")).status_code == 403
        assert client.get("/api/bundles/download/t.tar?exp=1&sig=x").status_code == 403
        assert client.delete("/api/bundles/files/t.tar", headers=AUTH).status_code == 200
        assert client.get("/api/bundles", headers=AUTH).json()["files"] == []


def test_demo_mode_refuses_bundle_writes(monkeypatch, tmp_path):
    app = _app(
        monkeypatch, tmp_path, DEMO_MODE="1", ADMIN_USERNAME="demo", ADMIN_PASSWORD="demo-pass-123"
    )
    with TestClient(app) as client:
        resp = client.post("/api/bundles/export", headers=AUTH, json={"items": ITEMS[:1]})
    assert resp.status_code == 403


def _tiny_bundle() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in {
            "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
            "index.json": json.dumps({"schemaVersion": 2, "manifests": []}).encode(),
            "dlmodel-bundle.json": json.dumps(
                {"format": "dlmodel-bundle/v1", "items": []}
            ).encode(),
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_bundle_writer_handles_paths_and_sizes():
    from app.offline import bundle as bdl

    assert bdl.blob_name("sha256:" + "a" * 64) == "blobs/sha256/" + "a" * 64
    for bad in ("sha256:../../etc", "md5:abc"):
        try:
            bdl.blob_name(bad)
        except bdl.BundleError:
            continue
        raise AssertionError(bad)
    assert Path(bdl.check_name("ok-1.2_x.tar")).suffix == ".tar"
