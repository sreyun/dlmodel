"""Bundle jobs: export from the mirror, import into an air-gapped site (see bundle.py).

Bundle files live in ``MODEL_ROOT/bundles`` (the large model volume): exports
are written there and can be downloaded, and a bundle carried in on a disk is
simply copied there (or uploaded) and imported.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from uuid import uuid4

import aiosqlite

from app import db
from app.config import get_settings
from app.offline import bundle as bdl
from app.sync import refs

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "running")
_COLUMNS = (
    "id",
    "direction",
    "file",
    "status",
    "progress_bytes",
    "total_bytes",
    "message",
    "detail",
    "created_at",
    "updated_at",
)
_MUTABLE = frozenset({"status", "progress_bytes", "total_bytes", "message", "detail", "file"})
DESTINATIONS = ("registry", "local")


def bundle_dir() -> Path:
    path = Path(get_settings().model_root) / "bundles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def bundle_path(name: str) -> Path:
    return bundle_dir() / bdl.check_name(name)


def list_files() -> list[dict]:
    out = []
    for path in sorted(bundle_dir().glob("*.tar"), key=lambda p: p.stat().st_mtime, reverse=True):
        if bdl.NAME_RE.match(path.name):
            stat = path.stat()
            out.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
                }
            )
    return out


# ---- store -------------------------------------------------------------------------------


def _row(row) -> dict:
    job = dict(row)
    try:
        job["detail"] = json.loads(job.get("detail") or "[]")
    except ValueError:
        job["detail"] = []
    return job


async def _insert(direction: str, file: str, message: str) -> dict:
    now = db._now_iso()
    job = {
        "id": uuid4().hex,
        "direction": direction,
        "file": file,
        "status": "queued",
        "progress_bytes": 0,
        "total_bytes": None,
        "message": message,
        "detail": "[]",
        "created_at": now,
        "updated_at": now,
    }
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(
            f"INSERT INTO bundle_jobs ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * 10)})",
            tuple(job[c] for c in _COLUMNS),
        )
        await conn.commit()
    return {**job, "detail": []}


async def update(job_id: str, **fields) -> None:
    unknown = set(fields) - _MUTABLE
    if unknown:
        raise ValueError(f"非法离线包任务字段：{', '.join(sorted(unknown))}")
    if "detail" in fields and not isinstance(fields["detail"], str):
        fields["detail"] = json.dumps(fields["detail"], ensure_ascii=False)
    fields["updated_at"] = db._now_iso()
    cols = ", ".join(f"{k} = ?" for k in fields)
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(
            f"UPDATE bundle_jobs SET {cols} WHERE id = ?", (*fields.values(), job_id)
        )
        await conn.commit()


async def get(job_id: str) -> dict | None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        row = await (
            await conn.execute("SELECT * FROM bundle_jobs WHERE id = ?", (job_id,))
        ).fetchone()
    return _row(row) if row else None


async def list_jobs(limit: int = 100) -> list[dict]:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (
            await conn.execute(
                "SELECT * FROM bundle_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        ).fetchall()
    return [_row(r) for r in rows]


async def delete(job_id: str) -> None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute("DELETE FROM bundle_jobs WHERE id = ?", (job_id,))
        await conn.commit()


# ---- registries ----------------------------------------------------------------------------


def _local_registry():
    """The registry this instance reads (edge: SWR_MIRROR; sync node: its destination)."""
    from app.downloaders.swr import configured_mirror, open_registry
    from app.sync import jobs as sync_jobs

    settings = get_settings()
    if (settings.role or "edge").strip().lower() == "sync":
        dest = sync_jobs._mirror(settings.sync_registry or settings.swr_mirror)
        if dest is None:
            return None, None
        user, password = sync_jobs.destination_credentials(dest.registry)
        registry = sync_jobs._registry_for(
            dest, user, password, settings.sync_registry_ca_file, "SYNC_REGISTRY_CA_FILE"
        )
        return registry, dest
    mirror = configured_mirror()
    if mirror is None:
        return None, None
    return open_registry(mirror), mirror


# ---- service ---------------------------------------------------------------------------------


class BundleService:
    def __init__(self) -> None:
        self.sync = None  # SyncService, for "sync what the mirror lacks, then export"
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel: dict[str, asyncio.Event] = {}
        self._lock = asyncio.Semaphore(1)  # bundles are disk-heavy: one at a time

    async def start(self) -> None:
        for job in await list_jobs(1000):
            if job["status"] in ACTIVE:
                await update(job["id"], status="failed", message="服务重启，任务已中断，请重新发起")
        for part in bundle_dir().glob("*.part"):
            part.unlink(missing_ok=True)

    async def stop(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, job_id: str, coro) -> None:
        self._cancel[job_id] = asyncio.Event()
        task = asyncio.create_task(coro, name=f"bundle-{job_id[:8]}")
        self._tasks[job_id] = task
        task.add_done_callback(
            lambda _t, i=job_id: (self._tasks.pop(i, None), self._cancel.pop(i, None))
        )

    async def cancel(self, job_id: str) -> dict | None:
        job = await get(job_id)
        if job is None or job["status"] not in ACTIVE:
            return job
        event = self._cancel.get(job_id)
        if event:
            event.set()
        else:
            await update(job_id, status="cancelled", message="已取消")
        return await get(job_id)

    def _progress(self, job_id: str):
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

        return progress

    # ---- export ----

    async def export(self, items: list[tuple[str, str]], name: str | None, sync_missing: bool):
        targets = [refs.target(kind, raw) for kind, raw in items]  # ValueError → 400
        if not targets:
            raise ValueError("至少选择一项内容")
        if name:
            bdl.check_name(name)
        else:
            name = time.strftime("dlmodel-%Y%m%d-%H%M%S.tar")
        if bundle_path(name).exists():
            raise ValueError(f"{name} 已存在，换个文件名或先删除旧文件")
        job = await _insert("export", name, f"排队中：{len(targets)} 项")
        self._spawn(job["id"], self._run_export(job["id"], targets, name, sync_missing))
        return job

    async def _run_export(self, job_id, targets, name, sync_missing) -> None:
        async with self._lock:
            cancelled = self._cancel.get(job_id) or asyncio.Event()
            progress = self._progress(job_id)
            await update(job_id, status="running", message="读取镜像仓库中的清单")
            registry, mirror = _local_registry()
            try:
                if registry is None:
                    raise bdl.BundleError("未配置镜像仓库（SWR_MIRROR），无法导出")
                async with registry:
                    planned, missing = [], []
                    for target in targets:
                        item = await bdl.plan_item(registry, mirror.namespace, target)
                        if item is None and sync_missing and self._can_relay():
                            await update(job_id, message=f"镜像仓库没有 {target.ref}，正在申请同步")
                            await self.sync.relay(
                                target.kind,
                                target.ref,
                                self._relay_wait(job_id, cancelled),
                                origin=f"bundle:{job_id}",
                            )
                            item = await bdl.plan_item(registry, mirror.namespace, target)
                        if item is None:
                            missing.append(target.ref)
                        else:
                            planned.append(item)
                    if missing:
                        raise bdl.BundleError(
                            "镜像仓库中没有：" + "、".join(missing) + "（先在「同步」页同步）"
                        )
                    meta = await bdl.export_bundle(
                        registry, mirror.namespace, planned, bundle_path(name), progress, cancelled
                    )
                await update(
                    job_id,
                    status="succeeded",
                    message=f"已导出 {len(planned)} 项，共 {_human(meta['total_bytes'])}",
                    progress_bytes=meta["total_bytes"],
                    total_bytes=meta["total_bytes"],
                    detail=[
                        {
                            "kind": i["kind"],
                            "ref": i["ref"],
                            "ok": True,
                            "message": _human(i["size"]),
                        }
                        for i in meta["items"]
                    ],
                )
            except (bdl.Cancelled, _Stop):
                await update(job_id, status="cancelled", message="已取消")
            except Exception as exc:
                logger.warning("bundle export %s failed: %s", job_id[:8], exc)
                await update(job_id, status="failed", message=str(exc)[:500])

    def _can_relay(self) -> bool:
        if self.sync is None or self.sync.role != "edge":
            return False
        return bool(self.sync.capabilities().get("ready"))

    def _relay_wait(self, job_id, cancelled):
        async def on_wait(job: dict) -> None:
            if cancelled.is_set():
                raise _Stop()
            await update(job_id, message=f"等待同步：{job.get('message', '')}"[:300])

        return on_wait

    # ---- import ----

    async def import_(self, name: str, to: list[str]) -> dict:
        path = bundle_path(name)
        if not path.is_file():
            raise FileNotFoundError(name)
        to = [t for t in DESTINATIONS if t in set(to)]
        if not to:
            raise ValueError("请选择导入到哪里：镜像仓库和 / 或本机")
        job = await _insert("import", name, "排队中")
        self._spawn(job["id"], self._run_import(job["id"], path, to))
        return job

    async def _run_import(self, job_id: str, path: Path, to: list[str]) -> None:
        async with self._lock:
            cancelled = self._cancel.get(job_id) or asyncio.Event()
            progress = self._progress(job_id)
            await update(job_id, status="running", message="校验离线包")
            detail: list[dict] = []
            try:
                bundle = await bdl.open_bundle(path)
                items = bdl._items(bundle)
                state = {"done": 0, "total": None}

                async def tick(n: int) -> None:
                    if cancelled.is_set():
                        raise bdl.Cancelled()
                    state["done"] += n
                    await progress(state["done"], state["total"], None)

                reader = bdl._Reader(bundle, tick)
                try:
                    state["total"] = sum(bdl.item_size(reader, e) for _, e in items) * len(to)
                    detail = await self._import_items(reader, items, to, progress, state)
                finally:
                    reader.close()
                failed = [d for d in detail if not d["ok"]]
                await update(
                    job_id,
                    status="failed" if failed else "succeeded",
                    message=(
                        f"{len(failed)} 项失败，{len(detail) - len(failed)} 项成功"
                        if failed
                        else f"已导入 {len(items)} 项"
                    ),
                    progress_bytes=state["done"],
                    detail=detail,
                )
            except bdl.Cancelled:
                await update(job_id, status="cancelled", message="已取消", detail=detail)
            except Exception as exc:
                logger.warning("bundle import %s failed: %s", job_id[:8], exc)
                await update(job_id, status="failed", message=str(exc)[:500], detail=detail)

    async def _import_items(self, reader, items, to, progress, state) -> list[dict]:
        detail: list[dict] = []
        registry, mirror = (None, None)
        if "registry" in to:
            registry, mirror = _local_registry()
        try:
            for target, entry in items:
                for dest in to:
                    await progress(state["done"], state["total"], f"导入 {target.ref}")
                    row = {"kind": target.kind, "ref": target.ref, "to": dest}
                    try:
                        if dest == "registry":
                            if registry is None:
                                raise bdl.BundleError("未配置镜像仓库（SWR_MIRROR）")
                            where = await bdl.push_item(
                                reader, registry, mirror.namespace, target, entry
                            )
                        else:
                            where = await self._materialize(reader, target, entry)
                        row.update(ok=True, message=where)
                    except bdl.Cancelled:
                        raise
                    except Exception as exc:
                        row.update(ok=False, message=str(exc)[:300])
                    detail.append(row)
        finally:
            if registry is not None:
                await registry.aclose()
        return detail

    async def _materialize(self, reader, target, entry) -> str:
        root = get_settings().model_root
        if target.kind == "hf":
            return await bdl.materialize_hf(reader, target, entry, root)
        if target.kind == "file":
            return await bdl.materialize_file(reader, target, entry, root)
        if target.kind == "ollama":
            return await bdl.materialize_ollama(reader, target, entry, root)
        from app.downloaders.image import docker_client_or_hint

        client = await docker_client_or_hint()
        try:
            arch = (await client.info()).get("Architecture", "x86_64")
            chunks, name = await bdl.docker_archive(reader, target, entry, arch)
            await client.load_image(chunks)
        finally:
            await client.aclose()
        return f"已导入本机 Docker：{name}"


class _Stop(Exception):
    pass


def _human(n: int | None) -> str:
    n = int(n or 0)
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"
