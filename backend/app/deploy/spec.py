"""Deployment options → validated config → Docker container spec (pure functions)."""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath

from pydantic import BaseModel, Field, field_validator, model_validator

from app.paths import parse_model_name

ENGINES = ("vllm", "ollama")
CONTAINER_PORT = 8000
CONTAINER_MODEL_DIR = "/models"
LABEL = "dlmodel.deployment"

_SERVED_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_IMAGE_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::\d{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?(?:@sha256:[a-f0-9]{64})?$"
)
_OPTION_RE = re.compile(r"^--[a-z0-9][a-z0-9-]{0,63}(?:=[^\s]{0,512})?$")
_GPU_IDS_RE = re.compile(r"^\d{1,2}(?:,\d{1,2}){0,15}$")
_SIZE_RE = re.compile(r"^(\d{1,4})([mg])$")
# Owned by dlmodel: overriding them would break routing, auth or the mount.
_RESERVED_OPTIONS = frozenset(
    {
        "--model",
        "--host",
        "--port",
        "--api-key",
        "--served-model-name",
        "--download-dir",
        "--uds",
        "--ssl-keyfile",
        "--ssl-certfile",
    }
)
DTYPES = ("auto", "half", "float16", "bfloat16", "float32")
QUANTIZATIONS = ("awq", "gptq", "fp8", "bitsandbytes", "gguf", "marlin", "compressed-tensors")


