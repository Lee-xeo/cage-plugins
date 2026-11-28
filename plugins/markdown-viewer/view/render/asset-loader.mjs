const MAX_CACHE_ENTRIES = 40;
const MAX_CACHE_BYTES = 32 * 1024 * 1024;
const SAFE_IMAGE_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/svg+xml",
  "image/bmp",
]);

function sanitizeSvgBase64(b64) {
  try {
    const raw = typeof atob === "function"
      ? atob(b64)
      : Buffer.from(b64, "base64").toString("binary");
    const cleaned = raw
      .replace(/<\s*script\b[\s\S]*?<\s*\/\s*script\s*>/gi, "")
      .replace(/<\s*foreignObject\b[\s\S]*?<\s*\/\s*foreignObject\s*>/gi, "")
      .replace(/\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, "")
      .replace(/(?:xlink:)?href\s*=\s*(?:"\s*javascript:[^"]*"|'\s*javascript:[^']*')/gi, "");
    if (cleaned === raw) return b64;
    return typeof btoa === "function"
      ? btoa(cleaned)
      : Buffer.from(cleaned, "binary").toString("base64");
  } catch {
    return b64;
  }
}

/**
 * Offline project image loader with LRU data URL cache.
 * SVG assets are always mounted inside <img> so scripts inside SVGs never execute.
 */
export function createAssetLoader(requestFn, getScopeFn = null, getProjectKeyFn = null) {
  const cache = new Map();
  const inFlight = new Map();
  let cachedBytes = 0;

  function evictKey(key) {
    const prev = cache.get(key);
    if (prev) {
      cachedBytes = Math.max(0, cachedBytes - (prev.bytes || 0));
      cache.delete(key);
    }
  }

  function touchCache(key, entry) {
    if (cache.has(key)) evictKey(key);
    cache.set(key, entry);
    cachedBytes += entry.bytes || 0;
    while (cache.size > MAX_CACHE_ENTRIES || (cachedBytes > MAX_CACHE_BYTES && cache.size > 1)) {
      const oldestKey = cache.keys().next().value;
      evictKey(oldestKey);
    }
  }

  async function loadAsset(docPath, assetHref) {
    const scope = typeof getScopeFn === "function" ? getScopeFn() : "project";
    const projectKey = typeof getProjectKeyFn === "function" ? String(getProjectKeyFn() || "") : "";
    const docDir = docPath.includes("/") ? docPath.slice(0, docPath.lastIndexOf("/")) : "";
    const key = `${projectKey}::${scope}::${docDir}::${assetHref}`;
    if (cache.has(key)) {
      const hit = cache.get(key);
      touchCache(key, hit);
      return hit;
    }
    if (inFlight.has(key)) {
      return inFlight.get(key);
    }

    const reqPromise = (async () => {
      let result;
      if (scope === "all") {
        result = await requestFn("tools/call", {
          name: "read_markdown_asset",
          arguments: { docPath, assetHref, scope: "all" },
        });
      } else {
        result = await requestFn("tools/call", {
          name: "read_markdown_asset",
          arguments: { docPath, assetHref },
        });
      }
      if (result.isError) {
        throw new Error(result.content?.[0]?.text || "无法加载图片");
      }
      const data = result.structuredContent || JSON.parse(result.content[0].text);
      if (!data || typeof data.data !== "string") {
        throw new Error("图片数据缺失");
      }
      const rawMime = String(data.mimeType || "").trim().toLowerCase();
      if (!SAFE_IMAGE_MIMES.has(rawMime)) {
        throw new Error(`不支持的图片 MIME 类型: ${rawMime || "unknown"}`);
      }
      const safeB64 = rawMime === "image/svg+xml" ? sanitizeSvgBase64(data.data) : data.data;
      const dataUrl = `data:${rawMime};base64,${safeB64}`;
      const approxBytes = Number(data.bytes) || Math.floor((safeB64.length * 3) / 4);
      const entry = { dataUrl, resolvedPath: data.resolvedPath, bytes: approxBytes };
      touchCache(key, entry);
      return entry;
    })();

    inFlight.set(key, reqPromise);
    try {
      return await reqPromise;
    } finally {
      if (inFlight.get(key) === reqPromise) {
        inFlight.delete(key);
      }
    }
  }

  async function mountProjectImage(figureEl, docPath, assetHref, altText, onZoom = null) {
    if (!docPath) {
      renderFallback(figureEl, altText, assetHref, "短文预览模式无法读取项目图片");
      return;
    }
    try {
      const entry = await loadAsset(docPath, assetHref);
      if (figureEl.isConnected === false) return;
      while (figureEl.firstChild) figureEl.removeChild(figureEl.firstChild);
      const img = document.createElement("img");
      img.className = "md-img";
      img.src = entry.dataUrl;
      img.alt = altText || "";
      img.title = entry.resolvedPath ? `${entry.resolvedPath}（点击放大）` : assetHref;
      if (typeof onZoom === "function") {
        img.classList.add("zoomable");
        img.addEventListener("click", () => onZoom(entry.dataUrl, altText || entry.resolvedPath || assetHref, entry.resolvedPath || assetHref));
      }
      figureEl.appendChild(img);
      const cap = document.createElement("figcaption");
      cap.className = "md-img-caption";
      const left = document.createElement("span");
      left.textContent = altText || entry.resolvedPath || assetHref;
      const right = document.createElement("span");
      right.textContent = `离线项目资源 · ${entry.resolvedPath || assetHref}`;
      cap.append(left, right);
      figureEl.appendChild(cap);
    } catch (err) {
      if (figureEl.isConnected === false) return;
      renderFallback(figureEl, altText, assetHref, err.message);
    }
  }

  function renderFallback(figureEl, altText, assetHref, reason) {
    while (figureEl.firstChild) figureEl.removeChild(figureEl.firstChild);
    figureEl.className = "md-img-fallback";
    const icon = document.createElement("span");
    icon.className = "md-img-fallback-icon";
    icon.textContent = "🛡";
    figureEl.appendChild(icon);

    const body = document.createElement("div");
    body.className = "md-img-fallback-body";
    const title = document.createElement("div");
    title.className = "md-img-fallback-title";
    title.textContent = altText ? `图片不可用：${altText}` : "图片不可用";
    body.appendChild(title);

    const detail = document.createElement("div");
    detail.className = "md-img-fallback-detail";
    detail.textContent = `${assetHref} — ${reason}`;
    body.appendChild(detail);
    figureEl.appendChild(body);
  }

  function clear() {
    cache.clear();
    inFlight.clear();
    cachedBytes = 0;
  }

  return { mountProjectImage, clear };
}
