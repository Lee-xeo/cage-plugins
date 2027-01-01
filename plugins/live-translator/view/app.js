const waiting = new Map();
let nextId = 1;

function rpcRequest(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = setTimeout(() => {
      waiting.delete(id);
      reject(new Error("插件服务响应超时"));
    }, 10000);
    waiting.set(id, { resolve, reject, timer });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function applyTheme(theme) {
  if (!theme) return;
  if (theme.scheme === "light" || theme.scheme === "dark") {
    document.documentElement.dataset.scheme = theme.scheme;
  }
}

window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== window.parent || !msg || msg.jsonrpc !== "2.0") return;
  if (msg.id !== undefined) {
    const pending = waiting.get(msg.id);
    if (!pending) return;
    clearTimeout(pending.timer);
    waiting.delete(msg.id);
    if (msg.error) pending.reject(new Error(msg.error.message || "RPC error"));
    else pending.resolve(msg.result);
    return;
  }
  if (msg.method === "ui/themeChanged") {
    applyTheme(msg.params);
  } else if (msg.method === "ui/visibilityChanged") {
    isVisible = Boolean(msg.params?.visible);
    if (isVisible) schedulePoll(60);
    else pauseCloud();
  }
});

const sessionSelect = document.getElementById("sessionSelect");
const toggleSourceBtn = document.getElementById("toggleSourceBtn");
const toggleThinkingBtn = document.getElementById("toggleThinkingBtn");
const toggleToolsBtn = document.getElementById("toggleToolsBtn");
const togglePauseBtn = document.getElementById("togglePauseBtn");
const clearBtn = document.getElementById("clearBtn");
const retryBtn = document.getElementById("retryBtn");
const statusDot = document.getElementById("statusDot");
const statusText = document.getElementById("statusText");
const engineBadge = document.getElementById("engineBadge");
const feed = document.getElementById("feed");
const planDock = document.getElementById("planDock");
const lightbox = document.getElementById("lightbox");
const lightboxImg = document.getElementById("lightboxImg");
const jumpBottomBtn = document.getElementById("jumpBottomBtn");
const resizeRight = document.getElementById("resizeRight");
const resizeBottom = document.getElementById("resizeBottom");
const resizeCorner = document.getElementById("resizeCorner");

let showSource = false;
let isVisible = true;
let autoStick = true;
let pollTimer = null;
let selectionVersion = 0;
let lastRenderKey = "";
let currentState = null;
let floatWidth = 560;
let floatHeight = 680;
let planDockCollapsed = true;
let rowCache = new Map();
let historyPending = false;
let forceRefresh = false;
const readingPositions = new Map();
let pendingPosition = null;
let pageAnchor = "";
let newerPages = [];
let waitingForHistory = null;

function pauseCloud() {
  if (currentState && currentState.engine !== "local" && !currentState.paused) {
    callTool("translator_set_options", { paused: true, hidden: true }).catch(() => {});
  }
}
window.addEventListener("pagehide", pauseCloud);
const toolKinds = new Set(["tool", "plan", "wrap_up", "subagent"]);
const expandedFolds = new Set();

function isImagePreview(uri) {
  return typeof uri === "string" && uri.length <= 200000 &&
    /^data:image\/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/]+={0,2}$/.test(uri);
}

function openLightbox(src) {
  if (!isImagePreview(src) || !lightbox || !lightboxImg) return;
  lightboxImg.src = src;
  lightbox.classList.remove("hidden");
}

function closeLightbox() {
  if (!lightbox || !lightboxImg) return;
  lightbox.classList.add("hidden");
  lightboxImg.src = "";
}

async function persistUiState(verify = false) {
  const service = savedService;
  try {
    await rpcRequest("ui/setState", { state: { showSource, floatWidth, floatHeight, service } });
    if (!verify) return true;
    // 宿主可能吞掉本地存储异常，回读确认用户实际保存的非敏感字段。
    const stored = (await rpcRequest("ui/initialize", { protocolVersion: 1 })).state?.service;
    return stored?.native === service.native && stored.engine === service.engine
      && stored.local?.base === service.local?.base && stored.local?.model === service.local?.model;
  } catch {
    return false;
  }
}

async function copyTextSafe(text, label = "已复制") {
  try {
    if (text.length > 65536) {
      statusText.textContent = "超过宿主复制上限，请选中需要的段落分段复制";
      return;
    }
    await rpcRequest("ui/copy", { text });
    await rpcRequest("ui/notify", { message: label, tone: "info" });
  } catch (err) { statusText.textContent = err.message || "操作失败，请重试"; }
}

function isTableSeparator(line) {
  const s = (line || "").trim();
  return Boolean(s) && s.includes("|") && /^[\s|:\-]+$/.test(s) && s.includes("-");
}

function splitTableRow(line) {
  const cells = [""];
  for (const part of line.trim().match(/\\.|\x60[^\x60]*\x60|[^\x60\\|]+|./g) || []) {
    if (part === "|") cells.push("");
    else cells[cells.length - 1] += part;
  }
  if (!cells[0]) cells.shift();
  if (!cells.at(-1)) cells.pop();
  return cells.map(c => c.replace(/\\\|/g, "|").trim());
}

// 安全 DOM 渲染行内 Markdown：支持任意相对路径或 URL 的 [文本](目标)、行内代码、加粗、斜体、删除线
function renderInline(parent, text) {
  const tokenRe = /(`[^`\n]+`|\[[^\]\n]+\]\((?:[^()\s]|\([^()\s]*\))+\)|\*\*[^*\n]+\*\*|~~[^~\n]+~~|\*[^*\n]+\*)/g;
  let last = 0;
  let m;
  while ((m = tokenRe.exec(text)) !== null) {
    if (m.index > last) {
      parent.appendChild(document.createTextNode(text.slice(last, m.index)));
    }
    const tok = m[0];
    if (tok.startsWith("`")) {
      const code = document.createElement("code");
      code.textContent = tok.slice(1, -1);
      parent.appendChild(code);
    } else if (tok.startsWith("[")) {
      const lm = /^\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)$/.exec(tok);
      if (lm) {
        const a = document.createElement("a");
        a.textContent = lm[1];
        a.title = lm[2];
        a.href = "#";
        a.addEventListener("click", ev => {
          ev.preventDefault();
          copyTextSafe(lm[2], `已复制路径：${lm[2].slice(0, 48)}`);
        });
        parent.appendChild(a);
      } else {
        parent.appendChild(document.createTextNode(tok));
      }
    } else if (tok.startsWith("**")) {
      const strong = document.createElement("strong");
      renderInline(strong, tok.slice(2, -2));
      parent.appendChild(strong);
    } else if (tok.startsWith("~~")) {
      const del = document.createElement("del");
      renderInline(del, tok.slice(2, -2));
      parent.appendChild(del);
    } else if (tok.startsWith("*")) {
      const em = document.createElement("em");
      renderInline(em, tok.slice(1, -1));
      parent.appendChild(em);
    }
    last = m.index + tok.length;
  }
  if (last < text.length) {
    parent.appendChild(document.createTextNode(text.slice(last)));
  }
}

function createCodeBlock(lang, codeText) {
  const wrap = document.createElement("div");
  wrap.className = "code-block";

  const head = document.createElement("div");
  head.className = "code-head";
  const langSpan = document.createElement("span");
  langSpan.textContent = lang || "code";
  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "copy-btn";
  copyBtn.textContent = "复制代码";
  copyBtn.addEventListener("click", () => copyTextSafe(codeText, "已复制代码"));
  head.appendChild(langSpan);
  head.appendChild(copyBtn);

  const pre = document.createElement("pre");
  const code = document.createElement("code");
  code.textContent = codeText;
  pre.appendChild(code);

  wrap.appendChild(head);
  wrap.appendChild(pre);
  return wrap;
}