class DeploymentCreate(BaseModel):
    engine: str = Field(pattern="^(vllm|ollama)$")
    # vLLM: library id ``hf/Org/Repo``; Ollama: model tag as Ollama lists it.
    model: str = Field(min_length=1, max_length=256)
    name: str | None = Field(default=None, max_length=64)
    served_name: str | None = Field(default=None, max_length=128)
    port: int | None = Field(default=None, ge=1024, le=65535)
    gpus: str = Field(default="all", max_length=64)
    tensor_parallel_size: int | None = Field(default=None, ge=1, le=16)
    gpu_memory_utilization: float = Field(default=0.9, ge=0.1, le=0.99)
    max_model_len: int | None = Field(default=None, ge=128, le=4_194_304)
    dtype: str = Field(default="auto")
    quantization: str | None = None
    trust_remote_code: bool = False
    extra_args: str = Field(default="", max_length=2000)
    image: str | None = Field(default=None, max_length=256)
    shm_size: str = Field(default="8g", max_length=8)
    keep_alive: bool = True  # Ollama: keep loaded, reload after Ollama restarts

    @field_validator("model", "name", "served_name", "image", "extra_args", "gpus", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("dtype")
    @classmethod
    def _dtype(cls, value: str) -> str:
        if value not in DTYPES:
            raise ValueError(f"dtype 仅支持 {', '.join(DTYPES)}")
        return value

    @field_validator("quantization", mode="before")
    @classmethod
    def _quant(cls, value):
        if value in (None, "", "none"):
            return None
        if value not in QUANTIZATIONS:
            raise ValueError(f"量化方式仅支持 {', '.join(QUANTIZATIONS)}")
        return value

    @field_validator("served_name")
    @classmethod
    def _served(cls, value):
        if value and not _SERVED_NAME_RE.match(value):
            raise ValueError("服务名只能包含字母、数字及 . _ : / -")
        return value or None

    @field_validator("image")
    @classmethod
    def _image(cls, value):
        if value and not _IMAGE_RE.match(value):
            raise ValueError("镜像地址格式无效")
        return value or None

    @field_validator("gpus")
    @classmethod
    def _gpus(cls, value: str) -> str:
        parse_gpus(value)
        return value or "all"

    @field_validator("shm_size")
    @classmethod
    def _shm(cls, value: str) -> str:
        shm_bytes(value)
        return value

    @field_validator("extra_args")
    @classmethod
    def _extra(cls, value: str) -> str:
        parse_extra_args(value)
        return value

    @model_validator(mode="after")
    def _engine_rules(self):
        if self.engine == "vllm":
            # Canonical id: every spelling of a repo (Org/Repo, hf/Org//Repo …)
            # maps to the same stored value, so lookups like the library's
            # "is it deployed?" guard cannot be sidestepped.
            org, repo = parse_model_name(self.model.removeprefix("hf/"))
            self.model = f"hf/{org}/{repo}"
        return self


def parse_gpus(value: str | None) -> dict | None:
    """``all`` / ``none`` / ``2`` (count) / ``0,1`` (device ids) → DeviceRequest."""
    raw = (value or "all").strip().lower()
    base = {"Driver": "nvidia", "Capabilities": [["gpu"]]}
    if raw == "all":
        return {**base, "Count": -1}
    if raw in ("none", "cpu", "0 gpus"):
        return None
    if raw.startswith("count:"):
        raw = raw.removeprefix("count:")
        if raw.isdigit() and 1 <= int(raw) <= 16:
            return {**base, "Count": int(raw)}
        raise ValueError("GPU 数量需在 1–16 之间")
    if _GPU_IDS_RE.match(raw):
        ids = raw.split(",")
        if len(set(ids)) != len(ids):
            raise ValueError("GPU 编号重复")
        return {**base, "DeviceIDs": ids}
    raise ValueError("GPU 写法：all（全部）、0,1（指定编号）、count:2（数量）或 none")


def gpu_count(value: str | None) -> int | None:
    request = parse_gpus(value)
    if request is None:
        return 0
    if "DeviceIDs" in request:
        return len(request["DeviceIDs"])
    return request["Count"] if request["Count"] > 0 else None


def shm_bytes(value: str) -> int:
    match = _SIZE_RE.match((value or "").strip().lower())
    if not match:
        raise ValueError("共享内存写法如 8g、512m")
    amount = int(match[1]) * (1024**3 if match[2] == "g" else 1024**2)
    if not 64 * 1024**2 <= amount <= 256 * 1024**3:
        raise ValueError("共享内存需在 64m–256g 之间")
    return amount


def parse_extra_args(text: str) -> list[str]:
    """Extra vLLM flags: ``--flag``, ``--flag=value`` or ``--flag value`` only.

    Arguments go straight to the vLLM entrypoint (no shell), but dlmodel-owned
    flags are refused so a typo cannot break the endpoint or drop the API key.
    """
    if not text:
        return []
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f"附加参数无法解析：{exc}") from None
    expecting_value = False
    for token in tokens:
        if token.startswith("--"):
            if not _OPTION_RE.match(token):
                raise ValueError(f"附加参数格式无效：{token}")
            flag = token.split("=", 1)[0]
            # argparse also accepts unambiguous abbreviations (--api-ke, --por),
            # so any prefix of a reserved flag is refused too.
            if any(reserved.startswith(flag) for reserved in _RESERVED_OPTIONS):
                raise ValueError(f"{flag} 由部署自动设置，不能在附加参数中覆盖")
            expecting_value = "=" not in token
            continue
        if not expecting_value or token.startswith("-") or len(token) > 512 or "\n" in token:
            raise ValueError(f"附加参数需写成 --参数 值：{token}")
        expecting_value = False
    return tokens


def model_dir_parts(model_id: str) -> tuple[str, str]:
    """``hf/Org/Repo`` → (``Org``, ``Repo``) after the library's own checks."""
    return parse_model_name(model_id.removeprefix("hf/"))


def default_served_name(engine: str, model: str) -> str:
    if engine == "vllm":
        org, repo = model_dir_parts(model)
        return f"{org}/{repo}"
    return model


