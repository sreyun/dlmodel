"""Admin authentication.

Two credentials are accepted on every protected endpoint as ``Authorization:
Bearer <value>``:

* a **session token** issued by ``POST /api/auth/login`` for the configured
  ``ADMIN_USERNAME`` / ``ADMIN_PASSWORD`` (what the web UI uses), and
* the static ``ADMIN_TOKEN`` (scripts / API clients; also the login password
  when ``ADMIN_PASSWORD`` is not set, so existing deployments keep working).

Session tokens are stateless: ``s1.<payload>.<hmac>``. The HMAC key is a random
per-installation secret stored in ``DATA_DIR/session.key`` mixed with the current
username and password, so changing the password, signing out (key rotation) or
deleting the key file and restarting invalidates every issued session.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from pathlib import Path
from typing import Annotated

from fastapi import Header, HTTPException, Request

from app.config import get_settings

logger = logging.getLogger(__name__)

_WEAK_TOKENS = frozenset(
    {
        "changeme",
        "password",
        "admin",
        "admin123",
        "dlmodel",
        "token",
        "12345678",
    }
)
_WEAK_PASSWORDS = _WEAK_TOKENS | frozenset(
    {
        "123456789",
        "1234567890",
        "password1",
        "password123",
        "admin@123",
        "admin1234",
        "qwerty123",
        "11111111",
        "88888888",
        "abc12345",
    }
)

_PLACEHOLDER_MARKERS = ("change-me", "changeme", "change_me")
_MIN_TOKEN_LEN = 12
_MIN_PASSWORD_LEN = 8
_SESSION_PREFIX = "s1."

# Simple in-memory rate limit for auth failures (per process).
_fail_buckets: dict[str, list[float]] = defaultdict(list)
_FAIL_WINDOW_SEC = 60.0
_FAIL_LIMIT = 20
_MAX_BUCKETS = 10_000

_session_keys: dict[str, bytes] = {}


def _insecure_allowed() -> bool:
    return os.environ.get("ALLOW_INSECURE_ADMIN", "").strip() in {"1", "true", "yes"}


def _is_placeholder(value: str) -> bool:
    # Prefix match: the .env.example values all start with "change-me"; a
    # substring match would refuse passphrases like "exchange-meeting-room-…".
    return value.lower().startswith(_PLACEHOLDER_MARKERS)


def _weak_token(token: str) -> bool:
    return (
        len(token) < _MIN_TOKEN_LEN
        or token.lower() in _WEAK_TOKENS
        or _is_placeholder(token)
        # Bearer values with the session prefix are only ever checked as sessions.
        or token.startswith(_SESSION_PREFIX)
    )


def _weak_password(password: str) -> bool:
    return (
        len(password) < _MIN_PASSWORD_LEN
        or password.lower() in _WEAK_PASSWORDS
        or _is_placeholder(password)
    )


def _admin_password() -> str:
    return (get_settings().admin_password or "").strip()


def _admin_username() -> str:
    return (get_settings().admin_username or "").strip() or "admin"


def token_auth_enabled() -> bool:
    """Whether the static ADMIN_TOKEN is accepted as a credential."""
    token = (get_settings().admin_token or "").strip()
    if not token:
        return False
    return _insecure_allowed() or not _weak_token(token)


def _expected_password() -> str | None:
    password = _admin_password()
    if password:
        return password
    # No password configured: the (strong) ADMIN_TOKEN doubles as the password,
    # so upgrading a token-only deployment never locks its admin out.
    if token_auth_enabled():
        return (get_settings().admin_token or "").strip()
    return None


def assert_admin_auth_safe() -> None:
    """Refuse to start with no usable or an insecure admin credential."""
    if _insecure_allowed():
        return
    password = _admin_password()
    token = (get_settings().admin_token or "").strip()
    if password:
        if _weak_password(password):
            raise RuntimeError(
                f"ADMIN_PASSWORD 过弱或仍是示例占位值（至少 {_MIN_PASSWORD_LEN} 位，"
                "且不能是常见弱口令），请在 .env 中设置强密码。"
            )
        if token and _weak_token(token):
            logger.warning(
                "ADMIN_TOKEN 过短 / 弱口令 / 占位值：已禁用令牌认证，仅允许用户名密码登录"
            )
        return
    if not token:
        raise RuntimeError(
            "未配置管理员凭据：请在 .env 中设置 ADMIN_PASSWORD（用户名为 ADMIN_USERNAME，"
            "默认 admin）。测试环境可设置 ALLOW_INSECURE_ADMIN=1。"
        )
    if len(token) < _MIN_TOKEN_LEN:
        raise RuntimeError(
            "ADMIN_TOKEN 过短（至少 12 位）。建议改用 ADMIN_PASSWORD 登录；"
            "测试环境可设置 ALLOW_INSECURE_ADMIN=1。"
        )
    # Placeholders shipped in .env.example are public: refuse them like weak
    # tokens, otherwise `cp .env.example .env && up` exposes a known token.
    if _weak_token(token):
        raise RuntimeError(
            "ADMIN_TOKEN 使用了不安全的默认值，请在 .env 中设置 ADMIN_PASSWORD 或强随机令牌。"
        )


# Backwards-compatible name (imported by main.py and older tests).
assert_admin_token_safe = assert_admin_auth_safe


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    # validate=True: reject stray characters instead of silently skipping them.
    std = text.translate(str.maketrans("-_", "+/")) + "=" * (-len(text) % 4)
    return base64.b64decode(std, validate=True)


def _session_base_key() -> bytes:
    """Per-installation random secret, created once under DATA_DIR."""
    data_dir = Path(get_settings().data_dir)
    cache_key = str(data_dir.resolve())
    cached = _session_keys.get(cache_key)
    if cached is not None:
        return cached
    path = data_dir / "session.key"
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        key = _write_new_key(path, replace=False)
    if len(key) < 32:
        raise RuntimeError(f"会话密钥文件损坏：{path}（删除后重启即可重新生成）")
    _session_keys[cache_key] = key
    return key


def _write_new_key(path: Path, *, replace: bool) -> bytes:
    """Write a fresh key atomically: a crash or a concurrent first boot can never
    leave (or read) a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    tmp = path.with_name(f".session.key.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)  # atomic, and fails if another process won
            except FileExistsError:
                return path.read_bytes()
            except OSError:  # filesystem without hard links
                if path.exists():
                    return path.read_bytes()
                os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return key


def rotate_session_key() -> None:
    """Sign out every session (server-side logout): new key, old tokens die."""
    data_dir = Path(get_settings().data_dir)
    key = _write_new_key(data_dir / "session.key", replace=True)
    _session_keys[str(data_dir.resolve())] = key


def ensure_session_key() -> None:
    """Create/load the session key at startup so permission problems fail early."""
    _session_base_key()


def _signing_key(username: str, password: str) -> bytes:
    material = f"{username}\0{password}".encode("utf-8", "surrogateescape")
    return hmac.new(_session_base_key(), material, hashlib.sha256).digest()


def issue_session(username: str) -> tuple[str, int]:
    password = _expected_password()
    if password is None:
        raise RuntimeError("未配置管理员密码")
    ttl = max(1, int(get_settings().session_ttl_hours)) * 3600
    expires_at = int(time.time()) + ttl
    payload = _b64(json.dumps({"u": username, "exp": expires_at}).encode())
    signature = hmac.new(
        _signing_key(username, password), payload.encode(), hashlib.sha256
    ).digest()
    return f"{_SESSION_PREFIX}{payload}.{_b64(signature)}", expires_at


def verify_session(token: str) -> bool:
    if not token.startswith(_SESSION_PREFIX):
        return False
    password = _expected_password()
    if password is None:
        return False
    try:
        payload, signature = token[len(_SESSION_PREFIX) :].split(".", 1)
        given = _unb64(signature)
    except (ValueError, TypeError):
        return False
    username = _admin_username()
    expected = hmac.new(
        _signing_key(username, password), payload.encode(), hashlib.sha256
    ).digest()
    # Authenticate before parsing: json.loads on attacker-chosen input could
    # raise (deep nesting -> RecursionError) and turn into an unthrottled 500.
    if not hmac.compare_digest(given, expected):
        return False
    try:
        claims = json.loads(_unb64(payload))
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(claims, dict):
        return False
    if claims.get("u") != username:
        return False
    exp = claims.get("exp")
    return isinstance(exp, int) and exp > time.time()


def _same(a: str, b: str) -> bool:
    # Compare bytes: str compare_digest raises TypeError on non-ASCII input
    # (a 500 that also skipped the failure counter).
    # Hash first so differing lengths take the same time (no length oracle).
    return hmac.compare_digest(
        hashlib.sha256(a.encode("utf-8", "surrogateescape")).digest(),
        hashlib.sha256(b.encode("utf-8", "surrogateescape")).digest(),
    )


def check_credentials(username: str, password: str) -> bool:
    expected_password = _expected_password()
    # Evaluate both comparisons regardless, so timing does not reveal which failed.
    user_ok = _same(username.strip(), _admin_username())
    pass_ok = _same(password, expected_password or secrets.token_hex(16))
    return expected_password is not None and user_ok and pass_ok


def _client_key(request: Request) -> str:
    # Bucket by peer address. Anything the caller chooses (such as the token it
    # presents) would hand every guess a fresh bucket. Behind a reverse proxy,
    # uvicorn fills this from X-Forwarded-For for proxies in FORWARDED_ALLOW_IPS.
    return request.client.host if request.client else "unknown"


def _rate_limited(key: str) -> bool:
    now = time.monotonic()
    recent = [ts for ts in _fail_buckets.get(key, ()) if now - ts < _FAIL_WINDOW_SEC]
    if recent:
        _fail_buckets[key] = recent
    else:
        _fail_buckets.pop(key, None)
    return len(recent) >= _FAIL_LIMIT


def _record_failure(key: str) -> None:
    now = time.monotonic()
    if key not in _fail_buckets and len(_fail_buckets) >= _MAX_BUCKETS:
        # Bound memory under an address spray: drop buckets that have expired,
        # and if every bucket is still fresh, evict the oldest instead of growing.
        for stale in [
            k for k, v in _fail_buckets.items() if now - v[-1] >= _FAIL_WINDOW_SEC
        ]:
            del _fail_buckets[stale]
        while len(_fail_buckets) >= _MAX_BUCKETS:
            oldest = min(_fail_buckets, key=lambda k: _fail_buckets[k][-1])
            del _fail_buckets[oldest]
    _fail_buckets[key].append(now)


def _token_valid(token: str) -> bool:
    if token.startswith(_SESSION_PREFIX):
        return verify_session(token)
    if not token_auth_enabled():
        return False
    return _same(token, (get_settings().admin_token or "").strip())


async def require_admin(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> None:
    key = _client_key(request)
    token = (authorization or "").removeprefix("Bearer ").strip()
    # A valid session token is unforgeable (HMAC), so it skips the failure limiter:
    # otherwise anyone sharing the admin's IP (reverse proxy without
    # FORWARDED_ALLOW_IPS, NAT) could lock the admin out with 20 bad requests a
    # minute. Static tokens and login stay limited, keeping brute force blocked.
    if authorization and authorization.startswith("Bearer ") and verify_session(token):
        return
    if _rate_limited(key):
        raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")
    if not authorization or not authorization.startswith("Bearer "):
        _record_failure(key)
        raise HTTPException(status_code=401, detail="缺少 Bearer 令牌")
    if not token or not _token_valid(token):
        _record_failure(key)
        raise HTTPException(status_code=401, detail="登录已失效或令牌无效")
