"use strict";

const $ = id => document.getElementById(id);
const fields = ["timezone", "locale", "browser_language"];
const waiting = new Map();
let sequence = 0, state, selected, busy = false, t = STRINGS.en;

function language(locale) {
  const tag = String(locale || "en").toLowerCase();
  const code = /^zh-(tw|hk|hant)/.test(tag) ? "zh-TW" : tag.startsWith("zh") ? "zh-CN" : tag.split("-")[0];
  const root = document.documentElement;
  root.lang = Object.hasOwn(STRINGS, code) ? code : "en";
  root.dir = ["ar", "fa", "prs", "ps"].includes(root.lang) ? "rtl" : "ltr";
  t = STRINGS[root.lang];
  document.title = t.title;
  for (const el of document.querySelectorAll("[data-text]")) el.textContent = t[el.dataset.text];
}

const join = (...parts) => parts.filter(Boolean).join(" · ");
const isolate = value => "\u2068" + value + "\u2069";

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    waiting.set(id, {resolve, reject});
    window.parent.postMessage({jsonrpc: "2.0", id, method, params}, "*");
  });
}

function theme({scheme, tokens}) {
  const style = document.documentElement.style;
  style.colorScheme = scheme;
  for (const [name, value] of Object.entries(tokens)) style.setProperty("--" + name, value);
}

window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== window.parent || msg?.jsonrpc !== "2.0") return;
  if (msg.method === "ui/themeChanged") return theme(msg.params);
  const pending = waiting.get(msg.id);
  if (!pending) return;
  waiting.delete(msg.id);
  if (msg.error) pending.reject(new Error(msg.error.code === -32004 ? t.pending : t.failed));
  else pending.resolve(msg.result);
});

async function tool(action, args = {}) {
  const result = await request("tools/call", {name: "node_locale_" + action, arguments: args});
  if (result.isError) throw new Error(result.content.map(item => t[item.text] || t.failed).join(" "));
  return result.structuredContent;
}

function message(text, tone = "") {
  $("host").hidden = false;
  $("message").textContent = text;
  $("message").className = tone;
}

async function run(action) {
  if (busy) return;
  busy = $("refresh").disabled = $("editor").disabled = true;
  try {
    await action();
  } catch (err) {
    message(err.message, "error");
  } finally {
    busy = $("refresh").disabled = $("editor").disabled = false;
  }
}

const draft = () => Object.fromEntries(fields.map(k => [k, $(k).value.trim()]));
const dirty = () => selected && fields.some(k => $(k).value.trim() !== (state.presets[selected] || state.settings)[k]);
const discard = async () => !dirty() || (await request("ui/confirm", {
  title: t.discard, message: t.discardDetail, confirmLabel: t.discard
})).confirmed;

function controls() {
  const node = state.nodes[selected], saved = state.presets[selected], changed = dirty();
  const unavailable = !node || node.blocked;
  const same = state.active && state.selected === selected;
  const matches = same && saved && !state.settings.auto_timezone && !state.settings.auto_language &&
    fields.every(k => state.settings[k] === saved[k]);
  const manual = !same && (state.chain || node?.relay);
  $("saved").textContent = changed ? t.dirty : saved ? t.saved : t.unsaved;
  $("hint").textContent = unavailable ? t.unavailable : state.busy || state.running ? t.stopFirst :
    manual ? t.relay : !saved || changed ? t.saveOnly : matches ? t.same : t.autoOff;
  for (const key of fields) $(key).disabled = unavailable;
  $("remove").hidden = !saved;
  $("save").disabled = unavailable || (saved && !changed) || fields.some(k => !$(k).value.trim());
  $("apply").disabled = unavailable || !saved || changed || matches || manual || state.busy || state.running;
  $("save").classList.toggle("primary", !$("save").disabled);
  $("apply").classList.toggle("primary", !$("apply").disabled);
}

function choose(id) {
  selected = $("node").value = id;
  for (const key of fields) $(key).value = (state.presets[id] || state.settings)[key];
  controls();
  message("");
}

