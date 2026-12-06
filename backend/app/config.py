from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def optional_secret(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Optional since username/password login: scripts / API clients only.
    admin_token: str = ""
    admin_username: str = "admin"
    admin_password: str | None = None
    session_ttl_hours: int = 168
    model_root: str = "/models"
    host_model_root: str | None = None  # informational (compose passes it)
    data_dir: str = "/data"
    hf_endpoint: str = "https://hf-mirror.com"
    # Domestic OCI mirror of synced HF / Ollama models (sreyun/docker-registry-mirrors).
    # "<registry>/<namespace>"; empty or "off" disables it.
    swr_mirror: str = "swr.cn-east-3.myhuaweicloud.com/sreyun"
    hf_token: str | None = None
    modelscope_api_token: str | None = None
    aria2_rpc_url: str = "http://aria2:6800/jsonrpc"
    aria2_rpc_secret: str = "dlmodel"
    download_concurrency: int = 2
    aria2_connections: int = 16
    download_retries: int = 3
    verify_downloads: bool = True
    ollama_base_url: str = "http://ollama:11434"
    vllm_base_url: str = "http://vllm:8000"
    vllm_model: str | None = None
    # Deployments (see app/deploy). vLLM ones need the Docker socket mounted.
    # Tested baseline (positional `vllm serve` model + `--middleware`); newer tags
    # usually work too, but :latest changes CLI flags without notice.
    vllm_image: str = "vllm/vllm-openai:v0.11.2"
    deploy_bind: str = "0.0.0.0"  # host address deployment ports are published on
    deploy_public_host: str = ""  # host shown in delivery snippets (default: browser host)
    ollama_port: int = 11434  # host port of the bundled Ollama (delivery snippets)
    deploy_ready_timeout: int = 1800  # seconds a vLLM model may take to become healthy
    notify_dingtalk_webhook: str | None = None
    notify_feishu_webhook: str | None = None
    notify_wecom_webhook: str | None = None
    notify_on_completed: bool = True
    notify_on_failed: bool = True
    notify_on_started: bool = False
    notify_on_cancelled: bool = False
    host: str = "0.0.0.0"
    port: int = 8080

    @field_validator(
        "admin_password",
        "hf_token",
        "modelscope_api_token",
        "vllm_model",
        "notify_dingtalk_webhook",
        "notify_feishu_webhook",
        "notify_wecom_webhook",
        mode="before",
    )
    @classmethod
    def _blank_optional_to_none(cls, value):
        if value is None or isinstance(value, str):
            return optional_secret(value)
        return value


def get_settings() -> Settings:
    return Settings()
