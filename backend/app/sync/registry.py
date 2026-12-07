"""Minimal async OCI distribution client (pull + push), standard library + httpx.

Enough of the distribution spec for the sync engine: manifests (single and
multi-arch), blob existence checks, streamed blob download, chunked streamed
blob upload, and manifest push. Authentication follows the registry's
``WWW-Authenticate`` challenge (Bearer token realm with optional basic
credentials, or plain Basic), so it works against Docker Hub, GHCR, Quay,
registry.k8s.io, the Ollama registry, Huawei SWR, Harbor and ``registry:2``.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import urlencode, urljoin

import httpx

MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
INDEX_TYPES = MANIFEST_TYPES[:2]
CHUNK = 16 * 1024 * 1024
_CHALLENGE = re.compile(r'(\w+)="([^"]*)"')
_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=300.0, pool=30.0)


class RegistryError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Manifest:
    body: bytes
    media_type: str
    digest: str

    @property
    def is_index(self) -> bool:
        return self.media_type in INDEX_TYPES


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def api_host(host: str) -> str:
    """Docker Hub's API lives on a different host than its references."""
    return "registry-1.docker.io" if host == "docker.io" else host


def _scheme(host: str, insecure: bool) -> str:
    bare = host.split(":")[0]
    return "http" if insecure or bare in ("localhost", "127.0.0.1") else "https"


