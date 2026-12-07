// Talks to the workbench that frames this view: JSON-RPC 2.0 over postMessage.
const waiting = new Map();
let nextId = 1;

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    waiting.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

window.addEventListener("message", event => {
  const message = event.data;
  if (event.source !== window.parent || !message || message.jsonrpc !== "2.0") return;
  if (message.method === "ui/themeChanged") applyTheme(message.params);
  if (message.method === "ui/visibilityChanged") {
    const next = !message.params || message.params.visible !== false;
    const woke = !visible && next;
    visible = next;
    if (woke) refresh(false);
  }
  const pending = waiting.get(message.id);
  if (!pending) return;
  waiting.delete(message.id);
  if (message.error) pending.reject(new Error(message.error.message || "request failed"));
  else pending.resolve(message.result);
});

const STRINGS = {
  "zh-CN": {
    title: "会话用量",
    loading: "正在读取…",
    refresh: "立即刷新",
    resetsIn: t => `${t} 后重置`,
    noReading: "暂无读数",
    noSessions: "没有正在运行的会话",
    unknownModel: "模型未知",
    account: label => `账号 ${label}`,
    busy: "忙碌",
    idle: "空闲",
    tokensOnly: "启用终端状态栏后，这里会显示窗口大小和占用百分比",
    tokensOnlyOn: "这个会话暂时没有占用百分比的读数；它的终端状态栏下次更新后，这里会显示",
    lineOn: "终端状态栏已启用",
    lineOff: "终端状态栏未启用",
    lineStale: "终端状态栏需要更新",
    lineOther: "已配置其他状态栏",
    enable: "启用",
    disable: "停用",
    update: "更新",
    enableTitle: "启用终端状态栏？",
    enableMessage: "会在 ~/.claude/settings.json 里加入一项 statusLine，让每个会话的终端底部显示模型、context 和额度。会话下次刷新时生效，可随时在这里停用。",
    disableTitle: "停用终端状态栏？",
    disableMessage: "会从 ~/.claude/settings.json 里移除 statusLine。之后浮窗只能显示 token 数，无法显示占用百分比。",
    failed: msg => `暂时无法读取：${msg}`,
    startFailed: msg => `无法启动：${msg}`,
    autoTitle: "自动压缩",
    autoSwitch: "自动压缩开关",
    autoOn: (p, list) => `context 接近窗口的 ${p}% 时自动压缩${list ? `：${list}` : ""}`,
    autoOff: "未开启，按 Claude Code 默认时机压缩",
    autoUnavailable: "启用终端状态栏并在会话里发一条消息后可用",
    autoMinimum: "最低 100k",
    autoEnableTitle: p => `接近 ${p}% 时自动压缩？`,
    autoEnableMessage: p => `会把自动压缩窗口（autoCompactWindow）写入每个账号的 Claude Code 设置，由 Claude Code 在 context 接近窗口的 ${p}%（提前约 ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)}）时自行压缩。新开或重开的会话自动生效；已经在运行的会话，要在它的终端里输入一次浮窗给出的 /autocompact 命令。关闭开关会恢复原来的设置。`,
    autoOver: (n, p) => `当前有 ${n} 个会话已超过新的实际压缩触发点（新的压缩窗口减去 ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)}），生效后它们会在下一次请求时被压缩，压缩后无法撤销。`,
    pendingTitle: n => `${n} 个运行中的会话待生效（橙色刻度）`,
    pendingHow: "在其终端输入一次，或重开会话",
    pendingHowType: "在其终端输入一次",
    pendingTip: command => `待生效：在其终端输入 ${command}，或重开会话`,
    pendingTipType: command => `待生效：在其终端输入 ${command}（设置里的数值被手动改过，重开不会生效）`,
    markTip: window => window
      ? `刻度是压缩窗口 ${formatTokens(window)}。实际压缩触发点是 ${formatTokens(window)} 减去 ${formatTokens(OUTPUT_RESERVE)}（给回复预留）再减去 ${formatTokens(COMPACT_BUFFER)}（缓冲），约 ${formatTokens(window - OUTPUT_RESERVE - COMPACT_BUFFER)}`
      : `刻度是压缩窗口。实际压缩触发点是窗口减去 ${formatTokens(OUTPUT_RESERVE)}（给回复预留）再减去 ${formatTokens(COMPACT_BUFFER)}（缓冲）`,
    copy: "复制",
    autoCopied: command => `已复制 ${command}，粘贴到会话终端并回车`,
    autoLowerTitle: p => `把压缩时机改为 ${p}%？`,
    autoApplied: p => `自动压缩已设为 ${p}%`,
    autoStopped: "自动压缩已关闭",
    autoPartial: "有设置文件无法写入，自动压缩可能没有对所有账号生效",
  },
  "zh-TW": {
    title: "工作階段用量",
    loading: "正在讀取…",
    refresh: "立即重新整理",
    resetsIn: t => `${t} 後重置`,
    noReading: "尚無讀數",
    noSessions: "沒有執行中的工作階段",
    unknownModel: "模型未知",
    account: label => `帳號 ${label}`,
    busy: "忙碌",
    idle: "閒置",
    tokensOnly: "啟用終端機狀態列後，這裡會顯示視窗大小與使用百分比",
    tokensOnlyOn: "這個工作階段暫時沒有使用百分比的讀數；它的終端機狀態列下次更新後，這裡會顯示",
    lineOn: "終端機狀態列已啟用",
    lineOff: "終端機狀態列未啟用",
    lineStale: "終端機狀態列需要更新",
    lineOther: "已設定其他狀態列",
    enable: "啟用",
    disable: "停用",
    update: "更新",
    enableTitle: "啟用終端機狀態列？",
    enableMessage: "會在 ~/.claude/settings.json 加入一項 statusLine，讓每個工作階段的終端機底部顯示模型、context 與額度。工作階段下次重新整理時生效，可隨時在這裡停用。",
    disableTitle: "停用終端機狀態列？",
    disableMessage: "會從 ~/.claude/settings.json 移除 statusLine。之後浮動視窗只能顯示 token 數，無法顯示使用百分比。",
    failed: msg => `暫時無法讀取：${msg}`,
    startFailed: msg => `無法啟動：${msg}`,
    autoTitle: "自動壓縮",
    autoSwitch: "自動壓縮開關",
    autoOn: (p, list) => `context 接近視窗的 ${p}% 時自動壓縮${list ? `：${list}` : ""}`,
    autoOff: "未開啟，依 Claude Code 預設時機壓縮",
    autoUnavailable: "啟用終端機狀態列並在工作階段送出一則訊息後可用",
    autoMinimum: "最低 100k",
    autoEnableTitle: p => `接近 ${p}% 時自動壓縮？`,
    autoEnableMessage: p => `會把自動壓縮視窗（autoCompactWindow）寫入每個帳號的 Claude Code 設定，由 Claude Code 在 context 接近視窗的 ${p}%（提前約 ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)}）時自行壓縮。新開或重開的工作階段自動生效；已在執行的工作階段，要在它的終端機輸入一次浮動視窗提供的 /autocompact 指令。關閉開關會還原原本的設定。`,
    autoOver: (n, p) => `目前有 ${n} 個工作階段已超過新的實際壓縮觸發點（新的壓縮視窗減去 ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)}），生效後它們會在下一次請求時被壓縮，壓縮後無法復原。`,
    pendingTitle: n => `${n} 個執行中的工作階段待生效（橘色刻度）`,
    pendingHow: "在其終端機輸入一次，或重開工作階段",
    pendingHowType: "在其終端機輸入一次",
    pendingTip: command => `待生效：在其終端機輸入 ${command}，或重開工作階段`,
    pendingTipType: command => `待生效：在其終端機輸入 ${command}（設定裡的數值被手動改過，重開不會生效）`,
    markTip: window => window
      ? `刻度是壓縮視窗 ${formatTokens(window)}。實際壓縮觸發點是 ${formatTokens(window)} 減去 ${formatTokens(OUTPUT_RESERVE)}（給回覆預留）再減去 ${formatTokens(COMPACT_BUFFER)}（緩衝），約 ${formatTokens(window - OUTPUT_RESERVE - COMPACT_BUFFER)}`
      : `刻度是壓縮視窗。實際壓縮觸發點是視窗減去 ${formatTokens(OUTPUT_RESERVE)}（給回覆預留）再減去 ${formatTokens(COMPACT_BUFFER)}（緩衝）`,
    copy: "複製",
    autoCopied: command => `已複製 ${command}，貼到工作階段的終端機並按 Enter`,
    autoLowerTitle: p => `把壓縮時機改為 ${p}%？`,
    autoApplied: p => `自動壓縮已設為 ${p}%`,
    autoStopped: "自動壓縮已關閉",
    autoPartial: "有設定檔無法寫入，自動壓縮可能沒有對所有帳號生效",
  },
  en: {
    title: "Session Meter",
    loading: "Loading…",
    refresh: "Refresh now",
    resetsIn: t => `resets in ${t}`,
    noReading: "no reading yet",
    noSessions: "No running sessions",
    unknownModel: "model unknown",
    account: label => `Account ${label}`,
    busy: "Busy",
    idle: "Idle",
    tokensOnly: "Turn on the terminal status line to see the window size and percentage here",
    tokensOnlyOn: "No percentage reading for this session at the moment; it appears here once the session's terminal status line next updates",
    lineOn: "Terminal status line is on",
    lineOff: "Terminal status line is off",
    lineStale: "Terminal status line needs an update",
    lineOther: "Another status line is configured",
    enable: "Turn on",
    disable: "Turn off",
    update: "Update",
    enableTitle: "Turn on the terminal status line?",
    enableMessage: "This adds a statusLine entry to ~/.claude/settings.json so the bottom of each session's terminal shows the model, context and usage limits. It takes effect the next time a session refreshes, and you can turn it off here at any time.",
    disableTitle: "Turn off the terminal status line?",
    disableMessage: "This removes statusLine from ~/.claude/settings.json. The overlay will then show token counts only, without percentages.",
    failed: msg => `Could not read usage: ${msg}`,
    startFailed: msg => `Could not start: ${msg}`,
    autoTitle: "Auto-compact",
    autoSwitch: "Auto-compact switch",
    autoOn: (p, list) => `Compacts when context nears ${p}% of the window${list ? `: ${list}` : ""}`,
    autoOff: "Off: Claude Code compacts at its default point",
    autoUnavailable: "Available once the terminal status line is on and a session has sent a message",
    autoMinimum: "minimum 100k",
    autoEnableTitle: p => `Compact automatically as context nears ${p}%?`,
    autoEnableMessage: p => `This writes the auto-compact window (autoCompactWindow) to each account's Claude Code settings, and Claude Code then compacts by itself when context nears ${p}% of the window (about ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)} before it). Sessions you start or reopen pick it up by themselves; a session that is already running needs the /autocompact command shown in the overlay typed into its terminal once. Turning the switch off restores the previous settings.`,
    autoOver: (n, p) => `${n} session${n === 1 ? " is" : "s are"} already past where compaction would start (the new window less ${formatTokens(OUTPUT_RESERVE + COMPACT_BUFFER)}) and will be compacted on the next request once this is in effect. Compaction cannot be undone.`,
    pendingTitle: n => `${n} running session${n === 1 ? "" : "s"} not in effect yet (orange mark)`,
    pendingHow: "Type once in its terminal, or reopen it",
    pendingHowType: "Type once in its terminal",
    pendingTip: command => `Not in effect yet: type ${command} in its terminal, or reopen the session`,
    pendingTipType: command => `Not in effect yet: type ${command} in its terminal (the setting was changed by hand, so reopening will not do it)`,
    markTip: window => window
      ? `The mark is the ${formatTokens(window)} auto-compact window. Compaction actually starts at ${formatTokens(window)} minus ${formatTokens(OUTPUT_RESERVE)} (kept for the reply) minus ${formatTokens(COMPACT_BUFFER)} (buffer), about ${formatTokens(window - OUTPUT_RESERVE - COMPACT_BUFFER)}`
      : `The mark is the auto-compact window. Compaction actually starts at the window minus ${formatTokens(OUTPUT_RESERVE)} (kept for the reply) minus ${formatTokens(COMPACT_BUFFER)} (buffer)`,
    copy: "Copy",
    autoCopied: command => `Copied ${command}. Paste it into the session's terminal and press Enter`,
    autoLowerTitle: p => `Change the compaction point to ${p}%?`,
    autoApplied: p => `Auto-compact set to ${p}%`,
    autoStopped: "Auto-compact turned off",
    autoPartial: "A settings file could not be written, so auto-compact may not apply to every account",
  },
};

