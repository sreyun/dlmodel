"""Reset the demo to a known, lively state: tasks, library and deployments."""

# ruff: noqa: E501 (demo data: mock log lines and messages read better unwrapped)

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

from app import db
from app.config import get_settings
from app.demo.catalog import SUPPORT_FILES, hf_model, ollama_size
from app.demo.simulate import materialize
from app.deploy import store
from app.paths import hf_model_dir

LIBRARY = [
    "Qwen/Qwen3-8B",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
    "Qwen/Qwen3-0.6B",
    "BAAI/bge-m3",
    "mistralai/Mistral-7B-Instruct-v0.3",
    "THUDM/glm-4-9b-chat",
]

# (name, source, target, status, progress fraction, hours ago, message)
TASKS = [
    ("deepseek-ai/DeepSeek-V3.2", "auto", "vllm", "running", 0.38, 0.6, "下载中"),
    ("Qwen/Qwen3-32B", "auto", "vllm", "queued", 0.0, 0.5, "排队中，等待空闲下载线程"),
    (
        "google/gemma-3-12b-it",
        "huggingface",
        "vllm",
        "paused",
        0.46,
        2.0,
        "已暂停，可随时继续（保留断点）",
    ),
    (
        "meta-llama/Llama-3.3-70B-Instruct",
        "auto",
        "vllm",
        "failed",
        0.0,
        3.5,
        "Hugging Face：401 未授权（gated 模型需先在官网接受协议，并在设置页配置 HF_TOKEN）；"
        "ModelScope：未找到模型",
    ),
    (
        "Qwen/Qwen2.5-Coder-7B-Instruct",
        "modelscope",
        "vllm",
        "cancelled",
        0.12,
        5.0,
        "任务已取消。",
    ),
    (
        "Qwen/Qwen3-8B",
        "auto",
        "vllm",
        "completed",
        1.0,
        26.0,
        "下载完成（来源：国内镜像（SWR），已逐文件 SHA-256 校验）",
    ),
    (
        "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
        "modelscope",
        "vllm",
        "completed",
        1.0,
        30.0,
        "下载完成（来源：ModelScope，已逐文件 SHA-256 校验）",
    ),
    (
        "Qwen/Qwen3-0.6B",
        "auto",
        "vllm",
        "completed",
        1.0,
        31.0,
        "下载完成（来源：国内镜像（SWR），已逐文件 SHA-256 校验）",
    ),
    (
        "BAAI/bge-m3",
        "huggingface",
        "vllm",
        "completed",
        1.0,
        40.0,
        "下载完成（来源：Hugging Face 镜像，已逐文件 SHA-256 校验）",
    ),
    (
        "mistralai/Mistral-7B-Instruct-v0.3",
        "auto",
        "vllm",
        "completed",
        1.0,
        52.0,
        "下载完成（来源：ModelScope，已逐文件 SHA-256 校验）",
    ),
    (
        "THUDM/glm-4-9b-chat",
        "modelscope",
        "vllm",
        "completed",
        1.0,
        60.0,
        "下载完成（来源：ModelScope，已逐文件 SHA-256 校验）",
    ),
    ("qwen3:8b", "ollama", "ollama", "completed", 1.0, 20.0, "下载完成（来源：国内镜像（SWR））"),
    (
        "deepseek-r1:7b",
        "ollama",
        "ollama",
        "completed",
        1.0,
        44.0,
        "下载完成（来源：国内镜像（SWR））",
    ),
]

