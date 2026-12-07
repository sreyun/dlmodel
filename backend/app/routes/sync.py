import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.auth import require_admin
from app.config import get_settings
from app.sync import jobs
from app.sync.backends import BackendError
from app.sync.refs import KINDS

router = APIRouter()


class SyncRequest(BaseModel):
    kind: str = Field(pattern="^(image|ollama|hf|file)$")
    ref: str = Field(min_length=1, max_length=512)


async def require_sync_access(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> None:
    """Admin session / ADMIN_TOKEN, or the narrow SYNC_API_TOKEN edges use."""
    token = (get_settings().sync_api_token or "").strip()
    given = (authorization or "").removeprefix("Bearer ").strip()
    if len(token) >= 16 and given and hmac.compare_digest(given.encode(), token.encode()):
        return
    await require_admin(request, authorization)


def _service(request: Request) -> jobs.SyncService:
    return request.app.state.sync


@router.get("/api/sync/capabilities")
async def capabilities(request: Request, _: None = Depends(require_sync_access)) -> dict:
    return {**_service(request).capabilities(), "kinds": list(KINDS)}


@router.get("/api/sync/jobs")
async def list_sync_jobs(
    limit: int = Query(100, ge=1, le=500), _: None = Depends(require_sync_access)
) -> list[dict]:
    return await jobs.list_jobs(limit)


@router.post("/api/sync/jobs", status_code=202)
async def submit_sync_job(
    body: SyncRequest, request: Request, _: None = Depends(require_sync_access)
) -> dict:
    try:
        return await _service(request).submit(body.kind, body.ref.strip(), origin="api")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/sync/jobs/{job_id}")
async def get_sync_job(job_id: str, _: None = Depends(require_sync_access)) -> dict:
    job = await jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    return job


@router.post("/api/sync/jobs/{job_id}/refresh")
async def refresh_sync_job(job_id: str, request: Request, _: None = Depends(require_admin)) -> dict:
    job = await jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    return await _service(request).refresh(job)


@router.post("/api/sync/jobs/{job_id}/cancel")
async def cancel_sync_job(
    job_id: str, request: Request, _: None = Depends(require_sync_access)
) -> dict:
    job = await _service(request).cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    return job


@router.delete("/api/sync/jobs/{job_id}")
async def delete_sync_job(job_id: str, _: None = Depends(require_admin)) -> dict:
    job = await jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    if job["status"] in jobs.ACTIVE:
        raise HTTPException(status_code=409, detail="进行中的同步任务请先取消")
    await jobs.delete(job_id)
    return {"ok": True}
