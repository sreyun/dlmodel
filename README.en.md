# dlmodel

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)](backend/pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.4.8-green)](https://github.com/sreyun/dlmodel/tags)
[![CI](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml/badge.svg)](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml)
[![Image](https://img.shields.io/badge/image-Huawei%20SWR-orange)](#deployment--images)

[简体中文](README.md) · **English** · [日本語](README.ja.md) · [Русский](README.ru.md)

**dlmodel is a self-hosted LLM download & deployment platform**: in network-restricted environments it reliably pulls Hugging Face / ModelScope / Ollama models through a domestic mirror, multi-source fallback and aria2 multi-connection downloads, manages queue, resume and pause through a web UI — and deploys finished models as key-protected OpenAI-compatible APIs with ready-to-hand-over endpoints, keys and code samples.

<!-- TODO: insert UI screenshot/GIF (task list, download progress, pause/resume). Suggested path docs/screenshot.png:
     ![dlmodel screenshot](docs/screenshot.png)
-->

## Features

- 🏢 **Intranet-ready** — HTTP proxy on the settings page; private mirror registries such as a customer Harbor (credentials, self-signed CA, plain HTTP); DMZ cascade gateway; offline bundles (OCI layout, SHA-256 verified) for air-gapped sites; one-click connectivity check with the domains to allow
- 🌏 **Cross-region sync for every type** — HF models, Ollama models, container images and GitHub Release files from one download page; when every domestic source fails, fetched via an overseas sync side (scheme A: GitHub Actions; scheme B: your own sync node), byte-compatible with docker-registry-mirrors
- 🚀 **One-click deployment & delivery** — deploy a downloaded model as an OpenAI-compatible API: a vLLM GPU container per model (own API key on every route, auto port, health monitoring, actionable failure hints) or a resident Ollama model; delivery tab with Base URL / key / curl / Python snippets and an in-page chat test
- 🔄 **Automatic multi-source fallback** — the `auto` source uses the **domestic SWR mirror** first for models synced there (China CDN, per-file SHA-256), then ModelScope, then the HF mirror; within each source it degrades step by step: **aria2 multi-connection → single-stream HTTP resume → native SDK**, connecting to hf-mirror.com / ModelScope directly with no proxy required
- ⏸️ **Pause / resume / interrupted downloads** — `paused` is a first-class state: a graceful stop of the network stream, not a cancel; the task record, progress, downloaded files, resume checkpoints and logs are kept, and resuming continues from the breakpoint (aria2 `continue` / HTTP `Range` / SDK `.temp` / Ollama server-side cache)
- 📊 **Download queue** — concurrent tasks (1–8), multi-connection per file, progress / speed / ETA (the total size is derived from each source's metadata; when it cannot be derived the UI says so instead of showing a fake percentage), retry on failure, exponential-backoff retries for transient TLS/network errors
- 🛡️ **Graceful restart** — on shutdown all `queued` / `running` tasks are parked in SQLite and automatically re-queued on next start; upgrades and restarts never lose tasks
- 🔑 **Username / password login** — issues expiring session tokens (7 days by default; changing the password signs everyone out); constant-time comparison + startup gate (weak or placeholder credentials refuse to boot) + rate limiting on failed auth (429); optional static `ADMIN_TOKEN` for scripts / API
- 🤖 **Inference integration** — one-command Compose profiles for Ollama / vLLM; the UI generates a vLLM launch command from the downloaded model path (path + port, shell-safe quoting); model library scanning and Ollama local model list / pull
- 📱 **Chat-bot notifications** — DingTalk / Feishu (Lark) / WeCom group robots with per-event toggles, outbound host allowlist validation and masked token echo
- 🗃️ **Zero external dependencies** — tasks and settings persist in SQLite (WAL); `docker compose up -d` is a complete deployment — no database, message queue or Node build chain

**Tech stack**: FastAPI + uvicorn + httpx (async) · aria2 JSON-RPC · aiosqlite · huggingface_hub / modelscope SDK fallback · build-free native JS SPA (no external static assets except deferred Google Fonts, which fall back to system fonts offline; the CSP allows only that font origin)

## Quick start

### Prerequisites

| Component | Version | Check |
|-----------|---------|-------|
| Docker Engine | 20.10+ | `docker version` |
| Docker Compose plugin | v2.24.4+ (needed for `env_file.required` / `!override`) | `docker compose version` |
| NVIDIA driver + [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) | only for vLLM deployments / `--profile vllm` | `docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi` |

### Four steps

1. **Get the code**: `git clone https://github.com/sreyun/dlmodel.git && cd dlmodel && cp .env.example .env`
2. **Generate secrets** with `python -c "import secrets; print(secrets.token_urlsafe(16))"` (run it twice) and put them into `.env` as `ADMIN_PASSWORD` and `ARIA2_RPC_SECRET` using an editor. Single-quote values containing `$` (Compose would expand them).
3. **Start**: `docker compose up -d` (images come from Huawei SWR; `docker login swr.cn-east-3.myhuaweicloud.com` is only needed if the namespace is private).
4. **Log in** at `http://<server-ip>:8080` with `ADMIN_USERNAME` (default `admin`) / `ADMIN_PASSWORD`.

Typical flow afterwards: Download page → model name (e.g. `Qwen/Qwen3-0.6B`, source "auto") → when done, click 部署 (Deploy) on the task or in the library → copy the endpoint and key from the Deploy page (see [Model deployment](#model-deployment-download--deploy--deliver)).

### Verify the installation

```bash
docker compose ps                                  # web should be healthy, aria2 running
curl -fsS http://127.0.0.1:8080/api/health         # {"ok": true, ...}
docker compose logs web | grep -iE "warning|error" # no MODEL_ROOT / ARIA2_RPC_SECRET warnings
```

In Windows PowerShell 5.1 use `curl.exe -fsS …` and `docker compose logs web | Select-String -Pattern "warning|error"`.

Download a small model (e.g. `Qwen/Qwen3-0.6B`) end to end: when it completes, its weights must be visible on the host under `./data/models/hf/Qwen/Qwen3-0.6B/` (or under your `HOST_MODEL_ROOT`).

> ⚠️ **Security**:
> - The web UI binds `0.0.0.0:8080` by default. The service **refuses to start** with a placeholder, short (< 8) or common `ADMIN_PASSWORD`; put it behind a reverse proxy / HTTPS before exposing it (credentials travel in clear over plain HTTP).
> - **Docker-published ports bypass ufw / firewalld**: set `WEB_BIND=127.0.0.1` (and `DEPLOY_BIND=127.0.0.1`) when only local or proxied access is needed.
> - Set a unique `ARIA2_RPC_SECRET` (containers on the same Docker network could otherwise write into the model volume via aria2 RPC).

## Architecture

```
Browser SPA (frontend/, build-free native JS, short polling)
   │  Bearer token
   ▼
FastAPI routes ── /api/downloads* /api/settings /api/models /api/services/* /api/health
   │
   ├─ DownloadQueue: asyncio worker pool (concurrency 1–8), state machine
   │     queued → running → completed | failed | cancelled
   │        ▲ pause (stop stream gracefully, keep checkpoints/progress)   │
   │        └────────────── paused ◄──────────────────────────────────────┘──► resume → queued
   │
   ├─ Downloaders: source auto → ModelScope ⇁ HF mirror; per source: aria2 → HTTP Range → SDK fallback
   ├─ Control plane: cooperative cancel / pause (signals checked in on_progress / on_log),
   │                  never swallowed by retries or fallback
   ├─ aria2 container (JSON-RPC, 16 connections/file, .aria2 control-file resume)
   └─ SQLite (WAL): tasks + settings; queued/running parked on shutdown, re-queued on boot
Volumes: ./data/models (weights, shared with vLLM/Ollama) · ./data/app (DB) · ./data/aria2
```

State consistency converges via CAS updates (`UPDATE … WHERE status IN (…)`): any interleaving of pause / resume / cancel between queued and running lets exactly one side win; workers re-check ownership before reporting, so cancelled/reclaimed tasks can't overwrite state. Terminal and paused states release all in-memory bookkeeping (cancel/pause flags, aria2 gid maps, notification de-dup sets) — no leaks over long uptime.

## Configuration reference

All configuration is provided via `.env` in the repository root (defaults in parentheses):

| Variable | Default | Description |
|----------|---------|-------------|
| `ADMIN_USERNAME` | `admin` | Web login username |
| `ADMIN_PASSWORD` | empty | Web login password, **required** (≥ 8 chars; weak / placeholder refuses to start); changing it signs out every session |
| `SESSION_TTL_HOURS` | `168` | Login session lifetime (hours) |
| `ADMIN_TOKEN` | empty | Optional static Bearer token for scripts / API (≥ 12 random chars); without `ADMIN_PASSWORD` it is also the login password (user `admin`); a weak one is disabled once a password is set |
| `MODEL_ROOT` | `/models` | Model weights root, a **container path**; normally leave it alone |
| `HOST_MODEL_ROOT` | `./data/models` | **Host directory** models are saved to — change this, not `MODEL_ROOT`, to store models elsewhere |
| `DATA_DIR` | `/data` | SQLite `app.db` and settings, a **container path** (host directory: `HOST_DATA_DIR`, default `./data/app`) |
| `HF_ENDPOINT` | `https://hf-mirror.com` | HF mirror endpoint |
| `HF_TOKEN` | empty | For gated models (mirror endpoint must support token pass-through) |
| `SWR_MIRROR` | `swr.cn-east-3.myhuaweicloud.com/sreyun` | Domestic (China) model mirror `<registry>/<namespace>`; `auto` and Ollama downloads try models synced there first; `off` disables it |
| `MODELSCOPE_API_TOKEN` | empty | ModelScope API token |
| `ARIA2_RPC_URL` | `http://aria2:6800/jsonrpc` | aria2 RPC endpoint |
| `ARIA2_RPC_SECRET` | `dlmodel` | Must match the aria2 service; change in production |
| `DOWNLOAD_CONCURRENCY` | `2` | Concurrent download tasks (hot-adjustable 1–8 via API) |
| `ARIA2_CONNECTIONS` | `16` | Connections per file |
| `DOWNLOAD_RETRIES` | `3` | Extra retries for transient TLS/network errors (exponential backoff; 0 = off) |
| `VERIFY_DOWNLOADS` | `1` | Verify LFS files against the repo's SHA-256 after download; a mismatch deletes the file and fails the task. `0` disables it (saves one read pass) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Behind a reverse proxy, set this to the proxy address so the auth rate limit counts real client IPs (otherwise everyone shares the proxy's bucket) |
| `OLLAMA_BASE_URL` | `http://ollama:11434` | Ollama endpoint (profile or remote) |
| `VLLM_BASE_URL` | `http://vllm:8000` | vLLM endpoint (profile or remote) |
| `VLLM_MODEL` | empty | The **concrete downloaded repo path** used by `--profile vllm` |
| `NOTIFY_DINGTALK_WEBHOOK` / `NOTIFY_FEISHU_WEBHOOK` / `NOTIFY_WECOM_WEBHOOK` | empty | Group-robot webhooks (UI settings take precedence) |
| `NOTIFY_ON_COMPLETED` / `NOTIFY_ON_FAILED` | `1` | Push toggles: completed / failed |
| `NOTIFY_ON_STARTED` / `NOTIFY_ON_CANCELLED` | `0` | Push toggles: started / cancelled |
| `DLMODEL_IMAGE` | SWR `:latest` | Production image; pin `:vX.Y.Z` for rollback |
| `ARIA2_IMAGE` | `p3terx/aria2-pro` via SWR | aria2 image (SWR-accelerated by default since v0.4.1, proxy-free pull) |
| `WEB_BIND` / `WEB_PORT` | `0.0.0.0` / `8080` | Production web bind and port |
| `HOST_DATA_DIR` / `HOST_ARIA2_DIR` | `./data/app` / `./data/aria2` | Host directories for the database and aria2 config |
| `VLLM_IMAGE` | `vllm/vllm-openai:v0.11.2` | Image for vLLM deployments and `--profile vllm` (tested baseline) |
| `DEPLOY_BIND` / `DEPLOY_PUBLIC_HOST` | `0.0.0.0` / empty | Publish address of deployment ports / host shown in delivery snippets (default: the browser's host) |
| `DEPLOY_READY_TIMEOUT` | `1800` | Seconds a vLLM model may take to become healthy before the deployment fails |
| `DEPLOY_HOST_MODEL_ROOT` | auto | Absolute host path of `HOST_MODEL_ROOT`; only if the Deploy page cannot identify its own container |
| `DOCKER_HOST` | mounted `/var/run/docker.sock` | Docker endpoint for deployments |
| `COMPOSE_FILE` / `COMPOSE_PATH_SEPARATOR` | empty | Enable deployments: `docker-compose.yml:docker-compose.deploy.yml` and `:` |
| `OLLAMA_IMAGE` / `OLLAMA_BIND` / `OLLAMA_PORT` | `ollama/ollama:latest` / `127.0.0.1` / `11434` | `--profile ollama` image, bind, port (Ollama has no auth: local-only by default) |
| `VLLM_BIND` / `VLLM_PORT` / `VLLM_RUNTIME` | `127.0.0.1` / `8000` / `nvidia` | `--profile vllm` bind, port and runtime |
| `SWR_MIRROR_USERNAME` / `SWR_MIRROR_PASSWORD` | empty | Pull credentials of a private mirror (e.g. a Harbor robot account); empty = anonymous (public SWR) |
| `SWR_MIRROR_CA_FILE` | empty | Self-signed CA of a private mirror (path inside the container, e.g. `/data/harbor-ca.crt`); an `http://` prefix on `SWR_MIRROR` selects plain HTTP |
| `HTTPS_PROXY` / `NO_PROXY` | empty | Outbound proxy (the settings page can set it too and wins); also passed to the Ollama container |
| `SYNC_UPSTREAM_MIRROR` / `SYNC_UPSTREAM_USERNAME` / `SYNC_UPSTREAM_PASSWORD` | empty | Upstream mirror of a sync node (DMZ cascade gateway: copy from here first, then ask the upstream to sync, then the origins) |
| `SYNC_ORIGIN` | `1` | Whether a sync node may pull from the origins; `0` for a DMZ without internet |
| `SYNC_REGISTRY_CA_FILE` | empty | Self-signed CA of the sync destination (intranet Harbor); an `http://` prefix on `SYNC_REGISTRY` selects plain HTTP |
| `ROLE` | `edge` | `edge`: domestic node (download / deploy / deliver); `sync`: overseas sync node |
| `SYNC_BACKEND` / `SYNC_AUTO` / `SYNC_WAIT_HOURS` | `off` / `1` / `6` | Edge sync backend (`github` = scheme A, `node` = scheme B), auto-request, max wait |
| `SYNC_GITHUB_REPO` / `SYNC_GITHUB_TOKEN` / `SYNC_GITHUB_MODE` | `sreyun/docker-registry-mirrors` / empty / `issue` | Scheme A settings |
| `SYNC_NODE_URL` / `SYNC_NODE_TOKEN` | empty | Scheme B: sync node URL and its `SYNC_API_TOKEN` |
| `SYNC_REGISTRY`, `SYNC_REGISTRY_USERNAME`/`PASSWORD` or `SYNC_SWR_AK`/`SK`, `SYNC_SWR_MAKE_PUBLIC`, `SYNC_API_TOKEN`, `SYNC_HF_TOKEN`, `SYNC_*_MAX_GB` | see `.env.example` | Sync node: destination, push credentials, public flag, edge token, gated-model token, size caps |
| `DEMO_MODE` | `0` | Showcase mode: resets to simulated data on every start (tasks, library, deployments); downloads, deployments and webhooks are simulated with no outbound traffic; the login page offers one-click demo access with `ADMIN_USERNAME` / `ADMIN_PASSWORD` (shown publicly); signing out does not affect other visitors. **Demo only, never production** |
| `ALLOW_INSECURE_ADMIN` | `0` | Dev / tests only: skip the weak-password startup gate — never on an exposed host |
| `ARIA2_PUID` / `ARIA2_PGID` | `0` / `0` | aria2 run identity; must match write permissions on the model volume |

`HF_TOKEN` / `MODELSCOPE_API_TOKEN` saved in the Settings page (stored in SQLite) take precedence over the same-name environment variables, so they can be changed at runtime.

<details>
<summary>Data & directory layout</summary>

| Host path | Container path | Purpose |
|-----------|----------------|---------|
| `./data/models` | `/models` (`MODEL_ROOT`) | Model weights, shared with vLLM / Ollama |
| `./data/app` | `/data` (`DATA_DIR`) | SQLite `app.db`, settings |
| `./data/aria2` | `/config` | aria2 config, session and tracker log |

> ⚠️ `MODEL_ROOT` is a container path; `HOST_MODEL_ROOT` is the host directory. To store models in `/mnt/big/models`, set `HOST_MODEL_ROOT=/mnt/big/models` (keep `MODEL_ROOT=/models`). A host path in `MODEL_ROOT` does **not** move the files — they still land in `HOST_MODEL_ROOT` (default `./data/models`) and the web log warns with the variable to change; a Windows path such as `D:\models` in `MODEL_ROOT` makes `docker compose up` fail outright. In v0.4.6 and earlier this misconfiguration made aria2 downloads land inside the container.

Disk layout: vLLM / HF models go to `{MODEL_ROOT}/hf/<org>/<repo>/`; Ollama stores its own models — under `{HOST_MODEL_ROOT}/ollama` on the host with `--profile ollama` (mounted as `/root/.ollama` in the Ollama container), or in that server's own directory when `OLLAMA_BASE_URL` points to an external Ollama. Delete task records in the UI (cleaning terminal states removes records only, never downloaded files), or clean the directories above yourself.

</details>

## API overview

Except `GET /api/health` and `POST /api/auth/login`, all endpoints require `Authorization: Bearer <token>`, where the token is a session token returned by login or the static `ADMIN_TOKEN`.

| Method & path | Description |
|---------------|-------------|
| `POST /api/downloads` | Create a task. Body `{name, source: auto\|modelscope\|huggingface\|ollama, target: vllm\|ollama, revision?}`; `400` if an active task (incl. `paused`) with the same name+target exists |
| `GET /api/downloads` | Task list (incl. `progress_bytes` / `total_bytes` / `speed_bps`) |
| `GET /api/downloads/{id}` | Single task |
| `POST /api/downloads/{id}/pause` | Pause a `queued` / `running` task (`400` = invalid state) |
| `POST /api/downloads/{id}/resume` | Resume a `paused` task back into the queue |
| `POST /api/downloads/{id}/cancel` | Cancel (works from active states and `paused`) |
| `POST /api/downloads/{id}/retry` | Retry a `failed` / `cancelled` task; re-queued and resumed from checkpoint |
| `DELETE /api/downloads/{id}` | Delete the task record (terminal states and `paused`; records only, files untouched) |
| `POST /api/downloads/cleanup?status=…` | Bulk-clean terminal records (default `completed,cancelled,failed`) |
| `GET /api/downloads/{id}/events` | SSE progress stream (Bearer header only, see [FAQ](#faq--troubleshooting) #4) |
| `GET` / `PUT /api/settings` | Read / write settings (tokens & webhooks masked on read; PUT only applies non-`None` fields) |
| `POST /api/settings/notify-test` | Send a test notification |
| `GET /api/bundles` | Bundle files and export / import jobs |
| `POST /api/bundles/export` / `POST /api/bundles/import` | Export (`items`, `name`, `sync_missing`) / import (`file`, `to`: `registry` / `local`) |
| `GET /api/bundles/files/{name}` · `POST …/{name}/link` · `DELETE …/{name}` | Inspect · 10-minute download link · delete |
| `POST /api/bundles/upload?name=` | Upload a bundle (tar body; copy large ones into the bundle directory instead) |
| `POST /api/settings/network-check` | Connectivity check (optional `proxy_url` tries an unsaved proxy); results, advice and the domains to allow |
| `GET /api/models` · `DELETE /api/models/{id}` | Library scan (path / size) and delete (**removes the model directory on disk**; deleting task records never touches files) |
| `GET /api/services/ollama/health` · `…/models` · `POST …/pull` | Ollama health, local model list, pull (tag override; pull returns 202 with a task `id`, progress via the download task API) |
| `GET /api/services/vllm/health` · `…/launch-command` | vLLM health, launch-command generation |
| `POST /api/auth/login` | Username / password login → `{token, expires_at, username}` (401 on failure, 429 when rate-limited) |
| `POST /api/auth/logout` | Sign out: rotates the session key, revoking every issued session token |
| `POST /api/auth/verify` | Verify the token |
| `GET /api/health` | Liveness probe (auth-free, used by the container healthcheck) |

Concurrency hot-resize: `PUT /api/settings` with `download_concurrency` immediately resizes the queue (1–8).

## Model deployment (download → deploy → deliver)

Turn a downloaded model into an **OpenAI-compatible API** from the 部署 (Deploy) page, or with the 部署 button on a library model / completed task, and hand the endpoint to its users.

- **vLLM** (production): one GPU container per deployment, with only that model mounted read-only, a selectable GPU set, an auto-assigned port (from 8001) and a per-deployment API key (`sk-dlm-…`) required on **every** route except `/health` and `/ping` (vLLM's own key only covers `/v1/*`; dlmodel injects an auth middleware via `--middleware` for the rest). This needs the Docker socket: add `COMPOSE_PATH_SEPARATOR=:` and `COMPOSE_FILE=docker-compose.yml:docker-compose.deploy.yml` to `.env` with an editor (PowerShell `>>` writes UTF-16) and run `docker compose up -d`; `docker compose config | grep docker.sock` confirms it. The host needs the NVIDIA driver and NVIDIA Container Toolkit installed; pre-pull `vllm/vllm-openai:v0.11.2` (~10 GB) to make the first deployment instant.
- **Ollama**: keeps a model loaded (`keep_alive=-1`) in the shared Ollama service and reloads it after Ollama restarts. Ollama itself has no API keys.
- **Delivery tab:** gives the Base URL, model name and API key, plus curl, Python (openai SDK) and env-var snippets, and a one-click handoff text.
- **Test tab:** sends a live request and reports latency and tokens/s.
- **Failures:** they come with actionable hints (GPU out of memory, missing NVIDIA toolkit, port in use), and container logs are one click away.
- **Restarts:** a container is not auto-restarted until the model is healthy (a crash fails fast and frees the GPU); then it switches to `restart: unless-stopped` and survives dlmodel restarts. Launches interrupted by a dlmodel restart resume automatically, and state is reconciled with Docker every 10 s without overriding your stop / restart.
- **Settings:** `DEPLOY_PUBLIC_HOST` (the host shown in snippets), `DEPLOY_BIND` (publish address), `VLLM_IMAGE` (default image) and `DEPLOY_READY_TIMEOUT`. Open deployment ports (from 8001) in your firewall for remote callers. Ollama deployments use Ollama's own port, local-only by default (`OLLAMA_BIND`).
- **Security:** the Docker socket is root-equivalent. Enable it only with a strong `ADMIN_PASSWORD` on a trusted network. Flags dlmodel owns (`--api-key`, `--port`, `--model`…) are refused in extra args.

## Cross-region sync (schemes A + B): models, images and files

dlmodel now covers every artifact type docker-registry-mirrors handles and lets regions complement each other. The overseas side *can reach* the origins, the domestic side *is close* to users and GPUs, and the mirror registry in between *stores and verifies*.

| Type | Download page | "Auto" source order | Lands at |
|------|---------------|---------------------|----------|
| HF model | HF 模型 | mirror → ModelScope → HF mirror → **overseas relay** | `{HOST_MODEL_ROOT}/hf/<org>/<model>` |
| Ollama model | Ollama 模型 | mirror → Ollama library → **overseas relay** (needs `--profile ollama`) | Ollama store |
| Container image | 容器镜像 | mirror → **overseas relay** → origin (needs the Docker socket) | local Docker, re-tagged to its original name |
| Release file | Release 文件 | mirror → **overseas relay** → GitHub | `{HOST_MODEL_ROOT}/files/github.com/<owner>/<repo>/<tag>/<file>` |

**Overseas relay:** when every domestic source fails, dlmodel requests a sync automatically. The task shows the sync progress, and the download continues from the mirror once the artifact appears there. The registry is the source of truth. You can also request syncs on the 同步 (Sync) page; finished ones download in one click.

**Scheme A: GitHub Actions** (no server). On the domestic dlmodel, set `SYNC_BACKEND=github`, `SYNC_GITHUB_REPO` (default `sreyun/docker-registry-mirrors`, or your fork) and `SYNC_GITHUB_TOKEN`.
- The token must belong to a **collaborator** of that repo (fine-grained, Issues read/write). Otherwise GitHub drops the label and the workflow never runs; dlmodel reports this.
- `SYNC_GITHUB_MODE=dispatch` uses `workflow_dispatch` instead; that also needs Actions read/write.
- Actions limits apply: 6 h per run, HF models ≤ 40 GB, files ≤ 2 GiB.

**Scheme B: your own overseas sync node** (no time or disk caps, auditable).
1. On a server outside mainland China, fill in the "Sync node" block of `.env`: `SYNC_REGISTRY`, push credentials (`SYNC_REGISTRY_USERNAME`/`PASSWORD`, or SWR `SYNC_SWR_AK`/`SK`), optionally `SYNC_SWR_MAKE_PUBLIC=1`, a `SYNC_API_TOKEN` and `ADMIN_PASSWORD`.
2. Run `docker compose -f docker-compose.sync.yml up -d` and put it behind HTTPS. It binds `127.0.0.1:8090` by default.
3. On the domestic dlmodel, set `SYNC_BACKEND=node`, `SYNC_NODE_URL` and `SYNC_NODE_TOKEN=<SYNC_API_TOKEN>`. Keep `SWR_MIRROR` pointing at the node's `SYNC_REGISTRY`.

The node implements all docker-registry-mirrors sync types natively, and its output is byte-compatible: the same name rules, with the Go test vectors reused in `tests/test_sync_refs.py`.
- **Images and Ollama models:** digest-preserving, multi-arch copies, skipped when the target is current.
- **HF models:** per-file streaming with sha256 checks and resume; `hf-model.v1` manifest tagged with commit and branch.
- **Release files:** `file.v1` artifacts that record their source URL, reused for the same URL.

**Security:** push credentials live only on the sync side. Edges pull anonymously and hold a token that only reaches `/api/sync/*`. Public synced content can be downloaded by anyone, so only sync what you may redistribute. Gated HF models are refused unless the node has a licensed `SYNC_HF_TOKEN`.

## Intranet deployments: proxy, private mirror, connectivity check

Customer networks often cannot reach GitHub or Hugging Face, or the internet at all. The dlmodel edge never needs those origins directly. It needs the **mirror registry**, plus optionally a **sync backend** or a **proxy**.

| Customer network | What to do |
|---|---|
| Domestic internet works, overseas origins do not | The default domestic mirror works; fill gaps with a scheme B sync node or a proxy |
| Internet only through an HTTP proxy | Set it under **设置 (Settings) → 网络与代理 (Network & proxy)**; it applies on save. Origins then work without a sync node |
| Only the intranet / DMZ is reachable | Point `SWR_MIRROR` at the customer's Harbor (SWR enterprise, registry:2) and let a **cascade gateway** in the DMZ fill it (below) |
| Fully air-gapped | **Offline bundles**: export outside, carry in, import (below) |

**Proxy** (Settings → Network & proxy):
- HTTP proxies only, optionally with `user:password@`.
- Two scopes: "all external requests", or "overseas origins only", which keeps the mirror, ModelScope and hf-mirror direct.
- The stack's own aria2, Ollama, vLLM and an intranet mirror always stay direct. aria2 downloads get the proxy per task.
- Two kinds of pull run in other processes and need their own proxy setting: Docker daemon pulls (container images) and Ollama library pulls. Put `HTTPS_PROXY` in `.env`, which compose passes to the Ollama container; configure the Docker daemon through systemd or `daemon.json`.
- `HTTPS_PROXY` / `NO_PROXY` in `.env` work too. The settings page wins; clearing it falls back to the environment.

**Private mirror registry:**
- `SWR_MIRROR=harbor.corp/mirror`, or `http://harbor.corp:8080/mirror` for plain HTTP.
- Credentials: `SWR_MIRROR_USERNAME` / `SWR_MIRROR_PASSWORD` (a pull-only robot account).
- Self-signed CA: `SWR_MIRROR_CA_FILE`. Put the file in `HOST_DATA_DIR` and use `/data/xxx.crt`. Mirror downloads then use the built-in HTTP downloader, because the aria2 container cannot see the CA.
- Docker pulls carry the credentials per pull; they are never stored in the daemon. An HTTP registry needs `insecure-registries`; a self-signed one needs `/etc/docker/certs.d/<registry>/ca.crt`.
- Artifacts follow the docker-registry-mirrors layout, so a scheme B node or any OCI copy tool (skopeo, regctl, Harbor replication) can fill the intranet registry.

**DMZ cascade gateway** (when the intranet only reaches a DMZ):
- Run a sync node in the DMZ (`docker-compose.sync.yml`, `ROLE=sync`) that writes into the intranet Harbor: `SYNC_REGISTRY=http://harbor.corp:8080/mirror` plus push credentials, and `SYNC_REGISTRY_CA_FILE` for a self-signed CA.
- Set `SYNC_UPSTREAM_MIRROR=swr.cn-east-3.myhuaweicloud.com/sreyun`. The gateway then tries, in order:
  1. The upstream mirror has it: copy it into Harbor. Works for every kind, keeps digests, and also tags HF snapshots with their commit.
  2. Harbor already has it: done.
  3. `SYNC_BACKEND` is set on the gateway (scheme A or an overseas node): ask the upstream to sync, wait until the artifact appears upstream, then copy.
  4. The origins, directly (through a proxy or the DMZ's own uplink). Set `SYNC_ORIGIN=0` when the DMZ has no internet.
- Intranet dlmodel instances set `SWR_MIRROR=<Harbor>` (with pull credentials), `SYNC_BACKEND=node`, `SYNC_NODE_URL=<gateway>` and `SYNC_NODE_TOKEN=<gateway's SYNC_API_TOKEN>`. Missing content is then filled through the gateway, and the intranet only ever talks to the DMZ.
- The gateway's Sync page shows the cascade order.

**Offline bundles** (fully air-gapped sites; the 离线包 page):
- **Export**: on any dlmodel that reaches a mirror registry (a domestic edge, a DMZ gateway or an overseas node), pick the content to carry, mixing all four kinds, and get one `.tar`. Optionally, content the mirror lacks is synced first and exported once it lands.
- **Format**: standard OCI image layout (`oci-layout`, `index.json`, `blobs/sha256/…`) plus a `dlmodel-bundle.json` manifest, so oras, skopeo and crane can read it too.
- **Carry**: files live in `{HOST_MODEL_ROOT}/bundles/` and can be downloaded from the page. Copy large ones to the same directory on the isolated side with a disk or data diode; small ones can also be uploaded from the page.
- **Import**: every file's SHA-256 is checked while it is read, and an entry that fails is not written. Choose where it goes:
  - **The mirror registry** (the intranet Harbor that `SWR_MIRROR` points at; the account needs push rights): every intranet dlmodel then downloads as usual, and HF snapshots are also tagged with their commit.
  - **This machine**: HF models go to `hf/<org>/<model>`, Release files to `files/…`, Ollama models to the Ollama store, and container images are `docker load`ed for the host's platform under their original name.
- One export or import runs at a time (they are disk-heavy). A restart interrupts a running job; start it again.

**Connectivity check** (Settings → Network & proxy → 检测网络连通性):
- Probes the mirror (including credentials), the sync backend, ModelScope, hf-mirror, Hugging Face, the Ollama library and GitHub, plus local aria2, Ollama and Docker.
- Explains each failure (DNS, firewall, proxy, certificate, credentials) and suggests next steps.
- Lists the domains a firewall must allow for the current setup, with a copy button.
- A proxy typed but not yet saved is tried without saving it.

## Deployment & images

- **Production**: `docker compose up -d` — default image `swr.cn-east-3.myhuaweicloud.com/sreyun/dlmodel:latest` (aria2 image is SWR-accelerated as well); `pull_policy: missing` (a local image is reused, so editing `.env` never silently upgrades). Upgrade with `docker compose pull && docker compose up -d`; pin `DLMODEL_IMAGE=…:vX.Y.Z` (e.g. `v0.4.8`) in `.env` for fixed versions or rollback
- **Release CI**: pushing a `v*` tag triggers the GitHub Actions workflow "Build and push Huawei SWR", updating both `:<tag>` and `:latest`; requires Secrets `HW_ACCESS_KEY` / `HW_SECRET_KEY` (optional Variable `HW_SWR_NAMESPACE`, default `sreyun`), and the SWR organization ([console](https://console.huaweicloud.com/swr), region cn-east-3) must exist beforehand; manual rerun: Actions → Run workflow

### Optional inference services

Management and downloads do not depend on inference; enable it via Compose profiles when needed (off by default):

```bash
docker compose --profile ollama up -d      # local API: http://127.0.0.1:11434
docker compose --profile vllm up -d        # OpenAI-compatible: http://127.0.0.1:8000, needs NVIDIA Container Toolkit
```

- `VLLM_MODEL` must be a **concrete downloaded repo path** (e.g. `/models/hf/Qwen/Qwen3-0.6B`), not the `/models/hf` root; set it in `.env` after the download completes and recreate `vllm`
- vLLM defaults to image `vllm/vllm-openai:v0.11.2` + `runtime: nvidia` + `shm_size: 8g`; `HUGGING_FACE_HUB_TOKEN` is passed from `HF_TOKEN`
- Models pulled via Ollama are stored under `{HOST_MODEL_ROOT}/ollama` (mounted as `/root/.ollama`), shared with the Ollama download source

## FAQ / Troubleshooting

**1. aria2 unavailable / only a single stream?**
On RPC failure the downloader automatically degrades to single-stream HTTP resume (the task message shows "aria2 unavailable") — the task still downloads. Multi-connection unavailability usually has two causes only: **network issues** or **insufficient permissions**. The default `ARIA2_PUID=0` / `ARIA2_PGID=0` exists to sidestep shared-volume write permission problems; if host directories are too strict, aria2 cannot write `.aria2` control files and the model volume — make sure the container user can write `./data/models` and `./data/aria2`. After fixing, re-run the download: if the "aria2 unavailable" message disappears it has recovered; check `docker compose ps` / `docker compose logs aria2` for the aria2 container state.

**2. HF model 401 / 403 (gated)?**
Set `HF_TOKEN` (accept the model terms on HF, then generate a token) in the Settings page or `.env`, and confirm your mirror endpoint supports token pass-through (hf-mirror.com does); for ModelScope-exclusive models prefer the `auto` or explicit `modelscope` source.

**3. "Another download for this target is still running" after clicking Resume?**
A known ModelScope limitation: its `snapshot_download` runs in a blocking thread that cannot be interrupted immediately, so pausing means "stop tracking and park as `paused`", and the target directory is released only after the background thread finishes. **Resuming the same target directory immediately is rejected (409) to prevent concurrent double-write corruption** — wait a moment and click Resume again. All other sources (HF / aria2 / HTTP / Ollama) can resume instantly from the breakpoint.

**4. There is an SSE endpoint — why does the UI poll?**
`GET /api/downloads/{id}/events` only accepts the Bearer token as a request header, but the browser's native `EventSource` cannot set custom headers, so the UI uses short polling (1 s active / 4 s idle). For real-time push, integrate `fetch` + ReadableStream yourself.

**5. Port already in use?**
Set `WEB_PORT` in `.env` (and `WEB_BIND` for the bind address), then re-run `docker compose up -d`.

**6. Not enough disk space (No space left on device)?**
The cause surfaces in the task message and push notifications. Note: **disk-full and permission-denied errors are never retried** (retrying would be pointless); after freeing space, click Retry on the failed task to continue from the checkpoint. Check `df -h` before big downloads (models are easily tens of GB).

**7. Where did my running tasks go after a container restart?**
On start the queue uniformly re-queues every `queued` / `running` task and re-schedules it (message "Re-queued after service restart…", covering both graceful shutdown and hard stops like `docker compose down`); aria2 recovers in-flight transfers, HTTP / SDK resume from on-disk checkpoints. `paused` tasks stay paused across restarts and wait for you to click Resume.

**8. A task keeps failing — how do I find out why?**
Each task's `message` shows the failure cause or current stage (source resolution, fallback, retry #N), visible via `GET /api/downloads/{id}`; server logs (`docker compose logs web`) carry the full timeline with task IDs, tokens masked out.

**9. The download says completed, but the model is not in the host directory I expected?**
Almost always a **host path was put into `MODEL_ROOT`**. `MODEL_ROOT` is the in-container path (keep `/models`); the host directory belongs in `HOST_MODEL_ROOT`.
- **v0.4.7+**: the model is in `HOST_MODEL_ROOT` (default `./data/models/hf/...` in the repo); `docker compose logs web` warns "MODEL_ROOT=… 是容器内路径" with the fix. After correcting `.env`, move the downloaded directories under the new `HOST_MODEL_ROOT` and `docker compose up -d --force-recreate`.
- **v0.4.6 and earlier**: aria2 downloads ended up inside the aria2 container. Copy them out **before** `docker compose down` with `docker compose cp aria2:<path> ./` (`web:<path>` for HTTP / ModelScope downloads), then upgrade and fix the config. Since v0.4.7, even with mismatched mounts a task whose aria2 writes elsewhere says so and lands the file over HTTP, and a task whose file is missing fails instead of reporting success.

**10. How do I copy downloaded models elsewhere?**
They live on the host under `{HOST_MODEL_ROOT}/hf/<org>/<repo>/` (default `./data/models/hf/...`): once the task is completed, `cp -r` / `rsync -a` / `robocopy` them. A leftover `*.aria2` file means that file is unfinished. Ollama models are digest-addressed blobs: copy the whole `ollama/models/` directory or `ollama pull` again on the target.

**11. The web container keeps restarting / the page does not open?**
Check `docker compose logs web`: most often `ADMIN_PASSWORD` is still the placeholder, too short or common (the service refuses to start). Otherwise a port conflict (#5) or a Windows path in `MODEL_ROOT` (#9).

**12. Deployment fails with `could not select device driver "nvidia"` / `unknown runtime: nvidia` / no GPU in the container?**
Install the NVIDIA Container Toolkit, run `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`, and verify with the `nvidia-smi` container from the prerequisites. For GPU out-of-memory lower "GPU memory share" or "max context length", or add GPUs.

**13. The Deploy page says vLLM deployments are disabled / the Docker socket is not mounted / it cannot identify its own container?**
- Not mounted: `COMPOSE_FILE` is not applied. Check both `.env` lines, `docker compose config | grep docker.sock`, then `docker compose up -d`. Rootless Docker / Podman use another socket path: adjust `docker-compose.deploy.yml`.
- Own container not found (usually a custom `hostname`): set `DEPLOY_HOST_MODEL_ROOT=<absolute host path of HOST_MODEL_ROOT>`.

**14. The deployment is running but callers cannot connect?**
Check that the host in the delivery URL is reachable by them (else set `DEPLOY_PUBLIC_HOST`), that `DEPLOY_BIND` is not `127.0.0.1`, that the firewall / security group opens the port (from 8001), and that requests carry `Authorization: Bearer <API key>` (required everywhere except `/health` and `/ping`).

**15. Slow image pulls / offline host?**
dlmodel and aria2 images come from Huawei SWR; use the SWR address for `VLLM_IMAGE` too. With images already local, start offline with `docker compose up -d --pull never`.

**16. A large aria2 file restarts from zero after pause / resume?**
The default `p3terx/aria2-pro` image may enable `delete-on-removed=true` in `script.conf`, and dlmodel removes aria2 tasks on pause / cancel. Set it to `false` in `{HOST_ARIA2_DIR}/script.conf` (default `./data/aria2/script.conf`) and `docker compose restart aria2`.

**17. Security notes**
- The service **refuses to start** when `ADMIN_PASSWORD` (or `ADMIN_TOKEN` without a password) is the `.env.example` placeholder or weak; session tokens are signed with `DATA_DIR/session.key`: "Sign out" rotates it, **revoking every browser's session at once**; changing the password does the same; deleting the file by hand takes effect after a restart; a default `ARIA2_RPC_SECRET` logs a warning — set a unique random value (containers on the same Docker network could otherwise write files into the model volume via aria2 RPC).
- With `HF_TOKEN` set, the token is sent to `HF_ENDPOINT` (by default the third-party mirror hf-mirror.com); the startup log warns about it. If you do not trust it, use `https://huggingface.co` or only set the token while fetching gated models.
- With deployments enabled (Docker socket mounted), anyone who can log in to dlmodel can start containers on the host: use a strong `ADMIN_PASSWORD` and expose 8080 only on trusted networks.
- The auth-failure rate limit is per client IP (login and the static `ADMIN_TOKEN` are limited; a valid logged-in session is not, so others cannot lock the admin out). Behind a reverse proxy set `FORWARDED_ALLOW_IPS` to the proxy address and **never to `*`** (anyone could then spoof X-Forwarded-For to dodge the limit).

## Roadmap

Under consideration (not commitments): SSE front-end integration (fetch-stream approach), bandwidth throttling, bulk manifest import, scheduled cleanup policies, task tags & grouping.

## Contributing

Issues and PRs are welcome: please include test coverage, and keep this document and all language versions (`README.md` / `README.ja.md` / `README.ru.md`) in sync with behavior changes; commit messages follow Conventional Commits (`feat:` / `fix:` / `chore:`…).

## License

[MIT License](LICENSE) © 2026 sreyun
