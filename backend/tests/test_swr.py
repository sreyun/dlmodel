"""Domestic OCI mirror (SWR) source: protocol, safety, and queue integration."""

import hashlib
import json

import httpx
import pytest
import respx

from app.downloaders import swr
from app.source_resolve import resolve_source

REG = "swr.example.cn"
MIRROR = swr.Mirror(REG, "ns")
HF_REPO = "ns/models/huggingface.co/org/model"
REALM = f"https://{REG}/auth"
CHALLENGE = f'Bearer realm="{REALM}",service="dockyard"'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


FILES = {"config.json": b'{"a": 1}', "sub/model.safetensors": b"\x00" * 4096}


def _hf_manifest(files=FILES, title_override=None):
    layers = []
    for path, data in files.items():
        layers.append(
            {
                "mediaType": "application/octet-stream",
                "digest": f"sha256:{_sha(data)}",
                "size": len(data),
                "annotations": {
                    "org.opencontainers.image.title": path if title_override is None else title_override
                },
            }
        )
    return {
        "schemaVersion": 2,
        "mediaType": swr.OCI_MANIFEST,
        "annotations": {"org.opencontainers.image.revision": "c" * 40},
        "config": {"mediaType": "application/vnd.oci.empty.v1+json", "digest": "x", "size": 2},
        "layers": layers,
    }


def _mock_registry(router, repo, manifest, blobs, *, synced=True):
    router.get(f"https://{REG}/v2/").mock(
        return_value=httpx.Response(401, headers={"www-authenticate": CHALLENGE})
    )

    def token(request):
        assert request.url.params["service"] == "dockyard"
        assert request.url.params["scope"] == f"repository:{repo}:pull"
        if not synced:
            return httpx.Response(401)
        return httpx.Response(200, json={"token": "tok", "expires_in": 900})

    router.get(REALM).mock(side_effect=token)
    router.get(url__regex=rf"https://{REG}/v2/{repo}/manifests/.*").mock(
        side_effect=lambda req: httpx.Response(200, content=json.dumps(manifest).encode())
        if req.url.path.endswith("/main") or req.url.path.endswith("/" + "c" * 40)
        else httpx.Response(404)
    )
    for digest, data in blobs.items():
        # Real registries 302 to a presigned object-storage URL.
        presigned = f"https://obs.example.cn/{digest}?sig=1"
        router.get(f"https://{REG}/v2/{repo}/blobs/sha256:{digest}").mock(
            return_value=httpx.Response(302, headers={"location": presigned})
        )
        router.get(presigned).mock(return_value=httpx.Response(200, content=data))


async def _noop(*_a, **_k):
    return None


# --- parsing -------------------------------------------------------------


@pytest.mark.parametrize("raw", ["", "off", "OFF", "none", None, "  "])
def test_mirror_can_be_disabled(raw):
    assert swr.parse_mirror(raw) is None


def test_mirror_parsing_accepts_scheme_and_slashes():
    assert swr.parse_mirror("https://SWR.cn-east-3.myhuaweicloud.com/sreyun/") == swr.Mirror(
        "swr.cn-east-3.myhuaweicloud.com", "sreyun"
    )
    assert swr.parse_mirror("reg.local:5000/a/b") == swr.Mirror("reg.local:5000", "a/b")


@pytest.mark.parametrize("raw", ["just-a-host", "host/../x", "host/ns with space", "/ns"])
def test_mirror_parsing_rejects_garbage(raw):
    with pytest.raises(ValueError):
        swr.parse_mirror(raw)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("qwen3", ("library/qwen3", "latest")),
        ("qwen3:0.6b", ("library/qwen3", "0.6b")),
        ("registry.ollama.ai/library/qwen3:0.6b", ("library/qwen3", "0.6b")),
        ("ollama.com/library/qwen3:0.6b", ("library/qwen3", "0.6b")),
        ("user/model:Q4_K_M", ("user/model", "Q4_K_M")),
        ("hf.co/org/repo:Q4", None),
        ("../etc:passwd", None),
    ],
)
def test_ollama_ref(name, expected):
    assert swr.ollama_ref(name) == expected


# --- Hugging Face snapshots ------------------------------------------------


@pytest.mark.asyncio
async def test_hf_snapshot_uses_registry_token_flow():
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), {})
        snap = await swr.hf_snapshot("Org/Model", None, MIRROR)
    assert snap is not None
    assert snap.repo == HF_REPO  # lower-cased like the mirror publishes it
    assert snap.commit == "c" * 40
    assert [f.path for f in snap.files] == list(FILES)
    assert snap.total == sum(len(v) for v in FILES.values())


