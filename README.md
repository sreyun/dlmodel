# dlmodel

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)](backend/pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.4.8-green)](https://github.com/sreyun/dlmodel/tags)
[![CI](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml/badge.svg)](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml)
[![Image](https://img.shields.io/badge/image-Huawei%20SWR-orange)](#部署与镜像)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md) · [Русский](README.ru.md)

**dlmodel 是一个自托管的 LLM 模型下载与部署平台**：在网络受限的环境下，用国内镜像 + 多源回退 + aria2 多连接把 Hugging Face / ModelScope / Ollama 模型可靠地拉下来，Web UI 全程管理队列、断点与暂停恢复；下载完成一键部署为带 API Key 的 OpenAI 兼容服务，并生成可直接交付给调用方的地址、密钥与示例代码。

<!-- TODO: 此处插入界面截图/GIF（任务列表、下载进度、暂停恢复），建议路径 docs/screenshot.png，有真实图后替换下行：
     ![dlmodel 界面截图](docs/screenshot.png)
-->

## 功能特性

- 🔄 **多源自动回退** — `auto` 源优先使用**国内镜像**（已同步到华为云 SWR 的模型，国内 CDN 直连、逐文件 SHA-256 校验），其次 ModelScope、再回落 HF 镜像；Ollama 模型同样优先走国内镜像；每个源内部按 **aria2 多连接 → 单流 HTTP 断点续传 → 原生 SDK** 逐级降级，无需代理即可直连 hf-mirror.com / 魔搭
- ⏸️ **暂停 / 恢复 / 断点续传** — `paused` 是一等状态：安全停止网络流而非取消，保留任务、进度、已下载文件、断点与日志，恢复后续传（aria2 `continue` / HTTP `Range` / SDK `.temp` / Ollama 服务端缓存）
- 📊 **下载队列** — 多任务并发（1–8）、单文件多连接、进度 / 速率 / ETA（总大小由各源元数据自动测算，测不出时明确标注「总大小未知」而不是给一个假百分比）、失败重试、瞬时 TLS / 网络错误指数退避重试
- 🛡️ **优雅重启** — 停机时 `queued` / `running` 任务统一停放落库，下次启动自动重新排队并续传，升级 / 重启不丢任务
- 🔑 **用户名密码登录** — 登录后签发有时效的会话令牌（默认 7 天，改密码即全部失效）；常量时间比较 + 启动门禁（弱口令 / 示例占位值直接拒绝启动）+ 认证失败限速（429）；可选的静态 `ADMIN_TOKEN` 供脚本 / API 调用
- 🏢 **内网友好** — 设置页直接配置 HTTP 代理；支持客户自己的 Harbor 等私有镜像仓库（账号、自签名证书、HTTP）；DMZ 级联网关；离线包（OCI 布局，带 SHA-256 校验）进出物理隔离网；一键网络连通性自检，列出需放行的域名
- 🌏 **跨区域同步，覆盖全部类型** — HF 模型、Ollama 模型、容器镜像、GitHub Release 文件统一下载；国内源都不可用时自动经海外同步端中转（方案 A：GitHub Actions；方案 B：自建海外同步节点），与 docker-registry-mirrors 产物逐字节兼容
- 🚀 **一键部署与交付** — 已下载模型一键部署为 OpenAI 兼容 API：vLLM 独立 GPU 容器（独立 API Key、自动端口、健康监测、失败原因直给）或 Ollama 常驻显存；自动生成 Base URL / 密钥 / curl / Python 交付说明，页面内在线测试
- 🤖 **推理服务集成** — Compose profile 一键拉起 Ollama / vLLM；UI 内基于已下载模型路径生成 vLLM 启动命令（模型路径 + 端口，shell 安全引用），支持模型库扫描与 Ollama 本地模型列表 / 拉取
- 📱 **消息推送** — 钉钉 / 飞书 / 企业微信群机器人，按事件（开始 / 完成 / 失败 / 取消）开关，出站地址白名单校验，Token 脱敏回显
- 🗃️ **零外部依赖持久化** — 任务与设置存 SQLite（WAL），`docker compose up -d` 即完整部署，无数据库 / 消息队列 / Node 构建链

**技术栈**：FastAPI + uvicorn + httpx（async）· aria2 JSON-RPC · aiosqlite · hugging_face / modelscope SDK 兜底 · 免构建原生 JS SPA（除延迟加载的 Google Fonts 外无外部静态资源，离线时回退系统字体；CSP 仅放行该字体域名）

## 快速开始

### 前置条件

| 组件 | 版本 | 检查命令 |
|------|------|----------|
| Docker Engine | 20.10+ | `docker version` |
| Docker Compose 插件 | v2.24.4+（`env_file.required` / `!override` 需要） | `docker compose version` |
| NVIDIA 驱动 + [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) | 仅 vLLM 部署 / `--profile vllm` 需要 | `docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi` |

### 四步启动

**1. 获取代码**

```bash
git clone https://github.com/sreyun/dlmodel.git
cd dlmodel
cp .env.example .env
```

**2. 生成密钥并写入 `.env`**（用编辑器打开 `.env`，替换 `ADMIN_PASSWORD` 与 `ARIA2_RPC_SECRET` 两个占位值）

```bash
python -c "import secrets; print(secrets.token_urlsafe(16))"   # 运行两次，分别作为密码与 aria2 密钥
```

> 值里含 `$` 时请用单引号包住（`ADMIN_PASSWORD='pa$$word'`），否则会被 Compose 当作变量展开。

**3. 启动**

```bash
docker compose up -d
```

默认镜像来自华为云 SWR（国内直连）；仅当镜像命名空间为私有时才需先 `docker login swr.cn-east-3.myhuaweicloud.com`。

**4. 登录**：浏览器打开 `http://<服务器IP>:8080`，用 `ADMIN_USERNAME`（默认 `admin`）/ `ADMIN_PASSWORD` 登录。

之后的典型路径：「下载」页输入模型名（如 `Qwen/Qwen3-0.6B`，源选「自动」）→ 完成后在任务卡片或「模型库」点「部署」→ 在「部署」页拿到 API 地址与密钥（见[模型部署](#模型部署下载--部署--交付)）。

### 验证安装

```bash
docker compose ps                                  # web 应为 healthy，aria2 为 running
curl -fsS http://127.0.0.1:8080/api/health         # 返回 {"ok": true, ...}
docker compose logs web | grep -iE "warning|error" # 不应出现 MODEL_ROOT / ARIA2_RPC_SECRET 告警
```

Windows PowerShell 5.1 中请用 `curl.exe -fsS http://127.0.0.1:8080/api/health` 与 `docker compose logs web | Select-String -Pattern "warning|error"`。

下载一个小模型（如 `Qwen/Qwen3-0.6B`）走通全链路：完成后宿主机 `./data/models/hf/Qwen/Qwen3-0.6B/` 下应能看到权重文件（若改过 `HOST_MODEL_ROOT` 则在该目录下）。

> ⚠️ **安全**：
> - 默认 Web 监听 `0.0.0.0:8080`。`ADMIN_PASSWORD` 不足 8 位、命中弱口令表或仍是示例占位值时服务**拒绝启动**；暴露到公网前建议置于反向代理 / HTTPS 之后（明文 HTTP 下密码与会话令牌可被窃听）。
> - **Docker 发布的端口绕过 ufw / firewalld**：只需本机或反代访问时，在 `.env` 设 `WEB_BIND=127.0.0.1`（部署端口同理设 `DEPLOY_BIND=127.0.0.1`）。
> - `ARIA2_RPC_SECRET` 必须改为唯一值（同一 Docker 网络内的容器可借 aria2 RPC 向模型卷写文件）。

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
   ├─ 下载器：source auto → 国内镜像（SWR）⇁ ModelScope ⇁ HF 镜像；每个源 aria2 → HTTP Range → SDK 回退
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
| `VLLM_IMAGE` | `vllm/vllm-openai:v0.11.2` | vLLM 部署（及 `--profile vllm`）使用的镜像（已测试的基线版本；国内可用 SWR 地址，见[模型部署](#模型部署下载--部署--交付)） |
| `DEPLOY_BIND` | `0.0.0.0` | 部署端口在宿主机上的监听地址（Docker 端口绕过 ufw，仅本机用时设 `127.0.0.1`） |
| `DEPLOY_PUBLIC_HOST` | 空 | 交付说明里的主机名 / IP（默认取浏览器地址） |
| `DEPLOY_READY_TIMEOUT` | `1800` | vLLM 模型加载超时（秒），超时判定部署失败并释放 GPU |
| `DEPLOY_HOST_MODEL_ROOT` | 自动 | 宿主机模型目录绝对路径（仅当部署页提示无法识别自身容器 / 挂载时设置） |
| `DOCKER_HOST` | 挂载的 `/var/run/docker.sock` | 部署使用的 Docker 端点（`unix://…` 或 `tcp://…`） |
| `COMPOSE_FILE` / `COMPOSE_PATH_SEPARATOR` | 空 | 启用部署：`docker-compose.yml:docker-compose.deploy.yml` 与 `:`（见[模型部署](#模型部署下载--部署--交付)） |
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
| `HOST_DATA_DIR` / `HOST_ARIA2_DIR` | `./data/app` / `./data/aria2` | 数据库与 aria2 配置的宿主机目录 |
| `ARIA2_PUID` / `ARIA2_PGID` | `0` / `0` | aria2 运行身份；需与模型卷可写权限匹配 |
| `OLLAMA_IMAGE` / `OLLAMA_BIND` / `OLLAMA_PORT` | `ollama/ollama:latest` / `127.0.0.1` / `11434` | `--profile ollama` 的镜像、绑定与端口（Ollama 无鉴权，默认仅本机） |
| `VLLM_BIND` / `VLLM_PORT` / `VLLM_RUNTIME` | `127.0.0.1` / `8000` / `nvidia` | `--profile vllm` 的绑定、端口与容器运行时 |
| `SWR_MIRROR_USERNAME` / `SWR_MIRROR_PASSWORD` | 空 | 私有镜像仓库的拉取账号（Harbor robot 账号等）；公共 SWR 留空匿名拉取 |
| `SWR_MIRROR_CA_FILE` | 空 | 私有镜像仓库的自签名 CA 证书路径（容器内，如 `/data/harbor-ca.crt`）；`SWR_MIRROR` 以 `http://` 开头表示纯 HTTP 仓库 |
| `HTTPS_PROXY` / `NO_PROXY` | 空 | 出网代理（也可在设置页配置，设置页优先）；会同时透传给 Ollama 容器 |
| `SYNC_UPSTREAM_MIRROR` / `SYNC_UPSTREAM_USERNAME` / `SYNC_UPSTREAM_PASSWORD` | 空 | 同步节点的上游镜像（DMZ 级联网关：先从这里复制，再请上游同步，最后才走源站） |
| `SYNC_ORIGIN` | `1` | 同步节点是否允许直连源站；DMZ 不能出网时设 `0` |
| `SYNC_REGISTRY_CA_FILE` | 空 | 同步节点目标仓库（内网 Harbor）的自签名 CA；`SYNC_REGISTRY` 以 `http://` 开头表示纯 HTTP |
| `ROLE` | `edge` | `edge`：国内边缘节点（下载 / 部署 / 交付）；`sync`：海外同步节点（见[跨区域同步](#跨区域同步方案-a--b模型镜像与文件)） |
| `SYNC_BACKEND` | `off` | 边缘节点的同步后端：`github`（方案 A）/ `node`（方案 B）/ `off` |
| `SYNC_AUTO` / `SYNC_WAIT_HOURS` | `1` / `6` | 国内源都不可用时自动申请同步 / 下载最多等待同步的时长 |
| `SYNC_GITHUB_REPO` / `SYNC_GITHUB_TOKEN` / `SYNC_GITHUB_MODE` | `sreyun/docker-registry-mirrors` / 空 / `issue` | 方案 A：仓库、协作者 Token、触发方式（`issue` 或 `dispatch`） |
| `SYNC_NODE_URL` / `SYNC_NODE_TOKEN` | 空 | 方案 B：同步节点地址与其 `SYNC_API_TOKEN` |
| `SYNC_REGISTRY` | 同 `SWR_MIRROR` | 同步节点的目标仓库 `<域名>/<命名空间>` |
| `SYNC_REGISTRY_USERNAME` / `SYNC_REGISTRY_PASSWORD` 或 `SYNC_SWR_AK` / `SYNC_SWR_SK` | 空 | 同步节点的推送凭据（SWR 可用 AK/SK 自动换算登录） |
| `SYNC_SWR_MAKE_PUBLIC` / `SYNC_API_TOKEN` / `SYNC_HF_TOKEN` | `0` / 空 / 空 | 同步后设为公开 / 边缘节点访问同步节点的令牌 / 同步受限模型用的 HF Token |
| `SYNC_HF_MAX_GB` / `SYNC_FILE_MAX_GB` / `SYNC_IMAGE_MAX_GB` | `40` / `2` / `200` | 单次同步的大小上限 |
| `DEMO_MODE` | `0` | 演示模式：启动时重置为模拟数据（任务、模型库、部署），下载 / 部署 / 推送全部仿真、不访问外网，登录页提供「一键进入演示」（使用 `ADMIN_USERNAME` / `ADMIN_PASSWORD`，会公开显示），退出不影响其他访客；**仅用于对外演示，切勿用于生产** |
| `ALLOW_INSECURE_ADMIN` | `0` | 仅开发 / 测试：跳过弱口令启动门禁，**切勿在暴露的主机上开启** |

设置页（写 SQLite）中的 `HF_TOKEN` / `MODELSCOPE_API_TOKEN` 优先于同名环境变量，便于网页端热改。`NOTIFY_*`、`VERIFY_DOWNLOADS`、`FORWARDED_ALLOW_IPS`、`VLLM_MODEL`、`DEPLOY_HOST_MODEL_ROOT` 只通过 `.env` 传入（写在 shell 环境变量里不会生效）。

<details>
<summary>数据与目录布局</summary>

| 主机路径 | 容器路径 | 用途 |
|----------|----------|------|
| `./data/models` | `/models`（`MODEL_ROOT`） | 模型权重，与 vLLM / Ollama 共享 |
| `./data/app` | `/data`（`DATA_DIR`） | SQLite `app.db`、设置 |
| `./data/aria2` | `/config` | aria2 配置、会话与 tracker 日志 |

> ⚠️ `MODEL_ROOT` 是容器内路径，`HOST_MODEL_ROOT` 才是宿主机目录。想把模型存到 `/mnt/big/models`，应设置 `HOST_MODEL_ROOT=/mnt/big/models`（`MODEL_ROOT` 保持 `/models`）。把宿主机路径写进 `MODEL_ROOT` **不会**改变保存位置——模型仍落在 `HOST_MODEL_ROOT`（默认 `./data/models`），web 启动日志会告警并给出应改的变量；Windows 路径（如 `D:\models`）写进 `MODEL_ROOT` 还会让 `docker compose up` 直接报错。v0.4.6 及更早版本中这种配置会让 aria2 下载的文件落进容器内部。

磁盘布局：vLLM / HF 落盘 `{MODEL_ROOT}/hf/<org>/<repo>/`；Ollama 由 Ollama 服务自行存储，使用 `--profile ollama` 时落盘宿主机 `{HOST_MODEL_ROOT}/ollama`（映射到 Ollama 容器 `/root/.ollama`），`OLLAMA_BASE_URL` 指向外部 Ollama 时则在该服务自己的目录。任务记录请在 UI 删除（清理终态仅删记录、不删已下载文件），或自行清理上述目录。

</details>

## API 概览

除 `GET /api/health` 与 `POST /api/auth/login` 外，所有端点均需 `Authorization: Bearer <令牌>`：令牌为登录返回的会话令牌，或静态 `ADMIN_TOKEN`。

```bash
TOKEN=$(curl -fsS -X POST http://127.0.0.1:8080/api/auth/login   -H 'Content-Type: application/json'   -d '{"username":"admin","password":"<你的密码>"}' | python -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/downloads
```

| 方法与路径 | 说明 |
|------------|------|
| `POST /api/downloads` | 新建任务。请求体 `{name, source: auto\|modelscope\|huggingface\|ollama\|mirror\|origin, target: vllm\|ollama\|image\|file, revision?}`（`mirror` / `origin` 仅用于镜像与文件）；同名同目标已有活跃任务（含 `paused`）时返回 `400` |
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
| `GET /api/bundles` | 离线包文件与导出 / 导入任务 |
| `POST /api/bundles/export` / `POST /api/bundles/import` | 导出（`items`、`name`、`sync_missing`）/ 导入（`file`、`to`: `registry` / `local`） |
| `GET /api/bundles/files/{name}` · `POST …/{name}/link` · `DELETE …/{name}` | 查看内容 · 获取 10 分钟有效的下载链接 · 删除 |
| `POST /api/bundles/upload?name=` | 上传离线包（请求体为 tar；大文件建议直接拷贝到离线包目录） |
| `POST /api/settings/network-check` | 网络连通性自检（可带 `proxy_url` 先试用未保存的代理）；返回各项结果、建议与需放行的域名 |
| `GET /api/models` · `DELETE /api/models/{id}` | 模型库扫描（路径 / 占用大小）与删除（**会删除磁盘上的模型目录**，任务记录删除则不动文件） |
| `GET /api/services/ollama/health` · `…/models` · `POST …/pull` | Ollama 健康、本地模型列表、拉取（tag 可覆盖；拉取返回 202 和任务 `id`，进度走下载任务接口） |
| `GET /api/services/vllm/health` · `…/launch-command` | vLLM 健康、启动命令生成 |
| `GET /api/sync/capabilities` · `GET` / `POST /api/sync/jobs` | 同步角色与后端状态 / 同步记录 / 申请同步（`{kind: image\|ollama\|hf\|file, ref}`；同步节点上也接受 `SYNC_API_TOKEN`） |
| `GET /api/sync/jobs/{id}` · `POST …/refresh` · `POST …/cancel` · `DELETE …` | 查询 / 立即刷新远端状态 / 取消 / 删除记录 |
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
| **vLLM**（推荐生产） | 已下载的 HF 模型（模型库里的 `hf/组织/仓库`） | 每个部署一个独立 GPU 容器：只读挂载该模型目录、按需指定 GPU、自动分配端口（8001 起） | 每个部署自动生成独立 API Key（`sk-dlm-…`），**所有接口**（含 `/metrics`、`/tokenize` 等非 `/v1` 路由）都需携带，仅 `/health`、`/ping` 免鉴权 |
| **Ollama** | Ollama 中已有的模型 | 共用 Ollama 服务，模型常驻显存（`keep_alive=-1`），Ollama 重启后自动重新加载 | 无（Ollama 不校验密钥，对外请置于网关之后） |

**启用 vLLM 部署**（一次性，Ollama 部署无需）：

1. 确认宿主机 GPU 可被 Docker 使用：`docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi` 能看到显卡。
2. 用编辑器在 `.env` 末尾加两行（不要用 PowerShell 的 `>>` 追加，它会把文件写成 UTF-16）：
   ```ini
   COMPOSE_PATH_SEPARATOR=:
   COMPOSE_FILE=docker-compose.yml:docker-compose.deploy.yml
   ```
   `COMPOSE_PATH_SEPARATOR` 让同一行在 Linux / macOS / Windows 都生效；同时使用开发叠加文件时写三个：`docker-compose.yml:docker-compose.dev.yml:docker-compose.deploy.yml`。
3. `docker compose up -d`，然后确认：`docker compose config | grep docker.sock` 有输出，部署页不再提示「vLLM 部署未启用」。
4. 可选：预拉镜像（约 10 GB），首次部署即可秒起：`docker pull vllm/vllm-openai:v0.11.2`（国内：`docker pull swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:v0.11.2`，并在 `.env` 设 `VLLM_IMAGE` 为该地址）。

`docker-compose.deploy.yml` 只做一件事：把 Docker socket 挂给 web，让 dlmodel 能创建 / 停止部署容器。dlmodel 会读取自身容器的挂载自动换算宿主机模型路径、并把部署容器接入同一网络，无需手填绝对路径。

**部署流程**：新建部署 → 选引擎与模型（GPU、端口、上下文长度、显存比例、量化、附加参数均有默认值，可不填）→ 状态依次为「等待启动 → 拉取镜像 → 启动中 → 运行中」。失败时任务卡片直接给出原因与处理建议（如显存不足、未装 NVIDIA Toolkit、端口占用、需要信任远程代码），「运行日志」可看容器输出。

**交付**：「交付与测试」→「交付信息」给出 Base URL、模型名、API Key 以及 curl / Python（openai SDK）/ 环境变量示例，「复制完整交付说明」可一键发给调用方；任何 OpenAI 兼容客户端（OpenAI SDK、LangChain、Dify、Open WebUI…）填这三项即可调用。「在线测试」直接在页面里发一条请求，显示回复、耗时与 tokens/s。

- 容器在模型就绪前不自动重启：启动崩溃会立即判定失败、释放 GPU 并给出原因（而不是在「启动中」里无限重启）；就绪后切换为 `restart: unless-stopped`，dlmodel 自身重启 / 升级不影响在线服务，升级时正在启动的部署会在重启后自动续上。状态每 10 秒与 Docker 对账（容器被手动停止 / 删除、健康检查连续失败都会如实显示），对账不会覆盖你刚做的停止 / 重启操作。
- 对外地址默认取浏览器访问的主机名；对外交付请在 `.env` 设置 `DEPLOY_PUBLIC_HOST`（如内网 IP / 域名），只想本机访问可设 `DEPLOY_BIND=127.0.0.1`。部署端口从 8001 起自动分配，跨机器访问需在防火墙 / 安全组放行对应端口。Ollama 部署的地址是 Ollama 本身的端口（默认仅本机 `OLLAMA_BIND=127.0.0.1`，Ollama 无鉴权，对外需改绑定并加网关）。
- 新部署默认使用 `VLLM_IMAGE`（默认 `vllm/vllm-openai:v0.11.2`；国内可改为 `swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:v0.11.2`），单个部署也可在高级参数里指定镜像。vLLM 自带的 `--api-key` 只保护 `/v1/*`，dlmodel 会额外注入一个鉴权中间件（`--middleware`，文件位于 `{HOST_MODEL_ROOT}/.dlmodel/vllm_auth/`，只读挂载）把其余路由也保护起来；自选镜像需为支持 `vllm serve` 与 `--middleware` 的版本（约 v0.6 起）。
- 已被部署的模型在模型库中无法删除（先删部署）；删除部署只删容器，不动模型文件。
- **安全**：Docker socket 等同宿主机 root 权限，启用后请务必使用强 `ADMIN_PASSWORD`、仅在可信网络开放 8080；附加参数中 `--api-key` / `--port` / `--model` 等由系统接管的参数会被拒绝，「信任远程代码」默认关闭。

## 跨区域同步（方案 A + B）：模型、镜像与文件

dlmodel 现在覆盖 docker-registry-mirrors 的全部类型，并能在不同区域之间互补：**海外负责「拿得到」，国内负责「用得快」，镜像仓库在中间负责「存得住、可校验」。**

```
海外（直连源站）                          镜像仓库（SWR / Harbor / ACR…）              国内（离用户和 GPU 近）
方案 A：GitHub Actions 工作流  ─┐                                                  ┌─ dlmodel（ROLE=edge）
方案 B：dlmodel（ROLE=sync）    ─┴─► 推送：镜像 · Ollama · HF 模型 · Release 文件 ─►─┤  下载 · 部署 · 交付
                                                                                   └─ swr-mirror CLI / curl 脚本
```

| 类型 | 下载页选择 | 来源顺序（「自动」） | 国内落地位置 |
|------|-----------|--------------------|-------------|
| HF 模型 | HF 模型 | 国内镜像 → 魔搭 → HF 镜像 → **海外中转** | `{HOST_MODEL_ROOT}/hf/<组织>/<模型>` |
| Ollama 模型 | Ollama 模型 | 国内镜像 → Ollama 官方库 → **海外中转**（需 `--profile ollama`） | Ollama 模型目录 |
| 容器镜像 | 容器镜像 | 国内镜像 → **海外中转** → 源站（需启用 Docker socket） | 本机 Docker，并以原名打标签（`docker run nginx:1.27` 照常可用） |
| Release 文件 | Release 文件 | 国内镜像 → **海外中转** → GitHub | `{HOST_MODEL_ROOT}/files/github.com/<用户>/<仓库>/<标签>/<文件>` |

「海外中转」= 国内源都不可用时，dlmodel 自动向海外同步端申请同步，任务卡片显示「海外同步中 63%…」，同步完成后自动从国内镜像下载。也可以在「同步」页手动申请（提前预热），同步完成的记录可一键下载。镜像仓库是唯一事实来源：只有内容真的出现在仓库里，才算同步成功。

**方案 A：复用 GitHub Actions（零服务器）**——国内 dlmodel 的 `.env`：

```ini
SYNC_BACKEND=github
SYNC_GITHUB_REPO=sreyun/docker-registry-mirrors   # 或你 Fork 的仓库
SYNC_GITHUB_TOKEN=github_pat_xxx                  # 该仓库协作者的细粒度 Token：Issues 读写
# SYNC_GITHUB_MODE=dispatch                       # 改用 workflow_dispatch（Token 还需 Actions 读写）
```

默认以「带标签的 issue」触发（与仓库的 issue 模板完全一致），状态从 issue 标签读取。Token 账号必须是仓库协作者：否则 GitHub 会丢弃标签、工作流不会触发（dlmodel 会直接报出这个原因）。受 Actions 限制：单次 6 小时、HF 模型默认 ≤ 40 GB、文件 ≤ 2 GiB。

**方案 B：自建海外同步节点（无时长 / 磁盘限制，可审计）**

1. 在海外服务器上：`cp .env.example .env`，填写「Sync node」一节，然后 `docker compose -f docker-compose.sync.yml up -d`：
   ```ini
   ADMIN_PASSWORD=<强密码>
   SYNC_REGISTRY=swr.cn-east-3.myhuaweicloud.com/<命名空间>
   SYNC_SWR_AK=<仅有 SWR 权限的子用户 AK>       # 或 SYNC_REGISTRY_USERNAME / SYNC_REGISTRY_PASSWORD
   SYNC_SWR_SK=<SK>
   SYNC_SWR_MAKE_PUBLIC=1                       # 同步后设为公开，国内可匿名下载
   SYNC_API_TOKEN=<≥16 位随机串>
   ```
   用反向代理加上 HTTPS 后对外提供（默认只监听 `127.0.0.1:8090`）。
2. 国内 dlmodel 的 `.env`：`SYNC_BACKEND=node`、`SYNC_NODE_URL=https://<同步节点>`、`SYNC_NODE_TOKEN=<上面的 SYNC_API_TOKEN>`，并确保 `SWR_MIRROR` 与同步节点的 `SYNC_REGISTRY` 指向同一个仓库。

同步节点用 Python 原生实现了 docker-registry-mirrors 的全部同步能力，产物逐字节兼容（同一套命名规则，`tests/test_sync_refs.py` 直接复用其 Go 测试用例）：

- **容器镜像 / Ollama 模型**：保留摘要，多架构全部复制，目标已是最新时跳过。
- **HF 模型**：逐文件流式上传并校验 sha256，已上传的文件自动跳过，重试即续传。输出 `application/vnd.sreyun.hf-model.v1` 清单，打提交和分支两个标签。
- **Release 文件**：单层 `application/vnd.sreyun.file.v1` 制品，记录来源地址，同一地址直接复用。

**安全边界**：推送凭据只放在同步端（方案 A 在 Actions 的单个步骤里，方案 B 在海外节点上）。国内边缘节点只有匿名拉取权限和一个只能访问 `/api/sync/*` 的令牌。同步内容设为公开后任何人都能下载，请只同步许可证允许再分发的内容；受限（gated）HF 模型默认拒绝同步，除非给同步节点配置了已获授权的 `SYNC_HF_TOKEN`。

## 内网部署：代理、私有镜像仓库与连通性自检

客户内网往往访问不了 GitHub、Hugging Face，甚至完全不能出网。dlmodel 的 edge 端本来就不需要直接访问这些源站，它只要能连上**镜像仓库**，以及（可选的）**同步后端**或**代理**。下表按网络条件给出做法：

| 客户网络 | 做法 |
|---|---|
| 能上国内公网，海外源站不通 | 默认的国内镜像即可；缺少的内容用方案 B 同步节点补，或在设置页配置代理 |
| 只能经 HTTP 代理出网 | 在 **设置 → 网络与代理** 填代理地址，保存即生效；没有同步节点也能直接从源站下载 |
| 只能访问内网 / DMZ | 把 `SWR_MIRROR` 指向客户内网的 Harbor（或 SWR 企业版、registry:2），在 DMZ 放一台**级联网关**自动补齐（见下） |
| 完全物理隔离 | 用**离线包**：在外网导出，拷贝进隔离网后导入（见下） |

**代理**（设置 → 网络与代理）：
- 只支持 HTTP 代理，可带 `用户名:密码@`。Clash、V2Ray、Squid 都提供 HTTP 端口。
- 代理范围有两种：「全部外网请求」，适合只能经代理出网的环境；「仅海外源站」，国内镜像、魔搭、HF 镜像仍然直连，速度更快。
- 本服务的 aria2、Ollama、vLLM 和内网镜像仓库始终直连。aria2 的下载也会走代理（按每个任务下发）。
- 两类拉取由其他进程执行，不经过这个设置：容器镜像（Docker 守护进程）和 Ollama 官方源（Ollama 服务）。它们需要各自配置代理：在 `.env` 写 `HTTPS_PROXY`，compose 会透传给 Ollama 容器；Docker 守护进程用 systemd 或 `daemon.json` 配置。
- 也可以只在 `.env` 里设置 `HTTPS_PROXY` / `NO_PROXY`。设置页的值优先，清除后回到环境变量里的值。

**私有镜像仓库**：
- `SWR_MIRROR=harbor.corp/mirror`；纯 HTTP 仓库写成 `http://harbor.corp:8080/mirror`。
- 账号：`SWR_MIRROR_USERNAME` / `SWR_MIRROR_PASSWORD`（建议用只读的 robot 账号）。
- 自签名证书：`SWR_MIRROR_CA_FILE`，把证书放进 `HOST_DATA_DIR` 后填 `/data/xxx.crt`。设置后，镜像仓库的下载改用内置 HTTP 下载器，因为 aria2 容器看不到这个证书。
- 容器镜像由 Docker 守护进程拉取：账号会随每次拉取附带（不写入守护进程）；HTTP 仓库要加进 `insecure-registries`，自签名证书要放到 `/etc/docker/certs.d/<仓库>/ca.crt`。
- 产物格式与 docker-registry-mirrors 完全一致，所以可以用方案 B 节点或任意 OCI 复制工具（skopeo、regctl、Harbor 复制规则）把公网镜像同步进内网仓库。

**DMZ 级联网关**（内网只能访问 DMZ 时）：
- 在 DMZ 放一台同步节点（`docker-compose.sync.yml`，`ROLE=sync`），写入客户内网的 Harbor：`SYNC_REGISTRY=http://harbor.corp:8080/mirror` 加推送账号；自签名证书用 `SYNC_REGISTRY_CA_FILE`。
- 设 `SYNC_UPSTREAM_MIRROR=swr.cn-east-3.myhuaweicloud.com/sreyun`。网关依次尝试：
  1. 上游镜像已有：直接复制进 Harbor（四种类型通用，保留摘要，HF 快照同时打上提交号标签）；
  2. Harbor 已有：直接完成；
  3. 在网关上配置了 `SYNC_BACKEND`（方案 A 或海外同步节点）：先请上游同步，等上游镜像出现后再复制；
  4. 源站直连（经代理或 DMZ 自身网络）；DMZ 不能出网时设 `SYNC_ORIGIN=0` 关闭这一步。
- 内网 dlmodel 设 `SWR_MIRROR=<Harbor>`（加拉取账号）、`SYNC_BACKEND=node`、`SYNC_NODE_URL=<网关>`、`SYNC_NODE_TOKEN=<网关的 SYNC_API_TOKEN>`。内网下载缺内容时会自动经网关补齐，全程只访问 DMZ。
- 网关的「同步」页会显示当前的级联顺序。

**离线包**（完全物理隔离的环境，「离线包」页）：
- **导出**：在能访问镜像仓库的 dlmodel 上（国内 edge、DMZ 网关或海外节点都可以）选好要带走的内容，四种类型可以混在一起，生成一个 `.tar`。镜像仓库里没有的内容，勾选后会先申请同步，同步完成再导出。
- **格式**：标准的 OCI 镜像布局（`oci-layout`、`index.json`、`blobs/sha256/…`），另附 `dlmodel-bundle.json` 说明清单。oras、skopeo、crane 等工具也能直接读取。
- **搬运**：文件保存在 `{HOST_MODEL_ROOT}/bundles/`，可以在页面下载。大文件建议直接用移动硬盘或摆渡机拷贝到隔离网同一目录；小文件也可以在页面上传。
- **导入**：每个文件边读边校验 SHA-256，校验失败的条目不会写入。可选导入位置：
  - **推送到镜像仓库**（`SWR_MIRROR` 指向的内网 Harbor，账号需要推送权限）：内网所有 dlmodel 照常下载，HF 快照会同时打上提交号标签；
  - **写入本机**：HF 模型写入 `hf/<org>/<model>`，Release 文件写入 `files/…`，Ollama 模型写入 Ollama 模型目录；容器镜像按本机架构选出对应平台，通过 `docker load` 导入并恢复原名。
- 一次只运行一个导出或导入任务（大量磁盘读写）。服务重启会中断进行中的任务，需要重新发起。

**连通性自检**（设置 → 网络与代理 → 检测网络连通性）：
- 逐项检测镜像仓库（含账号验证）、同步后端、魔搭、HF 镜像、HF 官方、Ollama 官方、GitHub，以及本机的 aria2、Ollama、Docker。
- 失败原因用中文说明（域名解析失败、被防火墙拦截、代理拒绝、证书问题、账号错误），并给出建议。
- 列出当前配置下防火墙需要放行的域名，可一键复制。
- 代理框里填了新地址但还没保存时，会先用它检测，不会保存。

## 部署与镜像

- **生产**：`docker compose up -d` —— 默认镜像 `swr.cn-east-3.myhuaweicloud.com/sreyun/dlmodel:latest`（含 aria2 镜像均已走 SWR 加速），`pull_policy: missing`：本地已有镜像就不再拉取，改 `.env` 后 `up` 不会悄悄升级。
- **升级**：`docker compose pull && docker compose up -d`；固定版本或回滚在 `.env` 钉 `DLMODEL_IMAGE=…:vX.Y.Z`（如 `v0.4.8`）。
- **发布 CI**：推送 `v*` 标签触发 GitHub Actions「Build and push Huawei SWR」，同时更新 `:latest`；需配置 Secrets `HW_ACCESS_KEY` / `HW_SECRET_KEY`（可选 Variable `HW_SWR_NAMESPACE`，默认 `sreyun`），并预先在 [SWR 控制台](https://console.huaweicloud.com/swr)（华东-上海一）创建组织；手动重跑：Actions → Run workflow

### 可选推理服务

管理与下载不依赖推理服务，需要时再通过 Compose profile 启用（默认不启动）：

```bash
docker compose --profile ollama up -d      # 本机 API: http://127.0.0.1:11434
docker compose --profile vllm up -d        # OpenAI 兼容: http://127.0.0.1:8000，需 NVIDIA Container Toolkit
```

- `VLLM_MODEL` 必须填**已下载的具体仓库路径**（如 `/models/hf/Qwen/Qwen3-0.6B`，即任务卡片显示的落盘路径），不能是 `/models/hf` 根目录；下载完成后写入 `.env` 并 recreate `vllm`。vLLM 容器以与 web 相同的 `MODEL_ROOT` 路径挂载模型目录，UI 生成的启动命令可直接使用
- vLLM 镜像默认 `vllm/vllm-openai:v0.11.2` + `runtime: nvidia` + `shm_size: 8g`，`HUGGING_FACE_HUB_TOKEN` 由 `HF_TOKEN` 透传。国内拉取慢时可在 `.env` 改用 SWR 同步好的镜像，例如 `VLLM_IMAGE=swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:v0.11.2`（可用标签见 [已同步清单](https://github.com/sreyun/docker-registry-mirrors/blob/main/IMAGES.md)）
- 使用 `--profile ollama` 时，Ollama 拉取的模型保存在宿主机 `{HOST_MODEL_ROOT}/ollama`（映射到容器 `/root/.ollama`），与下载页的 Ollama 源共用；`OLLAMA_BASE_URL` 指向外部 Ollama 时由该服务自行存储

## 常见问题 / 故障排查

**1. aria2 不可用 / 下载只有单流？**
RPC 失败时自动降级为单流 HTTP 续传（日志提示「aria2 不可用」），任务不会失败但仍会下载——多流不可用通常只有两种原因：**网络问题**或**权限不足**。默认 `ARIA2_PUID=0` / `ARIA2_PGID=0` 正是为规避共享卷写权限问题；宿主机目录权限过严时 aria2 无法写 `.aria2` 控制文件与模型卷，请保证容器用户可写 `./data/models` 与 `./data/aria2`。修复后重新下载，任务消息不再出现「aria2 不可用」即恢复；也可用 `docker compose ps` / `docker compose logs aria2` 确认 aria2 容器状态。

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
每个任务的状态消息（`message`）会显示失败原因或当前阶段（来源解析、回退、第几次重试），`GET /api/downloads/{id}` 可直接查看；服务端日志（`docker compose logs web`）含带任务 ID 的完整时间线，Token 等敏感信息已脱敏。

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

**12. web 容器反复重启 / 打不开页面？**
`docker compose logs web` 查看原因：最常见的是 `ADMIN_PASSWORD` 仍是占位值、不足 8 位或是常见弱口令（服务拒绝启动），改 `.env` 后 `docker compose up -d`。其次是端口冲突（见第 5 条）或 `MODEL_ROOT` 写成了 Windows 路径（见第 9 条）。

**13. 部署失败：`could not select device driver "nvidia"` / `unknown runtime: nvidia` / 容器内看不到 GPU？**
宿主机未正确安装 NVIDIA Container Toolkit。安装后执行 `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`，再用前置条件里的 `nvidia-smi` 容器验证；部署卡片会直接显示这类原因。显存不足（OOM）时调低「显存占用比例」或「最大上下文长度」，或增加 GPU。

**14. 部署页提示「vLLM 部署未启用 / 未挂载 Docker socket」或「无法识别 dlmodel 自身容器」？**
- 未挂载：`COMPOSE_FILE` 没生效。确认 `.env` 里两行都在（见[模型部署](#模型部署下载--部署--交付)），`docker compose config | grep docker.sock` 应有输出，然后 `docker compose up -d`。Rootless Docker / Podman 的 socket 路径不同，需改 `docker-compose.deploy.yml` 中的挂载源。
- 无法识别自身容器：通常是给 web 设置了自定义 `hostname`。在 `.env` 设置 `DEPLOY_HOST_MODEL_ROOT=<宿主机上 HOST_MODEL_ROOT 的绝对路径>` 即可。

**15. 部署就绪了，但调用方连不上？**
依次检查：交付地址里的主机名是否是调用方能访问的地址（否则设 `DEPLOY_PUBLIC_HOST`）；`DEPLOY_BIND` 是否为 `127.0.0.1`；防火墙 / 安全组是否放行部署端口（8001 起）；请求是否带了 `Authorization: Bearer <API Key>`（所有接口都需要，`/health`、`/ping` 除外）。8001–8099 用完时在高级参数里手动指定端口。

**16. 镜像拉取慢 / 离线环境无法 `up`？**
dlmodel 与 aria2 默认走华为云 SWR；vLLM 镜像可改用 SWR 地址（见第 11 条与配置表）。离线或镜像仓库不可达时，本地已有镜像即可启动：`docker compose up -d --pull never`。

**17. 暂停后再继续，aria2 下载的大文件从头开始？**
默认 aria2 镜像（`p3terx/aria2-pro`）的 `script.conf` 可能开启了「删除正在下载任务时删除文件」（`delete-on-removed=true`），而 dlmodel 暂停 / 取消时会从 aria2 移除任务。若遇到此现象，把宿主机 `{HOST_ARIA2_DIR}/script.conf`（默认 `./data/aria2/script.conf`）中的 `delete-on-removed` 改为 `false` 后 `docker compose restart aria2`。

**18. 安全提示**
- `ADMIN_PASSWORD`（或未设密码时的 `ADMIN_TOKEN`）为 `.env.example` 中的占位值或弱口令时服务**拒绝启动**；会话签名密钥保存在 `DATA_DIR/session.key`：点「退出」会轮换密钥，**所有浏览器的会话立即失效**；修改密码同样使全部会话失效；手动删除该文件需重启服务后生效；`ARIA2_RPC_SECRET` 为默认值时启动日志会告警，请改为唯一随机值（同一 Docker 网络内的容器可借 aria2 RPC 向模型卷写文件）。
- 配置 `HF_TOKEN` 后，Token 会随请求发往 `HF_ENDPOINT`（默认第三方镜像 hf-mirror.com），启动日志会对此告警。若不信任该镜像，请把 `HF_ENDPOINT` 改为 `https://huggingface.co` 或仅在需要 gated 模型时临时配置 Token。
- 启用部署（挂载 Docker socket）后，能登录 dlmodel 的人就能在宿主机上创建容器：务必使用强 `ADMIN_PASSWORD`，并只在可信网络开放 8080。
- 认证失败限速按客户端 IP 计数（登录与静态 `ADMIN_TOKEN` 受限；已登录的有效会话不受影响，不会被他人刷失败请求锁死）。置于反向代理之后请把 `FORWARDED_ALLOW_IPS` 设为代理地址，**切勿设为 `*`**（任何人都能伪造 X-Forwarded-For 绕过限速）。

## 路线图

以下为考虑中的方向（非承诺）：SSE 实时推送前端集成（`fetch` 流方案）、下载带宽限制、批量清单导入、定时清理策略、任务标签与分组。

## 贡献

欢迎 Issue 与 PR：提交请附带测试覆盖，行为变更请同步更新本文档及各语言版本（`README.en.md` / `README.ja.md` / `README.ru.md`）；commit message 遵循 Conventional Commits（`feat:` / `fix:` / `chore:`…）。

## 许可证

[MIT License](LICENSE) © 2026 sreyun
