# dlmodel

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)](backend/pyproject.toml)
[![Release](https://img.shields.io/badge/release-v0.4.8-green)](https://github.com/sreyun/dlmodel/tags)
[![CI](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml/badge.svg)](https://github.com/sreyun/dlmodel/actions/workflows/ci.yml)
[![Image](https://img.shields.io/badge/image-Huawei%20SWR-orange)](#デプロイとイメージ)

[简体中文](README.md) · [English](README.en.md) · **日本語** · [Русский](README.ru.md)

**dlmodel はセルフホスト型の LLM モデル重みダウンロードマネージャです**：ネットワークが制限された環境でも、マルチソースフォールバック + aria2 並列接続により ModelScope / Hugging Face のモデルを確実に取得し、vLLM レイアウトでディスクに保存します。Web UI でキュー・続き取り・一時停止／再開を一元管理し、ダウンロード完了後は vLLM / Ollama 推論へ直行できます。

<!-- TODO: UI スクリーンショット/GIF（タスク一覧、進捗、一時停止/再開）を挿入。推奨パス docs/screenshot.png -->

## 特徴

- 🔄 **マルチソース自動フォールバック** — `auto` ソースは ModelScope を先に試し、HF ミラーへフォールバック。各ソース内では **aria2 並列 → 単一ストリーム HTTP 続き取り → ネイティブ SDK** の順に段階的に降格し、プロキシなしで hf-mirror.com / ModelScope に直接接続できます
- ⏸️ **一時停止 / 再開 / 続き取り** — `paused` は第一級の状態です。取消ではなくネットワークストリームの安全な停止であり、タスク記録・進捗・ダウンロード済みファイル・ブレークポイント・ログを保持。再開すれば続きから取得します（aria2 `continue` / HTTP `Range` / SDK `.temp` / Ollama サーバー側キャッシュ）
- 📊 **ダウンロードキュー** — 複数タスク同時実行（1–8）、1 ファイル複数接続、進捗 / 速度 / ETA（合計サイズは各ソースのメタデータから算出し、算出できない場合は偽のパーセンテージではなく「不明」と明示）、失敗時のリトライ、一時的な TLS/ネットワークエラーに対する指数バックオフ・リトライ
- 🛡️ **グレースフル再起動** — 停止時に `queued` / `running` タスクを SQLite に退避し、次回起動時に自動で再キュー・続き取り。アップグレードや再起動でタスクを失いません
- 🔑 **Bearer トークン認証** — 定数時間比較 + 起動ゲート（短すぎる / 弱いパスワードのトークンは起動を拒否）+ 認証失敗のレート制限（429）
- 🤖 **推論サービス統合** — Compose プロファイルで Ollama / vLLM をワンコマースタート。UI はダウンロード済みモデルパスから vLLM 起動コマンドを生成（パス + ポート、シェル安全なクォート）。モデルライブラリスキャン、Ollama ローカルモデル一覧 / プルに対応
- 📱 **チャットボット通知** — DingTalk / Feishu（Lark）/ WeCom グループボット。イベント別の ON/OFF、送信先ホストの許可リスト検証、トークンのマスク表示
- 🗃️ **外部依存ゼロ** — タスクと設定は SQLite（WAL）に永続化。`docker compose up -d` だけで完全デプロイ（DB・メッセージキュー・Node ビルドチェーン不要）

**技術スタック**：FastAPI + uvicorn + httpx（async）· aria2 JSON-RPC · aiosqlite · huggingface_hub / modelscope SDK フォールバック · ビルド不要のネイティブ JS SPA（遅延読み込みの Google Fonts 以外に外部静的アセットなし、オフライン時はシステムフォントにフォールバック。CSP はそのフォント配信元のみ許可）

## クイックスタート

Linux / macOS / Windows 対応。

```bash
# 1. クローン
git clone https://github.com/sreyun/dlmodel.git
cd dlmodel

# 2. 設定（重要：.env で ADMIN_USERNAME と強い ADMIN_PASSWORD を設定）
cp .env.example .env        # Windows PowerShell: Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"   # 強いトークンを生成して .env に記載

# 3. 起動（Huawei SWR 加速イメージを既定で使用。SWR 組織が非公開の場合は先に
#    docker login swr.cn-east-3.myhuaweicloud.com を実行）
docker compose up -d

# 4. ブラウザで ADMIN_USERNAME / ADMIN_PASSWORD でログイン
#    http://<サーバーIP>:8080
```

ログイン後、ダウンロードタスクを作成（ソース `auto`、ターゲット `vLLM`）。完了するとタスクカードに保存パスが表示され（モデルライブラリページでも確認可）、vLLM / Ollama でそのままロードできます。

> ⚠️ **セキュリティ**：既定では `0.0.0.0:8080` にバインドされます。公開前に必ず `.env` で強い `ADMIN_PASSWORD` を設定してください（8 文字未満・弱いパスワード・プレースホルダーの場合は**起動を拒否**します）。リバースプロキシ / HTTPS 配下に置くことを推奨します。`ARIA2_RPC_SECRET` も一意な値に変更してください。

## アーキテクチャ

```
ブラウザ SPA (frontend/, ビルド不要ネイティブ JS, 短周期ポーリング)
   │  Bearer トークン
   ▼
FastAPI ルート ── /api/downloads* /api/settings /api/models /api/services/* /api/health
   │
   ├─ DownloadQueue：asyncio ワーカープール（同時数 1–8）、ステートマシン
   │     queued → running → completed | failed | cancelled
   │        ▲ 一時停止（ストリームを安全に停止、進捗/ブレークポイントを保持）
   │        └────── paused ◄─────┘──► 再開 → queued に戻り続き取り
   │
   ├─ ダウンローダ：source auto → ModelScope ⇁ HF ミラー；各ソース aria2 → HTTP Range → SDK
   ├─ 制御面：cancel / pause は協調停止（on_progress / on_log でシグナル検査、
   │           リトライやフォールバックに飲み込まれない）
   ├─ aria2 コンテナ（JSON-RPC、1 ファイル 16 接続、.aria2 制御ファイルで続き取り）
   └─ SQLite (WAL)：tasks + settings；停止時に queued/running を退避し起動時に再キュー
ボリューム：./data/models（重み、vLLM/Ollama と共有）· ./data/app（DB）· ./data/aria2
```

状態の整合性は CAS 更新（`UPDATE … WHERE status IN (…)`）で収束します：queued と running の間での一時停止 / 再開 / 取消のあらゆる競合でも、成立するのは一方のみ。ワーカーは報告前に所有権を再確認するため、取消済みタスクが状態を上書きすることはありません。終了状態と一時停止ではメモリ上の管理情報（取消/一時停止フラグ、aria2 gid マップ、通知重複排除セット）を統一解放し、長期稼働でもリークしません。

## 設定リファレンス

すべての設定はリポジトリ直下の `.env` で提供します（括弧内は既定値）：

| 変数 | 既定値 | 説明 |
|------|--------|------|
| `ADMIN_USERNAME` | `admin` | Web ログインのユーザー名 |
| `ADMIN_PASSWORD` | 空 | Web ログインのパスワード（**必須**、8 文字以上。弱い値・プレースホルダーは起動拒否。変更すると全セッション失効） |
| `SESSION_TTL_HOURS` | `168` | ログインセッションの有効期間（時間） |
| `ADMIN_TOKEN` | 空 | 任意：スクリプト / API 用の静的 Bearer トークン（12 文字以上）。`ADMIN_PASSWORD` 未設定時はログインパスワードを兼ねる（ユーザー `admin`） |
| `MODEL_ROOT` | `/models` | モデル重みのルート（**コンテナ内パス**、通常は変更不要） |
| `HOST_MODEL_ROOT` | `./data/models` | モデルを保存する**ホスト側ディレクトリ**（保存先を変えるならこちら） |
| `DATA_DIR` | `/data` | SQLite `app.db` と設定（compose: `./data/app`） |
| `HF_ENDPOINT` | `https://hf-mirror.com` | HF ミラーのエンドポイント |
| `HF_TOKEN` | 空 | gated モデル用（ミラー側でトークン透過が必要） |
| `SWR_MIRROR` | `swr.cn-east-3.myhuaweicloud.com/sreyun` | 中国国内のモデルミラー `<レジストリ>/<名前空間>`。`auto` と Ollama は同期済みモデルをここから優先取得。`off` で無効 |
| `MODELSCOPE_API_TOKEN` | 空 | ModelScope アクセストークン |
| `ARIA2_RPC_URL` | `http://aria2:6800/jsonrpc` | aria2 制御面アドレス |
| `ARIA2_RPC_SECRET` | `dlmodel` | aria2 サービスと一致させること。本番では必須変更 |
| `DOWNLOAD_CONCURRENCY` | `2` | 同時ダウンロードタスク数（API 経由で 1–8 にホット調整可） |
| `ARIA2_CONNECTIONS` | `16` | 1 ファイルあたりの接続数 |
| `DOWNLOAD_RETRIES` | `3` | 一時的 TLS/ネットワークエラーの追加リトライ回数（指数バックオフ、0 = 無効） |
| `VERIFY_DOWNLOADS` | `1` | ダウンロード後に LFS ファイルをリポジトリ記録の SHA-256 で検証し、不一致なら削除してエラーにする。`0` で無効（読み取り 1 回分を省略） |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | リバースプロキシ配下ではプロキシのアドレスを指定。認証レート制限が実クライアント IP 単位になる（未設定だと全員がプロキシの 1 バケットを共有） |
| `OLLAMA_BASE_URL` | `http://ollama:11434` | Ollama アドレス（プロファイル or リモート） |
| `VLLM_BASE_URL` | `http://vllm:8000` | vLLM アドレス（プロファイル or リモート） |
| `VLLM_MODEL` | 空 | `--profile vllm` が使う**ダウンロード済みの具体リポジトリパス** |
| `NOTIFY_DINGTALK_WEBHOOK` / `NOTIFY_FEISHU_WEBHOOK` / `NOTIFY_WECOM_WEBHOOK` | 空 | グループボット Webhook（UI 設定が環境変数より優先） |
| `NOTIFY_ON_COMPLETED` / `NOTIFY_ON_FAILED` | `1` | 完了 / 失敗の通知スイッチ |
| `NOTIFY_ON_STARTED` / `NOTIFY_ON_CANCELLED` | `0` | 開始 / 取消の通知スイッチ |
| `DLMODEL_IMAGE` | SWR `:latest` | 本番イメージ。ロールバック時は `:vX.Y.Z` に固定 |
| `ARIA2_IMAGE` | SWR 加速版 `p3terx/aria2-pro` | aria2 イメージ（v0.4.1 から SWR 加速アドレスが既定、プロキシなしで取得可） |
| `WEB_BIND` / `WEB_PORT` | `0.0.0.0` / `8080` | 本番 Web のバインドとポート |
| `ARIA2_PUID` / `ARIA2_PGID` | `0` / `0` | aria2 の実行アイデンティティ。モデルボリュームの書き込み権限と一致させる必要あり |

設定ページ（SQLite に保存）で指定した `HF_TOKEN` / `MODELSCOPE_API_TOKEN` は同名の環境変数より優先され、Web からのホット変更が可能です。

<details>
<summary>データとディレクトリ構成</summary>

| ホスト側パス | コンテナ側パス | 用途 |
|--------------|----------------|------|
| `./data/models` | `/models`（`MODEL_ROOT`） | モデル重み（vLLM / Ollama と共有） |
| `./data/app` | `/data`（`DATA_DIR`） | SQLite `app.db`、設定 |
| `./data/aria2` | `/config` | aria2 の設定・セッション・トラッカーログ |

ディスク配置：vLLM / HF は `{MODEL_ROOT}/hf/<org>/<repo>/`、Ollama はホストの `{HOST_MODEL_ROOT}/ollama`（Ollama コンテナの `/root/.ollama` にマップ）。タスク記録は UI から削除してください（終了状態のクリーンは記録のみ削除し、ダウンロード済みファイルは消しません）。上記ディレクトリの直マネージメントも可能です。

</details>

## API 概要

`GET /api/health` と `POST /api/auth/login` を除く全エンドポイントに `Authorization: Bearer <トークン>`（ログインで得たセッショントークン、または `ADMIN_TOKEN`）が必要です。

| メソッドとパス | 説明 |
|----------------|------|
| `POST /api/downloads` | タスク作成。ボディ `{name, source: auto\|modelscope\|huggingface\|ollama, target: vllm\|ollama, revision?}`。同名・同ターゲットにアクティブなタスク（`paused` 含む）があると `400` |
| `GET /api/downloads` | タスク一覧（`progress_bytes` / `total_bytes` / `speed_bps` 含む） |
| `GET /api/downloads/{id}` | 単一タスク |
| `POST /api/downloads/{id}/pause` | `queued` / `running` タスクを一時停止（`400` = 不正な状態） |
| `POST /api/downloads/{id}/resume` | `paused` タスクをキューへ復帰 |
| `POST /api/downloads/{id}/cancel` | 取消（アクティブ状態および `paused` から可） |
| `POST /api/downloads/{id}/retry` | `failed` / `cancelled` タスクの再試行。キュー復帰後ブレークポイントから継続 |
| `DELETE /api/downloads/{id}` | タスク記録の削除（終了状態と `paused`。記録のみでディスクファイルは保持） |
| `POST /api/downloads/cleanup?status=…` | 終了状態の一括クリーン（既定 `completed,cancelled,failed`） |
| `GET /api/downloads/{id}/events` | SSE 進捗ストリーム（Bearer ヘッダーのみ、[FAQ](#よくある質問--トラブルシューティング) 4 項参照） |
| `GET` / `PUT /api/settings` | 設定の読み書き（トークン / Webhook はマスク表示、平文は返さない；PUT は非 `None` フィールドのみ適用） |
| `POST /api/settings/notify-test` | テスト通知の送信 |
| `GET /api/models` · `DELETE /api/models/{id}` | ライブラリスキャン（パス / サイズ）と削除（**ディスク上のモデルディレクトリを削除**；タスク記録削除はファイルを触らない） |
| `GET /api/services/ollama/health` · `…/models` · `POST …/pull` | Ollama ヘルス、ローカルモデル一覧、プル（tag 上書き可。プルは 202 とタスク `id` を返し、進捗はダウンロードタスク API で確認） |
| `GET /api/services/vllm/health` · `…/launch-command` | vLLM ヘルス、起動コマンド生成 |
| `POST /api/auth/verify` | トークン検証 |
| `GET /api/health` | ライブネスプローブ（認証不要、コンテナ healthcheck 用） |

キュー同時数のホット調整：`PUT /api/settings` の `download_concurrency` 変更でキューが `resize`（1–8）即時反映されます。

## モデルのデプロイ（ダウンロード → デプロイ → 提供）

「部署」ページで、ダウンロード済みモデルをワンクリックで **OpenAI 互換 API** として公開できます。

- **vLLM**：デプロイごとに専用 GPU コンテナを作成します。そのモデルのみを読み取り専用でマウントし、ポートは自動割り当て、API キーはデプロイごとに個別です。すべてのルート（`/health` と `/ping` を除く）で API キーが必要です（vLLM 標準のキーは `/v1/*` のみを保護するため、dlmodel が `--middleware` で認証を追加します）。Docker ソケットが必要なため、エディタで `.env` に `COMPOSE_PATH_SEPARATOR=:` と `COMPOSE_FILE=docker-compose.yml:docker-compose.deploy.yml` の 2 行を追加し（PowerShell の `>>` は UTF-16 で書き込むため不可）、`docker compose up -d` を実行してください。ホストには NVIDIA ドライバと NVIDIA Container Toolkit が必要です。
- **Ollama**：共有の Ollama でモデルを常駐させ、Ollama の再起動後に自動で再ロードします。
- **提供情報**：Base URL・モデル名・API キーに加え、curl / Python のサンプルを表示します。オンラインテスト、ログ表示、失敗原因のヒントも備えています。
- **セキュリティ**：Docker ソケットは root 相当の権限です。強い `ADMIN_PASSWORD` を設定し、信頼できるネットワークでのみ有効にしてください。

## 地域間同期（方式 A + B）

dlmodel は docker-registry-mirrors の全種類（HF モデル・Ollama モデル・コンテナイメージ・GitHub Release ファイル）に対応します。国内ソースがすべて使えない場合は、海外の同期側へ自動で同期を依頼し、完了後にミラーからダウンロードします。

- **方式 A**：GitHub Actions を利用します。`SYNC_BACKEND=github`、`SYNC_GITHUB_REPO`、`SYNC_GITHUB_TOKEN`（リポジトリのコラボレーター）を設定します。
- **方式 B**：自前の海外同期ノードを使います。海外サーバーで `docker compose -f docker-compose.sync.yml up -d` を実行し（`SYNC_REGISTRY`・認証情報・`SYNC_API_TOKEN`）、国内側に `SYNC_BACKEND=node`・`SYNC_NODE_URL`・`SYNC_NODE_TOKEN` を設定します。
- 生成物は docker-registry-mirrors とバイト単位で互換です。詳細は[中国語版](README.md)をご覧ください。

## 社内ネットワークへの導入（プロキシ・プライベートミラー・接続チェック）

- **プロキシ**：設定 → 「网络与代理」で HTTP プロキシを設定でき、保存するとすぐ反映されます。同期ノードがなくても、オリジンから直接ダウンロードできます。範囲は「全リクエスト」と「海外オリジンのみ」から選べます。
- **プライベートミラー**：`SWR_MIRROR` に社内の Harbor などを指定します。認証は `SWR_MIRROR_USERNAME` / `SWR_MIRROR_PASSWORD`、自己署名証明書は `SWR_MIRROR_CA_FILE`、HTTP のレジストリは `http://` プレフィックスで指定します。
- **DMZ カスケードゲートウェイ**：DMZ に同期ノード（`ROLE=sync`）を置き、社内 Harbor（`SYNC_REGISTRY`）に書き込みます。取得元は 上流ミラー（`SYNC_UPSTREAM_MIRROR`）→ 上流の同期 → オリジン の順に試します。DMZ がインターネットに出られない場合は `SYNC_ORIGIN=0` にします。
- **オフラインパッケージ**（物理的に隔離された環境）：「离线包」ページで、ミラーの内容（4 種類すべて）を OCI レイアウトの `.tar` にエクスポートします。持ち込んだ先でインポートすると、SHA-256 を検証しながら社内 Harbor への push、またはローカル（モデルディレクトリ、Release ファイル、Ollama、`docker load`）への書き込みを行います。
- **接続チェック**：ミラー、同期バックエンド、各オリジン、ローカルサービスへの到達性を一括で確認し、失敗の理由と許可すべきドメインを表示します。詳細は[中国語版](README.md)をご覧ください。

## デプロイとイメージ

- **本番**：`docker compose up -d` —— 既定イメージ `swr.cn-east-3.myhuaweicloud.com/sreyun/dlmodel:latest`（aria2 イメージも SWR 加速）。`pull_policy: missing`（ローカルにあれば再取得しない）。アップグレードは `docker compose pull && docker compose up -d`。バージョン固定 / ロールバックは `.env` に `DLMODEL_IMAGE=…:vX.Y.Z`
- **リリース CI**：`v*` タグの push で GitHub Actions「Build and push Huawei SWR」が起動し `:<tag>` と `:latest` を同時更新。Secrets `HW_ACCESS_KEY` / `HW_SECRET_KEY` が必要（任意 Variable `HW_SWR_NAMESPACE`、既定 `sreyun`）。事前に [SWR コンソール](https://console.huaweicloud.com/swr)（cn-east-3）で組織を作成してください。手動再実行：Actions → Run workflow

### 任意の推論サービス

管理とダウンロードは推論サービスに依存しません。必要に応じて Compose プロファイルで有効化（既定では起動しません）：

```bash
docker compose --profile ollama up -d      # ローカル API: http://127.0.0.1:11434
docker compose --profile vllm up -d        # OpenAI 互換: http://127.0.0.1:8000、NVIDIA Container Toolkit 必要
```

- `VLLM_MODEL` には**ダウンロード済みの具体リポジトリパス**（例 `/models/hf/Qwen/Qwen3-0.6B`）を指定。`/models/hf` ルートは不可。ダウンロード完了後に `.env` へ記述し `vllm` を recreate
- vLLM は既定でイメージ `vllm/vllm-openai:v0.11.2` + `runtime: nvidia`。`HUGGING_FACE_HUB_TOKEN` は `HF_TOKEN` から透過
- Ollama でプルしたモデルはホストの `{HOST_MODEL_ROOT}/ollama`（コンテナ `/root/.ollama`）に保存され、ダウンロードページの Ollama ソースと共通

## 前提条件とデプロイ関連の設定（v0.4.8）

| 項目 | 内容 |
|------|------|
| Docker Engine / Compose | 20.10+ / v2.24.4+（`docker compose version` で確認） |
| GPU（vLLM のみ） | NVIDIA ドライバ + NVIDIA Container Toolkit（`docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi`） |
| `VLLM_IMAGE` | 既定 `vllm/vllm-openai:v0.11.2`（検証済み）。中国国内は `swr.cn-east-3.myhuaweicloud.com/sreyun/docker.io/vllm/vllm-openai:v0.11.2` |
| `DEPLOY_BIND` / `DEPLOY_PUBLIC_HOST` | デプロイポートの公開アドレス（既定 `0.0.0.0`）/ 提供情報に表示するホスト名 |
| `DEPLOY_READY_TIMEOUT` | vLLM の起動待ち上限秒数（既定 1800） |
| `DEPLOY_HOST_MODEL_ROOT` | 自コンテナを識別できない場合のみ：`HOST_MODEL_ROOT` のホスト絶対パス |
| アップグレード | `pull_policy: missing` のため `docker compose pull && docker compose up -d` |

> Docker が公開するポートは ufw / firewalld を経由しません。ローカルのみで使う場合は `WEB_BIND=127.0.0.1` / `DEPLOY_BIND=127.0.0.1` を設定してください。

**主なトラブルと対処**（詳細は[中国語版](README.md#常见问题--故障排查) / [英語版](README.en.md#faq--troubleshooting)）
- web が再起動を繰り返す：`docker compose logs web`。多くは `ADMIN_PASSWORD` が弱い・プレースホルダのまま。
- `could not select device driver "nvidia"`：NVIDIA Container Toolkit を導入し `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`。
- 「Docker socket 未マウント」：`.env` の 2 行（`COMPOSE_PATH_SEPARATOR` / `COMPOSE_FILE`）を確認し `docker compose config | grep docker.sock`。
- 呼び出し側から接続できない：`DEPLOY_PUBLIC_HOST`、ファイアウォール（8001 番以降）、`Authorization: Bearer <API キー>` を確認。
- オフライン起動：`docker compose up -d --pull never`。
- 一時停止後に aria2 の大きなファイルが最初から：`./data/aria2/script.conf` の `delete-on-removed` を `false` にして `docker compose restart aria2`。

## よくある質問 / トラブルシューティング

**1. aria2 が利用できない / 単一ストリームしか出ない？**
RPC 失敗時は自動的に単一ストリームの HTTP 続き取りへ降格します（タスクメッセージに「aria2 不可用」表示。タスクは失敗せずダウンロード続行）。多重接続が効かない原因はほぼ **ネットワーク** か **権限不足** のみ。既定の `ARIA2_PUID=0` / `ARIA2_PGID=0` は共有ボリュームの書き込み権限問題回避のためのもの。ホスト側ディレクトリが厳しすぎると aria2 は `.aria2` 制御ファイルやモデルボリュームへ書けません。コンテナユーザーに `./data/models` と `./data/aria2` の書き込み権限を与えてください。修復後はダウンロードを再実行し、「aria2 不可用」が消えれば復旧。`docker compose ps` / `docker compose logs aria2` でコンテナ状態も確認できます。

**2. HF モデルが 401 / 403（gated）？**
設定ページか `.env` に `HF_TOKEN` を指定（HF 公式サイトで利用規約同意後に生成）。利用中のミラーがトークン透過に対応するか確認（hf-mirror.com は対応）。ModelScope 独占モデルは `auto` または明示的 `modelscope` ソースを推奨。

**3. 「継続」を押すと「このターゲットのダウンロードはまだ実行中」と出る？**
ModelScope の既知の制限です：`snapshot_download` はブロッキングスレッドで動作し即中断できないため、一時停止は「追跡を止めて `paused` に退避」する方式です。バックグラウンドスレッドが終了してからターゲットディレクトリを解放します。そのため**同一ターゲットの即時再開は並行二重書き込み防止のため拒否されます（409）**——少し待ってから再度「継続」を押してください。それ以外のソース（HF / aria2 / HTTP / Ollama）は一時停止後即座に再開・続き取りできます。

**4. SSE エンドポイントがあるのにフロントエンドはポーリング？**
`GET /api/downloads/{id}/events`はリクエストヘッダー形式の Bearer トークンのみ受け付けますが、ブラウザのネイティブ `EventSource` はカスタムヘッダーを設定できないため、フロントエンドは 1 秒（アクティブ時）/ 4 秒（アイドル時）の短周期ポーリングを採用しています。リアルタイム配信が必要なら `fetch` + ReadableStream を自前で統合してください。

**5. ポートが使用中？**
`.env` の `WEB_PORT`（`WEB_BIND` でバインドアドレスも調整可）を変更し、`docker compose up -d` を再実行。

**6. ディスク容量不足（No space left on device）？**
原因はタスクメッセージと通知にそのまま表示されます。注意：**ディスク満杯と権限拒否は自動リトライしません**（リトライ無意味）。空きを作った後に失敗タスクの「再試行」を押せばブレークポイントから継続。大容量（数十 GB 級）ダウンロード前の `df -h` 確認を推奨。

**7. コンテナ再起動後に running タスクはどうなる？**
起動時にキューはすべての `queued` / `running` タスクを統一再キューして再スケジュールします（メッセージ「サービス再起動後に再キュー…」、グレースフル停止も `docker compose down` 等のハード停止も対象）。aria2 は進行中転送を復元し、HTTP / SDK はディスク上のブレークポイントから続き取りします。`paused` タスクは再起動でも停止状態を保ち、「継続」を待つだけです。

**8. タスクが繰り返し失敗する、原因を知りたい？**
各タスクの `message` に失敗原因または現在段階（ソース解決、フォールバック、リトライ回数）が表示され、`GET /api/downloads/{id}` で直接確認できます。サーバーログ（`docker compose logs web`、JSON 形式）にはタスク ID 付きの完全なタイムラインがあり、トークン等の機密はマスク済みです。

## ロードマップ

検討中の方向性（約束ではありません）：SSE リアルタイム配信のフロント統合（`fetch` ストリーム方式）、帯域制限、バルクマニフェストインポート、定期クリーンポリシー、タスクのタグとグループ化。

## コントリビューション

Issue と PR を歓迎します：テストカバレッジを添付のうえ、挙動変更時は本書および全言語版（`README.md` / `README.en.md` / `README.ru.md`）の同期更新をお願いします。コミットメッセージは Conventional Commits（`feat:` / `fix:` / `chore:`…）に準拠。

## ライセンス

[MIT License](LICENSE) © 2026 sreyun
