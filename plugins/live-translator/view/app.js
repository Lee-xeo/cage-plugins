const urlParams = new URLSearchParams(window.location.search);
const standaloneToken = urlParams.get("token") || "";
const isStandalone = Boolean(standaloneToken);

const waiting = new Map();
let nextId = 1;

function rpcRequest(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    waiting.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function applyTheme(theme) {
  if (!theme) return;
  if (theme.scheme === "light" || theme.scheme === "dark") {
    document.documentElement.dataset.scheme = theme.scheme;
  }
}

if (!isStandalone) {
  window.addEventListener("message", event => {
    const msg = event.data;
    if (event.source !== window.parent || !msg || msg.jsonrpc !== "2.0") return;
    if (msg.id !== undefined) {
      const pending = waiting.get(msg.id);
      if (!pending) return;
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
    }
  });
}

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
const jumpBottomBtn = document.getElementById("jumpBottomBtn");
const resizeRight = document.getElementById("resizeRight");
const resizeBottom = document.getElementById("resizeBottom");
const resizeCorner = document.getElementById("resizeCorner");

let showSource = false;
let isVisible = true;
let autoStick = true;
let pollTimer = null;
let lastRenderKey = "";
let currentState = null;
let floatWidth = 560;
let floatHeight = 680;
const expandedFolds = new Set();

function persistUiState() {
  if (isStandalone) return;
  rpcRequest("ui/setState", {
    state: { showSource, floatWidth, floatHeight },
  }).catch(() => {});
}

async function copyTextSafe(text, label = "已复制") {
  if (isStandalone) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {}
    return;
  }
  try {
    await rpcRequest("ui/copy", { text });
    await rpcRequest("ui/notify", { message: label, tone: "info" });
  } catch {}
}

function isTableSeparator(line) {
  const s = (line || "").trim();
  return Boolean(s) && s.includes("|") && /^[\s|:\-]+$/.test(s) && s.includes("-");
}

function splitTableRow(line) {
  const s = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return s.split(/(?<!\\)\|/).map(c => c.replace(/\\\|/g, "|").trim());
}

