"""Simulated download runner and placeholder model files for demo mode."""

# ruff: noqa: E501 (demo data: mock log lines and messages read better unwrapped)

from __future__ import annotations

import asyncio
import json
import os
import random
from pathlib import Path

from app.demo.catalog import (
    GATED,
    HF_MODELS,
    MB,
    OLLAMA_MODELS,
    SUPPORT_FILES,
    DemoModel,
    hf_model,
    ollama_size,
    shard_names,
)
from app.downloaders.base import DownloadCancelled
from app.downloaders.progress import format_bytes

_TICK_SEC = 0.5
# Fast enough that a visitor sees a model finish, believable for a domestic CDN
# with aria2 multi-connection downloads.
_MIN_SPEED = 40 * MB
_MAX_SPEED = 220 * MB
_TARGET_SECONDS = 75.0


def _placeholder(path: Path, size: int) -> None:
    """A file that *reports* ``size`` bytes. Sparse on POSIX, so it costs no disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        if os.name == "posix":
            handle.truncate(size)
        else:  # tests on Windows: NTFS would reserve the space, keep it tiny
            handle.write(b"\0" * min(size, 1024))


def materialize(dest: Path, model: DemoModel) -> None:
    """Write a model directory that looks like a real HF snapshot."""
    dest.mkdir(parents=True, exist_ok=True)
    config = {
        "_name_or_path": model.name,
        "architectures": [
            "Qwen3ForCausalLM" if "qwen" in model.name.lower() else "LlamaForCausalLM"
        ],
        "torch_dtype": "bfloat16",
        "dlmodel_demo": "placeholder weights (demo mode)",
    }
    (dest / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    for name, size in SUPPORT_FILES.items():
        if name != "config.json":
            _placeholder(dest / name, size)
    shards = shard_names(model)
    per_shard = model.size // len(shards)
    for index, shard in enumerate(shards):
        size = per_shard if index < len(shards) - 1 else model.size - per_shard * (len(shards) - 1)
        _placeholder(dest / shard, size)


def _plan(task: dict) -> tuple[int, list[tuple[str, int]], str]:
    """(total bytes, [(file, size)], where it comes from) for a task."""
    name = task["name"].strip()
    if task.get("target") == "ollama":
        total = ollama_size(name)
        key = name if ":" in name else f"{name}:latest"
        via = "国内镜像（SWR）" if key in OLLAMA_MODELS else "Ollama 官方库"
        digest = f"{abs(hash(name)) & 0xFFFFFFFFFFFF:012x}"
        return total, [(f"sha256-{digest}（模型层）", total)], via
    model = hf_model(name)
    files = [(n, s) for n, s in SUPPORT_FILES.items()]
    shards = shard_names(model)
    per = model.size // len(shards)
    files += [(shard, per) for shard in shards]
    total = sum(size for _, size in files)
    source = task.get("source", "auto")
    if source == "modelscope":
        via = "ModelScope"
    elif source == "huggingface":
        via = "Hugging Face 镜像（hf-mirror.com）"
    else:
        via = "国内镜像（SWR）" if model.name.lower() in HF_MODELS else "ModelScope"
    return total, files, via


async def run_download(task, on_progress, on_log, cancelled) -> None:
    """Stand-in for DownloadQueue._run_download (same signature)."""
    name = task["name"].strip()
    if name.lower() in GATED or "notfound" in name.lower():
        await on_log("正在解析下载源…")
        await asyncio.sleep(1.5)
        raise RuntimeError(
            "Hugging Face：401 未授权（gated 模型需先在官网接受协议，并在设置页配置 HF_TOKEN）；"
            "ModelScope：未找到模型"
        )
    total, files, via = _plan(task)
    speed = min(_MAX_SPEED, max(_MIN_SPEED, total / _TARGET_SECONDS))
    done = min(max(0, int(task.get("progress_bytes") or 0)), total)
    resumed = done > 0
    await on_log(
        f"{'断点续传：' if resumed else ''}使用{via}：{len(files)} 个文件，共 {format_bytes(total)}"
    )
    await on_progress(done, total, None)

    boundaries: list[tuple[int, str]] = []
    acc = 0
    for file_name, size in files:
        acc += size
        boundaries.append((acc, file_name))
    announced = sum(1 for end, _ in boundaries if end <= done)
    last_logged = -1

    while done < total:
        if cancelled.is_set():
            raise DownloadCancelled()
        await asyncio.sleep(_TICK_SEC)
        rate = speed * random.uniform(0.82, 1.12)
        done = min(total, done + int(rate * _TICK_SEC))
        while announced < len(boundaries) and boundaries[announced][0] <= done + 1:
            announced += 1
        if announced < len(boundaries) and announced != last_logged:
            last_logged = announced  # one log line (= one DB write) per file
            current = boundaries[announced][1]
            await on_log(f"({announced + 1}/{len(files)}) 正在下载 {current}")
        await on_progress(done, total, rate)  # raises on pause / cancel

    if task.get("target") != "ollama" and task.get("dest_path"):
        await asyncio.to_thread(materialize, Path(task["dest_path"]), hf_model(name))
    await on_log(f"下载完成（来源：{via}，已逐文件 SHA-256 校验）")
