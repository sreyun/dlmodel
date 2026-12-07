"""Network self-check: which sources this deployment can reach, and what to allow.

Meant for customer networks (intranet, proxy-only, allow-listed egress): it
probes the mirror registry, the sync backend, the model / file origins and the
stack's own services, each once, concurrently, through the same proxy routing
the downloads use (or through a proxy being tried out before it is saved), and
explains failures in words (DNS, firewall, proxy, certificate, credentials).
It also lists the domains a firewall has to allow for the current setup.
"""

from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

from app import netproxy

_TIMEOUT = httpx.Timeout(8.0, connect=6.0)
GROUP_MIRROR = "国内镜像与同步"
GROUP_ORIGIN = "模型与文件源站"
GROUP_LOCAL = "本机服务"


@dataclass
class Result:
    id: str
    group: str
    name: str
    target: str
    status: str = "ok"  # ok | warn | fail | skip
    detail: str = ""
    via: str = "direct"  # direct | proxy | local
    latency_ms: int | None = None
    hints: list[str] = field(default_factory=list)


@dataclass
class Route:
    """Proxy routing under test: the effective one, or a proposed one."""

    proxy: str | None
    no_proxy: list[str]

    def proxy_for(self, url: str) -> str | None:
        return netproxy.proxy_for(url, self.proxy or "", self.no_proxy)


def explain(exc: BaseException, proxy: str | None = None) -> str:
    """A network failure in words an operator can act on."""
    text = f"{exc}"
    chain = [exc, exc.__cause__, exc.__context__]
    if isinstance(exc, httpx.ProxyError):
        return f"代理拒绝转发（代理本身访问不了目标，或需要账号）：{text}"
    if (
        proxy
        and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
        and not any(isinstance(e, ssl.SSLError) for e in chain)
    ):
        # Through a proxy, httpx only opens a socket to the proxy itself.
        where = urlsplit(proxy)
        return (
            f"连不上代理 {where.hostname}:{where.port}：地址或端口错误、代理没有运行，"
            "或本机到代理的网络被拦截"
        )
    if (
        any(isinstance(e, ssl.SSLCertVerificationError) for e in chain)
        or "CERTIFICATE_VERIFY" in text
    ):
        return "证书校验失败：自签名证书请设置 SWR_MIRROR_CA_FILE，或检查代理是否在做 HTTPS 解密"
    if isinstance(exc, httpx.ConnectTimeout):
        return "连接超时：多半被防火墙拦截，需要放行该域名或配置代理"
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        return "已连接但响应超时：网络很慢或被中间设备干扰"
    lowered = text.lower()
    if "getaddrinfo" in lowered or "name or service not known" in lowered or "nodename" in lowered:
        return "域名解析失败：内网 DNS 解析不了该域名，需要放行 / 配置 DNS，或配置代理"
    if "refused" in lowered:
        return "连接被拒绝：地址或端口不对，或服务没有启动"
    if isinstance(exc, httpx.ConnectError):
        return f"无法建立连接：{text or type(exc).__name__}"
    return f"{type(exc).__name__}: {text}"[:300]


async def _request(
    route: Route,
    url: str,
    *,
    verify=True,
    headers: dict | None = None,
    auth=None,
    local: bool = False,
    read: bool = False,
) -> tuple[httpx.Response, int, str]:
    """GET ``url`` once; the body is only read when asked (or for small auth errors)."""
    proxy = None if local else route.proxy_for(url)
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, proxy=proxy, trust_env=False, verify=verify, follow_redirects=False
    ) as client:
        started = time.monotonic()
        async with client.stream("GET", url, headers=headers, auth=auth) as resp:
            elapsed = int((time.monotonic() - started) * 1000)
            if read or resp.status_code in (401, 403):
                await resp.aread()
        return resp, elapsed, "local" if local else ("proxy" if proxy else "direct")


def _fail(result: Result, exc: BaseException, route: Route, url: str) -> Result:
    proxy = route.proxy_for(url)
    result.status, result.detail = "fail", explain(exc, proxy)
    result.via = "proxy" if proxy else "direct"
    return result


async def _reach(result: Result, route: Route, url: str, purpose_ok: str = "可访问") -> Result:
    """Plain reachability: any HTTP answer below 500 means the path works."""
    try:
        resp, ms, via = await _request(route, url)
    except Exception as exc:
        return _fail(result, exc, route, url)
    result.latency_ms, result.via = ms, via
    if resp.status_code >= 500:
        result.status, result.detail = "warn", f"可连接，但服务端返回 HTTP {resp.status_code}"
    else:
        result.detail = purpose_ok
    return result


# ---- individual checks ------------------------------------------------------------