// 安全 DOM 渲染行内 Markdown：支持任意相对路径或 URL 的 [文本](目标)、行内代码、加粗、斜体、删除线
function renderInline(parent, text) {
  const tokenRe = /(`[^`\n]+`|\[[^\]\n]+\]\([^)\s]+\)|\*\*[^*\n]+\*\*|~~[^~\n]+~~|\*[^*\n]+\*)/g;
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
      const lm = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(tok);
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

// 1:1 块级 Markdown 安全渲染器：精确保留有序列表 start 编号、无序圆点、表格、引用、任务清单与代码块
function renderMarkdown(container, text, streaming = false) {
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
      renderMarkdown(bq, qLines.join("\n"), false);
      container.appendChild(bq);
      continue;
    }

    // 6. 无序 / 任务列表（允许列表项间夹单个空行保持连续）
    if (/^\s*[-*+•]\s+/.test(line)) {
      const ul = document.createElement("ul");
      while (i < n) {
        if (/^\s*[-*+•]\s+/.test(lines[i])) {
          const itemText = lines[i].replace(/^\s*[-*+•]\s+/, "");
          const li = document.createElement("li");
          const task = /^\[([ xX])\]\s+(.*)$/.exec(itemText);
          if (task) {
            li.className = "task-item";
            const box = document.createElement("span");
            const done = task[1].toLowerCase() === "x";
            box.className = `task-box${done ? " checked" : ""}`;
            box.textContent = done ? "✓" : "";
            const span = document.createElement("span");
            renderInline(span, task[2]);
            li.appendChild(box);
            li.appendChild(span);
          } else {
            renderInline(li, itemText);
          }
          ul.appendChild(li);
          i++;
        } else if (!lines[i].trim() && i + 1 < n && /^\s*[-*+•]\s+/.test(lines[i + 1])) {
          i++;
        } else {
          break;
        }
      }
      container.appendChild(ul);
      continue;
    }

    // 7. 有序列表：严格保留原始起始编号 <ol start="N"> 与 <li value="N">
    const olFirst = /^\s*(\d+)[.)]\s+/.exec(line);
    if (olFirst) {
      const ol = document.createElement("ol");
      const startNum = parseInt(olFirst[1], 10);
      if (Number.isFinite(startNum) && startNum !== 1) {
        ol.start = startNum;
      }
      while (i < n) {
        const om = /^\s*(\d+)[.)]\s+(.*)$/.exec(lines[i]);
        if (om) {
          const li = document.createElement("li");
          const val = parseInt(om[1], 10);
          if (Number.isFinite(val)) li.value = val;
          renderInline(li, om[2]);
          ol.appendChild(li);
          i++;
        } else if (!lines[i].trim() && i + 1 < n && /^\s*\d+[.)]\s+/.test(lines[i + 1])) {
          i++;
        } else {
          break;
        }
      }
      container.appendChild(ol);
      continue;
    }

    // 8. 普通段落
    const pLines = [];
    while (
      i < n &&
      lines[i].trim() &&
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
  const sig = selected + "|" + sessions.map(s => `${s.id}:${s.title}:${s.project}`).join(";");
  if (sessionSelect.dataset.sig === sig) return;
  sessionSelect.dataset.sig = sig;
  sessionSelect.textContent = "";

  const autoOpt = document.createElement("option");
  autoOpt.value = "";
  autoOpt.textContent = state.active_session
    ? `自动跟随 · ${state.active_session.title || state.active_session.project}`
    : "自动跟随最新会话";
  sessionSelect.appendChild(autoOpt);

  for (const s of sessions) {
    const opt = document.createElement("option");
    opt.value = s.id;
    opt.textContent = s.project && s.title !== s.project ? `${s.project} / ${s.title}` : s.title;
    sessionSelect.appendChild(opt);
  }
  sessionSelect.value = selected;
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

  const actions = (data.actions && data.actions.length) ? data.actions : (orig.actions || []);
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
  return card;
}

function appendMessageBody(target, m) {
  if (m.status === "error") {
    const errEl = document.createElement("div");
    errEl.className = "err-note";
    errEl.textContent = `翻译失败：${m.error || "服务暂不可用"}`;
    target.appendChild(errEl);
  } else if (m.status === "pending") {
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

  const shouldShowSource = showSource || m.status === "skipped" || !m.translation;
  if (shouldShowSource && m.source && m.source !== m.translation) {
    const srcBox = document.createElement("div");
    srcBox.className = "source-box";
    const srcBody = document.createElement("div");
    srcBody.className = "md";
    renderMarkdown(srcBody, m.source, false);
    srcBox.appendChild(srcBody);
    target.appendChild(srcBox);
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
  currentState = state;
  syncSessionSelect(state);

  toggleSourceBtn.classList.toggle("active", showSource);
  toggleThinkingBtn.classList.toggle("active", Boolean(state.show_thinking));
  toggleToolsBtn.classList.toggle("active", Boolean(state.show_tools));
  togglePauseBtn.classList.toggle("active", Boolean(state.paused));
  togglePauseBtn.textContent = state.paused ? "继续" : "暂停";
  engineBadge.textContent = state.engine_label || "";

  const failedCount = (state.messages || []).filter(m => m.status === "error").length;
  retryBtn.classList.toggle("hidden", failedCount === 0);

  statusDot.className = "status-dot";
  if (state.needs_api_key) {
    statusDot.classList.add("err");
    statusText.textContent = "请在插件设置中填写 API 密钥（或切回 local）";
  } else if (state.error) {
    statusDot.classList.add("err");
    statusText.textContent = state.error;
  } else if (state.paused) {
    statusText.textContent = "已暂停翻译";
  } else if (state.has_active_jobs) {
    statusDot.classList.add("busy");
    statusText.textContent = "实时流式翻译中…";
  } else if (state.active_session) {
    statusDot.classList.add("ok");
    statusText.textContent = `${isStandalone ? "SSE 实时直连" : "常驻实时监听"} · ${state.active_session.project || state.active_session.title}`;
  } else {
    statusText.textContent = "等待活跃会话…";
  }

  const renderKey = JSON.stringify({
    showSource,
    needs_api_key: state.needs_api_key,
    messages: (state.messages || []).map(m => [
      m.id, m.status, m.translation, m.source, m.error, m.tool_result, m.structured_tr,
    ]),
  });
  if (renderKey === lastRenderKey) return;
  lastRenderKey = renderKey;

  const prevScrollTop = feed.scrollTop;
  feed.textContent = "";

  if (state.needs_api_key) {
    const banner = document.createElement("div");
    banner.className = "banner";
    banner.textContent = `当前翻译协议为 ${state.engine}，但尚未填写 API 密钥。请打开「插件 → 实时双语翻译 → 设置」填入密钥，或切回 local 离线模式。`;
    feed.appendChild(banner);
  }

  const msgs = state.messages || [];
  if (!msgs.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "尚未检测到 Work / Code 会话内容。\n发送消息后，正文、选项卡片、思考过程与图片文字会实时以 Claude 同款排版呈现在这里。";
    feed.appendChild(empty);
    return;
  }

  for (const m of msgs) {
    if (m.kind === "wrap_up") {
      feed.appendChild(renderWrapUpCard(m));
      continue;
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
      if (m.image_thumb) {
        const img = document.createElement("img");
        img.className = "image-thumb";
        img.src = m.image_thumb;
        img.alt = "会话图片预览";
        card.appendChild(img);
      }
      appendMessageBody(card, m);
      feed.appendChild(card);
      continue;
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
      feed.appendChild(card);
      continue;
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

    const copyText = m.translation || m.source || "";
    if (copyText) {
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "copy-btn";
      copyBtn.textContent = "复制";
      copyBtn.addEventListener("click", () => copyTextSafe(copyText, "已复制译文"));
      meta.appendChild(copyBtn);
    }

    head.appendChild(role);
    head.appendChild(meta);
    article.appendChild(head);
    appendMessageBody(article, m);
    feed.appendChild(article);
  }

  if (autoStick) {
    feed.scrollTop = feed.scrollHeight;
    jumpBottomBtn.classList.add("hidden");
  } else {
    feed.scrollTop = prevScrollTop;
  }
}

async function callTool(name, args = {}) {
  if (isStandalone) {
    const resp = await fetch(`/api/call?token=${encodeURIComponent(standaloneToken)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, arguments: args }),
    });
    const res = await resp.json();
    if (res?.isError) throw new Error(res.content?.[0]?.text || "tool error");
    return JSON.parse(res?.content?.[0]?.text || "{}");
  }
  const res = await rpcRequest("tools/call", { name, arguments: args });
  if (res?.isError) throw new Error(res.content?.[0]?.text || "tool error");
  return JSON.parse(res?.content?.[0]?.text || "{}");
}

