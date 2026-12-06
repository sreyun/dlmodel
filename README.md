# dlmodel

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)](backend/pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.4.7-green)](https://github.com/sreyun/dlmodel/tags)
[![CI](https://github.com/sreyun/dlmodel/actions/workflows/docker-swr.yml/badge.svg)](https://github.com/sreyun/dlmodel/actions/workflows/docker-swr.yml)
[![Image](https://img.shields.io/badge/image-Huawei%20SWR-orange)](#部署与镜像)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md) · [Русский](README.ru.md)

**dlmodel 是一个自托管的 LLM 模型权重下载管理器**：在网络受限的环境下，用多源回退 + aria2 多连接把 ModelScope / Hugging Face 模型可靠地拉下来，按 vLLM 布局落盘，Web UI 全程管理队列、断点与暂停恢复，下载完成一键对接 vLLM / Ollama 推理。

<!-- TODO: 此处插入界面截图/GIF（任务列表、下载进度、暂停恢复），建议路径 docs/screenshot.png，有真实图后替换下行：
     ![dlmodel 界面截图](docs/screenshot.png)
-->

## 功能特性

- 🔄 **多源自动回退** — `auto` 源优先使用**国内镜像**（已同步到华为云 SWR 的模型，国内 CDN 直连、逐文件 SHA-256 校验），其次 ModelScope、再回落 HF 镜像；Ollama 模型同样优先走国内镜像；每个源内部按 **aria2 多连接 → 单流 HTTP 断点续传 → 原生 SDK** 逐级降级，无需代理即可直连 hf-mirror.com / 魔搭
- ⏸️ **暂停 / 恢复 / 断点续传** — `paused` 是一等状态：安全停止网络流而非取消，保留任务、进度、已下载文件、断点与日志，恢复后续传（aria2 `continue` / HTTP `Range` / SDK `.temp` / Ollama 服务端缓存）
- 📊 **下载队列** — 多任务并发（1–8）、单文件多连接、进度 / 速率 / ETA（总大小由各源元数据自动测算，测不出时明确标注「总大小未知」而不是给一个假百分比）、失败重试、瞬时 TLS / 网络错误指数退避重试
- 🛡️ **优雅重启** — 停机时 `queued` / `running` 任务统一停放落库，下次启动自动重新排队并续传，升级 / 重启不丢任务
- 🔑 **用户名密码登录** — 登录后签发有时效的会话令牌（默认 7 天，改密码即全部失效）；常量时间比较 + 启动门禁（弱口令 / 示例占位值直接拒绝启动）+ 认证失败限速（429）；可选的静态 `ADMIN_TOKEN` 供脚本 / API 调用
- 🚀 **一键部署与交付** — 已下载模型一键部署为 OpenAI 兼容 API：vLLM 独立 GPU 容器（独立 API Key、自动端口、健康监测、失败原因直给）或 Ollama 常驻显存；自动生成 Base URL / 密钥 / curl / Python 交付说明，页面内在线测试
- 🤖 **推理服务集成** — Compose profile 一键拉起 Ollama / vLLM；UI 内基于已下载模型路径生成 vLLM 启动命令（模型路径 + 端口，shell 安全引用），支持模型库扫描与 Ollama 本地模型列表 / 拉取
- 📱 **消息推送** — 钉钉 / 飞书 / 企业微信群机器人，按事件（开始 / 完成 / 失败 / 取消）开关，出站地址白名单校验，Token 脱敏回显
- 🗃️ **零外部依赖持久化** — 任务与设置存 SQLite（WAL），`docker compose up -d` 即完整部署，无数据库 / 消息队列 / Node 构建链

**技术栈**：FastAPI + uvicorn + httpx（async）· aria2 JSON-RPC · aiosqlite · hugging_face / modelscope SDK 兜底 · 免构建原生 JS SPA（除延迟加载的 Google Fonts 外无外部静态资源，离线时回退系统字体；CSP 仅放行该字体域名）

## 快速开始

以下最短路径适用于 Linux / macOS / Windows（PowerShell 7；Windows PowerShell 5.1 中 `cp` 亦可用）。

```bash
# 1. 克隆仓库
git clone https://github.com/sreyun/dlmodel.git
cd dlmodel

# 2. 配置（关键一步：在 .env 中设置 ADMIN_USERNAME 与强 ADMIN_PASSWORD）
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(16))"   # 可用来生成一个强密码

# 3. 启动（默认使用华为云 SWR 加速镜像；若组织为私有仓库需先 docker login swr.cn-east-3.myhuaweicloud.com）
docker compose up -d

# 4. 打开浏览器，用 ADMIN_USERNAME / ADMIN_PASSWORD 登录
#    http://<服务器IP>:8080
```

登录后新建下载任务（源选 `auto`、目标选 `vLLM`），等待完成后在任务卡片查看落盘路径（模型库页也可查），即可交给 vLLM / Ollama 加载。

### 验证安装

```bash
docker compose ps                                  # web 应为 healthy，aria2 为 running
curl -fsS http://127.0.0.1:8080/api/health         # 返回 {"ok": true, ...}
docker compose logs web | grep -iE "warning|error" # 不应出现 MODEL_ROOT / ARIA2_RPC_SECRET 告警
```

下载一个小模型（如 `Qwen/Qwen3-0.6B`）走通全链路：完成后宿主机 `./data/models/hf/Qwen/Qwen3-0.6B/` 下应能看到权重文件（若改过 `HOST_MODEL_ROOT` 则在该目录下）。

> ⚠️ **安全**：默认 Web 监听 `0.0.0.0:8080`。暴露到公网前必须在 `.env` 中设置强 `ADMIN_PASSWORD`（不足 8 位、命中弱口令表或仍是示例占位值时服务**拒绝启动**），并建议置于反向代理 / HTTPS 之后（登录密码与会话令牌以明文 HTTP 传输时可被窃听）。`ARIA2_RPC_SECRET` 同样须改为唯一值。

## 架构概览

```
浏览器 SPA (frontend/, 免构建原生 JS, 短轮询)
   │  Bearer Token
   ▼
FastAPI 路由层 ── /api/downloads* /api/deployments* /api/settings /api/models /api/services/* /api/health
   │
   ├─ DownloadQueue：asyncio worker 池（并发 1–8）、状态机
   │     queued → running → completed | failed | cancelled
   │        ▲ 暂停（安全停流，保留断点/进度）    │
   │        └────────────── paused ◄─────────────┘──► 恢复回 queued 续传
   │
   ├─ 下载器：source auto → ModelScope ⇁ HF 镜像；每个源 aria2 → HTTP Range → SDK 回退
   ├─ 控制面：cancel / pause 协作式停止（on_progress / on_log 信号点），重试 / 回退不会吞掉
   ├─ aria2 容器（JSON-RPC，16 连接/文件，.aria2 控制文件续传）
   ├─ DeploymentManager：Docker Engine API 管理 vLLM 部署容器 / Ollama 常驻加载，10 秒对账
   └─ SQLite (WAL)：tasks + deployments + settings；停机停放 queued/running，启动时统一重新排队续传
卷：./data/models（权重，与 vLLM/Ollama 共享）· ./data/app（DB）· ./data/aria2
```

状态一致性由 CAS 更新（`UPDATE … WHERE status IN (…)`）收敛：暂停 / 恢复 / 取消在 queued 与 running 之间任意交错都只会有一方生效；worker 上报前复核任务仍被自己持有，被取消 / 回收的任务不会再改写状态。终态与暂停统一释放内存跟踪（取消 / 暂停标志、aria2 gid 映射、通知去重集合），长期运行无泄漏。

## 配置参考

全部配置通过仓库根目录 `.env` 提供（可选项括号内为默认值）：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `ADMIN_USERNAME` | `admin` | Web 登录用户名 |
| `ADMIN_PASSWORD` | 空 | Web 登录密码，**必填**（至少 8 位，弱口令 / 占位值拒绝启动）；修改后所有已登录会话失效 |
| `SESSION_TTL_HOURS` | `168` | 登录会话有效期（小时） |
| `ADMIN_TOKEN` | 空 | 可选：脚本 / API 用的静态 Bearer Token（≥12 位随机串）；未设 `ADMIN_PASSWORD` 时兼作登录密码（用户名 `admin`），弱值在已设密码时自动禁用 |
| `MODEL_ROOT` | `/models` | 模型权重根目录，**容器内路径**；一般无需修改 |
| `HOST_MODEL_ROOT` | `./data/models` | 模型落盘的**宿主机目录**——想把模型存到别处改这个，而不是 `MODEL_ROOT` |
| `DATA_DIR` | `/data` | SQLite `app.db` 与设置，**容器内路径**（宿主机目录用 `HOST_DATA_DIR`，默认 `./data/app`） |
| `HF_ENDPOINT` | `https://hf-mirror.com` | HF 镜像地址 |
| `HF_TOKEN` | 空 | 拉取 gated 模型（镜像端点须支持透传） |
| `SWR_MIRROR` | `swr.cn-east-3.myhuaweicloud.com/sreyun` | 国内模型镜像（`<域名>/<命名空间>`）；`auto` 源与 Ollama 优先从这里下载已同步的模型，设为 `off` 关闭 |
| `VLLM_IMAGE` | `vllm/vllm-openai:latest` | vLLM 部署（及 `--profile vllm`）使用的镜像 |
| `DEPLOY_BIND` | `0.0.0.0` | 部署端口在宿主机上的监听地址 |
| `DEPLOY_PUBLIC_HOST` | 空 | 交付说明里的主机名 / IP（默认取浏览器地址） |
| `DEPLOY_READY_TIMEOUT` | `1800` | vLLM 模型加载超时（秒），超时判定部署失败并释放 GPU |
| `DEPLOY_HOST_MODEL_ROOT` | 自动 | 宿主机模型目录绝对路径（仅当自动识别失败时设置） |
| `MODELSCOPE_API_TOKEN` | 空 | 魔搭访问 Token |
| `ARIA2_RPC_URL` | `http://aria2:6800/jsonrpc` | aria2 控制面地址 |
| `ARIA2_RPC_SECRET` | `dlmodel` | 须与 aria2 服务一致，生产必改 |
| `DOWNLOAD_CONCURRENCY` | `2` | 同时下载任务数（运行中可在 API 热调 1–8） |
| `ARIA2_CONNECTIONS` | `16` | 单文件下载连接数 |
| `DOWNLOAD_RETRIES` | `3` | 瞬时 TLS / 网络错误额外重试次数（指数退避，0 = 不重试） |
| `VERIFY_DOWNLOADS` | `1` | 下载后按仓库记录的 SHA-256 校验 LFS 文件，不一致即删除并报错；`0` 关闭（省去一遍读盘） |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | 置于反向代理之后时填代理地址，认证限速才能按真实客户端 IP 计数（否则所有人共用代理这一个桶） |
| `OLLAMA_BASE_URL` | `http://ollama:11434` | Ollama 地址（profile 或远程） |
| `VLLM_BASE_URL` | `http://vllm:8000` | vLLM 地址（profile 或远程） |
| `VLLM_MODEL` | 空 | `--profile vllm` 使用的**具体已下载仓库路径** |
| `NOTIFY_DINGTALK_WEBHOOK` / `NOTIFY_FEISHU_WEBHOOK` / `NOTIFY_WECOM_WEBHOOK` | 空 | 群机器人 Webhook（UI 设置优先于环境变量） |
| `NOTIFY_ON_COMPLETED` / `NOTIFY_ON_FAILED` | `1` | 完成 / 失败推送开关 |
| `NOTIFY_ON_STARTED` / `NOTIFY_ON_CANCELLED` | `0` | 开始 / 取消推送开关 |
| `DLMODEL_IMAGE` | SWR `:latest` | 生产镜像；回滚时钉住 `:vX.Y.Z` |
| `ARIA2_IMAGE` | SWR 加速的 `p3terx/aria2-pro` | aria2 镜像（v0.4.1 起默认走 SWR 加速地址，免代理拉取） |
| `WEB_BIND` / `WEB_PORT` | `0.0.0.0` / `8080` | 生产 Web 绑定与端口 |
| `PUID` / `PGID` | `0` / `0` | aria2 运行身份；需与模型卷可写权限匹配 |

设置页（写 SQLite）中的 `HF_TOKEN` / `MODELSCOPE_API_TOKEN` 优先于同名环境变量，便于网页端热改。

<details>
<summary>数据与目录布局</summary>

| 主机路径 | 容器路径 | 用途 |
|----------|----------|------|
| `./data/models` | `/models`（`MODEL_ROOT`） | 模型权重，与 vLLM / Ollama 共享 |
| `./data/app` | `/data`（`DATA_DIR`） | SQLite `app.db`、设置 |
| `./data/aria2` | `/config` | aria2 配置、会话与 tracker 日志 |

> ⚠️ `MODEL_ROOT` 是容器内路径，`HOST_MODEL_ROOT` 才是宿主机目录。想把模型存到 `/mnt/big/models`，应设置 `HOST_MODEL_ROOT=/mnt/big/models`（`MODEL_ROOT` 保持 `/models`）。把宿主机路径写进 `MODEL_ROOT` **不会**改变保存位置——模型仍落在 `HOST_MODEL_ROOT`（默认 `./data/models`），web 启动日志会告警并给出应改的变量；Windows 路径（如 `D:\models`）写进 `MODEL_ROOT` 还会让 `docker compose up` 直接报错。v0.4.6 及更早版本中这种配置会让 aria2 下载的文件落进容器内部。

磁盘布局：vLLM / HF 落盘 `{MODEL_ROOT}/hf/<org>/<repo>/`；Ollama 由 Ollama 服务自行存储，使用 `--profile ollama` 时落盘 `{MODEL_ROOT}/ollama`（映射到 Ollama 容器 `/root/.ollama`），`OLLAMA_BASE_URL` 指向外部 Ollama 时则在该服务自己的目录。任务记录请在 UI 删除（清理终态仅删记录、不删已下载文件），或自行清理上述目录。

</details>

## API 概览

除 `GET /api/health` 与 `POST /api/auth/login` 外，所有端点均需 `Authorization: Bearer <令牌>`：令牌为登录返回的会话令牌，或静态 `ADMIN_TOKEN`。

```bash
TOKEN=$(curl -fsS -X POST http://127.0.0.1:8080/api/auth/login   -H 'Content-Type: application/json'   -d '{"username":"admin","password":"<你的密码>"}' | python -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/downloads
```

| 方法与路径 | 说明 |
|------------|------|
| `POST /api/downloads` | 新建任务。请求体 `{name, source: auto\|modelscope\|huggingface\|ollama, target: vllm\|ollama, revision?}`；同名同目标已有活跃任务（含 `paused`）时返回 `400` |
| `GET /api/downloads` | 任务列表（含 `progress_bytes` / `total_bytes` / `speed_bps`） |
| `GET /api/downloads/{id}` | 单个任务 |
| `POST /api/downloads/{id}/pause` | 暂停 `queued` / `running` 任务（`400` = 状态非法） |
| `POST /api/downloads/{id}/resume` | 恢复 `paused` 任务回队列 |
| `POST /api/downloads/{id}/cancel` | 取消（活跃态与 `paused` 均可） |
| `POST /api/downloads/{id}/retry` | 重试 `failed` / `cancelled` 任务，重入队列并从断点续传 |
| `DELETE /api/downloads/{id}` | 删除任务记录（终态与 `paused` 可删，仅删记录不动磁盘） |
| `POST /api/downloads/cleanup?status=…` | 批量清理终态记录（默认 `completed,cancelled,failed`） |
| `GET /api/downloads/{id}/events` | SSE 进度流（仅 Bearer 头，见[常见问题](#常见问题--故障排查)第 4 条） |
| `GET` / `PUT /api/settings` | 读写设置（Token / Webhook 脱敏回显，明文不回传；PUT 仅改非 `None` 字段） |
| `POST /api/settings/notify-test` | 推送测试消息 |
| `GET /api/models` · `DELETE /api/models/{id}` | 模型库扫描（路径 / 占用大小）与删除（**会删除磁盘上的模型目录**，任务记录删除则不动文件） |
| `GET /api/services/ollama/health` · `…/models` · `POST …/pull` | Ollama 健康、本地模型列表、拉取（tag 可覆盖；拉取返回 202 和任务 `id`，进度走下载任务接口） |
| `GET /api/services/vllm/health` · `…/launch-command` | vLLM 健康、启动命令生成 |
| `GET /api/deployments/capabilities` | 部署环境检查（Docker 是否可用、GPU 运行时、默认镜像、对外主机） |
| `GET` / `POST /api/deployments` | 部署列表（密钥脱敏）/ 新建部署（请求体 `{engine: vllm\|ollama, model, name?, port?, gpus?, served_name?, gpu_memory_utilization?, max_model_len?, dtype?, quantization?, tensor_parallel_size?, extra_args?, image?, trust_remote_code?, keep_alive?}`，返回 202 与完整 API Key） |
| `GET /api/deployments/{id}` | 部署详情（含完整 API Key） |
| `POST /api/deployments/{id}/start` · `…/stop` · `…/restart` · `DELETE /api/deployments/{id}` | 启动（按当前配置重建容器）/ 停止 / 重启 / 删除 |
| `GET /api/deployments/{id}/logs?tail=200` · `POST …/chat` | 容器日志 / 在线测试（`{messages, max_tokens?, temperature?}`，返回回复、耗时、tokens/s） |
| `POST /api/auth/login` | 用户名密码登录，返回 `{token, expires_at, username}`（失败 401，频繁失败 429） |
| `POST /api/auth/logout` | 退出登录：轮换会话密钥，所有已签发的会话令牌立即失效 |
| `POST /api/auth/verify` | 校验 Token |
| `GET /api/health` | 存活探针（免鉴权，供容器 healthcheck） |

队列并发热调：`PUT /api/settings` 改 `download_concurrency` 后由队列 `resize`（1–8）即时生效。

## 模型部署（下载 → 部署 → 交付）

下载完成后，在「部署」页（或模型库 / 已完成任务上的「部署」按钮）把模型一键发布为 **OpenAI 兼容 API**，并直接拿到交付给调用方的信息。

| 引擎 | 适用 | 运行方式 | 鉴权 |
|------|------|----------|------|
| **vLLM**（推荐生产） | 已下载的 HF 模型（模型库里的 `hf/组织/仓库`） | 每个部署一个独立 GPU 容器：只读挂载该模型目录、按需指定 GPU、自动分配端口（8001 起） | 每个部署自动生成独立 API Key（`sk-dlm-…`），vLLM 对 `/v1/*` 强制校验 |
| **Ollama** | Ollama 中已有的模型 | 共用 Ollama 服务，模型常驻显存（`keep_alive=-1`），Ollama 重启后自动重新加载 | 无（Ollama 不校验密钥，对外请置于网关之后） |

**启用 vLLM 部署**（一次性，Ollama 部署无需）：

```bash
# 宿主机需已装 NVIDIA 驱动 + NVIDIA Container Toolkit：
docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi   # 能看到显卡即可
echo "COMPOSE_FILE=docker-compose.yml:docker-compose.deploy.yml" >> .env     # Windows 主机用 ; 分隔
docker compose up -d
docker pull vllm/vllm-openai:latest   # 可选：预拉镜像（约 10 GB），首次部署即可秒起
```

`docker-compose.deploy.yml` 只做一件事：把 Docker socket 挂给 web，让 dlmodel 能创建 / 停止部署容器。dlmodel 会读取自身容器的挂载自动换算宿主机模型路径、并把部署容器接入同一网络，无需手填绝对路径。

**部署流程**：新建部署 → 选引擎与模型（GPU、端口、上下文长度、显存比例、量化、附加参数均有默认值，可不填）→ 状态依次为「等待启动 → 拉取镜像 → 启动中 → 运行中」。失败时任务卡片直接给出原因与处理建议（如显存不足、未装 NVIDIA Toolkit、端口占用、需要信任远程代码），「运行日志」可看容器输出。

**交付**：「交付与测试」→「交付信息」给出 Base URL、模型名、API Key 以及 curl / Python（openai SDK）/ 环境变量示例，「复制完整交付说明」可一键发给调用方；任何 OpenAI 兼容客户端（OpenAI SDK、LangChain、Dify、Open WebUI…）填这三项即可调用。「在线测试」直接在页面里发一条请求，显示回复、耗时与 tokens/s。

- 容器在模型就绪前不自动重启：启动崩溃会立即判定失败、释放 GPU 并给出原因（而不是在「启动中」里无限重启）；就绪后切换为 `restart: unless-stopped`，dlmodel 自身重启 / 升级不影响在线服务，升级时正在启动的部署会在重启后自动续上。状态每 10 秒与 Docker 对账（容器被手动停止 / 删除、健康检查连续失败都会如实显示），对账不会覆盖你刚做的停止 / 重启操作。
- 对外地址默认取浏览器访问的主机名；对外交付请在 `.env` 设置 `DEPLOY_PUBLIC_HOST`（如内网 IP / 域名），只想本机访问可设 `DEPLOY_BIND=127.0.0.1`。
- 新部署默认使用 `VLLM_IMAGE`（国内可改为 `swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:<标签>`），单个部署也可在高级参数里指定镜像。
- 已被部署的模型在模型库中无法删除（先删部署）；删除部署只删容器，不动模型文件。
- **安全**：Docker socket 等同宿主机 root 权限，启用后请务必使用强 `ADMIN_PASSWORD`、仅在可信网络开放 8080；附加参数中 `--api-key` / `--port` / `--model` 等由系统接管的参数会被拒绝，「信任远程代码」默认关闭。

## 部署与镜像

- **生产**：`docker compose up -d` —— 默认镜像 `swr.cn-east-3.myhuaweicloud.com/sreyun/dlmodel:latest`（含 aria2 镜像均已走 SWR 加速），`pull_policy: always` 每次 `up` 拉新；固定版本或回滚在 `.env` 钉 `DLMODEL_IMAGE=…:vX.Y.Z`
- **发布 CI**：推送 `v*` 标签触发 GitHub Actions「Build and push Huawei SWR」，同时更新 `:latest`；需配置 Secrets `HW_ACCESS_KEY` / `HW_SECRET_KEY`（可选 Variable `HW_SWR_NAMESPACE`，默认 `sreyun`），并预先在 [SWR 控制台](https://console.huaweicloud.com/swr)（华东-上海一）创建组织；手动重跑：Actions → Run workflow

### 可选推理服务

管理与下载不依赖推理服务，需要时再通过 Compose profile 启用（默认不启动）：

```bash
docker compose --profile ollama up -d      # 本机 API: http://127.0.0.1:11434
docker compose --profile vllm up -d        # OpenAI 兼容: http://127.0.0.1:8000，需 NVIDIA Container Toolkit
```

- `VLLM_MODEL` 必须填**已下载的具体仓库路径**（如 `/models/hf/Qwen/Qwen3-0.6B`，即任务卡片显示的落盘路径），不能是 `/models/hf` 根目录；下载完成后写入 `.env` 并 recreate `vllm`。vLLM 容器以与 web 相同的 `MODEL_ROOT` 路径挂载模型目录，UI 生成的启动命令可直接使用
- vLLM 镜像默认 `vllm/vllm-openai:latest` + `runtime: nvidia`，`HUGGING_FACE_HUB_TOKEN` 由 `HF_TOKEN` 透传。国内拉取慢时可在 `.env` 改用 SWR 同步好的镜像，例如 `VLLM_IMAGE=swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:v0.11.2`（可用标签见 [已同步清单](https://github.com/sreyun/docker-registry-mirrors/blob/main/IMAGES.md)）
- 使用 `--profile ollama` 时，Ollama 拉取的模型保存在宿主机 `{HOST_MODEL_ROOT}/ollama`（映射到容器 `/root/.ollama`），与下载页的 Ollama 源共用；`OLLAMA_BASE_URL` 指向外部 Ollama 时由该服务自行存储

## 常见问题 / 故障排查

**1. aria2 不可用 / 下载只有单流？**
RPC 失败时自动降级为单流 HTTP 续传（日志提示「aria2 不可用」），任务不会失败但仍会下载——多流不可用通常只有两种原因：**网络问题**或**权限不足**。默认 `PUID=0` / `PGID=0` 正是为规避共享卷写权限问题；宿主机目录权限过严时 aria2 无法写 `.aria2` 控制文件与模型卷，请保证容器用户可写 `./data/models` 与 `./data/aria2`。修复后重新下载，任务消息不再出现「aria2 不可用」即恢复；也可用 `docker compose ps` / `docker compose logs aria2` 确认 aria2 容器状态。

**2. HF 模型 401 / 403（gated）？**
在设置页或 `.env` 配置 `HF_TOKEN`（接受模型协议后到 HF 官网生成），并确认所用镜像端点支持 Token 透传（hf-mirror.com 支持）；ModelScope 独有模型优先用 `auto` 或显式 `modelscope` 源。

**3. 点了「继续」提示「目标目录仍有未结束的下载」？**
这是 ModelScope 的已知限制：其 `snapshot_download` 跑在阻塞线程中无法即时中断，暂停实现为「停止跟踪并落 `paused`」，后台线程真正结束后才释放目标目录。此时**立即恢复同一目标目录会被拒绝（409）以防并发双写损坏**——稍候片刻再点继续即可。其它来源（HF / aria2 / HTTP / Ollama）暂停后可立即恢复续传。

**4. SSE 端点存在但前端为什么用轮询？**
`GET /api/downloads/{id}/events` 仅接受请求头形式的 Bearer Token，而浏览器原生 `EventSource` 无法自定义请求头，故前端改用 1s（活跃）/ 4s（空闲）短轮询；如需实时推送可自行集成 `fetch` + ReadableStream。

**5. 端口被占用？**
改 `.env` 的 `WEB_PORT`（配合 `WEB_BIND` 可调绑定地址）后重新 `docker compose up -d`。

**6. 磁盘空间不足（No space left on device）？**
失败原因会透传到任务消息与推送通知。注意：**磁盘满与权限拒绝不自动重试**（重试无意义），清理空间后对失败任务点「重试」即可从断点续传。下载前可用 `df -h` 预估（大模型动辄数十 GB）。

**7. 重启容器后 running 中的任务哪去了？**
启动时队列会把所有 `queued` / `running` 任务统一停放回队列并重新调度（消息「服务重启后重新排队…」，优雅停机与 `docker compose down` 等硬停止都覆盖）；aria2 按在途传输恢复、HTTP / SDK 靠磁盘断点续传。`paused` 任务保持暂停状态不受重启影响，等你手动点「继续」。

**8. 任务反复失败想查原因？**
每个任务的状态消息（`message`）会显示失败原因或当前阶段（来源解析、回退、第几次重试），`GET /api/downloads/{id}` 可直接查看；服务端日志（`docker compose logs web`，JSON 格式）含带任务 ID 的完整时间线，Token 等敏感信息已脱敏。

**9. 下载显示完成，但在我期望的宿主机目录里找不到模型？**
几乎都是把**宿主机路径写进了 `MODEL_ROOT`**。`MODEL_ROOT` 是容器内路径（保持 `/models`），宿主机目录应设 `HOST_MODEL_ROOT`。
- **v0.4.7 起**：模型实际在 `HOST_MODEL_ROOT`（默认仓库下 `./data/models/hf/...`），去那里找即可；`docker compose logs web` 会有「MODEL_ROOT=… 是容器内路径」告警并给出正确写法。改好 `.env` 后把已下载目录移动到新的 `HOST_MODEL_ROOT` 下，再 `docker compose up -d --force-recreate`。
- **v0.4.6 及更早**：aria2 下载的文件会落进 aria2 容器内部。请在 `docker compose down` **之前**用 `docker compose cp aria2:<路径> ./`（HTTP / ModelScope 下载的用 `web:<路径>`）拷出，再升级并修正配置。v0.4.7 起即使挂载不一致，aria2 写错位置也会在任务日志提示并改用 HTTP 落盘，文件确实不存在时任务失败而不会误报完成。

**10. 如何把已下载的模型拷到别处？**
模型就在宿主机 `{HOST_MODEL_ROOT}/hf/<组织>/<仓库>/`（默认 `./data/models/hf/...`），任务「已完成」后直接 `cp -r` / `rsync -a` / `robocopy` 即可；目录中残留 `*.aria2` 文件说明该文件未下完。Ollama 模型为按 digest 存储的 blob，整体复制 `ollama/models/` 目录，或在目标机重新 `ollama pull`。

**11. 国内镜像（SWR）是什么？为什么有的模型没走它？**
[docker-registry-mirrors](https://github.com/sreyun/docker-registry-mirrors) 把 HuggingFace / Ollama 模型按需同步到华为云 SWR（上海）。`auto` 源会先查这里：已同步就从国内 CDN 下载（aria2 多连接，每个文件按清单 SHA-256 校验，可暂停续传），日志显示「使用国内镜像 …（提交 xxxx）」；未同步则自动改走魔搭 / HF 镜像，日志附带申请同步的链接，同步后下次即可加速。
- 镜像是**同步那一刻的快照**，不会自动跟随上游；需要最新提交时把版本（Revision）填为具体提交 sha，或显式选择 HF / 魔搭源（显式选源不会走国内镜像）。
- Ollama：仅在使用 `--profile ollama`（模型目录与 web 共享）时直接写入 Ollama 模型目录，写完通过 Ollama API 确认可见；指向外部 Ollama 时自动回退为 Ollama 自身拉取。
- 自建同步服务（Fork 后同步到自己的命名空间 / 仓库）时把 `SWR_MIRROR` 改为 `<域名>/<命名空间>`；走标准 Registry 匿名令牌流程，不绑定华为云。不需要时设 `SWR_MIRROR=off`。

**12. 安全提示**
- `ADMIN_PASSWORD`（或未设密码时的 `ADMIN_TOKEN`）为 `.env.example` 中的占位值或弱口令时服务**拒绝启动**；会话签名密钥保存在 `DATA_DIR/session.key`：点「退出」会轮换密钥，**所有浏览器的会话立即失效**；修改密码同样使全部会话失效；手动删除该文件需重启服务后生效；`ARIA2_RPC_SECRET` 为默认值时启动日志会告警，请改为唯一随机值（同一 Docker 网络内的容器可借 aria2 RPC 向模型卷写文件）。
- 配置 `HF_TOKEN` 后，Token 会随请求发往 `HF_ENDPOINT`（默认第三方镜像 hf-mirror.com）。若不信任该镜像，请把 `HF_ENDPOINT` 改为 `https://huggingface.co` 或仅在需要 gated 模型时临时配置 Token。
- 认证失败限速按客户端 IP 计数（登录与静态 `ADMIN_TOKEN` 受限；已登录的有效会话不受影响，不会被他人刷失败请求锁死）。置于反向代理之后请把 `FORWARDED_ALLOW_IPS` 设为代理地址，**切勿设为 `*`**（任何人都能伪造 X-Forwarded-For 绕过限速）。

## 路线图

以下为考虑中的方向（非承诺）：SSE 实时推送前端集成（`fetch` 流方案）、下载带宽限制、批量清单导入、定时清理策略、任务标签与分组。

## 贡献

欢迎 Issue 与 PR：提交请附带测试覆盖，行为变更请同步更新本文档及各语言版本（`README.en.md` / `README.ja.md` / `README.ru.md`）；commit message 遵循 Conventional Commits（`feat:` / `fix:` / `chore:`…）。

## 许可证

[MIT License](LICENSE) © 2026 sreyun