class Registry:
    def __init__(
        self,
        host: str,
        *,
        username: str | None = None,
        password: str | None = None,
        insecure: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.host = host
        self.base = f"{_scheme(host, insecure)}://{api_host(host)}"
        self._creds = (username, password) if username and password else None
        self._client = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
        self._owns_client = client is None
        self._tokens: dict[str, str] = {}
        self._basic = False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Registry:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    # ---- auth ---------------------------------------------------------------

    def _auth_headers(self, scope: str) -> dict[str, str]:
        if self._basic and self._creds:
            raw = f"{self._creds[0]}:{self._creds[1]}".encode()
            return {"Authorization": "Basic " + base64.b64encode(raw).decode()}
        token = self._tokens.get(scope)
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _authenticate(self, challenge: str, scope: str) -> None:
        kind = challenge.split(" ", 1)[0].lower()
        if kind == "basic":
            if not self._creds:
                raise RegistryError(401, f"{self.host} 需要用户名密码")
            self._basic = True
            return
        params = dict(_CHALLENGE.findall(challenge))
        realm = params.get("realm", "")
        if not realm.startswith(("https://", "http://")):
            raise RegistryError(401, f"{self.host} 返回了无效的认证地址")
        query = {"scope": scope}
        if params.get("service"):
            query["service"] = params["service"]
        auth = httpx.BasicAuth(*self._creds) if self._creds else None
        resp = await self._client.get(f"{realm}?{urlencode(query)}", auth=auth)
        if resp.status_code in (401, 403):
            raise RegistryError(resp.status_code, f"{self.host} 拒绝访问（{scope}）")
        resp.raise_for_status()
        body = resp.json()
        token = body.get("token") or body.get("access_token")
        if not token:
            raise RegistryError(401, f"{self.host} 未返回访问令牌")
        self._tokens[scope] = token

    async def _send(
        self, method: str, url: str, scope: str, *, headers=None, content=None, stream=False
    ) -> httpx.Response:
        for attempt in range(2):
            request = self._client.build_request(
                method,
                url,
                headers={**(headers or {}), **self._auth_headers(scope)},
                content=content,
            )
            resp = await self._client.send(request, stream=stream)
            if resp.status_code != 401 or attempt == 1:
                return resp
            challenge = resp.headers.get("www-authenticate", "")
            await resp.aclose()
            if not challenge:
                return resp
            try:
                await self._authenticate(challenge, scope)
            except RegistryError as exc:
                # Anonymous pull refused (SWR answers 401 for repositories that do not
                # exist): "not there", reported by the caller as a missing manifest.
                if self._creds is None and scope.endswith(":pull") and exc.status in (401, 403):
                    return resp
                raise
        raise AssertionError("unreachable")

    # ---- reads ----------------------------------------------------------------

    async def get_manifest(self, repo: str, ref: str) -> Manifest | None:
        url = f"{self.base}/v2/{repo}/manifests/{ref}"
        resp = await self._send(
            "GET", url, f"repository:{repo}:pull", headers={"Accept": ", ".join(MANIFEST_TYPES)}
        )
        if resp.status_code in (404,) or (resp.status_code == 401 and not self._creds):
            return None
        _raise_for(resp, f"读取清单 {repo}:{ref}")
        body = resp.content
        media = resp.headers.get("content-type", "").split(";")[0].strip()
        if not media:
            try:
                import json

                media = json.loads(body).get("mediaType", "")
            except ValueError:
                media = ""
        return Manifest(
            body, media, resp.headers.get("docker-content-digest") or sha256_digest(body)
        )

    async def manifest_digest(self, repo: str, ref: str, *, push: bool = False) -> str | None:
        scope = f"repository:{repo}:{'pull,push' if push else 'pull'}"
        resp = await self._send(
            "HEAD",
            f"{self.base}/v2/{repo}/manifests/{ref}",
            scope,
            headers={"Accept": ", ".join(MANIFEST_TYPES)},
        )
        if resp.status_code == 200:
            return resp.headers.get("docker-content-digest")
        return None

    async def blob_exists(self, repo: str, digest: str, *, push: bool = False) -> bool:
        scope = f"repository:{repo}:{'pull,push' if push else 'pull'}"
        resp = await self._send("HEAD", f"{self.base}/v2/{repo}/blobs/{digest}", scope)
        return resp.status_code == 200

    async def iter_blob(self, repo: str, digest: str) -> AsyncIterator[bytes]:
        """Stream a blob, following the redirect to object storage (auth dropped there)."""
        scope = f"repository:{repo}:pull"
        resp = await self._send("GET", f"{self.base}/v2/{repo}/blobs/{digest}", scope, stream=True)
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = urljoin(str(resp.url), resp.headers["location"])
                await resp.aclose()
                resp = await self._client.send(
                    self._client.build_request("GET", location), stream=True
                )
            if resp.status_code != 200:
                await resp.aread()
            _raise_for(resp, f"下载 {repo}@{digest[:19]}")
            async for chunk in resp.aiter_bytes(1024 * 1024):
                yield chunk
        finally:
            await resp.aclose()

    # ---- writes ---------------------------------------------------------------

    async def push_blob(
        self, repo: str, digest: str, size: int, chunks: AsyncIterator[bytes]
    ) -> None:
        """Chunked upload (POST, PATCH…, PUT ?digest=) without buffering whole blobs."""
        scope = f"repository:{repo}:pull,push"
        resp = await self._send("POST", f"{self.base}/v2/{repo}/blobs/uploads/", scope)
        _raise_for(resp, f"开始上传 {repo}", ok=(202,))
        location = urljoin(f"{self.base}/", resp.headers["location"])
        offset = 0
        buffer = bytearray()
        hasher = hashlib.sha256()

        async def flush(data: bytes) -> None:
            nonlocal location, offset
            if not data:
                return
            r = await self._send(
                "PATCH",
                location,
                scope,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"{offset}-{offset + len(data) - 1}",
                    "Content-Length": str(len(data)),
                },
                content=data,
            )
            _raise_for(r, f"上传 {repo}@{digest[:19]}", ok=(202,))
            location = urljoin(f"{self.base}/", r.headers.get("location", location))
            offset += len(data)

        async for chunk in chunks:
            hasher.update(chunk)
            buffer += chunk
            if len(buffer) >= CHUNK:
                await flush(bytes(buffer))
                buffer.clear()
        if "sha256:" + hasher.hexdigest() != digest:
            raise RegistryError(
                400, f"内容摘要不一致：期望 {digest[:19]}，实际 {hasher.hexdigest()[:12]}"
            )
        sep = "&" if "?" in location else "?"
        tail = bytes(buffer)
        r = await self._send(
            "PUT",
            f"{location}{sep}{urlencode({'digest': digest})}",
            scope,
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(tail))},
            content=tail,
        )
        _raise_for(r, f"完成上传 {repo}@{digest[:19]}", ok=(201, 204))
        if offset + len(tail) != size and size >= 0:
            raise RegistryError(400, f"上传大小不一致：{offset + len(tail)} != {size}")

    async def push_bytes(self, repo: str, data: bytes) -> str:
        digest = sha256_digest(data)
        if not await self.blob_exists(repo, digest, push=True):

            async def one() -> AsyncIterator[bytes]:
                yield data

            await self.push_blob(repo, digest, len(data), one())
        return digest

    async def put_manifest(self, repo: str, ref: str, body: bytes, media_type: str) -> str:
        r = await self._send(
            "PUT",
            f"{self.base}/v2/{repo}/manifests/{ref}",
            f"repository:{repo}:pull,push",
            headers={"Content-Type": media_type},
            content=body,
        )
        _raise_for(r, f"写入清单 {repo}:{ref}", ok=(201, 200))
        return r.headers.get("docker-content-digest") or sha256_digest(body)


def _raise_for(resp: httpx.Response, action: str, ok: tuple[int, ...] = (200,)) -> None:
    if resp.status_code in ok:
        return
    detail = ""
    try:  # streamed responses may have no body loaded: never fail while explaining a failure
        errors = resp.json().get("errors") or []
        if errors:
            detail = errors[0].get("message") or errors[0].get("code") or ""
    except Exception:
        detail = ""
    suffix = f"：{detail}" if detail else ""
    raise RegistryError(resp.status_code, f"{action}失败（HTTP {resp.status_code}）{suffix}")
