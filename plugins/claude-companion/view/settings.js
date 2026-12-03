"use strict";

const statusLine = document.getElementById("status");
const button = document.getElementById("toggle");
const retry = document.getElementById("retry");
const embedded = window.parent !== window;
const pending = new Map();
let nextId = 0;
let handshake = null;
let enabled = null;
let writing = false;
let reading = false;
let hostVisible = true;
let wasVisible = false;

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
  button.textContent = enabled === true ? "隐藏挂件" : "显示挂件";
  retry.hidden = !embedded;
  retry.disabled = reading || writing;
}

function show(state) {
  enabled = state.enabled;
  if (!enabled) {
    statusLine.textContent = state.state === "running" ? "已请求隐藏小克。可重新读取状态查看进度。" : "小克已隐藏。";
  } else {
    statusLine.textContent = ({
      "waiting-desktop": "等待默认 Claude Desktop 启动。",
      "another-service": "另一插件服务实例正在管理小克。",
      hidden: "已请求显示小克。可重新读取状态查看进度。",
      starting: "小克正在启动。可重新读取状态查看进度。",
      running: "小克已启动，回到 Claude Desktop 即可查看。",
      error: "小克启动失败，请查看 Cage 插件日志。",
    })[state.state] || "小克已启用。";
  }
}

function showFailure(error, action) {
  if (error.code === -32002) handshake = null;
  enabled = null;
  const reason = ({
    [-32001]: "Cage 未确认这次调用。可重新授权后再试。",
    [-32002]: "Cage 暂未允许调用挂件工具。请确认插件已启用。",
    [-32003]: "挂件服务未就绪。请确认 Cage 环境运行正常，插件已启用。",
    [-32004]: "等待 Cage 响应超时。请检查是否有待处理的确认窗口。",
    [-32602]: "工作台与设置页的协议不兼容。请核对 Cage 版本。",
  })[error.code];
  statusLine.textContent = action + (reason || "请检查 Cage 插件日志，或重新读取状态。");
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
  statusLine.textContent = "正在读取挂件状态。如 Cage 弹出授权窗口，请处理本次请求。";
  setButtons();
  try {
    show(await tool("xiaoke_overlay_status"));
  } catch (error) {
    showFailure(error, "暂时无法读取状态。");
  } finally {
    reading = false;
    setButtons();
  }
}

button.addEventListener("click", async () => {
  if (!embedded || reading || writing) return;
  const desired = enabled !== true;
  writing = true;
  statusLine.textContent = (desired ? "正在请求显示小克。" : "正在请求隐藏小克。") +
    "如 Cage 弹出授权窗口，请处理本次请求。";
  setButtons();
  try {
    show(await tool("xiaoke_overlay_visible", { enabled: desired }));
  } catch (error) {
    showFailure(error, "尚未确认本次操作。");
  } finally {
    writing = false;
    setButtons();
  }
});

retry.addEventListener("click", refresh);
document.addEventListener("visibilitychange", visibilityChanged);
if (embedded) {
  setButtons();
  visibilityChanged();
} else {
  statusLine.textContent = "请从 Cage 左侧打开「小克」以管理挂件。";
}
