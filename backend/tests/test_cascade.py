"""DMZ cascade gateway: ROLE=sync with an upstream mirror in front of an intranet Harbor."""

import asyncio
import json

import httpx
import pytest
import respx
from fake_registry import FakeRegistry, digest_of
from fastapi.testclient import TestClient

from app.sync import jobs, refs
from app.sync.registry import Registry

TOKEN = "test-admin-token-123456"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GATEWAY = {
    "ROLE": "sync",
    "SYNC_REGISTRY": "harbor.test/mirror",
    "SYNC_REGISTRY_USERNAME": "pusher",
    "SYNC_REGISTRY_PASSWORD": "secret",
    "SYNC_UPSTREAM_MIRROR": "swr.test/sreyun",
}


def _app(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setattr(jobs, "_RELAY_POLL_SEC", 0.05)
    for key, value in {**GATEWAY, **env}.items():
        monkeypatch.setenv(key, value)
    from app.main import create_app

    return create_app()


def _submit_and_wait(client, kind, ref):
    resp = client.post("/api/sync/jobs", headers=AUTH, json={"kind": kind, "ref": ref})
    assert resp.status_code == 202, resp.text
    path = f"/api/sync/jobs/{resp.json()['id']}"
    for _ in range(300):
        job = client.get(path, headers=AUTH).json()
        if job["status"] not in ("queued", "running"):
            return job
        asyncio.run(asyncio.sleep(0.03))
    raise AssertionError(f"job did not finish: {job}")


def _hf_manifest(registry: FakeRegistry, repo: str, commit: str) -> bytes:
    data = b'{"model_type": "tiny"}'
    doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.HF_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": [
            {
                "mediaType": "application/octet-stream",
                "digest": registry.add_blob(repo, data),
                "size": len(data),
                "annotations": {"org.opencontainers.image.title": "config.json"},
            }
        ],
        "annotations": {
            "org.opencontainers.image.source": "https://huggingface.co/org/tiny",
            "org.opencontainers.image.revision": commit,
        },
    }
    registry.add_blob(repo, refs.EMPTY_CONFIG_BYTES)
    return json.dumps(doc).encode()


