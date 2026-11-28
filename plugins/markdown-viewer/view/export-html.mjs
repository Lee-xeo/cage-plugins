function escapeStyleText(cssText) {
  return String(cssText || "").replace(/<\/style/gi, "<\\/style");
}

function collectInlineStyles() {
  const chunks = [];
  for (const sheet of document.styleSheets) {
    try {
      const rules = [];
      for (const rule of sheet.cssRules) {
        rules.push(rule.cssText);
      }
      if (rules.length === 0) continue;
      const mediaText = sheet.media && sheet.media.mediaText ? sheet.media.mediaText.trim() : "";
      if (mediaText && mediaText.toLowerCase() !== "all") {
        chunks.push(`@media ${mediaText} {\n${rules.join("\n")}\n}`);
      } else {
        chunks.push(rules.join("\n"));
      }
    } catch {
      // Ignore inaccessible stylesheets
    }
  }
  const rootStyle = getComputedStyle(document.documentElement);
  const vars = [
    "paper", "ink", "strong", "muted", "line", "chrome", "hover",
    "selected", "accent", "link", "success", "danger",
  ]
    .map((k) => `--${k}: ${rootStyle.getPropertyValue(`--${k}`).trim()};`)
    .join(" ");
  return escapeStyleText(`:root { ${vars} }\n` + chunks.join("\n"));
}

/**
 * Build a self-contained offline HTML document string from the rendered Markdown article.
 */
export function buildStandaloneHtml(filePath, contentEl) {
  const doc = document.implementation.createHTMLDocument(filePath || "Markdown Export");
  const scheme = document.documentElement.getAttribute("data-scheme");
  if (scheme) {
    doc.documentElement.setAttribute("data-scheme", scheme);
  }
  const metaCharset = doc.createElement("meta");
  metaCharset.setAttribute("charset", "utf-8");
  doc.head.appendChild(metaCharset);

  const metaCsp = doc.createElement("meta");
  metaCsp.setAttribute("http-equiv", "Content-Security-Policy");
  metaCsp.setAttribute("content", "default-src 'none'; style-src 'unsafe-inline'; img-src data:;");
  doc.head.appendChild(metaCsp);

  const styleEl = doc.createElement("style");
  styleEl.textContent = collectInlineStyles() + "\nbody { max-width: 860px; margin: 28px auto; padding: 0 20px; }";
  doc.head.appendChild(styleEl);

  const clone = contentEl.cloneNode(true);
  for (const btn of clone.querySelectorAll(".md-copy-btn, .md-mermaid-actions, button.md-tag")) {
    if (btn.classList.contains("md-tag")) continue;
    btn.remove();
  }
  // Rewrite manual #slug links to match namespaced heading IDs (md-h-slug) so anchors work offline without JS
  const slugToId = new Map();
  for (const h of clone.querySelectorAll("[data-heading-slug]")) {
    const slug = h.getAttribute("data-heading-slug");
    if (slug && h.id && !slugToId.has(slug)) {
      slugToId.set(slug, h.id);
    }
  }
  if (slugToId.size > 0) {
    for (const a of clone.querySelectorAll('a[href^="#"]')) {
      const rawHash = (a.getAttribute("href") || "").slice(1);
      if (!rawHash) continue;
      let decoded = rawHash;
      try { decoded = decodeURIComponent(rawHash); } catch {}
      const targetId = slugToId.get(decoded) || slugToId.get(rawHash);
      if (targetId) {
        a.setAttribute("href", `#${targetId}`);
      }
    }
  }
  doc.body.appendChild(clone);

  const htmlBody = typeof doc.documentElement.outerHTML === "string"
    ? doc.documentElement.outerHTML
    : new XMLSerializer().serializeToString(doc.documentElement);
  const serialized = "<!doctype html>\n" + htmlBody;
  const baseName = (filePath || "document").split("/").pop().replace(/\.(md|markdown|mdx)$/i, "") || "document";
  return {
    filename: `${baseName}.html`,
    html: serialized,
  };
}
