function clearMarks(container) {
  const marks = container.querySelectorAll("mark.md-find-hit");
  for (const mark of marks) {
    const parent = mark.parentNode;
    if (!parent) continue;
    parent.replaceChild(document.createTextNode(mark.textContent || ""), mark);
    parent.normalize();
  }
}

function collectTextNodes(root) {
  const nodes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement;
      if (!parent) return NodeFilter.FILTER_REJECT;
      if (parent.closest(".md-code-header, .md-copy-btn, button")) {
        return NodeFilter.FILTER_REJECT;
      }
      if (!node.nodeValue) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  });
  let current;
  while ((current = walker.nextNode())) {
    nodes.push(current);
  }
  return nodes;
}

export function highlightMatches(container, query, caseSensitive = false) {
  clearMarks(container);
  const term = String(query || "");
  if (!term) return [];

  const needle = caseSensitive ? term : term.toLowerCase();
  const textNodes = collectTextNodes(container);
  const hits = [];

  for (const node of textNodes) {
    const text = node.nodeValue;
    const hay = caseSensitive ? text : text.toLowerCase();
    let idx = hay.indexOf(needle);
    if (idx === -1) continue;

    const frag = document.createDocumentFragment();
    let cursor = 0;
    while (idx !== -1) {
      if (idx > cursor) {
        frag.appendChild(document.createTextNode(text.slice(cursor, idx)));
      }
      const mark = document.createElement("mark");
      mark.className = "md-find-hit";
      mark.textContent = text.slice(idx, idx + term.length);
      frag.appendChild(mark);
      hits.push(mark);
      cursor = idx + term.length;
      idx = hay.indexOf(needle, cursor);
    }
    if (cursor < text.length) {
      frag.appendChild(document.createTextNode(text.slice(cursor)));
    }
    node.parentNode.replaceChild(frag, node);
  }

  return hits;
}

export function locateSourceLine(container, targetLine) {
  if (!targetLine || targetLine < 1) return null;
  const candidates = [...container.querySelectorAll("[data-source-line]")];
  if (candidates.length === 0) return null;

  let best = null;
  let bestSpan = Infinity;
  let nearest = null;
  let nearestDist = Infinity;

  for (const el of candidates) {
    const start = Number.parseInt(el.dataset.sourceLine, 10);
    const end = Number.parseInt(el.dataset.sourceEndLine || el.dataset.sourceLine, 10);
    if (Number.isNaN(start)) continue;

    if (targetLine >= start && targetLine <= end) {
      const span = end - start;
      if (span <= bestSpan) {
        best = el;
        bestSpan = span;
      }
    }
    const dist = Math.abs(start - targetLine);
    if (dist < nearestDist) {
      nearest = el;
      nearestDist = dist;
    }
  }

  const chosen = best || nearest;
  if (!chosen) return null;

  chosen.scrollIntoView({ behavior: "smooth", block: "center" });
  chosen.classList.remove("md-line-pulse");
  void chosen.offsetWidth;
  chosen.classList.add("md-line-pulse");
  return chosen;
}