def test_gateway_copies_every_kind_from_the_upstream_mirror(monkeypatch, tmp_path):
    upstream = FakeRegistry("swr.test")
    harbor = FakeRegistry("harbor.test")
    image = upstream.add_image("sreyun/docker.io/library/nginx", "1.27", [b"nginx" * 50])
    hf_repo = "sreyun/models/huggingface.co/org/tiny"
    commit = "c" * 40
    upstream.add_manifest(hf_repo, "main", _hf_manifest(upstream, hf_repo, commit))
    app = _app(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        upstream.mount(router)
        harbor.mount(router)
        with TestClient(app) as client:
            caps = client.get("/api/sync/capabilities", headers=AUTH).json()
            assert caps["upstream"] == "swr.test/sreyun"
            assert caps["cascade"] == ["目标仓库", "上游镜像 swr.test/sreyun", "源站"]

            job = _submit_and_wait(client, "image", "nginx:1.27")
            assert job["status"] == "succeeded", job["message"]
            assert "已从上游镜像 swr.test/sreyun 复制" in job["message"]
            body, _ = harbor.manifests[("mirror/docker.io/library/nginx", "1.27")]
            assert digest_of(body) == image

            job = _submit_and_wait(client, "hf", "org/tiny")
            assert job["status"] == "succeeded", job["message"]
            assert ("mirror/models/huggingface.co/org/tiny", "main") in harbor.manifests
            assert ("mirror/models/huggingface.co/org/tiny", commit) in harbor.manifests

            again = _submit_and_wait(client, "image", "nginx:1.27")
            assert again["status"] == "succeeded" and "无需复制" in again["message"]


def test_gateway_asks_the_upstream_to_sync_then_copies(monkeypatch, tmp_path):
    upstream = FakeRegistry("swr.test")
    harbor = FakeRegistry("harbor.test")
    polls = {"n": 0}

    def node_status(request):
        polls["n"] += 1
        if polls["n"] == 2:  # the overseas node finishes: the image lands in SWR
            upstream.add_image("sreyun/ghcr.io/acme/tool", "2.0", [b"tool" * 64])
        state = "succeeded" if polls["n"] >= 2 else "running"
        return httpx.Response(200, json={"id": "j1", "status": state, "message": state})

    app = _app(
        monkeypatch,
        tmp_path,
        SYNC_BACKEND="node",
        SYNC_NODE_URL="https://overseas.test",
        SYNC_NODE_TOKEN="overseas-token-1234567",
        SYNC_ORIGIN="0",
    )
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        upstream.mount(router)
        harbor.mount(router)
        submit = router.post("https://overseas.test/api/sync/jobs").mock(
            return_value=httpx.Response(202, json={"id": "j1", "status": "queued"})
        )
        router.get("https://overseas.test/api/sync/jobs/j1").mock(side_effect=node_status)
        with TestClient(app) as client:
            caps = client.get("/api/sync/capabilities", headers=AUTH).json()
            assert caps["cascade"] == ["目标仓库", "上游镜像 swr.test/sreyun", "上游同步节点"]
            job = _submit_and_wait(client, "image", "ghcr.io/acme/tool:2.0")
    assert job["status"] == "succeeded", job["message"]
    assert json.loads(submit.calls[0].request.content) == {
        "kind": "image",
        "ref": "ghcr.io/acme/tool:2.0",
    }
    assert job["remote_url"] == "https://overseas.test/#/sync"
    assert ("mirror/ghcr.io/acme/tool", "2.0") in harbor.manifests


def test_gateway_without_sources_explains_each_step(monkeypatch, tmp_path):
    upstream = FakeRegistry("swr.test")
    harbor = FakeRegistry("harbor.test")
    harbor.add_image("mirror/docker.io/library/redis", "7", [b"redis"])
    app = _app(monkeypatch, tmp_path, SYNC_ORIGIN="0")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        upstream.mount(router)
        harbor.mount(router)
        with TestClient(app) as client:
            missing = _submit_and_wait(client, "image", "busybox:1.36")
            present = _submit_and_wait(client, "image", "redis:7")
    assert missing["status"] == "failed"
    assert "上游镜像 swr.test/sreyun 暂无" in missing["message"]
    assert "SYNC_ORIGIN=0" in missing["message"]
    assert present["status"] == "succeeded" and "目标仓库已有" in present["message"]


def test_classic_sync_node_is_unchanged_without_an_upstream(monkeypatch, tmp_path):
    monkeypatch.setenv("SYNC_UPSTREAM_MIRROR", "harbor.test/mirror")  # = destination: ignored
    for key, value in GATEWAY.items():
        if key != "SYNC_UPSTREAM_MIRROR":
            monkeypatch.setenv(key, value)
    assert jobs.upstream_spec() is None


async def test_anonymous_pull_refusal_means_not_found():
    """SWR answers 401 on the token endpoint for repositories that do not exist."""
    with respx.mock() as router:
        router.get("https://swr.test/v2/ns/missing/manifests/1").mock(
            return_value=httpx.Response(
                401, headers={"www-authenticate": 'Bearer realm="https://swr.test/token"'}
            )
        )
        router.get(url__startswith="https://swr.test/token").mock(return_value=httpx.Response(401))
        async with Registry("swr.test") as registry:
            assert await registry.get_manifest("ns/missing", "1") is None
        async with Registry("swr.test", username="u", password="p") as registry:
            with pytest.raises(Exception, match="拒绝访问"):
                await registry.get_manifest("ns/missing", "1")


def test_unreachable_destination_is_named(monkeypatch, tmp_path):
    upstream = FakeRegistry("swr.test")
    upstream.add_image("sreyun/docker.io/library/nginx", "1.27", [b"nginx"])
    app = _app(monkeypatch, tmp_path)
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        upstream.mount(router)
        router.route(host="harbor.test").mock(side_effect=httpx.ConnectError("getaddrinfo failed"))
        with TestClient(app) as client:
            job = _submit_and_wait(client, "image", "nginx:1.27")
    assert job["status"] == "failed"
    assert job["message"].startswith("目标仓库 harbor.test 无法访问：域名解析失败")
