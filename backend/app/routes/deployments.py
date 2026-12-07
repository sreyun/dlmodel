import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.auth import require_admin
from app.deploy import store
from app.deploy.docker_client import DockerError, DockerUnavailable
from app.deploy.manager import public_view
from app.deploy.spec import DeploymentCreate
from app.routes.settings import effective_settings

router = APIRouter()


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(system|user|assistant)$")
    content: str = Field(max_length=32_000)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=50)
    max_tokens: int = Field(default=256, ge=1, le=8192)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)


def _manager(request: Request):
    return request.app.state.deployments


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, DockerUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, DockerError):
        return HTTPException(status_code=502, detail=f"Docker：{exc}")
    return HTTPException(status_code=502, detail=str(exc))


@router.get("/api/deployments/capabilities")
async def capabilities(request: Request, _: None = Depends(require_admin)) -> dict:
    return await _manager(request).capabilities()


@router.get("/api/deployments")
async def list_deployments(_: None = Depends(require_admin)) -> list[dict]:
    return [public_view(d) for d in await store.list_all()]


@router.post("/api/deployments", status_code=202)
async def create_deployment(
    body: DeploymentCreate, request: Request, _: None = Depends(require_admin)
) -> dict:
    try:
        dep = await _manager(request).create(
            body,
            queue=getattr(request.app.state, "queue", None),
            settings=await effective_settings(),
        )
    except (ValueError, DockerUnavailable, DockerError) as exc:
        raise _http_error(exc) from exc
    except (RuntimeError, httpx.HTTPError) as exc:  # e.g. Ollama unreachable
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return public_view(dep, include_key=True)


@router.get("/api/deployments/{dep_id}")
async def get_deployment(dep_id: str, _: None = Depends(require_admin)) -> dict:
    dep = await store.get(dep_id)
    if dep is None:
        raise HTTPException(status_code=404, detail="部署不存在")
    return public_view(dep, include_key=True)


async def _act(request: Request, dep_id: str, action: str) -> dict:
    manager = _manager(request)
    settings = await effective_settings()
    try:
        await getattr(manager, f"{action}_deployment")(dep_id, settings)
    except Exception as exc:
        raise _http_error(exc) from exc
    dep = await store.get(dep_id)
    return public_view(dep) if dep else {"ok": True}


@router.post("/api/deployments/{dep_id}/start")
async def start_deployment(dep_id: str, request: Request, _: None = Depends(require_admin)) -> dict:
    return await _act(request, dep_id, "start")


@router.post("/api/deployments/{dep_id}/stop")
async def stop_deployment(dep_id: str, request: Request, _: None = Depends(require_admin)) -> dict:
    return await _act(request, dep_id, "stop")


@router.post("/api/deployments/{dep_id}/restart")
async def restart_deployment(
    dep_id: str, request: Request, _: None = Depends(require_admin)
) -> dict:
    return await _act(request, dep_id, "restart")


@router.delete("/api/deployments/{dep_id}")
async def delete_deployment(
    dep_id: str, request: Request, _: None = Depends(require_admin)
) -> dict:
    return await _act(request, dep_id, "delete")


@router.get("/api/deployments/{dep_id}/logs")
async def deployment_logs(
    dep_id: str,
    request: Request,
    tail: int = Query(200, ge=10, le=2000),
    _: None = Depends(require_admin),
) -> dict:
    try:
        return {"logs": await _manager(request).logs(dep_id, tail=tail)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/api/deployments/{dep_id}/chat")
async def deployment_chat(
    dep_id: str, body: ChatRequest, request: Request, _: None = Depends(require_admin)
) -> dict:
    try:
        return await _manager(request).chat(dep_id, await effective_settings(), body.model_dump())
    except Exception as exc:
        raise _http_error(exc) from exc
