"""Domestic mirror: models synced to an OCI registry (Huawei Cloud SWR by default).

The companion project sreyun/docker-registry-mirrors copies Hugging Face repos
and Ollama models into a public registry namespace inside mainland China:

* Hugging Face ``Org/Model`` → ``<mirror>/models/huggingface.co/<org>/<model>``
  (lower-cased), tagged with the branch name and the full commit sha. Every file
  is one layer; its relative path is the ``org.opencontainers.image.title``
  annotation and its digest is the file's sha256.
* Ollama ``library/qwen3:0.6b`` → ``<mirror>/registry.ollama.ai/library/qwen3:0.6b``,
  a byte-for-byte copy of Ollama's own manifest and blobs.

Pulling from there is anonymous, served by a domestic CDN, and every file
carries an exact size and sha256, so a model that is already synced downloads
much faster than through ModelScope or hf-mirror, and is verified end to end.
A model that is not synced simply is not offered (``None``): callers fall back.

Authentication follows the standard registry token flow (``WWW-Authenticate:
Bearer realm=…``), so a fork that mirrors into another registry works too.
Blob requests redirect to short-lived presigned object-storage URLs; a fresh
token and redirect are taken per file and never cached.

Private / intranet mirrors (a customer's Harbor, SWR enterprise edition, a
``registry:2`` in the DMZ) are supported too: ``SWR_MIRROR_USERNAME`` /
``SWR_MIRROR_PASSWORD`` for pull credentials (token or plain Basic auth),
``SWR_MIRROR_CA_FILE`` for a self-signed certificate, and an ``http://`` prefix
on ``SWR_MIRROR`` for a plain-HTTP registry.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx

from app.aria2_client import Aria2Client, aria2_control_path
from app.config import get_settings
from app.downloaders.base import DownloadControl, LogCallback, ProgressCallback
from app.downloaders.hf import (
    Aria2OutputMissing,
    _download_with_aria2,
    _file_progress,
    _verify_cached,
)
from app.downloaders.progress import format_bytes
from app.downloaders.sdk_fallback import http_download
from app.paths import safe_path_under

DEFAULT_MIRROR = "swr.cn-east-3.myhuaweicloud.com/sreyun"
SYNC_MODEL_URL = (
    "https://github.com/sreyun/docker-registry-mirrors/issues/new?template=sync-model.yml"
)
SYNC_IMAGE_URL = (
    "https://github.com/sreyun/docker-registry-mirrors/issues/new?template=sync-image.yml"
)

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
OLLAMA_HOST = "registry.ollama.ai"

_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
# <registry host[:port]>/<namespace>[/<sub>…]
_MIRROR_RE = re.compile(
    r"^(?P<registry>[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?)"
    r"/(?P<namespace>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)$"
)
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
# Same rule the mirror applies when it publishes: plain relative path segments.
_TITLE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
_HF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_OLLAMA_PART_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_CHALLENGE_RE = re.compile(r'(\w+)="([^"]*)"')


class MirrorDisabled(Exception):
    """``SWR_MIRROR`` is empty / ``off``: the domestic mirror is not consulted."""


@dataclass(frozen=True)
class Mirror:
    registry: str
    namespace: str
    scheme: str = "https"

    @property
    def insecure(self) -> bool:
        return self.scheme == "http"


@dataclass(frozen=True)
class MirrorFile:
    path: str
    size: int
    sha256: str


def parse_mirror(raw: str | None) -> Mirror | None:
    """``registry/namespace`` → ``Mirror``; empty or ``off`` disables it."""
    value = (raw or "").strip().lower()
    scheme = "http" if value.startswith("http://") else "https"
    for prefix in ("https://", "http://"):
        value = value.removeprefix(prefix)
    value = value.strip("/")
    if value in {"", "off", "none", "false", "0", "disabled"}:
        return None
    match = _MIRROR_RE.match(value)
    if not match or ".." in value:
        raise ValueError(f"SWR_MIRROR 格式应为 <域名>/<命名空间>：{raw}")
    if match["registry"].split(":")[0] in ("localhost", "127.0.0.1"):
        scheme = "http"  # local registry:2 / tests
    return Mirror(match["registry"], match["namespace"], scheme)


def configured_mirror() -> Mirror | None:
    return parse_mirror(get_settings().swr_mirror)


def mirror_credentials() -> tuple[str, str] | None:
    """Pull credentials for a private mirror (None: anonymous, the public SWR case)."""
    settings = get_settings()
    if settings.swr_mirror_username and settings.swr_mirror_password:
        return settings.swr_mirror_username, settings.swr_mirror_password
    return None


def mirror_verify() -> ssl.SSLContext | bool:
    """TLS verification for the mirror: system roots plus ``SWR_MIRROR_CA_FILE``."""
    return tls_verify(get_settings().swr_mirror_ca_file, "SWR_MIRROR_CA_FILE")


def tls_verify(ca_file: str | None, setting: str) -> ssl.SSLContext | bool:
    """System roots, plus ``ca_file`` when one is configured."""
    ca_file = (ca_file or "").strip()
    if not ca_file:
        return True
    if not os.path.isfile(ca_file):
        raise RuntimeError(f"{setting} 指向的证书文件不存在：{ca_file}")
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca_file)
    return context


def mirror_needs_python_tls() -> bool:
    """aria2 runs in its own container and cannot see a custom CA: use HTTP downloads."""
    return bool((get_settings().swr_mirror_ca_file or "").strip())


def open_registry(mirror: Mirror):
    """A :class:`~app.sync.registry.Registry` for the mirror, with its credentials / TLS."""
    from app.sync.registry import Registry

    user, password = mirror_credentials() or (None, None)
    client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, verify=mirror_verify())
    registry = Registry(
        mirror.registry, username=user, password=password, insecure=mirror.insecure, client=client
    )
    registry._owns_client = True  # close the client together with the registry
    return registry


def docker_auth(image: str) -> dict | None:
    """X-Registry-Auth payload when ``image`` comes from a private mirror."""
    mirror = configured_mirror()
    creds = mirror_credentials()
    if mirror is None or creds is None or not image.startswith(f"{mirror.registry}/"):
        return None
    return {"username": creds[0], "password": creds[1], "serveraddress": mirror.registry}


def hf_repo_path(mirror: Mirror, name: str) -> str | None:
    if not _HF_NAME_RE.match(name) or ".." in name:
        return None
    return f"{mirror.namespace}/models/huggingface.co/{name.lower()}"


def ollama_ref(name: str) -> tuple[str, str] | None:
    """``qwen3`` → (``library/qwen3``, ``latest``); None for non-library hosts."""
    raw = name.strip().removeprefix(f"{OLLAMA_HOST}/")
    for prefix in ("https://", "http://"):
        raw = raw.removeprefix(prefix)
    raw = raw.removeprefix("ollama.com/").removeprefix("www.ollama.com/")
    if "/" not in raw:
        raw = f"library/{raw}"
    repo, _, tag = raw.partition(":")
    tag = tag or "latest"
    parts = repo.split("/")
    if len(parts) != 2 or not all(_OLLAMA_PART_RE.match(p) for p in parts):
        return None  # hf.co/… and other hosts are not mirrored
    if not _REF_RE.match(tag):
        return None
    return repo, tag


def _base(mirror: Mirror) -> str:
    return f"{mirror.scheme}://{mirror.registry}"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, verify=mirror_verify())


async def _token(client: httpx.AsyncClient, mirror: Mirror, repo: str) -> str | None:
    """``Authorization`` value for pulling ``repo`` ("" = none needed); None when refused.

    SWR answers 401 for repositories that do not exist (instead of a token that
    later 404s), so a refusal here means "not synced".
    """
    creds = mirror_credentials()
    probe = await client.get(f"{_base(mirror)}/v2/")
    challenge = probe.headers.get("www-authenticate", "")
    if probe.status_code == 200 and not challenge:
        return ""  # open registry: no token needed
    if challenge.lower().startswith("basic "):
        if creds is None:
            raise RuntimeError(
                "镜像仓库需要账号密码：设置 SWR_MIRROR_USERNAME / SWR_MIRROR_PASSWORD"
            )
        return "Basic " + base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
    if not challenge.lower().startswith("bearer "):
        raise RuntimeError(f"镜像仓库不支持匿名拉取（HTTP {probe.status_code}）")
    params = dict(_CHALLENGE_RE.findall(challenge))
    realm = params.get("realm", "")
    # A plain-HTTP intranet registry may run its token service over HTTP too.
    if not realm.startswith(("https://", "http://") if mirror.insecure else ("https://",)):
        raise RuntimeError("镜像仓库返回了无效的认证地址")
    query = {"scope": f"repository:{repo}:pull"}
    if params.get("service"):
        query["service"] = params["service"]
    resp = await client.get(
        f"{realm}?{urlencode(query)}", auth=httpx.BasicAuth(*creds) if creds else None
    )
    if resp.status_code in (401, 403, 404):
        return None
    resp.raise_for_status()
    body = resp.json()
    token = body.get("token") or body.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("镜像仓库未返回访问令牌")
    return f"Bearer {token}"


def _auth(value: str) -> dict[str, str]:
    return {"Authorization": value} if value else {}


async def _manifest(
    client: httpx.AsyncClient, mirror: Mirror, repo: str, ref: str, accept: str
) -> tuple[bytes, str] | None:
    """(raw manifest bytes, token) or None when the repo / tag is not synced."""
    token = await _token(client, mirror, repo)
    if token is None:
        return None
    resp = await client.get(
        f"{_base(mirror)}/v2/{repo}/manifests/{ref}",
        headers={**_auth(token), "Accept": accept},
    )
    if resp.status_code in (401, 403, 404):
        return None
    resp.raise_for_status()
    return resp.content, token


def blob_url(mirror: Mirror, repo: str, digest: str) -> str:
    return f"{_base(mirror)}/v2/{repo}/blobs/{digest}"


def _hf_files(manifest: dict) -> list[MirrorFile]:
    files: list[MirrorFile] = []
    for layer in manifest.get("layers") or []:
        path = (layer.get("annotations") or {}).get("org.opencontainers.image.title", "")
        digest = layer.get("digest", "")
        size = layer.get("size")
        if (
            not isinstance(path, str)
            or not _TITLE_RE.match(path)
            or ".." in path.split("/")
            or not isinstance(digest, str)
            or not _DIGEST_RE.match(digest)
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
        ):
            raise RuntimeError(f"镜像清单包含不安全或无效的文件条目：{path!r}")
        files.append(MirrorFile(path, size, digest.removeprefix("sha256:")))
    if not files:
        raise RuntimeError("镜像清单中没有文件")
    return files


@dataclass(frozen=True)
class HfSnapshot:
    repo: str
    commit: str
    files: list[MirrorFile]

    @property
    def total(self) -> int:
        return sum(f.size for f in self.files)


async def hf_snapshot(
    name: str, revision: str | None, mirror: Mirror | None
) -> HfSnapshot | None:
    """The mirrored snapshot of ``name@revision``, or None when not synced."""
    if mirror is None:
        return None
    repo = hf_repo_path(mirror, name)
    ref = (revision or "main").strip()
    if repo is None or not _REF_RE.match(ref):
        return None
    async with _client() as client:
        found = await _manifest(client, mirror, repo, ref, OCI_MANIFEST)
    if found is None:
        return None
    _remember_token(mirror, repo, found[1])
    manifest = json.loads(found[0])
    commit = (manifest.get("annotations") or {}).get(
        "org.opencontainers.image.revision", ""
    )
    return HfSnapshot(repo, commit if isinstance(commit, str) else "", _hf_files(manifest))


# Pull tokens live ~15 min. Reusing one for 10 min saves two round trips per
# file (noticeable on repos with dozens of small files); a transfer that may have
# outlived it asks for a fresh one (``refresh=True``).
_TOKEN_TTL_SEC = 600.0
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}


def _remember_token(mirror: Mirror, repo: str, token: str) -> None:
    if len(_token_cache) > 256:
        _token_cache.clear()
    _token_cache[(mirror.registry, repo)] = (token, time.monotonic())


async def _fresh_blob_auth(
    mirror: Mirror, repo: str, *, refresh: bool = False
) -> tuple[dict[str, str], list[str]]:
    key = (mirror.registry, repo)
    cached = _token_cache.get(key)
    now = time.monotonic()
    if cached is not None and not refresh and now - cached[1] < _TOKEN_TTL_SEC:
        token = cached[0]
    else:
        async with _client() as client:
            fetched = await _token(client, mirror, repo)
        if fetched is None:
            _token_cache.pop(key, None)
            raise RuntimeError("镜像仓库拒绝访问（模型可能已被移除）")
        token = fetched
        _remember_token(mirror, repo, token)
    headers = _auth(token)
    return headers, [f"{k}: {v}" for k, v in headers.items()]


async def _fetch_blob(
    url: str,
    file_dest: Path,
    *,
    mirror: Mirror,
    repo: str,
    aria2: Aria2Client | None,
    use_aria2: bool,
    connections: int,
    on_progress: ProgressCallback,
    on_log: LogCallback,
    retries: int,
) -> bool:
    """One blob via aria2 (multi-connection) with HTTP resume as fallback.

    Returns whether aria2 is still fit for the next files (same contract as the
    Hugging Face downloader).
    """
    headers, aria2_headers = await _fresh_blob_auth(mirror, repo)
    if use_aria2 and aria2 is not None and not mirror_needs_python_tls():
        try:
            await _download_with_aria2(
                url,
                file_dest,
                aria2,
                connections,
                on_progress,
                headers=aria2_headers,
                max_tries=max(1, retries + 1),
            )
            return True
        except DownloadControl:
            raise
        except Aria2OutputMissing as exc:
            await on_log(f"⚠ {exc}；本任务后续改用 HTTP 下载")
            use_aria2 = False
        except Exception as exc:
            await on_log(f"aria2 下载 {file_dest.name} 失败：{exc}；回退到 HTTP 断点续传")
        # The token may have expired during a long aria2 transfer.
        headers, _ = await _fresh_blob_auth(mirror, repo, refresh=True)
    await http_download(
        url,
        file_dest,
        on_progress=on_progress,
        headers=headers,
        retries=retries,
        on_log=on_log,
        verify=mirror_verify(),
    )
    return use_aria2


async def download_swr_hf(
    snapshot: HfSnapshot,
    name: str,
    dest: Path,
    *,
    mirror: Mirror,
    aria2: Aria2Client | None,
    connections: int,
    on_progress: ProgressCallback,
    on_log: LogCallback,
    retries: int | None = None,
    verify: bool | None = None,
) -> None:
    if retries is None:
        retries = max(0, int(get_settings().download_retries))
    if verify is None:
        verify = bool(get_settings().verify_downloads)
    files = snapshot.files
    for item in files:  # jail every path before touching disk
        safe_path_under(Path(dest), item.path)
    total = snapshot.total
    commit = f"（提交 {snapshot.commit[:12]}）" if snapshot.commit else ""
    await on_log(
        f"使用国内镜像 {mirror.registry}/{mirror.namespace}{commit}："
        f"{len(files)} 个文件，共 {format_bytes(total)}"
    )
    await on_progress(0, total or None, None)
    use_aria2 = aria2 is not None and await aria2.is_available()
    done = 0
    for index, item in enumerate(files, start=1):
        file_path = safe_path_under(Path(dest), item.path)
        file_progress = _file_progress(on_progress, done, total, 0)
        if (
            file_path.is_file()
            and file_path.stat().st_size == item.size
            and not aria2_control_path(file_path).exists()
        ):
            if not verify or await _verify_cached(file_path, item.sha256, file_progress):
                await on_log(f"({index}/{len(files)}) 已存在，跳过 {item.path}")
                done += item.size
                await on_progress(done, total or None, 0.0)
                continue
            await on_log(f"({index}/{len(files)}) {item.path} 已存在但校验不一致，重新下载")
            file_path.unlink(missing_ok=True)
        await on_log(f"({index}/{len(files)}) 正在下载 {item.path}")
        use_aria2 = await _fetch_blob(
            blob_url(mirror, snapshot.repo, f"sha256:{item.sha256}"),
            file_path,
            mirror=mirror,
            repo=snapshot.repo,
            aria2=aria2,
            use_aria2=use_aria2,
            connections=connections,
            on_progress=file_progress,
            on_log=on_log,
            retries=retries,
        )
        if not file_path.is_file():
            raise RuntimeError(f"{item.path} 下载结束但未写入 {file_path}")
        if verify and not await _verify_cached(file_path, item.sha256, file_progress):
            file_path.unlink(missing_ok=True)
            raise RuntimeError(
                f"{item.path} 校验失败（SHA-256 与镜像清单不一致），已删除损坏的文件，请重试"
            )
        done += item.size
        await on_progress(done, total or None, 0.0)
    await on_log(f"国内镜像下载完成：{name}")


# --- Ollama ---------------------------------------------------------------


_blob_locks: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class OllamaSnapshot:
    repo: str  # registry path, e.g. sreyun/registry.ollama.ai/library/qwen3
    model: str  # library/qwen3
    tag: str
    manifest: bytes
    blobs: list[tuple[str, int]]  # (sha256 hex, size), config first

    @property
    def total(self) -> int:
        return sum(size for _, size in self.blobs)


def _ollama_blobs(manifest: dict) -> list[tuple[str, int]]:
    entries = [manifest.get("config") or {}, *(manifest.get("layers") or [])]
    blobs: list[tuple[str, int]] = []
    seen: set[str] = set()
    for entry in entries:
        digest = entry.get("digest", "")
        size = entry.get("size")
        if (
            not isinstance(digest, str)
            or not _DIGEST_RE.match(digest)
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
        ):
            raise RuntimeError("Ollama 镜像清单包含无效的条目")
        hex_digest = digest.removeprefix("sha256:")
        if hex_digest not in seen:
            seen.add(hex_digest)
            blobs.append((hex_digest, size))
    if len(blobs) < 2:
        raise RuntimeError("Ollama 镜像清单中没有模型层")
    return blobs


async def ollama_snapshot(name: str, mirror: Mirror | None) -> OllamaSnapshot | None:
    if mirror is None:
        return None
    ref = ollama_ref(name)
    if ref is None:
        return None
    model, tag = ref
    repo = f"{mirror.namespace}/{OLLAMA_HOST}/{model}"
    async with _client() as client:
        found = await _manifest(client, mirror, repo, tag, DOCKER_MANIFEST)
    if found is None:
        return None
    _remember_token(mirror, repo, found[1])
    raw = found[0]
    return OllamaSnapshot(repo, model, tag, raw, _ollama_blobs(json.loads(raw)))


async def _ollama_sees(base_url: str, name: str) -> bool | None:
    """True/False when Ollama answered; None when it could not be reached."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(f"{base_url.rstrip('/')}/api/show", json={"model": name})
    except httpx.HTTPError:
        return None
    if resp.status_code == 404:
        return False
    return resp.is_success or None


