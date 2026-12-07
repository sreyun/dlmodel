const TOKEN_KEY = "dlmodel_token"; // session token from /api/auth/login
const USERNAME_KEY = "dlmodel_username"; // prefill only; never the password
// Enable the deferred Google Fonts sheet after first paint. It ships as
// media="print" so it never blocks initial render on slow/blocked networks;
// the CSP forbids inline onload handlers, so we flip media here.
(() => {
  const gfonts = document.getElementById("gfonts");
  if (gfonts) gfonts.media = "all";
})();
const ROUTES = ["download", "tasks", "library", "deploy", "sync", "bundles", "services", "settings"];
const TERMINAL = new Set(["completed", "failed", "cancelled"]);
const PAGE_TITLE = {
  download: "下载模型",
  tasks: "下载任务",
  library: "模型库",
  deploy: "模型部署",
  sync: "跨区域同步",
  bundles: "离线包",
  services: "引擎状态",
  settings: "设置",
};

const STATUS_LABEL = {
  queued: "排队中",
  running: "下载中",
  paused: "已暂停",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

let pollTimer = null;
let demoInfo = null; // {demo, username, password} from /api/demo (public)
let tasksInFlight = false;
let tasksRefreshGen = null;
let routeGen = 0;
let lastTaskFingerprint = "";
let settingsDirty = false;
let taskFilter = "all"; // all | active | done | issue
let taskFlashUntil = 0;
let cachedTasks = [];

const DOWNLOAD_DRAFT_KEY = "dlmodel_download_draft";
const TASK_FILTER_KEY = "dlmodel_task_filter";

function $(id) {
  return document.getElementById(id);
}

function appRoot() {
  return $("app");
}

function setHtml(el, html) {
  if (!el) return false;
  el.innerHTML = html;
  return true;
}

function networkMessage(err) {
  const raw = String(err && err.message ? err.message : err || "");
  if (!raw || raw === "Failed to fetch" || raw.includes("NetworkError") || raw === "Load failed") {
    return "网络异常，请检查服务是否已启动。";
  }
  if (raw === "unauthorized") return "unauthorized";
  return raw;
}

function flash(kind, message) {
  return message
    ? `<div class="flash ${kind}" role="alert">${esc(message)}</div>`
    : "";
}

function showFlash(targetId, kind, message) {
  if (!message) return;
  const el = targetId ? $(targetId) : null;
  if (el) {
    setHtml(el, flash(kind, message));
    if (targetId === "task-error" && kind === "ok") {
      taskFlashUntil = Date.now() + 3500;
    }
    return;
  }
  const host = $("toast-host");
  if (!host) return;
  const node = document.createElement("div");
  node.innerHTML = flash(kind, message);
  const flashEl = node.firstElementChild;
  if (!flashEl) return;
  host.appendChild(flashEl);
  setTimeout(() => flashEl.remove(), 3200);
}

function clearFlash(targetId) {
  const el = $(targetId);
  if (el) el.innerHTML = "";
}

function pageHead(title, desc, actionsHtml = "") {
  return `
    <div class="page-head">
      <div>
        <div class="eyebrow">DLMODEL</div>
        <h1>${esc(title)}</h1>
        <p>${esc(desc)}</p>
      </div>
      ${actionsHtml ? `<div class="actions">${actionsHtml}</div>` : ""}
    </div>`;
}

function btnLink(href, label, primary = false) {
  return `<a class="btn${primary ? " primary" : ""}" href="${esc(href)}">${esc(label)}</a>`;
}

async function api(path, opts = {}) {
  const token = localStorage.getItem(TOKEN_KEY) || "";
  const headers = Object.assign({}, opts.headers || {}, {
    Authorization: `Bearer ${token}`,
  });
  if (opts.body != null && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, { ...opts, headers });
  if (res.status === 401) throw new Error("unauthorized");
  return res;
}

async function apiJson(path, opts = {}) {
  const res = await api(path, opts);
  const text = await res.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!res.ok) throw new Error(errorMessage(data, res.statusText));
  return data;
}

const FIELD_LABEL = {
  name: "名称",
  model: "模型",
  port: "端口",
  gpus: "GPU",
  served_name: "对外模型名",
  gpu_memory_utilization: "显存占用比例",
  max_model_len: "最大上下文长度",
  tensor_parallel_size: "张量并行数",
  dtype: "精度",
  quantization: "量化",
  extra_args: "附加参数",
  image: "镜像",
  shm_size: "共享内存",
  revision: "版本",
  username: "用户名",
  password: "密码",
  download_concurrency: "下载并发任务数",
  aria2_connections: "aria2 单文件连接数",
  hf_endpoint: "Hugging Face 镜像地址",
  ollama_base_url: "Ollama 服务地址",
  vllm_base_url: "vLLM 服务地址",
  max_tokens: "最大生成长度",
};

// FastAPI / pydantic validation items → one readable Chinese sentence each.
function validationText(item) {
  const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "";
  const label = FIELD_LABEL[field] || "";
  let msg = String(item.msg || "").replace(/^Value error,\s*/, "");
  const ctx = item.ctx || {};
  const rules = [
    [/greater than or equal to/i, () => `不能小于 ${ctx.ge}`],
    [/less than or equal to/i, () => `不能大于 ${ctx.le}`],
    [/greater than/i, () => `需大于 ${ctx.gt}`],
    [/less than/i, () => `需小于 ${ctx.lt}`],
    [/at most (\d+) character/i, () => `最多 ${ctx.max_length} 个字符`],
    [/at least (\d+) character/i, () => `至少 ${ctx.min_length} 个字符`],
    [/field required/i, () => "为必填项"],
    [/valid integer/i, () => "需为整数"],
    [/valid number/i, () => "需为数字"],
    [/should match pattern/i, () => "格式不正确"],
  ];
  let matched = false;
  for (const [re, text] of rules) {
    if (re.test(msg)) {
      msg = text();
      matched = true;
      break;
    }
  }
  // Our own validators already answer in Chinese and name the field.
  if (!matched && /[\u4e00-\u9fff]/.test(msg)) return msg;
  return label ? `${label}${/^[A-Za-z]/.test(msg) ? "：" : ""}${msg}` : msg;
}

function errorMessage(data, fallback) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => (item && item.msg ? validationText(item) : JSON.stringify(item))).join("；");
  }
  if (detail != null) return JSON.stringify(detail);
  return fallback || "请求失败";
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) =>
    ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[ch],
  );
}

function fmtBytes(n) {
  if (n == null || n === "") return "—";
  let value = Number(n);
  if (!Number.isFinite(value)) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return `${value.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function fmtSpeed(bps) {
  if (bps == null || bps === "") return "—";
  return `${fmtBytes(bps)}/s`;
}

function fmtEta(progressBytes, totalBytes, speedBps) {
  if (!totalBytes || !speedBps || speedBps <= 0) return null;
  const remain = Math.max(totalBytes - (progressBytes || 0), 0);
  if (remain <= 0) return "即将完成";
  const seconds = Math.ceil(remain / speedBps);
  if (seconds < 60) return `约 ${seconds} 秒`;
  if (seconds < 3600) return `约 ${Math.ceil(seconds / 60)} 分钟`;
  return `约 ${(seconds / 3600).toFixed(1)} 小时`;
}

function progressPct(task) {
  if (!task.total_bytes || !Number(task.total_bytes)) return null;
  return Math.min(100, (100 * Number(task.progress_bytes || 0)) / Number(task.total_bytes));
}

function progressLabel(task) {
  const pct = progressPct(task);
  const done = fmtBytes(task.progress_bytes);
  if (pct == null) {
    // No denominator: name the missing piece instead of showing a lone number next
    // to a sweeping bar, which reads as "the bar knows but is hiding it".
    if (task.status === "queued") return "排队中 · 总大小待测算";
    if (task.status === "running") return `已下载 ${done} · 总大小测算中…`;
    if (task.status === "paused") return `已下载 ${done} · 总大小未知`;
    return done;
  }
  return `${pct.toFixed(1)}% · ${done} / ${fmtBytes(task.total_bytes)}`;
}

function friendlyMessage(message, status) {
  const raw = String(message || "").trim();
  if (!raw) {
    if (status === "queued") return "等待调度开始…";
    if (status === "running") return "正在准备下载…";
    if (status === "paused") return "已暂停，进度已保留，可随时继续。";
    if (status === "completed") return "下载已完成，可在模型库中查看。";
    if (status === "cancelled") return "任务已取消。";
    return "";
  }
  if (status === "cancelled" && (raw === "已取消" || raw === "队列已停止" || raw.includes("服务关闭"))) {
    if (raw === "队列已停止" || raw.includes("服务关闭")) {
      return "服务已关闭，任务已保留，重启后会继续。";
    }
    return "任务已取消。";
  }
  const lower = raw.toLowerCase();
  if (lower.includes("illegal header value") && lower.includes("bearer")) {
    return "HF Token 为空或格式无效。请到「设置」填写有效 Token，或清除无效配置后重试。";
  }
  const failed = status === "failed";
  if (failed && (/(^|[^\d.])401([^\d.]|$)/.test(raw) || lower.includes("unauthorized"))) {
    return "鉴权失败，请检查 HF / ModelScope Token。";
  }
  if (
    lower.includes("unexpected_eof") ||
    lower.includes("eof occurred") ||
    lower.includes("ssl:") ||
    lower.includes("ssl error") ||
    lower.includes("connection reset") ||
    lower.includes("remote protocol")
  ) {
    return "下载链路中断（常见于国内镜像 TLS 抖动）。可点「重试」；系统会自动断点续传并重试瞬时错误。";
  }
  if (failed && (lower.includes("not found") || raw.includes("未找到模型"))) {
    return "未找到该模型，请确认名称与下载源是否正确。";
  }
  if (raw.includes("服务重启后重新排队") || raw.includes("下次启动后继续")) {
    return raw;
  }
  // "ModelScope 已下载 2722303781 字节…" → human size
  return raw.replace(/(\d+)\s*字节/g, (_, n) => fmtBytes(Number(n)));
}

function taskSummary(tasks) {
  const counts = { queued: 0, running: 0, paused: 0, completed: 0, failed: 0, cancelled: 0 };
  tasks.forEach((t) => {
    if (counts[t.status] != null) counts[t.status] += 1;
  });
  return counts;
}

function statusLabel(status) {
  return STATUS_LABEL[status] || status;
}

function sourceLabel(source) {
  return (
    {
      auto: "自动",
      modelscope: "ModelScope 魔搭",
      huggingface: "Hugging Face",
      ollama: "Ollama",
      mirror: "国内镜像",
      origin: "源站",
    }[source] || source
  );
}

function targetLabel(target) {
  return ({ vllm: "vLLM", ollama: "Ollama", image: "容器镜像", file: "Release 文件" })[target] || target;
}

function destHint(name, source, target) {
  const model = (name || "").trim();
  if (target === "image") {
    return model ? `本机 Docker · ${model}（下载后以原名打标签）` : "下载后导入本机 Docker，并保留原镜像名";
  }
  if (target === "file") {
    const m = model.replace(/^http:\/\//, "https://").replace(/^github\.com\//, "https://github.com/")
      .match(/^https:\/\/github\.com\/([^/]+)\/([^/]+)\/releases\/download\/([^/]+)\/([^/?#]+)/);
    if (!model) return "输入 GitHub Release 附件地址后可预览保存路径";
    return m
      ? `files/github.com/${m[1].toLowerCase()}/${m[2].toLowerCase()}/${decodeURIComponent(m[3])}/${decodeURIComponent(m[4])}`
      : "需要 GitHub Release 附件地址（…/releases/download/<标签>/<文件名>）";
  }
  if (!model) return "输入模型名称后可预览保存路径";
  if (target === "ollama") return `Ollama 模型库 · ${model}`;
  // Same rule as the backend: a bare name is stored under the "library" org.
  return model.includes("/") ? `hf/${model}` : `hf/library/${model}`;
}

// "llama3.2" / "qwen3:0.6b": an Ollama library name, not an HF repo id.
function looksLikeOllamaName(name) {
  return /^[a-z0-9][a-z0-9._-]*(:[a-z0-9._-]+)?$/i.test((name || "").trim()) && !name.includes("/");
}

function pairWarning(source, target) {
  if (target === "ollama" && source !== "auto" && source !== "ollama") {
    return "Ollama 目标仅支持「自动」或「Ollama」源。";
  }
  if (target === "vllm" && source === "ollama") {
    return "vLLM 目标不支持 Ollama 源，请改用自动 / HF / 魔搭。";
  }
  return "";
}

function currentPage() {
  const raw = (location.hash || "#/download").replace(/^#\/?/, "");
  return ROUTES.includes(raw) ? raw : "download";
}

function stillOn(page, gen) {
  return gen === routeGen && currentPage() === page && !!appRoot();
}

function stopPoll() {
  if (pollTimer != null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function setNavVisible(visible) {
  const nav = $("nav");
  if (nav) nav.hidden = !visible;
}

function markActiveNav(page) {
  document.querySelectorAll("nav a[data-nav]").forEach((link) => {
    const active = link.getAttribute("data-nav") === page;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  document.title = `${PAGE_TITLE[page] || "控制台"} · 模型下载与部署`;
}

function setBusy(btn, busy, busyText) {
  if (!btn) return;
  if (busy) {
    btn.dataset.label = btn.dataset.label || btn.textContent;
    btn.disabled = true;
    if (busyText) btn.textContent = busyText;
  } else {
    btn.disabled = false;
    if (btn.dataset.label) btn.textContent = btn.dataset.label;
  }
}

async function guarded(fn, opts = {}) {
  try {
    await fn();
  } catch (err) {
    const msg = networkMessage(err);
    if (msg === "unauthorized") {
      showLogin("登录已过期，请重新登录。");
      return;
    }
    if (opts.gen != null && opts.page && !stillOn(opts.page, opts.gen)) return;
    showFlash(opts.flashId || null, "error", msg);
  }
}

function showLogin(message, prefillUser) {
  stopPoll();
  settingsDirty = false; // edits cannot be saved from here; don't block reloads
  routeGen += 1;
  setNavVisible(false);
  document.title = "登录 · 模型下载与部署";
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    <div class="login-shell">
      <div class="login-card">
        <section class="login-visual">
          <div class="eyebrow" style="background:rgba(255,255,255,.12);color:#fff;">DLMODEL</div>
          <h1>模型下载与部署</h1>
          <p>一站完成模型下载、目录管理，并挂接 vLLM / Ollama。针对国内网络做了镜像与加速默认配置。</p>
          <ul>
            <li>只填模型名，自动选择国内镜像 / 魔搭 / HF 镜像</li>
            <li>进度、速度、剩余时间一眼可见</li>
            <li>下载完成一键部署为 OpenAI 兼容 API</li>
          </ul>
        </section>
        <section class="login-form-pane">
          <h2>管理员登录</h2>
          <p class="lead">使用管理员账号登录（在 <span class="mono">.env</span> 中配置）。</p>
          ${
            demoInfo && demoInfo.demo
              ? `<div class="demo-card">
                  <div><strong>在线演示</strong><span>数据为模拟，下载与部署均为仿真，可放心随意操作。</span></div>
                  <button type="button" class="primary" id="demo-enter">一键进入演示</button>
                </div>`
              : ""
          }
          ${flash("error", message)}
          <form id="login-form">
            <label class="field">
              <span>用户名</span>
              <input id="login-username" name="username" type="text" autocomplete="username" required maxlength="128" value="${esc(prefillUser || localStorage.getItem(USERNAME_KEY) || "admin")}">
            </label>
            <label class="field">
              <span>密码</span>
              <input id="login-password" name="password" type="password" autocomplete="current-password" required maxlength="512" placeholder="请输入密码">
            </label>
            <div class="actions mt">
              <button class="primary" id="login-submit" type="submit">登录</button>
              <button type="button" id="toggle-token" class="ghost" aria-controls="login-password">显示密码</button>
            </div>
            <p class="hint mt">未设置 <span class="mono">ADMIN_PASSWORD</span> 的旧部署：密码填 <span class="mono">ADMIN_TOKEN</span>。</p>
          </form>
        </section>
      </div>
    </div>`,
  );
  const userInput = $("login-username");
  const tokenInput = $("login-password");
  if (userInput && !userInput.value) userInput.focus();
  else if (tokenInput) tokenInput.focus();
  const toggle = $("toggle-token");
  if (toggle && tokenInput) {
    toggle.addEventListener("click", () => {
      const show = tokenInput.type === "password";
      tokenInput.type = show ? "text" : "password";
      toggle.textContent = show ? "隐藏密码" : "显示密码";
    });
  }
  const form = $("login-form");
  if (!form) return;
  const demoBtn = $("demo-enter");
  if (demoBtn && demoInfo) {
    demoBtn.addEventListener("click", () => {
      $("login-username").value = demoInfo.username || "";
      $("login-password").value = demoInfo.password || "";
      form.requestSubmit();
    });
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const user = $("login-username");
    const pass = $("login-password");
    const submit = $("login-submit");
    if (!user || !pass || (submit && submit.disabled)) return;
    const username = user.value.trim();
    setBusy(submit, true, "登录中…");
    try {
      localStorage.removeItem(TOKEN_KEY);
      const session = await apiJson("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password: pass.value }),
      });
      localStorage.setItem(TOKEN_KEY, session.token);
      localStorage.setItem(USERNAME_KEY, username);
      await showApp();
    } catch (err) {
      localStorage.removeItem(TOKEN_KEY);
      showLogin(
        err.message === "unauthorized" ? "用户名或密码错误，请重试" : networkMessage(err),
        username,
      );
    }
  });
}

