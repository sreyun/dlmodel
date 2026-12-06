"""Regression tests for the second full review (one test per confirmed finding)."""

import asyncio
import base64
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx
from test_deploy import SETTINGS, FakeDocker, _finish, env  # noqa: F401 (fixture)

from app.deploy import manager as mgr_mod
from app.deploy import spec, store, vllm_auth
from app.deploy.manager import DeploymentManager

# ------------------------------------------------------------- auth ----


def test_deeply_nested_forged_session_is_a_401_not_a_500(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_PASSWORD", "S3cure-Pass-for-tests")
    payload = base64.urlsafe_b64encode(b"[" * 5000).rstrip(b"=").decode()
    with TestClient(create_app()) as client:
        r = client.post("/api/auth/verify", headers={"Authorization": f"Bearer s1.{payload}.AAAA"})
    assert r.status_code == 401


def test_rate_limit_buckets_stay_bounded(monkeypatch):
    from app import auth

    monkeypatch.setattr(auth, "_MAX_BUCKETS", 50)
    auth._fail_buckets.clear()
    for i in range(200):
        auth._record_failure(f"10.0.{i // 250}.{i % 250}")
    assert len(auth._fail_buckets) <= 50


# --------------------------------------------------------- settings ----


@pytest.mark.parametrize(
    "url", ["http://ollama：11434", "http://[::1", "http://ollama:abc", "http://ollama:99999"]
)
def test_malformed_engine_urls_are_400(monkeypatch, tmp_path, url):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-123456")
    auth = {"Authorization": "Bearer test-admin-token-123456"}
    with TestClient(create_app()) as client:
        r = client.put("/api/settings", headers=auth, json={"ollama_base_url": url})
    assert r.status_code == 400, r.text


def test_engine_url_is_stored_trimmed(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-123456")
    auth = {"Authorization": "Bearer test-admin-token-123456"}
    with TestClient(create_app()) as client:
        r = client.put(
            "/api/settings", headers=auth, json={"ollama_base_url": " http://ollama:11434/ "}
        )
        assert r.status_code == 200
        assert client.get("/api/settings", headers=auth).json()["ollama_base_url"] == (
            "http://ollama:11434"
        )


# ------------------------------------------------------- deployments ----


def test_vllm_spec_injects_all_route_auth():
    body = spec.build_vllm_container(
        deployment={
            "id": "abcdef1234567890",
            "model": "hf/Qwen/Qwen3-0.6B",
            "served_name": "Qwen/Qwen3-0.6B",
            "port": 8001,
            "api_key": "sk-dlm-x",
            "config": {"gpus": "all"},
        },
        image="vllm/vllm-openai:v0.11.2",
        host_model_dir="/srv/m/hf/Qwen/Qwen3-0.6B",
        bind_ip="0.0.0.0",
        network=None,
        host_auth_dir="/srv/m/.dlmodel/vllm_auth",
    )
    assert "/srv/m/.dlmodel/vllm_auth:/opt/dlmodel:ro" in body["HostConfig"]["Binds"]
    assert "PYTHONPATH=/opt/dlmodel" in body["Env"]
    cmd = body["Cmd"]
    assert cmd[cmd.index("--middleware") + 1] == "dlmodel_auth.ApiKeyMiddleware"


@pytest.mark.asyncio
async def test_auth_middleware_guards_every_route(monkeypatch):
    monkeypatch.setenv("VLLM_API_KEY", "sk-dlm-test")
    ns: dict = {}
    exec(compile(vllm_auth.MODULE_SOURCE, "dlmodel_auth.py", "exec"), ns)

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = ns["ApiKeyMiddleware"](inner)

    async def status(path, key=None):
        sent = []

        async def send(message):
            sent.append(message)

        headers = [(b"authorization", f"Bearer {key}".encode())] if key else []
        await middleware(
            {"type": "http", "path": path, "method": "GET", "headers": headers}, None, send
        )
        return sent[0]["status"]

    assert await status("/metrics") == 401
    assert await status("/invocations", "wrong") == 401
    assert await status("/tokenize", "sk-dlm-test") == 200
    assert await status("/health") == 200


@pytest.mark.asyncio
async def test_launch_writes_auth_module_under_model_root(env):  # noqa: F811
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://dlmodel-.*:8000/health").mock(
            return_value=httpx.Response(200)
        )
        dep = await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
            queue=None,
            settings=SETTINGS,
        )
        await _finish(manager, dep["id"])
    module = env / ".dlmodel" / "vllm_auth" / "dlmodel_auth.py"
    assert module.read_text(encoding="utf-8") == vllm_auth.MODULE_SOURCE
    _, body = FakeDocker.created[0]
    assert any(b.endswith(":/opt/dlmodel:ro") for b in body["HostConfig"]["Binds"])