async def download_swr_ollama(
    snapshot: OllamaSnapshot,
    name: str,
    models_dir: Path,
    *,
    mirror: Mirror,
    base_url: str,
    aria2: Aria2Client | None,
    connections: int,
    on_progress: ProgressCallback,
    on_log: LogCallback,
    retries: int | None = None,
) -> bool:
    """Write the model straight into Ollama's store; False → caller should pull.

    Only meaningful when ``models_dir`` is the directory the Ollama server reads
    (the bundled compose profile mounts ``MODEL_ROOT/ollama`` as ``/root/.ollama``).
    The result is confirmed through ``/api/show``; if Ollama answers but does not
    see the model, the files written here are removed and False is returned.
    """
    if retries is None:
        retries = max(0, int(get_settings().download_retries))
    blobs_dir = models_dir / "blobs"
    tmp_dir = models_dir / ".dlmodel-tmp"  # outside blobs/: Ollama prunes unknown names
    manifest_path = safe_path_under(
        models_dir, "manifests", OLLAMA_HOST, *snapshot.model.split("/"), snapshot.tag
    )
    blobs_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    total = snapshot.total
    await on_log(
        f"使用国内镜像 {mirror.registry}/{mirror.namespace}：{snapshot.model}:{snapshot.tag}，"
        f"共 {format_bytes(total)}，直接写入 Ollama 模型目录"
    )
    await on_progress(0, total or None, None)
    use_aria2 = aria2 is not None and await aria2.is_available()
    written: list[Path] = []
    done = 0
    for index, (digest, size) in enumerate(snapshot.blobs, start=1):
        # Concurrent pulls that share a layer (or qwen3 vs qwen3:latest) must not
        # write / rename the same part file at once.
        async with _blob_locks.setdefault(digest, asyncio.Lock()):
            final = blobs_dir / f"sha256-{digest}"
            file_progress = _file_progress(on_progress, done, total, 0)
            if final.is_file() and final.stat().st_size == size:
                if await _verify_cached(final, digest, file_progress):
                    await on_log(f"({index}/{len(snapshot.blobs)}) 已存在 {digest[:12]}")
                    done += size
                    await on_progress(done, total or None, 0.0)
                    continue
            part = tmp_dir / f"sha256-{digest}"
            await on_log(
                f"({index}/{len(snapshot.blobs)}) 正在下载 {digest[:12]}（{format_bytes(size)}）"
            )
            use_aria2 = await _fetch_blob(
                blob_url(mirror, snapshot.repo, f"sha256:{digest}"),
                part,
                mirror=mirror,
                repo=snapshot.repo,
                aria2=aria2,
                use_aria2=use_aria2,
                connections=connections,
                on_progress=file_progress,
                on_log=on_log,
                retries=retries,
            )
            if not part.is_file() or not await _verify_cached(part, digest, file_progress):
                part.unlink(missing_ok=True)
                raise RuntimeError(f"Ollama 模型层 {digest[:12]} 校验失败，已删除，请重试")
            os.replace(part, final)
            written.append(final)
            done += size
            await on_progress(done, total or None, 0.0)

    # The manifest goes last and atomically: Ollama must never see a model whose
    # layers are still missing.
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_manifest = tmp_dir / f"manifest-{secrets.token_hex(6)}.json"  # unique per pull
    await asyncio.to_thread(tmp_manifest.write_bytes, snapshot.manifest)
    previous = manifest_path.read_bytes() if manifest_path.is_file() else None
    os.replace(tmp_manifest, manifest_path)

    # Ask by the canonical name: "ollama.com/qwen3" is valid input but /api/show
    # only knows "qwen3:latest", and a false "not found" would roll back the pull.
    short = snapshot.model.removeprefix("library/")
    seen = await _ollama_sees(base_url, f"{short}:{snapshot.tag}")
    if seen is False:
        # Ollama is up but reads another store (external OLLAMA_BASE_URL): undo.
        if previous is None:
            manifest_path.unlink(missing_ok=True)
        else:
            manifest_path.write_bytes(previous)
        for path in written:
            path.unlink(missing_ok=True)
        await on_log("Ollama 服务未识别写入的模型（可能使用了独立的模型目录），改用 Ollama 拉取")
        return False
    if seen is None:
        await on_log("⚠ 已写入 Ollama 模型目录，但暂时无法连接 Ollama 确认；启动后即可使用")
    await on_log(f"国内镜像下载完成：{name}")
    return True