async function verifySession() {
  const token = localStorage.getItem(TOKEN_KEY) || "";
  if (!token) return false;
  try {
    await apiJson("/api/auth/verify", { method: "POST" });
    return true;
  } catch (err) {
    // Only a real 401 invalidates the token; a restarting backend must not log
    // the admin out (pages show their own network errors).
    if (err && err.message === "unauthorized") {
      localStorage.removeItem(TOKEN_KEY);
      return false;
    }
    return true;
  }
}

const DL_TYPES = {
  vllm: {
    label: "HF 模型",
    desc: "用于 vLLM 部署（Hugging Face / 魔搭）",
    field: "模型名称",
    placeholder: "例如 Qwen/Qwen3-8B、deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
    sources: [
      ["auto", "自动", "国内镜像 → 魔搭 → HF 镜像，都没有时海外中转"],
      ["modelscope", "ModelScope", "魔搭社区直连"],
      ["huggingface", "Hugging Face", "经 HF 镜像下载"],
    ],
  },
  ollama: {
    label: "Ollama 模型",
    desc: "用于 Ollama 本地运行",
    field: "模型名称",
    placeholder: "例如 qwen3:8b、llama3.2:3b",
    sources: [
      ["auto", "自动", "国内镜像优先，再 Ollama 官方库"],
      ["ollama", "Ollama 官方库", "直接从 Ollama 拉取"],
    ],
  },
  image: {
    label: "容器镜像",
    desc: "Docker / OCI 镜像，导入本机 Docker",
    field: "镜像名称",
    placeholder: "例如 nginx:1.27、vllm/vllm-openai:v0.11.2、ghcr.io/org/app:v1",
    sources: [
      ["auto", "自动", "国内镜像 → 海外中转 → 源站"],
      ["mirror", "仅国内镜像", "只用已同步的镜像"],
      ["origin", "仅源站", "直接从镜像源站拉取"],
    ],
  },
  file: {
    label: "Release 文件",
    desc: "GitHub Release 附件",
    field: "附件地址",
    placeholder: "https://github.com/<用户>/<仓库>/releases/download/<标签>/<文件名>",
    sources: [
      ["auto", "自动", "国内镜像 → 海外中转 → GitHub"],
      ["mirror", "仅国内镜像", "只用已同步的文件"],
      ["origin", "仅源站", "直接从 GitHub 下载"],
    ],
  },
};

