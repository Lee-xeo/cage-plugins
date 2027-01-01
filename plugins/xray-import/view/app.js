import { convert } from "./convert.mjs";
import { messages } from "./messages.mjs";

const el = id => document.getElementById(id);
const pending = new Map();
const protocols = {hysteria2: "Hysteria2", http: "HTTP", socks5: "SOCKS5", ss: "Shadowsocks",
  vmess: "VMess", vless: "VLESS", trojan: "Trojan"};
let serial = 0, preview, t, number;
function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++serial;
    pending.set(id, {resolve, reject});
    parent.postMessage({jsonrpc: "2.0", id, method, params}, "*");
  });
}
function theme(value) {
  const style = document.documentElement.style;
  style.colorScheme = value.scheme;
  for (const [key, color] of Object.entries(value.tokens || {})) style.setProperty("--" + key, color);
}
window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== parent || msg?.jsonrpc !== "2.0") return;
  if (msg.method === "ui/themeChanged") return theme(msg.params);
  const call = pending.get(msg.id);
  if (!call) return;
  pending.delete(msg.id);
  if (msg.error) call.reject();
  else call.resolve(msg.result);
});
async function tool(name, args) {
  const reply = await request("tools/call", {name, arguments: args});
  if (reply.isError) return {state: "unavailable"};
  if (!reply.structuredContent) throw new Error();
  return reply.structuredContent;
}
function busy(value) {
  document.querySelectorAll("button,input").forEach(b => b.disabled = value);
}
function status(message = "", type = "") {
  el("status").textContent = message;
  el("status").className = type;
}
function clear() {
  preview = null;
  el("preview").hidden = true;
  el("rows").replaceChildren();
  el("file").value = "";
  status();
}
function counts(ready, total, saved) {
  return [saved ? t.imported : t.ready, number(ready), "·", t.skipped, number(total - ready)].join(" ");
}
function render(rows, skipped = [], saved = false) {
  let accepted = 0, count = 0;
  const omitted = new Set(skipped);
  const list = document.createDocumentFragment();
  for (const [i, row] of rows.entries()) {
    const li = document.createElement("li");
    const index = document.createElement("span");
    const protocol = document.createElement("b");
    const detail = document.createElement("span");
    index.dir = protocol.dir = "ltr";
    index.textContent = "#" + (i + 1);
    protocol.textContent = protocols[row.protocol] || row.protocol || "—";
    const reason = row.reason || (omitted.has(++count) && "native");
    li.className = reason ? "skip" : "ready";
    protocol.title = reason ? t.skipped : saved ? t.imported : t.ready;
    if (reason) {
      detail.textContent = t[reason];
    } else {
      accepted++;
      const info = [];
      if (row.via !== undefined) {
        const route = ["#" + (i + 1)];
        for (let hop = row.via; hop !== undefined; hop = rows[hop].via) {
          if (route.length === 6) { route.unshift("…"); break; }
          route.unshift("#" + (hop + 1));
        }
        info.push(route.join(" → "));
      }
      if (row.pinned) info.push("TLS · SHA-256");
      if (row.up) info.push("↑\u00a0" + row.up.replace(" ", "\u00a0"));
      if (row.down) info.push("↓\u00a0" + row.down.replace(" ", "\u00a0"));
      if (info.length) detail.dir = "ltr";
      detail.textContent = info.join("   ·   ") || (saved ? t.imported : t.ready);
    }
    li.append(index, protocol, detail);
    list.append(li);
  }
  el("summary").textContent = counts(accepted, rows.length, saved);
  el("rows").replaceChildren(list);
  el("preview").hidden = false;
  el("actions").hidden = saved;
  el("import").hidden = !accepted;
}

el("choose").onclick = () => el("file").click();
el("cancel").onclick = () => { clear(); el("choose").focus(); };
el("file").onchange = async event => {
  const file = event.target.files[0];
  if (!file) return;
  clear();
  busy(true);
  try {
    if (file.size > 8 * 1024 * 1024) throw new Error("size");
    const raw = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    preview = convert(raw);
    render(preview.rows);
  } catch (error) {
    status(["option", "size"].includes(error.message) ? t[error.message] : t.invalid, "error");
  } finally {
    busy(false);
  }
};
el("import").onclick = async () => {
  if (!preview?.proxies.length) return;
  const current = preview;
  const {proxies, rows} = current;
  busy(true);
  let sent = false;
  try {
    const answer = await request("ui/confirm", {
      title: counts(proxies.length, rows.length, false),
      message: t.confirm,
      confirmLabel: t.apply,
    });
    if (answer?.confirmed !== true || current !== preview) return clear();
    status(t.working);
    const {request: id} = await tool("prepare_xray", {});
    if (current !== preview) return;
    if (!/^[0-9a-f]{12}$/.test(id)) throw new Error();
    sent = true;
    const result = await tool("import_xray", {request: id, proxies});
    if (current !== preview) return;
    if (result.state === "done" || result.state === "review") {
      render(rows, result.skipped, true);
      status("Xray " + id + " · " + t[result.state], result.state === "done" ? "done" : "error");
    } else {
      clear();
      status(["unavailable", "rejected"].includes(result.state) ? t[result.state] : t.unknown, "error");
    }
  } catch {
    clear();
    status(sent ? t.unknown : t.unavailable, "error");
  } finally {
    preview = null;
    busy(false);
  }
};
window.addEventListener("pagehide", clear);
try {
  const init = await request("ui/initialize", {protocolVersion: 1});
  const lang = Object.hasOwn(messages, init.locale) ? init.locale : "en";
  document.documentElement.lang = lang;
  document.documentElement.dir = ["ar", "fa", "ps", "prs"].includes(lang) ? "rtl" : "ltr";
  theme(init.theme);
  t = messages[lang];
  number = new Intl.NumberFormat(lang).format;
  el("pick").textContent = t.choose;
  el("scope").textContent = t.scope;
  el("cancel").textContent = t.cancel;
  el("import").textContent = t.apply;
  busy(false);
} catch {
  status(messages.en.unavailable, "error");
}
