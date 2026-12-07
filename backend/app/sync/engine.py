"""Sync engine (role=sync): copy artifacts from their origin into the mirror registry.

Produces exactly what the docker-registry-mirrors workflows produce, so every
existing consumer (dlmodel edges, the ``swr-mirror`` CLI, the curl scripts)
reads it unchanged:

* image / Ollama: manifests and blobs copied byte-for-byte (digests preserved,
  every architecture of a multi-arch index), skipped when the target is current;
* HF model: one layer per file (``org.opencontainers.image.title`` = path),
  ``application/vnd.sreyun.hf-model.v1``, tagged with the commit and the branch;
  files already in the registry are skipped, so a retry resumes;
* Release file: one ``application/octet-stream`` layer,
  ``application/vnd.sreyun.file.v1``, source URL annotated and reused.

Runs where the origins are reachable (outside mainland China) and holds the
only push credentials; edges stay anonymous / read-only.

:func:`copy_from` copies an already-synced artifact of any kind from one mirror
registry into another (public SWR → a customer's intranet Harbor): the
building block of a DMZ cascade gateway.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.sync import refs
from app.sync.registry import Manifest, Registry, RegistryError

Progress = Callable[[int, int | None, str | None], Awaitable[None]]

HF_ORIGIN = "https://huggingface.co"
_HTTP_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=30.0)


class SyncCancelled(Exception):
    pass


@dataclass
class Destination:
    registry: Registry
    namespace: str

    def repo(self, path: str) -> str:
        return f"{self.namespace}/{path}"


@dataclass
class Limits:
    hf_max_bytes: int = 40 * 1024**3
    file_max_bytes: int = 2 * 1024**3
    image_max_bytes: int = 200 * 1024**3


@dataclass
class SyncResult:
    target: str  # <registry>/<namespace>/<path>
    bytes: int
    skipped: bool
    detail: str


class _Meter:
    def __init__(self, progress: Progress, cancelled: asyncio.Event, total: int | None) -> None:
        self.progress = progress
        self.cancelled = cancelled
        self.total = total
        self.done = 0

    async def tick(self, n: int = 0, message: str | None = None) -> None:
        if self.cancelled.is_set():
            raise SyncCancelled()
        self.done += n
        await self.progress(self.done, self.total, message)

    async def wrap(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            await self.tick(len(chunk))
            yield chunk


# ---- images & Ollama ---------------------------------------------------------


def _source(ref: str, creds: dict[str, tuple[str, str]] | None) -> tuple[Registry, str]:
    host, _, path = ref.partition("/")
    user, password = (creds or {}).get(host, (None, None))
    return Registry(host, username=user, password=password), path


async def sync_image(
    target: refs.Target,
    dst: Destination,
    progress: Progress,
    cancelled: asyncio.Event,
    *,
    limits: Limits | None = None,
    source_creds: dict[str, tuple[str, str]] | None = None,
) -> SyncResult:
    limits = limits or Limits()
    repo_ref, tag = refs.split_ref(target.ref)
    src, src_repo = _source(repo_ref, source_creds)
    full = f"{dst.registry.host}/{dst.repo(target.path)}"
    try:
        top = await src.get_manifest(src_repo, tag)
        if top is None:
            raise RuntimeError(f"源站不存在 {target.ref}（检查名称与标签；私有镜像需要源站凭据）")
        copied, arches, skipped = await _copy(
            src,
            src_repo,
            top,
            dst.registry,
            dst.repo(target.repo),
            tag,
            progress,
            cancelled,
            limits.image_max_bytes,
        )
        if skipped:
            return SyncResult(full, 0, True, "目标已是最新（摘要一致），无需同步")
        return SyncResult(full, copied, False, f"同步完成：{arches} 个架构，新传 {_human(copied)}")
    finally:
        await src.aclose()


async def _copy(
    src: Registry,
    src_repo: str,
    top: Manifest,
    dst: Registry,
    dst_repo: str,
    tag: str,
    progress: Progress,
    cancelled: asyncio.Event,
    max_bytes: int,
) -> tuple[int, int, bool]:
    """Copy ``top`` (and an index's children) with its blobs; (bytes copied, manifests, skipped)."""
    current = await dst.manifest_digest(dst_repo, tag, push=True)
    if current == top.digest:
        return 0, 1, True
    children: list[Manifest] = []
    if top.is_index:
        for entry in json.loads(top.body).get("manifests") or []:
            child = await src.get_manifest(src_repo, entry["digest"])
            if child is None:
                raise RuntimeError(f"多架构清单缺少子清单 {entry['digest'][:19]}")
            children.append(child)
    else:
        children.append(top)

    blobs: dict[str, int] = {}
    for child in children:
        doc = json.loads(child.body)
        for entry in [doc.get("config") or {}, *(doc.get("layers") or [])]:
            if entry.get("digest"):
                blobs[entry["digest"]] = int(entry.get("size") or 0)
    total = sum(blobs.values())
    if total > max_bytes:
        raise RuntimeError(f"共 {_human(total)}，超过上限 {_human(max_bytes)}")
    meter = _Meter(progress, cancelled, total)
    await meter.tick(0, f"共 {len(children)} 个清单、{len(blobs)} 个层，{_human(total)}")
    copied = 0
    for digest, size in blobs.items():
        if await dst.blob_exists(dst_repo, digest, push=True):
            await meter.tick(size)
            continue
        await dst.push_blob(dst_repo, digest, size, meter.wrap(src.iter_blob(src_repo, digest)))
        copied += size
    for child in children if top.is_index else []:
        await dst.put_manifest(dst_repo, child.digest, child.body, child.media_type)
    await dst.put_manifest(dst_repo, tag, top.body, top.media_type)
    return copied, len(children), False


async def copy_from(
    target: refs.Target,
    upstream: Destination,
    dst: Destination,
    progress: Progress,
    cancelled: asyncio.Event,
    *,
    limits: Limits | None = None,
) -> SyncResult | None:
    """Copy an artifact another mirror already holds; None when it does not have it.

    Works for every kind because the mirror layout is the same everywhere
    (``<namespace>/<path>``). A Hugging Face snapshot is also tagged with its
    commit, as the mirror workflows do, and a Release file is only reused when it
    was synced from the same URL.
    """
    limits = limits or Limits()
    src_repo = upstream.repo(target.repo)
    top = await upstream.registry.get_manifest(src_repo, target.tag)
    if top is None:
        return None
    doc = json.loads(top.body)
    annotations = doc.get("annotations") or {}
    if target.kind == "file" and annotations.get("org.opencontainers.image.source") != target.ref:
        return None  # same tag, different URL: not this file
    cap = {
        "hf": limits.hf_max_bytes,
        "file": limits.file_max_bytes,
    }.get(target.kind, limits.image_max_bytes)
    full = f"{dst.registry.host}/{dst.repo(target.path)}"
    dst_repo = dst.repo(target.repo)
    copied, count, skipped = await _copy(
        upstream.registry,
        src_repo,
        top,
        dst.registry,
        dst_repo,
        target.tag,
        progress,
        cancelled,
        cap,
    )
    commit = annotations.get("org.opencontainers.image.revision")
    if target.kind == "hf" and isinstance(commit, str) and commit and commit != target.tag:
        await dst.registry.put_manifest(dst_repo, commit, top.body, top.media_type)
    origin = f"{upstream.registry.host}/{upstream.namespace}"
    if skipped:
        return SyncResult(full, 0, True, f"目标已与上游镜像 {origin} 一致，无需复制")
    return SyncResult(
        full, copied, False, f"已从上游镜像 {origin} 复制：{count} 个清单，新传 {_human(copied)}"
    )


# ---- HuggingFace ------------------------------------------------------------------


async def _hf_plan(client: httpx.AsyncClient, origin: str, name: str, rev: str, token: str | None):
    url = f"{origin}/api/models/{name}/revision/{quote(rev, safe='')}?blobs=true"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = await client.get(url, headers=headers)
    if resp.status_code in (401, 404):
        raise RuntimeError(
            "模型或版本不存在（也可能是私有模型）：请到 huggingface.co 确认名称与分支"
        )
    resp.raise_for_status()
    info = resp.json()
    if info.get("private") and not token:
        raise RuntimeError("私有模型无法同步（需要为同步节点配置 HF Token）")
    if info.get("gated") and not token:
        raise RuntimeError("受限（gated）模型需要授权：为同步节点配置已获授权的 HF Token")
    if info.get("disabled"):
        raise RuntimeError("该模型已被 HuggingFace 禁用")
    files = []
    for sibling in info.get("siblings") or []:
        path = sibling.get("rfilename", "")
        if path == ".gitattributes" or not refs.safe_rel_path(path):
            continue
        lfs = sibling.get("lfs") or {}
        size = int(sibling.get("size") or lfs.get("size") or 0)
        sha = lfs.get("sha256") if isinstance(lfs.get("sha256"), str) else None
        if sha and (len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)):
            sha = None
        files.append((path, size, sha))
    if not files:
        raise RuntimeError("模型里没有可同步的文件")
    return info["sha"], files