function renderDownload(gen) {
  // Declared first: updateHint() reads it and runs during initial render.
  let submitting = false;
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    ${pageHead(
      "下载",
      "模型、容器镜像与 Release 文件：输入名称点开始下载。不确定选哪个来源就用「自动」。",
      btnLink("#/tasks", "查看任务"),
    )}
    <div id="dl-msg" aria-live="polite"></div>
    <div class="panel">
      <form id="dl-form">
        <div class="form-grid">
          <div class="full">
            <fieldset class="choice-set">
              <legend>下载什么</legend>
              <div class="choice-grid" id="target-choices">
                ${Object.entries(DL_TYPES)
                  .map(
                    ([value, t], i) =>
                      `<label class="choice"><input type="radio" name="target" value="${value}"${i === 0 ? " checked" : ""}><strong>${esc(t.label)}</strong><span>${esc(t.desc)}</span></label>`,
                  )
                  .join("")}
              </div>
            </fieldset>
          </div>
          <label class="field full">
            <span id="name-label">模型名称</span>
            <input id="name" required maxlength="512" aria-describedby="dest-hint" placeholder="${esc(DL_TYPES.vllm.placeholder)}">
          </label>
          <div class="full">
            <fieldset class="choice-set">
              <legend>来源</legend>
              <div class="choice-grid" id="source-choices"></div>
            </fieldset>
            <div id="pair-warn" class="pair-warn" hidden></div>
          </div>
          <label class="field" id="revision-field">
            <span>版本 / Revision（可选）</span>
            <input id="revision" placeholder="main">
          </label>
          <div class="field">
            <span class="muted" id="dest-label" style="display:block;margin-bottom:6px;font-size:.84rem;font-weight:560;">保存路径预览</span>
            <div class="path-preview" id="dest-hint">${esc(destHint("", "auto", "vllm"))}</div>
          </div>
        </div>
        <div class="actions mt">
          <button class="primary" id="dl-submit" type="submit">开始下载</button>
          <button type="button" id="dl-reset">清空</button>
        </div>
      </form>
    </div>`,
  );

  const selected = (name) => {
    const el = document.querySelector(`input[name="${name}"]:checked`);
    return el ? el.value : name === "source" ? "auto" : "vllm";
  };

  // Sources depend on the type: only valid combinations can be picked at all.
  const renderSources = (target, keep) => {
    const box = $("source-choices");
    const type = DL_TYPES[target] || DL_TYPES.vllm;
    const valid = type.sources.some(([v]) => v === keep);
    box.innerHTML = type.sources
      .map(
        ([value, label, desc]) =>
          `<label class="choice"><input type="radio" name="source" value="${value}"${(valid ? value === keep : value === "auto") ? " checked" : ""}><strong>${esc(label)}</strong><span>${esc(desc)}</span></label>`,
      )
      .join("");
    $("name-label").textContent = type.field;
    $("name").placeholder = type.placeholder;
    $("revision-field").hidden = target !== "vllm";
    $("dest-label").textContent = target === "image" ? "导入位置" : "保存路径预览";
  };

  const readDraft = () => {
    try {
      return JSON.parse(localStorage.getItem(DOWNLOAD_DRAFT_KEY) || "null");
    } catch {
      return null;
    }
  };

  const writeDraft = () => {
    const nameEl = $("name");
    const revisionEl = $("revision");
    const draft = {
      name: nameEl ? nameEl.value : "",
      source: selected("source"),
      target: selected("target"),
      revision: revisionEl ? revisionEl.value : "",
    };
    localStorage.setItem(DOWNLOAD_DRAFT_KEY, JSON.stringify(draft));
  };

  const applyDraft = (draft) => {
    if (!draft || typeof draft !== "object") return;
    const nameEl = $("name");
    const revisionEl = $("revision");
    if (nameEl && draft.name != null) nameEl.value = String(draft.name);
    if (revisionEl && draft.revision != null) revisionEl.value = String(draft.revision);
    if (Object.hasOwn(DL_TYPES, draft.target)) {
      const tgt = document.querySelector(`input[name="target"][value="${draft.target}"]`);
      if (tgt) tgt.checked = true;
    }
    renderSources(selected("target"), String(draft.source || "auto"));
  };

  const updateHint = () => {
    const hint = $("dest-hint");
    const name = $("name");
    const warn = $("pair-warn");
    const submit = $("dl-submit");
    if (!hint || !name) return;
    const source = selected("source");
    const target = selected("target");
    hint.textContent = destHint(name.value, source, target);
    const warning = pairWarning(source, target);
    // Soft tip (does not block submit): a bare Ollama-style name with the vLLM
    // target would be looked up as an HF repo and usually fail.
    const tip =
      !warning && target === "vllm" && looksLikeOllamaName(name.value)
        ? "这看起来是 Ollama 模型名。要用 Ollama 运行请把目标改为 Ollama；vLLM 需填「组织/模型」，如 Qwen/Qwen3-0.6B。"
        : "";
    if (warn) {
      warn.hidden = !(warning || tip);
      warn.textContent = warning || tip;
      warn.classList.toggle("soft", !warning && Boolean(tip)); // a hint, not a blocker
    }
    if (submit && !submitting) submit.disabled = Boolean(warning);
    writeDraft();
  };

  renderSources("vllm", "auto");
  applyDraft(readDraft());
  $("target-choices").addEventListener("change", () => {
    renderSources(selected("target"), selected("source"));
    updateHint();
  });

  ["name", "source-choices", "target-choices", "revision"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener("input", updateHint);
    el.addEventListener("change", updateHint);
  });

  const resetBtn = $("dl-reset");
  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      const form = $("dl-form");
      if (form) form.reset();
      localStorage.removeItem(DOWNLOAD_DRAFT_KEY);
      renderSources("vllm", "auto");
      updateHint();
    });
  }

  const form = $("dl-form");
  if (!form) return;
  updateHint();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!stillOn("download", gen)) return;
    const nameEl = $("name");
    const revisionEl = $("revision");
    const submit = $("dl-submit");
    if (!nameEl || submitting || (submit && submit.disabled)) return;
    const body = {
      name: nameEl.value.trim(),
      source: selected("source"),
      target: selected("target"),
    };
    const revision = revisionEl && body.target === "vllm" ? revisionEl.value.trim() : "";
    if (revision) body.revision = revision;
    submitting = true;
    setBusy(submit, true, "提交中…");
    try {
    await guarded(
      async () => {
        const created = await apiJson("/api/downloads", {
          method: "POST",
          body: JSON.stringify(body),
        });
        localStorage.removeItem(DOWNLOAD_DRAFT_KEY);
        const shortId = created && created.id ? `${String(created.id).slice(0, 8)}…` : "";
        sessionStorage.setItem("dlmodel_flash", shortId ? `已加入队列：${shortId}` : "已加入队列");
        location.hash = "#/tasks";
      },
      { gen, page: "download", flashId: "dl-msg" },
    );
    } finally {
      submitting = false;
      if (stillOn("download", gen)) setBusy(submit, false);
    }
  });
}

function filterTasks(tasks, filter) {
  if (filter === "active") {
    return tasks.filter(
      (t) =>
        t.status === "running" ||
        t.status === "queued" ||
        t.status === "paused",
    );
  }
  if (filter === "paused") {
    return tasks.filter((t) => t.status === "paused");
  }
  if (filter === "done") {
    return tasks.filter((t) => t.status === "completed");
  }
  if (filter === "issue") {
    return tasks.filter((t) => t.status === "failed" || t.status === "cancelled");
  }
  return tasks;
}

// A card is two independently patched halves: the head (title, chips, buttons)
// only changes with status / pending actions, the body (progress, speed, message)
// changes every poll. Rewriting the whole list each second used to replace the
// button under the cursor between mousedown and mouseup, swallowing clicks.
function taskParts(task) {
  const canCancel = !TERMINAL.has(task.status);
  const canRetry = task.status === "failed" || task.status === "cancelled";
  const canPause = task.status === "queued" || task.status === "running";
  const canResume = task.status === "paused";
  const canDelete = TERMINAL.has(task.status) || task.status === "paused";
  const canDeploy = task.status === "completed" && (task.target === "vllm" || task.target === "ollama");
  const pct = progressPct(task);
  const showSpeed = task.status === "running" || task.status === "queued";
  const eta = showSpeed
    ? fmtEta(task.progress_bytes, task.total_bytes, task.speed_bps)
    : null;
  const msg = friendlyMessage(task.message, task.status);
  const fillClass = [
    "progress-fill",
    task.status === "completed" ? "done" : "",
    task.status === "failed" ? "failed" : "",
    task.status === "cancelled" ? "cancelled" : "",
    task.status === "paused" ? "paused" : "",
    // Only a live transfer is allowed to sweep: a queued row has moved no bytes, and
    // animated motion there is the same class of lie as a fake bar width.
    task.status === "running" && pct == null ? "indeterminate" : "",
  ]
    .filter(Boolean)
    .join(" ");
  // Width of the filled bar. A task whose total is still unknown gets no inline
  // width at all: the hardcoded 35 % used here rendered as a bar permanently stuck
  // "just under half" (worst on paused/failed rows, which have no sweep animation
  // to suggest motion), which is exactly what made a 150 GB/200 GB download look
  // like it had barely started. Indeterminate rows rely on the CSS sweep; anything
  // else reports 0 until a real percentage exists.
  let fillStyle;
  if (task.status === "cancelled") fillStyle = "width:100%";
  else if (pct != null) fillStyle = `width:${pct > 0 ? Math.max(pct, 1) : 0}%`;
  else if (task.status === "failed" || task.status === "completed") fillStyle = "width:100%";
  else if (task.status === "running") fillStyle = ""; // CSS sweep, bytes are moving
  else fillStyle = "width:0%";
  // "还剩多少" is the number that actually matters on a 200 GB pull, and it is the
  // quickest way to tell a real percentage from a stale one.
  const remainText = [
    showSpeed && task.speed_bps ? fmtSpeed(task.speed_bps) : "",
    pct != null && showSpeed
      ? `剩余 ${fmtBytes(Math.max(Number(task.total_bytes) - Number(task.progress_bytes || 0), 0))}`
      : "",
    eta ? (eta === "即将完成" ? eta : `${eta}后完成`) : "", // "约 2 分钟后完成"
  ]
    .filter(Boolean)
    .join(" · ");
  const showMsg =
    msg &&
    (task.status === "running" ||
      task.status === "queued" ||
      task.status === "paused" ||
      task.status === "failed" ||
      (task.status === "cancelled" && msg !== "任务已取消。"));
  const cls = `task-card status-${task.status}${task.status === "running" ? " is-running" : ""}`;
  const deployData =
    task.target === "ollama"
      ? `data-deploy-engine="ollama" data-deploy-model="${esc(task.name)}"`
      : `data-deploy-engine="vllm" data-deploy-path="${esc(task.dest_path || "")}"`;
  const head = `
    <div class="task-top">
      <div class="task-main">
        <div class="task-title-row">
          <div class="task-title">${esc(task.name)}</div>
          <span class="chip status-${esc(task.status)}">${esc(statusLabel(task.status))}</span>
        </div>
        <div class="task-meta">
          <span class="chip">${esc(sourceLabel(task.source))} → ${esc(targetLabel(task.target))}</span>
          <span class="chip mono" title="${esc(task.id)}">#${esc(String(task.id).slice(0, 8))}</span>
        </div>
      </div>
      <div class="task-actions">
        ${canPause ? `<button type="button" data-act="pause" data-id="${esc(task.id)}" ${pendingActs.has(`pause:${task.id}`) ? "disabled" : ""} title="暂停下载（保留进度，可恢复）">暂停</button>` : ""}
        ${canResume ? `<button type="button" class="primary" data-act="resume" data-id="${esc(task.id)}" ${pendingActs.has(`resume:${task.id}`) ? "disabled" : ""} title="继续下载（从断点续传）">继续</button>` : ""}
        ${canCancel ? `<button type="button" data-act="cancel" data-id="${esc(task.id)}" ${pendingActs.has(`cancel:${task.id}`) ? "disabled" : ""} title="取消下载">取消</button>` : ""}
        ${canRetry ? `<button type="button" class="primary" data-act="retry" data-id="${esc(task.id)}" ${pendingActs.has(`retry:${task.id}`) ? "disabled" : ""} title="重新加入队列">重试</button>` : ""}
        ${canDeploy ? `<button type="button" class="primary" data-act="deploy" data-id="${esc(task.id)}" ${deployData} title="把该模型部署为 OpenAI 兼容 API">部署</button>` : ""}
        ${canDelete ? `<button type="button" class="danger" data-act="delete" data-id="${esc(task.id)}" data-name="${esc(task.name)}" title="删除任务记录（不删模型文件）">删除</button>` : ""}
      </div>
    </div>`;
  const body = `
    <div class="progress-block">
      <div class="progress-row">
        <span>${esc(progressLabel(task))}</span>
        ${remainText ? `<span class="progress-remain">${esc(remainText)}</span>` : ""}
      </div>
      <div class="progress-track"><div class="${fillClass}" style="${fillStyle}"></div></div>
    </div>
    ${showMsg ? `<div class="task-message ${task.status === "failed" ? "error" : ""}">${esc(msg)}</div>` : ""}
    ${task.status === "completed" && task.target === "file" && task.dest_path ? `<div class="model-path">保存于 ${esc(task.dest_path)}</div>` : ""}`;
  return { cls, head, body };
}

function tasksFingerprint(tasks, filter) {
  return (
    filter +
    "|" +
    tasks
      .map(
        (t) =>
          `${t.id}:${t.status}:${t.progress_bytes}:${t.total_bytes}:${t.speed_bps}:${t.message}`,
      )
      .join("|")
  );
}

function renderTaskFilterBar(counts) {
  const items = [
    ["all", "全部", counts.queued + counts.running + counts.paused + counts.completed + counts.failed + counts.cancelled],
    ["active", "进行中", counts.queued + counts.running + counts.paused],
    ["paused", "已暂停", counts.paused],
    ["done", "已完成", counts.completed],
    ["issue", "失败 / 取消", counts.failed + counts.cancelled],
  ];
  return items
    .map(
      ([key, label, n]) =>
        `<button type="button" class="filter-chip ${taskFilter === key ? "active" : ""}" data-filter="${key}" aria-pressed="${taskFilter === key}">${label}<span class="count">${n}</span></button>`,
    )
    .join("");
}

// "act:id" of task actions whose POST is in flight. The list repaints every
// second while downloads run; without this a fresh, enabled button would let the
// same action be sent again mid-request.
const pendingActs = new Set();

function paintTaskList(tasks) {
  const body = $("task-list");
  if (!body) return;
  const filtered = filterTasks(tasks, taskFilter);
  if (!filtered.length) {
    setHtml(
      body,
      `<div class="empty"><strong>没有符合条件的任务</strong>${
        taskFilter === "all" ? "去「下载」页提交第一个模型。" : "切换筛选，或新建下载任务。"
      }</div>`,
    );
    return;
  }
  body.querySelector(":scope > .empty")?.remove();
  const seen = new Set();
  filtered.forEach((task, index) => {
    seen.add(String(task.id));
    let card = body.querySelector(`:scope > article[data-id="${CSS.escape(String(task.id))}"]`);
    if (!card) {
      card = document.createElement("article");
      card.setAttribute("data-id", task.id);
      card.innerHTML = `<div class="task-head"></div><div class="task-body"></div>`;
    }
    const ref = body.children[index];
    if (ref !== card) body.insertBefore(card, ref || null);
    const parts = taskParts(task);
    if (card.className !== parts.cls) card.className = parts.cls;
    const head = card.querySelector(":scope > .task-head");
    const tbody = card.querySelector(":scope > .task-body");
    if (head.dataset.html !== parts.head) {
      head.innerHTML = parts.head;
      head.dataset.html = parts.head;
    }
    if (tbody.dataset.html !== parts.body) {
      tbody.innerHTML = parts.body;
      tbody.dataset.html = parts.body;
    }
  });
  [...body.children].forEach((child) => {
    if (!seen.has(child.getAttribute("data-id"))) child.remove();
  });
}

async function refreshTasks(gen) {
  const myGen = gen ?? routeGen;
  if (!stillOn("tasks", myGen)) return;
  if (tasksInFlight) {
    tasksRefreshGen = myGen;
    return;
  }
  tasksInFlight = true;
  try {
    const tasks = await apiJson("/api/downloads");
    if (!stillOn("tasks", myGen)) return;
    cachedTasks = tasks;
    const box = $("task-error");
    if (box) {
      const hasOk = box.querySelector(".flash.ok");
      const hasErr = box.querySelector(".flash.error");
      if (hasErr) clearFlash("task-error");
      else if (hasOk && Date.now() > taskFlashUntil) clearFlash("task-error");
    }
    const counts = taskSummary(tasks);
    const filters = $("task-filters");
    if (filters) setHtml(filters, renderTaskFilterBar(counts));
    const clearBtn = $("clear-completed");
    if (clearBtn) {
      clearBtn.disabled = counts.completed < 1;
      clearBtn.textContent = counts.completed
        ? `清除已完成 (${counts.completed})`
        : "清除已完成";
    }
    const stamp = $("task-updated");
    if (stamp) {
      const now = new Date();
      stamp.textContent = `更新于 ${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}:${String(now.getSeconds()).padStart(2, "0")}`;
    }
    const nextFp = tasksFingerprint(tasks, taskFilter);
    const active = document.activeElement;
    const focusAct = active && active.getAttribute ? active.getAttribute("data-act") : null;
    const focusId = active && active.getAttribute ? active.getAttribute("data-id") : null;
    if (nextFp !== lastTaskFingerprint) {
      lastTaskFingerprint = nextFp;
      paintTaskList(tasks);
      const body = $("task-list");
      if (body && focusAct && focusId) {
        const btn = body.querySelector(`button[data-act="${focusAct}"][data-id="${focusId}"]`);
        if (btn) btn.focus();
      }
    }
    const activeCount = counts.running + counts.queued;
    stopPoll();
    pollTimer = setInterval(
      () => refreshTasks(myGen),
      activeCount > 0 ? 1000 : 4000,
    );
  } catch (err) {
    const msg = networkMessage(err);
    if (msg === "unauthorized") {
      showLogin("登录已过期，请重新登录。");
      return;
    }
    if (!stillOn("tasks", myGen)) return;
    // Keep polling so the page recovers once the backend is back (the timer was
    // only armed on success), and don't re-announce an unchanged alert each tick.
    if (pollTimer == null) pollTimer = setInterval(() => refreshTasks(myGen), 4000);
    const box = $("task-error");
    if (!box || !box.textContent.includes(msg)) showFlash("task-error", "error", msg);
  } finally {
    tasksInFlight = false;
    const pendingGen = tasksRefreshGen;
    tasksRefreshGen = null;
    if (pendingGen != null && stillOn("tasks", pendingGen)) {
      queueMicrotask(() => refreshTasks(pendingGen));
    }
  }
}

function renderTasks(gen) {
  const root = appRoot();
  if (!root) return;
  lastTaskFingerprint = "";
  cachedTasks = [];
  tasksRefreshGen = null;
  try {
    const savedFilter = sessionStorage.getItem(TASK_FILTER_KEY);
    if (savedFilter && ["all", "active", "paused", "done", "issue"].includes(savedFilter)) {
      taskFilter = savedFilter;
    }
  } catch {
    /* ignore */
  }
  const pending = sessionStorage.getItem("dlmodel_flash");
  if (pending) {
    sessionStorage.removeItem("dlmodel_flash");
    taskFlashUntil = Date.now() + 3500;
  }
  setHtml(
    root,
    `
    ${pageHead(
      "下载任务",
      "查看下载进度。服务重启后，未完成的任务会自动继续。",
      `${btnLink("#/download", "新建下载", true)}`,
    )}
    <div id="task-error" aria-live="polite">${pending ? flash("ok", pending) : ""}</div>
    <div class="task-toolbar">
      <div class="filter-bar" id="task-filters" role="group" aria-label="任务筛选"></div>
      <div class="toolbar-right">
        <p class="task-updated" id="task-updated">正在同步…</p>
        <button type="button" id="clear-completed" class="ghost" disabled>清除已完成</button>
      </div>
    </div>
    <div id="task-list" class="task-list">
      <div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div>
    </div>`,
  );

  const applyFilter = (next) => {
    if (!next || next === taskFilter) {
      if (next === taskFilter) {
        lastTaskFingerprint = "";
        paintTaskList(cachedTasks);
      }
      return;
    }
    taskFilter = next;
    try {
      sessionStorage.setItem(TASK_FILTER_KEY, taskFilter);
    } catch {
      /* ignore */
    }
    lastTaskFingerprint = "";
    const counts = taskSummary(cachedTasks);
    const filters = $("task-filters");
    if (filters) setHtml(filters, renderTaskFilterBar(counts));
    paintTaskList(cachedTasks);
    refreshTasks(gen);
  };

  const filters = $("task-filters");
  if (filters) {
    filters.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-filter]");
      if (!btn || !stillOn("tasks", gen)) return;
      applyFilter(btn.getAttribute("data-filter"));
    });
  }

  const clearBtn = $("clear-completed");
  if (clearBtn) {
    clearBtn.addEventListener("click", async () => {
      if (!stillOn("tasks", gen)) return;
      const n = taskSummary(cachedTasks).completed;
      if (!n) return;
      if (!confirm(`确认清除 ${n} 条已完成任务记录？\n不会删除模型文件。`)) return;
      setBusy(clearBtn, true, "清除中…");
      try {
        await guarded(
          async () => {
            const res = await apiJson("/api/downloads/cleanup", {
              method: "POST",
              body: JSON.stringify({ statuses: ["completed"] }),
            });
            lastTaskFingerprint = "";
            showFlash("task-error", "ok", `已清除 ${res.deleted || n} 条已完成任务`);
            await refreshTasks(gen);
          },
          { gen, page: "tasks", flashId: "task-error" },
        );
      } finally {
        if (stillOn("tasks", gen) && $("clear-completed")) {
          setBusy($("clear-completed"), false);
        }
      }
    });
  }

  const list = $("task-list");
  if (list) {
    list.addEventListener("click", async (event) => {
      const btn = event.target.closest("button[data-act]");
      if (!btn || btn.disabled || !stillOn("tasks", gen)) return;
      const id = btn.getAttribute("data-id");
      const act = btn.getAttribute("data-act");
      if (act === "deploy") {
        sessionStorage.setItem(
          DEPLOY_MODEL_KEY,
          JSON.stringify({
            engine: btn.getAttribute("data-deploy-engine") || "vllm",
            path: btn.getAttribute("data-deploy-path") || "",
            model: btn.getAttribute("data-deploy-model") || "",
          }),
        );
        location.hash = "#/deploy";
        return;
      }
      if (act === "cancel") {
        if (!confirm("确认取消该下载任务？进行中的传输将被中断。")) return;
      }
      if (act === "delete") {
        const name = btn.getAttribute("data-name") || id;
        if (!confirm(`确认删除任务「${name}」？\n仅删除任务记录，不会删除已下载的模型文件。`)) return;
        setBusy(btn, true, "删除中…");
        try {
          await guarded(
            async () => {
              await apiJson(`/api/downloads/${encodeURIComponent(id)}`, {
                method: "DELETE",
              });
              lastTaskFingerprint = "";
              showFlash("task-error", "ok", `已删除任务 ${name}`);
              await refreshTasks(gen);
            },
            { gen, page: "tasks", flashId: "task-error" },
          );
        } finally {
          if (stillOn("tasks", gen) && document.body.contains(btn)) {
            setBusy(btn, false);
          }
        }
        return;
      }
      const busyText =
        act === "cancel"
          ? "取消中…"
          : act === "pause"
            ? "暂停中…"
            : act === "resume"
              ? "恢复中…"
              : "重试中…";
      const pendingKey = `${act}:${id}`;
      if (pendingActs.has(pendingKey)) return;
      pendingActs.add(pendingKey);
      setBusy(btn, true, busyText);
      try {
        await guarded(
          async () => {
            await apiJson(`/api/downloads/${encodeURIComponent(id)}/${act}`, {
              method: "POST",
            });
            lastTaskFingerprint = "";
            await refreshTasks(gen);
          },
          { gen, page: "tasks", flashId: "task-error" },
        );
      } finally {
        pendingActs.delete(pendingKey);
        if (stillOn("tasks", gen)) {
          if (document.body.contains(btn)) setBusy(btn, false);
          // A repaint during the request baked "disabled" into a fresh button;
          // force one more repaint so a failed action does not leave it stuck.
          lastTaskFingerprint = "";
          refreshTasks(gen);
        }
      }
    });
  }

  refreshTasks(gen);
}

function modelCard(m) {
  const shortId = String(m.id || "").length > 24 ? `${String(m.id).slice(0, 18)}…` : m.id;
  return `<article class="model-card" data-id="${esc(m.id)}">
    <div class="model-top">
      <div>
        <div class="model-title">${esc(m.name)}</div>
        <div class="chip-row">
          <span class="chip">${esc(targetLabel(m.target))}</span>
          <span class="chip">${esc(fmtBytes(m.size_bytes))}</span>
          <span class="chip mono" title="${esc(m.id)}">${esc(shortId)}</span>
        </div>
        <div class="model-path">${esc(m.path)}</div>
      </div>
      <div class="model-actions">
        <button type="button" class="primary" data-deploy="${esc(m.id)}">部署</button>
        <button type="button" data-copy="${esc(m.path)}">复制路径</button>
        <button class="danger" data-del="${esc(m.id)}" data-name="${esc(m.name)}">删除</button>
      </div>
    </div>
  </article>`;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const box = document.createElement("textarea");
      box.value = text;
      document.body.appendChild(box);
      box.select();
      const ok = document.execCommand("copy");
      box.remove();
      return ok;
    } catch {
      return false;
    }
  }
}

function renderLibrary(gen) {
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    ${pageHead(
      "模型库",
      "已下载、可用于 vLLM 部署的模型：一键部署、复制路径或删除。",
      `${btnLink("#/download", "去下载", true)}<button type="button" id="lib-refresh">刷新</button>`,
    )}
    <div id="lib-msg" aria-live="polite"></div>
    <div id="lib-stats" class="stats">
      <div class="stat"><div class="label">模型数量</div><div class="value">—</div></div>
      <div class="stat"><div class="label">总占用</div><div class="value">—</div></div>
    </div>
    <div id="lib-body" class="model-list">
      <div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div>
    </div>`,
  );

  const load = async () => {
    await guarded(
      async () => {
        const models = await apiJson("/api/models");
        if (!stillOn("library", gen)) return;
        const total = models.reduce((sum, m) => sum + (Number(m.size_bytes) || 0), 0);
        const stats = $("lib-stats");
        if (stats) {
          setHtml(
            stats,
            `
          <div class="stat"><div class="label">模型数量</div><div class="value">${models.length}</div></div>
          <div class="stat"><div class="label">总占用</div><div class="value">${esc(fmtBytes(total))}</div></div>
        `,
          );
        }
        const body = $("lib-body");
        if (!body) return;
        setHtml(
          body,
          models.length
            ? models.map(modelCard).join("")
            : `<div class="empty"><strong>磁盘上还没有 HF 模型</strong>下载到 vLLM 目标后会出现在这里。Ollama 模型请到「服务」页查看。</div>`,
        );
      },
      { gen, page: "library", flashId: "lib-msg" },
    );
  };

  const refresh = $("lib-refresh");
  if (refresh) refresh.addEventListener("click", () => load());

  const body = $("lib-body");
  if (body) {
    body.addEventListener("click", async (event) => {
      const deployBtn = event.target.closest("button[data-deploy]");
      if (deployBtn && stillOn("library", gen)) {
        sessionStorage.setItem(
          DEPLOY_MODEL_KEY,
          JSON.stringify({ engine: "vllm", id: deployBtn.getAttribute("data-deploy") || "" }),
        );
        location.hash = "#/deploy";
        return;
      }
      const copyBtn = event.target.closest("button[data-copy]");
      if (copyBtn && stillOn("library", gen)) {
        const ok = await copyText(copyBtn.getAttribute("data-copy") || "");
        showFlash("lib-msg", ok ? "ok" : "error", ok ? "路径已复制" : "复制失败");
        return;
      }
      const btn = event.target.closest("button[data-del]");
      if (!btn || !stillOn("library", gen)) return;
      const id = btn.getAttribute("data-del");
      const name = btn.getAttribute("data-name") || id;
      if (!confirm(`确认删除「${name}」？\n${id}\n此操作不可恢复。`)) return;
      setBusy(btn, true, "删除中…");
      try {
        await guarded(
          async () => {
            await apiJson(`/api/models/${encodeURIComponent(id)}`, { method: "DELETE" });
            if (!stillOn("library", gen)) return;
            showFlash("lib-msg", "ok", `已删除 ${name}`);
            await load();
          },
          { gen, page: "library", flashId: "lib-msg" },
        );
      } finally {
        if (document.body.contains(btn)) setBusy(btn, false);
      }
    });
  }

  load();
}

function healthChip(health, loading = false) {
  if (loading) return `<span class="chip">检查中…</span>`;
  if (!health) return `<span class="chip">状态未知</span>`;
  return health.ok
    ? `<span class="chip ok">已连接 · ${esc(health.detail || "正常")}</span>`
    : `<span class="chip down">不可达 · ${esc(
        health.detail && health.detail !== "不可达" ? health.detail : "请检查服务地址",
      )}</span>`;
}

