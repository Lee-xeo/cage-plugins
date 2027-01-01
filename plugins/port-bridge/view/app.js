"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
let next = 0, rules = [], editing = "", direction = "to_env", filter = "all";
let busy = false, polling = false, revision = 0, loaded = false;

function request(method, params, timeout = 65000) {
  return new Promise((resolve, reject) => {
    const id = ++next;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error("工作台响应超时，请重新检查映射状态。"));
    }, timeout);
    pending.set(id, {resolve, reject, timer});
    parent.postMessage({jsonrpc: "2.0", id, method, params}, "*");
  });
}

function theme(value) {
  document.documentElement.dataset.theme = value?.scheme === "dark" ? "dark" : "light";
}
window.addEventListener("message", event => {
  const data = event.data;
  if (event.source !== parent || data?.jsonrpc !== "2.0") return;
  if (data.method === "ui/themeChanged") return theme(data.params);
  const call = pending.get(data.id);
  if (!call) return;
  clearTimeout(call.timer);
  pending.delete(data.id);
  if (data.error) call.reject(new Error(data.error.message || "工作台拒绝了请求。"));
  else call.resolve(data.result);
});

async function tool(name, args = {}) {
  const result = await request("tools/call", {name, arguments: args});
  if (result.isError) throw new Error(result.content[0].text);
  return result.structuredContent || JSON.parse(result.content[0].text);
}

function message(text = "", bad = false) {
  const elem = el("editor").open ? el("error") : el("notice");
  elem.textContent = text;
  elem.hidden = !text;
  elem.classList.toggle("bad", bad);
}

async function action(fn) {
  if (busy) return;
  busy = true;
  revision++;
  message();
  const dialog = el("editor");
  const controls = [...document.querySelectorAll("button:enabled,dialog input:enabled")];
  controls.forEach(b => b.disabled = true);
  try {
    await fn();
  } catch (err) {
    message(err.message, true);
  } finally {
    controls.forEach(b => b.disabled = false);
    busy = false;
    if (dialog.open) el("name").focus();
  }
}
const labels = {running:"已启用", stopped:"未启用", starting:"正在启动", error:"需处理"};
const checks = {free:"可用", busy:"已占用", denied:"权限不足", closed:"未连接", reachable:"可连接",
  timeout:"连接超时", unknown:"检查失败", unavailable:"无法绑定", listening:"监听中"};
const issue = r => Boolean(r.error) || r.state === "error" || (r.check &&
  (r.check.service !== "reachable" || !["reachable","free","listening"].includes(r.check.access)));
const sides = dir => dir === "to_env" ? ["宿主机", "Cage 内"] : ["Cage 内", "宿主机"];
const address = port => "127.0.0.1:" + port;
const report = data => "服务端 " + checks[data.service] + " · 访问端 " + checks[data.access];
function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function button(label, onClick, cls) {
  const item = node("button", label, cls);
  item.onclick = () => action(onClick);
  return item;
}