// Theme colors worth following; surfaces stay translucent tints from style.css.
const THEME_TOKENS = ["ink", "strong", "muted", "accent", "success", "danger"];
const POLL_MS = 5000;
// Claude Code compacts below the auto-compact window: it keeps room for the reply (the model's
// output limit, at most 20k) and a further buffer. Read from Claude Code 2.1.336.
const OUTPUT_RESERVE = 20000;
const COMPACT_BUFFER = 13000;
const MIN_WINDOW = 100000;  // the smallest auto-compact window Claude Code accepts, as in server.py

let visible = true;
let isFloating = true;
let text = STRINGS.en;
let inFlight = false;
let refreshQueued = false;  // a refresh was asked for while another was in flight
let lastHeight = 0;
let lastSignature = "";
let lineState = "";
let auto = null;        // the auto-compact part of the last report
let liveSessions = [];  // every session of the last report
let dragging = false;   // the slider is being moved and has not been applied yet
let autoBusy = false;   // a change to auto-compact is being confirmed or applied

const el = id => document.getElementById(id);

function make(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function pickStrings(locale) {
  const code = String(locale || "").toLowerCase();
  if (code === "zh-tw" || code === "zh-hk" || code === "zh-hant") return STRINGS["zh-TW"];
  if (code.startsWith("zh")) return STRINGS["zh-CN"];
  return STRINGS.en;
}

function applyLocale(locale) {
  text = pickStrings(locale);
  document.documentElement.lang = text === STRINGS.en ? "en" : text === STRINGS["zh-TW"] ? "zh-TW" : "zh-CN";
  el("title").textContent = text.title;
  el("refresh").title = text.refresh;
  el("refresh").setAttribute("aria-label", text.refresh);
  el("auto-title").textContent = text.autoTitle;
  el("auto-switch").setAttribute("aria-label", text.autoSwitch);
  el("auto-range").setAttribute("aria-label", text.autoTitle);
}

function applyTheme(theme) {
  const root = document.documentElement;
  root.dataset.scheme = theme && theme.scheme === "dark" ? "dark" : "light";
  const tokens = (theme && theme.tokens) || {};
  for (const name of THEME_TOKENS) {
    if (typeof tokens[name] === "string" && tokens[name]) root.style.setProperty(`--${name}`, tokens[name]);
    else root.style.removeProperty(`--${name}`);
  }
}

function toneFor(percent) {
  if (percent >= 85) return "high";
  if (percent >= 65) return "warn";
  return "";
}

function formatTokens(count) {
  if (typeof count !== "number" || count < 0) return "?";
  if (count < 1000) return String(Math.round(count));
  if (count < 10000) return `${parseFloat((count / 1000).toFixed(1))}k`;
  if (count < 999500) return `${Math.round(count / 1000)}k`;
  return `${parseFloat((count / 1000000).toFixed(1))}M`;
}

function formatRemaining(seconds) {
  if (seconds < 60) return "<1m";
  let minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  let hours = Math.floor(minutes / 60);
  minutes %= 60;
  if (hours < 24) return minutes ? `${hours}h${minutes}m` : `${hours}h`;
  const days = Math.floor(hours / 24);
  hours %= 24;
  return hours ? `${days}d${hours}h` : `${days}d`;
}

function bar(percent, mark, markPending, markTitle) {
  const node = make("div", "bar");
  const tone = percent === null ? "" : toneFor(Math.round(percent));
  if (tone) node.classList.add(tone);
  const fill = make("i");
  fill.style.width = `${percent === null ? 0 : Math.max(0, Math.min(100, percent))}%`;
  node.appendChild(fill);
  if (typeof mark === "number") {
    const tick = make("b", markPending ? "mark pending" : "mark");
    tick.style.left = mark >= 100 ? "calc(100% - 2px)" : `${Math.max(0, mark)}%`;
    if (markTitle) tick.title = markTitle;
    node.appendChild(tick);
  }
  return node;
}

function limitRow(parent, label, reading, now) {
  const percent = reading ? reading.used_percent : null;
  parent.appendChild(make("span", "limit-name", label));
  parent.appendChild(bar(percent));
  const shown = make("span", "limit-pct", percent === null ? "—" : `${Math.round(percent)}%`);
  if (percent !== null && toneFor(Math.round(percent))) shown.classList.add(toneFor(Math.round(percent)));
  parent.appendChild(shown);
  parent.appendChild(make("span", "limit-reset",
    reading ? text.resetsIn(formatRemaining(reading.resets_at - now)) : text.noReading));
}

function sessionNode(session) {
  const node = make("div", "session");

  const top = make("div", "session-top");
  const dot = make("span", `dot ${session.status === "busy" ? "busy" : session.status === "idle" ? "idle" : ""}`);
  if (session.status === "busy" || session.status === "idle") dot.title = text[session.status];
  top.appendChild(dot);
  const name = make("span", "session-name", session.name || "?");
  name.title = [session.name, session.cwd].filter(Boolean).join("\n");
  top.appendChild(name);
  const model = make("span", "session-model", session.model ? session.model.name : text.unknownModel);
  if (session.effort) model.appendChild(make("span", "effort", ` × ${session.effort}`));
  if (session.fast) model.appendChild(make("span", "effort", " ⚡"));
  top.appendChild(model);
  node.appendChild(top);

  const context = session.context || {};
  if (typeof context.used_tokens === "number") {
    const known = typeof context.used_percent === "number";
    const row = make("div", "session-ctx");
    row.appendChild(make("span", "ctx-label", "ctx"));
    const waiting = context.compact_state === "pending";
    // Without a known window the mark goes where the chosen share puts it.
    const mark = context.compact_at_tokens && context.window_tokens
      ? (context.compact_at_tokens / context.window_tokens) * 100
      : (context.compact_state && auto ? auto.percent : null);
    // Reopening only helps while the settings still hold the chosen share.
    const pendingTip = waiting && context.compact_command
      ? (context.compact_on_restart === false ? text.pendingTipType : text.pendingTip)(context.compact_command) : "";
    const markTip = mark === null ? "" : text.markTip(context.compact_at_tokens && context.window_tokens ? context.compact_at_tokens : null);
    row.appendChild(bar(known ? context.used_percent : null, mark, waiting, [pendingTip, markTip].filter(Boolean).join("\n")));
    if (pendingTip) row.title = pendingTip;
    const amount = formatTokens(context.used_tokens) + (context.window_tokens ? ` / ${formatTokens(context.window_tokens)}` : "");
    row.appendChild(make("span", "ctx-amount", amount));
    const shown = make("span", "pct", known ? `${Math.round(context.used_percent)}%` : "—");
    if (known && toneFor(Math.round(context.used_percent))) shown.classList.add(toneFor(Math.round(context.used_percent)));
    if (!known && !waiting) row.title = lineState === "enabled" || lineState === "stale" ? text.tokensOnlyOn : text.tokensOnly;
    row.appendChild(shown);
    node.appendChild(row);
  }
  return node;
}

function copyCommand(command) {
  request("ui/copy", { text: command })
    .then(() => request("ui/notify", { message: text.autoCopied(command) }))
    .catch(failure => request("ui/notify", { message: failure.message, tone: "error" }).catch(() => {}));
}

function renderAccounts(data) {
  const now = data.generated_at;
  const root = el("accounts");
  root.replaceChildren();
  const several = data.accounts.length > 1;
  let busy = false;
  liveSessions = [];
  for (const account of data.accounts) {
    liveSessions.push(...account.sessions);
    const section = make("section", "account");
    if (several) section.appendChild(make("div", "account-label", text.account(account.label)));

    const limits = make("div", "card limits");
    limitRow(limits, "5h", account.limits.five_hour, now);
    limitRow(limits, "7d", account.limits.seven_day, now);
    section.appendChild(limits);

    const sessions = make("div", "card sessions");
    for (const session of account.sessions) {
      if (session.status === "busy") busy = true;
      sessions.appendChild(sessionNode(session));
    }
    if (!account.sessions.length) sessions.appendChild(make("div", "empty", text.noSessions));
    section.appendChild(sessions);
    root.appendChild(section);
  }
  el("head-dot").className = `dot ${busy ? "busy" : "idle"}`;
  const note = el("note");
  note.classList.remove("error");
  note.textContent = text.noSessions;
  note.hidden = data.accounts.length > 0;
  root.hidden = data.accounts.length === 0;
}

function renderFooter(state) {
  lineState = state;
  const label = { enabled: text.lineOn, disabled: text.lineOff, stale: text.lineStale, other: text.lineOther }[state] || "";
  el("line-state").textContent = label;
  const toggle = el("line-toggle");
  const action = { enabled: text.disable, disabled: text.enable, stale: text.update }[state];
  toggle.hidden = !action;
  toggle.textContent = action || "";
  el("foot").hidden = !label;
}

function renderAutoText() {
  const percent = Number(el("auto-range").value);
  el("auto-value").textContent = `${percent}%`;
  let hint;
  if (!auto.available) hint = text.autoUnavailable;
  else if (!auto.enabled) hint = text.autoOff;
  else {
    // The token counts belong to the share that is applied, not to one still being dragged to.
    const applied = percent === auto.percent;
    hint = text.autoOn(percent, applied
      ? auto.models.map(model => `${model.name} ${formatTokens(model.compact_at_tokens)}`).join(" · ") : "");
    if (applied && auto.models.some(model => model.raised_to_minimum)) hint += ` (${text.autoMinimum})`;
  }
  el("auto-hint").textContent = hint;
}

// Sessions that were running before the share was chosen, with the command that
// brings it into effect. Models with different windows need different commands.
function renderPending() {
  const commands = new Map();
  let reopenWorks = true;
  for (const session of liveSessions) {
    const context = session.context || {};
    if (context.compact_state === "pending" && context.compact_command) {
      commands.set(context.compact_command, (commands.get(context.compact_command) || 0) + 1);
      if (context.compact_on_restart === false) reopenWorks = false;
    }
  }
  const total = [...commands.values()].reduce((sum, count) => sum + count, 0);
  el("auto-pending").hidden = !auto || !auto.enabled || total === 0;
  if (!total) return;
  el("pending-title").textContent = text.pendingTitle(total);
  el("pending-how").textContent = reopenWorks ? text.pendingHow : text.pendingHowType;
  const chips = el("pending-chips");
  chips.replaceChildren();
  for (const [command, count] of commands) {
    const chip = make("button", "chip");
    chip.type = "button";
    chip.title = text.copy;
    chip.appendChild(make("code", "", command));
    if (commands.size > 1) chip.appendChild(make("span", "chip-count", `×${count}`));
    chip.appendChild(make("span", "chip-action", text.copy));
    chip.addEventListener("click", () => copyCommand(command));
    chips.appendChild(chip);
  }
}

// The filled part of the slider's track.
function paintRange() {
  const range = el("auto-range");
  const low = Number(range.min), high = Number(range.max);
  range.style.setProperty("--fill", `${((Number(range.value) - low) / (high - low)) * 100}%`);
}

function renderAuto(data) {
  auto = data.auto_compact || null;
  const card = el("auto");
  card.hidden = !auto;
  if (!auto) return;
  const range = el("auto-range");
  if (Array.isArray(auto.percent_range)) {
    range.min = auto.percent_range[0];
    range.max = auto.percent_range[1];
  }
  if (!dragging && !autoBusy) range.value = auto.percent;
  card.dataset.on = String(auto.enabled);
  el("auto-switch").setAttribute("aria-checked", String(auto.enabled));
  el("auto-switch").disabled = range.disabled = !auto.available || autoBusy;
  paintRange();
  renderAutoText();
  renderPending();
}

// The name a settings file keeps a model under, as canonical_model in server.py: no [1m], no date.
function settingsName(id) {
  return typeof id === "string" ? id.trim().replace(/\[[^\]]*\]$/, "").replace(/-\d{8}$/, "") || null : null;
}

