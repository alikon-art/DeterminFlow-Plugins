const $ = (id) => document.getElementById(id);

// Core adds the session; a new conversation has none yet.
const session = new URLSearchParams(window.location.search).get("session");

// The panel turns into three columns from 768 pixels on. It stays below and is enlarged instead.
const PANEL_MAX_WIDTH = 767;
const PRESENCE_MS = 10_000;

let status = null; // The last answer of /status.
let failures = 0;
let forbidden = false;
let view = "";
let acting = false;
let confirming = false;
let problem = null; // Why the last action failed, shown while its view lasts: {view, text}.
let downloading = false; // This page has seen the download running.
let polls = 0;
let timer = 0;
let presenceAt = -Infinity;
let frame = null;
let frameUrl = "";

async function request(path, body, signal) {
  try {
    const response = await fetch(`/api/plugins/browser${path}`, body
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ session, ...body }), signal }
      : { cache: "no-store", signal });
    const data = await response.json();
    const message = typeof data.detail?.message === "string" ? data.detail.message.replace(/。$/, "") : "";
    return { ok: response.ok, code: response.status, data, message: message || "操作没有完成" };
  } catch {
    return { ok: false, code: 0, data: null, message: "连不上浏览器插件" };
  }
}

/* ---------- states ---------- */

const megabytes = (bytes, digits = 0) => (bytes / 1e6).toFixed(digits);
const start = (options = {}) => act("/start", options);

const VIEWS = {
  "": () => ({}),
  not_local: () => ({ title: "只能在运行 DeterminFlow 的电脑上使用浏览器" }),
  unreachable: () => ({ title: "连不上浏览器插件", action: "重新连接", run: refresh }),
  unsupported: () => ({ title: status.message.replace(/。$/, "") }),
  downloading: () => ({ title: "正在下载", progress: status.download }),
  not_downloaded: () => ({
    title: "需要先下载浏览器组件 agent-browser", notes: true,
    action: `从 GitHub 下载（${megabytes(status.download.total)} MB）`, run: download,
  }),
  download_failed: () => ({ title: status.download.error, action: "重新下载", run: download }),
  no_browser: () => ({
    title: "没有找到 Chrome", detail: "请先安装 Chrome，或在插件设置里填写浏览器程序路径。",
    action: "重新检查", run: refresh,
  }),
  busy: () => ({
    title: `会话《${status.owner.title}》正在使用浏览器`, detail: "接手后，那个会话的 Agent 将不能再操作它。",
    action: "由本会话接手", run: () => start({ take_over: true }),
  }),
  released: () => ({ title: "本会话已让出浏览器", action: "继续使用", run: start }),
  starting: () => ({ title: "正在启动…" }),
  error: () => ({ title: status.message.replace(/。$/, ""), action: "重试", run: start }),
  stopped: () => ({ title: "浏览器没有运行", action: "启动", run: start }),
  confirm: () => ({
    title: "清除浏览器数据？", detail: "浏览器会关闭，所有网站的登录状态、Cookie 和浏览记录都会删除，不能恢复。",
    action: "清除数据", run: () => act("/clear"), cancel: true,
  }),
};

function currentView() {
  if (forbidden) return "not_local";
  if (failures >= 2) return "unreachable";
  if (!status) return "";
  const { state, owner, released, download: file, panel_url: url } = status;
  if (state === "not_downloaded") return file.error ? "download_failed" : state;
  if (["unsupported", "downloading", "no_browser"].includes(state)) return state;
  if (owner && !owner.mine) return "busy";
  if (released) return "released";
  if (confirming && (state === "running" || problem || acting)) return "confirm";
  return state === "running" && !url ? "starting" : state;
}

function setText(element, text = "") {
  element.hidden = !text;
  // An unchanged text is left alone, so that it is not announced again.
  if (element.textContent !== text) element.textContent = text;
}

function render() {
  const previous = view;
  view = currentView();
  if (view !== "confirm") confirming = false;
  if (problem?.view !== view) problem = null;
  $("running").hidden = view !== "running";
  $("state").hidden = view === "running";
  if (view !== "running") closeMenu();
  // The panel stays loaded behind a question and a lost connection.
  if (view === "running") showPanel(status.panel_url);
  else if (!["", "confirm", "unreachable"].includes(view)) showPanel("");
  if (view === "running") return;

  const { title, detail, notes, progress, action, cancel } = VIEWS[view]();
  setText($("title"), title);
  setText($("detail"), detail);
  $("notes").hidden = !notes;
  $("progress").hidden = !progress;
  if (progress) {
    $("progress").max = progress.total;
    $("progress").value = progress.received;
  }
  setText($("received"), progress && `${megabytes(progress.received, 1)} / ${megabytes(progress.total)} MB`);
  $("state-problem").textContent = problem?.text ?? "";
  setText($("action"), action);
  $("action").disabled = $("cancel").disabled = acting;
  $("cancel").hidden = !cancel;
  if (cancel && previous !== view) $("cancel").focus();
}

/* ---------- requests ---------- */

