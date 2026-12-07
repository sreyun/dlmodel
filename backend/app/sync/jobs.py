"""Sync jobs: one service for both roles.

* ``ROLE=sync`` (scheme B node): jobs run locally through :mod:`app.sync.engine`
  and push into the destination registry (``SYNC_REGISTRY`` or ``SWR_MIRROR``).
  With an upstream configured it works as a cascade (a DMZ gateway in front of
  an intranet Harbor): destination → upstream mirror → upstream sync → origin.
* ``ROLE=edge``: jobs are requests handed to the configured backend (scheme A:
  GitHub Actions, scheme B: a sync node) and observed until the artifact is
  really present in the mirror registry (the source of truth).

Downloads use :meth:`SyncService.relay` to "fetch via overseas" transparently:
request (or join) a sync, wait while reporting progress, then continue from
the mirror.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

import aiosqlite

from app import db
from app.config import get_settings
from app.sync import engine, refs
from app.sync.backends import BackendError, RemoteStatus, build_backend
from app.sync.registry import Registry

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
_MONITOR_SEC = 15.0
_RELAY_POLL_SEC = 10.0
_COLUMNS = (
    "id, kind, ref, target, backend, remote_id, remote_url, status, progress_bytes, "
    "total_bytes, message, origin, created_at, updated_at"
)
_MUTABLE = frozenset(
    {"remote_id", "remote_url", "status", "progress_bytes", "total_bytes", "message", "target"}
)


# ---- store -----------------------------------------------------------------------


async def _insert(job: dict) -> dict:
    now = db._now_iso()
    job = {
        "id": uuid4().hex,
        "remote_id": "",
        "remote_url": "",
        "progress_bytes": 0,
        "total_bytes": None,
        "message": "",
        "origin": "ui",
        "created_at": now,
        "updated_at": now,
        **job,
    }
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(
            f"INSERT INTO sync_jobs ({_COLUMNS}) VALUES ({', '.join('?' * 14)})",
            tuple(job[c.strip()] for c in _COLUMNS.split(",")),
        )
        await conn.commit()
    return job


async def update(job_id: str, **fields) -> None:
    unknown = set(fields) - _MUTABLE
    if unknown:
        raise ValueError(f"非法同步任务字段：{', '.join(sorted(unknown))}")
    fields["updated_at"] = db._now_iso()
    cols = ", ".join(f"{k} = ?" for k in fields)
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(f"UPDATE sync_jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))
        await conn.commit()


async def get(job_id: str) -> dict | None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        row = await (
            await conn.execute("SELECT * FROM sync_jobs WHERE id = ?", (job_id,))
        ).fetchone()
    return dict(row) if row else None


async def list_jobs(limit: int = 200) -> list[dict]:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (
            await conn.execute("SELECT * FROM sync_jobs ORDER BY created_at DESC LIMIT ?", (limit,))
        ).fetchall()
    return [dict(r) for r in rows]


async def _find_active(kind: str, ref: str) -> dict | None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        row = await (
            await conn.execute(
                "SELECT * FROM sync_jobs WHERE kind = ? AND ref = ? "
                "AND status IN ('queued','running') "
                "ORDER BY created_at DESC LIMIT 1",
                (kind, ref),
            )
        ).fetchone()
    return dict(row) if row else None


async def delete(job_id: str) -> None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute("DELETE FROM sync_jobs WHERE id = ?", (job_id,))
        await conn.commit()


# ---- destination / mirror ----------------------------------------------------------


def _split(spec: str) -> tuple[str, str] | None:
    from app.downloaders.swr import parse_mirror

    mirror = parse_mirror(spec)
    return (mirror.registry, mirror.namespace) if mirror else None


def destination_spec() -> tuple[str, str] | None:
    settings = get_settings()
    return _split(settings.sync_registry or settings.swr_mirror)


def _mirror(spec: str):
    from app.downloaders.swr import parse_mirror

    return parse_mirror(spec)


def upstream_spec():
    """The cascade's upstream mirror, or None (unset, or the destination itself)."""
    settings = get_settings()
    upstream = _mirror(settings.sync_upstream_mirror)
    dest = destination_spec()
    if upstream is None or (dest and (upstream.registry, upstream.namespace) == dest):
        return None
    return upstream


