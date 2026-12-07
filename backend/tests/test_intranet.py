"""Intranet deployments: outbound proxy, private mirror registry, network self-check."""

import base64
import json
import os
import types

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import netproxy
from app.downloaders import swr

TOKEN = "test-admin-token-123456"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")


@pytest.fixture(autouse=True)
def _clean_proxy(monkeypatch):
    """netproxy edits os.environ: start and end every test without a proxy."""
    for key in _PROXY_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(netproxy, "_BASELINE", {key: None for key in _PROXY_ENV})
    yield
    netproxy.apply(types.SimpleNamespace(), None)
    for key in _PROXY_ENV:
        os.environ.pop(key, None)


def _settings(**kw):
    base = {
        "aria2_rpc_url": "http://aria2:6800/jsonrpc",
        "ollama_base_url": "http://ollama:11434",
        "vllm_base_url": "http://vllm:8000",
        "deploy_public_host": "",
        "swr_mirror": "swr.cn-east-3.myhuaweicloud.com/sreyun",
        "hf_endpoint": "https://hf-mirror.com",
    }
    base.update(kw)
    return types.SimpleNamespace(**base)


# ---------------------------------------------------------------- proxy ----


def test_proxy_urls_are_validated_with_readable_reasons():
    assert netproxy.normalize("10.0.0.8:3128") == "http://10.0.0.8:3128"
    assert netproxy.normalize(" http://u:p@proxy.corp:8080/ ") == "http://u:p@proxy.corp:8080"
    with pytest.raises(ValueError, match="SOCKS"):
        netproxy.normalize("socks5://127.0.0.1:1080")
    with pytest.raises(ValueError, match="端口"):
        netproxy.normalize("http://proxy.corp")
    with pytest.raises(ValueError, match="只能包含"):
        netproxy.normalize("http://proxy.corp:3128/path")
    assert netproxy.mask("http://u:secret@proxy.corp:8080") == "http://u:****@proxy.corp:8080"
    assert netproxy.mask("http://proxy.corp:8080") == "http://proxy.corp:8080"


def test_apply_routes_external_traffic_and_keeps_the_stack_direct():
    netproxy.apply(_settings(), "http://proxy.corp:3128", "all", ["harbor.corp"])
    assert os.environ["HTTPS_PROXY"] == os.environ["http_proxy"] == "http://proxy.corp:3128"
    no_proxy = os.environ["NO_PROXY"].split(",")
    for host in ("aria2", "ollama", "vllm", "localhost", "harbor.corp"):
        assert host in no_proxy
    # "all": the public mirror goes through the proxy too (it is the only way out).
    assert netproxy.proxy_for("https://swr.cn-east-3.myhuaweicloud.com/v2/") is not None
    assert netproxy.proxy_for("https://huggingface.co/api") == "http://proxy.corp:3128"
    assert netproxy.proxy_for("http://aria2:6800/jsonrpc") is None
    assert netproxy.aria2_options("https://github.com/x") == {"all-proxy": "http://proxy.corp:3128"}

    netproxy.apply(_settings(), "http://proxy.corp:3128", "overseas")
    assert netproxy.proxy_for("https://swr.cn-east-3.myhuaweicloud.com/v2/") is None
    assert netproxy.proxy_for("https://www.modelscope.cn/api") is None
    assert netproxy.proxy_for("https://hf-mirror.com/api") is None
    assert netproxy.proxy_for("https://huggingface.co/api") == "http://proxy.corp:3128"

    netproxy.apply(_settings(), None)
    assert "HTTPS_PROXY" not in os.environ and "NO_PROXY" not in os.environ
    assert netproxy.current()["source"] is None
    assert netproxy.aria2_options("https://github.com/x") == {}


def test_intranet_mirror_is_never_sent_to_the_proxy():
    netproxy.apply(_settings(swr_mirror="http://harbor:8080/mirror"), "http://p:1", "all")
    assert netproxy.proxy_for("http://harbor:8080/v2/") is None
    netproxy.apply(_settings(swr_mirror="10.1.2.3:5000/mirror"), "http://p:1", "all")
    assert netproxy.proxy_for("https://10.1.2.3:5000/v2/") is None


