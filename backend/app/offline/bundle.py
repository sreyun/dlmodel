"""Offline bundles: carry synced artifacts into a network that cannot reach anything.

A bundle is one uncompressed tar in the standard **OCI image layout**
(``oci-layout``, ``index.json``, ``blobs/sha256/<hex>``), so oras / skopeo /
crane can read it too, plus ``dlmodel-bundle.json`` describing what is inside.
Every kind dlmodel handles is already an OCI artifact in the mirror registry
(container image, Ollama model, HF snapshot, Release file), so one format
carries all of them, digests and all.

* **Export** (a machine that reaches the mirror): copy the selected artifacts
  out of the mirror registry into a bundle file.
* **Import** (the air-gapped side): every blob is checked against its sha256
  while it is read, then the artifacts are pushed into the local registry
  (the customer's Harbor, so all edges pull them) and / or written straight to
  disk: HF model directories, Release files, the Ollama store, ``docker load``.

Only names this module constructs are ever read from the tar
(``blobs/sha256/<64 hex>``, ``index.json``, ``dlmodel-bundle.json``); file
paths inside HF snapshots go through the same validation as mirror downloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.paths import safe_path_under
from app.sync import refs
from app.sync.registry import INDEX_TYPES, Manifest, Registry

BUNDLE_FORMAT = "dlmodel-bundle/v1"
_CHUNK = 4 * 1024 * 1024
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
REF_NAME = "org.opencontainers.image.ref.name"
KIND_KEY = "io.dlmodel.kind"
REF_KEY = "io.dlmodel.ref"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.tar$")

Progress = Callable[[int, int | None, str | None], Awaitable[None]]


class BundleError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def blob_name(digest: str) -> str:
    if not _DIGEST_RE.match(digest):
        raise BundleError(f"无效的摘要：{digest[:80]}")
    return "blobs/sha256/" + digest.removeprefix("sha256:")


def check_name(name: str) -> str:
    if not NAME_RE.match(name or ""):
        raise BundleError("离线包文件名只能包含字母、数字、点、横线、下划线，并以 .tar 结尾")
    return name


# ---- tar writing -----------------------------------------------------------------------


class TarWriter:
    """Sequential tar writer for members of known size, fed from async chunks."""

    def __init__(self, fileobj) -> None:
        self.f = fileobj
        self.names: set[str] = set()

    def _header(self, name: str, size: int) -> None:
        info = tarfile.TarInfo(name)
        info.size = size
        info.mtime = int(time.time())
        info.mode = 0o644
        self.f.write(info.tobuf(format=tarfile.PAX_FORMAT))

    def _pad(self, size: int) -> None:
        rest = size % tarfile.BLOCKSIZE
        if rest:
            self.f.write(b"\0" * (tarfile.BLOCKSIZE - rest))

    def add_bytes(self, name: str, data: bytes) -> None:
        self._header(name, len(data))
        self.f.write(data)
        self._pad(len(data))
        self.names.add(name)

    async def add_stream(
        self, name: str, size: int, digest: str, chunks: AsyncIterator[bytes], tick
    ) -> None:
        self._header(name, size)
        sha = hashlib.sha256()
        written = 0
        async for chunk in chunks:
            sha.update(chunk)
            written += len(chunk)
            if written > size:
                raise BundleError(f"{digest[:19]} 比清单记录的大小更大")
            await asyncio.to_thread(self.f.write, chunk)
            await tick(len(chunk))
        if written != size or "sha256:" + sha.hexdigest() != digest:
            raise BundleError(f"{digest[:19]} 下载内容与摘要不一致")
        self._pad(size)
        self.names.add(name)

    def close(self) -> None:
        self.f.write(b"\0" * tarfile.BLOCKSIZE * 2)


# ---- export ----------------------------------------------------------------------------


@dataclass
class Planned:
    target: refs.Target
    top: Manifest
    manifests: list[Manifest]  # top + an index's children
    blobs: dict[str, int]  # digest -> size

    @property
    def size(self) -> int:
        return sum(self.blobs.values()) + sum(len(m.body) for m in self.manifests)


async def plan_item(src: Registry, namespace: str, target: refs.Target) -> Planned | None:
    repo = f"{namespace}/{target.repo}"
    top = await src.get_manifest(repo, target.tag)
    if top is None:
        return None
    doc = json.loads(top.body)
    if (
        target.kind == "file"
        and (doc.get("annotations") or {}).get("org.opencontainers.image.source") != target.ref
    ):
        return None
    manifests = [top]
    children = []
    if top.media_type in INDEX_TYPES:
        for entry in doc.get("manifests") or []:
            child = await src.get_manifest(repo, entry["digest"])
            if child is None:
                raise BundleError(f"{target.ref} 的多架构清单缺少子清单 {entry['digest'][:19]}")
            children.append(child)
        manifests += children
    blobs: dict[str, int] = {}
    for manifest in children or [top]:
        body = json.loads(manifest.body)
        for entry in [body.get("config") or {}, *(body.get("layers") or [])]:
            if entry.get("digest"):
                blobs[entry["digest"]] = int(entry.get("size") or 0)
    return Planned(target, top, manifests, blobs)


async def export_bundle(
    src: Registry,
    namespace: str,
    planned: list[Planned],
    out: Path,
    progress: Progress,
    cancelled: asyncio.Event,
) -> dict:
    """Write ``planned`` artifacts from ``src`` into the bundle file ``out``."""
    total = sum(p.size for p in planned)
    state = {"done": 0}

    async def tick(n: int) -> None:
        if cancelled.is_set():
            raise Cancelled()
        state["done"] += n
        await progress(state["done"], total, None)

    part = out.with_name(out.name + ".part")
    items: list[dict] = []
    index: list[dict] = []
    try:
        with part.open("wb") as fh:
            tar = TarWriter(fh)
            tar.add_bytes("oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
            for item in planned:
                target = item.target
                await progress(state["done"], total, f"正在打包 {target.ref}")
                repo = f"{namespace}/{target.repo}"
                for digest, size in item.blobs.items():
                    name = blob_name(digest)
                    if name in tar.names:
                        await tick(size)
                        continue
                    await tar.add_stream(name, size, digest, src.iter_blob(repo, digest), tick)
                for manifest in item.manifests:
                    name = blob_name(manifest.digest)
                    if name not in tar.names:
                        tar.add_bytes(name, manifest.body)
                    await tick(len(manifest.body))
                annotations = {
                    REF_NAME: f"{target.path}",
                    KIND_KEY: target.kind,
                    REF_KEY: target.ref,
                }
                index.append(
                    {
                        "mediaType": item.top.media_type,
                        "digest": item.top.digest,
                        "size": len(item.top.body),
                        "annotations": annotations,
                    }
                )
                items.append(
                    {
                        "kind": target.kind,
                        "ref": target.ref,
                        "path": target.path,
                        "digest": item.top.digest,
                        "size": item.size,
                    }
                )
            tar.add_bytes(
                "index.json",
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "mediaType": "application/vnd.oci.image.index.v1+json",
                        "manifests": index,
                    },
                    ensure_ascii=False,
                    indent=1,
                ).encode(),
            )
            meta = {
                "format": BUNDLE_FORMAT,
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": f"{src.host}/{namespace}",
                "items": items,
                "total_bytes": total,
            }
            tar.add_bytes(
                "dlmodel-bundle.json", json.dumps(meta, ensure_ascii=False, indent=1).encode()
            )
            tar.close()
        part.replace(out)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return meta


# ---- reading ---------------------------------------------------------------------------


@dataclass
class Bundle:
    path: Path
    meta: dict
    index: list[dict]
    members: dict[str, tarfile.TarInfo] = field(repr=False)

    def open_member(self, name: str):
        info = self.members.get(name)
        if info is None:
            raise BundleError(f"离线包缺少 {name}（文件不完整或已损坏）")
        return info


def _read_layout(path: Path) -> Bundle:
    try:
        with tarfile.open(path, "r:") as tar:
            members = {m.name: m for m in tar.getmembers() if m.isfile()}
            meta_info = members.get("dlmodel-bundle.json")
            index_info = members.get("index.json")
            if meta_info is None or index_info is None:
                raise BundleError("不是 dlmodel 离线包：缺少 dlmodel-bundle.json 或 index.json")
            if meta_info.size > 16 * 1024 * 1024 or index_info.size > 16 * 1024 * 1024:
                raise BundleError("离线包描述文件过大")
            meta = json.loads(tar.extractfile(meta_info).read())
            index = json.loads(tar.extractfile(index_info).read()).get("manifests") or []
    except tarfile.TarError as exc:
        raise BundleError(f"无法读取离线包（tar 格式错误或文件不完整）：{exc}") from exc
    except ValueError as exc:
        raise BundleError(f"离线包描述文件不是合法的 JSON：{exc}") from exc
    if meta.get("format") != BUNDLE_FORMAT:
        raise BundleError(f"不支持的离线包格式：{meta.get('format')}")
    return Bundle(path, meta, index, members)


async def open_bundle(path: Path) -> Bundle:
    return await asyncio.to_thread(_read_layout, path)


def summary(bundle: Bundle) -> dict:
    return {
        "created": bundle.meta.get("created"),
        "source": bundle.meta.get("source"),
        "total_bytes": bundle.meta.get("total_bytes"),
        "items": bundle.meta.get("items") or [],
    }


class _Reader:
    """Verified streaming reads of blobs out of the bundle tar."""

    def __init__(self, bundle: Bundle, tick) -> None:
        self.bundle = bundle
        self.tick = tick
        self._tar = tarfile.open(bundle.path, "r:")

    def close(self) -> None:
        self._tar.close()

    def read_small(self, digest: str, limit: int = 16 * 1024 * 1024) -> bytes:
        info = self.bundle.open_member(blob_name(digest))
        if info.size > limit:
            raise BundleError(f"清单 {digest[:19]} 过大")
        data = self._tar.extractfile(info).read()
        if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise BundleError(f"{digest[:19]} 校验失败：离线包已损坏")
        return data

    def size(self, digest: str) -> int:
        return self.bundle.open_member(blob_name(digest)).size

    async def stream(self, digest: str) -> AsyncIterator[bytes]:
        info = self.bundle.open_member(blob_name(digest))
        fh = self._tar.extractfile(info)
        sha = hashlib.sha256()
        while True:
            chunk = await asyncio.to_thread(fh.read, _CHUNK)
            if not chunk:
                break
            sha.update(chunk)
            await self.tick(len(chunk))
            yield chunk
        if "sha256:" + sha.hexdigest() != digest:
            raise BundleError(f"{digest[:19]} 校验失败：离线包已损坏，请重新拷贝")


def _items(bundle: Bundle) -> list[tuple[refs.Target, dict]]:
    out = []
    for entry in bundle.index:
        annotations = entry.get("annotations") or {}
        kind, ref = annotations.get(KIND_KEY), annotations.get(REF_KEY)
        if kind not in ("image", "ollama", "hf", "file") or not isinstance(ref, str):
            continue
        target = refs.target(kind, ref)  # re-validates everything taken from the bundle
        if annotations.get(REF_NAME) != target.path:
            raise BundleError(f"离线包条目 {ref} 的名称与内容不符")
        if not _DIGEST_RE.match(entry.get("digest", "")):
            raise BundleError(f"离线包条目 {ref} 的摘要无效")
        out.append((target, entry))
    return out


def _children(top_body: bytes, top_media: str) -> list[dict]:
    if top_media not in INDEX_TYPES:
        return []
    return json.loads(top_body).get("manifests") or []


def _layer_entries(body: bytes) -> list[dict]:
    doc = json.loads(body)
    return [e for e in [doc.get("config") or {}, *(doc.get("layers") or [])] if e.get("digest")]


# ---- import: into a registry -------------------------------------------------------------


async def push_item(reader: _Reader, dst: Registry, namespace: str, target, entry) -> str:
    repo = f"{namespace}/{target.repo}"
    top_body = reader.read_small(entry["digest"])
    top_media = entry.get("mediaType") or json.loads(top_body).get("mediaType", "")
    manifests = [
        (c["digest"], reader.read_small(c["digest"]), c.get("mediaType", ""))
        for c in _children(top_body, top_media)
    ]
    for body in [b for _, b, _ in manifests] or [top_body]:
        for layer in _layer_entries(body):
            digest = layer["digest"]
            if await dst.blob_exists(repo, digest, push=True):
                await reader.tick(reader.size(digest))
                continue
            await dst.push_blob(repo, digest, reader.size(digest), reader.stream(digest))
    for digest, body, media in manifests:
        await dst.put_manifest(repo, digest, body, media)
    await dst.put_manifest(repo, target.tag, top_body, top_media)
    commit = (json.loads(top_body).get("annotations") or {}).get(
        "org.opencontainers.image.revision"
    )
    if target.kind == "hf" and isinstance(commit, str) and commit and commit != target.tag:
        await dst.put_manifest(repo, commit, top_body, top_media)
    return f"{dst.host}/{repo}:{target.tag}"


# ---- import: onto local disk ---------------------------------------------------------------


async def _write_file(reader: _Reader, digest: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".dlmodel-part")
    try:
        with part.open("wb") as fh:
            async for chunk in reader.stream(digest):
                await asyncio.to_thread(fh.write, chunk)
        part.replace(dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


async def materialize_hf(reader: _Reader, target, entry, model_root: str) -> str:
    from app.downloaders.swr import _hf_files
    from app.paths import hf_model_dir

    name = target.ref.split("@", 1)[0]
    dest = hf_model_dir(model_root, name)
    files = _hf_files(json.loads(reader.read_small(entry["digest"])))  # validates every path
    for item in files:
        safe_path_under(dest, item.path)
    for item in files:
        await _write_file(reader, f"sha256:{item.sha256}", safe_path_under(dest, item.path))
    return str(dest)


async def materialize_file(reader: _Reader, target, entry, model_root: str) -> str:
    from app.downloaders.release_file import local_path

    doc = json.loads(reader.read_small(entry["digest"]))
    layers = doc.get("layers") or []
    if len(layers) != 1:
        raise BundleError(f"{target.ref}：文件条目应只有一个层")
    dest = local_path(model_root, target.ref)
    await _write_file(reader, layers[0]["digest"], dest)
    return str(dest)


async def materialize_ollama(reader: _Reader, target, entry, model_root: str) -> str:
    from app.downloaders.swr import _ollama_blobs
    from app.paths import ollama_root

    models = ollama_root(model_root) / "models"
    body = reader.read_small(entry["digest"])
    blobs = _ollama_blobs(json.loads(body))  # validates digests / sizes
    repo, tag = refs.split_ref(target.ref)
    model = repo.removeprefix(f"{refs.OLLAMA_HOST}/")
    manifest_path = safe_path_under(models, "manifests", refs.OLLAMA_HOST, *model.split("/"), tag)
    for hex_digest, _size in blobs:
        final = models / "blobs" / f"sha256-{hex_digest}"
        if final.is_file() and final.stat().st_size == _size:
            await reader.tick(_size)
            continue
        await _write_file(reader, f"sha256:{hex_digest}", final)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(body)
    return f"{model}:{tag}（{models}）"


def _pick_platform(children: list[dict], arch: str) -> dict:
    wanted = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    for child in children:
        platform = child.get("platform") or {}
        if platform.get("os") == "linux" and platform.get("architecture") == wanted:
            return child
    for child in children:
        if (child.get("platform") or {}).get("architecture") not in ("unknown", None):
            return child
    raise BundleError("多架构镜像中没有可用的平台")


async def docker_archive(
    reader: _Reader, target, entry, arch: str
) -> tuple[AsyncIterator[bytes], str]:
    """A ``docker load`` tar (docker-archive format) for one platform of the image."""
    top_body = reader.read_small(entry["digest"])
    top_media = entry.get("mediaType") or ""
    children = _children(top_body, top_media)
    body = reader.read_small(_pick_platform(children, arch)["digest"]) if children else top_body
    doc = json.loads(body)
    config = doc["config"]["digest"]
    layers = [layer["digest"] for layer in doc.get("layers") or []]
    repo, tag = refs.split_ref(target.ref)
    short = repo.removeprefix("docker.io/library/").removeprefix("docker.io/")
    repo_tags = [] if tag.startswith("sha256:") else [f"{short}:{tag}"]
    manifest = [
        {
            "Config": blob_name(config),
            "RepoTags": repo_tags,
            "Layers": [blob_name(d) for d in layers],
        }
    ]

    async def chunks() -> AsyncIterator[bytes]:
        buf = io.BytesIO()
        tar = TarWriter(buf)
        for digest in [config, *layers]:
            tar._header(blob_name(digest), reader.size(digest))
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
            async for chunk in reader.stream(digest):
                yield chunk
            tar._pad(reader.size(digest))
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
        tar.add_bytes("manifest.json", json.dumps(manifest).encode())
        tar.close()
        yield buf.getvalue()

    return chunks(), (repo_tags[0] if repo_tags else short)


def item_size(reader: _Reader, entry: dict) -> int:
    """Bytes an import of this entry reads (for progress)."""
    top_body = reader.read_small(entry["digest"])
    children = _children(top_body, entry.get("mediaType") or "")
    total = 0
    for body in [reader.read_small(c["digest"]) for c in children] or [top_body]:
        total += sum(reader.size(e["digest"]) for e in _layer_entries(body))
    return total


__all__ = [
    "Bundle",
    "BundleError",
    "Cancelled",
    "check_name",
    "export_bundle",
    "open_bundle",
    "plan_item",
    "summary",
]
