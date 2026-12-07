"""Name contract: vectors copied from docker-registry-mirrors internal/names/names_test.go."""

import pytest

from app.sync import refs

IMAGE = {
    "nginx": "docker.io/library/nginx:latest",
    "nginx:1.27": "docker.io/library/nginx:1.27",
    "vllm/vllm-openai:qwen4": "docker.io/vllm/vllm-openai:qwen4",
    "docker://nginx": "docker.io/library/nginx:latest",
    "index.docker.io/library/redis:7": "docker.io/library/redis:7",
    "ghcr.io/a/b": "ghcr.io/a/b:latest",
    "registry.k8s.io/pause:3.9": "registry.k8s.io/pause:3.9",
    "localhost:5000/x/y:z": "localhost:5000/x/y:z",
    "registry.ollama.ai/qwen3:0.6b": "registry.ollama.ai/library/qwen3:0.6b",
    "ollama.com/library/gpt-oss:20b": "registry.ollama.ai/library/gpt-oss:20b",
    " https://quay.io/prometheus/prometheus:v2 ": "quay.io/prometheus/prometheus:v2",
    "busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec": (
        "docker.io/library/busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
    ),
}


@pytest.mark.parametrize("raw,want", IMAGE.items())
def test_image(raw, want):
    assert refs.image(raw) == want


@pytest.mark.parametrize("bad", ["", "Nginx", "a/b;rm -rf /", "a/$(id)", "docker.io/", "x:y:z:w"])
def test_image_rejects(bad):
    with pytest.raises(ValueError):
        refs.image(bad)


@pytest.mark.parametrize(
    "raw,want",
    [
        ("docker.io/library/nginx:1.27", ("docker.io/library/nginx", "1.27")),
        ("localhost:5000/x/y", ("localhost:5000/x/y", "latest")),
        ("localhost:5000/x/y:z", ("localhost:5000/x/y", "z")),
        ("docker.io/a/b@sha256:abc", ("docker.io/a/b", "sha256:abc")),
    ],
)
def test_split_ref(raw, want):
    assert refs.split_ref(raw) == want


@pytest.mark.parametrize(
    "raw,want",
    [
        ("qwen3:0.6b", ("library/qwen3", "0.6b")),
        ("qwen3", ("library/qwen3", "latest")),
        ("library/qwen3:0.6b", ("library/qwen3", "0.6b")),
        ("registry.ollama.ai/library/smollm:135m", ("library/smollm", "135m")),
        ("https://ollama.com/library/gpt-oss:20b", ("library/gpt-oss", "20b")),
        ("huihui_ai/qwen3-abliterated:8b", ("huihui_ai/qwen3-abliterated", "8b")),
    ],
)
def test_ollama(raw, want):
    assert refs.ollama(raw) == want


@pytest.mark.parametrize("bad", ["", "a/b/c:1", "Qwen3"])
def test_ollama_rejects(bad):
    with pytest.raises(ValueError):
        refs.ollama(bad)


@pytest.mark.parametrize(
    "raw,want",
    [
        ("Qwen/Qwen3-0.6B", ("Qwen/Qwen3-0.6B", "main")),
        ("https://huggingface.co/Qwen/Qwen3-0.6B/", ("Qwen/Qwen3-0.6B", "main")),
        (
            "hf.co/deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B/tree/v2",
            ("deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B", "v2"),
        ),
        (
            "Qwen/Qwen3-0.6B@c1899de289a04d12100db370d81485cdf75e47ca",
            ("Qwen/Qwen3-0.6B", "c1899de289a04d12100db370d81485cdf75e47ca"),
        ),
    ],
)
def test_hf(raw, want):
    assert refs.hf(raw) == want


@pytest.mark.parametrize("bad", ["qwen3", "Qwen/../etc", "a/b;rm", "a/b@-x"])
def test_hf_rejects(bad):
    with pytest.raises(ValueError):
        refs.hf(bad)


def test_hf_repo():
    assert refs.hf_repo("Qwen/Qwen3-0.6B") == "models/huggingface.co/qwen/qwen3-0.6b"


@pytest.mark.parametrize(
    "raw,repo,tag,name",
    [
        (
            "https://github.com/derailed/k9s/releases/download/v0.32.5/k9s_Linux_amd64.tar.gz",
            "files/github.com/derailed/k9s",
            "v0.32.5__k9s_Linux_amd64.tar.gz",
            "k9s_Linux_amd64.tar.gz",
        ),
        (
            "github.com/jqlang/jq/releases/download/jq-1.8.2/jq-linux-amd64",
            "files/github.com/jqlang/jq",
            "jq-1.8.2__jq-linux-amd64",
            "jq-linux-amd64",
        ),
        (
            "https://github.com/Foo/Bar.js/releases/download/v1.0.0+build.5/a%2Bb.zip?x=1",
            "files/github.com/foo/bar.js",
            "v1.0.0-build.5__a-2Bb.zip",
            "a%2Bb.zip",
        ),
    ],
)
def test_file(raw, repo, tag, name):
    _, got_repo, got_tag, got_name = refs.file(raw)
    assert (got_repo, got_tag, got_name) == (repo, tag, name)


@pytest.mark.parametrize(
    "bad",
    ["https://example.com/x.tar.gz", "https://github.com/a/b/releases/download/v1/$(id)"],
)
def test_file_rejects(bad):
    with pytest.raises(ValueError):
        refs.file(bad)


@pytest.mark.parametrize(
    "path,want",
    [
        ("config.json", True),
        ("original/params.json", True),
        ("a/b/c.safetensors", True),
        ("../x", False),
        ("/etc/passwd", False),
        ("a/../../x", False),
        (".hidden", False),
        ("a\b", False),
        ("", False),
        ("C:/x", False),
    ],
)
def test_safe_rel_path(path, want):
    assert refs.safe_rel_path(path) is want


def test_target_mapping_for_every_kind():
    assert refs.target("image", "nginx:1.27").path == "docker.io/library/nginx:1.27"
    t = refs.target("image", "ollama.com/library/qwen3:0.6b")  # images of the Ollama host
    assert (t.kind, t.path, t.label) == (
        "ollama",
        "registry.ollama.ai/library/qwen3:0.6b",
        "sync image",
    )
    t = refs.target("hf", "Qwen/Qwen3-0.6B")
    assert (t.repo, t.tag, t.label) == (
        "models/huggingface.co/qwen/qwen3-0.6b",
        "main",
        "sync model",
    )
    t = refs.target("file", "github.com/jqlang/jq/releases/download/jq-1.8.2/jq-linux-amd64")
    assert (
        t.path == "files/github.com/jqlang/jq:jq-1.8.2__jq-linux-amd64" and t.label == "sync file"
    )
    pinned = refs.target("image", "busybox@sha256:" + "a" * 64)
    assert pinned.path == "docker.io/library/busybox@sha256:" + "a" * 64
