"""Sync engine against in-memory registries: every kind, resume, skip, limits."""

import asyncio
import hashlib
import json

import httpx
import pytest
import respx
from fake_registry import MEDIA_INDEX, FakeRegistry, digest_of

from app.sync import engine, refs
from app.sync.registry import CHUNK, Registry


async def _noop(*_a, **_k):
    return None


def _dest(host="mirror.test", ns="ns"):
    return engine.Destination(Registry(host, username="u", password="p"), ns)


@pytest.mark.asyncio
async def test_image_copy_preserves_digests_and_skips_when_current():
    src = FakeRegistry("ghcr.io")
    dst = FakeRegistry("mirror.test")
    top = src.add_image("acme/app", "v1", [b"layer-one" * 1000, b"layer-two"])
    seen = []

    async def progress(done, total, msg):
        seen.append((done, total))

    with respx.mock(assert_all_called=False) as router:
        src.mount(router)
        dst.mount(router)
        target = refs.target("image", "ghcr.io/acme/app:v1")
        result = await engine.run(target, _dest(), progress, asyncio.Event())
        assert not result.skipped
        body, _ = dst.manifests[("ns/ghcr.io/acme/app", "v1")]
        assert digest_of(body) == top  # byte-for-byte: digest preserved
        assert seen[-1][0] == seen[-1][1] > 0
        again = await engine.run(target, _dest(), _noop, asyncio.Event())
        assert again.skipped and "摘要一致" in again.detail


@pytest.mark.asyncio
async def test_multi_arch_index_copies_every_platform():
    src_host = FakeRegistry("registry-1.docker.io")  # Docker Hub API host
    dst = FakeRegistry("mirror.test")
    amd = src_host.add_image("library/busybox", "amd", [b"amd64-layer"])
    arm = src_host.add_image("library/busybox", "arm", [b"arm64-layer"])
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": MEDIA_INDEX,
            "manifests": [
                {
                    "digest": amd,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "size": 1,
                },
                {
                    "digest": arm,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "size": 1,
                },
            ],
        }
    ).encode()
    src_host.add_manifest("library/busybox", "1.37", index, MEDIA_INDEX)
    with respx.mock(assert_all_called=False) as router:
        src_host.mount(router)
        dst.mount(router)
        await engine.run(refs.target("image", "busybox:1.37"), _dest(), _noop, asyncio.Event())
    repo = "ns/docker.io/library/busybox"
    assert (repo, "1.37") in dst.manifests
    assert (repo, amd) in dst.manifests and (repo, arm) in dst.manifests
    assert (repo, digest_of(b"arm64-layer")) in dst.blobs


