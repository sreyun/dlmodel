import os
from ipaddress import ip_address, ip_network
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import netproxy
from app.auth import require_admin
from app.config import get_settings, optional_secret
from app.db import delete_setting, get_many_settings, set_setting
from app.notify import send_robot_message, validate_webhook_url

router = APIRouter()

_MERGE_KEYS = (
    "hf_endpoint",
    "hf_token",
    "modelscope_api_token",
    "download_concurrency",
    "aria2_connections",
    "ollama_base_url",
    "vllm_base_url",
    "notify_dingtalk_webhook",
    "notify_feishu_webhook",
    "notify_wecom_webhook",
    "notify_on_completed",
    "notify_on_failed",
    "notify_on_started",
    "notify_on_cancelled",
)
_INT_KEYS = frozenset({"download_concurrency", "aria2_connections"})
_PROXY_KEYS = ("proxy_url", "proxy_scope", "proxy_no_proxy")
_TOKEN_KEYS = frozenset({"hf_token", "modelscope_api_token"})
_WEBHOOK_KEYS = frozenset(
    {
        "notify_dingtalk_webhook",
        "notify_feishu_webhook",
        "notify_wecom_webhook",
    }
)
_BOOL_KEYS = frozenset(
    {
        "notify_on_completed",
        "notify_on_failed",
        "notify_on_started",
        "notify_on_cancelled",
    }
)
_URL_KEYS = frozenset({"hf_endpoint", "ollama_base_url", "vllm_base_url"})
_ENV_NAMES = {
    "hf_endpoint": "HF_ENDPOINT",
    "hf_token": "HF_TOKEN",
    "modelscope_api_token": "MODELSCOPE_API_TOKEN",
    "download_concurrency": "DOWNLOAD_CONCURRENCY",
    "aria2_connections": "ARIA2_CONNECTIONS",
    "ollama_base_url": "OLLAMA_BASE_URL",
    "vllm_base_url": "VLLM_BASE_URL",
    "notify_dingtalk_webhook": "NOTIFY_DINGTALK_WEBHOOK",
    "notify_feishu_webhook": "NOTIFY_FEISHU_WEBHOOK",
    "notify_wecom_webhook": "NOTIFY_WECOM_WEBHOOK",
    "notify_on_completed": "NOTIFY_ON_COMPLETED",
    "notify_on_failed": "NOTIFY_ON_FAILED",
    "notify_on_started": "NOTIFY_ON_STARTED",
    "notify_on_cancelled": "NOTIFY_ON_CANCELLED",
}
_BLOCKED_NETWORKS = (
    ip_network("169.254.169.254/32"),
    ip_network("169.254.0.0/16"),
)
_BOOL_DEFAULTS = {
    "notify_on_completed": True,
    "notify_on_failed": True,
    "notify_on_started": False,
    "notify_on_cancelled": False,
}
_WEBHOOK_CHANNEL = {
    "notify_dingtalk_webhook": "dingtalk",
    "notify_feishu_webhook": "feishu",
    "notify_wecom_webhook": "wecom",
}


class SettingsUpdate(BaseModel):
    hf_endpoint: str | None = Field(default=None, max_length=512)
    hf_token: str | None = Field(default=None, max_length=4096)
    modelscope_api_token: str | None = Field(default=None, max_length=4096)
    download_concurrency: int | None = Field(default=None, ge=1, le=32)
    aria2_connections: int | None = Field(default=None, ge=1, le=64)
    ollama_base_url: str | None = Field(default=None, max_length=512)
    vllm_base_url: str | None = Field(default=None, max_length=512)
    notify_dingtalk_webhook: str | None = Field(default=None, max_length=1024)
    notify_feishu_webhook: str | None = Field(default=None, max_length=1024)
    notify_wecom_webhook: str | None = Field(default=None, max_length=1024)
    notify_on_completed: bool | None = None
    notify_on_failed: bool | None = None
    notify_on_started: bool | None = None
    notify_on_cancelled: bool | None = None
    clear_hf_token: bool = False
    clear_modelscope_api_token: bool = False
    clear_notify_dingtalk_webhook: bool = False
    clear_notify_feishu_webhook: bool = False
    clear_notify_wecom_webhook: bool = False
    # Outbound proxy (see app/netproxy.py); stored in SQLite only.
    proxy_url: str | None = Field(default=None, max_length=512)
    proxy_scope: str | None = Field(default=None, pattern="^(all|overseas)$")
    proxy_no_proxy: str | None = Field(default=None, max_length=2048)
    clear_proxy_url: bool = False


