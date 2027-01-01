import { strings } from "./strings.js";

const $ = selector => document.querySelector(selector);
const prompt = $("#prompt"), send = $("#send"), account = $("#account");
const pending = new Map();
let rpcID = 0;
let state, restore, t, dates, timer, revision = 0, waiting = false, visible = true;

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++rpcID;
    pending.set(id, { resolve, reject });
    parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function theme({ scheme, tokens }) {
  const root = document.documentElement;
  root.style.colorScheme = scheme;
  for (const [name, value] of Object.entries(tokens)) root.style.setProperty("--" + name, value);
}

window.addEventListener("message", event => {
  const message = event.data;
  if (event.source !== parent || message?.jsonrpc !== "2.0") return;
  if (message.method === "ui/themeChanged") theme(message.params);
  if (message.method === "ui/visibilityChanged") {
    const previous = visible;
    visible = message.params.visible;
    if (!visible) clearTimeout(timer);
    else if (!previous && t && !waiting && !restore?.manual) refresh();
  }
  const call = pending.get(message.id);
  if (!call) return;
  pending.delete(message.id);
  if (message.error) call.reject(message.error);
  else call.resolve(message.result);
});

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

// Only decorate inline code and fenced blocks. Never interpret replies as
// HTML or request resources mentioned in a message.
function reply(text) {
  const node = element("div", "", "reply");
  node.dir = "auto";
  for (const part of text.split(/(```[^\n]*\n[\s\S]*?\n```|`[^`\n]+`)/g)) {
    if (part.startsWith("```") && part.endsWith("```")) {
      if (node.lastChild?.nodeType === Node.TEXT_NODE) node.lastChild.data = node.lastChild.data.trimEnd();
      node.append(element("pre", part.slice(part.indexOf("\n") + 1, -4)));
    } else if (part.startsWith("`") && part.endsWith("`") && part.length > 1) {
      node.append(element("code", part.slice(1, -1)));
    } else node.append(node.lastChild?.tagName === "PRE" ? part.trimStart() : part);
  }
  return node;
}

function message(turn) {
  const section = document.createElement("article");
  const question = element("div", turn.prompt, "prompt");
  question.dir = "auto";
  section.append(question, element("strong", "Claude Code"));
  if (turn.reply) section.append(reply(turn.reply));
  if (turn.state !== "done") {
    const status = element("p", t[turn.state], "result");
    status.toggleAttribute("data-alert", !["running", "stopped"].includes(turn.state));
    section.append(status);
  }
  return section;
}

function browse(open) {
  $("#workspace").classList.toggle("browsing", open);
  $("#browse").setAttribute("aria-expanded", String(open));
}

function row(chat) {
  const node = document.createElement("button");
  const label = element("span", chat.title);
  label.dir = "auto";
  node.append(label, element("small", dates.format(chat.updated * 1000)));
  if (state.chat === chat.id) node.setAttribute("aria-current", "page");
  node.onclick = () => act("read", { chat: chat.id });
  return node;
}

function resize() {
  prompt.style.height = "auto";
  prompt.style.height = prompt.scrollHeight + "px";
  send.disabled = waiting || (!state?.running && !prompt.value.trim());
}

function controls() {
  const locked = waiting || !state || !!state.running;
  $("#refresh").disabled = waiting;
  $("#new").disabled = locked || state.busy || !state.account;
  account.disabled = locked || !state.accounts.length;
  $("#delete").disabled = locked || state.busy;
  for (const button of $("#history").children) button.disabled = locked;
  prompt.disabled = locked;
  send.querySelector("span").textContent = state?.running ? t.stop : t.send;
  send.toggleAttribute("data-stop", !!state?.running);
  send.querySelector("path").setAttribute("d", state?.running ? "M3 3h18v18H3Z" : "M12 20V4m-7 7 7-7 7 7");
  resize();
}

function render(error) {
  const { project, accounts, chats, turns, chat } = state || { project: "", accounts: [], chats: [], turns: [] };
  const selected = chats.find(item => item.id === chat);
  const scope = $(".scope");
  scope.hidden = !project;
  if ($("#project").textContent !== project) scope.open = false;
  $("#project").textContent = project;
  $("#folder").textContent = project.split(/[\\/]/).pop();
  $(".identity").hidden = !accounts.length;
  account.replaceChildren(...accounts.map(a => new Option(a.name, a.id)));
  if (accounts.length && !state.account) account.prepend(new Option(t.choose, ""));
  account.value = state?.account || "";
  $("aside").hidden = $(".toolbar").hidden = !chats.length;
  $("#history").replaceChildren(...chats.map(row));
  $("#title").textContent = selected?.title || t.new;
  $("#delete").hidden = !selected;
  $("main").classList.toggle("empty", !chat);
  $("#welcome").hidden = !!chat || !project;
  const last = turns.at(-1);
  const unavailable = selected && !state.running && (!selected.saved || last.state === "missing");
  const notice = error || (state.busy ? "busy" : !accounts.length ? "login" : !state.account ? "choose" :
    unavailable && last.state !== "missing" ? "restart" : "");
  $("#notice").textContent = t[notice] || "";
  $("#notice").toggleAttribute("data-alert", !!error && error !== "loading");
  $(".composer").hidden = !state?.account || !!state.busy || unavailable;
  $("#messages").replaceChildren(...turns.map(message));
  $("#scroll").scrollTop = $("#scroll").scrollHeight;
  browse(false);
}

function watch() {
  // Opening another project restarts the service but leaves this frame visible.
  // An idle check returns no messages and leaves the draft untouched.
  if (visible && state) {
    timer = setTimeout(() => act("watch", { turn: state.running }), state.running ? 850 : 1500);
  }
}

async function act(action, extra = {}, retry = 0) {
  if (waiting) return;
  clearTimeout(timer);
  const current = ++revision;
  const selection = state || restore;
  const args = action === "open" ? {
    previousProject: selection?.project, account: selection?.account, chat: selection?.chat,
  } : {
    context: state.context, account: state.account, chat: state.chat, turn: state.turns.at(-1)?.id || 0,
  };
  if (action !== "watch") {
    waiting = true;
    controls();
  }
  try {
    const result = await request("tools/call", { name: "project_chat", arguments: { ...args, action, ...extra } });
    if (current !== revision) return;
    const data = result.structuredContent;
    if (!data || data.error || result.isError) throw { problem: data?.error, stopRequested: data?.stopRequested };
    if (action === "watch" && data.running === state.running) {
      watch();
      return;
    }
    if (action === "send" || data.project !== selection?.project ||
        data.account !== selection?.account || data.chat !== selection?.chat) {
      prompt.value = "";
    } else if (restore) prompt.value = restore.draft || "";
    restore = null;
    state = data;
    render();
  } catch (error) {
    if (current !== revision) return;
    const unavailable = error.code === -32003 || error.code === -32002;
    const changed = error.problem === "stale";
    // A manual refresh can still reach the old project after the view was cleared.
    const restarting = error.code === -32005 || ((error.code === -32003 || changed) && (selection || retry));
    const write = ["send", "stop", "delete"].includes(action);
    // A replacement service may reject a replay of an already committed write.
    const rejected = unavailable || (error.problem && !["storage", "unknown"].includes(error.problem));
    if (state) {
      // Never put a possibly delivered message back into the composer.
      // For an uncertain first turn, refresh the latest chat to check the result.
      const uncertain = action === "send" && !rejected;
      restore = { project: state.project, account: state.account, manual: write,
        chat: uncertain && !state.chat ? undefined : state.chat, draft: uncertain ? "" : prompt.value };
    }
    state = null;
    prompt.value = "";
    if (write) {
      // Keep the outcome visible until the user explicitly refreshes.
      if (action === "send") render(rejected ? "unsent" : "deliveryUnknown");
      else if (action === "stop" && error.stopRequested) {
        render(error.problem);
        $("#notice").prepend(t.stopped + " ");
      } else render(rejected ? "notApplied" : "actionUnknown");
    } else if (visible && restarting && retry < 3) {
      render("loading");
      timer = setTimeout(() => act("open", {}, retry + 1), changed && !retry ? 0 : 400 * (retry + 1));
    } else if (action === "open" && changed) {
      // Removing the active project can leave this service bound to the old folder.
      render("unavailable");
    } else render(error.problem || (unavailable ? "unavailable" : "offline"));
  }
  waiting = false;
  controls();
  watch();
  if (!prompt.disabled && !$(".composer").hidden && action !== "open") prompt.focus();
}

function refresh() {
  act("open");
}

send.onclick = () => {
  if (state.running) act("stop");
  else if (prompt.value.trim()) act("send", { prompt: prompt.value });
};
prompt.oninput = resize;
prompt.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!event.repeat) send.click();
  }
};
$("#new").onclick = () => act("read", { chat: "" });
$("#refresh").onclick = refresh;
$("#browse").onclick = () => browse(!$("#workspace").classList.contains("browsing"));
account.onchange = () => {
  restore = { project: state.project, account: account.value };
  state = null;
  prompt.value = "";
  render("loading");
  act("open");
};
$("#delete").onclick = async () => {
  const selected = state;
  try {
    const result = await request("ui/confirm", { title: t.delete, message: t.confirm, danger: true, confirmLabel: t.delete });
    if (!result.confirmed) return;
    if (selected === state) act("delete");
    else $("#notice").textContent = t.notApplied;
  } catch {
    $("#notice").textContent = t.notApplied;
  }
};

const init = await request("ui/initialize", { protocolVersion: 1 });
theme(init.theme);
const locale = init.locale || "en";
t = strings[locale] || strings[locale.split("-")[0]] || strings.en;
document.documentElement.lang = locale;
document.documentElement.dir = ["ar", "fa", "prs", "ps"].includes(locale) ? "rtl" : "ltr";
dates = new Intl.DateTimeFormat(locale, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
for (const node of document.querySelectorAll("[data-text]")) node.textContent = t[node.dataset.text];
prompt.placeholder = t.prompt;
prompt.setAttribute("aria-label", t.prompt);
account.setAttribute("aria-label", t.choose);
$("#history").setAttribute("aria-label", t.history);
$("#notice").textContent = t.loading;
refresh();