@pytest.mark.asyncio
async def test_hf_snapshot_not_synced_returns_none():
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), {}, synced=False)
        assert await swr.hf_snapshot("org/model", None, MIRROR) is None
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), {})
        # a branch the mirror never synced
        assert await swr.hf_snapshot("org/model", "dev", MIRROR) is None
    assert await swr.hf_snapshot("org/model", None, None) is None
    assert await swr.hf_snapshot("not-a-repo", None, MIRROR) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["../escape", "/abs/path", "a/../../b", ""])
async def test_hf_snapshot_rejects_unsafe_paths(title):
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(title_override=title), {})
        with pytest.raises(RuntimeError):
            await swr.hf_snapshot("org/model", None, MIRROR)


@pytest.mark.asyncio
async def test_download_swr_hf_lands_verified_files_and_skips_on_rerun(tmp_path):
    swr._token_cache.clear()
    blobs = {_sha(v): v for v in FILES.values()}
    logs = []

    async def on_log(msg):
        logs.append(msg)

    progress = []

    async def on_progress(done, total, _speed):
        progress.append((done, total))

    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), blobs)
        snap = await swr.hf_snapshot("org/model", None, MIRROR)
        await swr.download_swr_hf(
            snap, "org/model", tmp_path, mirror=MIRROR, aria2=None, connections=4,
            on_progress=on_progress, on_log=on_log, retries=0, verify=True,
        )
        for path, data in FILES.items():
            assert (tmp_path / path).read_bytes() == data
        assert progress[-1] == (snap.total, snap.total)
        logs.clear()
        await swr.download_swr_hf(
            snap, "org/model", tmp_path, mirror=MIRROR, aria2=None, connections=4,
            on_progress=on_progress, on_log=on_log, retries=0, verify=True,
        )
    assert sum("已存在" in m for m in logs) == len(FILES)


@pytest.mark.asyncio
async def test_download_swr_hf_deletes_corrupt_blob(tmp_path):
    swr._token_cache.clear()
    blobs = {_sha(v): v for v in FILES.values()}
    blobs[_sha(FILES["config.json"])] = b"tampered"
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), blobs)
        snap = await swr.hf_snapshot("org/model", None, MIRROR)
        with pytest.raises(RuntimeError, match="校验失败"):
            await swr.download_swr_hf(
                snap, "org/model", tmp_path, mirror=MIRROR, aria2=None, connections=4,
                on_progress=_noop, on_log=_noop, retries=0, verify=True,
            )
    assert not (tmp_path / "config.json").exists()


# --- Ollama ------------------------------------------------------------------


OLLAMA_REPO = "ns/registry.ollama.ai/library/tiny"
OLLAMA_BLOBS = {"config": b'{"model_format":"gguf"}', "weights": b"GGUF" + b"\x01" * 2048}


def _ollama_manifest():
    cfg, weights = OLLAMA_BLOBS["config"], OLLAMA_BLOBS["weights"]
    return {
        "schemaVersion": 2,
        "mediaType": swr.DOCKER_MANIFEST,
        "config": {"digest": f"sha256:{_sha(cfg)}", "size": len(cfg)},
        "layers": [{"digest": f"sha256:{_sha(weights)}", "size": len(weights)}],
    }


def _mock_ollama_registry(router):
    manifest = _ollama_manifest()
    router.get(f"https://{REG}/v2/").mock(
        return_value=httpx.Response(401, headers={"www-authenticate": CHALLENGE})
    )
    router.get(REALM).mock(return_value=httpx.Response(200, json={"token": "tok"}))
    router.get(f"https://{REG}/v2/{OLLAMA_REPO}/manifests/1b").mock(
        return_value=httpx.Response(200, content=json.dumps(manifest).encode())
    )
    for data in OLLAMA_BLOBS.values():
        router.get(f"https://{REG}/v2/{OLLAMA_REPO}/blobs/sha256:{_sha(data)}").mock(
            return_value=httpx.Response(200, content=data)
        )
    return manifest


@pytest.mark.asyncio
async def test_swr_ollama_writes_store_layout_and_confirms(tmp_path):
    swr._token_cache.clear()
    models = tmp_path / "models"
    with respx.mock(assert_all_called=False) as router:
        _mock_ollama_registry(router)
        router.post("http://ollama:11434/api/show").mock(return_value=httpx.Response(200, json={}))
        snap = await swr.ollama_snapshot("tiny:1b", MIRROR)
        ok = await swr.download_swr_ollama(
            snap, "tiny:1b", models, mirror=MIRROR, base_url="http://ollama:11434",
            aria2=None, connections=4, on_progress=_noop, on_log=_noop, retries=0,
        )
    assert ok is True
    for data in OLLAMA_BLOBS.values():
        assert (models / "blobs" / f"sha256-{_sha(data)}").read_bytes() == data
    manifest = models / "manifests" / "registry.ollama.ai" / "library" / "tiny" / "1b"
    assert manifest.read_bytes() == snap.manifest
    assert list((models / ".dlmodel-tmp").iterdir()) == []