// 块级 Markdown 安全渲染器：精确保留有序列表 start 编号、无序圆点、表格、引用、任务清单与代码块
function renderMarkdown(container, text, streaming = false, depth = 0) {
  if (depth >= 12) {
    container.textContent = text;
    return;
  }
  container.textContent = "";
  const lines = (text || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  const n = lines.length;

  while (i < n) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i++;
      continue;
    }

    // 1. 围栏代码块
    const fence = /^(`{3,}|~{3,})\s*([^\s`~]*)/.exec(line.trimStart());
    if (fence) {
      const marker = fence[1][0];
      const mlen = fence[1].length;
      const lang = fence[2] || "";
      const codeLines = [];
      i++;
      const endRe = new RegExp(`^\\s*\\${marker}{${mlen},}\\s*$`);
      while (i < n && !endRe.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < n) i++;
      container.appendChild(createCodeBlock(lang, codeLines.join("\n")));
      continue;
    }

    if (/^(?:    |\t)/.test(line) && !/^\s*(?:[-+*•]|\d+[.)])\s+/.test(line)) {
      const code = [];
      while (i < n && /^(?:    |\t)/.test(lines[i])) code.push(lines[i++].replace(/^(?:    |\t)/, ""));
      container.appendChild(createCodeBlock("", code.join("\n")));
      continue;
    }

    // 2. 分割线
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      container.appendChild(document.createElement("hr"));
      i++;
      continue;
    }

    // 3. 标题 H1-H6
    const hm = /^(#{1,6})\s+(.+)$/.exec(trimmed);
    if (hm) {
      const h = document.createElement(`h${hm[1].length}`);
      renderInline(h, hm[2]);
      container.appendChild(h);
      i++;
      continue;
    }

    // 4. 表格
    if (line.includes("|") && i + 1 < n && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      const sepCells = splitTableRow(lines[i + 1]);
      const aligns = sepCells.map(c => {
        if (c.startsWith(":") && c.endsWith(":")) return "center";
        if (c.endsWith(":")) return "right";
        return "left";
      });
      i += 2;
      const rows = [];
      while (i < n && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      const table = document.createElement("table");
      const thead = document.createElement("thead");
      const htr = document.createElement("tr");
      headers.forEach((cell, idx) => {
        const th = document.createElement("th");
        if (aligns[idx]) th.style.textAlign = aligns[idx];
        renderInline(th, cell);
        htr.appendChild(th);
      });
      thead.appendChild(htr);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      for (const r of rows) {
        const tr = document.createElement("tr");
        const cols = Math.max(headers.length, r.length);
        for (let c = 0; c < cols; c++) {
          const td = document.createElement("td");
          if (aligns[c]) td.style.textAlign = aligns[c];
          renderInline(td, r[c] || "");
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      container.appendChild(wrap);
      continue;
    }

    // 5. 引用块
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < n && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      const bq = document.createElement("blockquote");
      renderMarkdown(bq, qLines.join("\n"), false, depth + 1);
      container.appendChild(bq);
      continue;
    }

    // 以缩进划分子列表和围栏，保留编号、复选状态及有序/无序混排。
    const listItem = /^(\s*)([-*+•]|\d+[.)])\s+(.*)$/;
    const first = listItem.exec(line);
    if (first) {
      const ordered = /^\d/.test(first[2]);
      const base = first[1].length;
      const list = document.createElement(ordered ? "ol" : "ul");
      while (i < n) {
        const item = listItem.exec(lines[i]);
        if (!item || item[1].length !== base || /^\d/.test(item[2]) !== ordered) break;
        const li = document.createElement("li");
        if (ordered) li.value = parseInt(item[2], 10);
        const task = /^\[([ xX])\]\s+(.*)$/.exec(item[3]);
        if (task) {
          li.className = "task-item";
          const box = document.createElement("span");
          const done = task[1].toLowerCase() === "x";
          box.className = "task-box" + (done ? " checked" : "");
          box.textContent = done ? "✓" : "";
          li.appendChild(box);
        }
        const body = document.createElement("div");
        const nested = [task ? task[2] : item[3]];
        const indent = base + item[2].length + 1;
        i++;
        while (i < n && (!lines[i].trim() || lines[i].search(/\S/) > base)) {
          const spaces = lines[i].length - lines[i].trimStart().length;
          nested.push(lines[i].slice(Math.min(indent, spaces)));
          i++;
        }
        if (nested.length === 1 && !/^(\x60{3,}|~{3,})/.test(nested[0])) renderInline(body, nested[0]);
        else renderMarkdown(body, nested.join("\n"), false, depth + 1);
        li.appendChild(body);
        list.appendChild(li);
      }
      container.appendChild(list);
      continue;
    }

    // 8. 普通段落
    const pLines = [];
    while (
      i < n &&
      lines[i].trim() &&
      !/^(?:    |\t)/.test(lines[i]) &&
      !/^(`{3,}|~{3,})/.test(lines[i].trimStart()) &&
      !/^(#{1,6})\s+/.test(lines[i].trim()) &&
      !/^(?:-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*[-*+•]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < n && isTableSeparator(lines[i + 1]))
    ) {
      pLines.push(lines[i]);
      i++;
    }
    const p = document.createElement("p");
    pLines.forEach((pl, idx) => {
      if (idx > 0) p.appendChild(document.createElement("br"));
      renderInline(p, pl);
    });
    container.appendChild(p);
  }

  if (streaming) {
    const cur = document.createElement("span");
    cur.className = "cursor";
    const lastChild = container.lastElementChild;
    if (lastChild && (lastChild.tagName === "P" || lastChild.tagName === "LI")) {
      lastChild.appendChild(cur);
    } else {
      container.appendChild(cur);
    }
  }
}

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function syncSessionSelect(state) {
  const selected = state.selected_session_id || "";
  const sessions = state.sessions || [];
  const sig = selected + "|" + (state.active_session?.id || "") + "|" + sessions.map(s => `${s.id}:${s.title}:${s.project}`).join(";");
  if (sessionSelect.dataset.sig === sig) return;
  sessionSelect.dataset.sig = sig;
  sessionSelect.textContent = "";

  const autoOpt = document.createElement("option");
  autoOpt.value = "";
  autoOpt.textContent = !selected && state.active_session
    ? `自动跟随 · ${state.active_session.title || state.active_session.project}`
    : "自动跟随最新会话";
  sessionSelect.appendChild(autoOpt);

  for (const s of sessions) {
    const opt = document.createElement("option");
    opt.value = s.id;
    const name = s.project && s.title !== s.project ? `${s.project} / ${s.title}` : s.title;
    opt.textContent = name + " · " + s.id.slice(0, 8);
    sessionSelect.appendChild(opt);
  }
  if (selected && !sessions.some(session => session.id === selected)) {
    const missing = document.createElement("option");
    missing.value = selected;
    missing.textContent = "所选会话不可用";
    missing.disabled = true;
    sessionSelect.appendChild(missing);
  }
  sessionSelect.value = selected;
}

function renderPlanCard(m, { docked = false } = {}) {
  const card = document.createElement("section");
  card.className = docked ? "plan-card is-docked" : "plan-card";

  const orig = m.structured || {};
  const tr = m.structured_tr || {};
  const origItems = Array.isArray(orig.items) ? orig.items : [];
  const trItems = Array.isArray(tr.items) ? tr.items : [];
  const count = Math.max(origItems.length, trItems.length);
  const doneCount = origItems.filter(it => it && it.status === "completed").length;

  if (docked) {
    const head = document.createElement("div");
    head.className = "plan-dock-head";

    const titleWrap = document.createElement("div");
    titleWrap.className = "plan-dock-title";
    const activeItem = trItems.find((it, idx) => (origItems[idx]?.status || it?.status) === "in_progress")
      || origItems.find(it => it?.status === "in_progress");
    const badge = document.createElement("span");
    badge.className = "plan-progress-pill";
    badge.textContent = `${doneCount}/${count}`;
    titleWrap.appendChild(badge);
    const label = document.createElement("span");
    label.className = "plan-dock-summary";
    label.textContent = planDockCollapsed && activeItem?.content
      ? activeItem.content
      : (doneCount === count && count > 0 ? "当前任务队列已全部完成" : "当前任务队列");
    titleWrap.appendChild(label);

    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "plan-dock-toggle";
    toggleBtn.textContent = planDockCollapsed ? "展开" : "收起";
    toggleBtn.addEventListener("click", () => {
      planDockCollapsed = !planDockCollapsed;
      lastRenderKey = "";
      if (currentState) render(currentState);
    });

    head.appendChild(titleWrap);
    head.appendChild(toggleBtn);
    card.appendChild(head);
    if (planDockCollapsed) {
      return card;
    }
  }

  const introText = tr.intro || orig.intro || "";
  if (introText) {
    const introEl = document.createElement("div");
    introEl.className = "plan-intro";
    renderInline(introEl, introText);
    card.appendChild(introEl);
  }

  if (count > 0) {
    const list = document.createElement("ul");
    list.className = "plan-list";
    for (let i = 0; i < count; i++) {
      const oIt = origItems[i] || {};
      const tIt = trItems[i] || {};
      const status = oIt.status || tIt.status || "pending";
      const text = tIt.content || oIt.content || "";

      const row = document.createElement("li");
      row.className = `plan-item is-${status}`;

      const icon = document.createElement("span");
      icon.className = `plan-icon is-${status}`;
      icon.setAttribute("aria-hidden", "true");
      if (status === "completed") {
        icon.textContent = "✓";
      } else if (status === "failed") {
        icon.textContent = "!";
      } else if (status === "skipped") {
        icon.textContent = "–";
      }

      const txt = document.createElement("span");
      txt.className = "plan-text";
      renderInline(txt, text);

      row.appendChild(icon);
      row.appendChild(txt);
      list.appendChild(row);
    }
    card.appendChild(list);
  }

  if (m.status === "error") {
    const errEl = document.createElement("div");
    errEl.className = "err-note";
    errEl.textContent = `翻译失败：${m.error || "服务暂不可用"}`;
    card.appendChild(errEl);
  } else if (m.status === "streaming" || m.status === "pending") {
    const cur = document.createElement("span");
    cur.className = "cursor";
    card.appendChild(cur);
  }

  if (showSource && m.source) {
    const srcBox = document.createElement("div");
    srcBox.className = "source-box";
    const srcBody = document.createElement("div");
    srcBody.className = "md";
    renderMarkdown(srcBody, m.source, false);
    srcBox.appendChild(srcBody);
    card.appendChild(srcBox);
  }

  return card;
}

function renderSubagentCard(m) {
  const card = document.createElement("article");
  card.className = "subagent-card";

  const orig = m.structured || {};
  const tr = m.structured_tr || {};
  const done = Boolean(orig.done || tr.done || m.tool_result);
  const kindLabel = orig.kind_label || "子代理";
  const badgeTxt = orig.badge || "";
  const descTxt = tr.desc || m.translation || orig.desc || m.source || "";

  const details = document.createElement("details");
  details.className = "fold";
  details.open = expandedFolds.has(m.id);
  details.addEventListener("toggle", () => {
    if (details.open) expandedFolds.add(m.id);
    else expandedFolds.delete(m.id);
  });

  const summary = document.createElement("summary");
  const titleBox = document.createElement("span");
  titleBox.className = "subagent-head";

  const dot = document.createElement("span");
  dot.className = `subagent-dot${done ? " is-done" : " is-running"}`;
  dot.setAttribute("aria-hidden", "true");
  titleBox.appendChild(dot);

  const pill = document.createElement("span");
  pill.className = "subagent-pill";
  pill.textContent = badgeTxt ? `${kindLabel} · ${badgeTxt}` : kindLabel;
  titleBox.appendChild(pill);

  const desc = document.createElement("span");
  desc.className = "subagent-desc";
  desc.textContent = descTxt;
  titleBox.appendChild(desc);

  const meta = document.createElement("span");
  meta.className = "turn-meta";
  meta.textContent = m.tool_is_error ? "执行失败" : done ? "已完成" : "运行中";

  summary.appendChild(titleBox);
  summary.appendChild(meta);
  details.appendChild(summary);

  const body = document.createElement("div");
  body.className = "fold-body";
  appendMessageBody(body, m);
  details.appendChild(body);
  card.appendChild(details);
  return card;
}

function renderThumbStrip(thumbs) {
  const strip = document.createElement("div");
  strip.className = "thumb-strip";
  for (const uri of thumbs) {
    if (!isImagePreview(uri)) continue;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "thumb-item";
    btn.title = "点击放大预览";
    const img = document.createElement("img");
    img.src = uri;
    img.alt = "会话加载图片缩略图";
    btn.appendChild(img);
    btn.addEventListener("click", () => openLightbox(uri));
    strip.appendChild(btn);
  }
  return strip;
}

function renderWrapUpCard(m) {
  const card = document.createElement("section");
  card.className = "wrapup-card";

  const data = m.structured_tr || m.structured || {};
  const orig = m.structured || {};

  if (data.recap || orig.recap) {
    const recapEl = document.createElement("div");
    recapEl.className = "wrapup-recap";
    renderInline(recapEl, data.recap || orig.recap);
    card.appendChild(recapEl);
  }
  if (data.ask || orig.ask) {
    const askEl = document.createElement("div");
    askEl.className = "wrapup-ask";
    renderInline(askEl, data.ask || orig.ask);
    card.appendChild(askEl);
  }

  const actions = (orig.actions || data.actions || []).map((action, index) => {
    const tr = data.actions?.[index];
    return { ...action, label: tr?.label || action.label, desc: tr?.desc || action.desc };
  });
  if (actions.length) {
    const list = document.createElement("div");
    list.className = "wrapup-actions";
    for (const act of actions) {
      const row = document.createElement("div");
      row.className = "wrapup-item";

      const badge = document.createElement("span");
      badge.className = "wrapup-badge";
      badge.textContent = act.letter || "•";

      const content = document.createElement("div");
      content.className = "wrapup-content";

      const trow = document.createElement("div");
      trow.className = "wrapup-title-row";
      const lbl = document.createElement("span");
      lbl.className = "wrapup-label";
      lbl.textContent = act.label || "";
      trow.appendChild(lbl);
      if (act.recommended) {
        const pill = document.createElement("span");
        pill.className = "rec-pill";
        pill.textContent = "推荐";
        trow.appendChild(pill);
      }
      content.appendChild(trow);

      if (act.desc) {
        const desc = document.createElement("div");
        desc.className = "wrapup-desc";
        renderInline(desc, act.desc);
        content.appendChild(desc);
      }

      row.appendChild(badge);
      row.appendChild(content);
      list.appendChild(row);
    }
    card.appendChild(list);
  }

  if (m.status === "streaming" || m.status === "pending") {
    const cur = document.createElement("span");
    cur.className = "cursor";
    card.appendChild(cur);
  }
  if (m.status === "error") {
    const note = document.createElement("div");
    note.className = "err-note";
    note.textContent = m.error || "部分翻译失败，已保留原文";
    card.appendChild(note);
  }
  return card;
}

function appendMessageBody(target, m) {
  if (m.status === "pending") {
    const waitEl = document.createElement("div");
    waitEl.className = "md";
    waitEl.textContent = "正在排队翻译";
    const cur = document.createElement("span");
    cur.className = "cursor";
    waitEl.appendChild(cur);
    target.appendChild(waitEl);
  } else if (m.translation) {
    const trEl = document.createElement("div");
    trEl.className = "md";
    renderMarkdown(trEl, m.translation, m.status === "streaming");
    target.appendChild(trEl);
  }

  if (m.status === "error") {
    const errEl = document.createElement("div");
    errEl.className = "err-note";
    errEl.textContent = m.translation
      ? `部分翻译失败：${m.error || "服务暂不可用"}`
      : `翻译失败：${m.error || "服务暂不可用"}`;
    target.appendChild(errEl);
  }

  const shouldShowSource = showSource || m.status === "error" || m.status === "skipped" || !m.translation;
  if (shouldShowSource && m.source && m.source !== m.translation) {
    const srcBox = document.createElement("div");
    srcBox.className = "source-box";
    const srcBody = document.createElement("div");
    srcBody.className = "md";
    renderMarkdown(srcBody, m.source, false);
    srcBox.appendChild(srcBody);
    target.appendChild(srcBox);
  }

  if (Array.isArray(m.tool_thumbs) && m.tool_thumbs.length) {
    target.appendChild(renderThumbStrip(m.tool_thumbs));
  }

  if (m.tool_result) {
    const resBox = document.createElement("div");
    resBox.className = `tool-result${m.tool_is_error ? " is-error" : ""}`;
    const label = document.createElement("div");
    label.textContent = m.tool_is_error ? "执行报错输出" : "执行结果预览";
    const pre = document.createElement("pre");
    pre.textContent = m.tool_result;
    resBox.appendChild(label);
    resBox.appendChild(pre);
    target.appendChild(resBox);
  }
}

function render(state) {
  if (state.unchanged || (state.revision && state.revision < currentState?.revision)) return;
  if (state.patch) {
    if (state.base !== currentState?.revision || state.anchor !== pageAnchor) {
      forceRefresh = true;
      return;
    }
    const changes = new Map(state.patch.map(row => [row.id, row]));
    state.messages = currentState.messages.map(row => changes.get(row.id) || row);
    delete state.patch;
  }
  if (state.instance && backendInstance && state.instance !== backendInstance) {
    forceRefresh = true;
    schedulePoll(0);
    return;
  }
  const switched = currentState?.active_session?.id !== state.active_session?.id;
  if (!switched && state.anchor && pageAnchor && state.anchor !== pageAnchor) pageAnchor = state.anchor;
  if (!switched && !pendingPosition && pageAnchor && !state.anchor) {
    pageAnchor = "";
    newerPages = [];
    autoStick = true;
  }
  if (switched) {
    const oldId = currentState?.active_session?.id;
    if (oldId && !currentState.loading && !currentState.confirming && !pendingPosition) {
      const top = feed.getBoundingClientRect().top;
      const first = Array.from(feed.children).find(n => n.dataset.mid && n.getBoundingClientRect().bottom > top);
      readingPositions.delete(oldId);
      readingPositions.set(oldId, {
        pageAnchor, newerPages, autoStick, top: feed.scrollTop,
        firstId: first?.dataset.mid, offset: first ? first.getBoundingClientRect().top - top : 0,
      });
      if (readingPositions.size > 8) readingPositions.delete(readingPositions.keys().next().value);
    }
    if (state.active_session) {
      pendingPosition = readingPositions.get(state.active_session.id);
    }
    else if (!state.loading) pendingPosition = null;
    pageAnchor = "";
    newerPages = [];
    waitingForHistory = null;
    rowCache.clear();
    historyPending = false;
    autoStick = true;
    closeLightbox();
    expandedFolds.clear();
  }
  if (!state.show_tools) {
    state.messages = (state.messages || []).filter(m => !toolKinds.has(m.kind));
    if (currentState?.show_tools) closeLightbox();
  }
  currentState = state;
  syncSessionSelect(state);

  toggleSourceBtn.classList.toggle("active", showSource);
  toggleThinkingBtn.classList.toggle("active", Boolean(state.show_thinking));
  toggleToolsBtn.classList.toggle("active", Boolean(state.show_tools));
  toggleToolsBtn.setAttribute("aria-pressed", String(Boolean(state.show_tools)));
  toggleThinkingBtn.setAttribute("aria-pressed", String(Boolean(state.show_thinking)));
  togglePauseBtn.classList.toggle("active", Boolean(state.paused));
  const cloud = state.engine !== "local";
  togglePauseBtn.textContent = state.paused ? (cloud ? "授权翻译" : "继续") : "暂停";
  togglePauseBtn.disabled = changingScope || (cloud && state.paused &&
    (!state.active_session || state.confirming || state.needs_api_key || Boolean(state.error)));
  const notice = document.getElementById("cloudNotice");
  notice.hidden = !cloud || !state.paused || !state.cloud_host;
  if (!notice.hidden) {
    const parts = ["正文", state.show_summary && "总结及提问", state.show_thinking && "思考", state.show_tools && "工具说明、任务及选项",
      state.translate_user && "你的提问", state.translate_images && "图片识别文字"].filter(Boolean);
    const session = state.active_session;
    notice.textContent = `接收方 ${state.cloud_host} · ${session?.title || session?.project || "等待选择"} · ${session?.id?.slice(0, 8) || ""}。授权后会发送已加载历史、后续翻页和新增内容中的${parts.join("、")}。切换会话需重新授权。`;
  }
  engineBadge.textContent = state.engine_label || "";

  const failedCount = state.failed_total ?? (state.messages || []).filter(m => m.status === "error").length;
  retryBtn.classList.toggle("hidden", failedCount === 0);
  retryBtn.textContent = `重试全部失败 (${failedCount})`;

  statusDot.className = "status-dot";
  if (state.setup_required) {
    togglePauseBtn.disabled = true;
    statusText.textContent = "等待选择翻译服务";
  } else if (state.needs_api_key) {
    statusDot.classList.add("err");
    statusText.textContent = "请在插件设置中填写 API 密钥（或切回 local）";
  } else if (state.error) {
    statusDot.classList.add("err");
    statusText.textContent = state.selected_session_id && !state.active_session && !state.loading
      ? "会话不可用，翻译已停止"
      : state.error;
  } else if (state.confirming) {
    statusDot.classList.add("busy");
    statusText.textContent = "正在核对会话快照…";
  } else if (state.loading) {
    statusDot.classList.add("busy");
    statusText.textContent = "正在同步会话内容…";
  } else if (state.paused) {
    statusText.textContent = "已暂停翻译";
  } else if (state.has_active_jobs) {
    statusDot.classList.add("busy");
    statusText.textContent = "实时流式翻译中…";
  } else if (failedCount) {
    statusDot.classList.add("err");
    statusText.textContent = `已加载记录中有 ${failedCount} 项失败`;
  } else if (state.active_session) {
    statusDot.classList.add("ok");
    statusText.textContent = `常驻实时监听 · ${state.active_session.project || state.active_session.title}`;
  } else {
    statusText.textContent = "等待活跃会话…";
  }

  const renderKey = JSON.stringify({
    showSource,
    planDockCollapsed,
    loading: Boolean(state.loading),
    error: state.error,
    session: state.active_session?.id,
    show_tools: Boolean(state.show_tools),
    needs_api_key: state.needs_api_key,
    before: state.before,
    anchor: state.anchor,
    historyLoading: state.history_loading,
    revision: state.revision,
  });
  if (renderKey === lastRenderKey) return;
  lastRenderKey = renderKey;

  const prevScrollTop = feed.scrollTop;
  const top = feed.getBoundingClientRect().top;
  const anchor = !autoStick && Array.from(feed.children).find(el =>
    el.dataset.mid && el.getBoundingClientRect().bottom > top);
  const prevTop = anchor && anchor.getBoundingClientRect().top;
  const nextRows = new Map();
  const nodes = [];
  if (planDock) {
    planDock.textContent = "";
    planDock.classList.add("hidden");
  }

  if (state.setup_required) {
    togglePauseBtn.disabled = true;
    statusText.textContent = "等待选择翻译服务";
  } else if (state.needs_api_key) {
    const banner = document.createElement("div");
    banner.className = "banner";
    banner.textContent = `当前翻译协议为 ${state.engine}，但尚未填写 API 密钥。请在插件设置中填写对应协议的接口地址、模型和密钥，或切回 local 离线模式。`;
    nodes.push(banner);
  }

  if (state.before > 0 || state.more) {
    const older = document.createElement("button");
    older.type = "button";
    older.className = "link-btn history-btn";
    older.textContent = state.history_loading ? "正在载入…" : "加载更早的消息";
    older.disabled = Boolean(state.history_loading);
    older.addEventListener("click", loadEarlier);
    nodes.push(older);
  }
  const msgs = state.messages || [];
  if (!msgs.length && !state.before) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = state.error || (state.loading
      ? "正在同步当前会话内容，请稍候…"
      : "尚未检测到 Work / Code 会话内容。\n发送消息后，正文、选项卡片、任务队列与图片文字会实时以 Claude 同款排版呈现在这里。");
    nodes.push(empty);
  }

  // 提取最新一条任务队列卡片，始终固定吸附在浮窗最底部（置尾）
  let latestPlan = state.show_tools ? state.current_plan : null;
  for (let i = msgs.length - 1; !latestPlan && i >= 0; i--) {
    if (msgs[i].kind === "plan") {
      latestPlan = msgs[i];
      break;
    }
  }
  if (latestPlan && planDock) {
    planDock.appendChild(renderPlanCard(latestPlan, { docked: true }));
    planDock.classList.remove("hidden");
  }

  for (const m of msgs) {
    if (m.kind === "plan") continue;
    const key = JSON.stringify([showSource, m]);
    const cached = rowCache.get(m.id);
    const node = cached?.key === key ? cached.node : renderMessage(m);
    node.dataset.mid = m.id;
    nextRows.set(m.id, { key, node });
    nodes.push(node);
  }
  if (pageAnchor && newerPages.length) {
    const newer = document.createElement("button");
    newer.className = "link-btn history-btn";
    newer.textContent = "查看较新的消息";
    newer.onclick = () => changePage(newerPages.pop());
    nodes.push(newer);
  }
  rowCache = nextRows;

  // 只替换变化的行，保留已展开卡片、文本选择及阅读位置。
  const retained = new Set(nodes);
  let cursor = feed.firstChild;
  for (const node of nodes) {
    if (cursor === node) {
      cursor = cursor.nextSibling;
    } else if (cursor && !retained.has(cursor)) {
      const old = cursor;
      cursor = cursor.nextSibling;
      old.replaceWith(node);
    } else {
      feed.insertBefore(node, cursor);
    }
  }
  while (cursor) {
    const old = cursor;
    cursor = cursor.nextSibling;
    old.remove();
  }

  if (pendingPosition && state.active_session && !state.loading && !state.confirming) {
    const saved = pendingPosition;
    pendingPosition = null;
    if (saved.pageAnchor && !saved.requested) {
      pageAnchor = saved.pageAnchor;
      newerPages = [...saved.newerPages];
      if (state.anchor !== pageAnchor) {
        pendingPosition = { ...saved, requested: true };
        forceRefresh = true;
        lastRenderKey = "";
        schedulePoll(0);
        return;
      }
    }
    if (saved.pageAnchor && !state.anchor) {
      pageAnchor = "";
      newerPages = [];
      statusText.textContent = "原阅读位置已失效，已返回最近可用页面";
    }
    autoStick = saved.autoStick;
    const first = rowCache.get(saved.firstId)?.node;
    if (autoStick) feed.scrollTop = feed.scrollHeight;
    else if (first) feed.scrollTop += first.getBoundingClientRect().top - top - saved.offset;
    else feed.scrollTop = saved.top;
  } else if (autoStick) {
    feed.scrollTop = feed.scrollHeight;
  } else {
    const nextAnchor = anchor && rowCache.get(anchor.dataset.mid)?.node;
    feed.scrollTop = prevScrollTop + (nextAnchor ? nextAnchor.getBoundingClientRect().top - prevTop : 0);
  }
  jumpBottomBtn.classList.toggle("hidden", !pageAnchor && (autoStick || !msgs.length));
  if (waitingForHistory && !state.history_loading && state.before !== waitingForHistory.before) {
    const next = waitingForHistory.id;
    waitingForHistory = null;
    if (next && state.more) changePage(next, true);
  }
}

function renderMessage(m) {
  if (m.kind === "subagent") {
    return renderSubagentCard(m);
  }

  if (m.kind === "wrap_up") {
    return renderWrapUpCard(m);
  }

  if (m.kind === "image") {
    const card = document.createElement("article");
    card.className = "image-card";
    const head = document.createElement("div");
    head.className = "turn-head";
    const lbl = document.createElement("span");
    lbl.className = "role-label";
    lbl.textContent = "图片内文字翻译";
    const tm = document.createElement("span");
    tm.textContent = formatTime(m.timestamp);
    head.appendChild(lbl);
    head.appendChild(tm);
    card.appendChild(head);
    if (isImagePreview(m.image_thumb)) {
      const img = document.createElement("img");
      img.className = "image-thumb";
      img.src = m.image_thumb;
      img.alt = "会话图片预览";
      card.appendChild(img);
    }
    appendMessageBody(card, m);
    return card;
  }

  if (m.kind === "thinking" || m.kind === "tool") {
    const card = document.createElement("article");
    card.className = `collapsible ${m.kind}`;
    const details = document.createElement("details");
    details.className = "fold";
    const autoOpen = m.title === "提问与选项" || m.title === "执行计划方案";
    details.open = expandedFolds.has(m.id) || (autoOpen && !expandedFolds.has(`closed:${m.id}`));
    details.addEventListener("toggle", () => {
      if (details.open) {
        expandedFolds.add(m.id);
        expandedFolds.delete(`closed:${m.id}`);
      } else {
        expandedFolds.delete(m.id);
        expandedFolds.add(`closed:${m.id}`);
      }
    });

    const summary = document.createElement("summary");
    const titleBox = document.createElement("span");
    titleBox.className = "fold-title";
    const arrow = document.createElement("span");
    arrow.className = "fold-arrow";
    arrow.textContent = "▶";
    const label = document.createElement("span");
    label.textContent = m.kind === "thinking"
      ? (m.status === "streaming" ? "思考过程（翻译中…）" : "思考过程")
      : (m.title || "工具调用");
    titleBox.appendChild(arrow);
    titleBox.appendChild(label);

    const meta = document.createElement("span");
    meta.className = "turn-meta";
    meta.textContent = formatTime(m.timestamp);

    summary.appendChild(titleBox);
    summary.appendChild(meta);
    details.appendChild(summary);

    const body = document.createElement("div");
    body.className = "fold-body";
    appendMessageBody(body, m);
    details.appendChild(body);
    card.appendChild(details);
    return card;
  }

  const article = document.createElement("article");
  article.className = m.role === "user" ? "turn-user" : "turn-assistant";

  const head = document.createElement("div");
  head.className = "turn-head";

  const role = document.createElement("span");
  role.className = "role-label";
  role.textContent = m.role === "user" ? "你" : "Claude";

  const meta = document.createElement("div");
  meta.className = "turn-meta";

  const timeEl = document.createElement("span");
  timeEl.textContent = formatTime(m.timestamp);
  meta.appendChild(timeEl);

  const translated = m.status === "done" && m.translation && m.translation !== m.source;
  const copyText = translated ? m.translation : m.source || "";
  if (copyText) {
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "copy-btn";
    copyBtn.textContent = translated ? "复制译文" : "复制原文";
    copyBtn.addEventListener("click", () => copyTextSafe(copyText, translated ? "已复制译文" : "已复制原文"));
    meta.appendChild(copyBtn);
  }

  head.appendChild(role);
  head.appendChild(meta);
  article.appendChild(head);
  appendMessageBody(article, m);
  return article;
}

function changePage(anchor, older = false) {
  if (older) newerPages.push(pageAnchor);
  pageAnchor = anchor || "";
  selectionVersion++;
  forceRefresh = true;
  autoStick = true;
  schedulePoll(0);
}

async function loadEarlier() {
  if (currentState?.more && currentState.messages.length) {
    changePage(currentState.messages[0].id, true);
    return;
  }
  if (historyPending || currentState?.history_loading || !currentState?.before) return;
  const version = selectionVersion;
  historyPending = true;
  autoStick = false;
  try {
    waitingForHistory = { before: currentState.before, id: currentState.messages[0]?.id };
    const state = await callTool("translator_get_state", {
      anchor: pageAnchor, before: currentState.before, history_session: currentState.active_session.id,
    });
    if (version === selectionVersion) render(state);
  } catch (err) {
    if (version === selectionVersion) {
      waitingForHistory = null;
      statusText.textContent = err.message || "加载历史失败";
    }
  } finally {
    historyPending = false;
    schedulePoll(60);
  }
}

async function callTool(name, args = {}) {
  const res = await rpcRequest("tools/call", { name, arguments: args });
  if (res?.isError) throw new Error(res.content?.[0]?.text || "tool error");
  return JSON.parse(res?.content?.[0]?.text || "{}");
}

function schedulePoll(ms) {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(pollOnce, ms);
}

async function pollOnce() {
  if (!isVisible || !restored || reconnecting) return;
  try {
    const version = selectionVersion;
    const state = await callTool("translator_get_state", {
      anchor: pageAnchor, revision: forceRefresh ? undefined : currentState?.revision,
    });
    if (version !== selectionVersion || reconnecting) return;
    if (state.instance && state.instance !== backendInstance) {
      reconnecting = true;
      try {
        ++selectionVersion;
        if (!settings.hidden) closeSettings();
        await restoreService(savedService, currentState);
        currentState = null;
        lastRenderKey = "";
        forceRefresh = true;
        schedulePoll(0);
      } finally {
        reconnecting = false;
      }
      return;
    }
    forceRefresh = false;
    render(state);
    schedulePoll(currentState?.has_active_jobs || currentState?.loading || currentState?.history_loading ? 100 : 200);
  } catch (err) {
    statusDot.className = "status-dot err";
    statusText.textContent = err.message || "插件服务未响应";
    schedulePoll(1800);
  }
}

// 浮窗右边缘 / 底边缘 / 右下角自由拖拽缩放（不设插件侧上限，交由工作台实时生效）
function setupResizeHandle() {
  const handles = [
    [resizeRight, true, false],
    [resizeBottom, false, true],
    [resizeCorner, true, true],
  ];
  for (const [el, allowW, allowH] of handles) {
    let dragging = false;
    let startX = 0;
    let startY = 0;
    let origW = floatWidth;
    let origH = floatHeight;
    let lastSent = 0;

    el.addEventListener("pointerdown", ev => {
      dragging = true;
      startX = ev.screenX;
      startY = ev.screenY;
      origW = window.innerWidth || floatWidth;
      origH = window.innerHeight || floatHeight;
      el.setPointerCapture?.(ev.pointerId);
      ev.preventDefault();
    });

    el.addEventListener("pointermove", ev => {
      if (!dragging) return;
      const now = performance.now();
      if (now - lastSent < 28) return;
      lastSent = now;
      const req = {};
      if (allowW) req.width = Math.max(220, Math.round(origW + (ev.screenX - startX)));
      if (allowH) req.height = Math.max(100, Math.round(origH + (ev.screenY - startY)));
      rpcRequest("ui/resize", req)
        .then(res => {
          if (Number.isFinite(res?.width)) floatWidth = res.width;
          if (Number.isFinite(res?.height)) floatHeight = res.height;
        })
        .catch(() => {});
    });

    const endDrag = () => {
      if (!dragging) return;
      dragging = false;
      persistUiState();
    };
    el.addEventListener("pointerup", endDrag);
    el.addEventListener("pointercancel", endDrag);
  }
}

feed.addEventListener("scroll", () => {
  const gap = feed.scrollHeight - feed.scrollTop - feed.clientHeight;
  autoStick = gap < 42;
  jumpBottomBtn.classList.toggle("hidden", autoStick && !pageAnchor);
});

jumpBottomBtn.addEventListener("click", () => {
  if (pageAnchor) {
    newerPages = [];
    changePage("");
    return;
  }
  autoStick = true;
  feed.scrollTop = feed.scrollHeight;
  jumpBottomBtn.classList.add("hidden");
});

sessionSelect.addEventListener("change", async () => {
  const version = ++selectionVersion;
  clearTimeout(pollTimer);
  closeLightbox();
  statusText.textContent = "正在切换会话…";
  try {
    togglePauseBtn.disabled = true;
    const state = await callTool("translator_select_session", { session_id: sessionSelect.value });
    if (version === selectionVersion) render(state);
  } catch (err) {
    if (version === selectionVersion) {
      statusDot.className = "status-dot err";
      statusText.textContent = err.message || "切换会话失败";
      forceRefresh = true;
      sessionSelect.dataset.sig = "";
      if (currentState) {
        syncSessionSelect(currentState);
        togglePauseBtn.disabled = currentState.engine !== "local";
      } else sessionSelect.value = "";
    }
  } finally {
    if (version === selectionVersion) schedulePoll(40);
  }
});

if (lightbox) {
  lightbox.addEventListener("click", closeLightbox);
}
window.addEventListener("keydown", ev => {
  if (ev.key === "Escape") closeLightbox();
});

toggleSourceBtn.addEventListener("click", () => {
  showSource = !showSource;
  persistUiState();
  if (currentState) render(currentState);
});

async function toggleScope(key) {
  if (changingScope || !currentState) return;
  changingScope = true;
  toggleToolsBtn.disabled = toggleThinkingBtn.disabled = togglePauseBtn.disabled = true;
  try {
    const state = await callTool("translator_set_options", { [key]: !currentState[key], anchor: pageAnchor });
    changingScope = false;
    render(state);
  } catch (err) {
    statusText.textContent = err.message || "操作失败，请重试";
    forceRefresh = true;
  } finally {
    changingScope = false;
    toggleToolsBtn.disabled = toggleThinkingBtn.disabled = false;
    if (currentState) render(currentState);
  }
}

toggleThinkingBtn.addEventListener("click", () => toggleScope("show_thinking"));
toggleToolsBtn.addEventListener("click", () => toggleScope("show_tools"));

togglePauseBtn.addEventListener("click", async () => {
  if (!currentState || changingScope) return;
  const next = !currentState.paused;
  try {
    const args = { paused: next, anchor: pageAnchor };
    if (!next && currentState.engine !== "local") {
      const scope = currentState.cloud_scope;
      const sessionId = currentState.active_session?.id;
      const notice = document.getElementById("cloudNotice");
      if (!notice.hidden && (notice.getBoundingClientRect().top < 0 || notice.getBoundingClientRect().bottom > window.innerHeight ||
          notice.scrollHeight > notice.clientHeight + 2)) {
        const result = await rpcRequest("ui/confirm", { title: "确认云端翻译范围", message: notice.textContent,
          confirmLabel: "授权此会话" });
        if (!result?.confirmed) return;
        if (currentState?.cloud_scope !== scope || !currentState.paused || currentState.active_session?.id !== sessionId) return;
      }
      args.cloud_session = sessionId;
      args.cloud_scope = scope;
    }
    const state = await callTool("translator_set_options", args);
    render(state);
  } catch (err) { statusText.textContent = err.message || "操作失败，请重试"; }
});

clearBtn.addEventListener("click", async () => {
  try {
    const state = await callTool("translator_clear_cache", { anchor: pageAnchor });
    render(state);
  } catch (err) { statusText.textContent = err.message || "操作失败，请重试"; }
});

retryBtn.addEventListener("click", async () => {
  try {
    const state = await callTool("translator_set_options", { retry_errors: true, anchor: pageAnchor });
    render(state);
  } catch (err) { statusText.textContent = err.message || "操作失败，请重试"; }
});

const field = id => document.getElementById(id);
const settings = field("settings");
let serviceInfo = null;
let savedService = null;
let selectedEngine = "local";
let serviceBusy = false;
let serviceRun = 0;
let restored = false;
let reconnecting = false;
let backendInstance = "";
let activeProbe = "";
let editedLocal = false;
let failedProbe = "";
let changingScope = false;
let detected = new Map();

function serviceCall(action, args = {}) {
  return callTool("translator_service", { ...args, action });
}

function serviceStatus(message, error = false) {
  field("status").textContent = message;
  field("status").classList.toggle("error", error);
}

function setServiceBusy(busy) {
  serviceBusy = busy;
  const cloud = selectedEngine !== "local";
  const config = serviceInfo?.providers[selectedEngine];
  const ready = cloud ? config?.base && config.model && config.has_key && !config.error
    : field("endpoint").value.trim() && field("model").value.trim();
  for (const id of ["apply", "test"]) field(id).disabled = busy || !ready;
  for (const id of ["refresh", "discover"]) field(id).disabled = busy;
}

function resetResult() {
  field("result").hidden = true;
  const config = serviceInfo.providers[selectedEngine];
  serviceStatus(config?.error || (config ? "试译仅发送示例句" : "试译不读取会话"));
  setServiceBusy(false);
}

function selectProtocol(engine) {
  selectedEngine = engine;
  field("local").hidden = engine !== "local";
  field("cloud").hidden = engine === "local";
  field("smallTab").value = engine;
  settings.querySelectorAll("[data-tab]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.tab === engine));
  });
  const config = serviceInfo.providers[engine];
  if (config) {
    field("base").value = config.base || "待配置";
    field("cloudModel").value = config.model || "待配置";
    field("key").textContent = config.has_key ? "已配置" : "待配置";
    field("key").classList.toggle("ready", config.has_key);
    field("edit").open = !(config.base && config.model && config.has_key);
  }
  resetResult();
}

function showModels(models, preferred = "") {
  field("models").replaceChildren(...models.map(m => new Option(m, m)));
  field("model").value = preferred || models[0] || "";
  resetResult();
}

function chooseLocal(base, model = "") {
  const preset = serviceInfo.presets.find(p => p.base === base);
  field("service").value = preset?.base || "";
  field("endpoint").value = base;
  const models = detected.get(base) || [];
  showModels(models, model || (!models.length && preset?.name === "Hy-MT2" ? "hy-mt2" : ""));
}

function showSettings(info, message = "") {
  serviceInfo = info;
  detected.clear();
  editedLocal = false;
  failedProbe = "";
  field("title").textContent = info.setup_required ? "选择翻译服务" : "翻译设置";
  field("back").textContent = info.setup_required ? "稍后设置" : "‹ 返回译文";
  field("service").replaceChildren(...info.presets.map(p => new Option(p.name, p.base)), new Option("自定义兼容服务", ""));
  const remembered = info.engine !== "local" && savedService?.local;
  chooseLocal(remembered?.base || info.local_base, remembered?.model || info.local_model);
  field("enable").checked = info.translate_images;
  field("enable").disabled = !info.ocr_ready && !info.translate_images;
  field("ocrHint").textContent = (info.ocr_ready
    ? "已检测到 Tesseract 英文语言包。"
    : "需安装 Tesseract 和英文语言包。Ubuntu 实测下载约 8.5 MB，新增约 22 MB，正文翻译无需安装。")
    + "云端授权后会发送识别文字。用户图片还需开启提问翻译。长期使用请修改插件设置。";
  updateOcrTitle();
  selectProtocol(info.engine);
  for (const id of ["ocr", "guide"]) field(id).open = false;
  for (const node of document.querySelectorAll(".toolbar, .reader, .plan-dock")) node.inert = true;
  settings.hidden = false;
  settings.scrollTop = field("config").scrollTop = 0;
  field("back").focus({ preventScroll: true });
  if (message) serviceStatus(message, true);
}

function updateOcrTitle() {
  field("ocrTitle").textContent = "图片文字识别 · " + (field("enable").checked ? "开启" : "关闭")
    + (serviceInfo.ocr_ready ? "" : "（缺少依赖）");
}

function closeSettings() {
  // 返回阅读时丢弃未完成的试译结果，防止覆盖下一次打开的表单。
  serviceRun++;
  cancelProbe();
  field("config").inert = false;
  field("back").disabled = false;
  serviceBusy = false;
  settings.hidden = true;
  for (const node of document.querySelectorAll(".toolbar, .reader, .plan-dock")) node.inert = false;
  engineBadge.focus();
}

function cancelProbe() {
  if (activeProbe) serviceCall("cancel", { ticket: activeProbe }).catch(() => {});
  activeProbe = "";
}

function serviceArgs() {
  if (selectedEngine !== "local") return { engine: selectedEngine };
  return { engine: "local", base: field("endpoint").value.trim(), model: field("model").value.trim() };
}

async function runServiceAction(action) {
  if (serviceBusy) return;
  const run = ++serviceRun;
  const args = serviceArgs();
  const panel = field("config");
  if (action === "apply" && failedProbe === JSON.stringify(args)) {
    failedProbe = "";
    serviceStatus("刚才试译失败。请核对设置或再次点击确认仍要使用。", true);
    return;
  }
  field("result").hidden = true;
  panel.inert = true;
  field("back").disabled = action === "apply";
  setServiceBusy(true);
  serviceStatus(action === "test" ? "正在试译…" : action === "apply" ? "正在应用…" : "正在检测…");
  try {
    if (action === "apply") {
      const state = await serviceCall("apply", { ...args, anchor: pageAnchor, images: String(field("enable").checked) });
      if (run !== serviceRun) return;
      if (state.instance && state.instance !== serviceInfo.instance) throw new Error("服务已重启，请重新选择");
      // 只记住选择和本地地址、模型。原生云端配置和授权状态不能进入 UI 存储。
      const local = args.engine === "local" ? { base: args.base, model: args.model } : savedService?.local;
      savedService = { native: serviceInfo.native, engine: args.engine, local };
      forceRefresh = true;
      render(state);
      serviceInfo.translate_images = field("enable").checked;
      if (!await persistUiState(true)) {
        serviceStatus("服务已应用，但未能确认保存。请按仅本次生效处理，或重试保存。", true);
        return;
      }
      closeSettings();
      return;
    }
    const params = action === "test" ? args : action === "models" ? { base: args.base } : {};
    const { ticket } = await serviceCall(action, params);
    if (run !== serviceRun) {
      serviceCall("cancel", { ticket }).catch(() => {});
      return;
    }
    activeProbe = ticket;
    let result;
    const deadline = Date.now() + 55000;
    do {
      await new Promise(resolve => setTimeout(resolve, 180));
      if (run !== serviceRun) return;
      result = await serviceCall("result", { ticket });
      if (run !== serviceRun) return;
      if (Date.now() > deadline) throw new Error("检测超时，请重试");
    } while (result.pending);
    activeProbe = "";
    if (result.error) throw new Error(result.error);
    if (action === "test") {
      const source = document.createElement("small");
      const timing = document.createElement("small");
      source.textContent = result.source;
      timing.textContent = [result.model, "首字 " + result.first_ms + " ms", "总耗时 " + result.total_ms + " ms"].join(" · ");
      field("result").replaceChildren(source, result.translation, timing);
      field("result").hidden = false;
      field("result").scrollIntoView({ block: "nearest" });
      failedProbe = "";
      serviceStatus("试译完成");
    } else if (action === "discover") {
      detected = new Map(result.services.map(p => [p.base, p.models]));
      if (!detected.size) throw new Error("未发现预设服务，可手动填写本机地址和模型名");
      const best = result.services.find(p => p.base === args.base) || result.services[0];
      if (!args.base || (serviceInfo.setup_required && !editedLocal)) {
        chooseLocal(best.base, editedLocal ? args.model : "");
      } else if (detected.has(args.base)) {
        showModels(detected.get(args.base), args.model);
      }
      serviceStatus("已发现 " + result.services.map(p => p.name).join("、"));
    } else {
      detected.set(args.base, result.models);
      showModels(result.models, args.model);
      serviceStatus(result.models.length ? "可选模型 " + result.models.length + " 个" : "列表为空，可手动输入");
    }
  } catch (err) {
    if (run === serviceRun) {
      cancelProbe();
      if (action === "test") failedProbe = JSON.stringify(args);
      serviceStatus(err.message || "操作失败，请重试", true);
    }
  } finally {
    if (run === serviceRun) {
      panel.inert = false;
      field("back").disabled = false;
      setServiceBusy(false);
    }
  }
}

engineBadge.addEventListener("click", async () => {
  try {
    showSettings(await serviceCall("info"));
  } catch (err) { statusText.textContent = err.message; }
});
field("back").onclick = closeSettings;
settings.addEventListener("keydown", event => {
  if (event.key === "Escape" && !field("back").disabled) closeSettings();
});
settings.querySelectorAll("[data-tab]").forEach(button => {
  button.onclick = () => selectProtocol(button.dataset.tab);
});
field("smallTab").onchange = event => selectProtocol(event.target.value);
field("service").onchange = event => {
  editedLocal = true;
  chooseLocal(event.target.value);
};
field("model").oninput = () => {
  editedLocal = true;
  resetResult();
};
field("endpoint").oninput = () => {
  editedLocal = true;
  field("service").value = serviceInfo.presets.find(p => p.base === field("endpoint").value.trim())?.base || "";
  showModels([], field("model").value);
};
field("copy").onclick = () => copyTextSafe(field("prompt").value, "已复制本地模型配置提示词");
field("enable").onchange = updateOcrTitle;
for (const action of ["test", "apply", "discover", "models"]) {
  field(action === "models" ? "refresh" : action).onclick = () => runServiceAction(action);
}

async function restoreService(saved, previous = null) {
  const info = await serviceCall("info");
  if (saved && saved.native === info.native && ["local", "openai", "anthropic"].includes(saved.engine)) {
    const args = saved.engine === "local" ? { engine: "local", base: saved.local?.base || "", model: saved.local?.model || "" }
      : { engine: saved.engine };
    try {
      await serviceCall("apply", args);
      const local = saved.local && { base: saved.local.base, model: saved.local.model };
      savedService = { native: info.native, engine: saved.engine, local };
    } catch (err) {
      await callTool("translator_set_options", { paused: true });
      showSettings(info, err.message);
    }
  } else if (info.setup_required) {
    savedService = null;
    showSettings(info);
  } else if (info.native === "local" && (!previous || saved)) {
    await callTool("translator_set_options", { paused: true });
    savedService = null;
    showSettings(info, "未读取到有效选择。请核对地址和模型，应用后点击「继续」。");
  } else if (saved && saved.native !== info.native) {
    savedService = null;
    await callTool("translator_set_options", { paused: true });
    showSettings(info, "原生默认服务已改变，请核对配置后继续。");
  }
  // 重启后先恢复指定会话和手动暂停，再开放调度。云端授权永不从存储恢复。
  if (previous?.selected_session_id) {
    await callTool("translator_select_session", { session_id: previous.selected_session_id });
  }
  if (previous?.manual_pause || (previous && previous.engine !== info.engine && !savedService)) {
    await callTool("translator_set_options", { paused: true });
  }
  await serviceCall("ready", { instance: info.instance });
  backendInstance = info.instance;
}

setupResizeHandle();

try {
  const init = await rpcRequest("ui/initialize", { protocolVersion: 1 });
  applyTheme(init.theme);
  if (init.state) {
    if (typeof init.state.showSource === "boolean") showSource = init.state.showSource;
    if (Number.isFinite(init.state.floatWidth) && Number.isFinite(init.state.floatHeight)) {
      floatWidth = init.state.floatWidth;
      floatHeight = init.state.floatHeight;
      rpcRequest("ui/resize", { width: floatWidth, height: floatHeight }).catch(() => {});
    }
  }
  await restoreService(init.state?.service);
  restored = true;
  pollOnce();
} catch (err) {
  statusDot.className = "status-dot err";
  statusText.textContent = "浮窗初始化失败，请重新加载插件。" + (err.message || "");
}
