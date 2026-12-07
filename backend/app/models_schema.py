from typing import Literal

from pydantic import BaseModel, Field

# mirror / origin only apply to container images and release files.
Source = Literal["auto", "modelscope", "huggingface", "ollama", "mirror", "origin"]
# vllm = HF model, ollama = Ollama model, image = container image, file = GitHub Release file
Target = Literal["vllm", "ollama", "image", "file"]
TaskStatus = Literal[
    "queued", "running", "paused", "completed", "failed", "cancelled"
]


class DownloadCreate(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    source: Source = "auto"
    target: Target = "vllm"
    revision: str | None = Field(default=None, max_length=128)


class TaskOut(BaseModel):
    id: str
    name: str
    source: str
    target: str
    revision: str | None
    status: TaskStatus
    progress_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float | None = None
    message: str = ""
    dest_path: str = ""
    created_at: str
    updated_at: str