async def _stream(client: httpx.AsyncClient, url: str, headers: dict) -> AsyncIterator[bytes]:
    async with client.stream("GET", url, headers=headers) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"下载失败（HTTP {resp.status_code}）：{url}")
        async for chunk in resp.aiter_bytes(1024 * 1024):
            yield chunk


async def _spool(chunks: AsyncIterator[bytes], max_bytes: int):
    """Buffer to a temp file to learn the sha256 (files without a published digest)."""
    spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    hasher = hashlib.sha256()
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if size > max_bytes:
            spool.close()
            raise RuntimeError(f"文件超过上限 {_human(max_bytes)}")
        hasher.update(chunk)
        await asyncio.to_thread(spool.write, chunk)
    spool.seek(0)
    return spool, "sha256:" + hasher.hexdigest(), size


async def _replay(spool) -> AsyncIterator[bytes]:
    while chunk := await asyncio.to_thread(spool.read, 4 * 1024 * 1024):
        yield chunk


async def sync_hf(
    target: refs.Target,
    dst: Destination,
    progress: Progress,
    cancelled: asyncio.Event,
    *,
    limits: Limits | None = None,
    token: str | None = None,
    origin: str = HF_ORIGIN,
) -> SyncResult:
    limits = limits or Limits()
    name, rev = target.ref.split("@", 1)
    dst_repo = dst.repo(target.repo)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        commit, files = await _hf_plan(client, origin, name, rev, token)
        full = f"{dst.registry.host}/{dst_repo}:{commit}"
        if await dst.registry.manifest_digest(dst_repo, commit, push=True):
            if rev != commit:
                existing = await dst.registry.get_manifest(dst_repo, commit)
                if existing:
                    await dst.registry.put_manifest(
                        dst_repo, rev, existing.body, existing.media_type
                    )
            return SyncResult(full, 0, True, f"提交 {commit[:12]} 已同步过，无需重复同步")
        total = sum(size for _, size, _ in files)
        if total > limits.hf_max_bytes:
            raise RuntimeError(
                f"模型共 {_human(total)}，超过单次同步上限 {_human(limits.hf_max_bytes)}"
            )
        meter = _Meter(progress, cancelled, total)
        await meter.tick(0, f"提交 {commit[:12]}：{len(files)} 个文件，共 {_human(total)}")
        layers = []
        uploaded = 0
        for index, (path, size, sha) in enumerate(files, start=1):
            url = f"{origin}/{name}/resolve/{commit}/{quote(path)}"
            await meter.tick(0, f"({index}/{len(files)}) {path}")
            if sha and await dst.registry.blob_exists(dst_repo, f"sha256:{sha}", push=True):
                await meter.tick(size)
                layers.append((path, size, sha))
                continue
            if sha:
                # Published digest: stream straight through (the registry verifies it).
                await dst.registry.push_blob(
                    dst_repo, f"sha256:{sha}", size, meter.wrap(_stream(client, url, headers))
                )
                digest, real = f"sha256:{sha}", size
            else:
                spool, digest, real = await _spool(
                    _stream(client, url, headers), limits.hf_max_bytes
                )
                try:
                    if not await dst.registry.blob_exists(dst_repo, digest, push=True):
                        await dst.registry.push_blob(dst_repo, digest, real, _replay(spool))
                finally:
                    spool.close()
                await meter.tick(real)
            uploaded += real
            layers.append((path, real, digest.removeprefix("sha256:")))
        await dst.registry.push_bytes(dst_repo, refs.EMPTY_CONFIG_BYTES)
        body = _hf_manifest(commit, f"{HF_ORIGIN}/{name}/tree/{commit}", layers)
        media = "application/vnd.oci.image.manifest.v1+json"
        await dst.registry.put_manifest(dst_repo, commit, body, media)
        if rev != commit:
            await dst.registry.put_manifest(dst_repo, rev, body, media)
        return SyncResult(
            full, uploaded, False, f"同步完成：{len(files)} 个文件，新传 {_human(uploaded)}"
        )


