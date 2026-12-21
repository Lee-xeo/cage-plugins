"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
let next = 0, preview = null;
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
  el("history").hidden = id === "review";
  if (id !== "review") {
    preview = null;
    document.querySelectorAll("#review dd[id]").forEach(item => item.textContent = "");
  }
  el("label").value = "";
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
  el("hint").textContent = created ? "独立环境已创建。打开后请先配置本机线路，初始化完成后在账号浏览器中确认登录状态。" :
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
el("back").onclick = () => run("正在清除预览…", async () => {
  await tool("cancel_preview");
  show("pick");
});
el("another").onclick = () => show("pick");
el("choose").onclick = () => run("请在系统窗口中选择文件并输入密码…", async () => {
  const info = await tool("preview_package");
  if (info.cancelled) return;
  show("review");
  preview = info.preview;
  el("label").value = info.label;
  el("email").textContent = info.email || "未提供邮箱";
  el("plan").textContent = info.plan || "未标注";
  el("web").textContent = info.web_session ? "有未过期的登录记录，待网站确认" : "需要登录";
  el("cookies").textContent = "将导入 " + info.cookie_count + " 条";
  const detail = document.createElement("small");
  detail.textContent = "跳过 " + info.expired_count + " 条过期、" + info.session_count +
    " 条临时记录，合并 " + info.duplicate_count + " 条重复记录";
  el("cookies").append(detail);
  el("code").textContent = info.code_present ? "包内有授权资料，需单独登录" : "包内无授权资料";
  el("desktop").textContent = info.desktop_session ? "有未过期的网页记录，应用需单独登录" : "需要登录";
  el("display").textContent = info.width + " × " + info.height;
});
el("create").onclick = () => run("正在创建独立环境…", async () => {
  const label = el("label").value.trim();
  if (!label) throw new Error("请填写账号名称。");
  saved([await tool("create_profile", {preview, label})], true);
});
el("history").onclick = () => run("正在读取已导入的环境…", async () => {
  saved((await tool("list_profiles")).profiles);
});
run("正在连接插件…", async () => {
  const result = await request("ui/initialize", {protocolVersion: 1});
  theme(result.theme);
});