function renderServices(gen) {
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    ${pageHead("引擎状态", "检查 Ollama / vLLM 是否可达；也可拉取 Ollama 模型或生成 vLLM 启动命令。一键部署请用「部署」页。")}
    <div class="service-grid">
      <section class="service-card">
        <div class="service-top">
          <div>
            <h2>Ollama</h2>
            <p class="lead">适合本地对话与快速试跑。</p>
          </div>
          <div id="ollama-health">${healthChip(null, true)}</div>
        </div>
        <div class="service-body">
          <form id="ollama-pull" class="actions field-row">
            <label class="field" style="flex:1;min-width:160px;margin:0;">
              <span>模型名称</span>
              <input id="ollama-name" placeholder="llama3.2" required>
            </label>
            <button class="primary" id="ollama-submit" type="submit">拉取</button>
            <button type="button" id="ollama-refresh">刷新</button>
          </form>
          <div id="ollama-msg" aria-live="polite"></div>
          <div id="ollama-models" class="model-list" style="margin-top:14px;">
            <div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div>
          </div>
        </div>
      </section>
      <section class="service-card">
        <div class="service-top">
          <div>
            <h2>vLLM</h2>
            <p class="lead">手动启动用的命令生成器；推荐到 <a href="#/deploy">部署</a> 页一键部署并交付。</p>
          </div>
          <div id="vllm-health">${healthChip(null, true)}</div>
        </div>
        <div class="service-body">
          <form id="vllm-form" class="form-grid">
            <label class="field full">
              <span>模型路径</span>
              <input id="vllm-model" required list="lib-paths" placeholder="/models/hf/Qwen/Qwen2.5-7B-Instruct">
              <datalist id="lib-paths"></datalist>
            </label>
            <label class="field">
              <span>端口</span>
              <input id="vllm-port" type="number" value="8000" min="1" max="65535" required>
            </label>
            <div class="actions field-row">
              <button class="primary" id="vllm-submit" type="submit">生成命令</button>
              <button type="button" id="copy-cmd" disabled>复制</button>
              <button type="button" id="vllm-refresh">刷新状态</button>
            </div>
          </form>
          <div class="cmd-box" id="vllm-cmd" tabindex="0">生成后将显示启动命令</div>
          <div id="vllm-msg" aria-live="polite"></div>
        </div>
      </section>
    </div>`,
  );

  const hydrateLibraryPaths = async () => {
    try {
      const models = await apiJson("/api/models");
      const list = $("lib-paths");
      if (!list || !stillOn("services", gen)) return;
      list.innerHTML = models
        .map((m) => `<option value="${esc(m.path)}"></option>`)
        .join("");
    } catch {
      /* optional */
    }
  };

  const loadOllama = async () => {
    setHtml($("ollama-health"), healthChip(null, true));
    await guarded(
      async () => {
        let health;
        try {
          health = await apiJson("/api/services/ollama/health");
        } catch (err) {
          // Without this the chip and model list stayed on "检查中 / 加载中" forever.
          if (stillOn("services", gen)) {
            setHtml($("ollama-health"), healthChip({ ok: false, detail: "无法获取状态" }));
            setHtml($("ollama-models"), `<div class="empty">${esc(networkMessage(err))}</div>`);
          }
          throw err;
        }
        if (!stillOn("services", gen)) return;
        setHtml($("ollama-health"), healthChip(health));
        try {
          const models = await apiJson("/api/services/ollama/models");
          if (!stillOn("services", gen)) return;
          setHtml(
            $("ollama-models"),
            models.length
              ? models
                  .map(
                    (m) =>
                      `<div class="model-card"><div class="model-title">${esc(m.name || m.model || "")}</div><div class="chip-row"><span class="chip">${esc(fmtBytes(m.size))}</span></div></div>`,
                  )
                  .join("")
              : `<div class="empty"><strong>暂无 Ollama 模型</strong>可在上方输入名称后拉取。</div>`,
          );
        } catch (err) {
          if (!stillOn("services", gen)) return;
          setHtml($("ollama-models"), `<div class="empty">${esc(networkMessage(err))}</div>`);
        }
      },
      { gen, page: "services", flashId: "ollama-msg" },
    );
  };

  const loadVllm = async () => {
    setHtml($("vllm-health"), healthChip(null, true));
    await guarded(
      async () => {
        let health;
        try {
          health = await apiJson("/api/services/vllm/health");
        } catch (err) {
          if (stillOn("services", gen)) {
            setHtml($("vllm-health"), healthChip({ ok: false, detail: "无法获取状态" }));
          }
          throw err;
        }
        if (!stillOn("services", gen)) return;
        setHtml($("vllm-health"), healthChip(health));
      },
      { gen, page: "services", flashId: "vllm-msg" },
    );
  };

  const ollamaRefresh = $("ollama-refresh");
  const vllmRefresh = $("vllm-refresh");
  if (ollamaRefresh) ollamaRefresh.addEventListener("click", () => loadOllama());
  if (vllmRefresh) vllmRefresh.addEventListener("click", () => loadVllm());

  const pullForm = $("ollama-pull");
  if (pullForm) {
    pullForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!stillOn("services", gen)) return;
      const nameEl = $("ollama-name");
      const submit = $("ollama-submit");
      if (!nameEl) return;
      const name = nameEl.value.trim();
      setBusy(submit, true, "提交中…");
      await guarded(
        async () => {
          await apiJson("/api/services/ollama/pull", {
            method: "POST",
            body: JSON.stringify({ name }),
          });
          if (!stillOn("services", gen)) return;
          nameEl.value = "";
          showFlash("ollama-msg", "ok", `已加入下载队列：${name}。进度见「任务」页，完成后点“刷新”。`);
        },
        { gen, page: "services", flashId: "ollama-msg" },
      );
      if (stillOn("services", gen)) setBusy(submit, false);
    });
  }

  const vllmForm = $("vllm-form");
  if (vllmForm) {
    vllmForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!stillOn("services", gen)) return;
      const modelEl = $("vllm-model");
      const portEl = $("vllm-port");
      const submit = $("vllm-submit");
      if (!modelEl) return;
      const model = modelEl.value.trim();
      const port = Number((portEl && portEl.value) || "8000");
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        showFlash("vllm-msg", "error", "端口需为 1–65535 的整数。");
        return;
      }
      setBusy(submit, true, "生成中…");
      await guarded(
        async () => {
          const qs = new URLSearchParams({ model, port: String(port) });
          const data = await apiJson(`/api/services/vllm/launch-command?${qs}`);
          if (!stillOn("services", gen)) return;
          const cmdEl = $("vllm-cmd");
          const copyBtn = $("copy-cmd");
          if (cmdEl) cmdEl.textContent = data.command || "未能生成命令";
          if (copyBtn) {
            copyBtn.disabled = !data.command;
            copyBtn.dataset.cmd = data.command || "";
            copyBtn.textContent = "复制";
          }
          showFlash("vllm-msg", "ok", "启动命令已生成");
        },
        { gen, page: "services", flashId: "vllm-msg" },
      );
      if (stillOn("services", gen)) setBusy(submit, false);
    });
  }

  const copyBtn = $("copy-cmd");
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      const cmd = copyBtn.dataset.cmd || "";
      if (!cmd || !stillOn("services", gen)) return;
      const ok = await copyText(cmd);
      copyBtn.textContent = ok ? "已复制" : "复制失败";
      showFlash("vllm-msg", ok ? "ok" : "error", ok ? "启动命令已复制到剪贴板" : "复制失败，请手动选择命令框内容");
      setTimeout(() => {
        if (stillOn("services", gen)) copyBtn.textContent = "复制";
      }, 2000);
    });
  }

  hydrateLibraryPaths();
  loadOllama();
  loadVllm();
}

function renderSettings(gen) {
  const root = appRoot();
  if (!root) return;
  settingsDirty = false;
  setHtml(
    root,
    `
    ${pageHead("设置", "下载源、网络代理、并发、引擎地址和消息推送。")}
    <div id="set-msg" aria-live="polite"></div>
    <form id="set-form" class="settings-sections">
      <p id="set-loading" class="panel muted">正在加载当前配置…</p>
      <fieldset id="set-fields" disabled class="settings-sections" style="border:0;padding:0;margin:0;">
      <section class="panel section-card">
        <h3>镜像与鉴权</h3>
        <p class="lead">访问 Hugging Face 的镜像地址与 Token。已保存的 Token 留空即保持不变。</p>
        <div class="form-grid">
          <label class="field full"><span>Hugging Face 镜像地址</span><input id="hf_endpoint" autocomplete="off" required></label>
          <div class="field">
            <label class="field-name" for="hf_token">HF Token</label>
            <input id="hf_token" type="password" autocomplete="new-password" placeholder="粘贴 Token">
            <span id="hf_token_hint" class="hint"></span>
            <label class="checkbox-row" data-clear-row hidden><input type="checkbox" id="clear_hf_token"> 清除已保存的 HF Token</label>
          </div>
          <div class="field">
            <label class="field-name" for="modelscope_api_token">ModelScope Token</label>
            <input id="modelscope_api_token" type="password" autocomplete="new-password" placeholder="粘贴 Token">
            <span id="ms_token_hint" class="hint"></span>
            <label class="checkbox-row" data-clear-row hidden><input type="checkbox" id="clear_modelscope_api_token"> 清除已保存的 ModelScope Token</label>
          </div>
        </div>
      </section>
      <section class="panel section-card" id="net-section">
        <h3>网络与代理</h3>
        <p class="lead">客户内网访问不了 GitHub、Hugging Face 时：配置一个 HTTP 代理，没有海外同步节点也能直接从源站下载。保存后立即生效。</p>
        <div class="form-grid">
          <div class="field full">
            <label class="field-name" for="proxy_url">HTTP 代理地址</label>
            <input id="proxy_url" autocomplete="off" spellcheck="false" placeholder="例如 http://10.0.0.8:3128（可带 用户名:密码@）">
            <span id="proxy_preview" class="secret-preview" hidden></span>
            <span id="proxy_hint" class="hint"></span>
            <label class="checkbox-row" id="proxy_clear_row" hidden><input type="checkbox" id="clear_proxy_url"> 清除已保存的代理</label>
          </div>
          <label class="field"><span>哪些请求走代理</span>
            <select id="proxy_scope">
              <option value="all">全部外网请求（内网只能经代理出网）</option>
              <option value="overseas">仅海外源站（国内镜像、魔搭、HF 镜像直连）</option>
            </select>
          </label>
          <label class="field"><span>不走代理的地址（逗号分隔）</span><input id="proxy_no_proxy" autocomplete="off" spellcheck="false" placeholder="例如 harbor.corp,10.0.0.0/8"></label>
        </div>
        <p class="hint">本服务的 aria2、Ollama、vLLM 和内网镜像仓库始终直连。容器镜像和 Ollama 官方源分别由 Docker 守护进程、Ollama 服务拉取，需要在它们上面单独配置代理（自检会提示）。</p>
        <div class="actions notify-test-actions">
          <button type="button" id="net-check" class="btn">检测网络连通性</button>
          <span class="hint" id="net-check-hint">代理框里有新地址时，先用它检测、不保存。</span>
        </div>
        <div id="net-report" aria-live="polite"></div>
      </section>
      <section class="panel section-card">
        <h3>下载加速</h3>
        <p class="lead">同时下载的任务数与单文件连接数，保存后立即生效。</p>
        <div class="form-grid">
          <label class="field"><span>下载并发任务数</span><input id="download_concurrency" type="number" min="1" max="32" step="1" required></label>
          <label class="field"><span>aria2 单文件连接数</span><input id="aria2_connections" type="number" min="1" max="64" step="1" required></label>
        </div>
      </section>
      <section class="panel section-card">
        <h3>引擎地址</h3>
        <p class="lead">Ollama / vLLM 的访问地址，本机或远程均可。</p>
        <div class="form-grid">
          <label class="field"><span>Ollama 服务地址</span><input id="ollama_base_url" autocomplete="off" required></label>
          <label class="field"><span>vLLM 服务地址</span><input id="vllm_base_url" autocomplete="off" required></label>
        </div>
      </section>
      <section class="panel section-card">
        <h3>消息推送</h3>
        <p class="lead">按下方勾选的时机推送到群机器人。</p>
        <div class="form-grid">
          <div class="field full">
            <label class="field-name" for="notify_dingtalk_webhook">钉钉机器人 Webhook</label>
            <input id="notify_dingtalk_webhook" type="password" autocomplete="new-password" placeholder="粘贴 Webhook 地址">
            <span id="dingtalk_webhook_preview" class="secret-preview" hidden></span>
            <span id="dingtalk_webhook_hint" class="hint"></span>
            <label class="checkbox-row" data-clear-row hidden><input type="checkbox" id="clear_notify_dingtalk_webhook"> 清除钉钉 Webhook</label>
          </div>
          <div class="field full">
            <label class="field-name" for="notify_feishu_webhook">飞书机器人 Webhook</label>
            <input id="notify_feishu_webhook" type="password" autocomplete="new-password" placeholder="粘贴 Webhook 地址">
            <span id="feishu_webhook_preview" class="secret-preview" hidden></span>
            <span id="feishu_webhook_hint" class="hint"></span>
            <label class="checkbox-row" data-clear-row hidden><input type="checkbox" id="clear_notify_feishu_webhook"> 清除飞书 Webhook</label>
          </div>
          <div class="field full">
            <label class="field-name" for="notify_wecom_webhook">企业微信机器人 Webhook</label>
            <input id="notify_wecom_webhook" type="password" autocomplete="new-password" placeholder="粘贴 Webhook 地址">
            <span id="wecom_webhook_preview" class="secret-preview" hidden></span>
            <span id="wecom_webhook_hint" class="hint"></span>
            <label class="checkbox-row" data-clear-row hidden><input type="checkbox" id="clear_notify_wecom_webhook"> 清除企业微信 Webhook</label>
          </div>
        </div>
        <div class="notify-events">
          <span class="field-label">推送时机</span>
          <label class="checkbox-row"><input type="checkbox" id="notify_on_completed"> 下载完成</label>
          <label class="checkbox-row"><input type="checkbox" id="notify_on_failed"> 下载失败</label>
          <label class="checkbox-row"><input type="checkbox" id="notify_on_started"> 开始下载</label>
          <label class="checkbox-row"><input type="checkbox" id="notify_on_cancelled"> 任务取消</label>
        </div>
        <div class="actions notify-test-actions">
          <button type="button" id="notify-test-all" class="btn">发送测试消息</button>
        </div>
      </section>
      </fieldset>
      <div class="actions">
        <button class="primary" id="set-save" type="submit" disabled>保存设置</button>
        <button type="button" id="set-reload" hidden>重新加载</button>
      </div>
    </form>`,
  );

  const fields = [
    "hf_endpoint",
    "download_concurrency",
    "aria2_connections",
    "ollama_base_url",
    "vllm_base_url",
  ];
  const boolFields = [
    "notify_on_completed",
    "notify_on_failed",
    "notify_on_started",
    "notify_on_cancelled",
  ];
  const webhookHints = [
    [
      "dingtalk_webhook_hint",
      "dingtalk_webhook_preview",
      "notify_dingtalk_webhook_set",
      "notify_dingtalk_webhook_preview",
      "钉钉",
    ],
    [
      "feishu_webhook_hint",
      "feishu_webhook_preview",
      "notify_feishu_webhook_set",
      "notify_feishu_webhook_preview",
      "飞书",
    ],
    [
      "wecom_webhook_hint",
      "wecom_webhook_preview",
      "notify_wecom_webhook_set",
      "notify_wecom_webhook_preview",
      "企业微信",
    ],
  ];

  // Saved / not saved is carried by the placeholder; the clear box only appears
  // when there is something to clear (one place says it instead of four).
  const applySecretState = (inputId, configured, kind) => {
    const input = $(inputId);
    if (!input) return;
    input.placeholder = configured ? "已保存，留空保持不变" : kind === "Webhook" ? "粘贴 Webhook 地址" : "粘贴 Token";
    const row = input.parentElement && input.parentElement.querySelector("[data-clear-row]");
    if (row) row.hidden = !configured;
  };

  const applyWebhookHints = (data) => {
    webhookHints.forEach(([hintId, previewId, setKey, previewKey, label]) => {
      const hint = $(hintId);
      const preview = $(previewId);
      const configured = Boolean(data[setKey]);
      const masked = data[previewKey];
      if (preview) {
        if (configured && masked) {
          preview.hidden = false;
          preview.textContent = `当前：${masked}`;
        } else {
          preview.hidden = true;
          preview.textContent = "";
        }
      }
      if (hint) hint.textContent = "";
      applySecretState(`notify_${hintId.replace("_webhook_hint", "")}_webhook`, configured, "Webhook");
    });
  };

  const applyProxyState = (data) => {
    const input = $("proxy_url");
    const preview = $("proxy_preview");
    const hint = $("proxy_hint");
    const clearRow = $("proxy_clear_row");
    const scope = $("proxy_scope");
    const noProxy = $("proxy_no_proxy");
    if (scope && data.proxy_scope) scope.value = data.proxy_scope;
    if (noProxy) noProxy.value = data.proxy_no_proxy || "";
    if (input) {
      input.value = "";
      input.placeholder = data.proxy_set
        ? "已保存，留空保持不变"
        : "例如 http://10.0.0.8:3128（可带 用户名:密码@）";
    }
    if (preview) {
      preview.hidden = !data.proxy_set;
      preview.textContent = data.proxy_set ? `当前：${data.proxy_preview}` : "";
    }
    if (clearRow) clearRow.hidden = !data.proxy_set;
    const clear = $("clear_proxy_url");
    if (clear) clear.checked = false;
    if (hint) {
      hint.textContent =
        data.proxy_source === "env"
          ? `未在此配置，正在使用部署环境变量里的代理：${data.proxy_effective}`
          : data.proxy_set
            ? ""
            : "未配置代理：所有请求直连。";
    }
  };

  const markDirty = () => {
    settingsDirty = true;
  };
  const form = $("set-form");
  if (form) form.addEventListener("input", markDirty);
  if (form) form.addEventListener("change", markDirty);

  const hydrate = async () => {
    const reloadBtn = $("set-reload");
    if (reloadBtn) reloadBtn.hidden = true;
    await guarded(
      async () => {
        const data = await apiJson("/api/settings");
        if (!stillOn("settings", gen)) return;
        fields.forEach((key) => {
          const el = $(key);
          if (!el || data[key] == null) return;
          el.value = String(data[key]);
        });
        boolFields.forEach((key) => {
          const el = $(key);
          if (el) el.checked = Boolean(data[key]);
        });
        applySecretState("hf_token", data.hf_token_set, "Token");
        applySecretState("modelscope_api_token", data.modelscope_api_token_set, "Token");
        applyWebhookHints(data);
        applyProxyState(data);
        const loading = $("set-loading");
        if (loading) loading.remove();
        const fieldset = $("set-fields");
        if (fieldset) fieldset.disabled = false;
        const saveBtn = $("set-save");
        if (saveBtn) saveBtn.disabled = false;
        settingsDirty = false;
      },
      { gen, page: "settings", flashId: "set-msg" },
    );
    if (!stillOn("settings", gen)) return;
    if ($("set-loading")) {
      showFlash("set-msg", "error", "设置加载失败，请重试。");
      const reloadBtn2 = $("set-reload");
      if (reloadBtn2) {
        reloadBtn2.hidden = false;
        reloadBtn2.onclick = () => hydrate();
      }
    }
  };

  hydrate();

  const netBtn = $("net-check");
  if (netBtn) {
    netBtn.addEventListener("click", async () => {
      if (!stillOn("settings", gen)) return;
      const payload = {};
      const typed = ($("proxy_url")?.value || "").trim();
      if (typed) {
        payload.proxy_url = typed;
        payload.proxy_scope = $("proxy_scope")?.value || "all";
        payload.proxy_no_proxy = $("proxy_no_proxy")?.value || "";
      } else if ($("clear_proxy_url")?.checked) {
        payload.proxy_url = "";
      }
      setBusy(netBtn, true, "检测中…");
      const box = $("net-report");
      if (box) box.innerHTML = `<p class="muted">正在逐项检测（每项最多约 8 秒）…</p>`;
      await guarded(
        async () => {
          const report = await apiJson("/api/settings/network-check", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          if (!stillOn("settings", gen)) return;
          if (box) box.innerHTML = netReportHtml(report);
          box?.querySelectorAll("[data-copy-allow]").forEach((btn) =>
            btn.addEventListener("click", async () => {
              const hosts = (report.allowlist || []).map((item) => item.host).join("\n");
              const ok = await copyText(hosts);
              btn.textContent = ok ? "已复制" : "复制失败";
            }),
          );
        },
        { gen, page: "settings", flashId: "set-msg" },
      );
      if (stillOn("settings", gen)) setBusy(netBtn, false);
      if (box && box.textContent.includes("正在逐项检测")) box.innerHTML = "";
    });
  }

  const testBtn = $("notify-test-all");
  if (testBtn) {
    testBtn.addEventListener("click", async () => {
      if (!stillOn("settings", gen)) return;
      setBusy(testBtn, true, "发送中…");
      const payload = { channel: "all" };
      const ding = $("notify_dingtalk_webhook");
      const feishu = $("notify_feishu_webhook");
      const wecom = $("notify_wecom_webhook");
      if (ding && ding.value.trim()) payload.notify_dingtalk_webhook = ding.value.trim();
      if (feishu && feishu.value.trim()) payload.notify_feishu_webhook = feishu.value.trim();
      if (wecom && wecom.value.trim()) payload.notify_wecom_webhook = wecom.value.trim();
      await guarded(
        async () => {
          const result = await apiJson("/api/settings/notify-test", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          if (!stillOn("settings", gen)) return;
          const names = { dingtalk: "钉钉", feishu: "飞书", wecom: "企业微信" };
          const entries = Object.entries(result.results || {});
          const sent = entries.filter(([, status]) => status === "ok");
          const failed = entries.filter(([, status]) => status !== "ok" && status !== "未配置");
          const parts = entries.map(
            ([ch, status]) => `${names[ch] || ch}：${status === "ok" ? "成功" : status}`,
          );
          if (!sent.length && !failed.length) {
            showFlash("set-msg", "error", "没有可测试的 Webhook，请先填写至少一个。");
          } else {
            showFlash(
              "set-msg",
              failed.length ? "error" : "ok",
              `${parts.join("；")}。新填写的地址需点「保存设置」才会生效。`,
            );
          }
        },
        { gen, page: "settings", flashId: "set-msg" },
      );
      if (stillOn("settings", gen)) setBusy(testBtn, false);
    });
  }

  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!stillOn("settings", gen)) return;
    const required = {
      hf_endpoint: $("hf_endpoint"),
      download_concurrency: $("download_concurrency"),
      aria2_connections: $("aria2_connections"),
      ollama_base_url: $("ollama_base_url"),
      vllm_base_url: $("vllm_base_url"),
    };
    if (Object.values(required).some((el) => !el)) {
      showFlash("set-msg", "error", "设置表单未就绪，请刷新页面后重试。");
      return;
    }
    const concurrency = Number(required.download_concurrency.value);
    const connections = Number(required.aria2_connections.value);
    if (!Number.isInteger(concurrency) || concurrency < 1) {
      showFlash("set-msg", "error", "下载并发任务数必须是大于等于 1 的整数。");
      return;
    }
    if (!Number.isInteger(connections) || connections < 1) {
      showFlash("set-msg", "error", "aria2 连接数必须是大于等于 1 的整数。");
      return;
    }
    const body = {
      hf_endpoint: required.hf_endpoint.value.trim(),
      download_concurrency: concurrency,
      aria2_connections: connections,
      ollama_base_url: required.ollama_base_url.value.trim(),
      vllm_base_url: required.vllm_base_url.value.trim(),
      notify_on_completed: Boolean($("notify_on_completed")?.checked),
      notify_on_failed: Boolean($("notify_on_failed")?.checked),
      notify_on_started: Boolean($("notify_on_started")?.checked),
      notify_on_cancelled: Boolean($("notify_on_cancelled")?.checked),
    };
    const hfTokenEl = $("hf_token");
    const msTokenEl = $("modelscope_api_token");
    const hfToken = hfTokenEl ? hfTokenEl.value.trim() : "";
    const msToken = msTokenEl ? msTokenEl.value.trim() : "";
    if (hfToken) body.hf_token = hfToken;
    if (msToken) body.modelscope_api_token = msToken;
    const clearHf = $("clear_hf_token");
    const clearMs = $("clear_modelscope_api_token");
    if (clearHf && clearHf.checked) body.clear_hf_token = true;
    if (clearMs && clearMs.checked) body.clear_modelscope_api_token = true;

    const webhookInputs = [
      ["notify_dingtalk_webhook", "clear_notify_dingtalk_webhook"],
      ["notify_feishu_webhook", "clear_notify_feishu_webhook"],
      ["notify_wecom_webhook", "clear_notify_wecom_webhook"],
    ];
    webhookInputs.forEach(([inputId, clearId]) => {
      const el = $(inputId);
      const clearEl = $(clearId);
      const value = el ? el.value.trim() : "";
      if (value) body[inputId] = value;
      if (clearEl && clearEl.checked) body[clearId] = true;
    });

    const proxyEl = $("proxy_url");
    const proxyValue = proxyEl ? proxyEl.value.trim() : "";
    if (proxyValue) body.proxy_url = proxyValue;
    if ($("clear_proxy_url")?.checked) body.clear_proxy_url = true;
    if ($("proxy_scope")) body.proxy_scope = $("proxy_scope").value;
    if ($("proxy_no_proxy")) body.proxy_no_proxy = $("proxy_no_proxy").value;

    const saveBtn = $("set-save");
    setBusy(saveBtn, true, "保存中…");
    await guarded(
      async () => {
        const saved = await apiJson("/api/settings", {
          method: "PUT",
          body: JSON.stringify(body),
        });
        if (!stillOn("settings", gen)) return;
        if (hfTokenEl) hfTokenEl.value = "";
        if (msTokenEl) msTokenEl.value = "";
        if (clearHf) clearHf.checked = false;
        if (clearMs) clearMs.checked = false;
        webhookInputs.forEach(([inputId, clearId]) => {
          const el = $(inputId);
          const clearEl = $(clearId);
          if (el) el.value = "";
          if (clearEl) clearEl.checked = false;
        });
        applySecretState("hf_token", saved.hf_token_set, "Token");
        applySecretState("modelscope_api_token", saved.modelscope_api_token_set, "Token");
        applyWebhookHints(saved);
        applyProxyState(saved);
        boolFields.forEach((key) => {
          const el = $(key);
          if (el && saved[key] != null) el.checked = Boolean(saved[key]);
        });
        settingsDirty = false;
        showFlash(
          "set-msg",
          "ok",
          "设置已保存。",
        );
      },
      { gen, page: "settings", flashId: "set-msg" },
    );
    if (stillOn("settings", gen)) setBusy(saveBtn, false);
  });
}

const NET_STATUS = {
  ok: { label: "正常", chip: "ok" },
  warn: { label: "注意", chip: "status-paused" },
  fail: { label: "不通", chip: "status-failed" },
  skip: { label: "跳过", chip: "status-cancelled" },
};
const NET_VIA = { proxy: "经代理", direct: "直连", local: "本机" };

function netReportHtml(report) {
  const checks = report.checks || [];
  const groups = [];
  checks.forEach((c) => {
    let group = groups.find((g) => g.name === c.group);
    if (!group) groups.push((group = { name: c.group, rows: [] }));
    group.rows.push(c);
  });
  const s = report.summary || {};
  const proxy = report.proxy || {};
  const proxyLine = proxy.url
    ? `检测使用的代理：<code>${esc(proxy.url)}</code>${proxy.source === "test" ? "（未保存，仅本次检测）" : ""}`
    : "检测方式：全部直连（未配置代理）";
  const rows = groups
    .map(
      (g) => `
      <tr class="net-group"><th colspan="4">${esc(g.name)}</th></tr>
      ${g.rows
        .map((c) => {
          const st = NET_STATUS[c.status] || NET_STATUS.skip;
          const meta = [
            c.status !== "skip" ? NET_VIA[c.via] || "" : "",
            c.latency_ms != null ? `${c.latency_ms} ms` : "",
          ]
            .filter(Boolean)
            .join(" · ");
          const hints = (c.hints || []).map((h) => `<li>${esc(h)}</li>`).join("");
          return `<tr>
            <td><span class="chip ${st.chip}">${st.label}</span></td>
            <td><strong>${esc(c.name)}</strong>${c.target ? `<div class="hint mono">${esc(c.target)}</div>` : ""}</td>
            <td>${esc(c.detail || "")}${hints ? `<ul class="net-hints">${hints}</ul>` : ""}</td>
            <td class="hint nowrap">${esc(meta)}</td>
          </tr>`;
        })
        .join("")}`,
    )
    .join("");
  const advice = (report.advice || []).map((a) => `<li>${esc(a)}</li>`).join("");
  const allow = (report.allowlist || [])
    .map(
      (a) => `<tr><td class="mono">${esc(a.host)}</td><td>${esc(a.why)}</td><td>${
        a.required ? '<span class="chip status-running">必需</span>' : '<span class="hint">按需</span>'
      }</td></tr>`,
    )
    .join("");
  return `
    <div class="net-report">
      <p class="hint">${proxyLine} · 正常 ${s.ok || 0} · 注意 ${s.warn || 0} · 不通 ${s.fail || 0} · 跳过 ${s.skip || 0}</p>
      ${advice ? `<ul class="net-advice">${advice}</ul>` : ""}
      <table class="net-table"><tbody>${rows}</tbody></table>
      ${
        allow
          ? `<div class="net-allow-head"><h4>防火墙需放行的域名</h4><button type="button" class="btn" data-copy-allow>复制域名列表</button></div>
             <table class="net-table"><tbody>${allow}</tbody></table>`
          : ""
      }
    </div>`;
}

// ---- 模型部署 ---------------------------------------------------------------

const DEPLOY_STATUS = {
  pending: { label: "等待启动", chip: "status-running", bar: "status-running" },
  pulling: { label: "拉取镜像", chip: "status-running", bar: "status-running" },
  starting: { label: "启动中", chip: "status-running", bar: "status-running" },
  running: { label: "运行中", chip: "ok", bar: "status-completed" },
  unhealthy: { label: "异常", chip: "status-paused", bar: "status-paused" },
  stopped: { label: "已停止", chip: "status-cancelled", bar: "status-cancelled" },
  failed: { label: "失败", chip: "status-failed", bar: "status-failed" },
};
const DEPLOY_BUSY = new Set(["pending", "pulling", "starting"]);
const DEPLOY_MODEL_KEY = "dlmodel_deploy_model";
let deployCaps = null;

function deployHost() {
  return (deployCaps && deployCaps.public_host) || location.hostname || "127.0.0.1";
}

function deployBaseUrl(dep) {
  return `http://${deployHost()}:${dep.port}/v1`;
}

