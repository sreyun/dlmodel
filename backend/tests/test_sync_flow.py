"""Cross-region flows: sync node jobs, scheme A/B backends, edge relay for every kind."""

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest
import respx
from fake_registry import FakeRegistry, digest_of
from fastapi.testclient import TestClient

from app.sync import backends, jobs, refs, swr_api

TOKEN = "test-admin-token-123456"
SYNC_TOKEN = "edge-sync-token-abcdef0123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _app(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setattr(jobs, "_RELAY_POLL_SEC", 0.05)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    from app.main import create_app

    return create_app()


def _wait(client, path, done, tries=200):
    for _ in range(tries):
        data = client.get(path, headers=AUTH).json()
        if done(data):
            return data
        asyncio.run(asyncio.sleep(0.03))
    raise AssertionError(f"timeout waiting on {path}: {data}")


# ---------------------------------------------------------------- sync node ----


def test_sync_node_runs_jobs_and_accepts_narrow_token(monkeypatch, tmp_path):
    src = FakeRegistry("ghcr.io")
    dst = FakeRegistry("mirror.test")
    top = src.add_image("acme/tool", "1.0", [b"layer" * 100])
    app = _app(
        monkeypatch,
        tmp_path,
        ROLE="sync",
        SYNC_REGISTRY="mirror.test/ns",
        SYNC_REGISTRY_USERNAME="pusher",
        SYNC_REGISTRY_PASSWORD="secret",
        SYNC_API_TOKEN=SYNC_TOKEN,
    )
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        src.mount(router)
        dst.mount(router)
        with TestClient(app) as client:
            caps = client.get("/api/sync/capabilities", headers=AUTH).json()
            assert caps["role"] == "sync" and caps["ready"] is True
            narrow = {"Authorization": f"Bearer {SYNC_TOKEN}"}
            r = client.post(
                "/api/sync/jobs",
                headers=narrow,
                json={"kind": "image", "ref": "ghcr.io/acme/tool:1.0"},
            )
            assert r.status_code == 202, r.text
            job = _wait(
                client,
                f"/api/sync/jobs/{r.json()['id']}",
                lambda j: j["status"] not in ("queued", "running"),
            )
            assert job["status"] == "succeeded", job["message"]
            assert job["target"] == "mirror.test/ns/ghcr.io/acme/tool:1.0"
            body, _ = dst.manifests[("ns/ghcr.io/acme/tool", "1.0")]
            assert digest_of(body) == top
            # The narrow token works on /api/sync only, nothing else.
            assert client.get("/api/downloads", headers=narrow).status_code == 401
            dup = client.post(
                "/api/sync/jobs",
                headers=narrow,
                json={"kind": "image", "ref": "ghcr.io/acme/tool:1.0"},
            )
            assert dup.status_code == 202  # a new job (the previous one finished)


# ----------------------------------------------------------- scheme A (GitHub) ----


@pytest.mark.asyncio
async def test_github_issue_backend_titles_labels_and_status():
    gh = backends.GitHubBackend("sreyun/docker-registry-mirrors", "ghp_x")
    target = refs.target("hf", "Qwen/Qwen3-0.6B")
    with respx.mock() as router:
        created = router.post(
            "https://api.github.com/repos/sreyun/docker-registry-mirrors/issues"
        ).mock(
            return_value=httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": "https://github.com/x/issues/42",
                    "labels": [{"name": "sync model"}],
                },
            )
        )
        submitted = await gh.submit(target)
        sent = json.loads(created.calls[0].request.content)
        assert sent == {"title": "huggingface.co/Qwen/Qwen3-0.6B", "labels": ["sync model"]}
        assert submitted.remote_id == "issue:42"
        issue = router.get("https://api.github.com/repos/sreyun/docker-registry-mirrors/issues/42")
        issue.mock(
            return_value=httpx.Response(
                200, json={"state": "open", "labels": [{"name": "sync model"}]}
            )
        )
        assert (await gh.status("issue:42", target)).state == "running"
        issue.mock(
            return_value=httpx.Response(
                200, json={"state": "closed", "labels": [{"name": "sync model succeeded"}]}
            )
        )
        assert (await gh.status("issue:42", target)).state == "succeeded"
        issue.mock(
            return_value=httpx.Response(
                200, json={"state": "closed", "labels": [{"name": "sync model failure"}]}
            )
        )
        router.get(
            "https://api.github.com/repos/sreyun/docker-registry-mirrors/issues/42/comments"
        ).mock(return_value=httpx.Response(200, json=[{"body": "❌ 受限（gated）模型无法同步"}]))
        failed = await gh.status("issue:42", target)
        assert failed.state == "failed" and "gated" in failed.message