def _registry_for(mirror, username, password, ca_file: str = "", setting: str = "") -> Registry:
    import httpx

    from app.downloaders.swr import tls_verify

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15.0, read=300.0, write=300.0, pool=30.0),
        follow_redirects=False,
        verify=tls_verify(ca_file, setting),
    )
    registry = Registry(
        mirror.registry,
        username=username,
        password=password,
        insecure=mirror.insecure,
        client=client,
    )
    registry._owns_client = True
    return registry


def mirror_spec() -> tuple[str, str] | None:
    return _split(get_settings().swr_mirror)


def destination_credentials(registry: str) -> tuple[str | None, str | None]:
    settings = get_settings()
    if settings.sync_registry_username and settings.sync_registry_password:
        return settings.sync_registry_username, settings.sync_registry_password
    if settings.sync_swr_ak and settings.sync_swr_sk:
        from app.sync.swr_api import login_from_aksk

        return login_from_aksk(registry, settings.sync_swr_ak, settings.sync_swr_sk)
    return None, None


async def mirror_has(target: refs.Target) -> bool:
    spec = mirror_spec()
    if spec is None:
        return False
    from app.downloaders.swr import configured_mirror, open_registry

    namespace = spec[1]
    try:
        async with open_registry(configured_mirror()) as registry:
            return bool(await registry.manifest_digest(f"{namespace}/{target.repo}", target.tag))
    except Exception as exc:  # unreachable mirror: "not there" for this check
        logger.info("mirror check failed for %s: %s", target.path, exc)
        return False


def _gb(value: float) -> int:
    return int(float(value) * 1024**3)


# ---- service ---------------------------------------------------------------------