function render(next) {
  state = next;
  $("current").hidden = false;
  $("status").textContent = join(state.busy ? t.busy : state.running ? t.running : t.stopped, state.paused && t.paused);
  $("exit").textContent = state.active ? state.nodes[state.selected]?.label || t.unavailable : t.noExit;
  const s = state.settings;
  $("zone").textContent = s.timezone;
  $("language").textContent = s.locale;
  $("browser").textContent = s.browser_language;
  $("follow").textContent = s.auto_timezone === s.auto_language ? (s.auto_timezone ? t.auto : t.manual) :
    join(t.auto, s.auto_timezone ? t.timezone : join(t.locale, t.browser));
  const ids = [...new Set([...Object.keys(state.presets), ...Object.keys(state.nodes)])];
  $("editor").hidden = !ids.length;
  $("node").replaceChildren();
  for (const saved of [true, false]) {
    const group = document.createElement("optgroup");
    group.label = saved ? t.saved : t.unsaved;
    for (const id of ids) {
      if (Boolean(state.presets[id]) === saved)
        group.append(new Option(state.nodes[id]?.label || join(t.unavailable, id.slice(0, 6)), id));
    }
    if (group.childElementCount) $("node").append(group);
  }
  if (ids.length) choose(ids.includes(selected) ? selected : ids.includes(state.selected) ? state.selected : ids[0]);
  else {
    selected = "";
    message(t.empty);
  }
}

$("node").addEventListener("change", () => run(async () => {
  const next = $("node").value;
  $("node").value = selected;
  if (await discard()) choose(next);
}));
for (const k of fields) $(k).addEventListener("input", () => { controls(); message(""); });

$("refresh").onclick = () => run(async () => {
  if (await discard()) render(await tool("list"));
});
$("save").onclick = () => run(async () => {
  render(await tool("save", {node_id: selected, ...draft()}));
  message(join(t.saved, t.host, t.saveOnly), "success");
  $("host").hidden = true;
});
$("remove").onclick = () => run(async () => {
  const answer = await request("ui/confirm", {
    title: t.remove, danger: true, confirmLabel: t.remove,
    message: isolate($("node").selectedOptions[0].text) + "\n" + t.keep
  });
  if (!answer.confirmed) return;
  const result = await tool("remove", {node_id: selected});
  render({...state, presets: result.presets});
  message(t.deleted, "success");
});
$("apply").onclick = () => run(async () => {
  message(t.loading);
  const p = await tool("preview", {node_id: selected});
  const answer = await request("ui/confirm", {
    title: t.applyTitle, confirmLabel: t.allowResume,
    message: [t.host, join(t.node, isolate(p.label)), join(isolate(p.timezone), isolate(p.locale), isolate(p.browser_language)),
      t.autoOff, p.paused && t.resumeWarning, t.network, t.start].filter(Boolean).join("\n")
  });
  if (answer.confirmed) message(t.apply + "…");
  try {
    const result = await tool("apply", {ticket: p.ticket, confirmed: answer.confirmed === true});
    if (result.canceled) return message(t.canceled);
    render(result);
    message(join(t.applied, result.paused && t.paused, t.start), "success");
  } catch (error) {
    try { render(await tool("list")); } catch { $("current").hidden = true; }
    throw error;
  }
});

const zones = Intl.supportedValuesOf?.("timeZone") || ["Asia/Singapore", "America/New_York", "America/Los_Angeles"];
for (const zone of ["Etc/UTC", ...zones]) $("zones").append(new Option(zone));
for (const tag of ["en-SG", "en-US", "en-GB", "zh-CN", "zh-TW", "ja-JP", "ko-KR", "de-DE", "fr-FR"]) {
  $("languages").append(new Option(tag));
  $("locales").append(new Option(tag.replace("-", "_") + ".UTF-8"));
}

run(async () => {
  const init = await request("ui/initialize", {protocolVersion: 1});
  language(init.locale);
  theme(init.theme);
  message(t.loading);
  render(await tool("list"));
});