def container_name(deployment_id: str, served_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", served_name.lower()).strip("-")[:40] or "model"
    return f"dlmodel-{slug}-{deployment_id[:8]}"


# ``vllm serve <model>``: set explicitly (older images default to the legacy
# api_server module, newer ones deprecate ``--model``); the model is positional.
VLLM_ENTRYPOINT = ["vllm", "serve"]


def vllm_args(config: dict, served_name: str, model_path: str) -> list[str]:
    args = [
        model_path,
        "--served-model-name",
        served_name,
        "--host",
        "0.0.0.0",
        "--port",
        str(CONTAINER_PORT),
        "--gpu-memory-utilization",
        str(config.get("gpu_memory_utilization", 0.9)),
    ]
    tp = config.get("tensor_parallel_size") or gpu_count(config.get("gpus"))
    if tp and tp > 1:
        args += ["--tensor-parallel-size", str(tp)]
    if config.get("max_model_len"):
        args += ["--max-model-len", str(config["max_model_len"])]
    if config.get("dtype", "auto") != "auto":
        args += ["--dtype", config["dtype"]]
    if config.get("quantization"):
        args += ["--quantization", config["quantization"]]
    if config.get("trust_remote_code"):
        args.append("--trust-remote-code")
    args += parse_extra_args(config.get("extra_args") or "")
    return args


def build_vllm_container(
    *,
    deployment: dict,
    image: str,
    host_model_dir: str,
    bind_ip: str,
    network: str | None,
    host_auth_dir: str | None = None,
) -> dict:
    """Docker ``POST /containers/create`` body for one vLLM deployment.

    Only this model's directory is mounted, read-only. The API key travels in
    ``VLLM_API_KEY`` (vLLM enforces it on every ``/v1`` route), and the hub is
    forced offline so the container never reaches out for weights.
    """
    config = deployment["config"]
    org, repo = model_dir_parts(deployment["model"])
    model_path = f"{CONTAINER_MODEL_DIR}/{org}/{repo}"
    env = [
        "HF_HUB_OFFLINE=1",
        "TRANSFORMERS_OFFLINE=1",
        "VLLM_NO_USAGE_STATS=1",
        "DO_NOT_TRACK=1",
    ]
    cmd = vllm_args(config, deployment["served_name"], model_path)
    binds = [f"{host_model_dir}:{model_path}:ro"]
    if deployment.get("api_key"):
        env.append(f"VLLM_API_KEY={deployment['api_key']}")
        if host_auth_dir:
            # vLLM's key only guards /v1/*: the injected middleware guards the rest.
            from app.deploy import vllm_auth

            binds.append(f"{host_auth_dir}:{vllm_auth.CONTAINER_DIR}:ro")
            env.append(f"PYTHONPATH={vllm_auth.CONTAINER_DIR}")
            cmd += ["--middleware", vllm_auth.MIDDLEWARE]
    host_config: dict = {
        "Binds": binds,
        "PortBindings": {
            f"{CONTAINER_PORT}/tcp": [{"HostIp": bind_ip, "HostPort": str(deployment["port"])}]
        },
        "ShmSize": shm_bytes(config.get("shm_size", "8g")),
        # "no" until the model is healthy: a crash must surface as a failure, not
        # a restart loop Docker reports as Running. The manager switches it to
        # unless-stopped once /health answers.
        "RestartPolicy": {"Name": "no"},
        "LogConfig": {"Type": "json-file", "Config": {"max-size": "20m", "max-file": "3"}},
        "SecurityOpt": ["no-new-privileges:true"],
    }
    gpu = parse_gpus(config.get("gpus"))
    if gpu is not None:
        host_config["DeviceRequests"] = [gpu]
    spec: dict = {
        "Image": image,
        "Entrypoint": VLLM_ENTRYPOINT,
        "Cmd": cmd,
        "Env": env,
        "Labels": {LABEL: deployment["id"], "dlmodel.managed": "true"},
        "ExposedPorts": {f"{CONTAINER_PORT}/tcp": {}},
        "HostConfig": host_config,
    }
    if network:
        spec["NetworkingConfig"] = {"EndpointsConfig": {network: {}}}
    return spec


def host_model_dir(host_model_root: str, model_id: str) -> str:
    """Path on the Docker host (always POSIX: the daemon runs on Linux)."""
    org, repo = model_dir_parts(model_id)
    return str(PurePosixPath(host_model_root) / "hf" / org / repo)
