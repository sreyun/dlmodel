import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.auth import assert_admin_auth_safe, ensure_session_key
from app.config import get_settings
from app.db import init_db
from app.deploy.manager import DeploymentManager
from app.queue import DownloadQueue
from app.routes.auth import router as auth_router
from app.routes.bundles import router as bundles_router
from app.routes.deployments import router as deployments_router
from app.routes.downloads import router as downloads_router
from app.routes.models import router as models_router
from app.routes.services import router as services_router
from app.routes.settings import apply_sqlite_overrides
from app.routes.settings import router as settings_router
from app.routes.sync import router as sync_router

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND_DIR = Path(os.environ.get("FRONTEND_DIR") or (_REPO_ROOT / "frontend"))
logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _warn_if_model_root_misconfigured(model_root: Path, host_model_root: str | None) -> None:
    """MODEL_ROOT is the in-container mount point; HOST_MODEL_ROOT is the host dir.

    Users commonly put the host directory they want into MODEL_ROOT. With the
    compose mounts following MODEL_ROOT that no longer loses files, but they land
    in HOST_MODEL_ROOT (default ./data/models) instead — say so loudly.
    """
    if not Path("/.dockerenv").exists():
        return
    if host_model_root:
        logger.info("模型保存位置：宿主机 %s（容器内 %s）", host_model_root, model_root)
    if model_root.as_posix() != "/models":
        logger.warning(
            "MODEL_ROOT=%s 是容器内路径，不决定宿主机保存位置：模型实际保存在宿主机 "
            "HOST_MODEL_ROOT=%s。若想保存到 %s，请设置 HOST_MODEL_ROOT=%s 并把 "
            "MODEL_ROOT 改回 /models",
            model_root,
            host_model_root or "./data/models",
            model_root,
            model_root,
        )


def _warn_if_model_root_unmounted(model_root: Path) -> None:
    """Inside Docker, MODEL_ROOT must be a volume mount or models never reach the host.

    The classic mistake is setting ``MODEL_ROOT`` to a *host* path in ``.env``: the
    container then writes into its own ephemeral filesystem (and aria2, in another
    container, into yet another one). Host paths belong in ``HOST_MODEL_ROOT``.
    """
    if not Path("/.dockerenv").exists():
        return
    try:
        mounted = os.path.ismount(model_root.resolve())
    except OSError:
        return
    if not mounted:
        logger.warning(
            "MODEL_ROOT=%s 不是挂载卷：下载的模型不会出现在宿主机上，容器重建即丢失。"
            "宿主机目录请设置 HOST_MODEL_ROOT，MODEL_ROOT 保持容器内路径（默认 /models）",
            model_root,
        )


def _warn_if_aria2_secret_weak(secret: str | None) -> None:
    """Every container on the compose network can drive aria2's RPC (and so write
    any file under the model volume) with its secret; a default one is public."""
    value = (secret or "").strip().lower()
    if not value or value in {"dlmodel", "secret", "aria2"} or "change-me" in value:
        logger.warning(
            "ARIA2_RPC_SECRET 为空或仍是默认值：同一 Docker 网络内的容器可借 aria2 RPC "
            "向模型卷写任意文件，请在 .env 中改为唯一随机值（并同步重建 aria2）"
        )


def _warn_if_token_goes_to_mirror(endpoint: str | None, token: str | None) -> None:
    """HF_TOKEN is sent as a Bearer header to HF_ENDPOINT, which defaults to a
    third-party mirror: say so instead of leaking it silently."""
    if not (token or "").strip():
        return
    host = (urlparse(endpoint or "").hostname or "").lower()
    if host and host != "huggingface.co" and not host.endswith(".huggingface.co"):
        logger.warning(
            "已配置 HF_TOKEN，且 HF_ENDPOINT=%s 不是官方 huggingface.co：Token 会随请求发往该镜像。"
            "不信任该镜像时请改用官方地址，或只在下载 gated 模型时临时配置 Token",
            endpoint,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _configure_logging()
    assert_admin_auth_safe()
    settings = get_settings()
    data_dir = Path(settings.data_dir)
    model_root = Path(settings.model_root)
    data_dir.mkdir(parents=True, exist_ok=True)
    model_root.mkdir(parents=True, exist_ok=True)
    ensure_session_key()
    _warn_if_model_root_unmounted(model_root)
    _warn_if_model_root_misconfigured(model_root, settings.host_model_root)
    _warn_if_aria2_secret_weak(settings.aria2_rpc_secret)
    _warn_if_token_goes_to_mirror(settings.hf_endpoint, settings.hf_token)
    db_path = data_dir / "app.db"
    await init_db(str(db_path))
    from app import demo

    if demo.enabled():
        from app.demo.seed import reset_demo

        await reset_demo()  # before the queue starts: seeded queued / running rows go live
        logger.warning("DEMO_MODE：已重置为模拟数据，下载 / 部署 / 推送均为仿真")
    await apply_sqlite_overrides()
    settings = get_settings()
    queue = DownloadQueue(concurrency=settings.download_concurrency)
    if demo.enabled():
        from app.demo.deploy import DemoDeploymentManager
        from app.demo.simulate import run_download

        queue._run_download = run_download  # same signature, no network
        deployments = DemoDeploymentManager()
    else:
        deployments = DeploymentManager()
    app.state.queue = queue
    await queue.start()
    app.state.deployments = deployments
    await deployments.start()
    from app.sync.jobs import SyncService

    sync = SyncService()
    app.state.sync = sync
    queue.sync = sync  # downloads can fetch "via overseas" through it
    await sync.start()
    from app.offline.service import BundleService

    bundles = BundleService()
    bundles.sync = sync
    app.state.bundles = bundles
    await bundles.start()
    logger.info(
        "dlmodel ready data_dir=%s model_root=%s db=%s",
        data_dir,
        model_root,
        db_path,
    )
    try:
        yield
    finally:
        # Deployment containers keep serving (restart: unless-stopped); only the
        # monitor / launch coroutines of this process stop here.
        await bundles.stop()
        await sync.stop()
        await deployments.stop()
        await queue.stop()
        logger.info("dlmodel shutdown complete")


def create_app() -> FastAPI:
    app = FastAPI(title="dlmodel", lifespan=lifespan)

    @app.middleware("http")
    async def _revalidate_ui_assets(request, call_next):
        # The SPA files have stable names (/app.js): without this, browsers cache
        # them heuristically and keep running the old UI after an upgrade (seen
        # in testing: a stale app.js silently skipped the new server-side logout).
        # no-cache still uses the cache, but revalidates via ETag on every load.
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.include_router(auth_router)
    app.include_router(settings_router)
    app.include_router(downloads_router)
    app.include_router(models_router)
    app.include_router(services_router)
    app.include_router(deployments_router)
    app.include_router(sync_router)
    app.include_router(bundles_router)
    app.mount("/", StaticFiles(directory=_FRONTEND_DIR, html=True), name="static")
    return app


app = create_app()