function row(rule) {
  const box = node("article"), title = node("div", "", "name");
  const key = {id:rule.id};
  const live = ["running","starting"].includes(rule.state);
  const [from,to] = sides(rule.direction);
  title.append(node("h3",rule.name));
  if (rule.auto) title.append(node("span",rule.enabled ? "自动启动" : "自动启动已暂停","about"));
  title.append(node("span",labels[rule.state],"state " + rule.state));
  const info = node("div", "", "mapping");
  function endpoint(label, port, copy) {
    const item = node("div","","endpoint"), line = node("div","","address");
    line.append(node("code",address(port)));
    if (copy) line.append(button("复制", async () => {
      await request("ui/copy",{text:address(port)});
      message("已复制 " + address(port));
    },"copy"));
    item.append(node("small",label),line);
    return item;
  }
  info.append(endpoint(from+" · 服务端", rule.service), node("span","→","arrow"),
              endpoint(to+" · 访问端", rule.access, true));
  const controls = node("div","","controls");
  const text = rule.error || (rule.check ? report(rule.check) : "尚未检查");
  const status = node("span",text,"report" + (issue(rule) ? " bad" : ""));
  controls.append(status);
  if (rule.state !== "starting") controls.append(button("检查", async () => {
    status.textContent = "正在检查两端…";
    try {
      const result = await tool("check_rule",key);
      message(report(result) + "。检查仅验证 TCP 连接和端口状态。", Boolean(issue({...rule,check:result})));
    } catch(e) {
      status.textContent = "检查失败";
      throw e;
    }
    await refresh();
    render();
  }));
  if (!live) {
    controls.append(button("编辑",()=>edit(rule)),button("删除",async()=>{
      const choice = await request("ui/confirm",{title:"删除映射",message:"删除「"+rule.name+"」及其启动偏好？",danger:true,confirmLabel:"删除"});
      if (choice.confirmed) update(await tool("delete_rule",key));
    },"delete"));
  }
  if (live || (rule.state === "error" && rule.auto && rule.enabled)) {
    controls.append(button("停用", async () => update(await tool("stop_rule",key))));
  }
  if (!live) controls.append(button("启用", async () => {
    const answer = await request("ui/confirm",{title:"启用映射",message:
      to + "的本地程序将能通过 " + address(rule.access) + " 连接" + from + "的 " +
      address(rule.service) + "。" + (rule.auto ? "下次加载插件时自动恢复。" : ""),confirmLabel:"启用"});
    if (answer.confirmed) update(await tool("start_rule",key));
  },"primary"));
  box.append(title, info, controls);
  return box;
}
function render() {
  el("total").textContent = rules.length;
  el("running").textContent = rules.filter(r=>r.state==="running").length;
  el("attention").textContent = rules.filter(issue).length;
  const query = el("search").value.trim().toLowerCase();
  const visible = rules.filter(r => (filter === "all" || (filter === "attention" ? issue(r) : r.state === filter)) &&
    [r.name,r.service,r.access].some(v=>String(v).toLowerCase().includes(query)));
  el("list").replaceChildren(...visible.map(row));
  el("empty").hidden = !loaded || rules.length !== 0;
  el("none").hidden = !rules.length || visible.length !== 0;
}
function update(data) {
  if (loaded && JSON.stringify(data.rules) === JSON.stringify(rules)) return;
  const empty = data.rules.length === 0;
  if (!loaded || empty !== (rules.length === 0)) el("guide").open = empty;
  loaded = true;
  rules = data.rules;
  render();
}
async function refresh() {
  const current = revision;
  const data = await tool("list_rules");
  if (revision === current) update(data);
}
function selectFilter(value) {
  filter = value;
  for (const b of document.querySelectorAll("nav button")) b.setAttribute("aria-pressed",String(b.dataset.filter===value));
  render();
}
const validPort = port => Number.isInteger(port) && port > 0 && port <= 65535;
function preview() {
  el("report").textContent = "";
  message();
  const [from,to] = sides(direction).map(side => side === "宿主机" ? side : " " + side);
  const service = el("service"), access = el("access");
  const example = !service.value && !access.value;
  const source = example ? service.placeholder : service.valueAsNumber;
  const port = example ? access.placeholder : access.valueAsNumber;
  el("preview").textContent = example || [source,port].every(validPort)
    ? (example ? "例如，" : "启用后，") + "在" + to + "访问 " + address(port) + "，即可连接" + from + "的 " + source + " 端口。"
    : "服务端口填写" + from + "的服务监听端口，访问端口填写" + to + "的空闲端口。";
}
function choose(dir) {
  direction = dir;
  ["to_env","to_host"].forEach(id=>el(id).setAttribute("aria-pressed",String(id===direction)));
  [el("source").textContent,el("destination").textContent] = sides(dir);
  [el("service").placeholder,el("access").placeholder] = dir === "to_env" ? ["8080","18080"] : ["3000","13000"];
  preview();
}
function edit(rule = {}) {
  editing = rule.id || "";
  el("title").textContent = editing ? "编辑映射" : "新增映射";
  for (const key of ["name","service","access"]) el(key).value = rule[key] ?? "";
  el("auto").checked = !!rule.auto;
  el("editor").showModal();
  choose(rule.direction || "to_env");
  el("name").focus();
}
function values(probing=false) {
  const name = el("name").value.trim() || (probing ? "端口检查" : "");
  if (!name) throw new Error("请填写映射名称。");
  const service = el("service").valueAsNumber, access = el("access").valueAsNumber;
  if (![service,access].every(validPort)) {
    throw new Error("请填写 1 至 65535 的整数端口。");
  }
  return {id:editing, direction, name, service, access, auto:el("auto").checked};
}
async function save(enable) {
  const data = await tool("save_rule",values());
  el("editor").close();
  el("search").value = "";
  selectFilter("all");
  update(data);
  if (enable) update(await tool("start_rule",{id:data.saved}));
  else message("映射已保存，当前未启用。");
}

el("add").onclick = () => edit();
el("close").onclick = el("cancel").onclick = () => el("editor").close();
el("editor").oncancel = e => { if (busy) e.preventDefault(); };
for (const id of ["to_env","to_host"]) el(id).onclick = () => choose(id);
for (const id of ["service","access"]) el(id).oninput = preview;
el("probe").onclick = () => action(async () => {
  const out = el("report");
  out.textContent = "正在检查…";
  try {
    const data = await tool("check_ports",values(true));
    out.className = data.service==="reachable" && data.access==="free" ? "good" : "bad";
    out.textContent = report(data);
  } catch(e) {
    out.textContent = "";
    throw e;
  }
});
el("save").onclick = () => action(()=>save(false));
el("activate").onclick = () => action(()=>save(true));
el("search").oninput = render;
for (const b of document.querySelectorAll("nav button")) b.onclick = () => selectFilter(b.dataset.filter);

async function init() {
  const info = await request("ui/initialize",{protocolVersion:1},10000);
  theme(info.theme);
  await refresh();
  setInterval(async()=>{
    if (busy || polling || document.hidden || el("editor").open) return;
    polling = true;
    try { await refresh(); } catch(e) { message(e.message,true); } finally { polling = false; }
  },2400);
}
init().catch(e=>message(e.message,true));