def test_deployment_env_proxy_is_the_fallback_and_gets_internal_hosts(monkeypatch):
    baseline = {key: None for key in _PROXY_ENV}
    baseline.update(HTTPS_PROXY="http://env-proxy:3128", NO_PROXY="corp.local")
    monkeypatch.setattr(netproxy, "_BASELINE", baseline)
    netproxy.apply(_settings(), None)
    state = netproxy.current()
    assert state["source"] == "env" and state["url"] == "http://env-proxy:3128"
    assert {"corp.local", "aria2"} <= set(os.environ["NO_PROXY"].split(","))
    netproxy.apply(_settings(), "http://ui-proxy:8080")
    assert netproxy.current()["source"] == "ui"
    assert os.environ["HTTPS_PROXY"] == "http://ui-proxy:8080"


def test_no_proxy_matching_follows_curl_rules():
    rules = [".corp.example", "10.0.0.0/8", "harbor"]
    assert netproxy.bypassed("a.corp.example", rules)
    assert netproxy.bypassed("corp.example", rules)
    assert not netproxy.bypassed("evilcorp.example", rules)
    assert netproxy.bypassed("10.20.30.40", rules)
    assert not netproxy.bypassed("11.0.0.1", rules)
    assert netproxy.bypassed("harbor", rules)
    assert netproxy.bypassed("anything", ["*"])


