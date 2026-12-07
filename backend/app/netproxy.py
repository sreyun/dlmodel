"""Outbound HTTP proxy: set on the settings page, or by HTTP(S)_PROXY in the environment.

For networks that reach the internet only through a proxy (or reach the
overseas origins only through one): with a proxy and no sync node, dlmodel can
still download straight from Hugging Face, GitHub and the Ollama library.

How it is applied: the proxy is exported to this process' ``HTTP_PROXY`` /
``HTTPS_PROXY`` / ``NO_PROXY``, which httpx, huggingface_hub and the ModelScope
SDK all honour, and handed to aria2 per download (``all-proxy``), since aria2
runs in its own container. ``NO_PROXY`` always lists the stack's own services
(aria2, Ollama, vLLM, the Docker host), so internal calls never leave the box.

Scopes:
  all       every outbound request goes through the proxy (the only way out)
  overseas  domestic sources (the mirror registry, ModelScope, hf-mirror) stay
            direct; only the rest uses the proxy

Not covered (they run in other processes): pulls by the Docker daemon (images,
vLLM) and by the Ollama server. Those need their own proxy setting; the
connectivity check says so when it matters.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

SCOPES = ("all", "overseas")
_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
# What the deployment itself put into the environment, restored when the UI proxy is cleared.
_BASELINE = {key: os.environ.get(key) for key in _ENV_KEYS}
_INTERNAL = ["localhost", "127.0.0.1", "::1", "aria2", "ollama", "vllm", "host.docker.internal"]
# Mainland sources the "overseas" scope keeps direct.
DOMESTIC = ["modelscope.cn", "hf-mirror.com", "myhuaweicloud.com"]

_state: dict = {"source": None, "url": None, "scope": "all", "no_proxy": []}


def normalize(raw: str) -> str:
    """Validate a proxy URL; returns it trimmed. Raises ValueError with a readable reason."""
    value = (raw or "").strip()
    if "://" not in value:
        value = "http://" + value
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("代理地址格式无效（检查冒号与端口）") from None
    if parts.scheme.startswith("socks"):
        raise ValueError(
            "暂不支持 SOCKS 代理：请使用 HTTP 代理端口（Clash、V2Ray、Squid 等都提供）"
        )
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("代理地址应为 http://主机:端口（可带 用户名:密码@）")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("代理地址只能包含 协议://[用户名:密码@]主机:端口")
    if port is None:
        raise ValueError("代理地址需要写明端口，例如 http://10.0.0.8:3128")
    return value.rstrip("/")


def mask(url: str | None) -> str | None:
    """Hide a password embedded in the proxy URL."""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = f"{parts.username}:****@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return f"{parts.scheme}://{netloc}"


def parse_hosts(raw: str | None) -> list[str]:
    items = (raw or "").replace("\n", ",").replace(" ", ",").split(",")
    return [item.strip().lower() for item in items if item.strip()]


def _host_of(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return urlsplit(url if "://" in url else f"//{url}").hostname
    except ValueError:
        return None


def internal_hosts(settings) -> list[str]:
    """The stack's own services, never proxied."""
    hosts = list(_INTERNAL)
    for url in (
        getattr(settings, "aria2_rpc_url", None),
        getattr(settings, "ollama_base_url", None),
        getattr(settings, "vllm_base_url", None),
        os.environ.get("DOCKER_HOST", "").replace("tcp://", "http://"),
    ):
        host = _host_of(url)
        if host:
            hosts.append(host)
    public = (getattr(settings, "deploy_public_host", "") or "").strip()
    if public:
        hosts.append(_host_of(public) or public)
    mirror = _mirror_host(settings)
    if mirror and _looks_internal(mirror, settings):
        hosts.append(mirror)  # an intranet Harbor is reached directly, not via the proxy
    return hosts


def _mirror_host(settings) -> str | None:
    mirror = (getattr(settings, "swr_mirror", "") or "").strip().lower()
    if mirror in ("", "off", "none", "false", "0", "disabled"):
        return None
    if "://" in mirror:
        mirror = mirror.split("://", 1)[1]
    return _host_of(mirror.split("/", 1)[0])


_INTERNAL_SUFFIXES = (".local", ".lan", ".internal", ".intranet", ".corp", ".home", ".localdomain")


def _looks_internal(host: str, settings) -> bool:
    if (getattr(settings, "swr_mirror", "") or "").strip().lower().startswith("http://"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback or addr.is_link_local
    except ValueError:
        return "." not in host or host.endswith(_INTERNAL_SUFFIXES)


def domestic_hosts(settings) -> list[str]:
    hosts = list(DOMESTIC)
    host = _mirror_host(settings)
    if host:
        hosts.append(host)
    endpoint = _host_of(getattr(settings, "hf_endpoint", None))
    if endpoint and endpoint != "huggingface.co":
        hosts.append(endpoint)
    return hosts


def _dedupe(items: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)


def plan(settings, url: str | None, scope: str, extra: list[str]) -> list[str]:
    """``NO_PROXY`` entries for a proxy with ``scope``."""
    hosts = internal_hosts(settings) + list(extra)
    if scope == "overseas":
        hosts += domestic_hosts(settings)
    return _dedupe(hosts)


def apply(settings, url: str | None, scope: str = "all", extra: list[str] | None = None) -> None:
    """Make ``url`` (UI value) or the deployment's own proxy env the process proxy."""
    extra = list(extra or [])
    scope = scope if scope in SCOPES else "all"
    source = "ui" if url else None
    if not url:
        base = _BASELINE.get("HTTPS_PROXY") or _BASELINE.get("https_proxy")
        base = base or _BASELINE.get("HTTP_PROXY") or _BASELINE.get("http_proxy")
        if base:
            url, source = base, "env"
            extra += parse_hosts(_BASELINE.get("NO_PROXY") or _BASELINE.get("no_proxy"))
    if url:
        no_proxy = ",".join(plan(settings, url, scope, extra))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = url
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = no_proxy
    else:
        for key in _ENV_KEYS:
            if _BASELINE.get(key) is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = _BASELINE[key]
    _state.update(
        source=source,
        url=url,
        scope=scope,
        no_proxy=plan(settings, url, scope, extra) if url else [],
    )
    _reset_cached_clients()


def _reset_cached_clients() -> None:
    """huggingface_hub keeps one global httpx client; drop it so the new env applies."""
    try:
        from huggingface_hub.utils import _http

        _http.close_session()
    except Exception:  # older / newer huggingface_hub: nothing cached to reset
        pass


def current() -> dict:
    return dict(_state)


def bypassed(host: str, no_proxy: list[str]) -> bool:
    """curl-style ``NO_PROXY`` match (the rule httpx and requests follow)."""
    host = (host or "").lower().strip("[]")
    for entry in no_proxy:
        entry = entry.strip().lower().strip("[]")
        if not entry:
            continue
        if entry == "*":
            return True
        if "/" in entry:
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                pass
            continue
        bare = entry.lstrip(".")
        if host == bare or host.endswith("." + bare):
            return True
    return False


def proxy_for(url: str, proxy: str | None = None, no_proxy: list[str] | None = None) -> str | None:
    """The proxy ``url`` goes through (None: direct), for the effective or a given setup."""
    if proxy is None:
        proxy, no_proxy = _state["url"], _state["no_proxy"]
    if not proxy:
        return None
    host = _host_of(url) or ""
    return None if bypassed(host, no_proxy or []) else proxy


def aria2_options(url: str) -> dict[str, str]:
    """Per-download aria2 proxy options (aria2 does not read this process' env)."""
    proxy = proxy_for(url)
    return {"all-proxy": proxy} if proxy else {}
