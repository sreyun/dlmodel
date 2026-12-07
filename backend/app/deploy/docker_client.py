"""Minimal async client for the Docker Engine API (only what deployments need).

Talks to ``/var/run/docker.sock`` (or ``DOCKER_HOST=tcp://…`` / ``unix://…``).
The socket is root-equivalent on the host, so dlmodel only uses it when the
operator mounts it on purpose (``docker-compose.deploy.yml``); everything here
fails soft with :class:`DockerUnavailable` when it is not there.
"""

from __future__ import annotations

import base64
import json
import os
import socket
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

API_VERSION = "v1.41"  # Docker 20.10+: device requests, CDI-free GPU access
_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0)


class DockerUnavailable(RuntimeError):
    """No usable Docker endpoint (socket not mounted, daemon down, no permission)."""


class DockerError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _endpoint() -> tuple[str, httpx.AsyncBaseTransport | None]:
    host = (os.environ.get("DOCKER_HOST") or "").strip()
    if host.startswith("tcp://"):
        return "http://" + host.removeprefix("tcp://").rstrip("/"), None
    path = host.removeprefix("unix://") if host.startswith("unix://") else "/var/run/docker.sock"
    if not Path(path).exists():
        raise DockerUnavailable(f"未挂载 Docker socket（{path}）")
    return "http://docker", httpx.AsyncHTTPTransport(uds=path)


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text.strip()[:300] or f"HTTP {resp.status_code}"
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return f"HTTP {resp.status_code}"