@pytest.mark.asyncio
async def test_swr_ollama_rolls_back_when_ollama_reads_another_store(tmp_path):
    swr._token_cache.clear()
    models = tmp_path / "models"
    with respx.mock(assert_all_called=False) as router:
        _mock_ollama_registry(router)
        router.post("http://ext:11434/api/show").mock(return_value=httpx.Response(404))
        snap = await swr.ollama_snapshot("tiny:1b", MIRROR)
        ok = await swr.download_swr_ollama(
            snap, "tiny:1b", models, mirror=MIRROR, base_url="http://ext:11434",
            aria2=None, connections=4, on_progress=_noop, on_log=_noop, retries=0,
        )
    assert ok is False
    assert not (models / "manifests" / "registry.ollama.ai" / "library" / "tiny" / "1b").exists()
    assert list((models / "blobs").iterdir()) == []


# --- source order ------------------------------------------------------------


async def _yes(_name):
    return True


async def _boom(_name):
    raise RuntimeError("network down")


@pytest.mark.asyncio
async def test_auto_puts_synced_mirror_first():
    order = await resolve_source(
        "org/m", "auto", "vllm", ms_exists=_yes, hf_exists=_yes, swr_exists=_yes
    )
    assert order == ["swr", "modelscope", "huggingface"]


@pytest.mark.asyncio
async def test_mirror_probe_error_is_skipped_not_fatal():
    order = await resolve_source(
        "org/m", "auto", "vllm", ms_exists=_yes, hf_exists=_yes, swr_exists=_boom
    )
    assert order == ["modelscope", "huggingface"]


@pytest.mark.asyncio
async def test_explicit_source_never_uses_mirror():
    order = await resolve_source(
        "org/m", "huggingface", "vllm", ms_exists=_yes, hf_exists=_yes, swr_exists=_yes
    )
    assert order == ["huggingface"]


# --- queue integration -------------------------------------------------------


@pytest.mark.asyncio
async def test_queue_auto_downloads_from_mirror_then_falls_back(tmp_path, monkeypatch):
    from app.db import init_db
    from app.queue import DownloadQueue

    await init_db(str(tmp_path / "app.db"))
    monkeypatch.setenv("MODEL_ROOT", str(tmp_path / "models"))
    monkeypatch.setenv("SWR_MIRROR", f"{REG}/ns")
    calls = []
    snapshot = swr.HfSnapshot(HF_REPO, "c" * 40, [swr.MirrorFile("a", 1, "0" * 64)])

    async def fake_snapshot(name, revision, mirror):
        calls.append(("probe", name, revision, mirror))
        return snapshot

    async def failing_swr(snap, name, dest, **_kw):
        calls.append(("swr", name))
        raise RuntimeError("mirror broke")

    async def fake_ms(name, dest, **_kw):
        calls.append(("modelscope", name))

    async def yes(*_a, **_k):
        return True

    monkeypatch.setattr("app.queue.swr.hf_snapshot", fake_snapshot)
    monkeypatch.setattr("app.queue.swr.download_swr_hf", failing_swr)
    monkeypatch.setattr("app.queue.download_modelscope", fake_ms)
    monkeypatch.setattr("app.queue.ms_repo_exists", yes)
    monkeypatch.setattr("app.queue.hf_repo_exists", yes)

    q = DownloadQueue(concurrency=1)
    task = {
        "id": "t1", "name": "Org/Model", "source": "auto", "target": "vllm",
        "revision": None, "dest_path": str(tmp_path / "models" / "hf" / "Org" / "Model"),
    }
    import asyncio

    await q._run_download(task, _noop, _noop, asyncio.Event())
    assert calls[0] == ("probe", "Org/Model", None, swr.Mirror(REG, "ns"))
    assert [c[0] for c in calls[1:]] == ["swr", "modelscope"]


@pytest.mark.asyncio
async def test_mirror_hit_skips_slow_fallback_probes():
    async def must_not_run(_name):
        raise AssertionError("fallback probed although the mirror has the model")

    order = await resolve_source(
        "org/m", "auto", "vllm", ms_exists=must_not_run, hf_exists=must_not_run,
        swr_exists=_yes,
    )
    assert order == ["swr", "modelscope", "huggingface"]


@pytest.mark.asyncio
async def test_probe_token_is_reused_for_first_blob():
    swr._token_cache.clear()
    with respx.mock(assert_all_called=False) as router:
        _mock_registry(router, HF_REPO, _hf_manifest(), {})
        await swr.hf_snapshot("org/model", None, MIRROR)
        token_calls = router.routes[1].call_count
        await swr._fresh_blob_auth(MIRROR, HF_REPO)
        assert router.routes[1].call_count == token_calls