// Where a session would compact with the share set to percent, or null without a window to place it
// in. The plugin writes one window per model name, scaled from the largest window seen for that name
// (variants share it), as compact_at in server.py does; the session holds it to its own window, and
// Claude Code starts below it. A report that leaves the percentage out still has tokens and window.
function compactsFrom(session, percent) {
  const window = session.context && session.context.window_tokens;
  if (!window) return null;
  const name = settingsName(session.model && session.model.id);
  const model = auto && name ? auto.models.find(entry => entry.id === name) : null;
  const scale = model && model.window_tokens ? model.window_tokens : window;
  const chosen = Math.max(MIN_WINDOW, Math.min(Math.round((scale * percent) / 100 / 1000) * 1000, scale));
  return Math.min(chosen, window) - OUTPUT_RESERVE - COMPACT_BUFFER;
}

function sessionsAbove(percent) {
  return liveSessions.filter(session => {
    const from = compactsFrom(session, percent);
    const used = session.context && session.context.used_tokens;
    return from !== null && typeof used === "number" && used >= from;
  }).length;
}

// Turning the feature on always asks first; so does lowering the share below a
// session's present use, because that session is then compacted.
async function applyAuto(enabled, percent, ask) {
  if (autoBusy || !auto) return;
  autoBusy = true;
  el("auto-switch").disabled = el("auto-range").disabled = true;
  const turningOn = enabled && !auto.enabled;
  const changed = enabled !== auto.enabled || (enabled && percent !== auto.percent);
  try {
    if (ask) {
      const above = sessionsAbove(percent);
      const parts = [];
      if (turningOn) parts.push(text.autoEnableMessage(percent));
      if (above) parts.push(text.autoOver(above, percent));
      const answer = await request("ui/confirm", {
        title: turningOn ? text.autoEnableTitle(percent) : text.autoLowerTitle(percent),
        message: parts.join(" "),
        confirmLabel: turningOn ? text.enable : text.update,
        danger: above > 0,
      });
      if (!answer || !answer.confirmed) return;
    }
    const result = readResult(await request("tools/call", {
      name: "auto_compact_setup",
      arguments: { enabled, percent },
    }));
    if (result.refused && result.refused.length) {
      request("ui/notify", { message: text.autoPartial, tone: "error" }).catch(() => {});
    } else if (changed) {
      request("ui/notify", { message: result.enabled ? text.autoApplied(result.percent) : text.autoStopped }).catch(() => {});
    }
  } catch (failure) {
    request("ui/notify", { message: failure.message, tone: "error" }).catch(() => {});
  } finally {
    autoBusy = false;
    dragging = false;
    lastSignature = "";
    refresh(true);
  }
}

