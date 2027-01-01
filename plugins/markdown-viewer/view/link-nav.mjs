/**
 * Shared link resolution and navigation helpers used by both the normal
 * Markdown preview and the Slides presentation view.
 */

const MD_EXT_RE = /\.(md|markdown|mdx)$/i;

function stripMarkdownExt(p) {
  return String(p || "").replace(MD_EXT_RE, "");
}

function safeDecodeUriComponent(value) {
  const raw = String(value || "");
  if (!raw) return "";
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

/**
 * Resolve a relative href against a workspace-relative POSIX file path.
 * Returns the resolved POSIX path string, or null if the path escapes root.
 */
export function resolveRelativePath(baseFile, href) {
  const cleanHref = String(href || "").split(/[?#]/, 1)[0];
  if (!cleanHref) return null;
  const baseParts = String(baseFile || "").split("/").slice(0, -1);
  const relParts = cleanHref.split("/");
  const stack = [...baseParts];
  for (const part of relParts) {
    if (!part || part === ".") continue;
    if (part === "..") {
      if (stack.length === 0) return null;
      stack.pop();
    } else {
      stack.push(part);
    }
  }
  return stack.length > 0 ? stack.join("/") : null;
}

/**
 * Parse a relative Markdown link href into its resolved file path and
 * normalized heading anchor slug.
 */
export function parseRelativeMarkdownLink(baseFile, href, slugifyFn) {
  const rawHref = String(href || "");
  const hashIdx = rawHref.indexOf("#");
  const rawFragment = hashIdx !== -1 ? rawHref.slice(hashIdx + 1) : "";
  const decodedHash = safeDecodeUriComponent(rawFragment);
  const anchorSlug = decodedHash
    ? typeof slugifyFn === "function"
      ? slugifyFn(decodedHash)
      : decodedHash
    : "";
  const relPath = resolveRelativePath(baseFile, rawHref);
  return { relPath, rawHash: decodedHash, anchorSlug };
}

/**
 * Resolve wikilink candidates following exact-path-first then basename/stem
 * fallback order. Accepts either file objects (`{ path }`) or path strings.
 */
export function resolveWikilinkCandidates(files, target, currentFilePath = "") {
  const list = Array.isArray(files)
    ? files.map((item) => (typeof item === "string" ? item : item && item.path)).filter(Boolean)
    : [];
  const raw = String(target || "").trim().replace(/\\/g, "/");
  if (!raw || list.length === 0) return [];

  if ((raw.startsWith("./") || raw.startsWith("../")) && currentFilePath) {
    const relResolved = resolveRelativePath(currentFilePath, raw);
    if (relResolved) {
      const relLow = relResolved.toLowerCase();
      const relExact = list.filter(
        (p) => p.toLowerCase() === relLow || stripMarkdownExt(p.toLowerCase()) === relLow,
      );
      if (relExact.length > 0) return relExact;
    }
    if (raw.startsWith("../")) return [];
  }

  const clean = raw.replace(/^\.\//, "").replace(/^\/+/, "").toLowerCase();
  if (!clean) return [];

  const exact = list.filter((p) => p.toLowerCase() === clean || stripMarkdownExt(p.toLowerCase()) === clean);
  if (exact.length > 0) return exact;

  if (clean.includes("/")) return [];

  return list.filter((p) => {
    const base = p.split("/").pop().toLowerCase();
    return base === clean || stripMarkdownExt(base) === clean;
  });
}

/**
 * Shared link-click navigation logic for both the normal preview and Slides.
 */
export async function handleMarkdownLinkNavigation(anchor, ctx = {}) {
  if (!anchor) return { handled: false, action: "none" };
  const {
    allFiles = [],
    currentFilePath = "",
    allowRelativeNav = true,
    slugify: slugifyFn,
    isRelativeMarkdownHref: isRelMdFn,
    onBeforeNavigate,
    onOpenFile,
    onDisambiguate,
    onMissingWikilink,
    onSameDocAnchor,
    onExternalLink,
  } = ctx;

  const rawWiki = anchor.dataset && anchor.dataset.mdWikilink;
  if (rawWiki) {
    const candidates = resolveWikilinkCandidates(allFiles, rawWiki, currentFilePath);
    const heading = (anchor.dataset && anchor.dataset.mdHeading) || "";
    const anchorSlug = heading
      ? typeof slugifyFn === "function"
        ? slugifyFn(heading)
        : heading
      : "";
    if (candidates.length === 1) {
      if (typeof onBeforeNavigate === "function") await onBeforeNavigate("wikilink", candidates[0]);
      if (typeof onOpenFile === "function") await onOpenFile(candidates[0], { anchorSlug });
      return { handled: true, action: "open-wikilink", path: candidates[0], anchorSlug };
    }
    if (candidates.length > 1) {
      if (typeof onBeforeNavigate === "function") await onBeforeNavigate("disambiguate", candidates);
      if (typeof onDisambiguate === "function") await onDisambiguate(rawWiki, candidates, heading);
      return { handled: true, action: "disambiguate", target: rawWiki, candidates, heading };
    }
    if (typeof onBeforeNavigate === "function") await onBeforeNavigate("missing-wikilink", rawWiki);
    if (typeof onMissingWikilink === "function") await onMissingWikilink(rawWiki);
    return { handled: true, action: "missing-wikilink", target: rawWiki };
  }

  const href =
    (anchor.dataset && anchor.dataset.mdHref) ||
    (typeof anchor.getAttribute === "function" ? anchor.getAttribute("href") : "") ||
    "";
  if (!href) return { handled: false, action: "empty" };

  if (href.startsWith("#")) {
    const targetId = safeDecodeUriComponent(href.slice(1));
    if (typeof onSameDocAnchor === "function") await onSameDocAnchor(targetId);
    return { handled: true, action: "same-doc-anchor", targetId };
  }

  if (allowRelativeNav && currentFilePath && typeof isRelMdFn === "function" && isRelMdFn(href)) {
    const { relPath, anchorSlug } = parseRelativeMarkdownLink(currentFilePath, href, slugifyFn);
    if (relPath) {
      if (typeof onBeforeNavigate === "function") await onBeforeNavigate("relative-link", relPath);
      if (typeof onOpenFile === "function") await onOpenFile(relPath, { anchorSlug });
      return { handled: true, action: "open-relative", path: relPath, anchorSlug };
    }
  }

  if (typeof onExternalLink === "function") await onExternalLink(href);
  return { handled: true, action: "external", href };
}