class NotifyTestRequest(BaseModel):
    channel: str = Field(pattern="^(dingtalk|feishu|wecom|all)$")
    notify_dingtalk_webhook: str | None = Field(default=None, max_length=1024)
    notify_feishu_webhook: str | None = Field(default=None, max_length=1024)
    notify_wecom_webhook: str | None = Field(default=None, max_length=1024)


def _usable_override(key: str, raw: str | None) -> bool:
    if raw is None:
        return False
    if key in _TOKEN_KEYS or key in _WEBHOOK_KEYS:
        return optional_secret(raw) is not None
    if key in _INT_KEYS:
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return False
        return value >= 1
    if key in _BOOL_KEYS:
        return str(raw).strip().lower() in {
            "0",
            "1",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
        }
    if isinstance(raw, str) and not raw.strip() and key not in _TOKEN_KEYS:
        return False
    return True


def _coerce(key: str, raw: str):
    if key in _INT_KEYS:
        return int(str(raw).strip())
    if key in _BOOL_KEYS:
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if key in _TOKEN_KEYS or key in _WEBHOOK_KEYS:
        return optional_secret(raw)
    return raw


def _validate_url(key: str, value: str) -> None:
    try:
        parsed = urlparse(value.strip())
        parsed.port  # noqa: B018 - raises ValueError on "host:abc" / out-of-range ports
    except ValueError:
        # e.g. a full-width colon from a Chinese IME ("http://ollama：11434").
        raise HTTPException(
            status_code=400, detail=f"{key} 地址格式无效（检查冒号、端口与括号）"
        ) from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail=f"{key} 需要是合法的 http(s) 地址",
        )
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail=f"{key} 不允许在 URL 中嵌入凭据")
    host = parsed.hostname or ""
    if host in {"metadata.google.internal", "metadata"}:
        raise HTTPException(status_code=400, detail=f"{key} 地址不被允许")
    try:
        addr = ip_address(host)
    except ValueError:
        return
    # ::ffff:169.254.169.254 is the metadata address in IPv6 clothing.
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    for network in _BLOCKED_NETWORKS:
        if addr in network:
            raise HTTPException(status_code=400, detail=f"{key} 地址不被允许")


async def effective_settings() -> dict:
    base = get_settings()
    out: dict = {}
    for key in _MERGE_KEYS:
        if hasattr(base, key):
            out[key] = getattr(base, key)
        elif key in _BOOL_DEFAULTS:
            out[key] = _BOOL_DEFAULTS[key]
        else:
            out[key] = None
    stored = await get_many_settings(_MERGE_KEYS)
    for key in _MERGE_KEYS:
        raw = stored.get(key)
        if not _usable_override(key, raw):
            continue
        out[key] = _coerce(key, raw)
    for key in _TOKEN_KEYS:
        out[key] = optional_secret(out.get(key))
    for key in _WEBHOOK_KEYS:
        out[key] = optional_secret(out.get(key))
    for key, default in _BOOL_DEFAULTS.items():
        if out.get(key) is None:
            out[key] = default
    return out


def _mask_webhook(url: str | None) -> str | None:
    """Return a non-secret preview so the UI can show that a webhook is saved."""
    raw = optional_secret(url)
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "****（已保存）"
    parts = [p for p in (parsed.path or "").split("/") if p]
    if parts:
        last = parts[-1]
        parts[-1] = ("****" + last[-4:]) if len(last) > 4 else "****"
        path = "/" + "/".join(parts)
    else:
        path = ""
    query = "?****" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{query}"


