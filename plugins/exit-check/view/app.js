import {messages} from "./messages.js";

const $ = id => document.getElementById(id);
const pending = new Map();
let sequence = 0;
function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    pending.set(id, {resolve, reject});
    parent.postMessage({jsonrpc: "2.0", id, method, params}, "*");
  });
}

function theme({scheme, tokens}) {
  const style = document.documentElement.style;
  style.colorScheme = scheme;
  for (const [key, value] of Object.entries(tokens)) style.setProperty("--" + key, value);
}

window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== parent || msg?.jsonrpc !== "2.0") return;
  if (msg.method === "ui/themeChanged") return theme(msg.params);
  const call = pending.get(msg.id);
  if (!call) return;
  pending.delete(msg.id);
  if (msg.error) call.reject({error: "unavailable"});
  else call.resolve(msg.result);
});

let text = messages.en, state, phase = "", stopped = false;
const total = 4;

async function tool(name, args) {
  const result = await request("tools/call", {name: "exit_check_" + name, arguments: args});
  if (result.isError) throw result.structuredContent || {error: "unavailable"};
  state = result.structuredContent;
}

function render() {
  const editing = !$("editor").hidden;
  const probing = phase === "sample";
  const busy = Boolean(phase);
  $("refresh").disabled = busy;
  $("content").hidden = !state;
  if (!state) return;
  const {node, mode, ip, server, port, dns, samples, rotation, canSave} = state;
  $("node").textContent = node;
  $("mode").textContent = text[mode];
  $("ip").textContent = ip;
  $("local").hidden = !server;
  $("endpoint").textContent = server.includes(":") ? "[" + server + "]:" + port : server + ":" + port;
  $("edit").hidden = editing;
  $("edit").setAttribute("aria-expanded", String(editing));
  $("lookup").hidden = !state.dnsAvailable || editing;
  $("records").hidden = dns === null;
  $("addresses").textContent = dns?.join(" · ") || "";
  $("clue").textContent = dns?.length ? (dns.length > 1 ? text.multi : "") : text.noDns;
  $("check").hidden = probing;
  $("check").textContent = samples.length ? text.again : text.check;
  $("check").classList.toggle("primary", !canSave || stopped);
  $("stop").hidden = !probing;
  $("stop").disabled = stopped;
  $("count").textContent = samples.length + " / " + total + (probing ? "…" : "");
  $("samples").replaceChildren(...samples.map(ip => {
    const row = document.createElement("li");
    const code = document.createElement("code");
    code.textContent = ip;
    row.append(code);
    if (ip !== samples[0]) {
      const changed = document.createElement("small");
      changed.textContent = text.changedIp;
      changed.className = "error";
      row.append(changed);
    }
    return row;
  }));
  $("summary").className = rotation ? "error" : "";
  $("summary").textContent = rotation ? text.rotation :
    samples.length === total && !stopped && state.token ? text.same : "";
  $("save").hidden = !canSave || stopped || editing || !state.token;
  for (const id of ["check", "edit", "dns", "save", "apply", "address", "cancel"]) {
    $(id).disabled = busy || !state.token || (editing && id === "check");
  }
}

function editor(open) {
  $("editor").hidden = !open;
  $("invalid").hidden = true;
  $("address").value = "";
  render();
  if (open) $("address").focus();
}

async function sample() {
  phase = "sample";
  stopped = false;
  const dns = $("dns").checked && state.dnsAvailable;
  state.samples = [];
  state.rotation = state.canSave = false;
  state.dns = null;
  render();
  for (let i = 0; i < total && !stopped; i++) {
    const args = {token: state.token};
    if (i === 0) Object.assign(args, {restart: true, dns});
    await tool("sample", args);
    render();
  }
  if (stopped) $("notice").textContent += " " + text.stopped;
}

async function change(edit, address) {
  const title = edit ? text.edit : text.save;
  const target = edit ? state.server + " → " + address + " (" + state.port + ")" : state.samples[0];
  const message = [text.target, state.node, target, edit ? text.editRisk : text.ruleRisk].join("\n");
  const result = await request("ui/confirm", {title, message, confirmLabel: edit ? text.apply : title, danger: true});
  if (!result.confirmed) return;
  phase = "write";
  $("notice").textContent = title + "…";
  const token = state.token;
  await tool(edit ? "edit" : "save", edit ? {token, address} : {token});
  $("notice").textContent = edit ? text.edited : text.saved;
  if (edit) {
    editor(false);
    $("dns").checked = false;
    await sample();
  }
}

async function run(action) {
  if (phase) return;
  phase = "busy";
  $("notice").textContent = $("error").textContent = "";
  render();
  try {
    await action();
  } catch (failure) {
    const code = failure.error || "unavailable";
    if (state) {
      state.token = "";
      if (failure.dns) state.dns = failure.dns;
    }
    if (phase === "write" || !["incomplete", "location"].includes(code)) state = null;
    $("error").textContent = (phase === "write" && code === "unavailable" ? text.unknown : text[code] || text.unavailable)
      + (failure.measuredIp ? " " + failure.measuredIp : "");
    if (phase === "write") $("notice").textContent = "";
  } finally {
    phase = "";
    render();
  }
}

function refresh() {
  return run(async () => {
    editor(false);
    $("dns").checked = stopped = false;
    await tool("status", {});
  });
}

$("refresh").onclick = refresh;
$("check").onclick = () => run(sample);
$("stop").onclick = () => { stopped = true; render(); };
$("edit").onclick = () => editor(true);
$("cancel").onclick = () => { editor(false); $("edit").focus(); };
$("address").oninput = () => { $("invalid").hidden = true; };
$("apply").onclick = () => {
  const address = $("address").value.trim();
  const parts = address.split(".");
  if (address === state.server || parts.length !== 4 ||
      parts.some(part => !/^(0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255)) {
    $("invalid").hidden = false;
    $("address").focus();
    return;
  }
  run(() => change(true, address));
};
$("save").onclick = () => run(() => change(false));

const init = await request("ui/initialize", {protocolVersion: 1});
const locale = messages[init.locale] ? init.locale : "en";
text = messages[locale];
document.documentElement.lang = locale;
document.documentElement.dir = ["ar", "fa", "ps", "prs"].includes(locale) ? "rtl" : "ltr";
document.title = text.title;
for (const el of document.querySelectorAll("[data-text]")) el.textContent = text[el.dataset.text];
theme(init.theme);
await refresh();