async def check_mirror(route: Route) -> Result:
    from app.downloaders import swr

    result = Result("mirror", GROUP_MIRROR, "国内镜像仓库", "")
    try:
        mirror = swr.configured_mirror()
    except ValueError as exc:
        result.status, result.detail = "fail", str(exc)
        return result
    if mirror is None:
        result.status, result.detail = "skip", "未启用（SWR_MIRROR=off）"
        return result
    base = f"{mirror.scheme}://{mirror.registry}"
    result.target = f"{base}/{mirror.namespace}"
    creds = swr.mirror_credentials()
    try:
        verify = swr.mirror_verify()
        resp, ms, via = await _request(route, f"{base}/v2/", verify=verify)
        result.latency_ms, result.via = ms, via
        challenge = resp.headers.get("www-authenticate", "")
        if resp.status_code == 200:
            result.detail = "可访问（无需认证）"
        elif resp.status_code == 401 and challenge:
            if creds is None:
                result.detail = "可访问（匿名拉取）"
            elif challenge.lower().startswith("basic"):
                check, _, _ = await _request(
                    route, f"{base}/v2/", verify=verify, auth=httpx.BasicAuth(*creds)
                )
                ok = check.status_code == 200
                result.status = "ok" if ok else "fail"
                result.detail = "可访问，账号验证通过" if ok else "账号或密码错误（HTTP 401）"
            else:
                params = dict(swr._CHALLENGE_RE.findall(challenge))
                query = {"service": params["service"]} if params.get("service") else {}
                realm = params.get("realm", "")
                check, _, _ = await _request(
                    route,
                    f"{realm}?{urlencode(query)}" if query else realm,
                    verify=verify,
                    auth=httpx.BasicAuth(*creds),
                )
                ok = check.status_code == 200
                result.status = "ok" if ok else "fail"
                result.detail = (
                    "可访问，账号验证通过" if ok else f"账号或密码错误（HTTP {check.status_code}）"
                )
        else:
            result.status, result.detail = "warn", f"可连接，但 /v2/ 返回 HTTP {resp.status_code}"
    except Exception as exc:
        _fail(result, exc, route, base)
    if result.status == "fail":
        result.hints.append("镜像仓库是内网下载的主通道：务必放行，或改用客户内网的 Harbor")
    return result


async def check_sync(route: Route, settings) -> Result:
    result = Result("sync", GROUP_MIRROR, "海外同步后端", "")
    if (settings.role or "edge").strip().lower() == "sync":
        result.status, result.detail = "skip", "本机就是同步节点（ROLE=sync）"
        return result
    kind = (settings.sync_backend or "off").strip().lower()
    if kind in ("", "off", "none", "false", "0"):
        result.status = "skip"
        result.detail = "未配置（SYNC_BACKEND=off）：缺少的内容可配置代理后直连源站下载"
        return result
    if kind == "github":
        url = f"https://api.github.com/repos/{settings.sync_github_repo}"
        headers = {"Accept": "application/vnd.github+json"}
        if settings.sync_github_token:
            headers["Authorization"] = f"Bearer {settings.sync_github_token}"
        result.name, result.target = "海外同步后端（方案 A：GitHub Actions）", url
    else:
        base = (settings.sync_node_url or "").rstrip("/")
        url = f"{base}/api/sync/capabilities"
        headers = {"Authorization": f"Bearer {settings.sync_node_token or ''}"}
        result.name, result.target = "海外同步后端（方案 B：同步节点）", base
    if not url.startswith(("https://", "http://")):
        result.status, result.detail = "fail", "同步后端地址未配置"
        return result
    try:
        resp, ms, via = await _request(route, url, headers=headers)
    except Exception as exc:
        return _fail(result, exc, route, url)
    result.latency_ms, result.via = ms, via
    if resp.status_code == 200:
        result.detail = "可访问，凭据有效"
    elif resp.status_code in (401, 403):
        result.status, result.detail = (
            "fail",
            f"可连接，但 Token 无效或权限不足（HTTP {resp.status_code}）",
        )
    elif resp.status_code == 404:
        result.status, result.detail = "fail", "可连接，但仓库 / 地址不存在（HTTP 404）"
    else:
        result.status, result.detail = "warn", f"可连接，但返回 HTTP {resp.status_code}"
    return result


