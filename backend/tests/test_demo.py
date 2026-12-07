"""Demo mode: seeded data, simulated downloads / deployments, no outbound calls."""

import asyncio
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient

from app.demo import deploy as demo_deploy
from app.demo import simulate
from app.downloaders.base import DownloadPaused

DEMO_PW = "dlmodel-demo-2026"


@pytest.fixture
def demo_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_USERNAME", "demo")
    monkeypatch.setenv("ADMIN_PASSWORD", DEMO_PW)
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setattr(simulate, "_TICK_SEC", 0.01)
    monkeypatch.setattr(demo_deploy, "_PULL_SEC", 0.03)
    monkeypatch.setattr(demo_deploy, "_LOAD_SEC", 0.03)
    monkeypatch.setattr(demo_deploy, "_TICK", 0.01)
    return tmp_path


def _login(client) -> dict:
    token = client.post("/api/auth/login", json={"username": "demo", "password": DEMO_PW}).json()
    return {"Authorization": f"Bearer {token['token']}"}


def test_demo_seeds_a_lively_state(demo_env):
    from app.main import create_app

    with respx.mock(assert_all_called=False) as router:  # any outbound call would 404 here
        with TestClient(create_app()) as client:
            info = client.get("/api/demo").json()
            assert info == {"demo": True, "username": "demo", "password": DEMO_PW}
            auth = _login(client)
            tasks = client.get("/api/downloads", headers=auth).json()
            statuses = {t["status"] for t in tasks}
            assert {"completed", "failed", "paused", "cancelled"} <= statuses
            assert statuses & {"running", "queued"}  # something is visibly moving
            models = client.get("/api/models", headers=auth).json()
            assert {m["name"] for m in models} >= {"Qwen/Qwen3-8B", "BAAI/bge-m3"}
            deps = client.get("/api/deployments", headers=auth).json()
            assert {d["status"] for d in deps} >= {"running", "failed", "stopped"}
            caps = client.get("/api/deployments/capabilities", headers=auth).json()
            assert caps["docker"] is True and caps["demo"] is True
            assert client.get("/api/services/ollama/health", headers=auth).json()["ok"] is True
            ollama = client.get("/api/services/ollama/models", headers=auth).json()
            assert any(m["name"] == "qwen3:8b" for m in ollama)
            # Webhook test answers locally, never posts anywhere.
            r = client.post(
                "/api/settings/notify-test",
                headers=auth,
                json={
                    "channel": "dingtalk",
                    "notify_dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=x",
                },
            )
            assert r.status_code == 200 and r.json()["results"]["dingtalk"] == "ok"
            # One visitor signing out must not sign the others out.
            other = _login(client)
            assert client.post("/api/auth/logout", headers=auth).status_code == 200
            assert client.post("/api/auth/verify", headers=other).status_code == 200
        assert not router.calls


def test_demo_resets_on_every_start(demo_env):
    from app.main import create_app

    with TestClient(create_app()) as client:
        auth = _login(client)
        dep = client.get("/api/deployments", headers=auth).json()[0]
        assert client.delete(f"/api/deployments/{dep['id']}", headers=auth).status_code == 200
        first = len(client.get("/api/deployments", headers=auth).json())
    with TestClient(create_app()) as client:
        auth = _login(client)
        assert len(client.get("/api/deployments", headers=auth).json()) == first + 1


async def _noop(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_simulated_download_completes_and_writes_model(demo_env, monkeypatch):
    monkeypatch.setattr(simulate, "_MIN_SPEED", 10 * 1024**3)
    monkeypatch.setattr(simulate, "_MAX_SPEED", 10**13)
    dest = demo_env / "models" / "hf" / "Qwen" / "Qwen3-0.6B"
    seen = []
    logs = []

    async def on_progress(done, total, speed):
        seen.append((done, total))

    async def on_log(message):
        logs.append(message)

    task = {"name": "Qwen/Qwen3-0.6B", "source": "auto", "target": "vllm", "dest_path": str(dest)}
    await simulate.run_download(task, on_progress, on_log, asyncio.Event())
    assert seen[-1][0] == seen[-1][1] > 0
    assert (dest / "config.json").is_file() and (dest / "model.safetensors").is_file()
    assert any("国内镜像" in m for m in logs)


@pytest.mark.asyncio
async def test_simulated_download_honours_pause_and_resumes(demo_env):
    calls = {"n": 0}

    async def pausing(done, total, speed):
        calls["n"] += 1
        if calls["n"] > 3:
            raise DownloadPaused()

    task = {"name": "Qwen/Qwen3-8B", "source": "auto", "target": "vllm", "dest_path": ""}
    with pytest.raises(DownloadPaused):
        await simulate.run_download(task, pausing, _noop, asyncio.Event())
    resumed = []

    async def record(done, total, speed):
        resumed.append(done)
        raise DownloadPaused()

    task["progress_bytes"] = 5 * 1024**3
    with pytest.raises(DownloadPaused):
        await simulate.run_download(task, record, _noop, asyncio.Event())
    assert resumed[0] == 5 * 1024**3  # continues from the stored offset


@pytest.mark.asyncio
async def test_gated_model_fails_with_actionable_message(demo_env):
    task = {"name": "meta-llama/Llama-3.3-70B-Instruct", "source": "auto", "target": "vllm"}
    with pytest.raises(RuntimeError, match="HF_TOKEN"):
        await simulate.run_download(task, _noop, _noop, asyncio.Event())


def test_simulated_deployments_lifecycle(demo_env):
    from app.main import create_app

    with TestClient(create_app()) as client:
        auth = _login(client)
        r = client.post(
            "/api/deployments",
            headers=auth,
            json={"engine": "vllm", "model": "hf/Qwen/Qwen3-0.6B", "port": 8010},
        )
        assert r.status_code == 202, r.text
        dep_id = r.json()["id"]
        glm = client.post(
            "/api/deployments",
            headers=auth,
            json={"engine": "vllm", "model": "hf/THUDM/glm-4-9b-chat", "port": 8011},
        ).json()["id"]
        for _ in range(100):
            states = {d["id"]: d for d in client.get("/api/deployments", headers=auth).json()}
            if states[dep_id]["status"] == "running" and states[glm]["status"] == "failed":
                break
            asyncio.run(asyncio.sleep(0.05))
        assert states[dep_id]["status"] == "running"
        assert "信任远程代码" in states[glm]["message"]
        chat = client.post(
            f"/api/deployments/{dep_id}/chat",
            headers=auth,
            json={"messages": [{"role": "user", "content": "用一句话介绍你自己"}]},
        ).json()
        assert "Qwen/Qwen3-0.6B" in chat["content"] and chat["usage"]["completion_tokens"] > 0
        logs = client.get(f"/api/deployments/{dep_id}/logs", headers=auth).json()["logs"]
        assert "vLLM API server" in logs
        assert client.post(f"/api/deployments/{dep_id}/stop", headers=auth).json()["status"] == (
            "stopped"
        )


def test_demo_mode_is_off_by_default(monkeypatch, tmp_path):
    from app.main import create_app

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    with TestClient(create_app()) as client:
        assert client.get("/api/demo").json() == {"demo": False}
    assert not Path(tmp_path / "models" / "hf").exists()