@pytest.mark.asyncio
async def test_launch_that_lost_the_race_to_a_stop_does_nothing(env):  # noqa: F811
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    dep_id = await store.insert(
        {
            "name": "q",
            "engine": "vllm",
            "model": "hf/Qwen/Qwen3-0.6B",
            "served_name": "Qwen/Qwen3-0.6B",
            "port": 8001,
            "config": {"gpus": "all"},
            "api_key": "sk-dlm-x",
            "status": "stopped",
        }
    )
    manager = DeploymentManager()
    await manager._launch(dep_id, SETTINGS)
    assert not FakeDocker.created
    assert (await store.get(dep_id))["status"] == "stopped"


@pytest.mark.asyncio
async def test_stop_with_docker_gone_records_a_final_status(env, monkeypatch):  # noqa: F811
    from app.deploy.docker_client import DockerUnavailable

    dep_id = await store.insert(
        {
            "name": "q",
            "engine": "vllm",
            "model": "hf/Qwen/Qwen3-0.6B",
            "served_name": "Qwen/Qwen3-0.6B",
            "port": 8001,
            "config": {"gpus": "all"},
            "api_key": "sk-dlm-x",
            "container_id": "cid-1",
            "status": "starting",
        }
    )

    class GoneDocker(FakeDocker):
        async def stop_container(self, ref, timeout=20):
            raise DockerUnavailable("socket gone")

    monkeypatch.setattr(mgr_mod, "DockerClient", GoneDocker)
    with pytest.raises(DockerUnavailable):
        await DeploymentManager().stop_deployment(dep_id, SETTINGS)
    row = await store.get(dep_id)
    assert row["status"] == "failed"  # not left "starting" to relaunch on restart


@pytest.mark.asyncio
async def test_concurrent_creates_get_distinct_ports(env):  # noqa: F811
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    manager = DeploymentManager()
    body = spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B")
    deps = await asyncio.gather(
        *(manager.create(body, queue=None, settings=SETTINGS) for _ in range(4))
    )
    assert len({d["port"] for d in deps}) == 4
    await manager.stop()


@pytest.mark.asyncio
async def test_duplicate_ollama_deployment_is_refused(env):  # noqa: F811
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        router.get("http://ollama:11434/api/tags").mock(
            return_value=httpx.Response(200, json={"models": [{"name": "qwen3:0.6b"}]})
        )
        router.post("http://ollama:11434/api/generate").mock(
            return_value=httpx.Response(200, json={})
        )
        body = spec.DeploymentCreate(engine="ollama", model="qwen3:0.6b")
        first = await manager.create(body, queue=None, settings=SETTINGS)
        await _finish(manager, first["id"])
        with pytest.raises(ValueError, match="已有部署"):
            await manager.create(body, queue=None, settings=SETTINGS)


@pytest.mark.asyncio
async def test_one_failing_deployment_does_not_stop_the_monitor(env, monkeypatch):  # noqa: F811
    ids = []
    for model in ("a:1", "b:1"):
        ids.append(
            await store.insert(
                {
                    "name": model,
                    "engine": "ollama",
                    "model": model,
                    "served_name": model,
                    "port": 11434,
                    "config": {"keep_alive": False},
                    "status": "running",
                }
            )
        )
    manager = DeploymentManager()
    original = manager._reconcile_ollama

    async def flaky(dep, settings, loaded):
        if dep["model"] == "a:1":
            raise RuntimeError("database is locked")
        await original(dep, settings, loaded)

    monkeypatch.setattr(manager, "_reconcile_ollama", flaky)
    monkeypatch.setattr(manager, "_ollama_loaded", _loaded_nothing)
    await manager.reconcile(SETTINGS)
    # "b" was still reconciled (keep_alive off + not loaded -> stopped).
    assert (await store.get(ids[1]))["status"] == "stopped"


async def _loaded_nothing(_settings):
    return set()