def public_settings(merged: dict) -> dict:
    return {
        "hf_endpoint": merged["hf_endpoint"],
        "download_concurrency": merged["download_concurrency"],
        "aria2_connections": merged["aria2_connections"],
        "ollama_base_url": merged["ollama_base_url"],
        "vllm_base_url": merged["vllm_base_url"],
        "hf_token_set": bool(merged.get("hf_token")),
        "modelscope_api_token_set": bool(merged.get("modelscope_api_token")),
        "notify_dingtalk_webhook_set": bool(merged.get("notify_dingtalk_webhook")),
        "notify_feishu_webhook_set": bool(merged.get("notify_feishu_webhook")),
        "notify_wecom_webhook_set": bool(merged.get("notify_wecom_webhook")),
        "notify_dingtalk_webhook_preview": _mask_webhook(
            merged.get("notify_dingtalk_webhook")
        ),
        "notify_feishu_webhook_preview": _mask_webhook(
            merged.get("notify_feishu_webhook")
        ),
        "notify_wecom_webhook_preview": _mask_webhook(merged.get("notify_wecom_webhook")),
        "notify_on_completed": bool(merged.get("notify_on_completed", True)),
        "notify_on_failed": bool(merged.get("notify_on_failed", True)),
        "notify_on_started": bool(merged.get("notify_on_started", False)),
        "notify_on_cancelled": bool(merged.get("notify_on_cancelled", False)),
    }


async def apply_sqlite_overrides() -> None:
    stored = await get_many_settings(_ENV_NAMES.keys())
    for key, env_name in _ENV_NAMES.items():
        if key in _TOKEN_KEYS or key in _WEBHOOK_KEYS:
            continue
        raw = stored.get(key)
        if not _usable_override(key, raw):
            continue
        os.environ[env_name] = str(raw)
    await apply_proxy()


async def _stored_proxy() -> tuple[str | None, str, str]:
    stored = await get_many_settings(_PROXY_KEYS)
    url = optional_secret(stored.get("proxy_url"))
    scope = stored.get("proxy_scope") or "all"
    return url, scope if scope in netproxy.SCOPES else "all", stored.get("proxy_no_proxy") or ""


async def apply_proxy() -> None:
    url, scope, no_proxy = await _stored_proxy()
    netproxy.apply(get_settings(), url, scope, netproxy.parse_hosts(no_proxy))


async def proxy_public() -> dict:
    url, scope, no_proxy = await _stored_proxy()
    effective = netproxy.current()
    return {
        "proxy_set": bool(url),
        "proxy_preview": netproxy.mask(url),
        "proxy_scope": scope,
        "proxy_no_proxy": no_proxy,
        "proxy_effective": netproxy.mask(effective.get("url")),
        "proxy_source": effective.get("source"),
    }


async def _save_proxy(updates: dict) -> bool:
    """Persist the proxy fields of a settings update; True when anything changed."""
    changed = False
    if updates.pop("clear_proxy_url", False):
        updates.pop("proxy_url", None)
        await delete_setting("proxy_url")
        changed = True
    if "proxy_url" in updates:
        raw = (updates.pop("proxy_url") or "").strip()
        if raw:
            try:
                await set_setting("proxy_url", netproxy.normalize(raw))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            await delete_setting("proxy_url")
        changed = True
    if updates.get("proxy_scope") is not None:
        await set_setting("proxy_scope", updates.pop("proxy_scope"))
        changed = True
    if "proxy_no_proxy" in updates:
        hosts = netproxy.parse_hosts(updates.pop("proxy_no_proxy"))
        await set_setting("proxy_no_proxy", ",".join(hosts))
        changed = True
    updates.pop("proxy_scope", None)
    return changed


@router.get("/api/settings")
async def get_settings_route(_: None = Depends(require_admin)) -> dict:
    return {**public_settings(await effective_settings()), **await proxy_public()}