@pytest.mark.asyncio
async def test_large_blob_is_uploaded_in_chunks_without_buffering():
    src = FakeRegistry("quay.io")
    dst = FakeRegistry("mirror.test")
    big = bytes(range(256)) * (CHUNK // 256 + 4096)  # just over one chunk
    src.add_image("org/big", "1", [big])
    with respx.mock(assert_all_called=False) as router:
        src.mount(router)
        dst.mount(router)
        await engine.run(refs.target("image", "quay.io/org/big:1"), _dest(), _noop, asyncio.Event())
    assert dst.patches >= 1
    assert dst.blobs[("ns/quay.io/org/big", digest_of(big))] == big


@pytest.mark.asyncio
async def test_ollama_model_lands_where_edges_look():
    src = FakeRegistry("registry.ollama.ai", auth=False)
    dst = FakeRegistry("mirror.test")
    src.add_image("library/qwen3", "0.6b", [b"gguf-weights"])
    with respx.mock(assert_all_called=False) as router:
        src.mount(router)
        dst.mount(router)
        t = refs.target("ollama", "qwen3:0.6b")
        await engine.run(t, _dest(), _noop, asyncio.Event())
    assert ("ns/registry.ollama.ai/library/qwen3", "0.6b") in dst.manifests


def _hf_api(router, files):
    siblings = []
    for path, data, lfs in files:
        entry = {"rfilename": path, "size": len(data)}
        if lfs:
            entry["lfs"] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        siblings.append(entry)
        router.get(f"https://hf.test/Org/Model/resolve/{'c' * 40}/{path}").mock(
            return_value=httpx.Response(200, content=data)
        )
    siblings.append({"rfilename": ".gitattributes", "size": 10})
    siblings.append({"rfilename": "../escape", "size": 1})
    router.get(url__startswith="https://hf.test/api/models/Org/Model/revision/").mock(
        return_value=httpx.Response(200, json={"sha": "c" * 40, "siblings": siblings})
    )


@pytest.mark.asyncio
async def test_hf_sync_writes_the_manifest_dlmodel_edges_read():
    from app.downloaders import swr

    dst = FakeRegistry("mirror.test")
    files = [("config.json", b'{"a":1}', False), ("model.safetensors", b"W" * 5000, True)]
    with respx.mock(assert_all_called=False) as router:
        dst.mount(router)
        _hf_api(router, files)
        t = refs.target("hf", "Org/Model")
        result = await engine.sync_hf(t, _dest(), _noop, asyncio.Event(), origin="https://hf.test")
        assert not result.skipped
        repo = "ns/models/huggingface.co/org/model"
        assert (repo, "c" * 40) in dst.manifests and (repo, "main") in dst.manifests
        body, _ = dst.manifests[(repo, "main")]
        parsed = swr._hf_files(json.loads(body))  # the edge's own parser accepts it
        assert [f.path for f in parsed] == ["config.json", "model.safetensors"]
        assert json.loads(body)["artifactType"] == refs.HF_ARTIFACT_TYPE
        again = await engine.sync_hf(t, _dest(), _noop, asyncio.Event(), origin="https://hf.test")
        assert again.skipped


@pytest.mark.asyncio
async def test_hf_sync_refuses_gated_without_token_and_enforces_size_cap():
    dst = FakeRegistry("mirror.test")
    with respx.mock(assert_all_called=False) as router:
        dst.mount(router)
        router.get(url__startswith="https://hf.test/api/models/").mock(
            return_value=httpx.Response(
                200, json={"sha": "c" * 40, "gated": "auto", "siblings": []}
            )
        )
        with pytest.raises(RuntimeError, match="gated"):
            await engine.sync_hf(
                refs.target("hf", "Org/Model"),
                _dest(),
                _noop,
                asyncio.Event(),
                origin="https://hf.test",
            )
    with respx.mock(assert_all_called=False) as router:
        dst.mount(router)
        _hf_api(router, [("model.safetensors", b"W" * 5000, True)])
        with pytest.raises(RuntimeError, match="上限"):
            await engine.sync_hf(
                refs.target("hf", "Org/Model"),
                _dest(),
                _noop,
                asyncio.Event(),
                origin="https://hf.test",
                limits=engine.Limits(hf_max_bytes=100),
            )


@pytest.mark.asyncio
async def test_file_sync_matches_docker_registry_mirrors_layout_and_reuses():
    dst = FakeRegistry("mirror.test")
    url = "https://github.com/jqlang/jq/releases/download/jq-1.8.2/jq-linux-amd64"
    payload = b"\x7fELF" + b"j" * 3000
    with respx.mock(assert_all_called=False) as router:
        dst.mount(router)
        router.head(url).mock(
            return_value=httpx.Response(200, headers={"content-length": str(len(payload))})
        )
        get = router.get(url).mock(return_value=httpx.Response(200, content=payload))
        t = refs.target("file", url)
        await engine.run(t, _dest(), _noop, asyncio.Event())
        body, _ = dst.manifests[("ns/files/github.com/jqlang/jq", "jq-1.8.2__jq-linux-amd64")]
        doc = json.loads(body)
        assert doc["artifactType"] == refs.FILE_ARTIFACT_TYPE
        assert doc["annotations"]["org.opencontainers.image.source"] == url
        assert doc["layers"][0]["annotations"]["org.opencontainers.image.title"] == "jq-linux-amd64"
        assert doc["layers"][0]["digest"] == digest_of(payload)
        again = await engine.run(t, _dest(), _noop, asyncio.Event())
        assert again.skipped and get.call_count == 1


@pytest.mark.asyncio
async def test_cancel_stops_mid_copy():
    src = FakeRegistry("quay.io")
    dst = FakeRegistry("mirror.test")
    src.add_image("org/app", "1", [b"x" * 10_000])
    cancelled = asyncio.Event()

    async def progress(done, total, msg):
        if done:
            cancelled.set()

    with respx.mock(assert_all_called=False) as router:
        src.mount(router)
        dst.mount(router)
        with pytest.raises(engine.SyncCancelled):
            await engine.run(
                refs.target("image", "quay.io/org/app:1"), _dest(), progress, cancelled
            )
    assert ("ns/quay.io/org/app", "1") not in dst.manifests


@pytest.mark.asyncio
async def test_missing_source_is_a_clear_error():
    src = FakeRegistry("ghcr.io")
    dst = FakeRegistry("mirror.test")
    with respx.mock(assert_all_called=False) as router:
        src.mount(router)
        dst.mount(router)
        with pytest.raises(RuntimeError, match="源站不存在"):
            await engine.run(
                refs.target("image", "ghcr.io/acme/nope:1"), _dest(), _noop, asyncio.Event()
            )