function deployModelName(dep) {
  return dep.engine === "vllm" ? dep.served_name : dep.model;
}

function deploySnippets(dep, apiKey) {
  const base = deployBaseUrl(dep);
  const model = deployModelName(dep);
  const key = dep.engine === "vllm" ? apiKey || "<API_KEY>" : "ollama";
  const body = JSON.stringify({ model, messages: [{ role: "user", content: "你好" }] });
  return {
    curl: `curl ${base}/chat/completions \\\n  -H "Authorization: Bearer ${key}" \\\n  -H "Content-Type: application/json" \\\n  -d '${body.replace(/'/g, "'\\''")}'`,
    python: `from openai import OpenAI\n\nclient = OpenAI(base_url="${base}", api_key="${key}")\nresp = client.chat.completions.create(\n    model="${model}",\n    messages=[{"role": "user", "content": "你好"}],\n)\nprint(resp.choices[0].message.content)`,
    env: `OPENAI_BASE_URL=${base}\nOPENAI_API_KEY=${key}\nOPENAI_MODEL=${model}`,
  };
}

function deployHandoffText(dep, apiKey) {
  const s = deploySnippets(dep, apiKey);
  return [
    `【模型服务交付】${dep.name}`,
    `接口类型：OpenAI 兼容（/v1/chat/completions、/v1/completions、/v1/models）`,
    `Base URL：${deployBaseUrl(dep)}`,
    `模型名：${deployModelName(dep)}`,
    dep.engine === "vllm" ? `API Key：${apiKey}` : "API Key：无需（可填任意值）",
    "",
    "curl 示例：",
    s.curl,
    "",
    "Python 示例：",
    s.python,
  ].join("\n");
}

const DEPLOY_ACT_BUSY = { start: "启动中…", stop: "停止中…", restart: "重启中…", delete: "删除中…" };

function deploySummary(dep, pendingAct) {
  const st = DEPLOY_STATUS[dep.status] || { label: dep.status, chip: "", bar: "" };
  const busy = DEPLOY_BUSY.has(dep.status);
  const engine = dep.engine === "vllm" ? "vLLM" : "Ollama";
  const canStop = busy || dep.status === "running" || dep.status === "unhealthy";
  const msgClass = dep.status === "failed" ? "task-message error" : "task-message";
  // While an action is in flight its button stays disabled with its busy label,
  // even though the 3 s poll repaints the card in the meantime.
  const actBtn = (act, cls, label) =>
    `<button type="button" class="${cls}" data-dep-act="${act}" data-id="${esc(dep.id)}"${act === "delete" ? ` data-name="${esc(dep.name)}"` : ""}${pendingAct ? " disabled" : ""}>${esc(pendingAct === act ? DEPLOY_ACT_BUSY[act] : label)}</button>`;
  return `
    <div class="task-top">
      <div class="task-main">
        <div class="task-title-row">
          <div class="task-title">${esc(dep.name)}</div>
          <span class="chip ${esc(st.chip)}">${esc(st.label)}</span>
        </div>
        <div class="task-meta">
          <span class="chip">${esc(engine)}</span>
          <span class="chip mono" title="调用时使用的模型名">${esc(deployModelName(dep))}</span>
          ${dep.port ? `<span class="chip mono">:${esc(dep.port)}</span>` : ""}
        </div>
      </div>
      <div class="task-actions">
        <button type="button" class="${dep.status === "running" ? "primary" : ""}" data-dep-act="detail" data-id="${esc(dep.id)}" aria-expanded="false">交付与测试</button>
        ${canStop ? actBtn("stop", "", "停止") : actBtn("start", "primary", "启动")}
        ${dep.status === "running" || dep.status === "unhealthy" ? actBtn("restart", "", "重启") : ""}
        ${actBtn("delete", "danger", "删除")}
      </div>
    </div>
    ${dep.message ? `<div class="${msgClass}">${esc(dep.message)}</div>` : ""}
    ${busy ? `<div class="progress-block"><div class="progress-track"><div class="progress-fill indeterminate"></div></div></div>` : ""}`;
}