@pytest.mark.asyncio
async def test_create_maps_docker_outage_to_503(env, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.deploy.docker_client import DockerUnavailable
    from app.main import create_app

    async def boom(self, *a, **k):
        raise DockerUnavailable("socket gone")

    monkeypatch.setattr(DeploymentManager, "create", boom)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-123456")
    with TestClient(create_app()) as client:
        r = client.post(
            "/api/deployments",
            headers={"Authorization": "Bearer test-admin-token-123456"},
            json={"engine": "ollama", "model": "qwen3:0.6b"},
        )
    assert r.status_code == 503


# ---------------------------------------------------------- queue ----


def test_late_release_does_not_drop_a_newer_claim():
    from app.queue import DownloadQueue

    q = DownloadQueue(concurrency=1)
    key = "/models/hf/org/m"
    q._busy_dests.add(key)
    q._dest_holders[key] = "task-B"  # B re-claimed after A was cancelled
    q._release_dest(key, "task-A")  # A's finally runs late
    assert key in q._busy_dests and q._dest_holders[key] == "task-B"
    q._release_dest(key, "task-B")
    assert key not in q._busy_dests


@pytest.mark.asyncio
async def test_cancel_sends_the_cancelled_notification(tmp_path, monkeypatch):
    from app.db import init_db, insert_task
    from app.queue import DownloadQueue

    await init_db(str(tmp_path / "app.db"))
    tid = await insert_task(
        {"name": "org/m", "source": "auto", "target": "vllm", "status": "paused"}
    )
    q = DownloadQueue(concurrency=1)
    events = []

    async def capture(task_id, event):
        events.append((task_id, event))

    monkeypatch.setattr(q, "_schedule_notify", capture)
    await q.cancel(tid)
    assert (tid, "cancelled") in events


# ------------------------------------------------------- downloaders ----


async def _noop(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_stale_unverifiable_file_is_replaced_not_appended(tmp_path):
    from app.downloaders.hf import download_hf

    stale = tmp_path / "tokenizer_config.json"
    stale.write_bytes(b'{"old": true}')  # 13 bytes; upstream is now 40
    seen = {}

    async def fake_http(url, dest, **kwargs):
        seen["existed_before_download"] = dest.exists()
        dest.write_bytes(b"n" * 40)

    with (
        patch("app.downloaders.hf.HfApi") as api,
        patch("app.downloaders.hf.hf_hub_url", return_value="https://hf/x"),
        patch("app.downloaders.hf.http_download", side_effect=fake_http),
        patch(
            "app.downloaders.hf._repo_file_metadata",
            return_value=({"tokenizer_config.json": 40}, {}),
        ),
    ):
        api.return_value.list_repo_files = MagicMock(return_value=["tokenizer_config.json"])
        await download_hf(
            "org/m",
            tmp_path,
            endpoint="https://hf",
            token=None,
            revision=None,
            aria2=None,
            connections=1,
            on_progress=_noop,
            on_log=_noop,
            verify=True,
        )
    assert seen["existed_before_download"] is False  # deleted, not resumed with Range
    assert stale.read_bytes() == b"n" * 40


@pytest.mark.asyncio
async def test_empty_repo_is_a_failure(tmp_path):
    from app.downloaders.hf import download_hf

    with patch("app.downloaders.hf.HfApi") as api:
        api.return_value.list_repo_files = MagicMock(return_value=[])
        with pytest.raises(RuntimeError, match="没有任何文件"):
            await download_hf(
                "org/empty",
                tmp_path,
                endpoint="https://hf",
                token=None,
                revision=None,
                aria2=None,
                connections=1,
                on_progress=_noop,
                on_log=_noop,
            )


@pytest.mark.asyncio
async def test_ollama_pull_tolerates_trailing_slash_and_dedupes_logs():
    from app.downloaders.ollama import download_ollama

    lines = [
        {"status": "pulling abc", "digest": "d1", "total": 10, "completed": i} for i in range(5)
    ]
    lines.append({"status": "success"})
    body = "\n".join(json.dumps(x) for x in lines).encode()
    logs = []

    async def on_log(message):
        logs.append(message)

    with respx.mock() as router:
        route = router.post("http://ollama:11434/api/pull").mock(
            return_value=httpx.Response(200, content=body)
        )
        await download_ollama("qwen3", "http://ollama:11434/", _noop, on_log)
    assert route.called
    assert logs.count("pulling abc") == 1


@pytest.mark.asyncio
async def test_swr_ollama_confirms_with_canonical_name(tmp_path):
    from test_swr import MIRROR, _mock_ollama_registry

    from app.downloaders import swr

    swr._token_cache.clear()
    with respx.mock(assert_all_called=False) as router:
        _mock_ollama_registry(router)
        show = router.post("http://ollama:11434/api/show").mock(
            return_value=httpx.Response(200, json={})
        )
        snap = await swr.ollama_snapshot("ollama.com/library/tiny:1b", MIRROR)
        ok = await swr.download_swr_ollama(
            snap,
            "ollama.com/library/tiny:1b",
            tmp_path / "models",
            mirror=MIRROR,
            base_url="http://ollama:11434/",
            aria2=None,
            connections=1,
            on_progress=_noop,
            on_log=_noop,
            retries=0,
        )
    assert ok is True
    assert json.loads(show.calls[-1].request.content)["model"] == "tiny:1b"


# ------------------------------------------------- second-pass review ----


@pytest.mark.asyncio
async def test_partial_weight_shard_resumes_when_metadata_is_unavailable(tmp_path):
    """Regression of the stale-file fix: no metadata must never mean "delete"."""
    from app.downloaders.hf import download_hf

    shard = tmp_path / "model-00001-of-00002.safetensors"
    shard.write_bytes(b"p" * 1000)  # interrupted HTTP download, written front to back
    seen = {}

    async def fake_http(url, dest, **kwargs):
        seen["bytes_at_resume"] = dest.stat().st_size if dest.exists() else 0
        with dest.open("ab") as fh:
            fh.write(b"q" * 24)

    with (
        patch("app.downloaders.hf.HfApi") as api,
        patch("app.downloaders.hf.hf_hub_url", return_value="https://hf/x"),
        patch("app.downloaders.hf.http_download", side_effect=fake_http),
        patch("app.downloaders.hf._repo_file_metadata", return_value=({}, {})),
    ):
        api.return_value.list_repo_files = MagicMock(return_value=[shard.name])
        await download_hf(
            "org/m",
            tmp_path,
            endpoint="https://hf",
            token=None,
            revision=None,
            aria2=None,
            connections=1,
            on_progress=_noop,
            on_log=_noop,
        )
    assert seen["bytes_at_resume"] == 1000


def test_notify_test_failure_is_readable(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-123456")
    with TestClient(create_app()) as client:
        r = client.post(
            "/api/settings/notify-test",
            headers={"Authorization": "Bearer test-admin-token-123456"},
            json={"channel": "all"},
        )
    assert r.status_code == 400
    assert r.json()["detail"] == "没有可测试的 Webhook，请先填写至少一个。"


@pytest.mark.asyncio
async def test_concurrent_auth_module_writes_do_not_collide(env):  # noqa: F811
    from app.deploy.manager import HostEnv

    manager = DeploymentManager()
    host = HostEnv("/srv/models", None, True)
    results = await asyncio.gather(*(manager._auth_module_dir(host) for _ in range(8)))
    assert set(results) == {"/srv/models/.dlmodel/vllm_auth"}
    folder = env / ".dlmodel" / "vllm_auth"
    assert [p.name for p in folder.iterdir()] == ["dlmodel_auth.py"]  # no stray temp files


@pytest.mark.asyncio
async def test_stop_on_stopped_deployment_with_docker_down_keeps_state(env, monkeypatch):  # noqa: F811
    from app.deploy.docker_client import DockerUnavailable

    dep_id = await store.insert(
        {
            "name": "q",
            "engine": "vllm",
            "model": "hf/Qwen/Qwen3-0.6B",
            "served_name": "Qwen/Qwen3-0.6B",
            "port": 8001,
            "config": {"gpus": "all"},
            "api_key": "sk-dlm-x",
            "container_id": "cid-1",
            "status": "stopped",
        }
    )

    class GoneDocker(FakeDocker):
        async def stop_container(self, ref, timeout=20):
            raise DockerUnavailable("socket gone")

    monkeypatch.setattr(mgr_mod, "DockerClient", GoneDocker)
    with pytest.raises(DockerUnavailable):
        await DeploymentManager().stop_deployment(dep_id, SETTINGS)
    assert (await store.get(dep_id))["status"] == "stopped"
