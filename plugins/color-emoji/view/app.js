import { messages } from "./strings.js";

const root = document.documentElement;
const main = document.querySelector("main");
const status = document.querySelector("#status");
const error = document.querySelector("#error");
const refresh = document.querySelector("#refresh");
const apply = document.querySelector("#apply");
const restore = document.querySelector("#restore");

function theme({ scheme, tokens }) {
  root.style.colorScheme = scheme;
  for (const [key, value] of Object.entries(tokens)) root.style.setProperty("--" + key, value);
}

let nextId = 1;
const waiting = new Map();
function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    waiting.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

window.addEventListener("message", event => {
  const message = event.data;
  if (event.source !== window.parent || message?.jsonrpc !== "2.0") return;
  if (message.method === "ui/themeChanged") return theme(message.params);
  const pending = waiting.get(message.id);
  if (!pending) return;
  waiting.delete(message.id);
  if (message.error) pending.reject(message.error);
  else pending.resolve(message.result);
});

let text = messages.en;
let report = {};
function render(busy) {
  refresh.disabled = busy;
  apply.disabled = busy || !["ready", "outdated"].includes(report.state);
  restore.disabled = busy || !report.restorable;
  status.textContent = busy ? text.busy : text[report.state] || text.failed;
  status.classList.toggle("applied", !busy && report.state === "applied");
  error.textContent = busy || !report.error || report.error === report.state ? "" : text[report.error] || text.failed;
}

async function perform(action) {
  if (refresh.disabled) return;
  render(true);
  try {
    if (action !== "status") {
      const result = await request("ui/confirm", {
        title: text[action], confirmLabel: text[action],
        message: [action === "apply" ? text.summary : text.undo, text.scope, text.warning].join("\n"),
      });
      if (result?.confirmed !== true) return;
    }
    const result = await request("tools/call", { name: "color_emoji_" + action, arguments: {} });
    report = result.structuredContent || { state: "failed" };
  } catch {
    report = { state: "failed" };
  } finally {
    render(false);
  }
}

const context = await request("ui/initialize", { protocolVersion: 1 });
theme(context.theme);
const locale = Object.hasOwn(messages, context.locale) ? context.locale : "en";
root.lang = locale;
root.dir = ["ar", "fa", "ps", "prs"].includes(locale) ? "rtl" : "ltr";
text = messages[locale];
document.title = text.title;
for (const element of document.querySelectorAll("[data-text]")) element.textContent = text[element.dataset.text];
refresh.onclick = () => perform("status");
apply.onclick = () => perform("apply");
restore.onclick = () => perform("restore");
main.hidden = false;
await perform("status");