function deployDetailHtml(dep) {
  const isVllm = dep.engine === "vllm";
  // On screen the key stays masked (the page may be shared or screenshotted);
  // the copy buttons carry the real one.
  const s = deploySnippets(dep, dep.api_key);
  const shown = deploySnippets(dep, dep.api_key_preview || dep.api_key);
  const keyRow = isVllm
    ? `<div class="kv-row"><span class="kv-label">API Key</span>
         <code class="mono kv-value" data-key-view data-key="${esc(dep.api_key)}" data-preview="${esc(dep.api_key_preview)}">${esc(dep.api_key_preview)}</code>
         <button type="button" data-copy-text="${esc(dep.api_key)}">复制</button>
         <button type="button" class="ghost" data-reveal-key>显示</button></div>`
    : `<div class="kv-row"><span class="kv-label">API Key</span><span class="hint">Ollama 不校验密钥（客户端可填任意值）。随附的 Ollama 默认只监听本机（OLLAMA_BIND=127.0.0.1）；对外交付需改为 0.0.0.0，并置于带鉴权的网关之后。</span></div>`;
  return `
    <div class="dep-tabs" role="tablist">
      <button type="button" role="tab" class="filter-chip active" data-tab="deliver" aria-selected="true">交付信息</button>
      <button type="button" role="tab" class="filter-chip" data-tab="test" aria-selected="false">在线测试</button>
      ${isVllm ? `<button type="button" role="tab" class="filter-chip" data-tab="logs" aria-selected="false">运行日志</button>` : ""}
    </div>
    <div class="dep-pane" data-pane="deliver">
      <div class="kv-row"><span class="kv-label">Base URL</span><code class="mono kv-value">${esc(deployBaseUrl(dep))}</code><button type="button" data-copy-text="${esc(deployBaseUrl(dep))}">复制</button></div>
      <div class="kv-row"><span class="kv-label">模型名</span><code class="mono kv-value">${esc(deployModelName(dep))}</code><button type="button" data-copy-text="${esc(deployModelName(dep))}">复制</button></div>
      ${keyRow}
      <p class="hint">任何 OpenAI 兼容客户端（OpenAI SDK、LangChain、Dify、Open WebUI 等）填入以上三项即可调用。${deployCaps && deployCaps.public_host ? "" : "地址按当前浏览器访问的主机生成，对外交付时可在 .env 设置 DEPLOY_PUBLIC_HOST。"}</p>
      <div class="snippet"><div class="snippet-head"><span>curl</span><button type="button" class="ghost" data-copy-text="${esc(s.curl)}">复制</button></div><pre class="cmd-box">${esc(shown.curl)}</pre></div>
      <div class="snippet"><div class="snippet-head"><span>Python（openai SDK）</span><button type="button" class="ghost" data-copy-text="${esc(s.python)}">复制</button></div><pre class="cmd-box">${esc(shown.python)}</pre></div>
      <div class="snippet"><div class="snippet-head"><span>环境变量</span><button type="button" class="ghost" data-copy-text="${esc(s.env)}">复制</button></div><pre class="cmd-box">${esc(shown.env)}</pre></div>
      <div class="actions mt"><button type="button" class="primary" data-copy-text="${esc(deployHandoffText(dep, dep.api_key))}">复制完整交付说明</button></div>
    </div>
    <div class="dep-pane" data-pane="test" hidden>
      <form class="dep-chat">
        <label class="field"><span>测试问题</span><textarea name="prompt" rows="3" maxlength="8000" required placeholder="例如：用一句话介绍你自己">用一句话介绍你自己</textarea></label>
        <div class="actions mt field-row">
          <label class="field" style="width:140px;margin:0;"><span>最大生成长度</span><input name="max_tokens" type="number" min="1" max="8192" value="256"></label>
          <button type="submit" class="primary">发送</button>
        </div>
      </form>
      <div class="dep-chat-out" aria-live="polite"></div>
    </div>
    ${isVllm ? `<div class="dep-pane" data-pane="logs" hidden>
      <div class="actions"><button type="button" data-logs-refresh>刷新日志</button><span class="hint">最近 300 行</span></div>
      <pre class="cmd-box dep-logs">点击「刷新日志」查看</pre>
    </div>` : ""}`;
}

function deployFormHtml() {
  const caps = deployCaps || {};
  const vllmOk = !!caps.docker;
  return `
    <div class="panel-title"><div><h2>新建部署</h2><p>选择引擎与模型；其余参数都有合理默认值，可直接部署。</p></div></div>
    <form id="dep-form" novalidate>
      <fieldset class="choice-set"><legend>推理引擎</legend>
        <div class="choice-grid">
          <label class="choice"><input type="radio" name="engine" value="vllm" ${vllmOk ? "checked" : "disabled"}><strong>vLLM（GPU 容器）</strong><span>${vllmOk ? "独立容器 · 高并发 · 每个部署一个 API Key" : "未启用：需挂载 Docker socket（见下方说明）"}</span></label>
          <label class="choice"><input type="radio" name="engine" value="ollama" ${vllmOk ? "" : "checked"}><strong>Ollama</strong><span>共用 Ollama 服务 · 常驻显存免冷启动</span></label>
        </div>
      </fieldset>
      <div class="form-grid mt-sm">
        <label class="field full"><span>模型</span><select id="dep-model" required><option value="">加载中…</option></select></label>
        <label class="field"><span>部署名称（可选）</span><input id="dep-name" maxlength="64" placeholder="默认同模型名"></label>
        <label class="field" data-only="vllm"><span>端口</span><input id="dep-port" type="number" min="1024" max="65535" placeholder="自动分配（8001 起）"></label>
        <label class="field" data-only="vllm"><span>对外模型名（可选）</span><input id="dep-served" maxlength="128" placeholder="默认：组织/模型"></label>
        <label class="field" data-only="vllm"><span>GPU</span><input id="dep-gpus" value="all" maxlength="64" placeholder="all / 0,1 / count:2"></label>
      </div>
      <label class="checkbox-row" data-only="ollama"><input type="checkbox" id="dep-keep" checked> 常驻显存（Ollama 重启后自动重新加载）</label>
      <details class="adv" data-only="vllm">
        <summary>高级参数</summary>
        <div class="form-grid mt-sm">
          <label class="field"><span>显存占用比例</span><input id="dep-gmu" type="number" min="0.1" max="0.99" step="0.05" value="0.9"></label>
          <label class="field"><span>最大上下文长度（可选）</span><input id="dep-mml" type="number" min="128" placeholder="默认取模型配置"></label>
          <label class="field"><span>张量并行数（可选）</span><input id="dep-tp" type="number" min="1" max="16" placeholder="默认等于 GPU 数"></label>
          <label class="field"><span>精度</span><select id="dep-dtype"><option value="auto">auto（推荐）</option><option>bfloat16</option><option>float16</option><option>half</option><option>float32</option></select></label>
          <label class="field"><span>量化</span><select id="dep-quant"><option value="">不量化 / 自动识别</option><option>awq</option><option>gptq</option><option>fp8</option><option>bitsandbytes</option><option>gguf</option><option>compressed-tensors</option></select></label>
          <label class="field"><span>共享内存</span><input id="dep-shm" value="8g" maxlength="8"></label>
          <label class="field full"><span>vLLM 镜像</span><input id="dep-image" maxlength="256" placeholder="${esc(caps.vllm_image || "vllm/vllm-openai:v0.11.2")}"></label>
          <label class="field full"><span>附加参数（可选）</span><input id="dep-extra" maxlength="2000" placeholder="--enable-prefix-caching --max-num-seqs 64"></label>
        </div>
        <label class="checkbox-row"><input type="checkbox" id="dep-trust"> 信任远程代码（--trust-remote-code，仅对可信模型开启）</label>
      </details>
      <div class="actions mt"><button type="submit" class="primary" id="dep-submit">开始部署</button><button type="button" id="dep-cancel">取消</button></div>
    </form>`;
}

function deployCapsNotice(caps) {
  if (!caps || caps.docker) {
    return caps && caps.gpu_runtime === false
      ? `<div class="flash info">Docker 中未检测到 NVIDIA 运行时；若 vLLM 部署报 GPU 错误，请在宿主机安装 NVIDIA Container Toolkit。</div>`
      : "";
  }
  return `<div class="flash info"><strong>vLLM 部署未启用：</strong>${esc(caps.docker_detail || "未挂载 Docker socket")}。在 <code>.env</code> 加两行 <code>COMPOSE_PATH_SEPARATOR=:</code> 与 <code>COMPOSE_FILE=docker-compose.yml:docker-compose.deploy.yml</code>，再执行 <code>docker compose up -d</code>。详见 README「模型部署」；Ollama 部署无需此步。</div>`;
}

