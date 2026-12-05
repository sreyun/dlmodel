"""Regression tests for the issues found in the 2026-12 full review."""

import asyncio
import json
import logging

import pytest
import respx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx import Response

from app.db import get_task, init_db, insert_task
from app.library import delete_model
from app.models_schema import DownloadCreate
from app.paths import parse_model_name
from app.queue import DownloadQueue

# --- paths: "." segments collapse in pathlib and widened deletes / dest dirs ---


@pytest.mark.parametrize("model_id", ["hf/./.", "hf/org/.", "hf/./repo", "hf//repo"])
def test_delete_model_rejects_dot_segments(tmp_path, model_id):
    repo = tmp_path / "hf" / "org" / "repo"
    repo.mkdir(parents=True)
    (repo / "w.bin").write_bytes(b"1")
    with pytest.raises(ValueError):
        delete_model(str(tmp_path), model_id)
    assert (repo / "w.bin").exists()


@pytest.mark.parametrize("name", ["org/.", "./repo", "."])
def test_parse_model_name_rejects_dot_segments(name):
    with pytest.raises(ValueError):
        parse_model_name(name)


def test_delete_api_dot_segment_is_400_and_keeps_library(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    repo = tmp_path / "models" / "hf" / "org" / "repo"
    repo.mkdir(parents=True)
    from app.main import create_app

    with TestClient(create_app()) as client:
        r = client.delete(
            "/api/models/hf/org/%2E", headers={"Authorization": "Bearer secret"}
        )
    assert r.status_code in (400, 404)
    assert repo.exists()


# --- auth ---


def test_env_example_placeholder_token_is_refused(monkeypatch):
    from app.auth import assert_admin_token_safe

    monkeypatch.delenv("ALLOW_INSECURE_ADMIN", raising=False)
    monkeypatch.setenv("ADMIN_TOKEN", "change-me-to-a-long-random-string")
    with pytest.raises(RuntimeError):
        assert_admin_token_safe()
    monkeypatch.setenv("ADMIN_TOKEN", "k3Jd9-fP0qLz_strong-random-01")
    assert_admin_token_safe()


def test_non_ascii_bearer_is_401_not_500(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    from app.main import create_app

    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.post(
        "/api/auth/verify", headers={"Authorization": "Bearer caf\xe9".encode("latin-1")}
    )
    assert r.status_code == 401


def test_admin_token_trailing_space_still_logs_in(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret ")
    from app.main import create_app

    client = TestClient(create_app())
    r = client.post("/api/auth/verify", headers={"Authorization": "Bearer secret"})
    assert r.status_code == 200


# --- settings / notify ---


def test_ipv4_mapped_metadata_address_is_rejected():
    from app.routes.settings import _validate_url

    with pytest.raises(HTTPException):
        _validate_url("ollama_base_url", "http://[::ffff:169.254.169.254]/")


@pytest.mark.asyncio
@respx.mock
async def test_webhook_http_error_does_not_leak_the_secret_url():
    from app.notify import send_robot_message

    url = "https://oapi.dingtalk.com/robot/send?access_token=SUPERSECRET"
    respx.post(url).mock(return_value=Response(500))
    with pytest.raises(RuntimeError) as info:
        await send_robot_message("dingtalk", url, "hi")
    assert "SUPERSECRET" not in str(info.value)
    assert "500" in str(info.value)


@pytest.mark.asyncio
@respx.mock
async def test_ollama_models_non_json_is_friendly_error():
    from app.services_ollama import ollama_list_models

    respx.get("http://ollama:11434/api/tags").mock(return_value=Response(200, text="<html>"))
    with pytest.raises(RuntimeError, match="JSON"):
        await ollama_list_models("http://ollama:11434")


# --- ollama pull must see "success" ---


@pytest.mark.asyncio
@respx.mock
async def test_ollama_pull_stream_closed_without_success_fails():
    from app.downloaders.ollama import download_ollama

    body = json.dumps({"status": "pulling abc", "total": 10, "completed": 5}) + "\n"
    respx.post("http://ollama:11434/api/pull").mock(return_value=Response(200, text=body))

    async def noop(*a):
        pass

    with pytest.raises(RuntimeError, match="中断"):
        await download_ollama("m", "http://ollama:11434", on_progress=noop, on_log=noop)


# --- queue ---


@pytest.mark.asyncio
async def test_stale_queue_entry_cannot_claim_a_running_task(tmp_path, monkeypatch):
    """Pause+resume of a queued task leaves two _pending entries: only one run."""
    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    runs = 0
    release = asyncio.Event()

    async def fake_run(task, on_progress, on_log, cancelled):
        nonlocal runs
        runs += 1
        await release.wait()
        await on_progress(10, 10, 0)

    q = DownloadQueue(concurrency=2)
    q._run_download = fake_run  # type: ignore
    await q.start()  # startup recovery runs here; the queue is empty afterwards
    tid = await insert_task(
        {"name": "org/m", "source": "huggingface", "target": "vllm", "status": "queued",
         "dest_path": str(tmp_path / "models" / "hf" / "org" / "m"), "message": ""}
    )
    # Two entries for the same queued id, as a pause+resume used to leave behind.
    await q._pending.put(tid)
    await q._pending.put(tid)
    for _ in range(40):
        row = await get_task(tid)
        if row["status"] == "running":
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)  # give the duplicate entry time to be picked up
    assert runs == 1
    assert (await get_task(tid))["status"] == "running"
    release.set()
    for _ in range(40):
        if (await get_task(tid))["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    await q.stop()
    assert (await get_task(tid))["status"] == "completed"


@pytest.mark.asyncio
async def test_retry_waits_for_previous_run_to_wind_down(tmp_path, monkeypatch):
    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    q = DownloadQueue(concurrency=1)
    q._live_runs["t1"] = 0

    async def finish_later():
        await asyncio.sleep(0.2)
        q._live_runs.pop("t1", None)

    waiter = asyncio.create_task(finish_later())
    await q._await_previous_run("t1")  # returns once the old run is gone
    await waiter
    q._live_runs["t2"] = 0
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    with pytest.raises(ValueError, match="收尾"):
        await q._await_previous_run("t2")


_real_sleep = asyncio.sleep


async def _instant_sleep(_delay):
    await _real_sleep(0)


@pytest.mark.asyncio
async def test_retry_rejected_when_a_sibling_task_is_active(tmp_path, monkeypatch):
    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    old = await insert_task(
        {"name": "org/m", "source": "huggingface", "target": "vllm", "status": "failed",
         "dest_path": "", "message": ""}
    )
    await insert_task(
        {"name": "org/m", "source": "huggingface", "target": "vllm", "status": "queued",
         "dest_path": "", "message": ""}
    )
    q = DownloadQueue(concurrency=1)
    with pytest.raises(ValueError, match="同名"):
        await q.retry(old)
    assert (await get_task(old))["status"] == "failed"


@pytest.mark.asyncio
async def test_concurrent_enqueue_creates_one_task(tmp_path, monkeypatch):
    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    q = DownloadQueue(concurrency=1)
    payload = DownloadCreate(name="org/m", source="huggingface", target="vllm")
    results = await asyncio.gather(
        q.enqueue(payload), q.enqueue(payload), return_exceptions=True
    )
    assert sum(isinstance(r, str) for r in results) == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1


@pytest.mark.asyncio
async def test_resize_down_up_with_busy_high_worker_keeps_concurrency(tmp_path, monkeypatch):
    """resize(3) -> resize(1) while worker 2 is busy -> resize(2) must end with 2."""
    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    q = DownloadQueue(concurrency=3)
    await q.start()
    # Pretend slot 2 is busy: it stays alive until we release it.
    busy = asyncio.Event()

    async def busy_worker():
        await busy.wait()

    for w in list(q._workers):
        if q._worker_ids[w] == 2:
            w.cancel()
    await asyncio.sleep(0)
    fake = asyncio.create_task(busy_worker())
    q._workers = [w for w in q._workers if not w.done()] + [fake]
    q._worker_ids[fake] = 2

    await q.resize(1)
    await q.resize(2)
    slots = sorted(q._worker_ids[w] for w in q._workers if not w.done())
    assert 0 in slots and 1 in slots  # a real worker holds every slot < concurrency
    busy.set()
    await asyncio.sleep(0)
    await q.stop()


@pytest.mark.asyncio
async def test_finished_aria2_gids_are_dropped_from_tracking():
    from unittest.mock import AsyncMock, MagicMock

    from app.queue import _GidTrackingAria2

    client = MagicMock()
    client.add_uri = AsyncMock(return_value="g1")
    client.tell_status = AsyncMock(return_value={"status": "complete"})
    gids: list[str] = []
    tracked = _GidTrackingAria2(client, gids)
    await tracked.add_uri(["u"], out_dir="d", out_name="f", connections=1)
    assert gids == ["g1"]
    await tracked.tell_status("g1")
    assert gids == []


# --- startup warnings ---


def test_weak_aria2_secret_warns(caplog):
    from app.main import _warn_if_aria2_secret_weak

    with caplog.at_level(logging.WARNING):
        _warn_if_aria2_secret_weak("dlmodel")
    assert "ARIA2_RPC_SECRET" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _warn_if_aria2_secret_weak("u7Q2-random-unique-secret")
    assert caplog.text == ""


@pytest.mark.asyncio
@respx.mock
async def test_webhook_redirect_is_not_reported_as_delivered():
    from app.notify import send_robot_message

    url = "https://oapi.dingtalk.com/robot/send?access_token=T"
    respx.post(url).mock(return_value=Response(302, headers={"Location": "https://x"}))
    with pytest.raises(RuntimeError, match="302"):
        await send_robot_message("dingtalk", url, "hi")


def test_placeholder_check_is_prefix_not_substring(monkeypatch):
    from app.auth import assert_admin_auth_safe

    monkeypatch.delenv("ALLOW_INSECURE_ADMIN", raising=False)
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("ADMIN_PASSWORD", "exchange-meeting-room-42")
    assert_admin_auth_safe()  # contains "change-me" but is not the placeholder
    monkeypatch.setenv("ADMIN_PASSWORD", "change-me-to-a-strong-password")
    with pytest.raises(RuntimeError):
        assert_admin_auth_safe()


def test_host_path_in_model_root_warns_with_the_fix(monkeypatch, caplog):
    from pathlib import Path

    import app.main as main_mod

    real_exists = Path.exists
    monkeypatch.setattr(
        Path,
        "exists",
        lambda self: self.as_posix() == "/.dockerenv" or real_exists(self),
    )
    with caplog.at_level(logging.INFO):
        main_mod._warn_if_model_root_misconfigured(Path("/mnt/big/models"), "./data/models")
    assert "HOST_MODEL_ROOT=/mnt/big/models" in caplog.text.replace("\\", "/")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        main_mod._warn_if_model_root_misconfigured(Path("/models"), "./data/models")
    assert caplog.text == ""


def test_ui_assets_are_revalidated_after_upgrades(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    from app.main import create_app

    client = TestClient(create_app())
    for path in ("/", "/app.js", "/styles.css"):
        r = client.get(path)
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-cache"
    assert "cache-control" not in client.get("/api/health").headers