@pytest.mark.asyncio
async def test_github_backend_rejects_tokens_whose_labels_are_dropped():
    gh = backends.GitHubBackend("sreyun/docker-registry-mirrors", "ghp_outsider")
    with respx.mock() as router:
        router.post("https://api.github.com/repos/sreyun/docker-registry-mirrors/issues").mock(
            return_value=httpx.Response(201, json={"number": 7, "labels": []})
        )
        with pytest.raises(backends.BackendError, match="协作者"):
            await gh.submit(refs.target("image", "nginx:1.27"))


@pytest.mark.asyncio
async def test_github_dispatch_backend_uses_workflow_inputs():
    gh = backends.GitHubBackend("o/r", "ghp_x", mode="dispatch")
    target = refs.target(
        "file", "https://github.com/jqlang/jq/releases/download/jq-1.8.2/jq-linux-amd64"
    )
    with respx.mock() as router:
        dispatch = router.post(
            "https://api.github.com/repos/o/r/actions/workflows/file-sync.yml/dispatches"
        ).mock(return_value=httpx.Response(204))
        submitted = await gh.submit(target)
        assert json.loads(dispatch.calls[0].request.content)["inputs"] == {"urls": target.ref}
        router.get("https://api.github.com/repos/o/r/actions/workflows/file-sync.yml/runs").mock(
            return_value=httpx.Response(
                200, json={"workflow_runs": [{"status": "completed", "conclusion": "success"}]}
            )
        )
        assert (await gh.status(submitted.remote_id, target)).state == "succeeded"


def test_backend_configuration_errors_are_explicit():
    with pytest.raises(backends.BackendError, match="TOKEN"):
        backends.GitHubBackend("o/r", None)
    with pytest.raises(backends.BackendError, match="SYNC_NODE_URL"):
        backends.NodeBackend("", "t")


def test_unreachable_sync_node_is_a_readable_502(monkeypatch, tmp_path):
    app = _app(
        monkeypatch,
        tmp_path,
        SWR_MIRROR="off",
        SYNC_BACKEND="node",
        SYNC_NODE_URL="https://sync.unreachable.test",
        SYNC_NODE_TOKEN=SYNC_TOKEN,
    )
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        router.route(host="sync.unreachable.test").mock(
            side_effect=httpx.ConnectError("getaddrinfo failed")
        )
        with TestClient(app) as client:
            resp = client.post(
                "/api/sync/jobs", headers=AUTH, json={"kind": "image", "ref": "busybox:1.36"}
            )
    assert resp.status_code == 502
    assert "无法连接 https://sync.unreachable.test" in resp.json()["detail"]


# --------------------------------------------------------------- edge relay ----


class FakeDocker:
    pulled: list = []
    tagged: list = []

    def __init__(self, **_kw):
        pass

    async def info(self):
        return {}

    async def pull_image(self, image):
        FakeDocker.pulled.append(image)
        yield {"id": "l1", "status": "Downloading", "progressDetail": {"current": 50, "total": 100}}
        yield {"id": "l1", "status": "Pull complete"}

    async def tag_image(self, source, repo, tag):
        FakeDocker.tagged.append((source, repo, tag))

    async def aclose(self):
        return None


def test_edge_image_relays_through_node_then_pulls_and_retags(monkeypatch, tmp_path):
    from app.downloaders import image as image_dl

    FakeDocker.pulled, FakeDocker.tagged = [], []
    monkeypatch.setattr(image_dl, "DockerClient", FakeDocker)
    mirror = FakeRegistry("mirror.test")
    app = _app(
        monkeypatch,
        tmp_path,
        SWR_MIRROR="mirror.test/ns",
        SYNC_BACKEND="node",
        SYNC_NODE_URL="https://sync.test",
        SYNC_NODE_TOKEN=SYNC_TOKEN,
    )
    polls = {"n": 0}

    def node_status(request):
        polls["n"] += 1
        if polls["n"] >= 2:  # the node finished: the image appears in the mirror
            mirror.add_image("ns/docker.io/library/nginx", "1.27", [b"nginx-layer"])
            return httpx.Response(200, json={"status": "succeeded", "message": "同步完成"})
        return httpx.Response(
            200,
            json={"status": "running", "message": "复制中", "progress_bytes": 5, "total_bytes": 10},
        )

    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        submit = router.post("https://sync.test/api/sync/jobs").mock(
            return_value=httpx.Response(202, json={"id": "remote-1"})
        )
        router.get("https://sync.test/api/sync/jobs/remote-1").mock(side_effect=node_status)
        with TestClient(app) as client:
            r = client.post(
                "/api/downloads", headers=AUTH, json={"name": "nginx:1.27", "target": "image"}
            )
            assert r.status_code in (200, 201, 202), r.text
            task_id = r.json()["id"]
            task = _wait(
                client,
                f"/api/downloads/{task_id}",
                lambda t: t["status"] in ("completed", "failed"),
            )
            assert task["status"] == "completed", task["message"]
            assert task["name"] == "docker.io/library/nginx:1.27"
            assert json.loads(submit.calls[0].request.content) == {
                "kind": "image",
                "ref": "docker.io/library/nginx:1.27",
            }
            sync_jobs = client.get("/api/sync/jobs", headers=AUTH).json()
            assert sync_jobs[0]["status"] == "succeeded" and sync_jobs[0]["backend"] == "node"
    assert FakeDocker.pulled == ["mirror.test/ns/docker.io/library/nginx:1.27"]
    assert FakeDocker.tagged == [("mirror.test/ns/docker.io/library/nginx:1.27", "nginx", "1.27")]