function renderDeploy(gen) {
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    ${pageHead(
      "模型部署",
      "把已下载的模型一键部署为 OpenAI 兼容 API，生成地址、密钥与调用示例交付给使用方。",
      `<button type="button" class="primary" id="dep-new">新建部署</button>`,
    )}
    <div id="dep-msg" aria-live="polite"></div>
    <div id="dep-caps"></div>
    <section id="dep-form-panel" class="panel" hidden></section>
    <div id="dep-list" class="task-list">
      <div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div>
    </div>`,
  );

  const list = $("dep-list");
  const formPanel = $("dep-form-panel");
  let modelsCache = { vllm: null, ollama: null };
  let modelsReq = 0;
  // Model handed over from the library / a finished task: {engine, id?, path?, model?}.
  let handoff = null;
  try {
    handoff = JSON.parse(sessionStorage.getItem(DEPLOY_MODEL_KEY) || "null");
  } catch {
    handoff = null;
  }
  sessionStorage.removeItem(DEPLOY_MODEL_KEY);
  const pendingActs = new Map(); // deployment id -> action in flight (survives repaints)
  let refreshing = false;
  let refreshSeq = 0; // only the newest response may paint
  let lastPollError = "";

  const loadModels = async (engine) => {
    const select = $("dep-model");
    if (!select) return;
    const req = ++modelsReq;
    select.innerHTML = `<option value="">加载中…</option>`;
    try {
      if (!modelsCache[engine]) {
        modelsCache[engine] =
          engine === "vllm"
            ? (await apiJson("/api/models")).map((m) => ({ value: m.id, path: m.path, label: `${m.name}（${fmtBytes(m.size_bytes)}）` }))
            : (await apiJson("/api/services/ollama/models")).map((m) => ({ value: m.name, label: `${m.name}${m.size ? `（${fmtBytes(m.size)}）` : ""}` }));
      }
    } catch (err) {
      modelsCache[engine] = null;
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      if (!stillOn("deploy", gen) || req !== modelsReq) return;
      const where = engine === "ollama" ? "加载 Ollama 模型失败" : "加载模型库失败";
      select.innerHTML = `<option value="">${esc(where)}：${esc(msg)}${engine === "ollama" ? "（请到「引擎」页检查地址）" : ""}</option>`;
      return;
    }
    // A slower answer for the engine the user already switched away from must
    // not overwrite the list (submitting would then send the wrong engine's id).
    if (!stillOn("deploy", gen) || req !== modelsReq) return;
    const items = modelsCache[engine];
    select.innerHTML = items.length
      ? items.map((m) => `<option value="${esc(m.value)}">${esc(m.label)}</option>`).join("")
      : `<option value="">${engine === "vllm" ? "模型库为空：先下载一个 vLLM 目标的模型" : "Ollama 中还没有模型：先在下载页拉取"}</option>`;
    if (handoff && handoff.engine === engine && items.length) {
      const want = handoff;
      handoff = null; // one-shot: later engine switches start from a clean list
      const hit = items.find(
        (m) =>
          (want.id && m.value === want.id) ||
          (want.path && m.path === want.path) ||
          (want.model &&
            [want.model, want.model.replace(/^library\//, "")].some(
              (name) => m.value === name || m.value === `${name}:latest`,
            )),
      );
      if (hit) {
        select.value = hit.value;
      } else {
        // Never let the first option silently stand in for the requested model.
        select.insertAdjacentHTML("afterbegin", `<option value="">请选择模型</option>`);
        select.value = "";
        showFlash("dep-msg", "error", "未在列表中找到该模型（可能已被删除或移动），请手动选择。");
      }
    }
  };

  const currentEngine = () => {
    const picked = document.querySelector('#dep-form input[name="engine"]:checked');
    return picked ? picked.value : "ollama";
  };

  const syncEngine = () => {
    const engine = currentEngine();
    formPanel.querySelectorAll("[data-only]").forEach((el) => {
      el.hidden = el.getAttribute("data-only") !== engine;
    });
    loadModels(engine);
  };

  const openForm = () => {
    setHtml(formPanel, deployFormHtml());
    formPanel.hidden = false;
    if (handoff) {
      const radio = formPanel.querySelector(`input[name="engine"][value="${handoff.engine === "ollama" ? "ollama" : "vllm"}"]`);
      if (radio && !radio.disabled) radio.checked = true;
    }
    formPanel.querySelectorAll('input[name="engine"]').forEach((r) => r.addEventListener("change", syncEngine));
    syncEngine();
    $("dep-cancel").addEventListener("click", () => {
      formPanel.hidden = true;
      setHtml(formPanel, "");
    });
    $("dep-form").addEventListener("submit", submitForm);
    formPanel.scrollIntoView({ block: "nearest" });
  };

  const num = (id) => {
    const el = $(id);
    const v = el && el.value.trim();
    return v ? Number(v) : null;
  };

  const submitForm = async (event) => {
    event.preventDefault();
    const btn = $("dep-submit");
    if (!btn || btn.disabled) return;
    const engine = currentEngine();
    const model = $("dep-model").value;
    if (!model) {
      showFlash("dep-msg", "error", "请先选择要部署的模型");
      return;
    }
    const payload = { engine, model, name: $("dep-name").value.trim() || null };
    if (engine === "vllm") {
      Object.assign(payload, {
        port: num("dep-port"),
        served_name: $("dep-served").value.trim() || null,
        gpus: $("dep-gpus").value.trim() || "all",
        gpu_memory_utilization: num("dep-gmu") ?? 0.9,
        max_model_len: num("dep-mml"),
        tensor_parallel_size: num("dep-tp"),
        dtype: $("dep-dtype").value,
        quantization: $("dep-quant").value || null,
        shm_size: $("dep-shm").value.trim() || "8g",
        image: $("dep-image").value.trim() || null,
        extra_args: $("dep-extra").value.trim(),
        trust_remote_code: $("dep-trust").checked,
      });
    } else {
      payload.keep_alive = $("dep-keep").checked;
    }
    setBusy(btn, true, "提交中…");
    await guarded(
      async () => {
        const dep = await apiJson("/api/deployments", { method: "POST", body: JSON.stringify(payload) });
        if (!stillOn("deploy", gen)) return;
        formPanel.hidden = true;
        setHtml(formPanel, "");
        showFlash("dep-msg", "ok", `已提交部署「${dep.name}」，就绪后状态会变为「运行中」`);
        await refresh(true);
      },
      { gen, page: "deploy", flashId: "dep-msg" },
    );
    if (document.body.contains(btn)) setBusy(btn, false);
  };

  const paint = (deps) => {
    if (!deps.length) {
      setHtml(
        list,
        `<div class="empty"><strong>还没有部署</strong>点「新建部署」，或在模型库、已完成的任务上点「部署」。</div>`,
      );
      return;
    }
    list.querySelector(".empty")?.remove();
    const seen = new Set();
    deps.forEach((dep, index) => {
      seen.add(dep.id);
      let card = list.querySelector(`[data-dep="${CSS.escape(dep.id)}"]`);
      if (!card) {
        card = document.createElement("article");
        card.setAttribute("data-dep", dep.id);
        card.innerHTML = `<div class="dep-summary"></div><div class="dep-detail" hidden></div>`;
      }
      const ref = list.children[index];
      if (ref !== card) list.insertBefore(card, ref || null);
      const st = DEPLOY_STATUS[dep.status] || { bar: "" };
      card.className = `task-card dep-card ${st.bar}`;
      const summary = card.querySelector(".dep-summary");
      const expanded = !card.querySelector(".dep-detail").hidden;
      const html = deploySummary(dep, pendingActs.get(dep.id));
      if (summary.dataset.html !== html) {
        summary.innerHTML = html;
        summary.dataset.html = html;
        const toggle = summary.querySelector('[data-dep-act="detail"]');
        if (toggle) toggle.setAttribute("aria-expanded", String(expanded));
      }
    });
    list.querySelectorAll("[data-dep]").forEach((card) => {
      if (!seen.has(card.getAttribute("data-dep"))) card.remove();
    });
  };

  const refresh = async (force = false) => {
    if (refreshing && !force) return; // a slow server must not stack overlapping polls
    refreshing = true;
    const seq = ++refreshSeq;
    try {
      const deps = await apiJson("/api/deployments");
      if (!stillOn("deploy", gen) || seq !== refreshSeq) return;
      paint(deps);
      // The poll recovered: drop the error it left (other messages stay).
      const box = $("dep-msg");
      if (box && lastPollError && box.textContent.includes(lastPollError)) clearFlash("dep-msg");
      lastPollError = "";
    } catch (err) {
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      const box = $("dep-msg");
      lastPollError = msg;
      // Same failure every 3 s: don't re-announce it (and keep other messages).
      if (stillOn("deploy", gen) && !(box && box.textContent.includes(msg))) {
        showFlash("dep-msg", "error", msg);
      }
    } finally {
      if (seq === refreshSeq) refreshing = false;
    }
  };

  const openDetail = async (card, id, toggle) => {
    const detail = card.querySelector(".dep-detail");
    if (!detail.hidden) {
      detail.hidden = true;
      if (toggle) toggle.setAttribute("aria-expanded", "false");
      return;
    }
    const dep = await apiJson(`/api/deployments/${encodeURIComponent(id)}`);
    if (!stillOn("deploy", gen)) return;
    detail.innerHTML = deployDetailHtml(dep);
    detail.hidden = false;
    if (toggle) toggle.setAttribute("aria-expanded", "true");
  };

  const loadLogs = async (card, id) => {
    const box = card.querySelector(".dep-logs");
    if (!box) return;
    box.textContent = "加载中…";
    try {
      const data = await apiJson(`/api/deployments/${encodeURIComponent(id)}/logs?tail=300`);
      box.textContent = data.logs || "（暂无日志）";
      box.scrollTop = box.scrollHeight;
    } catch (err) {
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      box.textContent = `获取日志失败：${msg}`;
    }
  };

  const sendChat = async (form, id) => {
    const out = form.parentElement.querySelector(".dep-chat-out");
    const btn = form.querySelector('button[type="submit"]');
    const prompt = form.prompt.value.trim();
    if (!prompt) return;
    setBusy(btn, true, "生成中…");
    out.innerHTML = `<div class="task-message">正在请求模型…</div>`;
    try {
      const data = await apiJson(`/api/deployments/${encodeURIComponent(id)}/chat`, {
        method: "POST",
        body: JSON.stringify({
          messages: [{ role: "user", content: prompt }],
          max_tokens: Number(form.max_tokens.value) || 256,
        }),
      });
      const usage = data.usage || {};
      const stats = [
        `耗时 ${(data.latency_ms / 1000).toFixed(2)} 秒`,
        usage.completion_tokens != null ? `生成 ${usage.completion_tokens} tokens` : "",
        data.tokens_per_sec ? `${data.tokens_per_sec} tokens/s` : "",
        data.finish_reason === "length" ? "已达最大长度" : "",
      ].filter(Boolean);
      out.innerHTML = `<div class="chat-reply">${esc(data.content || "（空回复）")}</div><p class="hint">${esc(stats.join(" · "))}</p>`;
    } catch (err) {
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      out.innerHTML = `<div class="task-message error">${esc(msg)}</div>`;
    } finally {
      if (document.body.contains(btn)) setBusy(btn, false);
    }
  };

  // Until the capability check answers, the form would show vLLM as unavailable.
  setBusy($("dep-new"), true, "检查环境…");
  $("dep-new").addEventListener("click", () => (formPanel.hidden ? openForm() : formPanel.scrollIntoView({ block: "nearest" })));

  list.addEventListener("submit", (event) => {
    const form = event.target.closest("form.dep-chat");
    if (!form) return;
    event.preventDefault();
    sendChat(form, form.closest("[data-dep]").getAttribute("data-dep"));
  });

  list.addEventListener("click", async (event) => {
    const card = event.target.closest("[data-dep]");
    if (!card || !stillOn("deploy", gen)) return;
    const id = card.getAttribute("data-dep");
    const copyBtn = event.target.closest("button[data-copy-text]");
    if (copyBtn) {
      const ok = await copyText(copyBtn.getAttribute("data-copy-text") || "");
      // Toast (no target): copy happens deep inside a card, far from the page flash.
      showFlash(null, ok ? "ok" : "error", ok ? "已复制" : "复制失败，请手动选择");
      return;
    }
    if (event.target.closest("button[data-reveal-key]")) {
      const view = card.querySelector("[data-key-view]");
      const btn = event.target.closest("button[data-reveal-key]");
      const reveal = btn.textContent !== "隐藏";
      view.textContent = view.getAttribute(reveal ? "data-key" : "data-preview");
      btn.textContent = reveal ? "隐藏" : "显示";
      return;
    }
    const tab = event.target.closest("button[data-tab]");
    if (tab) {
      const name = tab.getAttribute("data-tab");
      card.querySelectorAll("button[data-tab]").forEach((b) => {
        b.classList.toggle("active", b === tab);
        b.setAttribute("aria-selected", String(b === tab));
      });
      card.querySelectorAll(".dep-pane").forEach((p) => (p.hidden = p.getAttribute("data-pane") !== name));
      if (name === "logs") loadLogs(card, id);
      return;
    }
    if (event.target.closest("button[data-logs-refresh]")) {
      loadLogs(card, id);
      return;
    }
    const btn = event.target.closest("button[data-dep-act]");
    if (!btn || btn.disabled) return;
    const act = btn.getAttribute("data-dep-act");
    if (act === "detail") {
      await guarded(() => openDetail(card, id, btn), { gen, page: "deploy", flashId: "dep-msg" });
      return;
    }
    if (act === "delete") {
      const name = btn.getAttribute("data-name") || id;
      if (!confirm(`确认删除部署「${name}」？\n将停止服务并删除容器，调用方会立即无法访问；模型文件不受影响。`)) return;
    }
    if (act === "stop" && !confirm("确认停止该部署？调用方将无法访问，之后可再次启动。")) return;
    pendingActs.set(id, act);
    setBusy(btn, true, DEPLOY_ACT_BUSY[act]);
    await guarded(
      async () => {
        await apiJson(`/api/deployments/${encodeURIComponent(id)}${act === "delete" ? "" : `/${act}`}`, {
          method: act === "delete" ? "DELETE" : "POST",
        });
        if (!stillOn("deploy", gen)) return;
        showFlash("dep-msg", "ok", { start: "已开始启动", stop: "已停止", restart: "正在重启", delete: "部署已删除" }[act]);
      },
      { gen, page: "deploy", flashId: "dep-msg" },
    );
    pendingActs.delete(id);
    if (document.body.contains(btn)) setBusy(btn, false);
    // Forced: the action's result must show even if a slow poll is mid-flight
    // (that older response is then discarded by the sequence check).
    if (stillOn("deploy", gen)) await refresh(true);
  });

  (async () => {
    try {
      deployCaps = await apiJson("/api/deployments/capabilities");
    } catch {
      deployCaps = null;
    }
    if (!stillOn("deploy", gen)) return;
    setHtml($("dep-caps"), deployCapsNotice(deployCaps));
    const newBtn = $("dep-new");
    if (newBtn) setBusy(newBtn, false);
    await refresh();
    if (handoff && handoff.engine !== "ollama" && !(deployCaps && deployCaps.docker)) {
      // vLLM model, vLLM deployments off: explain instead of a silent Ollama form.
      handoff = null;
      showFlash(
        "dep-msg",
        "error",
        deployCaps
          ? "该模型需用 vLLM 部署，当前未启用：按下方说明开启后再部署。"
          : "无法检测部署环境（网络或服务异常），请刷新重试。",
      );
      $("dep-caps")?.scrollIntoView({ block: "nearest" });
    } else if (handoff) {
      openForm();
    }
    if (stillOn("deploy", gen)) pollTimer = setInterval(() => refresh(), 3000);
  })();
}

// ---- 跨区域同步 ---------------------------------------------------------------

const SYNC_KINDS = {
  image: { label: "容器镜像", placeholder: "例如 nginx:1.27、ghcr.io/org/app:v1", target: "image" },
  ollama: { label: "Ollama 模型", placeholder: "例如 qwen3:8b", target: "ollama" },
  hf: { label: "HF 模型", placeholder: "例如 Qwen/Qwen3-8B（可加 @分支 或 @提交）", target: "vllm" },
  file: {
    label: "Release 文件",
    placeholder: "https://github.com/<用户>/<仓库>/releases/download/<标签>/<文件名>",
    target: "file",
  },
};
const SYNC_STATUS = {
  queued: { label: "排队中", chip: "status-queued", bar: "status-queued" },
  running: { label: "同步中", chip: "status-running", bar: "status-running" },
  succeeded: { label: "已同步", chip: "ok", bar: "status-completed" },
  failed: { label: "失败", chip: "status-failed", bar: "status-failed" },
  cancelled: { label: "已取消", chip: "status-cancelled", bar: "status-cancelled" },
};
const SYNC_BACKEND_LABEL = {
  github: "方案 A · GitHub Actions",
  node: "方案 B · 同步节点",
  local: "本机执行",
  mirror: "国内镜像已有",
  off: "未配置",
};

function syncCapsHtml(caps) {
  if (!caps) return "";
  if (caps.role === "sync") {
    const tail = caps.ready ? "" : ` ${esc(caps.detail)}`;
    if (caps.upstream) {
      // Cascade / DMZ gateway: show the order sources are tried in.
      const chain = (caps.cascade || []).map((step) => `<code>${esc(step)}</code>`).join(" → ");
      return `<div class="flash ${caps.ready ? "ok" : "info"}"><strong>本机是级联同步网关。</strong>内容写入 <code>${esc(caps.destination || "（未配置）")}</code>，依次尝试：${chain}。${tail}</div>`;
    }
    return `<div class="flash ${caps.ready ? "ok" : "info"}"><strong>本机是海外同步节点。</strong>从源站拉取后推送到 <code>${esc(caps.destination || "（未配置）")}</code>${caps.make_public ? "，并设为公开" : ""}。${tail}</div>`;
  }
  if (!caps.ready) {
    return `<div class="flash info"><strong>同步后端未启用：</strong>${esc(caps.detail)}。在 <code>.env</code> 设置 <code>SYNC_BACKEND=github</code>（方案 A，复用 GitHub Actions）或 <code>SYNC_BACKEND=node</code>（方案 B，自建海外同步节点），详见 README「跨区域同步」。</div>`;
  }
  const where = caps.backend === "github" ? caps.github_repo : caps.node_url;
  return `<div class="flash ok"><strong>${esc(SYNC_BACKEND_LABEL[caps.backend] || caps.backend)}</strong>（${esc(where || "")}）。国内镜像：<code>${esc(caps.mirror || "未配置")}</code>。${caps.auto ? "下载时国内源都不可用会自动申请同步。" : "自动申请已关闭（SYNC_AUTO=0），可在此手动申请。"}</div>`;
}

function syncCard(job) {
  const st = SYNC_STATUS[job.status] || { label: job.status, chip: "", bar: "" };
  const kind = SYNC_KINDS[job.kind] || { label: job.kind };
  const active = job.status === "queued" || job.status === "running";
  const total = Number(job.total_bytes) || 0;
  const done = Number(job.progress_bytes) || 0;
  const pct = total ? Math.min(100, Math.floor((done * 100) / total)) : null;
  const link = job.remote_url
    ? `<a href="${esc(job.remote_url)}" target="_blank" rel="noopener noreferrer">${
        job.backend === "github" ? "在 GitHub 查看" : job.backend === "local" ? "查看上游同步" : "在同步节点查看"
      }</a>`
    : "";
  return `<article class="task-card ${st.bar}" data-sync="${esc(job.id)}">
    <div class="task-top">
      <div class="task-main">
        <div class="task-title-row">
          <div class="task-title">${esc(job.ref)}</div>
          <span class="chip ${esc(st.chip)}">${esc(st.label)}</span>
        </div>
        <div class="task-meta">
          <span class="chip">${esc(kind.label)}</span>
          <span class="chip">${esc(SYNC_BACKEND_LABEL[job.backend] || job.backend)}</span>
          ${job.origin && job.origin.startsWith("task:") ? `<span class="chip muted-chip">下载任务自动申请</span>` : ""}
        </div>
      </div>
      <div class="task-actions">
        ${job.status === "succeeded" && SYNC_KINDS[job.kind] ? `<button type="button" class="primary" data-sync-act="download" data-id="${esc(job.id)}">下载</button>` : ""}
        ${active && job.backend !== "local" ? `<button type="button" data-sync-act="refresh" data-id="${esc(job.id)}">刷新</button>` : ""}
        ${active ? `<button type="button" data-sync-act="cancel" data-id="${esc(job.id)}">取消</button>` : `<button type="button" class="danger" data-sync-act="delete" data-id="${esc(job.id)}">删除</button>`}
      </div>
    </div>
    ${
      active
        ? `<div class="progress-block"><div class="progress-row"><span>${pct != null ? `${pct}% · ${esc(fmtBytes(done))} / ${esc(fmtBytes(total))}` : "等待同步端进度…"}</span></div><div class="progress-track"><div class="progress-fill ${pct == null ? "indeterminate" : ""}" style="${pct != null ? `width:${Math.max(pct, 1)}%` : ""}"></div></div></div>`
        : ""
    }
    ${job.message ? `<div class="task-message ${job.status === "failed" ? "error" : ""}">${esc(job.message)}</div>` : ""}
    ${job.target || link ? `<div class="model-path">${job.target ? `目标：${esc(job.target)}` : ""}${job.target && link ? " · " : ""}${link}</div>` : ""}
  </article>`;
}

function renderSync(gen) {
  const root = appRoot();
  if (!root) return;
  setHtml(
    root,
    `
    ${pageHead(
      "跨区域同步",
      "国内镜像缺少的模型、镜像与文件，由海外同步端从源站拉取并推送到镜像仓库，国内随后高速下载。",
    )}
    <div id="sync-msg" aria-live="polite"></div>
    <div id="sync-caps"></div>
    <section class="panel">
      <form id="sync-form" class="form-grid">
        <label class="field"><span>类型</span><select id="sync-kind">${Object.entries(SYNC_KINDS)
          .map(([v, k]) => `<option value="${v}">${esc(k.label)}</option>`)
          .join("")}</select></label>
        <label class="field"><span>名称或地址</span><input id="sync-ref" required maxlength="512" placeholder="${esc(SYNC_KINDS.image.placeholder)}"></label>
        <div class="actions full"><button type="submit" class="primary" id="sync-submit">申请同步</button><span class="hint">已同步过的内容会直接复用，不会重复传输。</span></div>
      </form>
    </section>
    <div id="sync-list" class="task-list"><div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div></div>`,
  );
  const list = $("sync-list");
  let refreshing = false;

  const refresh = async () => {
    if (refreshing) return;
    refreshing = true;
    try {
      const items = await apiJson("/api/sync/jobs");
      if (!stillOn("sync", gen)) return;
      setHtml(
        list,
        items.length
          ? items.map(syncCard).join("")
          : `<div class="empty"><strong>还没有同步记录</strong>在上方提交，或在下载时由系统自动申请。</div>`,
      );
    } catch (err) {
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      if (stillOn("sync", gen)) showFlash("sync-msg", "error", msg);
    } finally {
      refreshing = false;
    }
  };

  $("sync-kind").addEventListener("change", () => {
    $("sync-ref").placeholder = (SYNC_KINDS[$("sync-kind").value] || SYNC_KINDS.image).placeholder;
  });

  $("sync-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const btn = $("sync-submit");
    const ref = $("sync-ref").value.trim();
    if (!ref || btn.disabled) return;
    setBusy(btn, true, "提交中…");
    await guarded(
      async () => {
        const job = await apiJson("/api/sync/jobs", {
          method: "POST",
          body: JSON.stringify({ kind: $("sync-kind").value, ref }),
        });
        if (!stillOn("sync", gen)) return;
        $("sync-ref").value = "";
        showFlash("sync-msg", "ok", job.status === "succeeded" ? "国内镜像已有，无需同步" : "已提交同步申请");
        await refresh();
      },
      { gen, page: "sync", flashId: "sync-msg" },
    );
    if (document.body.contains(btn)) setBusy(btn, false);
  });

  list.addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-sync-act]");
    if (!btn || btn.disabled || !stillOn("sync", gen)) return;
    const id = btn.getAttribute("data-id");
    const act = btn.getAttribute("data-sync-act");
    if (act === "download") {
      const job = await apiJson(`/api/sync/jobs/${encodeURIComponent(id)}`);
      const kind = SYNC_KINDS[job.kind];
      let name = job.ref;
      let revision = "";
      if (job.kind === "hf") [name, revision] = job.ref.split("@");
      localStorage.setItem(
        DOWNLOAD_DRAFT_KEY,
        JSON.stringify({ name, source: "auto", target: kind.target, revision: revision === "main" ? "" : revision }),
      );
      location.hash = "#/download";
      return;
    }
    if (act === "delete" && !confirm("删除这条同步记录？不会影响镜像仓库中已同步的内容。")) return;
    setBusy(btn, true);
    await guarded(
      async () => {
        const path = `/api/sync/jobs/${encodeURIComponent(id)}${act === "delete" ? "" : `/${act}`}`;
        await apiJson(path, { method: act === "delete" ? "DELETE" : "POST" });
        if (stillOn("sync", gen)) await refresh();
      },
      { gen, page: "sync", flashId: "sync-msg" },
    );
    if (document.body.contains(btn)) setBusy(btn, false);
  });

  (async () => {
    try {
      const caps = await apiJson("/api/sync/capabilities");
      if (stillOn("sync", gen)) setHtml($("sync-caps"), syncCapsHtml(caps));
    } catch {
      /* the list request reports errors */
    }
    await refresh();
    if (stillOn("sync", gen)) pollTimer = setInterval(() => refresh(), 3000);
  })();
}

// ---- 离线包 ----------------------------------------------------------------

const BUNDLE_TO = { registry: "镜像仓库", local: "本机" };

function bundleJobCard(job) {
  const st = SYNC_STATUS[job.status] || { label: job.status, chip: "", bar: "" };
  const label =
    job.status === "running"
      ? job.direction === "export"
        ? "导出中"
        : "导入中"
      : job.status === "succeeded"
        ? "已完成"
        : st.label;
  const active = job.status === "queued" || job.status === "running";
  const total = Number(job.total_bytes) || 0;
  const done = Number(job.progress_bytes) || 0;
  const pct = total ? Math.min(100, Math.floor((done * 100) / total)) : null;
  const rows = (job.detail || [])
    .map(
      (d) => `<li class="${d.ok ? "" : "error"}">${d.ok ? "✓" : "✗"} ${esc(SYNC_KINDS[d.kind]?.label || d.kind)} · ${esc(d.ref)}${
        d.to ? ` → ${esc(BUNDLE_TO[d.to] || d.to)}` : ""
      }${d.message ? `<span class="hint">：${esc(d.message)}</span>` : ""}</li>`,
    )
    .join("");
  return `<article class="task-card ${st.bar}">
    <div class="task-top">
      <div class="task-main">
        <div class="task-title-row">
          <div class="task-title">${esc(job.file)}</div>
          <span class="chip ${esc(st.chip)}">${esc(label)}</span>
        </div>
        <div class="task-meta"><span class="chip">${job.direction === "export" ? "导出" : "导入"}</span><span class="hint">${esc(fmtTime(job.created_at))}</span></div>
      </div>
      <div class="task-actions">
        ${active ? `<button type="button" data-bjob="cancel" data-id="${esc(job.id)}">取消</button>` : `<button type="button" class="danger" data-bjob="delete" data-id="${esc(job.id)}">删除记录</button>`}
      </div>
    </div>
    ${
      active
        ? `<div class="progress-block"><div class="progress-row"><span>${pct != null ? `${pct}% · ${esc(fmtBytes(done))} / ${esc(fmtBytes(total))}` : "准备中…"}</span></div><div class="progress-track"><div class="progress-fill ${pct == null ? "indeterminate" : ""}" style="${pct != null ? `width:${Math.max(pct, 1)}%` : ""}"></div></div></div>`
        : ""
    }
    ${job.message ? `<div class="task-message ${job.status === "failed" ? "error" : ""}">${esc(job.message)}</div>` : ""}
    ${rows ? `<ul class="bundle-items">${rows}</ul>` : ""}
  </article>`;
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function renderBundles(gen) {
  const root = appRoot();
  if (!root) return;
  const items = [];
  setHtml(
    root,
    `
    ${pageHead(
      "离线包",
      "把已同步的模型、镜像与文件带进不能联网的环境：在能访问镜像仓库的机器上导出，拷贝到内网后导入。",
    )}
    <div id="bun-msg" aria-live="polite"></div>
    <section class="panel section-card">
      <h3>导出</h3>
      <p class="lead">从镜像仓库打包，格式是标准的 OCI 镜像布局（oras / skopeo 也能读取），导入时逐个文件校验 SHA-256。</p>
      <form id="bun-add" class="form-grid">
        <label class="field"><span>类型</span><select id="bun-kind">${Object.entries(SYNC_KINDS)
          .map(([v, k]) => `<option value="${v}">${esc(k.label)}</option>`)
          .join("")}</select></label>
        <label class="field"><span>名称或地址</span><input id="bun-ref" maxlength="512" placeholder="${esc(SYNC_KINDS.image.placeholder)}"></label>
        <div class="actions full"><button type="submit" class="btn" id="bun-add-btn">加入清单</button></div>
      </form>
      <ul id="bun-items" class="bundle-items"></ul>
      <div class="form-grid">
        <label class="field"><span>文件名（可选）</span><input id="bun-name" maxlength="128" placeholder="默认 dlmodel-日期-时间.tar"></label>
        <label class="checkbox-row field"><input type="checkbox" id="bun-sync" checked> 镜像仓库没有的内容先申请同步，再导出</label>
      </div>
      <div class="actions"><button type="button" class="primary" id="bun-export" disabled>导出离线包</button></div>
    </section>
    <section class="panel section-card">
      <h3>离线包文件</h3>
      <p class="lead" id="bun-dir">大文件建议直接拷贝到离线包目录，再在下面导入。</p>
      <div class="actions">
        <input type="file" id="bun-file" accept=".tar">
        <button type="button" class="btn" id="bun-upload">上传</button>
      </div>
      <div id="bun-files"></div>
      <div id="bun-panel"></div>
    </section>
    <h3 class="section-title">任务</h3>
    <div id="bun-jobs" class="task-list"><div class="empty"><div class="skeleton" style="width:40%;margin:0 auto 10px;"></div>加载中…</div></div>`,
  );

  const renderItems = () => {
    setHtml(
      $("bun-items"),
      items
        .map(
          (it, i) => `<li>${esc(SYNC_KINDS[it.kind].label)} · <code>${esc(it.ref)}</code> <button type="button" class="link-btn" data-rm="${i}">移除</button></li>`,
        )
        .join(""),
    );
    $("bun-export").disabled = !items.length;
  };

  let refreshing = false;
  const refresh = async () => {
    if (refreshing) return;
    refreshing = true;
    try {
      const data = await apiJson("/api/bundles");
      if (!stillOn("bundles", gen)) return;
      $("bun-dir").innerHTML = `大文件建议直接拷贝到离线包目录 <code>${esc(data.dir)}</code>，再在下面导入。`;
      setHtml(
        $("bun-files"),
        data.files.length
          ? `<table class="net-table bundle-files"><tbody>${data.files
              .map(
                (f) => `<tr><td class="mono">${esc(f.name)}</td><td class="hint nowrap">${esc(fmtBytes(f.size))}</td><td class="hint nowrap">${esc(f.modified)}</td>
                  <td class="nowrap"><button type="button" class="link-btn" data-bfile="inspect" data-name="${esc(f.name)}">查看内容</button>
                  <button type="button" class="link-btn" data-bfile="import" data-name="${esc(f.name)}">导入</button>
                  <button type="button" class="link-btn" data-bfile="download" data-name="${esc(f.name)}">下载</button>
                  <button type="button" class="link-btn danger-text" data-bfile="delete" data-name="${esc(f.name)}">删除</button></td></tr>`,
              )
              .join("")}</tbody></table>`
          : `<p class="muted">还没有离线包。</p>`,
      );
      setHtml(
        $("bun-jobs"),
        data.jobs.length
          ? data.jobs.map(bundleJobCard).join("")
          : `<div class="empty"><strong>还没有任务</strong>导出或导入后在这里查看进度。</div>`,
      );
    } catch (err) {
      const msg = networkMessage(err);
      if (msg === "unauthorized") return showLogin("登录已过期，请重新登录。");
      if (stillOn("bundles", gen)) showFlash("bun-msg", "error", msg);
    } finally {
      refreshing = false;
    }
  };

  $("bun-kind").addEventListener("change", () => {
    $("bun-ref").placeholder = (SYNC_KINDS[$("bun-kind").value] || SYNC_KINDS.image).placeholder;
  });
  $("bun-add").addEventListener("submit", (event) => {
    event.preventDefault();
    const ref = $("bun-ref").value.trim();
    if (!ref) return;
    items.push({ kind: $("bun-kind").value, ref });
    $("bun-ref").value = "";
    renderItems();
  });
  $("bun-items").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-rm]");
    if (!btn) return;
    items.splice(Number(btn.getAttribute("data-rm")), 1);
    renderItems();
  });

  $("bun-export").addEventListener("click", async () => {
    const btn = $("bun-export");
    if (!items.length || btn.disabled) return;
    setBusy(btn, true, "提交中…");
    await guarded(
      async () => {
        const body = { items, sync_missing: $("bun-sync").checked };
        const name = $("bun-name").value.trim();
        if (name) body.name = name.endsWith(".tar") ? name : `${name}.tar`;
        await apiJson("/api/bundles/export", { method: "POST", body: JSON.stringify(body) });
        if (!stillOn("bundles", gen)) return;
        items.length = 0;
        $("bun-name").value = "";
        renderItems();
        showFlash("bun-msg", "ok", "已开始导出，进度见下方任务。");
        await refresh();
      },
      { gen, page: "bundles", flashId: "bun-msg" },
    );
    if (document.body.contains(btn)) setBusy(btn, false);
    renderItems();
  });

  $("bun-upload").addEventListener("click", async () => {
    const file = $("bun-file").files[0];
    const btn = $("bun-upload");
    if (!file || btn.disabled) return showFlash("bun-msg", "error", "先选择一个 .tar 离线包文件。");
    setBusy(btn, true, "上传中…");
    await guarded(
      async () => {
        await apiJson(`/api/bundles/upload?name=${encodeURIComponent(file.name)}`, {
          method: "POST",
          body: file,
          headers: { "Content-Type": "application/x-tar" },
        });
        if (!stillOn("bundles", gen)) return;
        $("bun-file").value = "";
        showFlash("bun-msg", "ok", `已上传 ${file.name}`);
        await refresh();
      },
      { gen, page: "bundles", flashId: "bun-msg" },
    );
    if (document.body.contains(btn)) setBusy(btn, false);
  });

  const panel = $("bun-panel");
  $("bun-files").addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-bfile]");
    if (!btn || !stillOn("bundles", gen)) return;
    const name = btn.getAttribute("data-name");
    const act = btn.getAttribute("data-bfile");
    const path = `/api/bundles/files/${encodeURIComponent(name)}`;
    await guarded(
      async () => {
        if (act === "inspect") {
          const info = await apiJson(path);
          setHtml(
            panel,
            `<div class="flash info"><strong>${esc(name)}</strong>：${info.items.length} 项，共 ${esc(fmtBytes(info.total_bytes))}，导出于 ${esc(info.created || "")}，来源 <code>${esc(info.source || "")}</code>
              <ul class="bundle-items">${info.items
                .map((it) => `<li>${esc(SYNC_KINDS[it.kind]?.label || it.kind)} · <code>${esc(it.ref)}</code> <span class="hint">${esc(fmtBytes(it.size))}</span></li>`)
                .join("")}</ul></div>`,
          );
        } else if (act === "import") {
          setHtml(
            panel,
            `<div class="flash info"><strong>导入 ${esc(name)}</strong>
              <div class="bundle-import">
                <label class="checkbox-row"><input type="checkbox" id="bun-to-registry" checked> 推送到镜像仓库（内网所有 dlmodel 都能下载）</label>
                <label class="checkbox-row"><input type="checkbox" id="bun-to-local"> 写入本机（模型目录、Release 文件、Ollama、Docker）</label>
                <button type="button" class="primary" id="bun-import-go" data-name="${esc(name)}">开始导入</button>
              </div></div>`,
          );
        } else if (act === "download") {
          const { url } = await apiJson(`${path}/link`, { method: "POST" });
          location.href = url;
        } else if (act === "delete") {
          if (!confirm(`删除离线包 ${name}？文件会被永久删除。`)) return;
          await apiJson(path, { method: "DELETE" });
          setHtml(panel, "");
          await refresh();
        }
      },
      { gen, page: "bundles", flashId: "bun-msg" },
    );
  });

  panel.addEventListener("click", async (event) => {
    const btn = event.target.closest("#bun-import-go");
    if (!btn || btn.disabled) return;
    const to = [];
    if ($("bun-to-registry")?.checked) to.push("registry");
    if ($("bun-to-local")?.checked) to.push("local");
    if (!to.length) return showFlash("bun-msg", "error", "至少选择一个导入位置。");
    setBusy(btn, true, "提交中…");
    await guarded(
      async () => {
        await apiJson("/api/bundles/import", {
          method: "POST",
          body: JSON.stringify({ file: btn.getAttribute("data-name"), to }),
        });
        if (!stillOn("bundles", gen)) return;
        setHtml(panel, "");
        showFlash("bun-msg", "ok", "已开始导入，进度见下方任务。");
        await refresh();
      },
      { gen, page: "bundles", flashId: "bun-msg" },
    );
  });

  $("bun-jobs").addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-bjob]");
    if (!btn || btn.disabled) return;
    const id = btn.getAttribute("data-id");
    const act = btn.getAttribute("data-bjob");
    setBusy(btn, true);
    await guarded(
      async () => {
        const path = `/api/bundles/jobs/${encodeURIComponent(id)}${act === "cancel" ? "/cancel" : ""}`;
        await apiJson(path, { method: act === "cancel" ? "POST" : "DELETE" });
        if (stillOn("bundles", gen)) await refresh();
      },
      { gen, page: "bundles", flashId: "bun-msg" },
    );
  });

  (async () => {
    await refresh();
    if (stillOn("bundles", gen)) pollTimer = setInterval(() => refresh(), 3000);
  })();
}

const VIEWS = {
  download: renderDownload,
  tasks: renderTasks,
  library: renderLibrary,
  deploy: renderDeploy,
  sync: renderSync,
  bundles: renderBundles,
  services: renderServices,
  settings: renderSettings,
};

function route() {
  if (settingsDirty && currentPage() !== "settings") {
    if (!confirm("设置尚未保存，确定离开？")) {
      // replaceState fires no hashchange: assigning location.hash re-entered
      // route() asynchronously and re-rendered (wiping) the unsaved form.
      history.replaceState(null, "", "#/settings");
      return;
    }
    settingsDirty = false;
  }
  stopPoll();
  const page = currentPage();
  const wanted = `#/${page}`;
  if (location.hash !== wanted) history.replaceState(null, "", wanted);
  const gen = ++routeGen;
  markActiveNav(page);
  const view = VIEWS[page];
  if (typeof view === "function") view(gen);
  const root = appRoot();
  if (root) root.focus({ preventScroll: true });
}