async def check_docker(settings, route: Route) -> Result:
    from app.deploy.docker_client import DockerClient, DockerUnavailable
    from app.downloaders import swr

    result = Result("docker", GROUP_LOCAL, "Docker 守护进程", "docker.sock", via="local")
    client = None
    try:
        client = DockerClient()
        info = await client.info()
    except DockerUnavailable:
        result.status = "skip"
        result.detail = "未挂载 Docker（只有模型部署和容器镜像下载需要）"
        return result
    except Exception as exc:
        result.status, result.detail = "warn", explain(exc)
        return result
    finally:
        if client is not None:
            await client.aclose()
    proxy = info.get("HttpsProxy") or info.get("HttpProxy") or ""
    result.detail = f"Docker {info.get('ServerVersion', '')}，守护进程代理：{proxy or '未设置'}"
    if route.proxy and not proxy:
        result.status = "warn"
        result.hints.append(
            "容器镜像从源站拉取、vLLM 镜像拉取由 Docker 守护进程执行，不经过本页代理："
            "需在守护进程上配置代理（systemd 的 HTTPS_PROXY 或 daemon.json 的 proxies）"
        )
    try:
        mirror = swr.configured_mirror()
    except ValueError:
        mirror = None
    if mirror is not None and mirror.insecure:
        index = (info.get("RegistryConfig") or {}).get("IndexConfigs") or {}
        entry = index.get(mirror.registry) or {}
        if entry.get("Secure", True):
            result.status = "warn"
            result.hints.append(
                f"镜像仓库是 HTTP：在 Docker 的 daemon.json 加入 "
                f'"insecure-registries": ["{mirror.registry}"] 后重启 Docker'
            )
    elif mirror is not None and (settings.swr_mirror_ca_file or "").strip():
        result.hints.append(
            f"自签名证书还需放到宿主机 /etc/docker/certs.d/{mirror.registry}/ca.crt，"
            "Docker 才能拉取镜像"
        )
    return result


async def check_aria2(settings) -> Result:
    from app.aria2_client import Aria2Client

    result = Result("aria2", GROUP_LOCAL, "aria2 下载器", settings.aria2_rpc_url, via="local")
    client = Aria2Client(settings.aria2_rpc_url, secret=settings.aria2_rpc_secret)
    try:
        ok = await client.is_available()
    finally:
        await client.close()
    if not ok:
        result.status = "warn"
        result.detail = "不可用：下载会回退到单线程 HTTP（较慢）"
    else:
        result.detail = "可用（多线程下载）"
    return result


async def check_ollama(route: Route, base_url: str) -> Result:
    url = base_url.rstrip("/")
    result = Result("ollama", GROUP_LOCAL, "Ollama 服务", url, via="local")
    try:
        resp, ms, _ = await _request(route, f"{url}/api/version", local=True, read=True)
    except Exception as exc:
        result.status, result.detail = (
            "skip",
            f"未运行或不可达（只有 Ollama 模型需要）：{explain(exc)}",
        )
        return result
    result.latency_ms = ms
    version = ""
    try:
        version = resp.json().get("version", "")
    except ValueError:
        pass
    result.detail = f"可用 {version}".strip()
    if route.proxy:
        result.hints.append(
            "Ollama 官方源由 Ollama 服务自己拉取："
            "需在 Ollama 容器上设置 HTTPS_PROXY（compose 已透传）"
        )
    return result


# ---- allow-list -----------------------------------------------------------------------


def allowlist(settings, hf_endpoint: str) -> list[dict]:
    from app.downloaders import swr

    items: list[dict] = []

    def add(host: str, why: str, required: bool) -> None:
        if host and all(item["host"] != host for item in items):
            items.append({"host": host, "why": why, "required": required})

    try:
        mirror = swr.configured_mirror()
    except ValueError:
        mirror = None
    if mirror is not None:
        add(mirror.registry, "国内镜像仓库（模型 / 镜像 / 文件的主下载通道）", True)
        if mirror.registry.endswith("myhuaweicloud.com"):
            add("*.myhuaweicloud.com", "SWR 下载会跳转到华为云对象存储", True)
    kind = (settings.sync_backend or "off").strip().lower()
    if kind == "github":
        add("api.github.com", "方案 A：提交和查询同步请求", True)
    elif kind == "node":
        add(urlsplit(settings.sync_node_url or "").netloc, "方案 B：海外同步节点", True)
    add("www.modelscope.cn", "魔搭社区（HF 模型的国内备选源）", False)
    endpoint = urlsplit(hf_endpoint or "").netloc
    if endpoint and endpoint != "huggingface.co":
        add(endpoint, "HF 镜像站（HF_ENDPOINT）", False)
    add("huggingface.co", "Hugging Face 官方（需代理或海外网络）", False)
    add("*.hf.co", "Hugging Face 文件下载跳转（cdn-lfs / xethub）", False)
    add("registry.ollama.ai", "Ollama 官方模型库", False)
    add("*.r2.cloudflarestorage.com", "Ollama 模型文件下载跳转", False)
    add("github.com", "GitHub Release 文件源站", False)
    add("release-assets.githubusercontent.com", "GitHub Release 下载跳转", False)
    add("objects.githubusercontent.com", "GitHub Release 下载跳转（旧地址）", False)
    return items


