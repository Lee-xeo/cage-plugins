let rpcId = 1;
const pending = new Map();
const visibilityListeners = new Set();

const UTF8_ENCODER = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;
const SAFE_TOOL_ARG_BYTES = 3200; // Leave headroom under Cage's 4000-byte host approval limit.

export function utf8ByteLength(text) {
  const s = String(text || "");
  if (UTF8_ENCODER) return UTF8_ENCODER.encode(s).length;
  return unescape(encodeURIComponent(s)).length;
}

export function sanitizeApprovalText(text) {
  // Normalize CRLF -> LF and strip ASCII control chars (except \n/\t) + invisible Cf format runes.
  return String(text || "")
    .replace(/\r\n?/g, "\n")
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "")
    .replace(/[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/g, "");
}

function splitUtf8SafeChunks(text, maxBytes) {
  const chunks = [];
  let cur = "";
  let curBytes = 0;
  for (const ch of text) {
    const chBytes = utf8ByteLength(ch);
    if (cur && curBytes + chBytes > maxBytes) {
      chunks.push(cur);
      cur = ch;
      curBytes = chBytes;
    } else {
      cur += ch;
      curBytes += chBytes;
    }
  }
  if (cur || chunks.length === 0) chunks.push(cur);
  return chunks;
}

export function onVisibilityChange(fn) {
  if (typeof fn === "function") visibilityListeners.add(fn);
  return () => visibilityListeners.delete(fn);
}

export function applyTheme(theme) {
  if (!theme || typeof theme !== "object") return;
  const root = document.documentElement;
  const scheme = theme.scheme || (theme.tokens && theme.tokens.scheme);
  if (scheme === "dark" || scheme === "light") {
    root.setAttribute("data-scheme", scheme);
  }
  const tokens = theme.tokens || theme;
  if (tokens && typeof tokens === "object") {
    for (const [k, v] of Object.entries(tokens)) {
      if (typeof v === "string" && k !== "scheme") {
        root.style.setProperty("--" + k, v);
      }
    }
  }
}

window.addEventListener("message", (event) => {
  const msg = event.data;
  if (event.source !== window.parent || !msg || typeof msg !== "object") return;
  if (msg.method === "ui/themeChanged" && msg.params) {
    applyTheme(msg.params);
    return;
  }
  if (msg.method === "ui/visibilityChanged" && msg.params) {
    for (const fn of visibilityListeners) {
      try {
        fn(!!msg.params.visible);
      } catch (_err) {
        // ignore listener errors
      }
    }
    return;
  }
  if (msg.id && pending.has(msg.id)) {
    const entry = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) entry.reject(new Error(msg.error.message || "RPC error"));
    else entry.resolve(msg.result);
  }
});

export function rpc(method, params) {
  return new Promise((resolve, reject) => {
    const id = rpcId++;
    pending.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params: params || {} }, "*");
  });
}

export async function callTool(name, args) {
  const res = await rpc("tools/call", { name, arguments: args || {} });
  const text = (res && res.content && res.content[0] && res.content[0].text) || "{}";
  if (res && res.isError) throw new Error(text);
  return JSON.parse(text);
}

/**
 * Call a tool accepting long text (`reply` / `message`) safely within Cage's 4000-byte
 * per-call approval envelope by chunking when serialized arguments exceed SAFE_TOOL_ARG_BYTES.
 */
export async function callChunkedTextTool(name, baseArgs, textField, rawText) {
  const cleanText = sanitizeApprovalText(rawText);
  const singleArgs = { ...(baseArgs || {}), [textField]: cleanText };
  if (utf8ByteLength(JSON.stringify(singleArgs)) <= SAFE_TOOL_ARG_BYTES) {
    return callTool(name, singleArgs);
  }
  const overhead = utf8ByteLength(JSON.stringify({ ...(baseArgs || {}), [textField]: "", append: true, finalize: false }));
  const budget = Math.max(400, SAFE_TOOL_ARG_BYTES - overhead - 256);
  const chunks = splitUtf8SafeChunks(cleanText, budget);
  let lastRes = null;
  for (let i = 0; i < chunks.length; i++) {
    const isLast = i === chunks.length - 1;
    lastRes = await callTool(name, {
      ...(baseArgs || {}),
      [textField]: chunks[i],
      append: true,
      finalize: isLast,
    });
  }
  return lastRes;
}

export async function saveUiState(stateObj) {
  try {
    await rpc("ui/setState", { state: stateObj || {} });
  } catch (_err) {
    // ignore outside host preview
  }
}

export async function notify(message, tone = "info") {
  try {
    await rpc("ui/notify", { message: String(message || ""), tone });
  } catch (_err) {
    // ignore outside host preview
  }
}

/**
 * Strictly fail-closed confirmation dialog: returns false on cancellation, timeout, or error.
 */
export async function confirmAction(title, message, confirmLabel = "Confirm") {
  try {
    const res = await rpc("ui/confirm", { title, message, confirmLabel, danger: true });
    return !!(res && (res.confirmed === true || res === true));
  } catch (_err) {
    return false;
  }
}