async function showApp() {
  setNavVisible(true);
  const banner = $("demo-banner");
  if (banner) banner.hidden = !(demoInfo && demoInfo.demo);
  route();
}

async function boot() {
  const signout = $("signout");
  if (signout) {
    signout.addEventListener("click", async () => {
      const question = settingsDirty
        ? "设置尚未保存，退出后修改会丢失。确认退出登录？"
        : "确认退出登录？所有已登录的浏览器都会一并退出。";
      if (!confirm(question)) return;
      try {
        // Server-side logout revokes the session even if a copy of it leaked.
        await api("/api/auth/logout", { method: "POST" });
      } catch {
        /* offline / already invalid: still drop the local session */
      }
      localStorage.removeItem(TOKEN_KEY);
      showLogin();
    });
  }
  const brand = $("brand-home");
  if (brand) {
    brand.addEventListener("click", (event) => {
      const nav = $("nav");
      if (nav && nav.hidden) {
        event.preventDefault();
      }
    });
  }
  // Reload / tab close would drop unsaved settings without the hash-route guard.
  window.addEventListener("beforeunload", (event) => {
    if (!settingsDirty) return;
    event.preventDefault();
    event.returnValue = "";
  });
  window.addEventListener("hashchange", () => {
    if ($("nav") && $("nav").hidden) return;
    route();
  });
  try {
    demoInfo = await (await fetch("/api/demo")).json();
  } catch {
    demoInfo = null; // older backend or offline: just no demo affordances
  }
  if (await verifySession()) await showApp();
  else showLogin();
}

boot();
