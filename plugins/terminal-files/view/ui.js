import { messages } from "./messages.js";

export const $ = id => document.getElementById(id);
export const mac = /Mac|iPhone|iPad/.test(navigator.platform);
export const shortcut = letter => mac ? "⌘" + letter : "Ctrl+" + letter;

let labels = messages.en;
export function t(key, count) {
  return (labels[key] ?? messages.en[key] ?? key).replace("{0}", count);
}

export function localize(locale) {
  const key = Object.hasOwn(messages, locale) ? locale : locale.split("-")[0];
  labels = messages[key] || messages.en;
  document.documentElement.lang = locale;
  document.documentElement.dir = ["ar", "fa", "ps", "prs"].includes(key) ? "rtl" : "ltr";
}

function theme({ scheme, tokens }) {
  const root = document.documentElement;
  root.style.colorScheme = scheme;
  for (const [key, value] of Object.entries(tokens)) root.style.setProperty("--" + key, value);
}

const pending = new Map();
let serial = 0;

export function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++serial;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error("failed"));
    }, 65000);
    pending.set(id, response => {
      clearTimeout(timer);
      if (response.error) reject(new Error(response.error.code === -32003 ? "offline" : "failed"));
      else resolve(response.result);
    });
    parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

window.addEventListener("message", ({ source, data }) => {
  if (source !== parent || data?.jsonrpc !== "2.0") return;
  if (data.method === "ui/themeChanged") theme(data.params);
  pending.get(data.id)?.(data);
  pending.delete(data.id);
});

export async function initialize() {
  const data = await request("ui/initialize", { protocolVersion: 1 });
  theme(data.theme);
  localize(data.locale || "en");
  document.body.dataset.mode = data.presentation;
  return data.state || {};
}

export async function call(name, args) {
  const result = await request("tools/call", { name, arguments: args });
  if (result.isError) throw new Error(result.content?.[0]?.text || "failed");
  return result.structuredContent;
}

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const paths = {
  back: "m14 5-7 7 7 7",
  forward: "m10 5 7 7-7 7",
  down: "m6 9 6 6 6-6",
  up: "M12 20V4m-7 7 7-7 7 7",
  folder: "M2 7a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z",
  file: "M5 4a2 2 0 0 1 2-2h7l5 5v13a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2Zm9-2v6h5M8 12h8m-8 4h6",
  code: "m7 7-5 5 5 5m10-10 5 5-5 5m-3-14-4 18",
  image: "M3 4h18v16H3zM3 17l6-6 4 4 3-3 5 5m-5-9a1 1 0 1 1-2 0 1 1 0 1 1 2 0",
  link: "m10 13 4-4m-5 1-3 3a4 4 0 0 0 6 6l3-3m-3-11a4 4 0 0 1 6 6l-3 3M9 8l3-3",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",
  refresh: "M20 10a8 8 0 1 0-2 8M20 4v6h-6",
  copy: "M9 9h12v12H9ZM5 15H3V3h12v2",
  paste: "M8 5H5a1 1 0 0 0-1 1v15h16V6a1 1 0 0 0-1-1h-3M8 3h8v4H8zM8 12h8m-8 4h6",
  rename: "m4 16 12-12 4 4L8 20H4Zm10-10 4 4m-6 10h8",
  mkdir: "M2 7a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Zm7 6h6m-3-3v6",
  bash: "m4 6 6 6-6 6m9 0h7",
  eye: "M2 12Q12-2 22 12 12 26 2 12Zm13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  close: "m6 6 12 12M18 6 6 18",
  done: "m4 12 5 5L20 6",
};

export function icon(key) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("i-" + key);
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", paths[key] || paths.file);
  svg.append(path);
  return svg;
}

export function label(node, text) {
  node.title = text;
  node.setAttribute("aria-label", text);
}

export function button(symbol, text, action) {
  const node = el("button");
  label(node, text);
  node.append(icon(symbol));
  node.onclick = action;
  return node;
}
