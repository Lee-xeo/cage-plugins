"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
let next = 0, preview = null, networkSetupAvailable = false;
function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++next;
    pending.set(id, {resolve, reject});
    parent.postMessage({jsonrpc: "2.0", id, method, params}, "*");
  });
}
function theme(value) {
  const style = document.documentElement.style;
  style.colorScheme = value.scheme;
  for (const [name, color] of Object.entries(value.tokens || {})) {
    style.setProperty("--" + name, color);
  }
}
window.addEventListener("message", event => {
  const data = event.data;
  if (event.source !== parent || data?.jsonrpc !== "2.0") return;
  if (data.method === "ui/themeChanged") return theme(data.params);
  const call = pending.get(data.id);
  if (!call) return;
  pending.delete(data.id);
  if (data.error) call.reject(new Error(data.error.code === -32001 ? "操作未获允许。" : data.error.message));
  else call.resolve(data.result);
});
async function tool(name, args = {}) {
  const result = await request("tools/call", {name, arguments: args});
  if (result.isError) throw new Error(result.content[0].text);
  return result.structuredContent || JSON.parse(result.content[0].text);
}
function show(id) {
  for (const section of document.querySelectorAll("section")) section.hidden = section.id !== id;
  el("history").hidden = id === "review" || id === "confirm";
  el("mode").hidden = id !== "review" && id !== "pick";
  if (id !== "review" && id !== "confirm") {
    preview = null;
    el("label").value = "";
    document.querySelectorAll("#review dd[id], #summary, #effect").forEach(item => item.textContent = "");
  }
  if (id !== "saved") el("items").replaceChildren();
  el("message").textContent = "";
}
async function run(message, action) {
  const status = el("message");
  status.className = "";
  status.textContent = message;
  const busy = flag => document.querySelectorAll("button,input").forEach(item => item.disabled = flag);
  busy(true);
  try {
    await action();
    if (status.textContent === message) status.textContent = "";
  } catch (e) {
    status.className = "error";
    status.textContent = e.message;
  } finally {
    busy(false);
  }
}
function saved(records, created = false) {
  show("saved");
  el("hint").textContent = created ? "独立环境已创建。打开后配置本机线路；初始化时恢复包内浏览器及客户端授权，请分别打开确认登录状态。" :
    records.length ? "打开时使用独立窗口，当前工作台保持不变。" : "还没有导入过环境。";
  el("items").replaceChildren();
  for (const record of records) {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = record.label;
    const code = document.createElement("small");
    code.textContent = record.id;
    name.append(code);
    const open = document.createElement("button");
    open.textContent = "打开环境";
    if (created) open.className = "primary";
    open.onclick = () => run("正在打开…", async () => {
      await tool("open_profile", {id: record.id});
      el("message").textContent = "已请求在新窗口打开。";
    });
    row.append(name, open);
    el("items").append(row);
  }
}
function updateMode() {
  const local = el("inplace").checked;
  document.querySelector("main").classList.toggle("separate", !local);
  el("create").textContent = local ? "下一步：配置网络" : "创建独立环境";
  el("modeHint").textContent = local ? "先配置中转和出口，通过联网检查后恢复包内账号登录态与客户端授权。"
    : "新建独立环境，恢复包内浏览器与客户端授权及显示尺寸，网络需另行配置。";
}
el("inplace").onchange = updateMode;
updateMode();
el("back").onclick = el("cancel").onclick = () => run("正在清除预览…", async () => {
  await tool("cancel_preview");
  show("pick");
});
el("another").onclick = el("again").onclick = () => show("pick");
el("choose").onclick = () => run("请在系统窗口中选择文件并输入密码…", async () => {
  const info = await tool("preview_package");
  if (info.cancelled) return;
  if (typeof info.can_replace !== "boolean") throw new Error("请重新加载插件后再导入。");
  show("review");
  preview = info.preview;
  el("label").value = info.label;
  el("email").textContent = info.email || "未提供邮箱";
  el("plan").textContent = info.plan || "未标注";
  el("line").textContent = info.line;
  el("web").textContent = info.web_session ? "有未过期的登录记录，待网站确认" : "需要登录";
  el("cookies").textContent = "将导入 " + info.cookie_count + " 条";
  const detail = document.createElement("small");
  detail.textContent = "跳过 " + info.expired_count + " 条过期、" + info.session_count +
    " 条临时记录，合并 " + info.duplicate_count + " 条重复记录";
  el("cookies").append(detail);
  for (const kind of ["code", "desktop"]) {
    const status = info[kind + "_auth_status"];
    el(kind).textContent = info[kind + "_auth_present"]
      ? (kind === "code" ? "包内有授权，将恢复到此账号" : "包内有授权，首次打开应用时恢复")
      : authorizationOutcomes[status || "missing"];
    el(kind).className = status === "unsupported" ? "warning" : "";
  }
  el("display").textContent = info.width + " × " + info.height;
});
async function configureNetwork() {
  if (!networkSetupAvailable) throw new Error("当前工作台尚不支持导入时配置网络，请更新工作台后重试。");
  const network = await tool("prepare_network", {preview});
  const result = await request("ui/configureNetwork", network.exit_node_id ? {exitNodeID: network.exit_node_id} : {});
  if (!result.configured) {
    show("review");
    el("create").focus();
    return;
  }
  show("confirm");
  el("summary").textContent = "网络已就绪。将导入「" + el("label").value.trim() + "」的浏览器登录态及包内提供的 Code、Desktop 授权。";
  el("effect").textContent = "保留已有账号和数据。网络已按上一步的配置应用，取消账号导入不会撤销网络设置。";
  el("question").focus();
}
el("create").onclick = () => run("正在准备网络配置…", async () => {
  const label = el("label").value.trim();
  if (!label) throw new Error("请填写账号名称。");
  if (!el("inplace").checked) {
    saved([await tool("create_profile", {preview, label})], true);
    return;
  }
  await configureNetwork();
});
el("network").onclick = () => run("正在打开网络配置…", configureNetwork);
el("return").onclick = () => {
  show("review");
  el("create").focus();
};
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !el("confirm").hidden && !el("return").disabled) el("return").click();
});
const outcomes = {
  kept: "已保留当前网络。",
  selected: "网络已在上一步配置完成。"
};
const authorizationOutcomes = {
  missing: "包内未提供授权",
  unsupported: "授权数据不完整或格式暂不支持，已跳过此项；可继续导入，之后另行登录",
  restored: "授权数据已恢复，登录状态由客户端确认",
  queued: "授权已准备，首次打开应用时恢复",
  failed: "授权未恢复；现有数据已保留，请关闭客户端后用同一包重试",
  pending: "尚未确认恢复结果，请用同一包重试"
};
el("import").onclick = () => run("正在恢复账号登录态与客户端授权…", async () => {
    const record = await tool("import_here", {preview, label: el("label").value.trim()});
    show("done");
    el("created").textContent = "已导入「" + record.label + "」";
    const cookies = record.cookies === "restored" ? "已恢复 " + record.cookie_count + " 条浏览器 Cookie。"
      : record.cookies === "kept" ? "已保留此前导入的浏览器登录态。"
      : record.cookies === "pending" ? "账号已保留，登录数据尚未全部恢复。请重新选择同一环境包重试，将继续使用该账号。"
      : "包内没有可恢复的浏览器 Cookie。";
    el("result").textContent = cookies + (record.cookies === "pending" ? "" : outcomes[record.network]);
    el("result").className = record.cookies !== "pending" && ["kept", "selected"].includes(record.network) ? "" : "warning";
    el("created").focus();
    for (const kind of ["code", "desktop"]) {
      el("result-" + kind).textContent = authorizationOutcomes[record[kind] || "missing"];
      el("result-" + kind).className = ["failed", "pending", "unsupported"].includes(record[kind]) ? "warning" : "";
    }
});
el("history").onclick = () => run("正在读取已导入的环境…", async () => {
  saved((await tool("list_profiles")).profiles);
});
run("正在连接插件…", async () => {
  const result = await request("ui/initialize", {protocolVersion: 1});
  theme(result.theme);
  networkSetupAvailable = Boolean(result.capabilities?.configureNetwork);
});
