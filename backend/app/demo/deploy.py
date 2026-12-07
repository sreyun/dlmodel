"""Simulated deployments: the real state machine, without Docker, GPUs or Ollama."""

# ruff: noqa: E501 (demo data: mock log lines and messages read better unwrapped)

from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta

from app.config import get_settings
from app.deploy import store
from app.deploy.manager import DeploymentManager
from app.deploy.spec import DeploymentCreate, model_dir_parts

_PULL_SEC = 8.0
_LOAD_SEC = 9.0
_TICK = 1.0


def demo_ollama_models() -> list[dict]:
    """Seeded Ollama models plus any the visitor pulled during this demo run."""
    from app.demo.catalog import OLLAMA_MODELS

    now = datetime.now().astimezone()
    return [
        {
            "name": name,
            "model": name,
            "size": size,
            "modified_at": (now - timedelta(days=i + 1)).isoformat(),
            "details": {"format": "gguf", "quantization_level": "Q4_K_M"},
        }
        for i, (name, size) in enumerate(OLLAMA_MODELS.items())
    ]


class DemoDeploymentManager(DeploymentManager):
    def __init__(self) -> None:
        super().__init__()
        self._pulled_images: set[str] = set()

    async def capabilities(self) -> dict:
        settings = get_settings()
        return {
            "docker": True,
            "docker_detail": "",
            "gpu_runtime": True,
            "vllm_image": settings.vllm_image,
            "public_host": settings.deploy_public_host or "",
            "ollama_port": settings.ollama_port,
            "host_model_root": "/srv/dlmodel/data/models",
            "demo": True,
        }

    async def create(self, body: DeploymentCreate, *, queue, settings: dict) -> dict:
        from pathlib import Path

        if body.engine == "vllm":
            org, repo = model_dir_parts(body.model)
            local = Path(get_settings().model_root) / "hf" / org / repo
            if not (local / "config.json").is_file():
                raise ValueError("模型目录不完整（缺少 config.json），请先在模型库确认下载完成")
            if queue is not None and queue.is_dest_busy(str(local)):
                raise ValueError("该模型仍在下载中，完成后再部署")
        else:
            names = {m["name"] for m in await self.ollama_models()}
            if body.model not in names:
                raise ValueError("Ollama 中没有该模型，请先在「下载」页拉取")
        async with self._create_lock:
            dep = await self._insert_new(body)
        self._spawn(dep["id"], settings)
        return dep

    async def ollama_models(self) -> list[dict]:
        from app.db import list_tasks_by_status

        models = demo_ollama_models()
        known = {m["name"] for m in models}
        for task in await list_tasks_by_status("completed"):
            if task["target"] == "ollama":
                name = task["name"] if ":" in task["name"] else f"{task['name']}:latest"
                if name not in known:
                    known.add(name)
                    models.append({"name": name, "model": name, "size": task["total_bytes"]})
        return models

    # ---- lifecycle (simulated) ----------------------------------------------

    async def _launch_vllm(self, dep: dict, settings: dict, *, resume: bool = False) -> None:
        dep_id = dep["id"]
        image = dep["config"].get("image") or get_settings().vllm_image
        if image not in self._pulled_images:
            await store.update(dep_id, status="pulling", message=f"正在拉取镜像 {image}…")
            total = 8.6 * 1024**3
            steps = int(_PULL_SEC / _TICK)
            for step in range(1, steps + 1):
                await asyncio.sleep(_TICK)
                done = total * step / steps
                await store.update(
                    dep_id,
                    message=f"正在拉取镜像 {int(step * 100 / steps)}%"
                    f"（{done / 1024**3:.1f} GB / {total / 1024**3:.1f} GB）",
                )
            self._pulled_images.add(image)
        await store.update(
            dep_id,
            status="starting",
            container_id=f"demo-{dep_id[:12]}",
            message="容器已创建，正在加载模型…",
        )
        started = time.monotonic()
        for _ in range(int(_LOAD_SEC / _TICK)):
            await asyncio.sleep(_TICK)
            await store.update(
                dep_id, message=f"正在加载模型…已用时 {int(time.monotonic() - started)} 秒"
            )
        if "glm" in dep["model"].lower() and not dep["config"].get("trust_remote_code"):
            # Shows the failure path: the real hint table turns this into advice.
            raise RuntimeError(
                "ValueError: Loading THUDM/glm-4-9b-chat requires you to execute the "
                "configuration file in that repo… set trust_remote_code=True"
            )
        elapsed = int(time.monotonic() - started) + random.randint(30, 50)
        await store.update(dep_id, status="running", message=f"已就绪（加载用时 {elapsed} 秒）")

    async def _launch_ollama(self, dep: dict, settings: dict) -> None:
        await store.update(dep["id"], status="starting", message="正在把模型加载到 Ollama…")
        await asyncio.sleep(2.5)
        keep = dep["config"].get("keep_alive", True)
        note = "常驻显存" if keep else "空闲 30 分钟后释放"
        await store.update(dep["id"], status="running", message=f"已就绪（加载用时 3 秒，{note}）")

    async def _halt_container(self, dep_id: str) -> None:
        return None

    async def stop_deployment(self, dep_id: str, settings: dict) -> None:
        await self._require(dep_id)
        await self._cancel_job(dep_id)
        async with self._lock(dep_id):
            await self._require(dep_id)
            await asyncio.sleep(0.6)
            await store.update(dep_id, status="stopped", message="已停止")

    async def delete_deployment(self, dep_id: str, settings: dict) -> None:
        await self._require(dep_id)
        await self._cancel_job(dep_id)
        async with self._lock(dep_id):
            await self._require(dep_id)
            await store.delete(dep_id)
        self._locks.pop(dep_id, None)

    async def reconcile(self, settings: dict) -> None:
        return None  # nothing real to drift

    # ---- delivery helpers -------------------------------------------------------

    async def logs(self, dep_id: str, tail: int = 200) -> str:
        dep = await self._require(dep_id)
        if dep["engine"] != "vllm":
            return "Ollama 部署共用 Ollama 服务，请查看 Ollama 服务日志（docker compose logs ollama）。"
        cfg = dep["config"]
        gpu = cfg.get("gpus", "all")
        now = datetime.now()
        stamp = lambda s: (now - timedelta(seconds=s)).strftime("%m-%d %H:%M:%S")  # noqa: E731
        lines = [
            f"INFO {stamp(300)} [api_server.py:1885] vLLM API server version 0.11.2",
            f"INFO {stamp(299)} [api_server.py:1886] args: model='/models/{dep['model'][3:]}', "
            f"served_model_name=['{dep['served_name']}'], gpu_memory_utilization="
            f"{cfg.get('gpu_memory_utilization', 0.9)}, max_model_len={cfg.get('max_model_len') or 'auto'}",
            f"INFO {stamp(297)} [cuda.py:398] Using Flash Attention backend on GPU {gpu} (NVIDIA L40S, 48 GB)",
            f"INFO {stamp(281)} [model_runner.py:1110] Loading model weights took 15.27 GiB",
            f"INFO {stamp(270)} [gpu_executor.py:122] # GPU blocks: 18624, # CPU blocks: 2048",
            f"INFO {stamp(268)} [gpu_model_runner.py:2341] Graph capturing finished in 9 secs",
            f"INFO {stamp(260)} [launcher.py:28] Available routes are: /health, /v1/models, "
            "/v1/chat/completions, /v1/completions, /v1/embeddings, /metrics …",
            f"INFO {stamp(259)} Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)",
        ]
        for i in range(12):
            secs = 240 - i * 18
            lines.append(
                f"INFO {stamp(secs)} [loggers.py:123] Engine 000: Avg prompt throughput: "
                f"{random.randint(80, 900)}.{random.randint(0, 9)} tokens/s, Avg generation throughput: "
                f"{random.randint(40, 160)}.{random.randint(0, 9)} tokens/s, Running: {random.randint(0, 6)} reqs, "
                f"GPU KV cache usage: {random.uniform(2, 38):.1f}%"
            )
            lines.append(
                f"INFO {stamp(secs - 1)}:     10.0.0.{random.randint(20, 90)}:{random.randint(40000, 60000)} - "
                '"POST /v1/chat/completions HTTP/1.1" 200 OK'
            )
        return "\n".join(lines[-tail:])

    async def chat(self, dep_id: str, settings: dict, body: dict) -> dict:
        dep = await self._require(dep_id)
        if dep["status"] not in ("running", "unhealthy"):
            raise ValueError("部署尚未就绪，等待状态变为「运行中」后再测试")
        prompt = next(
            (m["content"] for m in reversed(body["messages"]) if m.get("role") == "user"), ""
        )
        reply = _canned_reply(dep, prompt)
        max_tokens = int(body.get("max_tokens") or 256)
        completion = min(max_tokens, max(12, int(len(reply) / 1.6)))
        if completion < int(len(reply) / 1.6):
            reply = reply[: int(completion * 1.6)]
            finish = "length"
        else:
            finish = "stop"
        tps = random.uniform(55, 95)
        latency = min(3.0, 0.35 + completion / tps)
        await asyncio.sleep(latency)
        prompt_tokens = max(8, int(len(prompt) / 1.5) + 18)
        return {
            "content": reply,
            "finish_reason": finish,
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion,
                "total_tokens": prompt_tokens + completion,
            },
            "latency_ms": round(latency * 1000),
            "tokens_per_sec": round(completion / latency, 1),
        }


