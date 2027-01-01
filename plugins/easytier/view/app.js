"use strict";
const el = id => document.getElementById(id);
const messages = {
  "zh-CN": {
    disconnected: "未连接", connecting: "正在连接", ready: "映射已就绪", unknown: "状态未知",
    install: "安装 EasyTier Core 2.7.2",
    instructions: "从官方发布页获取适合当前环境架构的 Linux 版本。将 easytier-core 放到以下位置，授予执行权限后重新检查。",
    release: "复制官方发布页地址", retry: "重新检查",
    private: "私有网络", network: "网络名称", secret: "网络密钥（仅本次）",
    peerLabel: "TCP 节点", local: "本机虚拟 IPv4（默认 /24）",
    service: "目标服务", remote: "设备虚拟 IPv4", portLabel: "TCP 端口",
    notice: "仅连接你有权访问的私网和服务。", connect: "连接", disconnect: "断开连接", cancel: "取消连接",
    localAddress: "环境内的本地地址", copy: "复制地址", copied: "已复制",
    pending: "正在等待私网节点响应…",
    use: "请在环境内的应用中使用此地址。目标服务是否可用，以应用连接结果为准。",
    unavailable: "无法读取连接状态。请确认环境已启动、插件已启用，再重新检查。",
    invalid: "请检查连接参数。", identity: "请输入有效的网络名称和密钥。",
    peer: "请按 tcp://主机名或IPv4:端口 的格式填写单个节点。", port: "端口应为 1 到 65535 之间的整数。",
    subnet: "请填写同一私有子网内两个不同的虚拟 IPv4 地址。可在本机地址后指定前缀长度，如 /16。",
    version: "需要官方 EasyTier Core 2.7.2。请检查环境内的 ~/.local/bin/easytier-core。",
    start: "无法启动 EasyTier。请检查可执行文件的架构、版本和权限。",
    stopped: "EasyTier 已退出。请检查程序和连接参数后重试。", lost: "私网连接已中断，请重新连接。",
    timeout: "连接超时。请检查当前联网状态、TCP 节点和私网配置。", identity_mismatch: "私网验证失败。请核对网络名称和密钥。",
    active: "已有连接，请先断开。", copyFailed: "复制失败，请手动选择地址。"
  },
  "zh-TW": {
    disconnected: "未連線", connecting: "正在連線", ready: "對應已就緒", unknown: "狀態未知",
    install: "安裝 EasyTier Core 2.7.2",
    instructions: "從官方發行頁取得適合目前環境架構的 Linux 版本。將 easytier-core 放到以下位置，授予執行權限後重新檢查。",
    release: "複製官方發行頁網址", retry: "重新檢查",
    private: "私人網路", network: "網路名稱", secret: "網路密鑰（僅限本次）",
    peerLabel: "TCP 節點", local: "本機虛擬 IPv4（預設 /24）",
    service: "目標服務", remote: "裝置虛擬 IPv4", portLabel: "TCP 連接埠",
    notice: "僅連線至您有權存取的私人網路和服務。", connect: "連線", disconnect: "中斷連線", cancel: "取消連線",
    localAddress: "環境內的本機位址", copy: "複製位址", copied: "已複製",
    pending: "正在等候私人網路節點回應…",
    use: "請在環境內的應用程式中使用此位址。目標服務是否可用，以應用程式的連線結果為準。",
    unavailable: "無法讀取連線狀態。請確認環境已啟動、外掛程式已啟用，再重新檢查。",
    invalid: "請檢查連線參數。", identity: "請輸入有效的網路名稱和密鑰。",
    peer: "請以 tcp://主機名稱或IPv4:連接埠 的格式填寫單一節點。", port: "連接埠應為 1 到 65535 之間的整數。",
    subnet: "請填寫同一私人子網路內兩個不同的虛擬 IPv4 位址。可在本機位址後指定前綴長度，例如 /16。",
    version: "需要官方 EasyTier Core 2.7.2。請檢查環境內的 ~/.local/bin/easytier-core。",
    start: "無法啟動 EasyTier。請檢查執行檔的架構、版本和權限。",
    stopped: "EasyTier 已結束。請檢查程式和連線參數後重試。", lost: "私人網路連線已中斷，請重新連線。",
    timeout: "連線逾時。請檢查目前的網路狀態、TCP 節點和私人網路設定。", identity_mismatch: "私人網路驗證失敗。請核對網路名稱和密鑰。",
    active: "已有連線，請先中斷。", copyFailed: "複製失敗，請手動選取位址。"
  },
  en: {
    disconnected: "Disconnected", connecting: "Connecting", ready: "Mapping ready", unknown: "Status unknown",
    install: "Install EasyTier Core 2.7.2",
    instructions: "Get the Linux release for this environment’s architecture. Place easytier-core at the path below, give it execute permission and check again.",
    release: "Copy official release URL", retry: "Check again",
    private: "Private network", network: "Network name", secret: "Network key (this session only)",
    peerLabel: "TCP peer", local: "Local virtual IPv4 (default /24)",
    service: "Target service", remote: "Device virtual IPv4", portLabel: "TCP port",
    notice: "Only connect to networks and services you are authorized to use.", connect: "Connect", disconnect: "Disconnect", cancel: "Cancel",
    localAddress: "Local address", copy: "Copy address", copied: "Copied",
    pending: "Waiting for the private network peer…",
    use: "Use this address in an app in this environment. The app will verify whether the service responds.",
    unavailable: "Status unavailable. Start the environment, enable the plugin and check again.",
    invalid: "Check the connection details.", identity: "Enter a valid network name and key.",
    peer: "Enter a single TCP peer, such as tcp://edge.example.org:11010.", port: "Enter a port number from 1 to 65535.",
    subnet: "Use two distinct virtual IPv4 addresses in the same private subnet. Add a prefix length such as /16 to the local address if needed.",
    version: "Official EasyTier Core 2.7.2 is required. Check ~/.local/bin/easytier-core in this environment.",
    start: "EasyTier could not start. Check the executable’s architecture, version and permissions.",
    stopped: "EasyTier exited. Check the executable and connection details and try again.", lost: "Network connection lost. Connect again.",
    timeout: "Connection timed out. Check network access, the TCP peer and private network settings.", identity_mismatch: "Authentication failed. Check the network name and key.",
    active: "Disconnect the current session first.", copyFailed: "Copy failed. Select the address manually."
  }
};

