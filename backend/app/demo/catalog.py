"""Mock model catalog: realistic names, sizes and file layouts for the demo."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

GB = 1024**3
MB = 1024**2


@dataclass(frozen=True)
class DemoModel:
    name: str
    size: int  # bytes of weights
    shards: int
    params: str
    kind: str = "chat"  # chat | reasoning | embedding | code


HF_MODELS: dict[str, DemoModel] = {
    m.name.lower(): m
    for m in (
        DemoModel("Qwen/Qwen3-0.6B", int(1.4 * GB), 1, "0.6B"),
        DemoModel("Qwen/Qwen3-8B", int(15.3 * GB), 5, "8B"),
        DemoModel("Qwen/Qwen3-32B", int(61.0 * GB), 17, "32B"),
        DemoModel("Qwen/Qwen2.5-Coder-7B-Instruct", int(14.2 * GB), 4, "7B", "code"),
        DemoModel("deepseek-ai/DeepSeek-R1-Distill-Qwen-7B", int(14.2 * GB), 2, "7B", "reasoning"),
        DemoModel("deepseek-ai/DeepSeek-V3.2", int(642.0 * GB), 163, "671B", "reasoning"),
        DemoModel("meta-llama/Llama-3.1-8B-Instruct", int(14.9 * GB), 4, "8B"),
        DemoModel("mistralai/Mistral-7B-Instruct-v0.3", int(13.5 * GB), 3, "7B"),
        DemoModel("THUDM/glm-4-9b-chat", int(17.5 * GB), 10, "9B"),
        DemoModel("BAAI/bge-m3", int(2.2 * GB), 1, "568M", "embedding"),
        DemoModel("google/gemma-3-12b-it", int(23.4 * GB), 5, "12B"),
    )
}

OLLAMA_MODELS: dict[str, int] = {
    "qwen3:8b": int(5.2 * GB),
    "qwen3:0.6b": int(523 * MB),
    "llama3.2:3b": int(2.0 * GB),
    "deepseek-r1:7b": int(4.7 * GB),
    "nomic-embed-text:latest": int(274 * MB),
    "gemma3:4b": int(3.3 * GB),
}

# Names that demonstrate the failure path (gated repo / not found).
GATED = {"meta-llama/llama-3.3-70b-instruct", "meta-llama/llama-4-scout-17b-16e-instruct"}


def _stable_fraction(name: str) -> float:
    digest = hashlib.sha256(name.lower().encode()).digest()
    return int.from_bytes(digest[:4], "big") / 0xFFFFFFFF


def hf_model(name: str) -> DemoModel:
    """Known catalog entry, or a deterministic plausible one for any other name."""
    hit = HF_MODELS.get(name.lower())
    if hit:
        return hit
    size = int((1.0 + _stable_fraction(name) * 20.0) * GB)
    return DemoModel(name, size, max(1, size // (4 * GB)), "?")


def ollama_size(name: str) -> int:
    key = name if ":" in name else f"{name}:latest"
    return OLLAMA_MODELS.get(key, int((0.4 + _stable_fraction(name) * 6.0) * GB))


def shard_names(model: DemoModel) -> list[str]:
    if model.shards == 1:
        return ["model.safetensors"]
    return [f"model-{i:05d}-of-{model.shards:05d}.safetensors" for i in range(1, model.shards + 1)]


SUPPORT_FILES = {
    "config.json": 1_210,
    "generation_config.json": 239,
    "tokenizer.json": 11_422_654,
    "tokenizer_config.json": 9_732,
    "vocab.json": 2_776_833,
    "merges.txt": 1_671_853,
    "README.md": 13_965,
    "LICENSE": 11_343,
}
