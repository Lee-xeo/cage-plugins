"use strict";
// File Directory: one page for both the workspace view and the floating panel.
// What is on screen always belongs to state.path; a folder being opened
// replaces it only when its answer arrives, and only if nothing newer started.
(() => {
  const core = globalThis.FileDirectoryCore;
  const { pick } = globalThis.FileDirectoryStrings;
  const PAGE_SIZE = 200;
  const MAC = /Mac|iPhone|iPad/.test(navigator.platform || "");
  const $ = id => document.getElementById(id);
  const list = $("list");
  const filter = $("filter");
  const pathInput = $("path-input");

  const loads = core.createLatest();
  const copies = core.createLatest();
  const selection = new core.Selection();
  const state = {
    path: null,        // the folder shown; null until the first answer
    listing: null,     // its page of entries, or null after an error
    error: null,
    cursor: 0,         // index of the row the keyboard is on
    hidden: false,
    foldersFirst: true,
    descending: false,
  };
  let { tag, strings } = pick("en");
  let dates = null;
  let filterTimer = 0;
  let feedbackTimer = 0;
  let saveTimer = 0;
  let resolving = false;
  let editedFrom = "";

  // ---------------------------------------------------------------- workbench

  const bridge = core.createBridge(message => window.parent.postMessage(message, "*"), (method, params) => {
    if (method === "ui/themeChanged") applyTheme(params);
  });
  window.addEventListener("message", event => {
    if (event.source === window.parent) bridge.receive(event.data);
  });

  function applyTheme(theme) {
    if (!theme) return;
    const root = document.documentElement;
    root.dataset.scheme = theme.scheme === "dark" ? "dark" : "light";
    for (const [name, value] of Object.entries(theme.tokens || {})) {
      if (/^[a-z-]+$/.test(name) && typeof value === "string") root.style.setProperty("--" + name, value);
    }
  }

  function save() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      const { path, hidden, foldersFirst, descending } = state;
      bridge.request("ui/setState", { state: { path, hidden, foldersFirst, descending } }).catch(() => {});
    }, 300);
  }

  // ---------------------------------------------------------------- text

  function t(key, values = {}) {
    return strings[key].replace(/\{(\w+)\}/g, (_, name) => String(values[name]));
  }

  function number(value) {
    return value.toLocaleString(tag);
  }

  function reason(error) {
    if (error.code === -32004) return t("err_timeout");
    if (error.code === -32003) return t("err_stopped");
    const key = "err_" + error.code;
    return Object.hasOwn(strings, key) ? t(key) : error.message;
  }

  function formatSize(bytes) {
    if (bytes === undefined) return "";
    if (bytes < 1000) return bytes + " B";
    const units = ["KB", "MB", "GB", "TB", "PB"];
    let value = bytes;
    let unit = -1;
    do {
      value /= 1000;
      unit += 1;
    } while (value >= 999.5 && unit < units.length - 1);
    return (value < 10 ? value.toFixed(1) : value.toFixed(0)) + " " + units[unit];
  }

  function formatDate(seconds) {
    if (seconds === undefined) return "";
    try {
      return dates.format(new Date(seconds * 1000));
    } catch {
      return "";  // a time outside what a date can hold
    }
  }

  // ---------------------------------------------------------------- elements

  const ICONS = {
    up: '<path d="M8 13V3.5M4 7.5l4-4 4 4"/>',
    home: '<path d="M2.5 7.5 8 3l5.5 4.5M4 6.5V13h8V6.5"/>',
    edit: '<path d="M3 13h2.5L13 5.5 10.5 3 3 10.5zM9 4.500l2.500 2.500"/>',
    refresh: '<path d="M13 8a5 5 0 1 1-1.500-3.550M13 2.800v2.700h-2.700"/>',
    search: '<circle cx="7" cy="7" r="4"/><path d="m10 10 3.500 3.500"/>',
    close: '<path d="m4.500 4.500 7 7M11.500 4.500l-7 7"/>',
    eye: '<path d="M1.500 8S4 3.500 8 3.500 14.500 8 14.500 8 12 12.500 8 12.500 1.500 8 1.500 8z"/><circle cx="8" cy="8" r="2"/>',
    left: '<path d="M10 3.500 5.500 8l4.500 4.500"/>',
    right: '<path d="M6 3.500 10.500 8 6 12.500"/>',
    check: '<path d="m3.500 8.500 3 3 6-7"/>',
    folder: '<path class="fill" d="M2 4.500A1.500 1.500 0 0 1 3.500 3H6l1.500 1.500h5A1.500 1.500 0 0 1 14 6v5.500a1.500 1.500 0 0 1-1.500 1.500h-9A1.500 1.500 0 0 1 2 11.500z"/>',
    file: '<path d="M4 2h5l3 3v9H4zM9 2v3h3"/>',
    other: '<rect x="3" y="3" width="10" height="10" rx="2"/><path d="M8 8h.01"/>',
    broken: '<path d="M4 2h5l3 3v9H4zM6.200 7.500l3.600 3.600M9.800 7.500l-3.600 3.600"/>',
    link: '<path d="M6.500 9.500 11 5M7.500 5H11v3.500"/>',
  };
  ICONS.unknown = ICONS.broken;

  function el(tagName, className, text) {
    const node = document.createElement(tagName);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // Only the fixed drawings above ever go through innerHTML, never a file name.
  function icon(name, className) {
    const node = el("span", "icon " + (className || ""));
    node.setAttribute("aria-hidden", "true");
    node.innerHTML = `<svg viewBox="0 0 16 16">${ICONS[name]}</svg>`;
    return node;
  }

  function keys(text) {
    if (!MAC) return text.replace("Mod", "Ctrl");
    return text.replace("Mod+", "⌘").replace("Shift+", "⇧").replace("Alt+", "⌥");
  }

  function setLabel(node, text) {
    node.title = node.dataset.keys ? `${text} (${keys(node.dataset.keys)})` : text;
    node.setAttribute("aria-label", text);
  }

  function decorate() {
    document.documentElement.lang = tag;
    document.title = t("title");
    for (const node of document.querySelectorAll("[data-text]")) node.textContent = t(node.dataset.text);
    for (const node of document.querySelectorAll("[data-icon]")) {
      if (!node.querySelector(".icon")) node.prepend(icon(node.dataset.icon));
    }
    for (const node of document.querySelectorAll("[data-label]")) setLabel(node, t(node.dataset.label));
    for (const node of document.querySelectorAll("[data-aria]")) node.setAttribute("aria-label", t(node.dataset.aria));
    for (const node of document.querySelectorAll("[data-placeholder]")) node.placeholder = t(node.dataset.placeholder);
  }

  // ---------------------------------------------------------------- loading

  function setBusy(busy) {
    $("body").classList.toggle("busy", busy);
    list.setAttribute("aria-busy", String(busy));
  }

  // options: path (default: the folder shown), offset, reveal (an entry to show),
  // cursor ("first" or "last"), select (the row the cursor lands on), refresh
  // (keep the selection that still exists), fallback (leave the page alone when
  // the folder cannot be read), focus (false: leave the focus where it is).
  async function load(options = {}) {
    const path = options.path === undefined ? state.path : options.path;
    const moving = path === null || path !== state.path;
    const query = moving || options.reveal ? "" : filter.value;
    const stale = loads.begin();
    resolving = false;
    clearTimeout(filterTimer);
    setBusy(true);
    const args = {
      offset: options.offset || 0, limit: PAGE_SIZE, query, hidden: state.hidden,
      folders_first: state.foldersFirst, descending: state.descending,
    };
    if (path !== null) args.path = path;
    if (options.reveal) args.reveal = options.reveal;

    let listing = null;
    let failure = null;
    try {
      listing = await bridge.tool("browse_directory", args, { stale, read: true });
    } catch (error) {
      failure = error;
    }
    if (stale()) return false;
    setBusy(false);
    // The server's own refusals have names; numbers mean it was not reached.
    if (failure && options.fallback && typeof failure.code === "string") return false;

    const before = state.listing && state.listing.entries[state.cursor];
    if (moving) selection.clear();
    if (filter.value !== query) filter.value = query;
    state.path = listing ? listing.path : path;
    state.listing = listing;
    state.error = failure;
    state.cursor = 0;
    if (listing) {
      const { entries } = listing;
      if (options.refresh) selection.retain(entries);
      const wanted = options.reveal || (options.refresh && before && before.path);
      const found = wanted ? entries.findIndex(entry => entry.path === wanted) : -1;
      if (found >= 0) state.cursor = found;
      else if (options.cursor === "last") state.cursor = Math.max(0, entries.length - 1);
      if (options.select && entries.length && (found >= 0 || !options.reveal)) selection.only(entries[state.cursor]);
    }
    say("");
    render();
    if (!options.refresh) list.scrollTop = 0;
    if (state.cursor > 0) scrollToCursor();
    if (moving && options.focus !== false && document.activeElement !== filter) list.focus({ preventScroll: true });
    if (listing) save();
    return Boolean(listing);
  }

  function goUp() {
    if (state.path === null) return;
    const { parent } = core.placeOf(state.path);
    if (parent !== null) load({ path: parent, reveal: state.path });
  }

  function goHome() {
    load({ path: null });
  }

  function refresh() {
    load({ offset: state.listing ? state.listing.offset : 0, refresh: true });
  }

  function turnPage(direction, options) {
    const { offset, limit, total } = state.listing;
    const next = offset + direction * limit;
    if (next >= 0 && next < total) load({ offset: next, ...options });
  }

  function openEntry(entry) {
    if (entry && entry.kind === "folder") load({ path: entry.path });
  }

  function setOption(name, value) {
    state[name] = value;
    renderOptions();
    load();
  }

  // ---------------------------------------------------------------- rendering

  function render() {
    renderCrumbs();
    renderOptions();
    renderRows();
    renderNotice();
    renderMeta();
    renderSelection();
  }

  function renderCrumbs() {
    const host = $("crumbs");
    host.replaceChildren();
    const { crumbs } = state.path === null ? { crumbs: [] } : core.placeOf(state.path);
    crumbs.forEach((crumb, index) => {
      if (index > 1) host.append(el("span", "crumb-gap", "/"));
      const button = el("button", "crumb", core.visible(crumb.name));
      button.type = "button";
      button.dir = "auto";
      if (index === crumbs.length - 1) button.setAttribute("aria-current", "location");
      const child = crumbs[index + 1];
      button.addEventListener("click", () => load({ path: crumb.path, reveal: child && child.path }));
      host.append(button);
    });
    host.scrollLeft = host.scrollWidth;
    $("up").disabled = crumbs.length < 2;
  }

  function renderOptions() {
    $("folders-first").setAttribute("aria-pressed", String(state.foldersFirst));
    $("show-hidden").setAttribute("aria-pressed", String(state.hidden));
    $("sort-arrow").textContent = state.descending ? "↓" : "↑";
    setLabel($("sort"), t(state.descending ? "sortAscending" : "sortDescending"));
    $("filter-clear").hidden = !filter.value;
  }

  function renderRows() {
    const rows = document.createDocumentFragment();
    (state.listing ? state.listing.entries : []).forEach((entry, index) => {
      const name = core.visible(entry.name);
      const kind = entry.link && entry.kind !== "broken" ? `${t(entry.kind)}, ${t("link")}` : t(entry.kind);
      const row = el("div", "row");
      row.id = "row-" + index;
      row.dataset.index = String(index);
      row.title = name;
      row.setAttribute("role", "option");
      row.setAttribute("aria-label", `${name}, ${kind}`);
      row.classList.toggle("dot", entry.name.startsWith("."));
      const check = el("span", "check");
      check.append(icon("check"));
      const picture = icon(entry.kind, "kind " + entry.kind);
      if (entry.link) picture.append(icon("link", "badge"));
      const label = el("span", "name", name);
      label.dir = "auto";
      row.append(check, picture, label, el("span", "col-size", formatSize(entry.size)),
        el("span", "col-modified", formatDate(entry.modified)));
      if (entry.kind === "folder") {
        const open = el("span", "open");
        open.title = t("openFolder");
        open.append(icon("right"));
        row.append(open);
      } else {
        row.append(el("span", "open-gap"));
      }
      rows.append(row);
    });
    list.replaceChildren(rows);
  }

  function renderNotice() {
    const { listing, error } = state;
    const notice = $("notice");
    const action = $("notice-action");
    notice.hidden = Boolean(listing && listing.entries.length);
    list.hidden = !notice.hidden;
    if (notice.hidden) return;
    let title = t("loading");
    let text = "";
    let act = null;
    if (error) {
      title = t("cannotOpen");
      text = reason(error);
      act = ["retry", () => load()];
    } else if (listing) {
      title = t(filter.value ? "noMatches" : "empty");
      if (listing.concealed) {
        text = t("concealed", { n: number(listing.concealed) });
        act = ["showHidden", () => setOption("hidden", true)];
      } else if (filter.value) {
        act = ["clearFilter", clearFilter];
      }
    }
    notice.classList.toggle("failed", Boolean(error));
    $("notice-title").textContent = title;
    $("notice-text").textContent = text;
    action.hidden = !act;
    if (act) {
      action.textContent = t(act[0]);
      action.onclick = act[1];
    }
  }

  function renderMeta() {
    const { listing } = state;
    const pager = $("pager");
    const parts = [];
    if (listing) {
      parts.push(t("count", { n: number(listing.total) }));
      if (listing.concealed) parts.push(t("concealed", { n: number(listing.concealed) }));
      if (listing.truncated) parts.push(t("truncated"));
    }
    $("count").textContent = parts.join(" · ");
    pager.hidden = !listing || listing.total <= listing.limit;
    if (pager.hidden) return;
    const end = listing.offset + listing.entries.length;
    $("range").textContent = t("pageRange", { from: number(listing.offset + 1), to: number(end), total: number(listing.total) });
    $("previous").disabled = listing.offset === 0;
    $("next").disabled = end >= listing.total;
  }

  function renderSelection() {
    const entries = state.listing ? state.listing.entries : [];
    for (const row of list.children) {
      const index = Number(row.dataset.index);
      const chosen = selection.has(entries[index].path);
      row.classList.toggle("selected", chosen);
      row.classList.toggle("cursor", index === state.cursor);
      row.setAttribute("aria-selected", String(chosen));
    }
    if (entries.length) list.setAttribute("aria-activedescendant", "row-" + state.cursor);
    else list.removeAttribute("aria-activedescendant");

    // What the copy buttons will copy.
    const paths = targets();
    const single = paths.length === 1;
    $("target-label").textContent = selection.size > 1 ? t("selectedCount", { n: number(selection.size) })
      : t(selection.size ? "selected" : "currentFolder");
    $("target-path").hidden = !single;
    if (single) {
      const names = core.placeOf(paths[0]).crumbs.slice(1).map(crumb => core.visible(crumb.name));
      const name = names.pop();
      $("target-folder").textContent = name === undefined ? "" : "/" + names.map(part => part + "/").join("");
      $("target-name").textContent = name === undefined ? "/" : name;
      $("target-path").title = "/" + names.concat(name === undefined ? [] : [name]).join("/");
    }
    $("clear-selection").hidden = !selection.size;
    $("copy-path").disabled = $("copy-argument").disabled = !paths.length;
  }

  function scrollToCursor() {
    const row = $("row-" + state.cursor);
    if (row) row.scrollIntoView({ block: "nearest" });
  }

  function selectionChanged() {
    say("");
    renderSelection();
  }

  // ---------------------------------------------------------------- copying

  function targets() {
    if (selection.size) return selection.paths;
    return state.path === null ? [] : [state.path];
  }

  function say(text, tone) {
    clearTimeout(feedbackTimer);
    const node = $("feedback");
    node.textContent = text;
    node.className = "feedback " + (tone || "");
    $("target").hidden = Boolean(text);
    if (text) feedbackTimer = setTimeout(() => say(""), tone === "done" ? 3000 : 9000);
  }

  async function copy(asArgument) {
    const paths = targets();
    if (!paths.length) return;
    const stale = copies.begin();
    try {
      let text;
      let control = false;
      if (asArgument) {
        if (core.tooLong(paths)) throw new core.RequestError("too_long", "");
        ({ text } = await bridge.tool("quote_paths", { paths }, { stale }));
      } else {
        const plain = core.plainPaths(paths);
        if (plain.error) throw new core.RequestError(plain.error, "");
        ({ text, control } = plain);
      }
      if (stale()) return;
      await bridge.request("ui/copy", { text }, { stale });
      if (stale()) return;
      const many = paths.length > 1;
      if (control) say(t("copiedControl"), "warning");
      else if (asArgument) say(t(many ? "copiedArguments" : "copiedArgument", { n: number(paths.length) }), "done");
      else say(t(many ? "copiedPaths" : "copiedPath", { n: number(paths.length) }), "done");
    } catch (error) {
      if (!stale()) say(t("copyFailed", { reason: reason(error) }), "failed");
    }
  }

  // ---------------------------------------------------------------- list input

  let pressed = null;  // the row of the last single click

  list.addEventListener("click", event => {
    const row = event.target.closest(".row");
    if (!row) {
      selection.clear();
      selectionChanged();
      return;
    }
    const { entries } = state.listing;
    const index = Number(row.dataset.index);
    const entry = entries[index];
    if (event.target.closest(".open")) {
      // The second click of a double click may land on the folder just opened.
      if (event.detail <= 1) openEntry(entry);
      return;
    }
    if (event.detail <= 1) pressed = row;
    if (event.target.closest(".check") || event.ctrlKey || event.metaKey) selection.toggle(entry);
    else if (event.shiftKey) selection.range(entries, index);
    else selection.only(entry);
    state.cursor = index;
    selectionChanged();
  });

  list.addEventListener("dblclick", event => {
    const row = event.target.closest(".row");
    if (!row || row !== pressed || event.target.closest(".open, .check")) return;
    if (event.ctrlKey || event.metaKey || event.shiftKey) return;
    openEntry(state.listing.entries[Number(row.dataset.index)]);
  });

  function move(delta, extend) {
    const { listing } = state;
    if (!listing || !listing.entries.length) return;
    const last = listing.entries.length - 1;
    const step = Math.abs(delta) === 1;
    // With nothing selected, the first press selects the row under the cursor.
    let next = step && !selection.size ? state.cursor : state.cursor + delta;
    if (step && !extend && next > last && listing.offset + listing.entries.length < listing.total) {
      turnPage(1, { select: true });
      return;
    }
    if (step && !extend && next < 0 && listing.offset > 0) {
      turnPage(-1, { select: true, cursor: "last" });
      return;
    }
    next = Math.max(0, Math.min(last, next));
    state.cursor = next;
    if (extend) selection.range(listing.entries, next);
    else selection.only(listing.entries[next]);
    selectionChanged();
    scrollToCursor();
  }

  // A key that belongs to an input method, such as the Enter that accepts a
  // candidate. WebKit sends that one after the composition ends, as key code 229.
  function composing(event) {
    return event.isComposing || event.keyCode === 229;
  }

  document.addEventListener("keydown", event => {
    if (composing(event) || event.defaultPrevented) return;
    const command = (event.ctrlKey || event.metaKey) && !event.altKey;
    const target = event.target instanceof Element ? event.target : document.body;
    const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
    const entries = state.listing ? state.listing.entries : [];
    let action = null;

    if (command && key === "l") action = openEdit;
    else if (command && key === "f") action = () => { filter.focus(); filter.select(); };
    else if (command && key === "r" && !event.shiftKey || key === "F5") action = refresh;
    else if (event.altKey && key === "ArrowUp") action = goUp;
    else if (event.altKey && key === "Home") action = goHome;
    else if (target.closest("input")) return;
    else if (command && key === "c") {
      if (!event.shiftKey && String(window.getSelection())) return;  // text the user marked
      action = () => copy(event.shiftKey);
    } else if (command && key === "a") {
      action = () => { selection.all(entries); selectionChanged(); };
    } else if (command || event.altKey) return;
    else if (key === "ArrowDown") action = () => move(1, event.shiftKey);
    else if (key === "ArrowUp") action = () => move(-1, event.shiftKey);
    else if (key === "PageDown") action = () => move(10, event.shiftKey);
    else if (key === "PageUp") action = () => move(-10, event.shiftKey);
    else if (key === "Home") action = () => move(-Infinity, event.shiftKey);
    else if (key === "End") action = () => move(Infinity, event.shiftKey);
    else if (key === "Backspace") action = goUp;
    else if (key === "/") action = () => filter.focus();
    else if (key === "Escape") action = () => { selection.clear(); selectionChanged(); };
    else if (target.closest("button")) return;  // Enter and Space press the button
    else if (key === "Enter") {
      // Held down in the path field, Enter repeats here once the list has the focus.
      if (!event.repeat) action = () => openEntry(entries[state.cursor]);
    }
    else if (key === " " && entries.length) {
      action = () => { selection.toggle(entries[state.cursor]); selectionChanged(); };
    }
    if (!action) return;
    event.preventDefault();
    action();
  });

  // ---------------------------------------------------------------- filter

  function filterSoon() {
    $("filter-clear").hidden = !filter.value;
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => load(), 180);
  }

  function clearFilter() {
    filter.value = "";
    filter.focus();
    load();
  }

  filter.addEventListener("input", event => { if (!event.isComposing) filterSoon(); });
  filter.addEventListener("compositionend", filterSoon);
  filter.addEventListener("keydown", event => {
    if (composing(event)) return;
    if (event.key === "Enter" || event.key === "ArrowDown") {
      event.preventDefault();
      load({ select: true }).then(shown => { if (shown && document.activeElement === filter) list.focus(); });
    } else if (event.key === "Escape") {
      event.preventDefault();
      if (filter.value) clearFilter();
      else list.focus();
    }
  });

  // ---------------------------------------------------------------- typed path

  function openEdit() {
    $("path-form").hidden = false;
    $("crumbs").hidden = true;
    $("edit").setAttribute("aria-pressed", "true");
    pathInput.value = state.path !== null && state.path.startsWith("/") ? state.path : "";
    editedFrom = pathInput.value;  // read back: the field drops line breaks
    showPathError("");
    pathInput.focus();
    pathInput.select();
  }

  function closeEdit() {
    if (resolving) {
      loads.begin();
      resolving = false;
      setBusy(false);
    }
    $("path-form").hidden = true;
    $("crumbs").hidden = false;
    $("edit").setAttribute("aria-pressed", "false");
    showPathError("");
    list.focus({ preventScroll: true });
  }

  function showPathError(text) {
    $("path-error").textContent = text;
    $("path-error").hidden = !text;
    pathInput.setAttribute("aria-invalid", String(Boolean(text)));
  }

  async function submitPath() {
    const typed = pathInput.value;
    if (!typed || typed === editedFrom) {
      closeEdit();
      return;
    }
    const stale = loads.begin();
    resolving = true;
    setBusy(true);
    showPathError("");
    const args = { text: typed };
    if (state.path !== null) args.base = state.path;
    try {
      const found = await bridge.tool("resolve_path", args, { stale, read: true });
      if (stale()) return;
      resolving = false;
      closeEdit();
      if (found.hidden) state.hidden = true;
      load({ path: found.folder, reveal: found.reveal, select: Boolean(found.reveal) });
    } catch (error) {
      if (stale()) return;
      resolving = false;
      setBusy(false);
      showPathError(reason(error));
      pathInput.focus();
    }
  }

  // Not a form: the sandbox blocks submitting one before any event is sent.
  $("path-go").addEventListener("click", () => submitPath());
  pathInput.addEventListener("input", () => showPathError(""));
  pathInput.addEventListener("keydown", event => {
    if (composing(event)) return;
    if (event.key === "Enter") {
      event.preventDefault();
      if (!event.repeat) submitPath();
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeEdit();
    }
  });

  // ---------------------------------------------------------------- buttons

  $("up").addEventListener("click", goUp);
  $("home").addEventListener("click", goHome);
  $("refresh").addEventListener("click", refresh);
  $("edit").addEventListener("click", () => ($("path-form").hidden ? openEdit() : closeEdit()));
  $("filter-clear").addEventListener("click", clearFilter);
  $("folders-first").addEventListener("click", () => setOption("foldersFirst", !state.foldersFirst));
  $("show-hidden").addEventListener("click", () => setOption("hidden", !state.hidden));
  $("sort").addEventListener("click", () => setOption("descending", !state.descending));
  $("previous").addEventListener("click", () => turnPage(-1));
  $("next").addEventListener("click", () => turnPage(1));
  $("clear-selection").addEventListener("click", () => {
    selection.clear();
    selectionChanged();
    list.focus({ preventScroll: true });
  });
  $("copy-path").addEventListener("click", () => copy(false));
  $("copy-argument").addEventListener("click", () => copy(true));

  // ---------------------------------------------------------------- start

  async function start() {
    decorate();
    render();
    let init;
    try {
      init = await bridge.request("ui/initialize", { protocolVersion: 1 });
    } catch (error) {
      $("notice-title").textContent = t("err_start", { reason: error.message });
      return;
    }
    ({ tag, strings } = pick(init.locale));
    dates = new Intl.DateTimeFormat(tag, { dateStyle: "medium", timeStyle: "short" });
    document.documentElement.dataset.presentation = init.presentation === "floating" ? "floating" : "page";
    applyTheme(init.theme);
    decorate();
    const saved = init.state && typeof init.state === "object" ? init.state : {};
    state.hidden = saved.hidden === true;
    state.foldersFirst = saved.foldersFirst !== false;
    state.descending = saved.descending === true;
    render();
    // The panel opens beside a terminal, so opening it does not take the focus.
    if (typeof saved.path === "string") {
      const opened = await load({ path: saved.path, fallback: true, focus: false });
      if (opened || state.path !== null) return;
    }
    await load({ path: null, focus: false });
  }

  start();
})();