DEPLOYMENTS = [
    {
        "name": "Qwen3-8B 对话服务",
        "engine": "vllm",
        "model": "hf/Qwen/Qwen3-8B",
        "served_name": "Qwen/Qwen3-8B",
        "port": 8001,
        "status": "running",
        "message": "已就绪（加载用时 52 秒）",
        "config": {"gpus": "0", "gpu_memory_utilization": 0.9, "max_model_len": 32768},
        "hours": 2.0,
    },
    {
        "name": "R1 推理服务",
        "engine": "vllm",
        "model": "hf/deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
        "served_name": "deepseek-r1-7b",
        "port": 8002,
        "status": "running",
        "message": "已就绪（加载用时 47 秒）",
        "config": {"gpus": "1", "gpu_memory_utilization": 0.9, "max_model_len": 65536},
        "hours": 4.0,
    },
    {
        "name": "qwen3:8b",
        "engine": "ollama",
        "model": "qwen3:8b",
        "served_name": "qwen3:8b",
        "port": 11434,
        "status": "running",
        "message": "已就绪（加载用时 6 秒，常驻显存）",
        "config": {"keep_alive": True},
        "hours": 6.0,
    },
    {
        "name": "GLM-4 9B",
        "engine": "vllm",
        "model": "hf/THUDM/glm-4-9b-chat",
        "served_name": "THUDM/glm-4-9b-chat",
        "port": 8003,
        "status": "failed",
        "message": "该模型需要执行仓库自带代码：在高级选项中勾选「信任远程代码」"
        "（ValueError: Loading THUDM/glm-4-9b-chat requires you to execute the configuration file "
        "in that repo on your local machine… set trust_remote_code=True）",
        "config": {"gpus": "2", "gpu_memory_utilization": 0.9},
        "hours": 8.0,
    },
    {
        "name": "Mistral 7B（备用）",
        "engine": "vllm",
        "model": "hf/mistralai/Mistral-7B-Instruct-v0.3",
        "served_name": "mistralai/Mistral-7B-Instruct-v0.3",
        "port": 8004,
        "status": "stopped",
        "message": "已停止",
        "config": {"gpus": "3", "gpu_memory_utilization": 0.85},
        "hours": 50.0,
    },
]


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _task_total(name: str, target: str) -> int:
    if target == "ollama":
        return ollama_size(name)
    model = hf_model(name)
    return model.size + sum(SUPPORT_FILES.values())


async def reset_demo() -> None:
    """Wipe tasks / deployments / settings and the model directory, then seed."""
    from app.deploy.manager import new_api_key

    model_root = Path(get_settings().model_root)

    def _wipe_and_write() -> None:
        for sub in ("hf", "ollama", ".dlmodel"):
            shutil.rmtree(model_root / sub, ignore_errors=True)
        for name in LIBRARY:
            materialize(hf_model_dir(str(model_root), name), hf_model(name))

    await asyncio.to_thread(_wipe_and_write)
    async with aiosqlite.connect(db._DB_PATH) as conn:
        for table in ("tasks", "deployments", "settings"):
            await conn.execute(f"DELETE FROM {table}")
        for name, source, target, status, fraction, hours, message in TASKS:
            total = _task_total(name, target)
            dest = "" if target == "ollama" else str(hf_model_dir(str(model_root), name))
            await conn.execute(
                """
                INSERT INTO tasks (id, name, source, target, revision, status, progress_bytes,
                    total_bytes, speed_bps, message, dest_path, created_at, updated_at)
                VALUES (lower(hex(randomblob(16))), ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    name,
                    source,
                    target,
                    status,
                    int(total * fraction),
                    total if fraction or status != "failed" else None,
                    message,
                    dest,
                    _iso(hours),
                    _iso(max(0.0, hours - 0.4) if status == "completed" else hours),
                ),
            )
        await conn.commit()
    for dep in DEPLOYMENTS:
        dep_id = await store.insert(
            {
                **{k: v for k, v in dep.items() if k != "hours"},
                "api_key": new_api_key() if dep["engine"] == "vllm" else "",
                "container_id": f"demo-{dep['port']}" if dep["engine"] == "vllm" else "",
            }
        )
        async with aiosqlite.connect(db._DB_PATH) as conn:
            await conn.execute(
                "UPDATE deployments SET created_at = ?, updated_at = ? WHERE id = ?",
                (_iso(dep["hours"]), _iso(max(0.0, dep["hours"] - 0.1)), dep_id),
            )
            await conn.commit()
