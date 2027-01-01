"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
const browserSites = ["google", "web"];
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
function showExit(after, exit) {
  if (!exit) return;
  const summary = el("exitSummary");
  el(after).after(summary);
  el("exitNode").textContent = exit.name + " · " + exit.address;
  el("exitIP").textContent = exit.ip || "";
  el("exitIP").parentElement.hidden = !exit.ip;
  summary.hidden = false;
}
function show(id) {
  if (id !== "forkView") el("forkCommand").textContent = "";
  el("exitSummary").hidden = true;
  el("exitNode").textContent = el("exitIP").textContent = "";
  for (const section of document.querySelectorAll("section")) section.hidden = section.id !== id;
  el("history").hidden = !["pick", "done", "finished"].includes(id);
  if (id !== "confirm") el("import").textContent = "导入账号数据";

  if (id !== "review" && id !== "confirm") {
    preview = packageInfo = null;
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
  el("hint").textContent = created ? "独立容器配置已保存。打开后配置网络并完成初始化，包内提供的授权需在客户端确认。" :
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
let packageInfo;
const selected = name => document.querySelector('input[name="' + name + '"]:checked').value;
function updateMode() {
  const separate = selected("mode") === "separate";
  const account = selected("mode") === "account";
  document.querySelector("main").classList.toggle("separate", separate);
  el("create").textContent = separate ? "创建独立容器" : "下一步：配置网络";
  el("labelTitle").textContent = separate ? "容器名称" : "账号名称";
  el("labelTitle").hidden = el("label").hidden = !separate && Boolean(packageInfo.device_only);
  el("sizeRow").hidden = account;
  el("hardwareRow").hidden = el("compatibility").hidden = account || !packageInfo.has_device;
  el("locationRow").hidden = !(packageInfo.country || packageInfo.timezone);
  el("hardware").textContent = "主机名、系统标识、网卡和网关地址";
  el("location").textContent = [packageInfo.country, packageInfo.timezone].filter(Boolean).join(" · ");
}
el("mode").onchange = updateMode;
el("repackage").ontoggle = () => {
  if (!el("repackage").open && ["original", "combined"].includes(selected("source"))) {
    document.querySelector('[value="device"]').checked = true;
    el("exportView").onchange();
  }
};
el("export").onclick = () => run("正在读取本机账号…", async () => {
  const choices = await tool("export_choices");
  const accounts = choices.accounts;
  const previous = document.querySelector('input[name="account"]:checked')?.closest("label").textContent;
  el("accounts").replaceChildren();
  for (const account of accounts) {
    const row = document.createElement("label");
    const radio = document.createElement("input");
    radio.type = "radio";
    radio.name = "account";
    radio.value = account.selection;
    radio.checked = account === accounts[0];
    const text = document.createElement("span");
    text.textContent = account.label;
    if (account.email && account.email !== account.label) {
      const email = document.createElement("small");
      email.textContent = account.email;
      text.append(email);
    }
    row.append(radio, text);
    el("accounts").append(row);
    if (row.textContent === previous) radio.checked = true;
  }
  el("localChoice").hidden = el("bothChoice").hidden = !accounts.length;
  el("backupChoice").hidden = !choices.disk;
  el("restoreChoice").hidden = !choices.restore;
  el("diskUnavailable").hidden = Boolean(choices.disk || choices.restore);
  el("diskActions").hidden = !el("diskUnavailable").hidden;
  const choice = document.querySelector('input[name="source"]:checked');
  if (!el("exportView").dataset.initialized || choice.closest("label").hidden) {
    document.querySelector(accounts.length ? '[value="local_device"]' : '[value="device"]').checked = true;
  }
  el("exportView").dataset.initialized = "true";
  show("exportView");
  el("exportView").onchange();
});
el("fork").onclick = () => run("正在生成命令…", async () => {
  const {command} = await tool("session_fork_command");
  show("forkView");
  el("forkCommand").textContent = command;
});
el("copyFork").onclick = () => run("正在复制…", async () => {
  await request("ui/copy", {text: el("forkCommand").textContent});
  el("message").textContent = "命令已复制，请在 Mac 终端运行。";
});
el("home").onclick = el("exportBack").onclick = el("forkBack").onclick = () => show("pick");
el("exportView").onchange = () => {
  const source = selected("source");
  const disk = source === "disk";
  el("accountList").hidden = !["local", "local_device"].includes(source);
  el("diskHint").hidden = !disk;
  el("save").textContent = disk ? "备份整盘" : source === "restore" ? "一键恢复" : "导出轻量包";
};
function finish(title, detail) {
  show("finished");
  el("finishTitle").textContent = title;
  el("finishDetail").textContent = detail;
  el("finishTitle").focus();
}
async function waitFor(result, name, args) {
  while (result.running) {
    await new Promise(resolve => setTimeout(resolve, 1500));
    result = await tool(name, args);
  }
  return result;
}
el("save").onclick = () => run("请在系统窗口中选择文件并设置密码…", async () => {
  const source = selected("source");
  if (source === "restore") {
    const result = await tool("restore_disk");
    if (result.cancelled) return;
    el("message").textContent = "正在校验并恢复磁盘，请保持页面打开…";
    const record = (await waitFor(result, "profile_status")).profile;
    saved([record], true);
    el("hint").textContent = "已恢复到独立容器。打开后请先确认网络和账号，原容器未更改。";
    return;
  }
  let result = ["local", "local_device"].includes(source)
    ? await tool("export_current", {source, selection: selected("account")})
    : await tool("export_package", {source});
  if (["local", "local_device"].includes(source)) {
    el("message").textContent = "请完成系统窗口中的保存和密码设置。正在导出账号登录数据，请保持页面打开…";
    result = await waitFor(result, "export_status");
  }
  if (result.cancelled) return;
  if (result.running) {
    el("message").textContent = "正在加密备份整盘，完成前请保持此页面打开…";
    await waitFor(result, "backup_status");
  }
  finish(source === "disk" ? "整盘备份已保存" : "轻量包已导出",
    source === "disk" ? "请妥善保存 .tar.gz.age 文件和密码。可在「导出与整盘恢复」中恢复到独立容器。" : "在目标电脑选择已保存的 .cagepkg 文件并输入密码即可导入。");
  if (result.included) {
    el("finishDetail").textContent += " " + [["browser", "浏览器"], ["code", "Claude Code"], ["desktop", "Desktop"]]
      .map(([key, label]) => label + "：" + (result.included[key] ? "已包含登录数据" : "本机没有登录数据")).join("；") + "。";
  }
});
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
  packageInfo = info;
  el("overwriteChoice").hidden = !info.can_overwrite;
  el("accountChoice").hidden = Boolean(info.device_only);
  el("newHint").textContent = info.has_device ? "使用包内设备和显示配置，当前环境保持不变。" : "使用新设备和包内显示尺寸，当前环境保持不变。";
  el("limit").textContent = !info.has_device ? "包内没有硬件信息。" : info.legacy ? "Cage 0.2.8 可复制已安装的基础系统来创建设备，当前环境保持不变。" : !info.can_overwrite ? "当前环境已有账号或待确认的登录，不能覆盖设备。" : "";
  el("sessionNote").hidden = Boolean(info.device_only);
  for (const key of ["email", "plan", ...browserSites, "cookies", "code", "desktop"]) el(key).parentElement.hidden = Boolean(info.device_only);
  document.querySelector('input[value="' + (info.has_device ? "separate" : "account") + '"]').checked = true;
  updateMode();
  el("label").value = info.label;
  el("email").textContent = info.email || "未提供邮箱";
  el("plan").textContent = [info.plan, info.organization].filter(Boolean).join(" · ") || "未标注";
  el("line").textContent = info.line;
  el("exitChoice").hidden = !info.can_replace;
  el("useExit").checked = info.can_replace;
  el("useExit").onchange();
  for (const site of browserSites) {
    const found = info[site + "_session"];
    el(site).textContent = found == null ? "无法判断登录状态" : found ? "有未过期的登录记录" : "未检测到登录记录";
  }
  el("cookies").textContent = info.browser_state_present ? "保留原浏览器的 Cookie 和网站存储" : "将导入 " + info.cookie_count + " 条";
  const detail = document.createElement("small");
  detail.textContent = "跳过 " + info.expired_count + " 条过期、" + info.session_count +
    " 条临时记录，合并 " + info.duplicate_count + " 条重复记录";
  if (!info.browser_state_present) el("cookies").append(detail);
  for (const kind of ["code", "desktop"]) {
    const status = info[kind + "_auth_status"];
    el(kind).textContent = info[kind + "_auth_present"]
      ? (kind === "code" ? "包内有授权，将恢复到此账号" : "有客户端登录数据，首次打开时恢复")
      : authorizationOutcomes[status || "missing"];
    el(kind).className = status === "unsupported" ? "warning" : "";
  }
  el("display").textContent = info.width + " × " + info.height;
});
el("useExit").onchange = () => {
  el("exitHint").textContent = el("useExit").checked ? "" : "使用本机线路，仍需通过联网检查";
};
async function configureNetwork() {
  if (!networkSetupAvailable) throw new Error("当前工作台尚不支持导入时配置网络，请更新工作台后重试。");
  const local = packageInfo.can_replace && !el("useExit").checked;
  const network = await tool(local ? "use_local_network" : "prepare_network", {preview});
  const result = await request("ui/configureNetwork", network.exit_node_id ? {exitNodeID: network.exit_node_id} : {});
  if (!result.configured) {
    show("review");
    el("create").focus();
    return;
  }
  show("confirm");
  el("summary").textContent = "网络已就绪。将导入「" + el("label").value.trim() + "」的浏览器登录态及包内提供的 Code、Desktop 授权。";
  el("effect").textContent = "保留已有账号和数据。网络已按上一步的配置应用，取消账号导入不会撤销网络设置。";
  const overwrite = selected("mode") === "overwrite";
  el("question").textContent = overwrite ? "确认覆盖本机设备" : "导入账号数据";
  el("import").textContent = overwrite ? "覆盖并重启" : "导入账号数据";
  el("cancel").textContent = overwrite ? "取消迁移" : "取消账号导入";
  if (overwrite) {
    el("summary").textContent = "当前环境将停止并重启。请先保存正在进行的工作。";
    el("effect").textContent = "保留现有磁盘，替换主机名、系统标识、网卡地址和显示设置。" +
      (packageInfo.device_only ? "此包不含账号。" : "设备和网络核对通过后才会添加账号。");
  }
  el("question").focus();
}
el("create").onclick = () => run("正在准备网络配置…", async () => {
  const label = el("label").value.trim();
  if (!label && !el("label").hidden) throw new Error("请填写名称。");
  if (selected("mode") === "separate") {
    let record = await tool("create_profile", {preview, label});
    if (record.running) {
      el("message").textContent = "正在复制本机基础系统，请保持页面打开…";
      record = (await waitFor(record, "profile_status")).profile;
    }
    saved([record], true);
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
function browserLoginResult(found, record, expectedCount) {
  if (found == null) return "无法判断包内登录状态";
  if (!found) return "包内未检测到登录记录";
  if (record.cookies === "kept") return "包内有登录记录，已保留现有浏览器数据";
  // A partial Cookie count cannot tell us which site's records made it through.
  if (record.cookies === "restored" && (record.browser_state ||
      (expectedCount > 0 && record.cookie_count === expectedCount))) return "已恢复登录记录";
  return "包内有登录记录，恢复结果待确认";
}
const authorizationOutcomes = {
  missing: "包内未提供授权",
  unsupported: "授权数据不完整或格式暂不支持，已跳过此项；可继续导入，之后另行登录",
  restored: "授权数据已恢复，登录状态由客户端确认",
  queued: "授权已准备，首次打开应用时恢复",
  failed: "授权未恢复；现有数据已保留，请关闭客户端后用同一包重试",
  pending: "尚未确认恢复结果，请用同一包重试"
};
el("import").onclick = () => run("正在恢复账号登录态与客户端授权…", async () => {
    const overwrite = selected("mode") === "overwrite";
    if (overwrite && !packageInfo.applied) {
      el("message").textContent = "正在重启并核对本机设备…";
      const migration = await waitFor(await tool("migrate_device", {preview}), "migration_status", {preview});
      packageInfo.applied = true;
      if (packageInfo.device_only) {
        finish("已更新本机设备", "环境已重启，系统标识和网卡地址已核对。此包不含账号。");
        showExit("finishDetail", migration.imported_exit);
        return;
      }
      el("message").textContent = "设备已更新，正在添加账号…";
    }
    const record = await tool("import_here", {preview, label: el("label").value.trim()});
    const info = packageInfo;
    show("done");
    for (const site of browserSites) {
      el("result-" + site).textContent = browserLoginResult(info[site + "_session"], record, info.cookie_count);
    }
    el("created").textContent = (overwrite ? "设备已更新，已导入「" : "已导入「") + record.label + "」";
    const cookies = record.cookies === "restored" ? record.browser_state ? "已恢复浏览器 Cookie 和网站存储。" : "已恢复 " + record.cookie_count + " 条浏览器 Cookie。"
      : record.cookies === "kept" ? "已保留现有浏览器数据。"
      : record.cookies === "pending" ? "账号已保留，登录数据尚未全部恢复。请重新选择同一环境包重试，将继续使用该账号。"
      : "包内没有可恢复的浏览器 Cookie。";
    el("result").textContent = cookies + (record.cookies === "pending" || record.imported_exit ? "" : outcomes[record.network]);
    el("result").className = record.cookies !== "pending" && ["kept", "selected"].includes(record.network) ? "" : "warning";
    showExit("result", record.imported_exit);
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
  const {tools} = await request("tools/list");
  el("fork").hidden = !tools.some(item => item.name === "session_fork_command");
});