@router.put("/api/settings")
async def put_settings_route(
    body: SettingsUpdate,
    request: Request,
    _: None = Depends(require_admin),
) -> dict:
    updates = body.model_dump(exclude_unset=True)
    await _save_proxy(updates)
    clear_map = {
        "clear_hf_token": ("hf_token", "HF_TOKEN"),
        "clear_modelscope_api_token": ("modelscope_api_token", "MODELSCOPE_API_TOKEN"),
        "clear_notify_dingtalk_webhook": ("notify_dingtalk_webhook", "NOTIFY_DINGTALK_WEBHOOK"),
        "clear_notify_feishu_webhook": ("notify_feishu_webhook", "NOTIFY_FEISHU_WEBHOOK"),
        "clear_notify_wecom_webhook": ("notify_wecom_webhook", "NOTIFY_WECOM_WEBHOOK"),
    }
    for flag, (key, env_name) in clear_map.items():
        if bool(updates.pop(flag, False)):
            updates.pop(key, None)
            await delete_setting(key)
            os.environ.pop(env_name, None)

    for key, value in list(updates.items()):
        if key not in _ENV_NAMES and key not in _MERGE_KEYS:
            continue
        if key in _URL_KEYS and isinstance(value, str):
            _validate_url(key, value)
        if key in _WEBHOOK_KEYS and isinstance(value, str) and value.strip():
            try:
                validate_webhook_url(_WEBHOOK_CHANNEL[key], value.strip())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if key in _INT_KEYS and value is not None and int(value) < 1:
            raise HTTPException(status_code=400, detail=f"{key} 必须大于等于 1")
        if key in _BOOL_KEYS:
            stored = "1" if bool(value) else "0"
        elif key in _URL_KEYS and isinstance(value, str):
            # Store what was validated: trimmed, without a trailing slash (callers
            # append "/api/…" and a double slash 404s on Ollama's router).
            stored = value.strip().rstrip("/")
        else:
            stored = "" if value is None else str(value)
        if (key in _TOKEN_KEYS or key in _WEBHOOK_KEYS) and optional_secret(stored) is None:
            continue
        await set_setting(key, stored)

    await apply_sqlite_overrides()

    if "download_concurrency" in updates and updates["download_concurrency"] is not None:
        queue = getattr(request.app.state, "queue", None)
        if queue is not None and hasattr(queue, "resize"):
            await queue.resize(int(updates["download_concurrency"]))

    return {**public_settings(await effective_settings()), **await proxy_public()}


class NetworkCheckRequest(BaseModel):
    # Present: try this proxy ("" = direct) before saving it; absent: the saved setup.
    proxy_url: str | None = Field(default=None, max_length=512)
    proxy_scope: str | None = Field(default=None, pattern="^(all|overseas)$")
    proxy_no_proxy: str | None = Field(default=None, max_length=2048)


@router.post("/api/settings/network-check")
async def network_check_route(
    body: NetworkCheckRequest | None = None, _: None = Depends(require_admin)
) -> dict:
    from app import demo, diagnostics

    body = body or NetworkCheckRequest()
    if demo.enabled():
        return _demo_network_check()
    settings = get_settings()
    if "proxy_url" in body.model_fields_set:
        raw = (body.proxy_url or "").strip()
        try:
            url = netproxy.normalize(raw) if raw else None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _, saved_scope, saved_extra = await _stored_proxy()
        scope = body.proxy_scope or saved_scope
        extra = netproxy.parse_hosts(
            body.proxy_no_proxy if body.proxy_no_proxy is not None else saved_extra
        )
        route = diagnostics.Route(url, netproxy.plan(settings, url, scope, extra) if url else [])
        source = "test"
    else:
        state = netproxy.current()
        route = diagnostics.Route(state.get("url"), state.get("no_proxy") or [])
        source = state.get("source")
    report = await diagnostics.run(settings, await effective_settings(), route)
    report["proxy"]["source"] = source
    return report