function escapeRegExp(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function createFindBar({
  barEl,
  inputEl,
  countEl,
  prevBtn,
  nextBtn,
  caseBtn,
  closeBtn,
  replaceToggleBtn,
  replaceRowEl,
  replaceInputEl,
  replaceOneBtn,
  replaceAllBtn,
  containerEl,
  getSourceText,
  onReplaceText,
  isReadOnly,
}) {
  let hits = [];
  let activeIndex = -1;
  let caseSensitive = false;
  let replaceOpen = false;

  function updateCount() {
    if (!inputEl.value) {
      countEl.textContent = "0 / 0";
      return;
    }
    countEl.textContent = hits.length === 0 ? "0 / 0" : `${activeIndex + 1} / ${hits.length}`;
  }

  function focusHit(index) {
    if (hits.length === 0) {
      activeIndex = -1;
      updateCount();
      return;
    }
    if (activeIndex >= 0 && hits[activeIndex]) {
      hits[activeIndex].classList.remove("active");
    }
    activeIndex = ((index % hits.length) + hits.length) % hits.length;
    const target = hits[activeIndex];
    target.classList.add("active");
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    updateCount();
  }

  function run(preferNearEl = null) {
    hits = highlightMatches(containerEl, inputEl.value, caseSensitive);
    if (hits.length === 0) {
      activeIndex = -1;
      updateCount();
      return;
    }
    let startIdx = 0;
    if (preferNearEl) {
      const idx = hits.findIndex((m) => preferNearEl.contains(m));
      if (idx !== -1) startIdx = idx;
    }
    focusHit(startIdx);
  }

  function setReplaceOpen(open) {
    replaceOpen = Boolean(open) && !(typeof isReadOnly === "function" && isReadOnly());
    if (replaceRowEl) replaceRowEl.hidden = !replaceOpen;
    if (replaceToggleBtn) replaceToggleBtn.classList.toggle("active", replaceOpen);
  }

  function open(initialQuery = "", preferNearEl = null, showReplaceOrOpts = false) {
    barEl.hidden = false;
    if (initialQuery) inputEl.value = initialQuery;
    let showReplace = false;
    if (showReplaceOrOpts && typeof showReplaceOrOpts === "object") {
      showReplace = Boolean(showReplaceOrOpts.showReplace);
      if (typeof showReplaceOrOpts.caseSensitive === "boolean") {
        caseSensitive = showReplaceOrOpts.caseSensitive;
        if (caseBtn) caseBtn.classList.toggle("active", caseSensitive);
      }
    } else {
      showReplace = Boolean(showReplaceOrOpts);
    }
    setReplaceOpen(showReplace);
    run(preferNearEl);
    inputEl.focus();
    inputEl.select();
  }

  function close() {
    barEl.hidden = true;
    setReplaceOpen(false);
    clearMarks(containerEl);
    hits = [];
    activeIndex = -1;
    updateCount();
  }

  function getFrontmatterEndOffset(source) {
    if (!source.startsWith("---\n") && !source.startsWith("---\r\n")) return 0;
    const m = source.match(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/);
    return m ? m[0].length : 0;
  }

  function performReplace(replaceAll) {
    if (typeof isReadOnly === "function" && isReadOnly()) return;
    if (typeof getSourceText !== "function" || typeof onReplaceText !== "function") return;
    const query = inputEl.value;
    if (!query) return;
    const replacement = replaceInputEl ? replaceInputEl.value : "";
    const source = getSourceText();
    const flags = caseSensitive ? "g" : "gi";
    const re = new RegExp(escapeRegExp(query), flags);

    const prevIdx = Math.max(0, activeIndex);
    let nextText = source;
    if (replaceAll) {
      nextText = source.replace(re, () => replacement);
    } else {
      // Skip YAML frontmatter and prefer replacing on the active DOM hit's source line if available
      const fmOffset = getFrontmatterEndOffset(source);
      const activeHitEl = hits[prevIdx];
      const sourceBlock = activeHitEl && activeHitEl.closest ? activeHitEl.closest("[data-source-line]") : null;
      const lineStartNum = sourceBlock ? Number.parseInt(sourceBlock.dataset.sourceLine, 10) : 0;
      const lineEndNum = sourceBlock ? Number.parseInt(sourceBlock.dataset.sourceEndLine || sourceBlock.dataset.sourceLine, 10) : 0;

      let replaced = false;
      if (lineStartNum > 0) {
        const lines = source.split("\n");
        const startIdx = Math.max(0, lineStartNum - 1);
        const endIdx = Math.min(lines.length - 1, Math.max(startIdx, lineEndNum - 1));
        // Determine which occurrence within the block corresponds to activeHitEl
        let occurrenceInBlock = 0;
        for (let k = 0; k < prevIdx; k++) {
          if (hits[k] && sourceBlock.contains(hits[k])) occurrenceInBlock++;
        }
        let blockSeen = 0;
        for (let li = startIdx; li <= endIdx && !replaced; li++) {
          lines[li] = lines[li].replace(re, (m) => {
            if (!replaced && blockSeen === occurrenceInBlock) {
              replaced = true;
              blockSeen++;
              return replacement;
            }
            blockSeen++;
            return m;
          });
        }
        if (replaced) nextText = lines.join("\n");
      }

      if (!replaced) {
        const head = source.slice(0, fmOffset);
        const body = source.slice(fmOffset);
        let seen = 0;
        const bodyReplaced = body.replace(re, (m) => {
          const out = seen === prevIdx ? replacement : m;
          seen++;
          return out;
        });
        nextText = head + bodyReplaced;
      }
    }
    if (nextText !== source) {
      onReplaceText(nextText);
      if (hits.length > 0) {
        focusHit(Math.min(prevIdx, hits.length - 1));
      }
    }
  }

  inputEl.addEventListener("input", () => run());
  inputEl.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      focusHit(event.shiftKey ? activeIndex - 1 : activeIndex + 1);
    } else if (event.key === "Escape") {
      event.preventDefault();
      close();
    }
  });
  prevBtn.addEventListener("click", () => focusHit(activeIndex - 1));
  nextBtn.addEventListener("click", () => focusHit(activeIndex + 1));
  caseBtn.addEventListener("click", () => {
    caseSensitive = !caseSensitive;
    caseBtn.classList.toggle("active", caseSensitive);
    run();
  });
  closeBtn.addEventListener("click", () => close());

  if (replaceToggleBtn) {
    replaceToggleBtn.addEventListener("click", () => setReplaceOpen(!replaceOpen));
  }
  if (replaceOneBtn) {
    replaceOneBtn.addEventListener("click", () => performReplace(false));
  }
  if (replaceAllBtn) {
    replaceAllBtn.addEventListener("click", () => performReplace(true));
  }

  return {
    open,
    close,
    refresh: () => {
      if (!barEl.hidden && inputEl.value) run();
    },
    isOpen: () => !barEl.hidden,
  };
}