# ---- entry point ---------------------------------------------------------------------


async def run(settings, merged: dict, route: Route) -> dict:
    hf_endpoint = (merged.get("hf_endpoint") or settings.hf_endpoint or "").rstrip("/")
    ollama_url = merged.get("ollama_base_url") or settings.ollama_base_url
    origin_checks = [
        _reach(
            Result("modelscope", GROUP_ORIGIN, "魔搭社区 ModelScope", "https://www.modelscope.cn"),
            route,
            "https://www.modelscope.cn/api/v1/models/Qwen/Qwen3-0.6B",
        ),
    ]
    if hf_endpoint and urlsplit(hf_endpoint).netloc != "huggingface.co":
        origin_checks.append(
            _reach(
                Result("hf_mirror", GROUP_ORIGIN, "HF 镜像站", hf_endpoint),
                route,
                f"{hf_endpoint}/api/models/openai-community/gpt2",
            )
        )
    origin_checks += [
        _reach(
            Result("huggingface", GROUP_ORIGIN, "Hugging Face 官方", "https://huggingface.co"),
            route,
            "https://huggingface.co/api/models/openai-community/gpt2",
        ),
        _reach(
            Result(
                "ollama_registry", GROUP_ORIGIN, "Ollama 官方模型库", "https://registry.ollama.ai"
            ),
            route,
            "https://registry.ollama.ai/v2/",
        ),
        _reach(
            Result("github", GROUP_ORIGIN, "GitHub（Release 文件）", "https://github.com"),
            route,
            "https://github.com/",
        ),
    ]
    results = await asyncio.gather(
        check_mirror(route),
        check_sync(route, settings),
        *origin_checks,
        check_aria2(settings),
        check_ollama(route, ollama_url),
        check_docker(settings, route),
    )
    checks = [vars(item) for item in results]
    summary = {
        key: sum(1 for c in checks if c["status"] == key) for key in ("ok", "warn", "fail", "skip")
    }
    return {
        "proxy": {
            "url": netproxy.mask(route.proxy),
            "no_proxy": route.no_proxy,
        },
        "checks": checks,
        "summary": summary,
        "allowlist": allowlist(settings, hf_endpoint),
        "advice": advice(checks, route),
    }


def advice(checks: list[dict], route: Route) -> list[str]:
    """What to do next, from the pattern of results."""
    by_id = {c["id"]: c for c in checks}
    overseas = [by_id[i] for i in _OVERSEAS if i in by_id]
    overseas_ok = any(c["status"] == "ok" for c in overseas)
    proxied = [c for c in overseas if c["via"] == "proxy"]
    reachable = any(
        c["status"] == "ok" for c in checks if c["group"] in (GROUP_MIRROR, GROUP_ORIGIN)
    )
    mirror_ok = by_id.get("mirror", {}).get("status") == "ok"
    sync_ok = by_id.get("sync", {}).get("status") == "ok"
    tips: list[str] = []
    if proxied and all("连不上代理" in c["detail"] for c in proxied):
        tips.append("连不上代理：检查代理地址和端口，以及本机能否访问代理服务器。")
    elif proxied and any(c["status"] == "ok" for c in proxied):
        tips.append(
            "代理可用：没有同步节点时，Release 文件会经代理从 GitHub 直接下载；"
            "HF 模型想走官方源，可把 HF 端点改为 https://huggingface.co。"
        )
    elif proxied:
        tips.append("经代理也访问不了海外源站：检查代理账号，以及代理本身能否访问海外。")
    if not mirror_ok and by_id.get("mirror", {}).get("status") != "skip":
        tips.append("镜像仓库不通：先放行镜像仓库域名，或把 SWR_MIRROR 指向客户内网的 Harbor。")
    if mirror_ok and not sync_ok and not overseas_ok:
        tips.append(
            "海外源站不通：已同步到镜像仓库的内容可以正常下载；缺少的内容需要配置代理，"
            "或部署方案 B 同步节点（或在 DMZ 放一台能出网的同步节点）。"
        )
    if not reachable:
        tips.append("当前完全无法出网：配置代理后再检测；物理隔离的环境需要离线导入。")
    if overseas_ok and not route.proxy:
        tips.append("可以直连海外源站：国内源没有的内容会直接从源站下载。")
    return tips


_OVERSEAS = ("huggingface", "ollama_registry", "github")
