"""Offline bundle API (离线包): export, import, upload, download."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import demo
from app.auth import require_admin
from app.config import get_settings
from app.offline import bundle as bdl
from app.offline import service

router = APIRouter()
# Download links carry their own short-lived signature (a browser download
# cannot send the Bearer header); the key never leaves this process.
_LINK_KEY = secrets.token_bytes(32)
_LINK_TTL = 600


class ExportItem(BaseModel):
    kind: str = Field(pattern="^(image|ollama|hf|file)$")
    ref: str = Field(min_length=1, max_length=512)


class ExportRequest(BaseModel):
    items: list[ExportItem] = Field(min_length=1, max_length=200)
    name: str | None = Field(default=None, max_length=128)
    sync_missing: bool = True


class ImportRequest(BaseModel):
    file: str = Field(max_length=128)
    to: list[str] = Field(min_length=1, max_length=2)


def _svc(request: Request) -> service.BundleService:
    svc = getattr(request.app.state, "bundles", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="离线包服务未启动")
    return svc


def _no_demo() -> None:
    if demo.enabled():
        raise HTTPException(status_code=403, detail="演示模式不支持导出 / 导入离线包")


def _path(name: str):
    try:
        return service.bundle_path(name)
    except bdl.BundleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _sign(name: str, exp: int) -> str:
    return hmac.new(_LINK_KEY, f"{name}\n{exp}".encode(), hashlib.sha256).hexdigest()


@router.get("/api/bundles")
async def list_bundles(_: None = Depends(require_admin)) -> dict:
    settings = get_settings()
    host_root = (settings.host_model_root or settings.model_root).rstrip("/")
    return {
        "dir": f"{host_root}/bundles",
        "files": service.list_files(),
        "jobs": await service.list_jobs(),
    }


@router.get("/api/bundles/files/{name}")
async def inspect_bundle(name: str, _: None = Depends(require_admin)) -> dict:
    path = _path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="离线包不存在")
    try:
        return {"name": name, **bdl.summary(await bdl.open_bundle(path))}
    except bdl.BundleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/bundles/export", status_code=202)
async def export_bundle(
    body: ExportRequest, request: Request, _: None = Depends(require_admin)
) -> dict:
    _no_demo()
    try:
        return await _svc(request).export(
            [(item.kind, item.ref.strip()) for item in body.items], body.name, body.sync_missing
        )
    except (ValueError, bdl.BundleError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/bundles/import", status_code=202)
async def import_bundle(
    body: ImportRequest, request: Request, _: None = Depends(require_admin)
) -> dict:
    _no_demo()
    _path(body.file)
    try:
        return await _svc(request).import_(body.file, body.to)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="离线包不存在") from exc
    except (ValueError, bdl.BundleError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/bundles/upload", status_code=201)
async def upload_bundle(name: str, request: Request, _: None = Depends(require_admin)) -> dict:
    """Stream a bundle into the bundle directory (large ones: copy the file there instead)."""
    _no_demo()
    path = _path(name)
    if path.exists():
        raise HTTPException(status_code=409, detail=f"{name} 已存在")
    part = path.with_name(path.name + ".part")
    size = 0
    try:
        with part.open("wb") as fh:
            async for chunk in request.stream():
                fh.write(chunk)
                size += len(chunk)
        try:
            await bdl.open_bundle(part)  # reject anything that is not a bundle right away
        except bdl.BundleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    return {"name": name, "size": size}


@router.post("/api/bundles/files/{name}/link")
async def download_link(name: str, _: None = Depends(require_admin)) -> dict:
    path = _path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="离线包不存在")
    exp = int(time.time()) + _LINK_TTL
    return {"url": f"/api/bundles/download/{name}?exp={exp}&sig={_sign(name, exp)}"}


@router.get("/api/bundles/download/{name}")
async def download_bundle(name: str, exp: int, sig: str) -> FileResponse:
    path = _path(name)
    if exp < time.time() or not hmac.compare_digest(sig, _sign(name, exp)):
        raise HTTPException(status_code=403, detail="下载链接无效或已过期，请重新获取")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="离线包不存在")
    return FileResponse(path, media_type="application/x-tar", filename=name)


@router.delete("/api/bundles/files/{name}")
async def delete_bundle(name: str, _: None = Depends(require_admin)) -> dict:
    path = _path(name)
    busy = [
        j
        for j in await service.list_jobs(1000)
        if j["file"] == name and j["status"] in service.ACTIVE
    ]
    if busy:
        raise HTTPException(status_code=409, detail="该离线包正在导出或导入，先取消任务")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="离线包不存在")
    path.unlink()
    return {"ok": True}


@router.post("/api/bundles/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request, _: None = Depends(require_admin)) -> dict:
    job = await _svc(request).cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.delete("/api/bundles/jobs/{job_id}")
async def delete_job(job_id: str, _: None = Depends(require_admin)) -> dict:
    job = await service.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job["status"] in service.ACTIVE:
        raise HTTPException(status_code=409, detail="任务进行中，先取消")
    await service.delete(job_id)
    return {"ok": True}
