import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_admin
from app.config import get_settings
from app.db import list_tasks_by_status
from app.deploy import store as deployment_store
from app.deploy.spec import model_dir_parts
from app.library import delete_model, scan_hf_library
from app.paths import disk_error_to_message, hf_model_dir

router = APIRouter()


def _same_model(deployed: str, name: str) -> bool:
    try:
        return model_dir_parts(deployed) == model_dir_parts(name)
    except ValueError:
        return False


@router.get("/api/models")
async def list_models(_: None = Depends(require_admin)) -> list[dict]:
    # rglob + stat over a large library would stall the event loop (and with it
    # the progress API and the health check): walk it in a worker thread.
    return await asyncio.to_thread(scan_hf_library, get_settings().model_root)


@router.delete("/api/models/{model_id:path}")
async def remove_model(
    model_id: str, request: Request, _: None = Depends(require_admin)
) -> dict:
    settings = get_settings()
    parts = model_id.strip("/").split("/")
    if len(parts) == 3 and parts[0] == "hf":
        name = f"{parts[1]}/{parts[2]}"
        try:
            expected = str(hf_model_dir(settings.model_root, name))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Paused counts too: its partial files are what a resume continues from.
        for task in await list_tasks_by_status("queued", "running", "paused"):
            if task.get("dest_path") == expected or (
                task.get("name") == name and task.get("target") == "vllm"
            ):
                raise HTTPException(
                    status_code=409,
                    detail="该模型有未完成的下载任务，请先取消任务再删除",
                )
        # A cancelled ModelScope download can keep writing from its SDK thread
        # for a while; deleting under it would leave a half-written directory.
        if request.app.state.queue.is_dest_busy(expected):
            raise HTTPException(
                status_code=409,
                detail="后台仍有下载线程在写入该目录，请稍后再删除",
            )
        # A deployment mounts this directory: deleting it would pull the weights
        # out from under a serving (or restartable) container.
        for dep in await deployment_store.list_all():
            if dep["engine"] == "vllm" and _same_model(dep["model"], name):
                raise HTTPException(
                    status_code=409,
                    detail=f"该模型已部署为「{dep['name']}」，请先在部署页删除该部署",
                )
    try:
        await asyncio.to_thread(delete_model, settings.model_root, model_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="模型未找到") from exc
    except OSError as exc:
        detail = disk_error_to_message(exc, model_id) or f"删除失败：{exc.strerror or exc}"
        raise HTTPException(status_code=409, detail=detail) from exc
    return {"ok": True}