// What the page shows, so an unchanged poll does not rebuild it.
function signatureOf(data) {
  const now = data.generated_at;
  const remaining = reading => (reading ? [reading.used_percent, formatRemaining(reading.resets_at - now)] : null);
  return JSON.stringify([
    data.status_line && data.status_line.state,
    data.auto_compact && [data.auto_compact.enabled, data.auto_compact.percent, data.auto_compact.available,
      data.auto_compact.models.map(model => [model.id, model.compact_at_tokens, model.raised_to_minimum])],
    data.accounts.map(account => [
      account.label,
      remaining(account.limits.five_hour),
      remaining(account.limits.seven_day),
      account.sessions.map(s => [s.session_id, s.name, s.status, s.model && s.model.name, s.effort, s.fast, s.context]),
    ]),
  ]);
}

function syncHeight() {
  if (!isFloating) return;
  requestAnimationFrame(() => {
    const height = Math.ceil(el("hud").getBoundingClientRect().height);
    if (height > 60 && Math.abs(height - lastHeight) >= 2) {
      lastHeight = height;
      request("ui/resize", { height }).catch(() => {});
    }
  });
}

function showError(message) {
  const note = el("note");
  note.classList.add("error");
  note.textContent = message;
  note.hidden = false;
  el("accounts").hidden = true;
  el("auto").hidden = true;
  el("foot").hidden = true;
  lastSignature = "";
  syncHeight();
}