class SyncService:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel: dict[str, asyncio.Event] = {}
        self._monitor: asyncio.Task | None = None
        self._sem: asyncio.Semaphore | None = None

    @property
    def role(self) -> str:
        role = (get_settings().role or "edge").strip().lower()
        return role if role in ("edge", "sync") else "edge"

    async def start(self) -> None:
        self._sem = asyncio.Semaphore(max(1, int(get_settings().sync_concurrency)))
        if self.role == "sync":
            for job in await list_jobs(1000):
                if job["status"] in ACTIVE and job["backend"] == "local":
                    await update(job["id"], status="queued", message="服务重启后重新排队")
                    self._spawn(job["id"])
        self._monitor = asyncio.create_task(self._monitor_loop(), name="sync-monitor")

    async def stop(self) -> None:
        tasks = [t for t in [self._monitor, *self._tasks.values()] if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def capabilities(self) -> dict:
        settings = get_settings()
        info: dict = {
            "role": self.role,
            "mirror": settings.swr_mirror,
            "backend": "local" if self.role == "sync" else (settings.sync_backend or "off"),
            "auto": bool(settings.sync_auto),
            "ready": False,
            "detail": "",
        }
        if self.role == "sync":
            dest = destination_spec()
            user, _ = destination_credentials(dest[0]) if dest else (None, None)
            try:
                upstream = upstream_spec()
            except ValueError:
                upstream = None
            try:
                upstream_backend = build_backend(settings)
                upstream_backend_name = upstream_backend.name if upstream_backend else ""
            except BackendError as exc:
                upstream_backend_name = f"配置错误：{exc}"
            cascade = ["目标仓库"]
            if upstream:
                cascade.append(f"上游镜像 {upstream.registry}/{upstream.namespace}")
            if upstream and upstream_backend_name in ("github", "node"):
                cascade.append(
                    "上游同步（方案 A）" if upstream_backend_name == "github" else "上游同步节点"
                )
            if settings.sync_origin:
                cascade.append("源站")
            info.update(
                destination="/".join(dest) if dest else "",
                ready=bool(dest and user),
                detail=""
                if dest and user
                else "未配置目标仓库凭据（SYNC_REGISTRY_USERNAME/PASSWORD 或 SYNC_SWR_AK/SK）",
                make_public=bool(settings.sync_swr_make_public),
                upstream=f"{upstream.registry}/{upstream.namespace}" if upstream else "",
                upstream_backend=upstream_backend_name,
                origin=bool(settings.sync_origin),
                cascade=cascade,
            )
            return info
        try:
            backend = build_backend(settings)
        except BackendError as exc:
            info["detail"] = str(exc)
            return info
        if backend is None:
            info["detail"] = "未配置同步后端（SYNC_BACKEND=github 或 node）"
            return info
        info["ready"] = True
        info["github_repo"] = settings.sync_github_repo if backend.name == "github" else ""
        info["node_url"] = settings.sync_node_url if backend.name == "node" else ""
        return info

    # ---- requests ----------------------------------------------------------

    async def submit(self, kind: str, raw: str, *, origin: str = "ui") -> dict:
        target = refs.target(kind, raw)
        existing = await _find_active(target.kind, target.ref)
        if existing:
            return existing
        if self.role == "sync":
            job = await _insert(
                {
                    "kind": target.kind,
                    "ref": target.ref,
                    "target": target.path,
                    "backend": "local",
                    "status": "queued",
                    "message": "排队中",
                    "origin": origin,
                }
            )
            self._spawn(job["id"])
            return job
        if await mirror_has(target):
            return await _insert(
                {
                    "kind": target.kind,
                    "ref": target.ref,
                    "target": target.path,
                    "backend": "mirror",
                    "status": "succeeded",
                    "message": "国内镜像已有，无需同步",
                    "origin": origin,
                }
            )
        backend = build_backend(get_settings())
        if backend is None:
            raise BackendError(
                "未配置同步后端：在 .env 设置 SYNC_BACKEND=github（方案 A）或 node（方案 B）"
            )
        submitted = await backend.submit(target)
        return await _insert(
            {
                "kind": target.kind,
                "ref": target.ref,
                "target": target.path,
                "backend": backend.name,
                "remote_id": submitted.remote_id,
                "remote_url": submitted.url,
                "status": "running",
                "message": "已提交，等待同步端处理",
                "origin": origin,
            }
        )

    async def cancel(self, job_id: str) -> dict | None:
        job = await get(job_id)
        if job is None or job["status"] not in ACTIVE:
            return job
        event = self._cancel.get(job_id)
        if event:
            event.set()
        note = "已取消" if job["backend"] == "local" else "已在本地取消跟踪（同步端可能仍在执行）"
        await update(job_id, status="cancelled", message=note)
        return await get(job_id)

    async def refresh(self, job: dict) -> dict:
        """Edge: pull the remote state once; success is confirmed against the mirror."""
        if job["status"] not in ACTIVE or job["backend"] in ("local", "mirror"):
            return job
        target = refs.target(job["kind"], job["ref"])
        try:
            backend = build_backend(get_settings())
            if backend is None or backend.name != job["backend"]:
                status = RemoteStatus("running", "同步后端配置已变化，仅检查镜像仓库")
            else:
                status = await backend.status(job["remote_id"], target)
        except Exception as exc:
            status = RemoteStatus("running", f"暂时无法获取同步状态：{exc}")
        fields: dict = {"message": status.message or job["message"]}
        if status.done is not None:
            fields["progress_bytes"] = int(status.done)
        if status.total is not None:
            fields["total_bytes"] = int(status.total)
        present = await mirror_has(target)
        if present:
            # The registry is the source of truth, whatever the backend says.
            fields.update(status="succeeded", message="同步完成，国内镜像已可用")
        elif status.state == "failed":
            fields["status"] = "failed"
        elif status.state == "succeeded":
            fields.update(
                status="failed",
                message=(
                    "同步端报告完成，但镜像仓库中找不到该内容："
                    "检查 SWR_MIRROR 是否与同步端的目标仓库一致"
                ),
            )
        await update(job["id"], **fields)
        return await get(job["id"]) or job

    async def relay(
        self,
        kind: str,
        raw: str,
        on_wait: Callable[[dict], Awaitable[None]],
        *,
        origin: str,
    ) -> dict:
        """Request (or join) a sync and wait until the mirror has it.

        ``on_wait`` is called between polls with the current job; it may raise
        (pause / cancel of the download) to stop waiting.
        """
        job = await self.submit(kind, raw, origin=origin)
        deadline = time.monotonic() + float(get_settings().sync_wait_hours) * 3600
        while True:
            if self.role == "edge":
                job = await self.refresh(job)
            else:
                job = await get(job["id"]) or job
            await on_wait(job)
            if job["status"] == "succeeded":
                return job
            if job["status"] in ("failed", "cancelled"):
                raise RuntimeError(f"海外同步失败：{job['message']}")
            if time.monotonic() > deadline:
                raise RuntimeError("等待海外同步超时（可调大 SYNC_WAIT_HOURS）")
            await asyncio.sleep(_RELAY_POLL_SEC)

    # ---- local execution (ROLE=sync) ------------------------------------------------

    def _spawn(self, job_id: str) -> None:
        if job_id in self._tasks and not self._tasks[job_id].done():
            return
        self._cancel[job_id] = asyncio.Event()
        task = asyncio.create_task(self._run_local(job_id), name=f"sync-{job_id[:8]}")
        self._tasks[job_id] = task
        task.add_done_callback(
            lambda _t, i=job_id: (self._tasks.pop(i, None), self._cancel.pop(i, None))
        )

    async def _run_local(self, job_id: str) -> None:
        assert self._sem is not None
        async with self._sem:
            job = await get(job_id)
            if job is None or job["status"] != "queued":
                return
            cancelled = self._cancel.get(job_id) or asyncio.Event()
            await update(job_id, status="running", message="开始同步")
            settings = get_settings()
            state = {"ts": 0.0}

            async def progress(done: int, total: int | None, message: str | None) -> None:
                now = time.monotonic()
                if message is None and now - state["ts"] < 1.0:
                    return
                state["ts"] = now
                fields: dict = {"progress_bytes": int(done)}
                if total is not None:
                    fields["total_bytes"] = int(total)
                if message:
                    fields["message"] = message
                await update(job_id, **fields)

            try:
                dest = _mirror(settings.sync_registry or settings.swr_mirror)
                if dest is None:
                    raise RuntimeError(
                        "未配置目标仓库：设置 SYNC_REGISTRY（或 SWR_MIRROR）为 <域名>/<命名空间>"
                    )
                host, namespace = dest.registry, dest.namespace
                user, password = destination_credentials(host)
                target = refs.target(job["kind"], job["ref"])
                limits = engine.Limits(
                    hf_max_bytes=_gb(settings.sync_hf_max_gb),
                    file_max_bytes=_gb(settings.sync_file_max_gb),
                    image_max_bytes=_gb(settings.sync_image_max_gb),
                )
                registry = _registry_for(
                    dest, user, password, settings.sync_registry_ca_file, "SYNC_REGISTRY_CA_FILE"
                )
                async with registry:
                    result = await self._cascade(
                        job_id,
                        target,
                        engine.Destination(registry, namespace),
                        progress,
                        cancelled,
                        limits,
                    )
                message = result.detail
                if settings.sync_swr_make_public and settings.sync_swr_ak and settings.sync_swr_sk:
                    from app.sync.swr_api import make_public

                    try:
                        await make_public(
                            host, namespace, target.repo, settings.sync_swr_ak, settings.sync_swr_sk
                        )
                        message += "；已设为公开"
                    except Exception as exc:
                        message += f"；⚠ 设为公开失败，匿名下载可能需要登录（{exc}）"
                await update(job_id, status="succeeded", message=message, target=result.target)
            except engine.SyncCancelled:
                await update(job_id, status="cancelled", message="已取消")
            except Exception as exc:
                logger.warning("sync job %s failed: %s", job_id[:8], exc)
                await update(job_id, status="failed", message=str(exc)[:500])

    async def _cascade(
        self,
        job_id: str,
        target: refs.Target,
        dst: engine.Destination,
        progress,
        cancelled: asyncio.Event,
        limits: engine.Limits,
    ) -> engine.SyncResult:
        """Fill the destination from the cheapest place that has the artifact.

        Without an upstream this is the classic overseas node (origin only).
        With one (a DMZ gateway): upstream mirror → destination already has it →
        ask the upstream's sync backend and copy once it lands → origin.
        """
        settings = get_settings()
        upstream = upstream_spec()
        # Probe the destination first, so an unreachable Harbor is named as such
        # instead of surfacing later as an upstream / origin failure.
        try:
            present = await dst.registry.manifest_digest(
                dst.repo(target.repo), target.tag, push=True
            )
        except Exception as exc:
            from app.diagnostics import explain

            raise RuntimeError(f"目标仓库 {dst.registry.host} 无法访问：{explain(exc)}") from exc
        try:
            backend = build_backend(settings) if upstream else None
        except BackendError as exc:
            backend, backend_error = None, str(exc)
        else:
            backend_error = ""
        if upstream is None:
            if not settings.sync_origin:
                raise RuntimeError("SYNC_ORIGIN=0 且未配置 SYNC_UPSTREAM_MIRROR：没有可用的来源")
            return await engine.run(
                target, dst, progress, cancelled, limits=limits, hf_token=settings.sync_hf_token
            )

        notes: list[str] = []
        up_name = f"{upstream.registry}/{upstream.namespace}"
        up_registry = _registry_for(
            upstream, settings.sync_upstream_username, settings.sync_upstream_password
        )
        async with up_registry:
            up = engine.Destination(up_registry, upstream.namespace)

            async def from_upstream() -> engine.SyncResult | None:
                await update(job_id, message=f"检查上游镜像 {up_name}")
                return await engine.copy_from(target, up, dst, progress, cancelled, limits=limits)

            try:
                result = await from_upstream()
                if result is not None:
                    return result
                notes.append(f"上游镜像 {up_name} 暂无")
            except engine.SyncCancelled:
                raise
            except Exception as exc:
                notes.append(f"上游镜像 {up_name} 不可用（{exc}）")

            if present:
                full = f"{dst.registry.host}/{dst.repo(target.path)}"
                return engine.SyncResult(full, 0, True, "目标仓库已有，无需同步")

            if backend is not None:
                try:
                    result = await self._via_upstream_sync(
                        job_id, target, backend, up, from_upstream, cancelled
                    )
                    if result is not None:
                        return result
                    notes.append("上游同步完成但上游镜像仍找不到该内容")
                except engine.SyncCancelled:
                    raise
                except Exception as exc:
                    notes.append(f"上游同步失败（{exc}）")
            elif backend_error:
                notes.append(backend_error)

        if not settings.sync_origin:
            raise RuntimeError("；".join(notes) + "；未启用源站直连（SYNC_ORIGIN=0）")
        await update(job_id, message="；".join(notes) + "，改为从源站同步")
        try:
            return await engine.run(
                target, dst, progress, cancelled, limits=limits, hf_token=settings.sync_hf_token
            )
        except engine.SyncCancelled:
            raise
        except Exception as exc:
            raise RuntimeError("；".join([*notes, f"源站同步失败：{exc}"])) from exc

    async def _via_upstream_sync(
        self, job_id, target, backend, up: engine.Destination, from_upstream, cancelled
    ) -> engine.SyncResult | None:
        """Ask the upstream (scheme A / B) to sync, wait until its mirror has it, copy."""
        submitted = await backend.submit(target)
        await update(
            job_id,
            remote_id=submitted.remote_id,
            remote_url=submitted.url,
            message="上游镜像没有，已请求上游同步",
        )
        deadline = time.monotonic() + float(get_settings().sync_wait_hours) * 3600
        while True:
            if cancelled.is_set():
                raise engine.SyncCancelled()
            if await up.registry.manifest_digest(up.repo(target.repo), target.tag):
                return await from_upstream()
            status = await backend.status(submitted.remote_id, target)
            if status.state == "failed":
                raise RuntimeError(status.message or "上游同步失败")
            if status.state == "succeeded":
                # The registry is the source of truth: one last look, then give up.
                if await up.registry.manifest_digest(up.repo(target.repo), target.tag):
                    return await from_upstream()
                return None
            await update(job_id, message=f"等待上游同步：{status.message or '进行中'}")
            if time.monotonic() > deadline:
                raise RuntimeError("等待上游同步超时（可调大 SYNC_WAIT_HOURS）")
            await asyncio.sleep(_RELAY_POLL_SEC)

    async def _monitor_loop(self) -> None:
        while True:
            try:
                if self.role == "edge":
                    for job in await list_jobs(200):
                        if job["status"] in ACTIVE and job["backend"] in ("github", "node"):
                            await self.refresh(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("sync monitor tick failed: %s", exc)
            await asyncio.sleep(_MONITOR_SEC)