def _hf_manifest(commit: str, source: str, layers: list[tuple[str, int, str]]) -> bytes:
    doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.HF_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": [
            {
                "mediaType": "application/octet-stream",
                "digest": f"sha256:{sha}",
                "size": size,
                "annotations": {"org.opencontainers.image.title": path},
            }
            for path, size, sha in layers
        ],
        "annotations": {
            "org.opencontainers.image.source": source,
            "org.opencontainers.image.revision": commit,
        },
    }
    return json.dumps(doc, separators=(",", ":")).encode()


# ---- GitHub Release files -------------------------------------------------------------


async def sync_file(
    target: refs.Target,
    dst: Destination,
    progress: Progress,
    cancelled: asyncio.Event,
    *,
    limits: Limits | None = None,
) -> SyncResult:
    limits = limits or Limits()
    url = target.ref
    _, _, _, filename = refs.file(url)
    dst_repo = dst.repo(target.repo)
    full = f"{dst.registry.host}/{dst.repo(target.path)}"
    existing = await dst.registry.get_manifest(dst_repo, target.tag)
    if existing is not None:
        doc = json.loads(existing.body)
        if (doc.get("annotations") or {}).get("org.opencontainers.image.source") == url:
            return SyncResult(full, 0, True, "该地址已同步过，直接复用")
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        head = await client.head(url)
        length = int(head.headers.get("content-length") or 0)
        if length > limits.file_max_bytes:
            raise RuntimeError(f"文件约 {_human(length)}，超过上限 {_human(limits.file_max_bytes)}")
        meter = _Meter(progress, cancelled, length or None)
        await meter.tick(0, f"下载 {filename}")
        spool, digest, size = await _spool(
            meter.wrap(_stream(client, url, {})), limits.file_max_bytes
        )
    try:
        if not await dst.registry.blob_exists(dst_repo, digest, push=True):
            await dst.registry.push_blob(dst_repo, digest, size, _replay(spool))
    finally:
        spool.close()
    await dst.registry.push_bytes(dst_repo, refs.EMPTY_CONFIG_BYTES)
    doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": refs.FILE_ARTIFACT_TYPE,
        "config": refs.EMPTY_CONFIG,
        "layers": [
            {
                "mediaType": "application/octet-stream",
                "digest": digest,
                "size": size,
                "annotations": {"org.opencontainers.image.title": filename},
            }
        ],
        "annotations": {"org.opencontainers.image.source": url},
    }
    body = json.dumps(doc, separators=(",", ":")).encode()
    await dst.registry.put_manifest(dst_repo, target.tag, body, doc["mediaType"])
    return SyncResult(full, size, False, f"同步完成：{filename}（{_human(size)}）")


async def run(
    target: refs.Target,
    dst: Destination,
    progress: Progress,
    cancelled: asyncio.Event,
    *,
    limits: Limits | None = None,
    hf_token: str | None = None,
    source_creds: dict[str, tuple[str, str]] | None = None,
) -> SyncResult:
    if target.kind in ("image", "ollama"):
        return await sync_image(
            target, dst, progress, cancelled, limits=limits, source_creds=source_creds
        )
    if target.kind == "hf":
        return await sync_hf(target, dst, progress, cancelled, limits=limits, token=hf_token)
    if target.kind == "file":
        return await sync_file(target, dst, progress, cancelled, limits=limits)
    raise RegistryError(400, f"未知的同步类型：{target.kind}")


def _human(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    return f"{n} B"
