"use strict";

const statusLine = document.getElementById("status");
const button = document.getElementById("toggle");
const retry = document.getElementById("retry");
const embedded = window.parent !== window;
const pending = new Map();
let nextId = 0;
let handshake = null;
let nextAction = "show";
let writing = false;
let reading = false;
let hostVisible = true;
let wasVisible = false;
let copy = settingsCopy["zh-CN"];
let statusKeys = ["connecting"];

function setStatus(...keys) {
  statusKeys = keys;
  statusLine.textContent = keys.map(key => copy[key]).join(copy === settingsCopy.en ? " " : "");
}

function setLocale(locale) {
  const lang = settingsLanguage(locale);
  document.documentElement.lang = lang;
  copy = settingsCopy[lang];
  for (const node of document.querySelectorAll("[data-copy]")) node.textContent = copy[node.dataset.copy];
  setButtons();
  setStatus(...statusKeys);
}

function applyTheme(theme) {
  const root = document.documentElement;
  root.style.colorScheme = ["light", "dark"].includes(theme?.scheme) ? theme.scheme : "";
  for (const name of ["paper", "ink", "strong", "muted", "line", "button", "button-ink", "focus"]) {
    const value = theme?.tokens?.[name];
    if (typeof value === "string" && CSS.supports("color", value)) root.style.setProperty("--" + name, value);
    else root.style.removeProperty("--" + name);
  }
}

function rpcError(code, message) { return Object.assign(new Error(message), { code }); }

function request(method, params, timeout) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(rpcError(-32004)); }, timeout);
    pending.set(id, { resolve, reject, timer });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

window.addEventListener("message", event => {
  const response = event.data;
  if (!embedded || event.source !== window.parent || response?.jsonrpc !== "2.0") return;
  if (response.method === "ui/themeChanged") {
    applyTheme(response.params);
    return;
  }
  if (response.method === "ui/visibilityChanged" && typeof response.params?.visible === "boolean") {
    hostVisible = response.params.visible;
    visibilityChanged();
    return;
  }
  const slot = pending.get(response.id);
  if (!slot) return;
  clearTimeout(slot.timer);
  pending.delete(response.id);
  if (response.error) slot.reject(rpcError(response.error.code, response.error.message));
  else slot.resolve(response.result);
});

function initialize() {
  if (!handshake) {
    handshake = request("ui/initialize", { protocolVersion: 1 }, 3500).then(result => {
      if (result?.protocolVersion !== 1) throw rpcError(-32602);
      setLocale(result.locale || navigator.language);
      applyTheme(result.theme);
    }).catch(error => { handshake = null; throw error; });
  }
  return handshake;
}

async function tool(name, args = {}) {
  await initialize();
  // Allow Cage's two-minute confirmation window plus the tool's 60-second execution limit.
  const call = () => request("tools/call", { name, arguments: args }, 190000);
  let result;
  try {
    result = await call();
  } catch (error) {
    // Cage returns this error before dispatching to the tool when its view host restarts.
    if (error.code !== -32002 || error.message !== "call ui/initialize first") throw error;
    handshake = null;
    await initialize();
    result = await call();
  }
  if (result?.isError) throw rpcError(-32005);
  const text = result?.content?.find(item => item.type === "text");
  const state = result?.structuredContent ?? JSON.parse(text?.text ?? "null");
  if (typeof state?.enabled !== "boolean") throw rpcError(-32005);
  return state;
}

function setButtons() {
  button.disabled = !embedded || reading || writing;
  button.textContent = copy[nextAction];
  retry.hidden = !embedded;
  retry.disabled = reading || writing;
}

function show(state) {
  if (!state.enabled) {
    nextAction = "show";
    if (state.state === "running") setStatus("hidingPending", "retryHint");
    else setStatus("hidden");
    return;
  }
  nextAction = state.state === "error" ? "restart" : "hide";
  const messages = {
    "waiting-desktop": ["waiting"], "another-service": ["other"],
    hidden: ["showingPending", "retryHint"], starting: ["starting", "retryHint"],
    running: ["running"], error: ["error"],
  };
  setStatus(...(messages[state.state] || ["enabled"]));
}

function showFailure(error, action) {
  if (error.code === -32002) handshake = null;
  nextAction = "show";
  const reason = ({
    [-32001]: "refused", [-32002]: "forbidden", [-32003]: "unavailable",
    [-32004]: "timeout", [-32602]: "unsupported",
  })[error.code];
  setStatus(action, reason || "failed");
}

function visibilityChanged() {
  const visible = embedded && hostVisible && !document.hidden;
  const entered = visible && !wasVisible;
  wasVisible = visible;
  if (entered) void refresh();
}

async function refresh() {
  if (!embedded || writing || reading) return;
  reading = true;
  setStatus("reading", "approval");
  setButtons();
  try {
    show(await tool("xiaoke_overlay_status"));
  } catch (error) {
    showFailure(error, "readFailed");
  } finally {
    reading = false;
    setButtons();
  }
}

button.addEventListener("click", async () => {
  if (!embedded || reading || writing) return;
  const desired = nextAction !== "hide";
  writing = true;
  setStatus({ show: "showing", hide: "hiding", restart: "restarting" }[nextAction], "approval");
  setButtons();
  try {
    show(await tool("xiaoke_overlay_visible", { enabled: desired }));
  } catch (error) {
    showFailure(error, "writeFailed");
  } finally {
    writing = false;
    setButtons();
  }
});

retry.addEventListener("click", refresh);
document.addEventListener("visibilitychange", visibilityChanged);
setLocale(navigator.language);
if (embedded) {
  visibilityChanged();
} else {
  setStatus("offline");
}