def _app(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("HF_ENDPOINT", "https://hf-mirror.com")  # other tests leave theirs
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    from app.main import create_app

    return create_app()


def test_settings_page_saves_tests_and_clears_the_proxy(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        bad = client.put("/api/settings", headers=AUTH, json={"proxy_url": "socks5://x:1"})
        assert bad.status_code == 400 and "SOCKS" in bad.json()["detail"]

        saved = client.put(
            "/api/settings",
            headers=AUTH,
            json={
                "proxy_url": "http://bob:pw@proxy.corp:3128",
                "proxy_scope": "overseas",
                "proxy_no_proxy": "harbor.corp, 10.0.0.0/8",
            },
        ).json()
        assert saved["proxy_set"] and saved["proxy_preview"] == "http://bob:****@proxy.corp:3128"
        assert saved["proxy_scope"] == "overseas"
        assert saved["proxy_no_proxy"] == "harbor.corp,10.0.0.0/8"
        assert saved["proxy_source"] == "ui"
        assert "pw" not in json.dumps(saved)
        assert os.environ["HTTPS_PROXY"] == "http://bob:pw@proxy.corp:3128"
        assert "harbor.corp" in os.environ["NO_PROXY"].split(",")

        # Unrelated saves keep the proxy.
        client.put("/api/settings", headers=AUTH, json={"download_concurrency": 3})
        assert client.get("/api/settings", headers=AUTH).json()["proxy_set"]

        cleared = client.put("/api/settings", headers=AUTH, json={"clear_proxy_url": True}).json()
        assert not cleared["proxy_set"] and cleared["proxy_source"] is None
        assert "HTTPS_PROXY" not in os.environ


# ------------------------------------------------------- private mirror ----


def test_private_mirror_settings_parse(monkeypatch):
    assert swr.parse_mirror("http://harbor.corp:8080/mirror") == swr.Mirror(
        "harbor.corp:8080", "mirror", "http"
    )
    assert swr.parse_mirror("harbor.corp/mirror").scheme == "https"
    assert swr.parse_mirror("localhost:5000/ns").insecure
    monkeypatch.setenv("SWR_MIRROR_CA_FILE", "/nonexistent/ca.crt")
    with pytest.raises(RuntimeError, match="SWR_MIRROR_CA_FILE"):
        swr.mirror_verify()


async def test_private_mirror_basic_auth(monkeypatch):
    monkeypatch.setenv("SWR_MIRROR_USERNAME", "robot")
    monkeypatch.setenv("SWR_MIRROR_PASSWORD", "s3cret")
    mirror = swr.Mirror("harbor.corp:8080", "mirror", "http")
    expected = "Basic " + base64.b64encode(b"robot:s3cret").decode()
    with respx.mock() as router:
        router.get("http://harbor.corp:8080/v2/").mock(
            return_value=httpx.Response(401, headers={"www-authenticate": 'Basic realm="r"'})
        )
        async with swr._client() as client:
            assert await swr._token(client, mirror, "mirror/x") == expected
    monkeypatch.delenv("SWR_MIRROR_USERNAME")
    with respx.mock() as router:
        router.get("http://harbor.corp:8080/v2/").mock(
            return_value=httpx.Response(401, headers={"www-authenticate": 'Basic realm="r"'})
        )
        async with swr._client() as client:
            with pytest.raises(RuntimeError, match="SWR_MIRROR_USERNAME"):
                await swr._token(client, mirror, "mirror/x")


async def test_private_mirror_token_flow_sends_credentials(monkeypatch):
    monkeypatch.setenv("SWR_MIRROR_USERNAME", "robot")
    monkeypatch.setenv("SWR_MIRROR_PASSWORD", "s3cret")
    mirror = swr.Mirror("harbor.corp:8080", "mirror", "http")
    seen = {}

    def token(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"token": "tok"})

    with respx.mock() as router:
        router.get("http://harbor.corp:8080/v2/").mock(
            return_value=httpx.Response(
                401,
                headers={
                    "www-authenticate": 'Bearer realm="http://harbor.corp:8080/service/token",'
                    'service="harbor-registry"'
                },
            )
        )
        router.get(url__startswith="http://harbor.corp:8080/service/token").mock(side_effect=token)
        async with swr._client() as client:
            assert await swr._token(client, mirror, "mirror/x") == "Bearer tok"
    assert seen["auth"] == "Basic " + base64.b64encode(b"robot:s3cret").decode()

    # An https mirror must not accept a token realm over plain HTTP.
    secure = swr.Mirror("harbor.corp", "mirror")
    with respx.mock() as router:
        router.get("https://harbor.corp/v2/").mock(
            return_value=httpx.Response(
                401, headers={"www-authenticate": 'Bearer realm="http://evil/token"'}
            )
        )
        async with swr._client() as client:
            with pytest.raises(RuntimeError, match="无效的认证地址"):
                await swr._token(client, secure, "mirror/x")


async def test_docker_pulls_from_private_mirror_carry_registry_auth(monkeypatch):
    from app.deploy.docker_client import API_VERSION, DockerClient

    monkeypatch.setenv("SWR_MIRROR", "harbor.corp/mirror")
    monkeypatch.setenv("SWR_MIRROR_USERNAME", "robot")
    monkeypatch.setenv("SWR_MIRROR_PASSWORD", "s3cret")
    assert swr.docker_auth("docker.io/library/nginx:1") is None
    captured = []

    def create(request):
        captured.append(request.headers.get("x-registry-auth"))
        return httpx.Response(200, text='{"status":"Pull complete","id":"l1"}\n')

    with respx.mock() as router:
        router.post(f"http://docker/{API_VERSION}/images/create").mock(side_effect=create)
        client = DockerClient(base_url="http://docker")
        try:
            [_ async for _ in client.pull_image("harbor.corp/mirror/docker.io/library/nginx:1")]
            [_ async for _ in client.pull_image("nginx:1")]
        finally:
            await client.aclose()
    payload = json.loads(base64.urlsafe_b64decode(captured[0]))
    assert payload == {"username": "robot", "password": "s3cret", "serveraddress": "harbor.corp"}
    assert captured[1] is None


# ------------------------------------------------------------ self-check ----


def _mock_internet(router, *, github_ok=True):
    router.route(host="testserver").pass_through()
    router.get("https://mirror.test/v2/").mock(
        return_value=httpx.Response(
            401, headers={"www-authenticate": 'Bearer realm="https://mirror.test/auth"'}
        )
    )
    router.get(url__startswith="https://mirror.test/auth").mock(
        return_value=httpx.Response(200, json={"token": "t"})
    )
    router.get("https://sync.node.test/api/sync/capabilities").mock(
        return_value=httpx.Response(401, json={"detail": "bad token"})
    )
    router.route(host="www.modelscope.cn").mock(return_value=httpx.Response(200, json={}))
    router.route(host="hf-mirror.com").mock(return_value=httpx.Response(200, json={}))
    router.route(host="huggingface.co").mock(side_effect=httpx.ConnectTimeout("timed out"))
    router.route(host="registry.ollama.ai").mock(
        side_effect=httpx.ConnectError("[Errno -2] Name or service not known")
    )
    router.route(host="github.com").mock(
        return_value=httpx.Response(200) if github_ok else httpx.Response(502)
    )
    router.route(host="aria2").mock(return_value=httpx.Response(200, json={"result": {}}))
    router.route(host="ollama").mock(return_value=httpx.Response(200, json={"version": "0.9.0"}))
    router.route(host="127.0.0.1").mock(side_effect=httpx.ConnectError("refused"))  # Docker


def test_network_check_explains_each_source(monkeypatch, tmp_path):
    app = _app(
        monkeypatch,
        tmp_path,
        SWR_MIRROR="mirror.test/ns",
        SWR_MIRROR_USERNAME="robot",
        SWR_MIRROR_PASSWORD="pw",
        SYNC_BACKEND="node",
        SYNC_NODE_URL="https://sync.node.test",
        SYNC_NODE_TOKEN="node-token-1234567890",
        DOCKER_HOST="tcp://127.0.0.1:1",
    )
    with respx.mock(assert_all_called=False) as router:
        _mock_internet(router, github_ok=False)
        with TestClient(app) as client:
            resp = client.post("/api/settings/network-check", headers=AUTH, json={})
    assert resp.status_code == 200, resp.text
    report = resp.json()
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["mirror"]["status"] == "ok" and "账号验证通过" in by_id["mirror"]["detail"]
    assert by_id["sync"]["status"] == "fail" and "Token" in by_id["sync"]["detail"]
    assert by_id["modelscope"]["status"] == "ok"
    assert by_id["hf_mirror"]["status"] == "ok"
    assert by_id["huggingface"]["status"] == "fail"
    assert "防火墙" in by_id["huggingface"]["detail"]
    assert "域名解析失败" in by_id["ollama_registry"]["detail"]
    assert by_id["github"]["status"] == "warn"
    assert by_id["ollama"]["status"] == "ok" and "0.9.0" in by_id["ollama"]["detail"]
    assert by_id["docker"]["status"] == "skip"
    assert all(c["via"] in ("direct", "local") for c in report["checks"])
    hosts = [item["host"] for item in report["allowlist"]]
    assert "mirror.test" in hosts and "sync.node.test" in hosts and "github.com" in hosts
    assert report["summary"]["fail"] >= 3
    assert report["proxy"]["url"] is None


def test_network_check_can_try_a_proxy_before_saving(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path, SWR_MIRROR="off", DOCKER_HOST="tcp://127.0.0.1:1")
    with respx.mock(assert_all_called=False) as router:
        _mock_internet(router)
        with TestClient(app) as client:
            bad = client.post(
                "/api/settings/network-check", headers=AUTH, json={"proxy_url": "socks5://p:1"}
            )
            assert bad.status_code == 400
            report = client.post(
                "/api/settings/network-check",
                headers=AUTH,
                json={"proxy_url": "http://u:pw@proxy.corp:3128", "proxy_scope": "overseas"},
            ).json()
            # Trying a proxy does not save it.
            assert not client.get("/api/settings", headers=AUTH).json()["proxy_set"]
    assert report["proxy"] == {
        "url": "http://u:****@proxy.corp:3128",
        "no_proxy": report["proxy"]["no_proxy"],
        "source": "test",
    }
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["mirror"]["status"] == "skip"
    assert by_id["huggingface"]["via"] == "proxy"
    assert by_id["modelscope"]["via"] == "direct"  # domestic: direct under "overseas"
    assert by_id["aria2"]["via"] == "local"


def test_network_check_in_demo_mode_makes_no_requests(monkeypatch, tmp_path):
    app = _app(
        monkeypatch, tmp_path, DEMO_MODE="1", ADMIN_USERNAME="demo", ADMIN_PASSWORD="demo-pass-123"
    )
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        with TestClient(app) as client:
            report = client.post("/api/settings/network-check", headers=AUTH, json={}).json()
        external = [call for call in router.calls if call.request.url.host != "testserver"]
    assert report["demo"] is True and report["checks"]
    assert external == []


def test_dead_proxy_is_named_and_advice_counts_only_proxied_origins():
    from app import diagnostics

    detail = diagnostics.explain(httpx.ConnectError("refused"), "http://u:pw@10.0.0.8:3128")
    assert "连不上代理 10.0.0.8:3128" in detail and "pw" not in detail
    assert "代理拒绝转发" in diagnostics.explain(httpx.ProxyError("502"), "http://p:1")

    def row(cid, status, via, detail=""):
        group = diagnostics.GROUP_ORIGIN
        return {"id": cid, "group": group, "status": status, "via": via, "detail": detail}

    route = diagnostics.Route("http://10.0.0.8:3128", [])
    dead = "连不上代理 10.0.0.8:3128：…"
    checks = [
        {
            "id": "mirror",
            "group": diagnostics.GROUP_MIRROR,
            "status": "ok",
            "via": "direct",
            "detail": "",
        },
        row("hf_mirror", "ok", "direct"),  # domestic success must not count for the proxy
        row("huggingface", "fail", "proxy", dead),
        row("github", "fail", "proxy", dead),
    ]
    tips = diagnostics.advice(checks, route)
    assert any("连不上代理" in t for t in tips)
    assert not any("代理可用" in t for t in tips)
    checks[3] = row("github", "ok", "proxy")
    assert any("代理可用" in t for t in diagnostics.advice(checks, route))
