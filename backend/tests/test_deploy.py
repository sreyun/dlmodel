"""Model deployments: spec validation, Docker driver, lifecycle, delivery API."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.deploy import manager as mgr_mod
from app.deploy import spec, store
from app.deploy.docker_client import DockerClient, DockerError, demux_logs, split_image
from app.deploy.manager import DeploymentManager, discover_host_env, failure_hint, public_view

HOST_ROOT = "/srv/dlmodel/models"
SETTINGS = {"ollama_base_url": "http://ollama:11434"}


# ---------------------------------------------------------------- spec ----


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("all", {"Driver": "nvidia", "Capabilities": [["gpu"]], "Count": -1}),
        ("0,1", {"Driver": "nvidia", "Capabilities": [["gpu"]], "DeviceIDs": ["0", "1"]}),
        ("count:2", {"Driver": "nvidia", "Capabilities": [["gpu"]], "Count": 2}),
        ("none", None),
    ],
)
def test_parse_gpus(raw, expected):
    assert spec.parse_gpus(raw) == expected


@pytest.mark.parametrize("raw", ["gpu0", "0,0", "count:99", "1;rm -rf /", "-1"])
def test_parse_gpus_rejects(raw):
    with pytest.raises(ValueError):
        spec.parse_gpus(raw)


def test_extra_args_accepts_flags_and_values():
    assert spec.parse_extra_args(
        "--enable-prefix-caching --max-num-seqs 64 --kv-cache-dtype=fp8"
    ) == [
        "--enable-prefix-caching",
        "--max-num-seqs",
        "64",
        "--kv-cache-dtype=fp8",
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "--api-key x",  # would replace the per-deployment key
        "--port 9000",
        "--model /etc",
        "--host=127.0.0.1",
        "stray-value",
        "--a 1 2",
        "-x",
        "--BadFlag",
        "'unterminated",
    ],
)
def test_extra_args_rejects(raw):
    with pytest.raises(ValueError):
        spec.parse_extra_args(raw)


def test_create_model_validation():
    ok = spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B")
    assert ok.gpus == "all" and ok.dtype == "auto"
    for bad in (
        {"engine": "vllm", "model": "hf/../../etc"},
        {"engine": "vllm", "model": "hf/Qwen/Qwen3", "image": "Bad Image!"},
        {"engine": "vllm", "model": "hf/Qwen/Qwen3", "dtype": "int3"},
        {"engine": "vllm", "model": "hf/Qwen/Qwen3", "port": 80},
        {"engine": "docker", "model": "x"},
        {"engine": "vllm", "model": "hf/Qwen/Qwen3", "shm_size": "1t"},
    ):
        with pytest.raises(ValidationError):
            spec.DeploymentCreate(**bad)


def _dep(**config):
    return {
        "id": "abcdef1234567890",
        "model": "hf/Qwen/Qwen3-0.6B",
        "served_name": "Qwen/Qwen3-0.6B",
        "port": 8001,
        "api_key": "sk-dlm-secret",
        "config": {"gpus": "0,1", "gpu_memory_utilization": 0.85, "shm_size": "8g", **config},
    }


def test_build_vllm_container_spec():
    body = spec.build_vllm_container(
        deployment=_dep(max_model_len=8192, trust_remote_code=True),
        image="vllm/vllm-openai:v0.11.2",
        host_model_dir=spec.host_model_dir(HOST_ROOT, "hf/Qwen/Qwen3-0.6B"),
        bind_ip="0.0.0.0",
        network="dlmodel_dlmodel",
    )
    host = body["HostConfig"]
    # Only this model, read-only, at a stable in-container path.
    assert host["Binds"] == [f"{HOST_ROOT}/hf/Qwen/Qwen3-0.6B:/models/Qwen/Qwen3-0.6B:ro"]
    assert host["PortBindings"] == {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8001"}]}
    assert host["DeviceRequests"][0]["DeviceIDs"] == ["0", "1"]
    assert host["ShmSize"] == 8 * 1024**3
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert "Privileged" not in host
    assert "VLLM_API_KEY=sk-dlm-secret" in body["Env"]
    assert "HF_HUB_OFFLINE=1" in body["Env"]
    assert body["Labels"][spec.LABEL] == "abcdef1234567890"
    cmd = body["Cmd"]
    assert body["Entrypoint"] == ["vllm", "serve"]
    assert cmd[0] == "/models/Qwen/Qwen3-0.6B"  # positional model, not deprecated --model
    assert "--model" not in cmd
    assert host["RestartPolicy"] == {"Name": "no"}  # until healthy: crashes must surface
    assert cmd[cmd.index("--served-model-name") + 1] == "Qwen/Qwen3-0.6B"
    assert cmd[cmd.index("--tensor-parallel-size") + 1] == "2"  # from the 2 GPU ids
    assert cmd[cmd.index("--max-model-len") + 1] == "8192"
    assert "--trust-remote-code" in cmd
    assert "--api-key" not in cmd  # the key never shows up in the process list
    assert body["NetworkingConfig"] == {"EndpointsConfig": {"dlmodel_dlmodel": {}}}


def test_container_name_is_docker_safe():
    name = spec.container_name("abcdef1234567890", "Qwen/Qwen3-0.6B:Instruct")
    assert name == "dlmodel-qwen-qwen3-0-6b-instruct-abcdef12"


def test_public_view_masks_key():
    view = public_view({**_dep(), "name": "n", "engine": "vllm", "status": "running"})
    assert "api_key" not in view
    assert view["api_key_preview"].startswith("sk-dlm-") and "secret" not in view["api_key_preview"]
    assert public_view({**_dep(), "name": "n"}, include_key=True)["api_key"] == "sk-dlm-secret"


def test_failure_hints():
    assert "显存" in failure_hint("torch.OutOfMemoryError: CUDA out of memory. Tried")
    assert "NVIDIA" in failure_hint('could not select device driver "nvidia"')
    assert failure_hint("all good") is None


# ------------------------------------------------------- docker client ----


def test_demux_and_split_image():
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x06hello\n" + b"\x02\x00\x00\x00\x00\x00\x00\x04err\n"
    assert demux_logs(frame) == "hello\nerr\n"
    assert demux_logs(b"plain tty output") == "plain tty output"
    assert split_image("vllm/vllm-openai") == ("vllm/vllm-openai", "latest")
    assert split_image("reg.cn:5000/ns/vllm:v1") == ("reg.cn:5000/ns/vllm", "v1")
    assert split_image("reg.cn:5000/ns/vllm") == ("reg.cn:5000/ns/vllm", "latest")


@pytest.mark.asyncio
async def test_docker_client_status_handling():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/containers/missing/json"):
            return httpx.Response(404, json={"message": "No such container"})
        if path.endswith("/containers/c1/start"):
            return httpx.Response(304)
        if path.endswith("/containers/create"):
            return httpx.Response(409, json={"message": "Conflict. The container name is in use"})
        if path.endswith("/images/create"):
            body = b'{"status":"Pulling"}\n{"error":"manifest unknown"}\n'
            return httpx.Response(200, content=body)
        return httpx.Response(500)

    async with DockerClient(base_url="http://docker", transport=httpx.MockTransport(handler)) as c:
        assert await c.inspect_container("missing") is None
        await c.start_container("c1")  # 304 = already running, not an error
        with pytest.raises(DockerError, match="in use"):
            await c.create_container("x", {})
        with pytest.raises(DockerError, match="manifest unknown"):
            async for _ in c.pull_image("vllm/vllm-openai:nope"):
                pass


# ------------------------------------------------------- fake docker ----


class FakeDocker:
    """Stands in for DockerClient; state lives on the class (one daemon)."""

    containers: dict = {}
    images: set = set()
    created: list = []
    calls: list = []
    self_info: dict | None = None
    exit_logs = ""
    start_running = True

    def __init__(self, **_kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return None

    async def info(self):
        return {"Runtimes": {"nvidia": {}, "runc": {}}}

    async def inspect_container(self, ref):
        if ref == "self-host":
            return FakeDocker.self_info
        c = FakeDocker.containers.get(ref)
        if c is None:
            return None
        return {
            "State": {
                "Running": c["running"],
                "Restarting": c.get("restarting", False),
                "Status": c["status"],
                "ExitCode": 1,
            },
            "RestartCount": c.get("restarts", 0),
            "NetworkSettings": {"IPAddress": "172.17.0.9"},
        }

    async def image_exists(self, image):
        return image in FakeDocker.images

    async def pull_image(self, image):
        FakeDocker.calls.append(("pull", image))
        yield {"id": "l1", "status": "Downloading", "progressDetail": {"current": 5, "total": 10}}
        FakeDocker.images.add(image)

    async def create_container(self, name, body):
        cid = f"cid-{len(FakeDocker.created)}"
        FakeDocker.created.append((name, body))
        FakeDocker.containers[cid] = {"running": False, "status": "created"}
        return cid

    async def start_container(self, ref):
        FakeDocker.calls.append(("start", ref))
        running = FakeDocker.start_running
        FakeDocker.containers[ref] = {
            "running": running,
            "status": "running" if running else "exited",
        }

    async def stop_container(self, ref, timeout=20):
        FakeDocker.calls.append(("stop", ref))
        if ref in FakeDocker.containers:
            FakeDocker.containers[ref] = {"running": False, "status": "exited"}

    async def update_container(self, ref, body):
        FakeDocker.calls.append(("update", ref, body))

    async def remove_container(self, ref):
        FakeDocker.calls.append(("remove", ref))
        FakeDocker.containers.pop(ref, None)

    async def logs(self, ref, tail=200):
        return FakeDocker.exit_logs


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from app.db import init_db

    models = tmp_path / "models"
    (models / "hf" / "Qwen" / "Qwen3-0.6B").mkdir(parents=True)
    (models / "hf" / "Qwen" / "Qwen3-0.6B" / "config.json").write_text("{}")
    monkeypatch.setenv("MODEL_ROOT", str(models))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VLLM_IMAGE", "vllm/vllm-openai:v0.11.2")
    await init_db(str(tmp_path / "data" / "app.db"))
    FakeDocker.containers = {}
    FakeDocker.images = set()
    FakeDocker.created = []
    FakeDocker.calls = []
    FakeDocker.exit_logs = ""
    FakeDocker.start_running = True
    FakeDocker.self_info = {
        "Mounts": [{"Destination": str(models).replace("\\", "/"), "Source": HOST_ROOT}],
        "NetworkSettings": {"Networks": {"dlmodel_dlmodel": {}}},
    }
    monkeypatch.setattr(mgr_mod, "DockerClient", FakeDocker)
    monkeypatch.setattr(mgr_mod.socket, "gethostname", lambda: "self-host")
    monkeypatch.setattr(mgr_mod, "_READY_POLL_SEC", 0.01)
    return models


async def _finish(manager: DeploymentManager, dep_id: str):
    job = manager._jobs.get(dep_id)
    if job:
        await asyncio.wait_for(job, 5)


# ------------------------------------------------------ host discovery ----


@pytest.mark.asyncio
async def test_discover_host_env_from_own_container(env):
    host = await discover_host_env(FakeDocker(), str(env).replace("\\", "/"))
    assert host.host_model_root == HOST_ROOT
    assert host.network == "dlmodel_dlmodel"


@pytest.mark.asyncio
async def test_discover_refuses_to_guess_inside_unknown_container(env, monkeypatch):
    FakeDocker.self_info = None
    monkeypatch.setattr(mgr_mod, "_in_container", lambda: True)
    host = await discover_host_env(FakeDocker(), str(env))
    assert host.host_model_root is None and "DEPLOY_HOST_MODEL_ROOT" in host.detail
    monkeypatch.setenv("DEPLOY_HOST_MODEL_ROOT", "/data/models")
    host = await discover_host_env(FakeDocker(), str(env))
    assert host.host_model_root == "/data/models"


# ---------------------------------------------------------- vLLM flow ----


@pytest.mark.asyncio
async def test_vllm_deploy_pulls_creates_and_becomes_ready(env):
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://dlmodel-qwen-qwen3-0-6b-\w+:8000/health").mock(
            return_value=httpx.Response(200)
        )
        dep = await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B", gpus="0"),
            queue=None,
            settings=SETTINGS,
        )
        await _finish(manager, dep["id"])
    row = await store.get(dep["id"])
    assert row["status"] == "running", row["message"]
    assert row["port"] == 8001 and row["api_key"].startswith("sk-dlm-")
    assert ("pull", "vllm/vllm-openai:v0.11.2") in FakeDocker.calls
    name, body = FakeDocker.created[0]
    assert name.startswith("dlmodel-qwen-qwen3-0-6b-")
    assert body["HostConfig"]["Binds"][0].startswith(f"{HOST_ROOT}/hf/Qwen/Qwen3-0.6B:")
    assert f"VLLM_API_KEY={row['api_key']}" in body["Env"]


@pytest.mark.asyncio
async def test_vllm_crash_reports_actionable_hint(env):
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    FakeDocker.start_running = False
    FakeDocker.exit_logs = "...\ntorch.OutOfMemoryError: CUDA out of memory. Tried to allocate"
    manager = DeploymentManager()
    dep = await manager.create(
        spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
        queue=None,
        settings=SETTINGS,
    )
    await _finish(manager, dep["id"])
    row = await store.get(dep["id"])
    assert row["status"] == "failed"
    assert "显存" in row["message"]


@pytest.mark.asyncio
async def test_vllm_create_validations(env, monkeypatch):
    manager = DeploymentManager()
    with pytest.raises(ValueError, match="config.json"):
        await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Missing"),
            queue=None,
            settings=SETTINGS,
        )

    class BusyQueue:
        def is_dest_busy(self, _path):
            return True

    with pytest.raises(ValueError, match="下载中"):
        await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
            queue=BusyQueue(),
            settings=SETTINGS,
        )
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    first = await manager.create(
        spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B", port=9000),
        queue=None,
        settings=SETTINGS,
    )
    with pytest.raises(ValueError, match="9000"):
        await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B", port=9000),
            queue=None,
            settings=SETTINGS,
        )
    auto = await manager.create(
        spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
        queue=None,
        settings=SETTINGS,
    )
    assert auto["port"] == 8001
    await manager.stop()
    assert first["port"] == 9000


@pytest.mark.asyncio
async def test_vllm_needs_docker(env, monkeypatch):
    from app.deploy.docker_client import DockerUnavailable

    class NoDocker(FakeDocker):
        async def info(self):
            raise DockerUnavailable("未挂载 Docker socket（/var/run/docker.sock）")

    monkeypatch.setattr(mgr_mod, "DockerClient", NoDocker)
    manager = DeploymentManager()
    caps = await manager.capabilities()
    assert caps["docker"] is False and "socket" in caps["docker_detail"]
    with pytest.raises(ValueError, match="README"):
        await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
            queue=None,
            settings=SETTINGS,
        )


@pytest.mark.asyncio
async def test_stop_start_delete_and_reconcile(env):
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        health = router.get(url__regex=r"http://dlmodel-.*:8000/health").mock(
            return_value=httpx.Response(200)
        )
        dep = await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
            queue=None,
            settings=SETTINGS,
        )
        await _finish(manager, dep["id"])
        cid = (await store.get(dep["id"]))["container_id"]

        # health failing three ticks in a row -> unhealthy
        health.mock(return_value=httpx.Response(503))
        for _ in range(3):
            await manager.reconcile(SETTINGS)
        assert (await store.get(dep["id"]))["status"] == "unhealthy"
        health.mock(return_value=httpx.Response(200))
        await manager.reconcile(SETTINGS)
        assert (await store.get(dep["id"]))["status"] == "running"

        # container stopped behind our back -> stopped
        FakeDocker.containers[cid] = {"running": False, "status": "exited"}
        await manager.reconcile(SETTINGS)
        assert (await store.get(dep["id"]))["status"] == "stopped"

        # start recreates it (old container removed first)
        await manager.start_deployment(dep["id"], SETTINGS)
        await _finish(manager, dep["id"])
        row = await store.get(dep["id"])
        assert row["status"] == "running" and row["container_id"] != cid
        assert ("remove", cid) in FakeDocker.calls

        await manager.stop_deployment(dep["id"], SETTINGS)
        assert (await store.get(dep["id"]))["status"] == "stopped"
        assert ("stop", row["container_id"]) in FakeDocker.calls

        # container deleted manually -> failed with guidance
        await store.update(dep["id"], status="running")
        FakeDocker.containers.pop(row["container_id"], None)
        await manager.reconcile(SETTINGS)
        assert "不存在" in (await store.get(dep["id"]))["message"]

        await manager.delete_deployment(dep["id"], SETTINGS)
        assert await store.get(dep["id"]) is None


@pytest.mark.asyncio
async def test_chat_proxy_sends_key_and_measures(env):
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
        key = (await store.get(dep["id"]))["api_key"]

        def completion(request: httpx.Request):
            assert request.headers["authorization"] == f"Bearer {key}"
            assert json.loads(request.content)["model"] == "Qwen/Qwen3-0.6B"
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "你好！"}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 4},
                },
            )

        router.post(url__regex=r"http://dlmodel-.*:8000/v1/chat/completions").mock(
            side_effect=completion
        )
        out = await manager.chat(
            dep["id"], SETTINGS, {"messages": [{"role": "user", "content": "hi"}]}
        )
    assert out["content"] == "你好！" and out["usage"]["completion_tokens"] == 4
    assert out["latency_ms"] >= 0

    await store.update(dep["id"], status="starting")
    with pytest.raises(ValueError, match="尚未就绪"):
        await manager.chat(dep["id"], SETTINGS, {"messages": [{"role": "user", "content": "hi"}]})


# -------------------------------------------------------- Ollama flow ----


@pytest.mark.asyncio
async def test_ollama_deploy_keeps_model_loaded_and_reloads(env):
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        router.get("http://ollama:11434/api/tags").mock(
            return_value=httpx.Response(200, json={"models": [{"name": "qwen3:0.6b"}]})
        )
        loads = router.post("http://ollama:11434/api/generate").mock(
            return_value=httpx.Response(200, json={"done": True})
        )
        with pytest.raises(ValueError, match="没有该模型"):
            await manager.create(
                spec.DeploymentCreate(engine="ollama", model="llama3:8b"),
                queue=None,
                settings=SETTINGS,
            )
        dep = await manager.create(
            spec.DeploymentCreate(engine="ollama", model="qwen3:0.6b"),
            queue=None,
            settings=SETTINGS,
        )
        await _finish(manager, dep["id"])
        assert (await store.get(dep["id"]))["status"] == "running"
        assert json.loads(loads.calls[-1].request.content)["keep_alive"] == -1
        assert dep["api_key"] == "" and dep["port"] == 11434

        # Ollama restarted and dropped the model: reconcile reloads it.
        router.get("http://ollama:11434/api/ps").mock(
            return_value=httpx.Response(200, json={"models": []})
        )
        before = loads.call_count
        await manager.reconcile(SETTINGS)
        await _finish(manager, dep["id"])
        assert loads.call_count == before + 1
        assert (await store.get(dep["id"]))["status"] == "running"

        await manager.stop_deployment(dep["id"], SETTINGS)
        assert json.loads(loads.calls[-1].request.content)["keep_alive"] == 0
        assert (await store.get(dep["id"]))["status"] == "stopped"


# ------------------------------------------------------------- API ----


def test_api_lifecycle_and_library_guard(env, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    monkeypatch.setattr(mgr_mod, "_healthy", _always_healthy)
    with TestClient(create_app()) as client:
        caps = client.get("/api/deployments/capabilities", headers=_auth()).json()
        assert caps["docker"] is True and caps["gpu_runtime"] is True
        r = client.post(
            "/api/deployments",
            headers=_auth(),
            json={"engine": "vllm", "model": "hf/Qwen/Qwen3-0.6B", "extra_args": "--api-key x"},
        )
        assert r.status_code == 422  # reserved flag refused before anything runs
        r = client.post(
            "/api/deployments",
            headers=_auth(),
            json={"engine": "vllm", "model": "hf/Qwen/Qwen3-0.6B"},
        )
        assert r.status_code == 202, r.text
        created = r.json()
        assert created["api_key"].startswith("sk-dlm-")
        listed = client.get("/api/deployments", headers=_auth()).json()
        assert listed[0]["id"] == created["id"] and "api_key" not in listed[0]
        detail = client.get(f"/api/deployments/{created['id']}", headers=_auth()).json()
        assert detail["api_key"] == created["api_key"]
        # The library refuses to delete weights a deployment mounts.
        r = client.delete("/api/models/hf/Qwen/Qwen3-0.6B", headers=_auth())
        assert r.status_code == 409 and "已部署" in r.json()["detail"]
        assert client.get("/api/deployments/nope", headers=_auth()).status_code == 404
        r = client.delete(f"/api/deployments/{created['id']}", headers=_auth())
        assert r.status_code == 200
        assert client.get("/api/deployments", headers=_auth()).json() == []
        assert client.get("/api/deployments").status_code == 401


async def _always_healthy(_url):
    return True


def _auth():
    import os

    os.environ.setdefault("ADMIN_TOKEN", "test-admin-token-123456")
    return {"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}


def test_spec_module_has_no_shell():
    # Arguments go to the container entrypoint as a list: nothing is shell-parsed.
    source = Path(spec.__file__).read_text(encoding="utf-8")
    assert "shell=True" not in source and "os.system" not in source


# ------------------------------------------------- review regressions ----


def test_reserved_flag_abbreviations_are_refused():
    for raw in ("--api-ke=x", "--hos 127.0.0.1", "--por 9000", "--served-model x"):
        with pytest.raises(ValueError):
            spec.parse_extra_args(raw)
    assert spec.parse_extra_args("--max-num-seqs 8") == ["--max-num-seqs", "8"]


@pytest.mark.parametrize("raw", ["Qwen/Qwen3-0.6B", "hf/Qwen//Qwen3-0.6B", "hf/Qwen/Qwen3-0.6B"])
def test_model_id_is_canonical(raw):
    assert spec.DeploymentCreate(engine="vllm", model=raw).model == "hf/Qwen/Qwen3-0.6B"


@pytest.mark.asyncio
async def test_restart_loop_is_a_failure_and_container_is_halted(env):
    """Docker reports Running=true while backing off restarts: must not hang."""
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    FakeDocker.exit_logs = "ValueError: requires trust_remote_code=True"

    async def start_restarting(self, ref):
        FakeDocker.calls.append(("start", ref))
        FakeDocker.containers[ref] = {
            "running": True,
            "restarting": True,
            "restarts": 2,
            "status": "restarting",
        }

    manager = DeploymentManager()
    original = FakeDocker.start_container
    FakeDocker.start_container = start_restarting
    try:
        dep = await manager.create(
            spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
            queue=None,
            settings=SETTINGS,
        )
        await _finish(manager, dep["id"])
    finally:
        FakeDocker.start_container = original
    row = await store.get(dep["id"])
    assert row["status"] == "failed" and "信任远程代码" in row["message"]
    assert ("stop", row["container_id"]) in FakeDocker.calls  # GPU released


@pytest.mark.asyncio
async def test_ready_timeout_fails_instead_of_spinning(env, monkeypatch):
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    monkeypatch.setenv("DEPLOY_READY_TIMEOUT", "60")
    clock = {"t": 1000.0}
    monkeypatch.setattr(
        mgr_mod, "_clock", lambda: clock.__setitem__("t", clock["t"] + 30) or clock["t"]
    )
    monkeypatch.setattr(mgr_mod, "_healthy", _never_healthy)
    manager = DeploymentManager()
    dep = await manager.create(
        spec.DeploymentCreate(engine="vllm", model="hf/Qwen/Qwen3-0.6B"),
        queue=None,
        settings=SETTINGS,
    )
    await _finish(manager, dep["id"])
    row = await store.get(dep["id"])
    assert row["status"] == "failed" and "超时" in row["message"]


async def _never_healthy(_url):
    return False


@pytest.mark.asyncio
async def test_healthy_switches_restart_policy(env):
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
    cid = (await store.get(dep["id"]))["container_id"]
    assert ("update", cid, {"RestartPolicy": {"Name": "unless-stopped"}}) in FakeDocker.calls


@pytest.mark.asyncio
async def test_startup_resumes_interrupted_launch(env):
    """dlmodel restarted mid-launch: the row must not stay 'starting' forever."""
    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    FakeDocker.containers["cid-live"] = {"running": True, "status": "running"}
    dep_id = await store.insert(
        {
            "name": "q",
            "engine": "vllm",
            "model": "hf/Qwen/Qwen3-0.6B",
            "served_name": "Qwen/Qwen3-0.6B",
            "port": 8001,
            "config": {"gpus": "all"},
            "api_key": "sk-dlm-x",
            "container_id": "cid-live",
            "status": "starting",
        }
    )
    manager = DeploymentManager()
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"http://dlmodel-.*:8000/health").mock(
            return_value=httpx.Response(200)
        )
        await manager.start()
        await _finish(manager, dep_id)
        await manager.stop()
    row = await store.get(dep_id)
    assert row["status"] == "running"
    assert row["container_id"] == "cid-live"  # waited on the live container, no recreate
    assert not FakeDocker.created


@pytest.mark.asyncio
async def test_monitor_does_not_undo_a_user_stop(env):
    """Snapshot says running, user stops meanwhile: the monitor must not reload it."""
    manager = DeploymentManager()
    dep_id = await store.insert(
        {
            "name": "o",
            "engine": "ollama",
            "model": "qwen3:0.6b",
            "served_name": "qwen3:0.6b",
            "port": 11434,
            "config": {"keep_alive": True},
            "status": "running",
        }
    )
    # The row was stopped after the monitor's listing but before its per-row check.
    await store.update(dep_id, status="stopped")
    await manager._reconcile_one(dep_id, SETTINGS, None, set())
    assert (await store.get(dep_id))["status"] == "stopped"
    assert dep_id not in manager._jobs
    # And a row whose lock is held by a user action is skipped entirely.
    await store.update(dep_id, status="running")
    async with manager._lock(dep_id):
        await manager._reconcile_one(dep_id, SETTINGS, None, set())
    assert dep_id not in manager._jobs


@pytest.mark.asyncio
async def test_ollama_stop_works_while_ollama_is_down(env):
    manager = DeploymentManager()
    dep_id = await store.insert(
        {
            "name": "o",
            "engine": "ollama",
            "model": "qwen3:0.6b",
            "served_name": "qwen3:0.6b",
            "port": 11434,
            "config": {"keep_alive": True},
            "status": "running",
        }
    )
    with respx.mock(assert_all_called=False) as router:
        router.post("http://ollama:11434/api/generate").mock(side_effect=httpx.ConnectError("down"))
        await manager.stop_deployment(dep_id, SETTINGS)
    assert (await store.get(dep_id))["status"] == "stopped"


@pytest.mark.asyncio
async def test_ollama_reload_gives_up_on_eviction_loop(env):
    manager = DeploymentManager()
    dep_id = await store.insert(
        {
            "name": "o",
            "engine": "ollama",
            "model": "qwen3:0.6b",
            "served_name": "qwen3:0.6b",
            "port": 11434,
            "config": {"keep_alive": True},
            "status": "running",
        }
    )
    with respx.mock(assert_all_called=False) as router:
        router.post("http://ollama:11434/api/generate").mock(
            return_value=httpx.Response(200, json={})
        )
        for _ in range(3):
            await manager._reconcile_one(dep_id, SETTINGS, None, set())
            await _finish(manager, dep_id)
            assert (await store.get(dep_id))["status"] == "running"
        await manager._reconcile_one(dep_id, SETTINGS, None, set())
    row = await store.get(dep_id)
    assert row["status"] == "failed" and "反复" in row["message"]


@pytest.mark.asyncio
async def test_docker_timeouts_map_to_unavailable():
    from app.deploy.docker_client import DockerUnavailable

    def handler(request):
        raise httpx.ReadTimeout("slow daemon")

    async with DockerClient(base_url="http://docker", transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(DockerUnavailable):
            await c.info()


def test_library_guard_matches_any_spelling(env, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    FakeDocker.images.add("vllm/vllm-openai:v0.11.2")
    monkeypatch.setattr(mgr_mod, "_healthy", _always_healthy)
    with TestClient(create_app()) as client:
        r = client.post(
            "/api/deployments", headers=_auth(), json={"engine": "vllm", "model": "Qwen/Qwen3-0.6B"}
        )
        assert r.status_code == 202 and r.json()["model"] == "hf/Qwen/Qwen3-0.6B"
        r = client.delete("/api/models/hf/Qwen/Qwen3-0.6B", headers=_auth())
        assert r.status_code == 409
