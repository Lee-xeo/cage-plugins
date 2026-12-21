"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
let next = 0, preview = null, needsFront = false, hasLine = false;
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
function updateMode() {
  const local = el("inplace").checked;
  document.querySelector("main").classList.toggle("separate", !local);
  el("create").textContent = local ? "下一步" : "创建独立环境";
  el("modeHint").textContent = local ? "在当前环境新增账号浏览器，导入浏览器 Cookie，保留已有账号。"
    : "新建独立环境，导入浏览器 Cookie 和显示尺寸，网络需另行配置。";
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
  needsFront = Boolean(info.needs_front);
  hasLine = info.can_replace;
  el("label").value = info.label;
  el("email").textContent = info.email || "未提供邮箱";
  el("plan").textContent = info.plan || "未标注";
  el("line").textContent = info.line;
  el("replace").hidden = !info.can_replace;
  el("effect").textContent = info.can_replace ?
    "切换至包内单节点（" + info.line + "），替换整条代理链。所有账号的连接可能中断，旧节点仍保留。" : "";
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
el("create").onclick = () => run("正在准备导入…", async () => {
  const label = el("label").value.trim();
  if (!label) throw new Error("请填写账号名称。");
  if (!el("inplace").checked) {
    saved([await tool("create_profile", {preview, label})], true);
    return;
  }
  el("replace").hidden = !hasLine;
  el("replace-title").textContent = "覆盖当前网络并导入";
  let front = null;
  if (needsFront) {
    front = await tool("prepare_front", {preview});
    el("replace").hidden = !front.available;
    el("replace-title").textContent = "使用本机前置与包内出口并导入";
    el("effect").textContent = front.label + " → " + el("line").textContent +
      "。替换当前出口，影响当前环境的所有账号。原线路仍保留。";
  }
  show("confirm");
  el("question").textContent = el("replace").hidden ? "保留当前网络并导入？"
    : needsFront ? "使用本机前置连接包内出口？" : "是否覆盖当前环境的网络设置？";
  el("summary").textContent = "将在当前环境新增「" + label + "」。" +
    (el("replace").hidden ? (front?.label || el("line").textContent) + "，本次保留当前网络。"
      : "同一环境的所有账号共用网络。");
  el("question").focus();
});
el("return").onclick = () => {
  show("review");
  el("create").focus();
};
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !el("confirm").hidden && !el("return").disabled) el("return").click();
});
const outcomes = {
  kept: "已保留当前网络。",
  selected: "已切换到包内线路，网络检查通过。",
  pending: "已选中包内线路，外网尚未放行。请到网络设置查看检查结果。",
  unselected: "未切换到包内线路。请在网络设置中检查导入的节点。",
  unverified: "未能确认线路切换结果。请先检查网络设置，无需重复导入账号。"
};
for (const network of ["keep", "replace"]) {
  el(network).onclick = () => run(network === "keep" ? "正在新增账号浏览器…" : "正在新增账号浏览器并切换线路…", async () => {
    const record = await tool("import_here", {preview, label: el("label").value.trim(), network});
    show("done");
    el("created").textContent = "已新增「" + record.label + "」";
    const cookies = record.cookies === "restored" ? "已恢复 " + record.cookie_count + " 条浏览器 Cookie。"
      : record.cookies === "pending" ? "浏览器登录数据尚未恢复，网络未改动。请重新选择同一环境包重试，将继续使用该账号。"
      : "包内没有可恢复的浏览器 Cookie。";
    el("result").textContent = cookies + (record.cookies === "pending" ? "" : outcomes[record.network]);
    el("result").className = record.cookies !== "pending" && ["kept", "selected"].includes(record.network) ? "" : "warning";
    el("created").focus();
  });
}
el("history").onclick = () => run("正在读取已导入的环境…", async () => {
  saved((await tool("list_profiles")).profiles);
});
run("正在连接插件…", async () => {
  const result = await request("ui/initialize", {protocolVersion: 1});
  theme(result.theme);
});