async function refresh() {
  if (acting) return;
  const poll = ++polls;
  clearTimeout(timer);
  const reply = await request(`/status${session ? `?session=${encodeURIComponent(session)}` : ""}`,
    null, AbortSignal.timeout(15_000));
  if (poll !== polls) return; // A later request or an action has made this answer old.
  forbidden = reply.code === 403;
  failures = reply.ok || forbidden ? 0 : failures + 1;
  if (reply.ok) {
    status = reply.data;
    const finished = downloading && status.state !== "downloading";
    downloading = status.state === "downloading";
    if (finished && currentView() === "stopped") {
      await start();
      return;
    }
  }
  render();
  if (view === "running" && document.visibilityState === "visible" && Date.now() - presenceAt >= PRESENCE_MS - 500) {
    reportPresence();
  }
  const soon = failures === 1 || ["", "starting", "downloading"].includes(view);
  timer = setTimeout(refresh, soon ? 1000 : 3000);
}

function reportPresence() {
  presenceAt = Date.now();
  return request("/presence", { visible: true }, AbortSignal.timeout(5000));
}

/** One user action at a time. Answers to earlier polls are dropped. */
async function act(path, body = {}) {
  if (acting) return;
  acting = true;
  polls += 1;
  clearTimeout(timer);
  problem = null;
  render();
  const reply = await request(path, body);
  acting = false;
  // A lost connection and another session's use have views of their own.
  if (!reply.ok && reply.code && reply.data?.detail?.reason !== "browser_in_use") problem = { view, text: reply.message };
  if (path === "/download" && reply.ok) downloading = true;
  await refresh();
}

const download = () => act("/download");


$("action").addEventListener("click", () => VIEWS[view]().run());
$("cancel").addEventListener("click", cancelClear);

function cancelClear() {
  if (acting) return;
  confirming = false;
  problem = null;
  render();
  if (view === "running") $("more").focus();
}

/* ---------- panel ---------- */

function showPanel(url) {
  if (url === frameUrl) return;
  frameUrl = url;
  frame?.remove();
  frame = null;
  if (!url) return;
  frame = document.createElement("iframe");
  frame.title = "浏览器画面";
  fitPanel();
  frame.src = url;
  $("panel").append(frame);
}

function fitPanel() {
  const { width, height } = $("panel").getBoundingClientRect();
  if (!frame || !width || !height) return;
  const scale = Math.max(1, width / PANEL_MAX_WIDTH);
  frame.style.width = `${width / scale}px`;
  frame.style.height = `${height / scale}px`;
  frame.style.transform = scale > 1 ? `scale(${scale})` : "none";
}

new ResizeObserver(fitPanel).observe($("panel"));

/* ---------- input bar ---------- */

const field = $("text");
const waiting = []; // Texts on their way, in order; an empty one is Enter.
let sending = false;
let composing = false;

field.addEventListener("compositionstart", () => { composing = true; });
field.addEventListener("compositionend", () => { composing = false; });
field.addEventListener("keydown", (event) => {
  // Enter that picks an input method candidate. WebKit has already ended the composition by then and only
  // the key code tells.
  if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (event.repeat) return;
  waiting.push(field.value);
  field.value = "";
  sendWaiting();
});

async function sendWaiting() {
  if (sending) return;
  sending = true;
  while (waiting.length) {
    const reply = await request("/input", { text: waiting[0] });
    if (reply.ok) {
      waiting.shift();
      $("input-problem").textContent = "";
      continue;
    }
    // What came after it must not reach the page without it.
    while (composing) await new Promise((resolve) => setTimeout(resolve, 100));
    field.setRangeText(waiting.splice(0).join(""), 0, 0, "preserve");
    $("input-problem").textContent = reply.message;
    refresh();
  }
  sending = false;
}

$("focus").addEventListener("click", async () => {
  const reply = await request("/focus", {});
  $("input-problem").textContent = reply.ok ? "" : reply.message;
});

/* ---------- menu ---------- */

const menuItems = [...$("menu").querySelectorAll("button")];

function closeMenu() {
  $("menu").hidden = true;
  $("more").setAttribute("aria-expanded", "false");
}

$("more").addEventListener("click", () => {
  if (!$("menu").hidden) return closeMenu();
  $("menu").hidden = false;
  $("more").setAttribute("aria-expanded", "true");
  menuItems[0].focus();
});

$("menu").addEventListener("keydown", (event) => {
  const last = menuItems.length - 1;
  const at = menuItems.indexOf(document.activeElement);
  const target = { ArrowDown: at === last ? 0 : at + 1, ArrowUp: at <= 0 ? last : at - 1, Home: 0, End: last }[event.key];
  if (target !== undefined) {
    event.preventDefault();
    menuItems[target].focus();
  } else if (event.key === "Tab") {
    closeMenu();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!$("menu").hidden) {
    closeMenu();
    $("more").focus();
  } else if (view === "confirm") {
    cancelClear();
  }
});
document.addEventListener("pointerdown", (event) => {
  if (!event.target.closest("#menu, #more")) closeMenu();
});
// A click into the panel or anywhere else in DeterminFlow is only seen as lost focus.
window.addEventListener("blur", closeMenu);

$("release").addEventListener("click", () => {
  closeMenu();
  act("/release");
});
$("clear").addEventListener("click", () => {
  closeMenu();
  confirming = true;
  render();
});

/* ---------- start ---------- */

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") refresh();
});

(async () => {
  // First, so that a new conversation's browser already belongs to its session when the state is read.
  if (document.visibilityState === "visible") await reportPresence();
  refresh();
})();
