"""Container images on the edge: mirror → overseas relay → origin, into local Docker.

A synced image lives at ``<mirror>/<namespace>/<full original ref>``. It is
pulled through the local Docker daemon and re-tagged to its original name, so
``docker run nginx:1.27`` / compose files keep working unchanged (what the
``swr-mirror image`` CLI does). Needs the Docker socket (docker-compose.deploy.yml).
"""

from __future__ import annotations

import time

from app.deploy.docker_client import DockerClient, DockerUnavailable, pull_with_progress
from app.downloaders.base import LogCallback, ProgressCallback
from app.downloaders.swr import configured_mirror
from app.sync import refs


def mirror_image(target: refs.Target) -> str | None:
    mirror = configured_mirror()
    if mirror is None:
        return None
    return f"{mirror.registry}/{mirror.namespace}/{target.path}"


async def pull_image(
    client: DockerClient, image: str, original: refs.Target | None, on_progress: ProgressCallback
) -> None:
    state = {"ts": time.monotonic(), "done": 0}

    async def report(done: int, total: int | None) -> None:
        now = time.monotonic()
        speed = None
        if now > state["ts"] and done > state["done"]:
            speed = (done - state["done"]) / (now - state["ts"])
        state.update(ts=now, done=done)
        await on_progress(done, total, speed)

    await pull_with_progress(client, image, report)
    if original is not None and image != original.ref and not original.tag.startswith("sha256:"):
        repo, tag = refs.split_ref(original.ref)
        # docker.io/library/nginx → nginx, the name users actually type.
        short = repo.removeprefix("docker.io/library/").removeprefix("docker.io/")
        await client.tag_image(image, short, tag)


async def docker_client_or_hint() -> DockerClient:
    try:
        client = DockerClient()
        await client.info()
        return client
    except DockerUnavailable as exc:
        raise RuntimeError(
            "处理容器镜像需要 Docker 管理权限：按 README「模型部署」启用 docker-compose.deploy.yml"
            f"（{exc}）"
        ) from exc


async def log_done(on_log: LogCallback, target: refs.Target, via: str) -> None:
    repo, tag = refs.split_ref(target.ref)
    short = repo.removeprefix("docker.io/library/").removeprefix("docker.io/")
    sep = "@" if tag.startswith("sha256:") else ":"
    await on_log(f"镜像已就绪：{short}{sep}{tag}（来源：{via}），可直接 docker run")