class DockerClient:
    def __init__(
        self, *, base_url: str | None = None, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        if base_url is None:
            base_url, default_transport = _endpoint()
            transport = transport or default_transport
        self._client = httpx.AsyncClient(
            base_url=f"{base_url}/{API_VERSION}", transport=transport, timeout=_TIMEOUT
        )

    async def __aenter__(self) -> DockerClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except (httpx.TransportError, PermissionError, socket.error) as exc:
            # TransportError covers connect / read / timeout / protocol failures.
            raise DockerUnavailable(f"无法连接 Docker：{exc.__class__.__name__} {exc}") from exc
        if resp.status_code >= 400:
            raise DockerError(resp.status_code, _message(resp))
        return resp

    async def info(self) -> dict:
        return (await self._request("GET", "/info")).json()

    async def inspect_container(self, ref: str) -> dict | None:
        try:
            return (await self._request("GET", f"/containers/{ref}/json")).json()
        except DockerError as exc:
            if exc.status == 404:
                return None
            raise

    async def list_containers(self, label: str) -> list[dict]:
        filters = json.dumps({"label": [label]})
        resp = await self._request(
            "GET", "/containers/json", params={"all": "1", "filters": filters}
        )
        return resp.json()

    async def image_exists(self, image: str) -> bool:
        try:
            await self._request("GET", f"/images/{image}/json")
            return True
        except DockerError as exc:
            if exc.status == 404:
                return False
            raise

    async def pull_image(self, image: str) -> AsyncIterator[dict]:
        """Yield the daemon's progress objects; raises on an ``error`` line.

        Images from a private mirror (``SWR_MIRROR_USERNAME``) carry its pull
        credentials in ``X-Registry-Auth``; the daemon never stores them.
        """
        from app.downloaders.swr import docker_auth

        name, tag = split_image(image)
        headers = {}
        auth = docker_auth(image)
        if auth is not None:
            raw = json.dumps(auth).encode()
            headers["X-Registry-Auth"] = base64.urlsafe_b64encode(raw).decode()
        try:
            async with self._client.stream(
                "POST",
                "/images/create",
                params={"fromImage": name, "tag": tag},
                headers=headers,
                timeout=httpx.Timeout(connect=5.0, read=600.0, write=30.0, pool=10.0),
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise DockerError(resp.status_code, _message(resp))
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("error"):
                        raise DockerError(500, str(event["error"]))
                    yield event
        except httpx.TransportError as exc:
            raise DockerUnavailable(f"无法连接 Docker：{exc.__class__.__name__} {exc}") from exc

    async def create_container(self, name: str, spec: dict) -> str:
        resp = await self._request("POST", "/containers/create", params={"name": name}, json=spec)
        return resp.json()["Id"]

    async def start_container(self, ref: str) -> None:
        try:
            await self._request("POST", f"/containers/{ref}/start")
        except DockerError as exc:
            if exc.status != 304:  # already running
                raise

    async def stop_container(self, ref: str, timeout: int = 20) -> None:
        try:
            await self._request(
                "POST",
                f"/containers/{ref}/stop",
                params={"t": str(timeout)},
                timeout=httpx.Timeout(connect=5.0, read=timeout + 30.0, write=30.0, pool=10.0),
            )
        except DockerError as exc:
            if exc.status not in (304, 404):  # already stopped / gone
                raise

    async def update_container(self, ref: str, body: dict) -> None:
        await self._request("POST", f"/containers/{ref}/update", json=body)

    async def load_image(self, chunks: AsyncIterator[bytes]) -> None:
        """``docker load`` a tar streamed from ``chunks`` (docker-archive format)."""
        try:
            async with self._client.stream(
                "POST",
                "/images/load",
                params={"quiet": "1"},
                content=chunks,
                headers={"Content-Type": "application/x-tar"},
                timeout=httpx.Timeout(connect=5.0, read=1800.0, write=1800.0, pool=10.0),
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise DockerError(resp.status_code, _message(resp))
                async for line in resp.aiter_lines():
                    try:
                        event = json.loads(line) if line.strip() else {}
                    except ValueError:
                        continue
                    if event.get("error"):
                        raise DockerError(500, str(event["error"]))
        except httpx.TransportError as exc:
            raise DockerUnavailable(f"无法连接 Docker：{exc.__class__.__name__} {exc}") from exc

    async def tag_image(self, source: str, repo: str, tag: str) -> None:
        await self._request("POST", f"/images/{source}/tag", params={"repo": repo, "tag": tag})

    async def remove_container(self, ref: str) -> None:
        try:
            await self._request("DELETE", f"/containers/{ref}", params={"force": "1"})
        except DockerError as exc:
            if exc.status != 404:
                raise

    async def logs(self, ref: str, tail: int = 200) -> str:
        resp = await self._request(
            "GET",
            f"/containers/{ref}/logs",
            params={"stdout": "1", "stderr": "1", "tail": str(tail), "timestamps": "0"},
        )
        return demux_logs(resp.content)


def split_image(image: str) -> tuple[str, str]:
    """``repo[:tag]`` (a ``:`` inside the registry host is not a tag)."""
    if "@" in image:
        return image, ""
    head, _, last = image.rpartition("/")
    if ":" in last:
        repo, tag = last.rsplit(":", 1)
        return (f"{head}/{repo}" if head else repo), tag
    return image, "latest"


def demux_logs(raw: bytes) -> str:
    """Strip Docker's 8-byte multiplexing headers (non-TTY containers)."""
    out = bytearray()
    i = 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1 : i + 4] == b"\0\0\0":
        size = int.from_bytes(raw[i + 4 : i + 8], "big")
        out += raw[i + 8 : i + 8 + size]
        i += 8 + size
    if i == 0:  # TTY container: plain stream
        out = bytearray(raw)
    else:
        out += raw[i:]
    return out.decode("utf-8", "replace")


async def pull_with_progress(client: DockerClient, image: str, report) -> None:
    """Pull ``image`` and call ``report(done, total)`` with byte totals over all layers."""
    layers: dict[str, tuple[int, int]] = {}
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
            layers[layer] = (done[1], done[1]) if done else (0, 0)
        current = sum(c for c, _ in layers.values())
        total = sum(t for _, t in layers.values())
        await report(current, total or None)