def _demo_network_check() -> dict:
    """Demo mode: a fixed, plausible report; no outbound probes from a public demo."""
    rows = [
        ("mirror", "国内镜像与同步", "国内镜像仓库", "ok", "可访问（匿名拉取）", 38),
        ("sync", "国内镜像与同步", "海外同步后端（方案 B）", "ok", "可访问，凭据有效", 162),
        ("modelscope", "模型与文件源站", "魔搭社区 ModelScope", "ok", "可访问", 45),
        ("hf_mirror", "模型与文件源站", "HF 镜像站", "ok", "可访问", 71),
        ("huggingface", "模型与文件源站", "Hugging Face 官方", "fail",
         "连接超时：多半被防火墙拦截，需要放行该域名或配置代理", None),
        ("github", "模型与文件源站", "GitHub（Release 文件）", "warn",
         "可连接，但服务端返回 HTTP 502", 2890),
        ("aria2", "本机服务", "aria2 下载器", "ok", "可用（多线程下载）", None),
        ("docker", "本机服务", "Docker 守护进程", "ok", "守护进程代理：未设置", None),
    ]
    checks = [
        {"id": i, "group": g, "name": n, "target": "", "status": st, "detail": d,
         "via": "local" if g == "本机服务" else "direct", "latency_ms": ms, "hints": []}
        for i, g, n, st, d, ms in rows
    ]
    summary = {k: sum(c["status"] == k for c in checks) for k in ("ok", "warn", "fail", "skip")}
    return {
        "proxy": {"url": None, "no_proxy": [], "source": None},
        "checks": checks,
        "summary": summary,
        "allowlist": [
            {"host": "swr.cn-east-3.myhuaweicloud.com", "why": "国内镜像仓库", "required": True},
            {"host": "*.myhuaweicloud.com", "why": "SWR 下载会跳转到华为云对象存储",
             "required": True},
        ],
        "advice": ["演示模式：以上为模拟结果，不会真正发起网络探测。"],
        "demo": True,
    }


@router.post("/api/settings/notify-test")
async def notify_test_route(
    body: NotifyTestRequest, _: None = Depends(require_admin)
) -> dict:
    from app import demo

    if demo.enabled():
        return await _demo_notify_test(body)
    settings = await effective_settings()
    channels = (
        ["dingtalk", "feishu", "wecom"]
        if body.channel == "all"
        else [body.channel]
    )
    key_map = {
        "dingtalk": "notify_dingtalk_webhook",
        "feishu": "notify_feishu_webhook",
        "wecom": "notify_wecom_webhook",
    }
    overrides = {
        "dingtalk": body.notify_dingtalk_webhook,
        "feishu": body.notify_feishu_webhook,
        "wecom": body.notify_wecom_webhook,
    }
    results: dict[str, str] = {}
    sample = (
        "【dlmodel】通知测试\n"
        "模型：demo/test-model\n"
        "来源：自动 → vLLM\n"
        "任务：#testdemo\n"
        "进度：12.5% · 128.0 MB / 1.0 GB\n"
        "速率：8.0 MB/s\n"
        "预计剩余：约 2 分钟\n"
        "说明：这是一条来自设置页的测试消息。"
    )
    sent = 0
    for channel in channels:
        override = overrides.get(channel)
        url = optional_secret(override) if override is not None else None
        if url is None:
            url = settings.get(key_map[channel])
        if not url:
            results[channel] = "未配置"
            continue
        try:
            if override and optional_secret(override):
                validate_webhook_url(channel, str(url))
            await send_robot_message(channel, str(url), sample)
            results[channel] = "ok"
            sent += 1
        except ValueError as exc:
            results[channel] = str(exc)
        except Exception as exc:
            results[channel] = str(exc)
    if sent == 0:
        # Keep the 400 (API contract) but say it in words, not as a Python dict.
        names = {"dingtalk": "钉钉", "feishu": "飞书", "wecom": "企业微信"}
        if all(status == "未配置" for status in results.values()):
            detail = "没有可测试的 Webhook，请先填写至少一个。"
        else:
            detail = "发送失败：" + "；".join(
                f"{names.get(ch, ch)}：{status}" for ch, status in results.items()
            )
        raise HTTPException(status_code=400, detail=detail)
    return {"ok": True, "results": results}


async def _demo_notify_test(body: NotifyTestRequest) -> dict:
    """Demo mode: report what would be sent, without any outbound request."""
    settings = await effective_settings()
    channels = ["dingtalk", "feishu", "wecom"] if body.channel == "all" else [body.channel]
    results: dict[str, str] = {}
    for channel in channels:
        typed = optional_secret(getattr(body, f"notify_{channel}_webhook", None))
        saved = settings.get(f"notify_{channel}_webhook")
        results[channel] = "ok" if (typed or saved) else "未配置"
    if not any(status == "ok" for status in results.values()):
        raise HTTPException(status_code=400, detail="没有可测试的 Webhook，请先填写至少一个。")
    return {"ok": True, "results": results, "demo": True}