function schedulePoll(ms) {
  if (isStandalone) return;
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(pollOnce, ms);
}

async function pollOnce() {
  if (!isVisible || isStandalone) return;
  try {
    const state = await callTool("translator_get_state", {});
    render(state);
    schedulePoll(state.has_active_jobs ? 150 : 450);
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
  if (isStandalone) {
    for (const [el] of handles) el.classList.add("hidden");
    return;
  }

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
  jumpBottomBtn.classList.toggle("hidden", autoStick);
});

jumpBottomBtn.addEventListener("click", () => {
  autoStick = true;
  feed.scrollTop = feed.scrollHeight;
  jumpBottomBtn.classList.add("hidden");
});

sessionSelect.addEventListener("change", async () => {
  try {
    autoStick = true;
    const state = await callTool("translator_select_session", { session_id: sessionSelect.value });
    render(state);
    schedulePoll(150);
  } catch {}
});

toggleSourceBtn.addEventListener("click", () => {
  showSource = !showSource;
  persistUiState();
  if (currentState) render(currentState);
});

toggleThinkingBtn.addEventListener("click", async () => {
  const next = !currentState?.show_thinking;
  try {
    const state = await callTool("translator_set_options", { show_thinking: next });
    render(state);
  } catch {}
});

toggleToolsBtn.addEventListener("click", async () => {
  const next = !currentState?.show_tools;
  try {
    const state = await callTool("translator_set_options", { show_tools: next });
    render(state);
  } catch {}
});

togglePauseBtn.addEventListener("click", async () => {
  const next = !currentState?.paused;
  try {
    const state = await callTool("translator_set_options", { paused: next });
    render(state);
  } catch {}
});

clearBtn.addEventListener("click", async () => {
  try {
    const state = await callTool("translator_clear_cache", {});
    render(state);
  } catch {}
});

retryBtn.addEventListener("click", async () => {
  try {
    const state = await callTool("translator_set_options", { retry_errors: true });
    render(state);
  } catch {}
});

setupResizeHandle();

if (isStandalone) {
  // 独立伴随阅读窗：根据系统主题自适应，并启用零轮询 SSE 实时直连推送
  const mq = window.matchMedia("(prefers-color-scheme: light)");
  document.documentElement.dataset.scheme = mq.matches ? "light" : "dark";
  mq.addEventListener("change", e => {
    document.documentElement.dataset.scheme = e.matches ? "light" : "dark";
  });
  const es = new EventSource(`/events?token=${encodeURIComponent(standaloneToken)}`);
  es.onmessage = ev => {
    try {
      render(JSON.parse(ev.data));
    } catch {}
  };
  es.onerror = () => {
    statusDot.className = "status-dot err";
    statusText.textContent = "SSE 连接中断，正在自动重连…";
  };
} else {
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
  pollOnce();
}