const waiting = new Map();
let text = messages.en, next = 0, revision = 0, timer;
function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++next;
    const timeout = setTimeout(() => { waiting.delete(id); reject(); }, 12000);
    waiting.set(id, { resolve, reject, timeout });
    parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}
function theme({ scheme, tokens }) {
  const style = document.documentElement.style;
  style.colorScheme = scheme;
  for (const [key, value] of Object.entries(tokens)) style.setProperty("--" + key, value);
}
window.addEventListener("message", ({ source, data }) => {
  if (source !== parent || data?.jsonrpc !== "2.0") return;
  if (data.method === "ui/themeChanged") return theme(data.params);
  const pending = waiting.get(data.id);
  if (!pending) return;
  waiting.delete(data.id);
  clearTimeout(pending.timeout);
  if (data.error) pending.reject();
  else pending.resolve(data.result);
});

function render({ state, address, target, error, installed }) {
  const active = state === "connecting" || state === "ready";
  el("status").textContent = text[state];
  el("status").dataset.state = state;
  el("settings").hidden = state !== "disconnected" || installed === false;
  el("install").hidden = installed !== false;
  el("setup").hidden = installed !== false && state !== "unknown";
  el("release").hidden = installed !== false;
  el("retry").textContent = text.retry;
  el("session").hidden = !active;
  el("mapping").hidden = state !== "ready";
  el("address").textContent = address || "";
  el("target").textContent = target || "";
  el("detail").textContent = state === "ready" ? text.use : text.pending;
  el("disconnect").textContent = state === "ready" ? text.disconnect : text.cancel;
  el("error").textContent = error && error !== "missing" ? text[error] || text.invalid : "";
  if (active) timer = setTimeout(() => update("status"), state === "connecting" ? 650 : 5000);
}

async function update(action, args = {}) {
  const current = ++revision;
  clearTimeout(timer);
  if (action !== "status") {
    el("connect").disabled = el("disconnect").disabled = true;
    el("error").textContent = "";
  }
  try {
    const result = await request("tools/call", { name: "easytier_" + action, arguments: args });
    if (current === revision) render(result.structuredContent);
  } catch {
    if (current === revision) render({ state: "unknown", error: "unavailable" });
  } finally {
    if (current === revision) el("connect").disabled = el("disconnect").disabled = false;
  }
}

el("connect").onclick = () => {
  for (const input of document.querySelectorAll("input")) if (!input.reportValidity()) return;
  const args = {
    network: el("network").value, secret: el("secret").value, peer: el("peer").value.trim(),
    local_ip: el("local_ip").value.trim(), target_ip: el("target_ip").value.trim(),
    target_port: Number(el("target_port").value)
  };
  el("secret").value = "";
  update("connect", args);
};
el("disconnect").onclick = () => update("disconnect");
async function copy(button, value) {
  el("error").textContent = "";
  try {
    await request("ui/copy", { text: value });
    button.textContent = text.copied;
    setTimeout(() => { button.textContent = text[button.dataset.text]; }, 1600);
  } catch {
    if (button.closest("[hidden]")) return;
    button.textContent = text[button.dataset.text];
    el("error").textContent = text.copyFailed;
    if (button === el("release")) {
      const url = document.createElement("code");
      url.textContent = value;
      el("error").append(url);
    }
  }
}
el("copy").onclick = () => copy(el("copy"), el("address").textContent);
el("release").onclick = () => copy(el("release"), "https://github.com/EasyTier/EasyTier/releases/tag/v2.7.2");

async function initialize() {
  el("retry").disabled = true;
  try {
    const init = await request("ui/initialize", { protocolVersion: 1 });
    theme(init.theme);
    const locale = init.locale in messages ? init.locale : "en";
    document.documentElement.lang = locale;
    text = messages[locale];
    for (const node of document.querySelectorAll("[data-text]")) node.textContent = text[node.dataset.text];
    await update("status");
  } catch {
    render({ state: "unknown", error: "unavailable" });
  } finally {
    el("retry").disabled = false;
  }
}
el("retry").onclick = initialize;
initialize();
