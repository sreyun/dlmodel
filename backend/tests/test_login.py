"""Username / password login (session tokens) and its compatibility with ADMIN_TOKEN."""

import time

import pytest
from fastapi.testclient import TestClient

STRONG_PW = "S3cure-Pass-for-tests"
STRONG_TOKEN = "k3Jd9-fP0qLz_strong-random-01"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_USERNAME", "ops")
    monkeypatch.setenv("ADMIN_PASSWORD", STRONG_PW)
    monkeypatch.setenv("ADMIN_TOKEN", "")
    from app.main import create_app

    return TestClient(create_app())


def _login(client, username="ops", password=STRONG_PW):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def test_login_returns_session_that_authorizes_api(client):
    r = _login(client)
    assert r.status_code == 200
    body = r.json()
    assert body["username"] == "ops"
    assert body["token"].startswith("s1.")
    assert body["expires_at"] > time.time()
    auth = {"Authorization": f"Bearer {body['token']}"}
    assert client.post("/api/auth/verify", headers=auth).status_code == 200


@pytest.mark.parametrize(
    "username,password", [("ops", "wrong-password"), ("admin", STRONG_PW), ("", STRONG_PW)]
)
def test_login_rejects_bad_credentials(client, username, password):
    r = _login(client, username, password)
    assert r.status_code in (401, 422)
    assert "token" not in r.text


def test_tampered_or_foreign_session_is_rejected(client):
    token = _login(client).json()["token"]
    prefix, payload, sig = token.split(".")
    forged = f"{prefix}.{payload}.{sig[:-2]}AA"
    assert client.post(
        "/api/auth/verify", headers={"Authorization": f"Bearer {forged}"}
    ).status_code == 401


def test_password_change_invalidates_sessions(client, monkeypatch):
    token = _login(client).json()["token"]
    monkeypatch.setenv("ADMIN_PASSWORD", "Another-Strong-Pass-2")
    r = client.post("/api/auth/verify", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_expired_session_is_rejected(client, monkeypatch):
    import app.auth as auth

    token = _login(client).json()["token"]
    real = time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + 400 * 3600)
    r = client.post("/api/auth/verify", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_session_key_persists_across_app_instances(client, monkeypatch, tmp_path):
    import app.auth as auth

    token = _login(client).json()["token"]
    auth._session_keys.clear()  # simulate a process restart: key re-read from disk
    from app.main import create_app

    other = TestClient(create_app())
    r = other.post("/api/auth/verify", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert (tmp_path / "data" / "session.key").stat().st_size == 32


def test_login_failures_are_rate_limited(client):
    for _ in range(20):
        _login(client, password="nope-nope")
    assert _login(client).status_code == 429


def test_admin_token_still_works_and_is_the_password_without_admin_password(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.setenv("ADMIN_TOKEN", STRONG_TOKEN)
    from app.main import create_app

    client = TestClient(create_app())
    assert client.post(
        "/api/auth/verify", headers={"Authorization": f"Bearer {STRONG_TOKEN}"}
    ).status_code == 200
    r = client.post("/api/auth/login", json={"username": "admin", "password": STRONG_TOKEN})
    assert r.status_code == 200
    session = r.json()["token"]
    assert client.post(
        "/api/auth/verify", headers={"Authorization": f"Bearer {session}"}
    ).status_code == 200


# --- startup checks (ALLOW_INSECURE_ADMIN off) ---


def _check(monkeypatch, **env):
    from app.auth import assert_admin_auth_safe

    monkeypatch.delenv("ALLOW_INSECURE_ADMIN", raising=False)
    for key in ("ADMIN_PASSWORD", "ADMIN_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert_admin_auth_safe()


def test_startup_accepts_strong_password_alone(monkeypatch):
    _check(monkeypatch, ADMIN_PASSWORD=STRONG_PW)


@pytest.mark.parametrize(
    "password", ["short", "password123", "change-me-to-a-strong-password"]
)
def test_startup_refuses_weak_or_placeholder_password(monkeypatch, password):
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        _check(monkeypatch, ADMIN_PASSWORD=password)


def test_startup_refuses_no_credentials(monkeypatch):
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        _check(monkeypatch)


def test_weak_token_is_disabled_when_password_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    _check(monkeypatch, ADMIN_PASSWORD=STRONG_PW, ADMIN_TOKEN="changeme")
    from app.auth import token_auth_enabled

    assert token_auth_enabled() is False
    from app.main import create_app

    client = TestClient(create_app())
    assert client.post(
        "/api/auth/verify", headers={"Authorization": "Bearer changeme"}
    ).status_code == 401


def test_valid_session_is_not_locked_out_by_others_failures(client):
    token = _login(client).json()["token"]
    for _ in range(25):  # someone behind the same IP hammers bad tokens
        client.post("/api/auth/verify", headers={"Authorization": "Bearer junk"})
    ok = client.post("/api/auth/verify", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    bad = client.post("/api/auth/verify", headers={"Authorization": "Bearer junk"})
    assert bad.status_code == 429  # brute force on non-session credentials stays limited


def test_logout_revokes_all_sessions(client):
    a = _login(client).json()["token"]
    b = _login(client).json()["token"]
    r = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {a}"})
    assert r.status_code == 200
    for tok in (a, b):
        assert client.post(
            "/api/auth/verify", headers={"Authorization": f"Bearer {tok}"}
        ).status_code == 401
    fresh = _login(client).json()["token"]
    assert client.post(
        "/api/auth/verify", headers={"Authorization": f"Bearer {fresh}"}
    ).status_code == 200


def test_signature_with_stray_characters_is_rejected(client):
    token = _login(client).json()["token"]
    prefix, payload, sig = token.split(".")
    assert client.post(
        "/api/auth/verify", headers={"Authorization": f"Bearer {prefix}.{payload}.{sig}!!"}
    ).status_code == 401


def test_session_prefixed_static_token_is_refused_at_startup(monkeypatch):
    with pytest.raises(RuntimeError):
        _check(monkeypatch, ADMIN_TOKEN="s1.my-handpicked-token-123")