function readResult(result) {
  if (result.isError) {
    throw new Error(result.content && result.content[0] ? result.content[0].text : "tool error");
  }
  return result.structuredContent || JSON.parse(result.content[0].text);
}

async function refresh(manual) {
  if (!visible && !manual) return;
  if (inFlight) {
    // The reply on its way may be older than what prompted this call, so ask once more when it lands.
    if (manual) refreshQueued = true;
    return;
  }
  inFlight = true;
  const button = el("refresh");
  if (manual) button.classList.add("spinning");
  try {
    const data = readResult(await request("tools/call", { name: "session_usage", arguments: {} }));
    const signature = signatureOf(data);
    if (signature !== lastSignature) {
      lastSignature = signature;
      auto = data.auto_compact || null;  // the session rows place their marks by it
      renderFooter(data.status_line ? data.status_line.state : "");  // and word their hints by the line's state
      renderAccounts(data);
      renderAuto(data);
      syncHeight();
    }
  } catch (failure) {
    showError(text.failed(failure.message));
  } finally {
    inFlight = false;
    if (manual) setTimeout(() => button.classList.remove("spinning"), 500);
    if (refreshQueued) {
      refreshQueued = false;
      refresh(true);
    }
  }
}

async function toggleLine() {
  const enabling = lineState !== "enabled";
  const toggle = el("line-toggle");
  toggle.disabled = true;
  try {
    const answer = await request("ui/confirm", {
      title: enabling ? text.enableTitle : text.disableTitle,
      message: enabling ? text.enableMessage : text.disableMessage,
      confirmLabel: enabling ? (lineState === "stale" ? text.update : text.enable) : text.disable,
    });
    if (!answer || !answer.confirmed) return;
    const result = await request("tools/call", {
      name: "status_line_setup",
      arguments: { action: enabling ? "enable" : "disable" },
    });
    const state = readResult(result).state;
    renderFooter(state);
    lastSignature = "";
    request("ui/notify", { message: state === "enabled" ? text.lineOn : text.lineOff }).catch(() => {});
  } catch (failure) {
    request("ui/notify", { message: failure.message, tone: "error" }).catch(() => {});
  } finally {
    toggle.disabled = false;
    refresh(true);
  }
}

el("refresh").addEventListener("click", () => refresh(true));
el("line-toggle").addEventListener("click", toggleLine);
el("auto-switch").addEventListener("click", () => {
  if (!auto) return;
  const turningOn = !auto.enabled;
  applyAuto(turningOn, Number(el("auto-range").value), turningOn);
});
el("auto-range").addEventListener("input", () => {
  dragging = true;
  paintRange();
  if (auto) renderAutoText();
});
el("auto-range").addEventListener("change", () => {
  if (!auto) return;
  const percent = Number(el("auto-range").value);
  if (percent === auto.percent) {
    dragging = false;
    return;
  }
  // While the feature is off the choice is only remembered.
  applyAuto(auto.enabled, percent, auto.enabled && percent < auto.percent && sessionsAbove(percent) > 0);
});

request("ui/initialize", { protocolVersion: 1 }).then(result => {
  isFloating = (result && result.presentation) === "floating";
  document.documentElement.dataset.presentation = isFloating ? "floating" : "page";
  applyTheme(result && result.theme);
  applyLocale(result && result.locale);
  el("note").textContent = text.loading;
  refresh(false);
  setInterval(() => refresh(false), POLL_MS);
}, failure => {
  showError(text.startFailed(failure.message));
});
