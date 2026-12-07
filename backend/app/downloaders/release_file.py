"""GitHub Release files on the edge: mirror artifact → overseas relay → GitHub.

A synced file is a one-layer OCI artifact at
``<mirror>/<namespace>/files/github.com/<owner>/<repo>:<tag>__<file>`` whose
layer digest is the file's sha256 and whose ``org.opencontainers.image.source``
annotation is the original URL (the docker-registry-mirrors file contract).
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote

from app.aria2_client import Aria2Client
from app.downloaders.base import LogCallback, ProgressCallback
from app.downloaders.hf import _verify_cached
from app.downloaders.progress import format_bytes
from app.downloaders.swr import _fetch_blob, blob_url, configured_mirror, open_registry
from app.paths import safe_path_under
from app.sync import refs


def local_path(model_root: str, raw_url: str) -> Path:
    """Where a release file is stored: MODEL_ROOT/files/github.com/<o>/<r>/<tag>/<file>."""
    url, repo, _registry_tag, filename = refs.file(raw_url)
    # The release tag from the URL (the registry tag is "<tag>__<file>", sanitized).
    release_tag = unquote(refs._FILE_URL_RE.match(url)[3])
    name = unquote(filename)
    for part, label in ((release_tag, "标签"), (name, "文件名")):
        if not part or "/" in part or "\\" in part or part.startswith("."):
            raise ValueError(f"{label}不安全：{part}")
    return safe_path_under(Path(model_root), *repo.split("/"), release_tag, name)


async def mirror_artifact(target: refs.Target) -> tuple[str, int] | None:
    """(digest, size) of the mirrored file, or None when not synced (or stale)."""
    mirror = configured_mirror()
    if mirror is None:
        return None
    async with open_registry(mirror) as registry:
        manifest = await registry.get_manifest(f"{mirror.namespace}/{target.repo}", target.tag)
    if manifest is None:
        return None
    doc = json.loads(manifest.body)
    if (doc.get("annotations") or {}).get("org.opencontainers.image.source") != target.ref:
        return None  # same tag, different URL: not ours
    layers = doc.get("layers") or []
    if len(layers) != 1:
        return None
    return layers[0]["digest"], int(layers[0]["size"])


async def download_from_mirror(
    target: refs.Target,
    dest: Path,
    digest: str,
    size: int,
    *,
    aria2: Aria2Client | None,
    connections: int,
    retries: int,
    on_progress: ProgressCallback,
    on_log: LogCallback,
) -> None:
    from app.downloaders.swr import Mirror

    mirror = configured_mirror()
    assert mirror is not None
    sha = digest.removeprefix("sha256:")
    if (
        dest.is_file()
        and dest.stat().st_size == size
        and await _verify_cached(dest, sha, on_progress)
    ):
        await on_log(f"已存在且校验通过：{dest.name}")
        await on_progress(size, size, 0.0)
        return
    repo = f"{mirror.namespace}/{target.repo}"
    await on_log(f"使用国内镜像下载 {dest.name}（{format_bytes(size)}）")
    await on_progress(0, size, None)
    use_aria2 = aria2 is not None and await aria2.is_available()
    await _fetch_blob(
        blob_url(Mirror(mirror.registry, mirror.namespace), repo, digest),
        dest,
        mirror=Mirror(mirror.registry, mirror.namespace),
        repo=repo,
        aria2=aria2,
        use_aria2=use_aria2,
        connections=connections,
        on_progress=on_progress,
        on_log=on_log,
        retries=retries,
    )
    if not await _verify_cached(dest, sha, on_progress):
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"{dest.name} 校验失败（SHA-256 与镜像清单不一致），已删除，请重试")
    await on_progress(size, size, 0.0)