def _canned_reply(dep: dict, prompt: str) -> str:
    model = dep["served_name"]
    text = prompt.strip()
    lower = text.lower()
    if any(k in lower for k in ("代码", "python", "函数", "code")):
        return (
            "下面是一个示例：\n\n```python\ndef fibonacci(n: int) -> list[int]:\n"
            "    seq = [0, 1]\n    while len(seq) < n:\n        seq.append(seq[-1] + seq[-2])\n"
            "    return seq[:n]\n\nprint(fibonacci(10))\n```\n\n"
            "（演示环境的模拟回复：真实部署会返回模型的实际输出。）"
        )
    if "r1" in model.lower() or "deepseek" in model.lower():
        return (
            "<think>\n用户想了解我。我应当简要说明身份和擅长的领域。\n</think>\n\n"
            f"我是 {model}，一个擅长数学推理、代码分析和多步骤思考的推理模型，"
            "当前通过 vLLM 部署在本地 GPU 上，以 OpenAI 兼容接口提供服务。"
            "（演示环境的模拟回复）"
        )
    if not text or any(k in text for k in ("介绍", "你是谁", "自己")):
        return (
            f"你好！我是 {model}，正通过 dlmodel 部署在本地 GPU 上，以 OpenAI 兼容接口对外服务。"
            "我可以回答问题、写作、翻译和编写代码。（演示环境的模拟回复）"
        )
    return (
        f"关于「{text[:40]}」：这是演示环境返回的模拟回复。"
        "在真实部署中，这里是模型的实际输出；接口、鉴权、耗时与 token 统计的展示方式与生产环境一致。"
    )