def test_edge_file_from_mirror_is_verified_and_saved(monkeypatch, tmp_path):
    url = "https://github.com/jqlang/jq/releases/download/jq-1.8.2/jq-linux-amd64"
    payload = b"\x7fELF" + b"q" * 4000
    mirror = FakeRegistry("mirror.test")
    repo = "ns/files/github.com/jqlang/jq"
    digest = mirror.add_blob(repo, payload)
    doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.FILE_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": [
            {
                "mediaType": "application/octet-stream",
                "digest": digest,
                "size": len(payload),
                "annotations": {"org.opencontainers.image.title": "jq-linux-amd64"},
            }
        ],
        "annotations": {"org.opencontainers.image.source": url},
    }
    mirror.add_manifest(repo, "jq-1.8.2__jq-linux-amd64", json.dumps(doc).encode())
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="mirror.test/ns")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        origin = router.get(url).mock(return_value=httpx.Response(500))
        with TestClient(app) as client:
            r = client.post("/api/downloads", headers=AUTH, json={"name": url, "target": "file"})
            task = _wait(
                client,
                f"/api/downloads/{r.json()['id']}",
                lambda t: t["status"] in ("completed", "failed"),
            )
            assert task["status"] == "completed", task["message"]
            saved = (
                tmp_path
                / "models"
                / "files"
                / "github.com"
                / "jqlang"
                / "jq"
                / "jq-1.8.2__jq-linux-amd64"
                / "jq-linux-amd64"
            )
            assert saved.read_bytes() == payload
            assert not origin.called  # the mirror was enough


def test_edge_file_falls_back_to_github_when_not_synced(monkeypatch, tmp_path):
    url = "https://github.com/derailed/k9s/releases/download/v0.32.5/k9s_Linux_amd64.tar.gz"
    mirror = FakeRegistry("mirror.test")
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="mirror.test/ns")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        mirror.mount(router)
        router.get(url).mock(return_value=httpx.Response(200, content=b"tarball"))
        with TestClient(app) as client:
            r = client.post("/api/downloads", headers=AUTH, json={"name": url, "target": "file"})
            task = _wait(
                client,
                f"/api/downloads/{r.json()['id']}",
                lambda t: t["status"] in ("completed", "failed"),
            )
            assert task["status"] == "completed", task["message"]
            saved = tmp_path / "models" / "files" / "github.com" / "derailed" / "k9s"
            assert (
                saved / "v0.32.5__k9s_Linux_amd64.tar.gz" / "k9s_Linux_amd64.tar.gz"
            ).read_bytes() == (b"tarball")


def test_new_download_types_are_validated(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        bad = [
            {"name": "ollama.com/library/qwen3:0.6b", "target": "image"},  # Ollama model
            {"name": "https://example.com/x.tar.gz", "target": "file"},
            {"name": "nginx", "target": "image", "source": "modelscope"},
            {"name": "Qwen/Qwen3-0.6B", "target": "vllm", "source": "origin"},
        ]
        for body in bad:
            assert client.post("/api/downloads", headers=AUTH, json=body).status_code == 400, body


# ------------------------------------------------------------------ SWR helpers ----


def test_swr_login_from_aksk_matches_swr_login_sh():
    user, password = swr_api.login_from_aksk("swr.cn-east-3.myhuaweicloud.com", "AKID", "SECRET")
    assert user == "cn-east-3@AKID"
    assert password == hmac.new(b"SECRET", b"AKID", hashlib.sha256).hexdigest()
    with pytest.raises(ValueError):
        swr_api.login_from_aksk("ghcr.io", "a", "b")


def test_swr_signature_shape():
    headers = {
        "Content-Type": "application/json",
        "Host": "swr-api.cn-east-3.myhuaweicloud.com",
        "X-Sdk-Date": "20261207T000000Z",
    }
    auth = swr_api._sign(
        "PATCH",
        "https://swr-api.cn-east-3.myhuaweicloud.com/v2/manage/namespaces/ns/repos/a%24b",
        headers,
        b'{"is_public": true}',
        "AK",
        "SK",
    )
    assert auth.startswith(
        "SDK-HMAC-SHA256 Access=AK, SignedHeaders=content-type;host;x-sdk-date, Signature="
    )
    assert len(auth.rsplit("=", 1)[1]) == 64
