"""Name rules shared with sreyun/docker-registry-mirrors (the sync contract).

Port of ``internal/names/names.go``, itself kept in step with the workflow
scripts (``sync-image.sh`` / ``sync-file.sh`` / ``sync-hf.sh``). Content already
published to the registry, the Go CLI and the curl pull scripts all depend on
these exact mappings, so behaviour here must never diverge from them: the test
vectors in ``tests/test_sync_refs.py`` are copied from ``names_test.go``.

Registry layout under ``<registry>/<namespace>/``:

* container image  ``docker.io/library/nginx:1.27`` → ``docker.io/library/nginx:1.27``
* Ollama model     ``qwen3:0.6b`` → ``registry.ollama.ai/library/qwen3:0.6b``
* HF model         ``Qwen/Qwen3-0.6B`` → ``models/huggingface.co/qwen/qwen3-0.6b:<commit|branch>``
* Release file     ``https://github.com/o/r/releases/download/t/f`` → ``files/github.com/o/r:t__f``
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

OLLAMA_HOST = "registry.ollama.ai"
KINDS = ("image", "ollama", "hf", "file")

_REF_RE = re.compile(
    r"^[a-z0-9]+([.-][a-z0-9]+)*(:[0-9]{1,5})?(/[a-z0-9]+(([._]|__|-+)[a-z0-9]+)*)+"
    r"(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[a-f0-9]{64})$"
)
_SPACE = re.compile(r"\s+")
_HF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_HF_REV_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")
_FILE_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})"
    r"/releases/download/([A-Za-z0-9._+%-]{1,128})/([A-Za-z0-9._+%-]{1,200})$"
)
_TAG_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")

HF_ARTIFACT_TYPE = "application/vnd.sreyun.hf-model.v1"
FILE_ARTIFACT_TYPE = "application/vnd.sreyun.file.v1"
EMPTY_CONFIG = {
    "mediaType": "application/vnd.oci.empty.v1+json",
    "digest": "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
    "size": 2,
    "data": "e30=",
}
EMPTY_CONFIG_BYTES = b"{}"


def image(raw: str) -> str:
    """Normalise an image reference: docker.io / library/ / :latest completed."""
    img = _SPACE.sub("", raw or "")
    img = img.removeprefix("docker://")
    if img.startswith(("http://", "https://")):
        img = img.split("://", 1)[1]
    first, sep, _ = img.partition("/")
    if not sep or ("." not in first and ":" not in first and first != "localhost"):
        img = "docker.io/" + img
    first, _, rest = img.partition("/")
    if first in ("index.docker.io", "registry-1.docker.io"):
        first = "docker.io"
    elif first in ("ollama.com", "www.ollama.com"):
        first = OLLAMA_HOST
    if first in ("docker.io", OLLAMA_HOST) and "/" not in rest:
        rest = "library/" + rest
    img = f"{first}/{rest}"
    last = img[img.rfind("/") + 1 :]
    if ":" not in last and "@sha256:" not in img:
        img += ":latest"
    if not _REF_RE.match(img):
        raise ValueError(
            f"镜像名不合法：{raw!r}（格式：域名/路径:标签，例如 docker.io/vllm/vllm-openai:latest）"
        )
    return img


def split_ref(ref: str) -> tuple[str, str]:
    """``repo:tag`` / ``repo@sha256:…`` → (repo, tag-or-digest)."""
    if "@" in ref:
        repo, _, digest = ref.partition("@")
        return repo, digest
    i = ref.rfind(":")
    if i > ref.rfind("/"):
        return ref[:i], ref[i + 1 :]
    return ref, "latest"


def ollama(raw: str) -> tuple[str, str]:
    """``qwen3:0.6b`` → (``library/qwen3``, ``0.6b``)."""
    text = _SPACE.sub("", raw or "").removeprefix("https://").removeprefix("http://")
    try:
        ref = image(text)
        if not ref.startswith(OLLAMA_HOST + "/"):
            # No host given: an Ollama library model.
            ref = image(OLLAMA_HOST + "/" + ref.removeprefix("docker.io/"))
    except ValueError:
        raise ValueError(
            f"模型名不合法：{raw!r}（例如 qwen3:0.6b、huihui_ai/qwen3-abliterated:8b）"
        ) from None
    repo, tag = split_ref(ref.removeprefix(OLLAMA_HOST + "/"))
    if tag.startswith("sha256:") or repo.count("/") != 1:
        raise ValueError(f"模型名不合法：{raw!r}")
    return repo, tag


def hf(raw: str) -> tuple[str, str]:
    """HF model id, page URL, ``/tree/<rev>`` or ``@<rev>`` → (org/name, revision)."""
    s = _SPACE.sub("", raw or "").removeprefix("http://").removeprefix("https://")
    s = s.removeprefix("www.")
    for prefix in ("huggingface.co/", "hf.co/"):
        s = s.removeprefix(prefix)
    s = s.removesuffix("/")
    rev = "main"
    if "/tree/" in s:
        s, _, rev = s.partition("/tree/")
    if "@" in s:
        s, _, rev = s.partition("@")
    if not _HF_NAME_RE.match(s) or not _HF_REV_RE.match(rev) or ".." in s:
        raise ValueError(f"模型名不合法：{raw!r}（格式：组织/模型，例如 Qwen/Qwen3-0.6B）")
    return s, rev


def hf_repo(name: str) -> str:
    return "models/huggingface.co/" + name.lower()


def file(raw: str) -> tuple[str, str, str, str]:
    """GitHub Release asset URL → (url, repo, tag, filename)."""
    u = _SPACE.sub("", raw or "")
    if u.startswith("github.com/"):
        u = "https://" + u
    elif u.startswith("http://github.com/"):
        u = "https://" + u.removeprefix("http://")
    cut = min((i for i in (u.find("?"), u.find("#")) if i >= 0), default=-1)
    if cut >= 0:
        u = u[:cut]
    m = _FILE_URL_RE.match(u)
    if not m:
        raise ValueError(
            "只支持 GitHub Release 附件地址：https://github.com/<用户>/<仓库>/releases/download/<标签>/<文件名>"
        )
    repo = "files/github.com/" + f"{m[1]}/{m[2]}".lower()
    tag = _TAG_UNSAFE.sub("-", f"{m[3]}__{m[4]}")
    if tag[0] in ".-":
        tag = "_" + tag[1:]
    if len(tag) > 128:
        tag = tag[:110] + "-" + hashlib.sha256(u.encode()).hexdigest()[:16]
    return u, repo, tag, m[4]


def safe_rel_path(path: str) -> bool:
    return bool(_SAFE_PATH_RE.match(path)) and ".." not in path.split("/")


@dataclass(frozen=True)
class Target:
    """Where one requested artifact lives under ``<registry>/<namespace>/``."""

    kind: str
    ref: str  # normalised source reference (what the user meant)
    repo: str  # repository path relative to the namespace
    tag: str  # tag (or sha256 digest for pinned images)
    label: str  # docker-registry-mirrors issue label for this kind

    @property
    def path(self) -> str:
        sep = "@" if self.tag.startswith("sha256:") else ":"
        return f"{self.repo}{sep}{self.tag}"


def target(kind: str, raw: str) -> Target:
    """Normalise ``raw`` for ``kind`` and map it onto the registry layout."""
    if kind == "image":
        ref = image(raw)
        if ref.startswith(OLLAMA_HOST + "/"):
            kind = "ollama"
        else:
            repo, tag = split_ref(ref)
            return Target("image", ref, repo, tag, "sync image")
    if kind == "ollama":
        name, tag = ollama(raw)
        return Target(
            "ollama", f"{OLLAMA_HOST}/{name}:{tag}", f"{OLLAMA_HOST}/{name}", tag, "sync image"
        )
    if kind == "hf":
        name, rev = hf(raw)
        return Target("hf", f"{name}@{rev}", hf_repo(name), rev, "sync model")
    if kind == "file":
        url, repo, tag, _ = file(raw)
        return Target("file", url, repo, tag, "sync file")
    raise ValueError(f"未知的同步类型：{kind}")
