from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import (
    _client_key,
    _rate_limited,
    _record_failure,
    check_credentials,
    issue_session,
    require_admin,
    rotate_session_key,
)

router = APIRouter()


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=512)


@router.get("/api/health")
async def health() -> dict:
    """Unauthenticated liveness probe for Docker/K8s healthchecks."""
    return {"ok": True, "service": "dlmodel"}


@router.get("/api/demo")
async def demo_info() -> dict:
    """Public: lets the login page offer one-click demo access (demo mode only)."""
    from app import demo
    from app.config import get_settings

    if not demo.enabled():
        return {"demo": False}
    settings = get_settings()
    return {
        "demo": True,
        "username": (settings.admin_username or "admin").strip(),
        "password": (settings.admin_password or "").strip(),
    }


@router.post("/api/auth/login")
async def login(body: LoginRequest, request: Request) -> dict:
    """Exchange ADMIN_USERNAME / ADMIN_PASSWORD for a session token."""
    key = _client_key(request)
    if _rate_limited(key):
        raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")
    if not check_credentials(body.username, body.password):
        _record_failure(key)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    username = body.username.strip()
    token, expires_at = issue_session(username)
    return {"token": token, "expires_at": expires_at, "username": username}


@router.post("/api/auth/logout")
async def logout(_: None = Depends(require_admin)) -> dict:
    """Server-side logout. Single-admin app: rotating the signing key signs out
    every browser at once (and any stolen session token with them)."""
    from app import demo

    if demo.enabled():
        # Shared public demo account: one visitor signing out must not sign
        # everybody else out. The browser drops its own token.
        return {"ok": True}
    rotate_session_key()
    return {"ok": True}


@router.post("/api/auth/verify")
async def verify(_: None = Depends(require_admin)) -> dict:
    return {"ok": True}
