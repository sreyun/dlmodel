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
    # Private / intranet mirror (Harbor, SWR enterprise, registry:2): pull
    # credentials and a CA file for self-signed TLS. "http://" on SWR_MIRROR
    # selects a plain-HTTP registry.
    swr_mirror_username: str | None = None
    swr_mirror_password: str | None = None
    swr_mirror_ca_file: str = ""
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
    # Showcase with simulated data (see app/demo): resets on every start, never
    # downloads, deploys or sends anything for real. The login page offers the
    # ADMIN_USERNAME / ADMIN_PASSWORD as a one-click demo account.
    demo_mode: bool = False

    # ---- cross-region sync (see app/sync) ----
    # edge: downloads / deploys here, asks a sync backend for what the mirror lacks.
    # sync: overseas node that pulls from the origins and pushes into the mirror.
    role: str = "edge"
    # Edge side: who performs a sync when the mirror misses something.
    #   off    – never request a sync
    #   github – scheme A: docker-registry-mirrors workflows on GitHub Actions
    #   node   – scheme B: a dlmodel instance running with ROLE=sync
    sync_backend: str = "off"
    sync_auto: bool = True  # request a sync automatically when a download misses
    sync_wait_hours: float = 6.0  # how long a download waits for a requested sync
    sync_github_repo: str = "sreyun/docker-registry-mirrors"
    sync_github_token: str | None = None
    sync_github_mode: str = "issue"  # issue (label-triggered) | dispatch (workflow_dispatch)
    sync_github_ref: str = "main"
    sync_node_url: str = ""
    sync_node_token: str | None = None
    # Sync node side (ROLE=sync): destination registry (defaults to SWR_MIRROR).
    sync_registry: str = ""  # "<registry>/<namespace>"
    sync_registry_username: str | None = None
    sync_registry_password: str | None = None
    sync_registry_ca_file: str = ""  # self-signed destination (a customer's intranet Harbor)
    # Cascade (DMZ gateway): before pulling from the origins, copy from an upstream
    # mirror ("<registry>/<namespace>", e.g. the public SWR); if it lacks the
    # artifact and SYNC_BACKEND is set here, ask that upstream to sync first.
    sync_upstream_mirror: str = ""
    sync_upstream_username: str | None = None
    sync_upstream_password: str | None = None
    sync_origin: bool = True  # last resort: pull from the origins (needs internet / proxy)
    sync_swr_ak: str | None = None  # Huawei SWR long-term login derived from AK/SK
    sync_swr_sk: str | None = None
    sync_swr_make_public: bool = False  # SWR: mark synced repos public (anonymous pulls)
    sync_api_token: str | None = None  # accepted on /api/sync/* only (for edges)
    sync_hf_token: str | None = None
    sync_concurrency: int = 1
    sync_hf_max_gb: float = 40.0
    sync_file_max_gb: float = 2.0
    sync_image_max_gb: float = 200.0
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
        "sync_github_token",
        "sync_node_token",
        "sync_registry_username",
        "sync_registry_password",
        "sync_swr_ak",
        "sync_swr_sk",
        "sync_api_token",
        "sync_hf_token",
        "swr_mirror_username",
        "swr_mirror_password",
        "sync_upstream_username",
        "sync_upstream_password",
        mode="before",
    )
    @classmethod
    def _blank_optional_to_none(cls, value):
        if value is None or isinstance(value, str):
            return optional_secret(value)
        return value


def get_settings() -> Settings:
    return Settings()
