"""Deployment lifecycle: launch, monitor, stop, delete, logs, chat test.

Engines
-------
* ``vllm`` — one container per deployment, created through the Docker Engine
  API: only that model's directory mounted read-only, GPUs via device requests,
  an OpenAI-compatible endpoint published on ``DEPLOY_BIND:<port>`` and guarded
  by a per-deployment API key. A container starts with ``restart: no`` so a
  crashing model fails fast (instead of crash-looping in "starting" while Docker
  keeps reporting it as running); once healthy it is switched to
  ``unless-stopped`` and keeps serving while dlmodel itself restarts or upgrades.
  Launches interrupted by such a restart are resumed at startup, and state is
  reconciled from Docker on every monitor tick under the per-deployment lock, so
  the monitor never overrides a user's stop / restart.
* ``ollama`` — the bundled (or external) Ollama already serves every model it
  has; deploying one keeps it loaded (``keep_alive=-1``) and re-loads it after
  Ollama restarts, so the first request never pays the cold-load cost.

Statuses: ``pending`` → ``pulling`` (image) → ``starting`` → ``running``;
``unhealthy`` (running but failing health checks), ``stopped``, ``failed``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import socket
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx

from app.config import get_settings
from app.deploy import store, vllm_auth
from app.deploy.docker_client import DockerClient, DockerError, DockerUnavailable
from app.deploy.spec import (
    CONTAINER_PORT,
    DeploymentCreate,
    build_vllm_container,
    container_name,
    default_served_name,
    host_model_dir,
    model_dir_parts,
)
from app.downloaders.progress import format_bytes

logger = logging.getLogger(__name__)

ACTIVE = ("pending", "pulling", "starting", "running", "unhealthy")
_MONITOR_SEC = 10.0
_READY_POLL_SEC = 3.0
_RELOAD_WINDOW_SEC = 600.0  # Ollama: give up after this many reloads in this window
_RELOAD_LIMIT = 3
BUSY = ("pending", "pulling", "starting")
_clock = time.monotonic  # patchable without touching asyncio's own clock
_PORT_RANGE = range(8001, 8100)
_HTTP_TIMEOUT = httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=5.0)

# Log substrings → actionable hints (shown instead of a raw stack trace).
_FAILURE_HINTS = (
    (
        "could not select device driver",
        "Docker 未启用 NVIDIA GPU：请在宿主机安装 NVIDIA Container Toolkit 并重启 Docker",
    ),
    ("no cuda gpus are available", "容器内看不到 GPU：检查 GPU 设置与 NVIDIA Container Toolkit"),
    ("cuda out of memory", "显存不足：调低「显存占用比例」或「最大上下文长度」，或增加 GPU"),
    ("out of memory", "显存 / 内存不足：调低「显存占用比例」或「最大上下文长度」"),
    ("max_model_len", "上下文长度超出模型或显存上限：调低「最大上下文长度」"),
    ("trust_remote_code", "该模型需要执行仓库自带代码：在高级选项中勾选「信任远程代码」"),
    ("port is already allocated", "端口已被占用：换一个端口重新部署"),
    ("address already in use", "端口已被占用：换一个端口重新部署"),
    ("no such image", "镜像不存在：检查 vLLM 镜像地址"),
    ("unauthorized", "镜像仓库需要登录：先在宿主机 docker login，或改用公开镜像"),
)


def failure_hint(text: str) -> str | None:
    lowered = text.lower()
    for needle, hint in _FAILURE_HINTS:
        if needle in lowered:
            return hint
    return None


def new_api_key() -> str:
    return f"sk-dlm-{secrets.token_urlsafe(24)}"


def public_view(dep: dict, *, include_key: bool = False) -> dict:
    key = dep.get("api_key") or ""
    view = {
        k: dep.get(k)
        for k in (
            "id",
            "name",
            "engine",
            "model",
            "served_name",
            "port",
            "status",
            "message",
            "config",
            "created_at",
            "updated_at",
        )
    }
    view["api_key_set"] = bool(key)
    view["api_key_preview"] = f"{key[:7]}…{key[-4:]}" if key else ""
    if include_key:
        view["api_key"] = key
    return view


@dataclass
class HostEnv:
    """Where the model volume lives on the Docker host, and which network to join."""

    host_model_root: str | None
    network: str | None
    in_container: bool
    detail: str = ""


async def discover_host_env(client: DockerClient, model_root: str) -> HostEnv:
    override = (os.environ.get("DEPLOY_HOST_MODEL_ROOT") or "").strip()
    me = await client.inspect_container(socket.gethostname())
    if me is None:
        if _in_container() and not override:
            # Guessing here would bind-mount the *container* path on the host.
            return HostEnv(
                None,
                None,
                True,
                "无法识别 dlmodel 自身容器（hostname 被修改？），请设置 DEPLOY_HOST_MODEL_ROOT",
            )
        # dlmodel runs directly on the host: its own paths are host paths.
        root = override or str(Path(model_root).resolve())
        return HostEnv(root, None, False)
    root = override or None
    wanted = PurePosixPath(model_root.replace("\\", "/"))
    for mount in me.get("Mounts") or []:
        if PurePosixPath(mount.get("Destination", "")) == wanted and mount.get("Source"):
            root = root or mount["Source"]
    networks = list(((me.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    network = next((n for n in networks if n not in ("bridge", "host", "none")), None)
    detail = "" if root else f"未找到 {model_root} 的宿主机挂载，请设置 DEPLOY_HOST_MODEL_ROOT"
    return HostEnv(root, network, True, detail)


def _in_container() -> bool:
    return Path("/.dockerenv").exists()


class DeploymentManager:
    def __init__(self) -> None:
        self._jobs: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._failures: dict[str, int] = {}
        self._reloads: dict[str, list[float]] = {}
        self._monitor: asyncio.Task | None = None
        self._env: HostEnv | None = None
        self._create_lock = asyncio.Lock()  # port choice + insert must be atomic
        self._auth_lock = asyncio.Lock()  # one writer for the shared auth module

    # ---- service lifecycle --------------------------------------------------

    async def start(self) -> None:
        """Resume launches a previous process left half-way, then monitor."""
        from app.routes.settings import effective_settings

        try:
            settings = await effective_settings()
            for dep in await store.list_all():
                if dep["status"] in BUSY:
                    self._spawn(dep["id"], settings, resume=True)
        except Exception as exc:  # never block startup on deployments
            logger.warning("deployment resume skipped: %s", exc)
        self._monitor = asyncio.create_task(self._monitor_loop(), name="deploy-monitor")

    async def stop(self) -> None:
        tasks = [t for t in [self._monitor, *self._jobs.values()] if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._jobs.clear()

    def _lock(self, dep_id: str) -> asyncio.Lock:
        return self._locks.setdefault(dep_id, asyncio.Lock())

    # ---- environment --------------------------------------------------------

    async def capabilities(self) -> dict:
        settings = get_settings()
        result = {
            "docker": False,
            "docker_detail": "",
            "gpu_runtime": None,
            "vllm_image": settings.vllm_image,
            "public_host": settings.deploy_public_host or "",
            "ollama_port": settings.ollama_port,
            "host_model_root": None,
        }
        try:
            async with DockerClient() as client:
                info = await client.info()
                env = await self._host_env(client, refresh=True)
        except DockerUnavailable as exc:
            result["docker_detail"] = str(exc)
            return result
        except DockerError as exc:
            result["docker_detail"] = f"Docker 返回错误：{exc}"
            return result
        runtimes = info.get("Runtimes") or {}
        result["gpu_runtime"] = "nvidia" in runtimes or "nvidia" in str(
            info.get("CDISpecDirs", "")
        )
        result["docker"] = env.host_model_root is not None
        result["docker_detail"] = env.detail
        result["host_model_root"] = env.host_model_root
        return result

    async def _host_env(self, client: DockerClient, *, refresh: bool = False) -> HostEnv:
        if self._env is None or refresh:
            self._env = await discover_host_env(client, get_settings().model_root)
        return self._env

    async def endpoint(self, dep: dict, settings: dict) -> str:
        """Base URL this process can reach the deployment at (not the public one)."""
        if dep["engine"] == "ollama":
            return settings["ollama_base_url"].rstrip("/")
        env = self._env
        if env is not None and env.network:
            return f"http://{container_name(dep['id'], dep['served_name'])}:{CONTAINER_PORT}"
        if env is not None and env.in_container and dep.get("container_id"):
            # Default bridge network: names do not resolve, container IPs do.
            async with DockerClient() as client:
                info = await client.inspect_container(dep["container_id"])
            ip = ((info or {}).get("NetworkSettings") or {}).get("IPAddress")
            if ip:
                return f"http://{ip}:{CONTAINER_PORT}"
        bind = get_settings().deploy_bind
        host = "127.0.0.1" if bind in ("", "0.0.0.0", "::") else bind
        return f"http://{host}:{dep['port']}"

    # ---- create -------------------------------------------------------------

    async def create(self, body: DeploymentCreate, *, queue, settings: dict) -> dict:
        model_root = get_settings().model_root
        if body.engine == "vllm":
            org, repo = model_dir_parts(body.model)
            local = Path(model_root) / "hf" / org / repo
            if not (local / "config.json").is_file():
                raise ValueError("模型目录不完整（缺少 config.json），请先在模型库确认下载完成")
            if queue is not None and queue.is_dest_busy(str(local)):
                raise ValueError("该模型仍在下载中，完成后再部署")
            caps = await self.capabilities()
            if not caps["docker"]:
                raise ValueError(
                    "vLLM 部署需要 Docker 管理权限："
                    + (caps["docker_detail"] or "未启用")
                    + "（启用方法见 README「模型部署」）"
                )
        else:
            from app.services_ollama import ollama_list_models

            names = {m.get("name") for m in await ollama_list_models(settings["ollama_base_url"])}
            if body.model not in names:
                raise ValueError("Ollama 中没有该模型，请先在「下载」页拉取")

        async with self._create_lock:
            dep = await self._insert_new(body)
        self._spawn(dep["id"], settings)
        return dep

    async def _insert_new(self, body: DeploymentCreate) -> dict:
        existing = await store.list_all()
        if body.engine == "ollama" and any(
            d["engine"] == "ollama" and d["model"] == body.model for d in existing
        ):
            # Two rows for one Ollama model fight: stopping one unloads the other.
            raise ValueError("该 Ollama 模型已有部署，请直接使用或先删除原部署")
        port = body.port
        if body.engine == "vllm":
            used = {d["port"] for d in existing if d["engine"] == "vllm" and d.get("port")}
            if port is None:
                port = next((p for p in _PORT_RANGE if p not in used), None)
                if port is None:
                    raise ValueError("8001–8099 端口已用完，请手动指定端口")
            elif port in used:
                raise ValueError(f"端口 {port} 已被其他部署使用")
        else:
            port = int(get_settings().ollama_port)

        served = body.served_name or default_served_name(body.engine, body.model)
        config = body.model_dump(exclude={"engine", "model", "name", "served_name", "port"})
        if body.engine == "vllm":
            config["image"] = body.image or get_settings().vllm_image
        dep = {
            "name": body.name or served,
            "engine": body.engine,
            "model": body.model,
            "served_name": served,
            "port": port,
            "config": config,
            "api_key": new_api_key() if body.engine == "vllm" else "",
            "status": "pending",
            "message": "等待启动",
        }
        dep["id"] = await store.insert(dep)
        return dep

    # ---- actions ------------------------------------------------------------

    def _spawn(self, dep_id: str, settings: dict, *, resume: bool = False) -> None:
        old = self._jobs.get(dep_id)
        if old and not old.done():
            return
        task = asyncio.create_task(
            self._launch(dep_id, settings, resume=resume), name=f"deploy-{dep_id[:8]}"
        )
        self._jobs[dep_id] = task

        def _done(t: asyncio.Task, i: str = dep_id) -> None:
            if self._jobs.get(i) is t:
                self._jobs.pop(i, None)

        task.add_done_callback(_done)

    async def start_deployment(self, dep_id: str, settings: dict) -> None:
        dep = await self._require(dep_id)
        job = self._jobs.get(dep_id)
        if dep["status"] in BUSY and job and not job.done():
            return  # already launching
        self._reloads.pop(dep_id, None)
        await store.update(dep_id, status="pending", message="等待启动")
        self._spawn(dep_id, settings)

    async def stop_deployment(self, dep_id: str, settings: dict) -> None:
        await self._require(dep_id)
        await self._cancel_job(dep_id)
        async with self._lock(dep_id):
            dep = await self._require(dep_id)  # re-read: the launch may have set it
            note = "已停止"
            if dep["engine"] == "vllm":
                ref = dep.get("container_id") or container_name(dep_id, dep["served_name"])
                try:
                    async with DockerClient() as client:
                        await client.stop_container(ref)
                except (DockerUnavailable, DockerError) as exc:
                    # The launch job is already cancelled: leaving a busy status
                    # would relaunch it at the next dlmodel start. An already
                    # stopped / failed row keeps its state.
                    if dep["status"] not in ("stopped", "failed"):
                        await store.update(
                            dep_id, status="failed", message=f"停止失败：{exc}（容器可能仍在运行）"
                        )
                    raise
            else:
                try:
                    await self._ollama_unload(dep, settings)
                except Exception as exc:
                    # Ollama down: nothing is loaded. Record the user's intent anyway
                    # so the monitor does not reload it when Ollama comes back.
                    note = f"已停止（未能通知 Ollama 卸载：{exc.__class__.__name__}）"
            await store.update(dep_id, status="stopped", message=note)
            self._reloads.pop(dep_id, None)
            self._failures.pop(dep_id, None)

    async def restart_deployment(self, dep_id: str, settings: dict) -> None:
        await self.stop_deployment(dep_id, settings)
        await self.start_deployment(dep_id, settings)

    async def delete_deployment(self, dep_id: str, settings: dict) -> None:
        await self._require(dep_id)
        await self._cancel_job(dep_id)
        async with self._lock(dep_id):
            dep = await self._require(dep_id)
            if dep["engine"] == "vllm":
                ref = dep.get("container_id") or container_name(dep_id, dep["served_name"])
                try:
                    async with DockerClient() as client:
                        await client.remove_container(ref)
                except DockerUnavailable as exc:
                    if dep.get("container_id"):
                        await store.update(
                            dep_id, status="failed", message=f"删除失败：{exc}（稍后重试删除）"
                        )
                        raise
            else:
                try:
                    await self._ollama_unload(dep, settings)
                except Exception:  # Ollama down: nothing is loaded anyway
                    pass
            await store.delete(dep_id)
        self._locks.pop(dep_id, None)
        self._failures.pop(dep_id, None)
        self._reloads.pop(dep_id, None)

    async def logs(self, dep_id: str, tail: int = 200) -> str:
        dep = await self._require(dep_id)
        if dep["engine"] != "vllm":
            return (
                "Ollama 部署共用 Ollama 服务，"
                "请查看 Ollama 服务日志（docker compose logs ollama）。"
            )
        if not dep.get("container_id"):
            return dep.get("message") or "容器尚未创建"
        async with DockerClient() as client:
            return await client.logs(dep["container_id"], tail=tail)

    async def chat(self, dep_id: str, settings: dict, body: dict) -> dict:
        dep = await self._require(dep_id)
        if dep["status"] not in ("running", "unhealthy"):
            raise ValueError("部署尚未就绪，等待状态变为「运行中」后再测试")
        payload = {
            "model": dep["served_name"] if dep["engine"] == "vllm" else dep["model"],
            "messages": body["messages"],
            "max_tokens": body.get("max_tokens", 256),
            "temperature": body.get("temperature", 0.7),
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {dep['api_key']}"} if dep.get("api_key") else {}
        url = f"{await self.endpoint(dep, settings)}/v1/chat/completions"
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=5.0)) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise RuntimeError("推理超时（180 秒）：可调小最大生成长度后重试") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"无法连接部署服务：{exc.__class__.__name__}") from exc
        elapsed = time.monotonic() - started
        if resp.status_code >= 400:
            try:
                data = resp.json()
                detail = data.get("error") or data.get("message") or resp.text
            except (ValueError, AttributeError):
                detail = resp.text
            if isinstance(detail, dict):
                detail = detail.get("message") or str(detail)
            raise RuntimeError(f"推理失败（HTTP {resp.status_code}）：{str(detail)[:300]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError("部署服务返回的不是有效 JSON") from exc
        choice = (data.get("choices") or [{}])[0]
        usage = data.get("usage") or {}
        completion = usage.get("completion_tokens")
        return {
            "content": (choice.get("message") or {}).get("content", ""),
            "finish_reason": choice.get("finish_reason"),
            "usage": usage,
            "latency_ms": round(elapsed * 1000),
            "tokens_per_sec": round(completion / elapsed, 1) if completion and elapsed else None,
        }

    async def _require(self, dep_id: str) -> dict:
        dep = await store.get(dep_id)
        if dep is None:
            raise LookupError("部署不存在")
        return dep

    async def _cancel_job(self, dep_id: str) -> None:
        job = self._jobs.pop(dep_id, None)
        if job and not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    # ---- launch ---------------------------------------------------------------

    async def _launch(self, dep_id: str, settings: dict, *, resume: bool = False) -> None:
        try:
            async with self._lock(dep_id):
                dep = await self._require(dep_id)
                if dep["status"] not in BUSY:
                    return  # stopped / deleted while this job waited for the lock
                if dep["engine"] == "vllm":
                    await self._launch_vllm(dep, settings, resume=resume)
                else:
                    await self._launch_ollama(dep, settings)
        except asyncio.CancelledError:
            raise
        except LookupError:
            return  # deleted meanwhile
        except Exception as exc:
            logger.warning("deployment %s failed: %s", dep_id, exc)
            message = str(exc)
            hint = failure_hint(message)
            text = f"{hint}（{message[:200]}）" if hint and hint not in message else message[:500]
            await self._halt_container(dep_id)
            try:
                await store.update(dep_id, status="failed", message=text)
            except Exception:
                pass

    async def _halt_container(self, dep_id: str) -> None:
        """A failed launch must not keep a container burning the GPU (logs stay)."""
        dep = await store.get(dep_id)
        if not dep or dep["engine"] != "vllm" or not dep.get("container_id"):
            return
        try:
            async with DockerClient() as client:
                await client.stop_container(dep["container_id"], timeout=5)
        except Exception:
            pass

    async def _launch_vllm(self, dep: dict, settings: dict, *, resume: bool = False) -> None:
        dep_id = dep["id"]
        image = dep["config"].get("image") or get_settings().vllm_image
        async with DockerClient() as client:
            env = await self._host_env(client, refresh=True)
            if resume and dep.get("container_id"):
                info = await client.inspect_container(dep["container_id"])
                if info and (info.get("State") or {}).get("Running"):
                    # dlmodel restarted while the model was loading: keep waiting.
                    await store.update(dep_id, status="starting", message="继续等待模型加载…")
                    await self._wait_ready(client, dep, settings)
                    return
            if env.host_model_root is None:
                raise RuntimeError(env.detail or "无法确定模型目录的宿主机路径")
            if not await client.image_exists(image):
                await self._pull(client, dep_id, image)
            name = container_name(dep_id, dep["served_name"])
            # Recreate from the stored config every time: settings may have changed.
            for ref in {dep.get("container_id"), name} - {None, ""}:
                await client.remove_container(ref)
            spec = build_vllm_container(
                deployment=dep,
                image=image,
                host_model_dir=host_model_dir(env.host_model_root, dep["model"]),
                bind_ip=get_settings().deploy_bind,
                network=env.network,
                host_auth_dir=await self._auth_module_dir(env),
            )
            container_id = await client.create_container(name, spec)
            await store.update(
                dep_id,
                container_id=container_id,
                status="starting",
                message="容器已创建，正在加载模型…",
            )
            dep["container_id"] = container_id
            try:
                await client.start_container(container_id)
            except DockerError as exc:
                raise RuntimeError(f"容器启动失败：{exc}") from exc
            await self._wait_ready(client, dep, settings)

    async def _auth_module_dir(self, env: HostEnv) -> str:
        """Write the auth middleware under MODEL_ROOT; return its host path."""
        local = Path(get_settings().model_root) / vllm_auth.RELATIVE_DIR
        target = local / f"{vllm_auth.MODULE_NAME}.py"

        def _write() -> None:
            local.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.read_text(encoding="utf-8") == vllm_auth.MODULE_SOURCE:
                return
            # Unique temp name: concurrent launches must not replace each other's file.
            tmp = local / f".{vllm_auth.MODULE_NAME}.{secrets.token_hex(6)}.tmp"
            tmp.write_text(vllm_auth.MODULE_SOURCE, encoding="utf-8")
            os.replace(tmp, target)

        try:
            async with self._auth_lock:
                await asyncio.to_thread(_write)
        except OSError as exc:
            raise RuntimeError(
                f"无法写入鉴权模块 {target}（{exc.strerror or exc}）：模型目录需对 web 可写"
            ) from exc
        return str(PurePosixPath(env.host_model_root) / vllm_auth.RELATIVE_DIR)

    async def _pull(self, client: DockerClient, dep_id: str, image: str) -> None:
        await store.update(dep_id, status="pulling", message=f"正在拉取镜像 {image}…")
        layers: dict[str, tuple[int, int]] = {}
        last = 0.0
        async for event in client.pull_image(image):
            detail = event.get("progressDetail") or {}
            layer = event.get("id")
            if layer and detail.get("total"):
                layers[layer] = (int(detail.get("current") or 0), int(detail["total"]))
            elif layer and event.get("status") in (
                "Download complete",
                "Pull complete",
                "Already exists",
            ):
                done = layers.get(layer)
                if done:
                    layers[layer] = (done[1], done[1])
            now = time.monotonic()
            if layers and now - last >= 2.0:
                last = now
                current = sum(c for c, _ in layers.values())
                total = sum(t for _, t in layers.values())
                pct = current * 100 // total if total else 0
                await store.update(
                    dep_id,
                    message=(
                        f"正在拉取镜像 {pct}%（{format_bytes(current)} / {format_bytes(total)}）"
                    ),
                )

    async def _wait_ready(self, client: DockerClient, dep: dict, settings: dict) -> None:
        dep_id = dep["id"]
        started = _clock()
        deadline = started + max(60, int(get_settings().deploy_ready_timeout))
        while True:
            try:
                info = await client.inspect_container(dep["container_id"])
            except DockerUnavailable:
                # A slow / restarting daemon is not a model failure: retry until
                # the deadline instead of failing a launch that may still succeed.
                if _clock() > deadline:
                    raise
                await asyncio.sleep(_READY_POLL_SEC)
                continue
            if info is None:
                raise RuntimeError("容器已被删除")
            state = info.get("State") or {}
            # Docker keeps Running=true while it backs off between restarts.
            crashed = state.get("Restarting") or int(info.get("RestartCount") or 0) > 0
            if not state.get("Running") or crashed:
                tail = await client.logs(dep["container_id"], tail=40)
                hint = failure_hint(tail) or "模型服务启动失败，请查看「运行日志」"
                raise RuntimeError(f"{hint}（退出码 {state.get('ExitCode')}）")
            url = f"{await self.endpoint(dep, settings)}/health"
            if await _healthy(url):
                # Healthy: from now on Docker restarts it with the host / daemon.
                try:
                    await client.update_container(
                        dep["container_id"], {"RestartPolicy": {"Name": "unless-stopped"}}
                    )
                except DockerError as exc:
                    logger.warning("restart policy update failed for %s: %s", dep_id, exc)
                elapsed = int(_clock() - started)
                await store.update(
                    dep_id, status="running", message=f"已就绪（加载用时 {elapsed} 秒）"
                )
                self._failures.pop(dep_id, None)
                return
            now = _clock()
            if now > deadline:
                raise RuntimeError(
                    f"模型加载超时（{int(now - started)} 秒仍未就绪），"
                    "请查看「运行日志」；大模型可调大 DEPLOY_READY_TIMEOUT"
                )
            await store.update(dep_id, message=f"正在加载模型…已用时 {int(now - started)} 秒")
            await asyncio.sleep(_READY_POLL_SEC)

    async def _launch_ollama(self, dep: dict, settings: dict) -> None:
        await store.update(dep["id"], status="starting", message="正在把模型加载到 Ollama…")
        keep = -1 if dep["config"].get("keep_alive", True) else "30m"
        base = settings["ollama_base_url"].rstrip("/")
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=5.0)) as client:
                resp = await client.post(
                    f"{base}/api/generate",
                    json={"model": dep["model"], "prompt": "", "keep_alive": keep, "stream": False},
                )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"无法连接 Ollama：{exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("error", resp.text)
            except (ValueError, AttributeError):
                detail = resp.text
            raise RuntimeError(f"Ollama 加载失败：{str(detail)[:300]}")
        elapsed = int(time.monotonic() - started)
        note = "常驻显存" if keep == -1 else "空闲 30 分钟后释放"
        await store.update(
            dep["id"], status="running", message=f"已就绪（加载用时 {elapsed} 秒，{note}）"
        )

    async def _ollama_unload(self, dep: dict, settings: dict) -> None:
        base = settings["ollama_base_url"].rstrip("/")
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.post(
                f"{base}/api/generate",
                json={"model": dep["model"], "keep_alive": 0, "stream": False},
            )
            resp.raise_for_status()

    # ---- monitor --------------------------------------------------------------

    async def _monitor_loop(self) -> None:
        from app.routes.settings import effective_settings

        while True:
            try:
                await self.reconcile(await effective_settings())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the monitor die
                logger.warning("deploy monitor tick failed: %s", exc)
            await asyncio.sleep(_MONITOR_SEC)

    async def reconcile(self, settings: dict) -> None:
        deps = [d for d in await store.list_all() if d["status"] in ("running", "unhealthy")]
        deps = [d for d in deps if d["id"] not in self._jobs]
        if not deps:
            return
        if any(d["engine"] == "ollama" for d in deps):
            loaded = await self._ollama_loaded(settings)
        else:
            loaded = None
        try:
            async with DockerClient() as client:
                await self._host_env(client)
                for dep in deps:
                    await self._reconcile_safely(dep["id"], settings, client, loaded)
        except DockerUnavailable:
            # Docker gone: vLLM rows keep their last known state; Ollama still checks.
            for dep in deps:
                if dep["engine"] == "ollama":
                    await self._reconcile_safely(dep["id"], settings, None, loaded)

    async def _reconcile_safely(self, dep_id, settings, client, loaded) -> None:
        """One deployment's failure must not stop the others from being checked."""
        try:
            await self._reconcile_one(dep_id, settings, client, loaded)
        except DockerUnavailable:
            raise
        except Exception as exc:
            logger.warning("deploy monitor: %s check failed: %s", dep_id, exc)

    async def _reconcile_one(self, dep_id, settings, client, loaded) -> None:
        lock = self._lock(dep_id)
        if lock.locked() or dep_id in self._jobs:
            return  # a user action or launch owns it right now
        async with lock:
            dep = await store.get(dep_id)  # re-read under the lock: may be stopped by now
            if not dep or dep["status"] not in ("running", "unhealthy"):
                return
            if dep["engine"] == "vllm":
                if client is not None:
                    await self._reconcile_vllm(dep, settings, client)
            else:
                await self._reconcile_ollama(dep, settings, loaded)

    async def _reconcile_vllm(self, dep: dict, settings: dict, client: DockerClient) -> None:
        info = await client.inspect_container(dep.get("container_id") or "-")
        if info is None:
            await store.update(
                dep["id"],
                status="failed",
                message="容器已不存在（可能被手动删除），点「启动」重新创建",
            )
            return
        state = info.get("State") or {}
        if not state.get("Running"):
            await store.update(
                dep["id"],
                status="stopped",
                message=f"容器已停止（{state.get('Status', 'exited')}）",
            )
            return
        ok = not state.get("Restarting") and await _healthy(
            f"{await self.endpoint(dep, settings)}/health"
        )
        if ok:
            self._failures.pop(dep["id"], None)
            if dep["status"] != "running":
                await store.update(dep["id"], status="running", message="已恢复")
            return
        count = self._failures.get(dep["id"], 0) + 1
        self._failures[dep["id"]] = count
        if count >= 3 and dep["status"] != "unhealthy":
            await store.update(
                dep["id"], status="unhealthy", message="健康检查连续失败，请查看日志"
            )

    async def _ollama_loaded(self, settings: dict) -> set[str] | None:
        base = settings["ollama_base_url"].rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                resp = await client.get(f"{base}/api/ps")
                resp.raise_for_status()
                models = [m for m in resp.json().get("models") or [] if isinstance(m, dict)]
            return {m.get("name") for m in models} | {m.get("model") for m in models}
        except Exception:  # bad URL, non-JSON, odd payload: treat as unreachable
            return None

    async def _reconcile_ollama(self, dep: dict, settings: dict, loaded) -> None:
        if loaded is None:
            if dep["status"] != "unhealthy":
                await store.update(dep["id"], status="unhealthy", message="无法连接 Ollama 服务")
            return
        if dep["model"] in loaded:
            if dep["status"] != "running":
                await store.update(dep["id"], status="running", message="已恢复")
            return
        if not dep["config"].get("keep_alive", True):
            await store.update(
                dep["id"], status="stopped", message="空闲超时已释放，点「启动」重新加载"
            )
            return
        now = time.monotonic()
        recent = [t for t in self._reloads.get(dep["id"], []) if now - t < _RELOAD_WINDOW_SEC]
        if len(recent) >= _RELOAD_LIMIT:
            # Usually two resident models that do not fit in VRAM together and keep
            # evicting each other: stop the tug of war and say why.
            await store.update(
                dep["id"],
                status="failed",
                message=(
                    "模型反复被 Ollama 卸载（显存可能不足以同时常驻多个模型），"
                    "已停止自动重新加载"
                ),
            )
            self._reloads.pop(dep["id"], None)
            return
        self._reloads[dep["id"]] = [*recent, now]
        await store.update(
            dep["id"], status="pending", message="Ollama 中模型已被卸载，正在自动重新加载"
        )
        self._spawn(dep["id"], settings)


async def _healthy(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.get(url)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False
