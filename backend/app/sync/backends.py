"""Edge-side sync backends: who performs a sync the mirror does not have yet.

* :class:`GitHubBackend` (scheme A) drives the existing docker-registry-mirrors
  workflows on GitHub Actions, either by opening a labelled issue (the same
  title + label the issue templates produce) or by ``workflow_dispatch``.
* :class:`NodeBackend` (scheme B) calls a dlmodel instance running with
  ``ROLE=sync`` (``/api/sync/jobs``).

Both only *request* and *observe*; the registry stays the source of truth:
the edge confirms the artifact is really there before using it.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from app.sync import refs

_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
_GITHUB_API = "https://api.github.com"
WORKFLOWS = {
    "image": ("target-image-sync.yml", "images"),
    "ollama": ("target-image-sync.yml", "images"),
    "hf": ("hf-sync.yml", "models"),
    "file": ("file-sync.yml", "urls"),
}


@dataclass
class RemoteStatus:
    state: str  # running | succeeded | failed
    message: str = ""
    done: int | None = None
    total: int | None = None


@dataclass
class Submitted:
    remote_id: str
    url: str


class BackendError(RuntimeError):
    pass


def _network(action: str):
    """Turn transport failures (DNS, refused, TLS, timeout) into a readable BackendError."""

    def wrap(fn):
        @functools.wraps(fn)
        async def inner(self, *args, **kwargs):
            try:
                return await fn(self, *args, **kwargs)
            except httpx.HTTPError as exc:
                where = getattr(self, "url", None) or _GITHUB_API
                raise BackendError(
                    f"{action}失败：无法连接 {where}（{type(exc).__name__}: {exc}）"
                ) from exc

        return inner

    return wrap


def request_title(target: refs.Target) -> str:
    """What the docker-registry-mirrors issue templates expect in the title."""
    if target.kind == "hf":
        name, rev = target.ref.split("@", 1)
        return f"huggingface.co/{name}" + ("" if rev == "main" else f"@{rev}")
    return target.ref


class GitHubBackend:
    name = "github"

    def __init__(self, repo: str, token: str | None, *, mode: str = "issue", ref: str = "main"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo or ""):
            raise BackendError(f"SYNC_GITHUB_REPO 格式应为 <owner>/<repo>：{repo}")
        if not token:
            raise BackendError(
                "方案 A 需要 SYNC_GITHUB_TOKEN（仓库成员的 Token：Issues 读写或 Actions 写入）"
            )
        if mode not in ("issue", "dispatch"):
            raise BackendError("SYNC_GITHUB_MODE 只能是 issue 或 dispatch")
        self.repo, self.token, self.mode, self.ref = repo, token, mode, ref

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=_GITHUB_API,
            timeout=_TIMEOUT,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    @_network("向 GitHub 提交同步")
    async def submit(self, target: refs.Target) -> Submitted:
        async with self._client() as client:
            if self.mode == "issue":
                resp = await client.post(
                    f"/repos/{self.repo}/issues",
                    json={"title": request_title(target), "labels": [target.label]},
                )
                _check(resp, "创建同步 issue")
                data = resp.json()
                if target.label not in {lbl.get("name") for lbl in data.get("labels") or []}:
                    # GitHub silently drops labels for tokens without push access,
                    # and the workflows only react to labelled issues.
                    raise BackendError(
                        f"issue #{data.get('number')} 未能打上「{target.label}」标签："
                        "Token 所属账号需要是"
                        f" {self.repo} 的协作者，否则同步工作流不会触发"
                    )
                return Submitted(f"issue:{data['number']}", data.get("html_url", ""))
            workflow, field = WORKFLOWS[target.kind]
            started = datetime.now(timezone.utc) - timedelta(seconds=5)
            resp = await client.post(
                f"/repos/{self.repo}/actions/workflows/{workflow}/dispatches",
                json={"ref": self.ref, "inputs": {field: request_title(target)}},
            )
            _check(resp, "触发同步工作流", ok=(204,))
            return Submitted(
                f"dispatch:{workflow}:{started.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                f"https://github.com/{self.repo}/actions/workflows/{workflow}",
            )

    @_network("读取 GitHub 同步状态")
    async def status(self, remote_id: str, target: refs.Target) -> RemoteStatus:
        async with self._client() as client:
            if remote_id.startswith("issue:"):
                number = remote_id.split(":", 1)[1]
                resp = await client.get(f"/repos/{self.repo}/issues/{number}")
                _check(resp, "读取同步 issue")
                issue = resp.json()
                labels = {lbl.get("name") for lbl in issue.get("labels") or []}
                if f"{target.label} succeeded" in labels:
                    return RemoteStatus("succeeded", "GitHub Actions 同步完成")
                if f"{target.label} failure" in labels:
                    return RemoteStatus("failed", await self._last_comment(client, number))
                if issue.get("state") == "closed":
                    return RemoteStatus("failed", await self._last_comment(client, number))
                return RemoteStatus("running", "GitHub Actions 同步中")
            _, workflow, since = remote_id.split(":", 2)
            resp = await client.get(
                f"/repos/{self.repo}/actions/workflows/{workflow}/runs",
                params={"event": "workflow_dispatch", "created": f">={since}", "per_page": 5},
            )
            _check(resp, "读取同步工作流")
            runs = resp.json().get("workflow_runs") or []
            if not runs:
                return RemoteStatus("running", "等待 GitHub Actions 开始运行")
            run = runs[0]
            if run.get("status") != "completed":
                return RemoteStatus("running", f"GitHub Actions：{run.get('status')}")
            if run.get("conclusion") == "success":
                return RemoteStatus("succeeded", "GitHub Actions 同步完成")
            return RemoteStatus(
                "failed",
                f"GitHub Actions 运行结论：{run.get('conclusion')}（{run.get('html_url', '')}）",
            )

    async def _last_comment(self, client: httpx.AsyncClient, number: str) -> str:
        resp = await client.get(
            f"/repos/{self.repo}/issues/{number}/comments", params={"per_page": 100}
        )
        if resp.status_code != 200:
            return "同步失败（详见 issue）"
        comments = resp.json() or []
        text = (comments[-1].get("body") if comments else "") or "同步失败（详见 issue）"
        return re.sub(r"\s+", " ", text)[:300]


class NodeBackend:
    name = "node"

    def __init__(self, url: str, token: str | None):
        url = (url or "").strip().rstrip("/")
        if not url.startswith(("https://", "http://")):
            raise BackendError(
                "方案 B 需要 SYNC_NODE_URL（同步节点地址，如 https://sync.example.com）"
            )
        if not token:
            raise BackendError("方案 B 需要 SYNC_NODE_TOKEN（同步节点的 SYNC_API_TOKEN）")
        self.url, self.token = url, token

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.url, timeout=_TIMEOUT, headers={"Authorization": f"Bearer {self.token}"}
        )

    @_network("向同步节点提交")
    async def submit(self, target: refs.Target) -> Submitted:
        async with self._client() as client:
            resp = await client.post(
                "/api/sync/jobs", json={"kind": target.kind, "ref": target.ref}
            )
            _check(resp, "向同步节点提交", ok=(200, 201, 202))
            data = resp.json()
            return Submitted(str(data["id"]), f"{self.url}/#/sync")

    @_network("读取同步节点任务")
    async def status(self, remote_id: str, target: refs.Target) -> RemoteStatus:
        async with self._client() as client:
            resp = await client.get(f"/api/sync/jobs/{remote_id}")
            if resp.status_code == 404:
                return RemoteStatus("failed", "同步节点上找不到该任务（可能已被删除）")
            _check(resp, "读取同步节点任务")
            job = resp.json()
        state = {"succeeded": "succeeded", "failed": "failed", "cancelled": "failed"}.get(
            job.get("status"), "running"
        )
        return RemoteStatus(
            state, job.get("message", ""), job.get("progress_bytes"), job.get("total_bytes")
        )


def _check(resp: httpx.Response, action: str, ok: tuple[int, ...] = (200, 201)) -> None:
    if resp.status_code in ok:
        return
    try:
        detail = resp.json().get("message") or resp.json().get("detail") or ""
    except ValueError:
        detail = resp.text[:200]
    hint = {
        401: "（Token 无效或已过期）",
        403: "（Token 权限不足）",
        404: "（仓库 / 工作流 / 地址不存在，或 Token 无权访问）",
    }.get(resp.status_code, "")
    raise BackendError(f"{action}失败：HTTP {resp.status_code}{hint} {detail}".strip())


def build_backend(settings) -> GitHubBackend | NodeBackend | None:
    kind = (settings.sync_backend or "off").strip().lower()
    if kind in ("", "off", "none", "false", "0"):
        return None
    if kind == "github":
        return GitHubBackend(
            settings.sync_github_repo,
            settings.sync_github_token,
            mode=settings.sync_github_mode,
            ref=settings.sync_github_ref,
        )
    if kind == "node":
        return NodeBackend(settings.sync_node_url, settings.sync_node_token)
    raise BackendError(f"SYNC_BACKEND 只能是 off / github / node：{settings.sync_backend}")
