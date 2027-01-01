import { $, button, call, el, icon, initialize, label, mac, request, shortcut, t } from "./ui.js";
import { closeMenu, menuShortcut, showMenu } from "./menu.js";
import { restoreColumns, setupColumns } from "./columns.js";

const viewport = $("viewport"), search = $("search"), address = $("address");
const back = [], forward = [], selected = new Set();
let folder, prefs, renderHead, active, rangeStart, edit, dateTime;
let clipboard = [], writing = false, loading = false, serial = 0, searchTimer, statusTimer;

const busy = () => loading || writing;
const join = (path, name) => (path === "/" ? "" : path) + "/" + name;
const parentPath = path => path.slice(0, path.lastIndexOf("/")) || "/";
const target = () => selected.size === 1 ? active : folder;
const hasControls = text => /[\x00-\x1f\x7f]/u.test(text);
const display = text => text.replace(/[\x00-\x1f\x7f]/gu, ch => "\\x" + ch.charCodeAt(0).toString(16).padStart(2, "0"));

function bashPath(item) {
  if (item.argument) return item.argument;
  const path = item.path;
  if (/^[\p{L}\p{M}\p{N}/._-]+$/u.test(path)) return path;
  if (hasControls(path)) {
    return "$'" + path.replace(/['\\\x00-\x1f\x7f]/gu, ch =>
      ch === "'" || ch === "\\" ? "\\" + ch : display(ch)) + "'";
  }
  return "'" + path.replaceAll("'", "'\\''") + "'";
}

function describeSize(bytes) {
  if (bytes == null) return "—";
  const n = Math.min(4, Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)));
  return (bytes / 1024 ** n).toFixed(n ? 1 : 0) + " " + ["B", "KB", "MB", "GB", "TB"][n];
}

function fileIcon(item) {
  if (item.kind !== "file") return item.kind;
  if (/\.(js|jsx|py|ts|css|go|rs|c|sh|html|json|toml|yaml)$/i.test(item.name)) return "code";
  if (/\.(jpe?g|png|gif|svg|webp|heic)$/i.test(item.name)) return "image";
  return "file";
}

function save() {
  if (!folder) return;
  request("ui/setState", { state: { ...prefs, path: folder.path } }).catch(() => {});
}

function status(text, error = false, transient = true) {
  clearTimeout(statusTimer);
  const node = $("status");
  node.classList.toggle("error", error);
  node.textContent = text;
  node.title = text;
  if (transient) statusTimer = setTimeout(updateStatus, error ? 5000 : 2200);
}

function updateStatus() {
  const count = folder?.total || 0;
  status(loading ? t("reading") : selected.size ? t("selected", selected.size) : t("summary", count), false, false);
}

function report(error) {
  const message = t(error.message) === error.message ? t("failed") : t(error.message);
  status(message, true);
  request("ui/notify", { message, tone: "error" }).catch(() => {});
}

function pathLabel(code, path) {
  const split = path.lastIndexOf("/");
  const prefix = el("span", "", display(path.slice(0, split)));
  const leaf = el("span", "", display(path.slice(split)));
  code.replaceChildren(prefix, leaf);
}

function controls() {
  const locked = busy() || Boolean(edit);
  viewport.setAttribute("aria-busy", String(busy()));
  $("back").disabled = locked || !back.length;
  $("forward").disabled = locked || !forward.length;
  $("up").disabled = locked || !folder || folder.path === "/";
  $("mkdir").disabled = locked || !folder?.writable;
  $("refresh").disabled = locked;
  $("hidden").disabled = locked;
  $("hidden").setAttribute("aria-pressed", String(prefs.hidden));
  $("places").disabled = locked || !folder;
  $("paste").hidden = !clipboard.length;
  $("paste").disabled = locked || !canPaste();
  search.disabled = writing || Boolean(edit);
  const item = target();
  $("copyPath").disabled = locked || !item || selected.size > 1;
  $("bash").disabled = locked || !item;
  $("copyPath").hidden = selected.size > 1;
  if (item) pathLabel($("copyPath").querySelector("code"), item.path);
  label($("copyPath"), item ? t("copyPath") + " · " + display(item.path) : t("copyPath"));
}

function select(item, event = {}) {
  if (busy() || edit) return;
  const toggle = event.ctrlKey || event.metaKey;
  if (event.shiftKey && rangeStart) {
    const a = folder.items.indexOf(rangeStart), b = folder.items.indexOf(item);
    if (!toggle) selected.clear();
    for (const row of folder.items.slice(Math.min(a, b), Math.max(a, b) + 1)) selected.add(row);
  } else {
    if (!toggle) selected.clear();
    if (item && selected.has(item)) selected.delete(item);
    else if (item) selected.add(item);
    rangeStart = item;
  }
  active = selected.has(item) ? item : [...selected].at(-1);
  paintSelection();
}

function paintSelection() {
  for (const item of folder.items) {
    item.row.setAttribute("aria-selected", String(selected.has(item)));
    item.row.classList.toggle("current", active === item);
  }
  if (active) viewport.setAttribute("aria-activedescendant", active.row.id);
  else viewport.removeAttribute("aria-activedescendant");
  controls();
  updateStatus();
}

function crumbs() {
  const node = $("crumbs");
  node.replaceChildren();
  let path = "";
  for (const part of folder.path.split("/")) {
    if (!part && path) continue;
    path = part ? join(path, part) : "/";
    const here = path;
    const current = path === folder.path;
    const crumb = el("button", current ? "current" : "", display(part || "/"));
    crumb.title = display(path);
    crumb.onclick = current ? editAddress : () => load(here);
    if (part) node.append(icon("forward"));
    node.append(crumb);
  }
  node.scrollLeft = node.scrollWidth;
}

function editAddress() {
  if (busy() || edit || !folder) return;
  $("crumbs").hidden = true;
  address.hidden = false;
  address.value = folder.path;
  address.select();
}

function showLocations() {
  const items = [
    ["folder", t("home"), () => load(folder.home)],
    ["folder", t("root"), () => load("/")],
    ...folder.shares.map(path => ["folder", path, () => load(path)]),
    null, ["rename", t("path"), editAddress, shortcut("L")],
  ];
  showMenu(items, $("places"));
}

function makeRow(item, index) {
  const row = el("div", "row");
  row.id = "entry-" + index;
  row.setAttribute("role", "row");
  item.row = row;
  item.path = join(folder.path, item.name);
  const name = el("div", "name");
  const title = el("bdi", "", display(item.name));
  name.title = title.textContent;
  const caption = el("span", "caption");
  caption.append(title);
  if (item.size != null) caption.append(el("small", "", describeSize(item.size)));
  name.append(icon(fileIcon(item)), caption);
  if (item.kind === "folder") {
    name.append(button("forward", t("open"), () => load(item.path)));
    name.ondblclick = () => load(item.path);
  }
  const size = el("div", "size", describeSize(item.size));
  const path = el("div", "path");
  const copy = button("copy", t("copyPath") + " · " + display(item.path), () => copyPath(item));
  const code = el("code");
  pathLabel(code, item.path);
  code.dir = "ltr";
  copy.prepend(code);
  path.append(copy);
  const modified = el("div", "modified", item.modified == null ? "—" : dateTime.format(item.modified));
  const more = button("more", t("actions") + " · " + title.textContent, () => actions(item, more));
  more.className = "dots";
  more.setAttribute("aria-haspopup", "menu");
  for (const cell of [name, size, path, modified]) {
    cell.setAttribute("role", "gridcell");
    row.append(cell);
  }
  row.append(more);
  row.onclick = event => {
    if (event.target.closest("button,input")) return;
    viewport.focus({ preventScroll: true });
    select(item, event);
  };
  row.oncontextmenu = event => {
    event.preventDefault();
    event.stopPropagation();
    actions(item, null, event);
  };
  return row;
}

function empty(message, canRetry = false) {
  $("empty").hidden = !message;
  $("notice").textContent = message || "";
  $("retry").hidden = !canRetry;
}

function render(previousCount = 0) {
  if (!previousCount) $("rows").replaceChildren();
  const batch = document.createDocumentFragment();
  for (let i = previousCount; i < folder.items.length; i++) batch.append(makeRow(folder.items[i], i));
  $("rows").append(batch);
  empty(folder.items.length ? "" : t(search.value ? "noMatch" : "empty"));
  $("more").hidden = folder.items.length >= folder.total;
  $("more").textContent = t("more") + " · " + folder.items.length + " / " + folder.total;
  paintSelection();
}

async function load(path = folder?.path, options = {}) {
  if (writing || edit) return;
  const ticket = ++serial;
  const navigating = folder && path !== folder.path;
  const query = navigating ? "" : search.value;
  const offset = options.append ? folder.items.length : 0;
  clearTimeout(searchTimer);
  closeMenu(false);
  loading = true;
  controls();
  if (!folder) empty(t("reading"));
  try {
    const result = await call("list_folder", {
      path: path || "", query, hidden: prefs.hidden, sort: prefs.sort, desc: prefs.desc, offset,
    });
    if (ticket !== serial) return;
    if (navigating && result.path !== folder.path) {
      if (options.history === "back") { forward.push(folder.path); back.pop(); }
      else {
        back.push(folder.path);
        if (options.history === "forward") forward.pop();
        else forward.length = 0;
      }
      search.value = "";
    }
    if (offset) {
      if (result.stamp !== folder.stamp || result.listing !== folder.listing) return load(path);
      result.items = folder.items.concat(result.items);
    } else {
      active = rangeStart = null;
      selected.clear();
      viewport.scrollTop = 0;
    }
    folder = result;
    render(offset);
    crumbs();
    save();
    if (navigating || options.focus) viewport.focus({ preventScroll: true });
    if (options.pick) {
      const item = folder.items.find(i => i.name === options.pick);
      if (item) {
        active = rangeStart = item;
        selected.add(item);
        paintSelection();
        item.row.scrollIntoView({ block: "nearest" });
      }
    }
  } catch (error) {
    if (ticket !== serial) return;
    if (!folder && path) return load("");
    if (!folder) empty(t("offline"), true);
    report(error);
  } finally {
    if (ticket === serial) {
      loading = false;
      controls();
      if (!$("status").classList.contains("error")) updateStatus();
    }
  }
}

async function copyPath(item, bash = false) {
  if (!item || busy() || edit) return;
  const items = bash && selected.size > 1 ? folder.items.filter(row => selected.has(row)) : [item];
  const text = items.map(row => bash || row.argument || hasControls(row.path) ?
    bashPath(row) : row.path).join(" ");
  try {
    await request("ui/copy", { text });
    clipboard = [];
    if (item.row && items.length === 1 && folder.items.includes(item)) select(item);
    controls();
    status(t("copied"));
  } catch {
    clipboard = [];
    controls();
    report(new Error("clipboard"));
  }
}

function canCopy() {
  return selected.size > 0 && [...selected].every(item =>
    item.stamp && (item.kind !== "folder" || folder.canRename));
}

function canPaste(dest = folder) {
  return clipboard.length && dest?.stamp && folder.writable &&
    (folder.canRename || clipboard.every(item => item.kind === "file"));
}

function stage() {
  if (busy() || edit || !selected.size) return;
  if (!canCopy()) {
    clipboard = [];
    controls();
    status(t("unsupported"), true);
    return;
  }
  clipboard = [...selected].map(({ path, stamp, kind }) => ({ path, stamp, kind }));
  controls();
  status(t("staged", clipboard.length));
}

function pasteShortcut() {
  if (!menuShortcut("V")) paste();
}

async function paste(dest = folder) {
  if (busy() || edit || !canPaste(dest)) return;
  writing = true;
  controls();
  let count = 0, created, failure;
  try {
    for (const { path, stamp } of clipboard) {
      created = await call("copy_entry", {
        path, stamp, directory: dest.path, directoryStamp: dest.stamp,
      });
      count++;
    }
  } catch (error) {
    failure = error;
    clipboard = clipboard.slice(count);
  } finally {
    writing = false;
    await load(folder.path, { focus: true, pick: dest === folder ? created?.name : dest.name });
    if (failure) report(failure);
    else status(t("pasted", count));
  }
}

function startEdit(item) {
  if (!folder?.writable || edit || busy() || (item && (!item.stamp || !folder.canRename))) return;
  const container = el("div", "editor");
  const input = el("input");
  label(input, t(item ? "rename" : "mkdir"));
  // Text inputs strip line breaks. Escape them and literal backslashes only
  // for multiline names, leaving normal filenames untouched.
  const initial = item ? item.name : t("mkdir");
  const multiline = /[\r\n]/.test(initial);
  input.value = multiline ?
    initial.replaceAll("\\", "\\\\").replaceAll("\r", "\\r").replaceAll("\n", "\\n") : initial;
  input.spellcheck = false;
  const finish = () => {
    container.remove();
    if (item) item.row.hidden = false;
    if (!folder.items.length) empty(t(search.value ? "noMatch" : "empty"));
    edit = null;
    controls();
    viewport.focus({ preventScroll: true });
  };
  const cancel = () => { if (!writing) finish(); };
  const submit = async () => {
    if (writing) return;
    const name = multiline ? input.value.replace(/\\([\\rn])/g,
      (_, ch) => ch === "r" ? "\r" : ch === "n" ? "\n" : "\\") : input.value;
    if (!name || name === "." || name === ".." || name.includes("/")) {
      report(new Error("invalid"));
      input.focus();
      return;
    }
    if (item && name === item.name) return finish();
    writing = input.disabled = true;
    controls();
    try {
      if (item) await call("rename_entry", { path: item.path, stamp: item.stamp, name });
      else await call("new_folder", { directory: folder.path, directoryStamp: folder.stamp, name });
    } catch (error) {
      writing = input.disabled = false;
      controls();
      report(error);
      input.focus();
      return;
    }
    writing = false;
    finish();
    search.value = "";
    if (name.startsWith(".")) prefs.hidden = true;
    await load(folder.path, { pick: name });
  };
  edit = container;
  controls();
  container.append(icon(item ? fileIcon(item) : "folder"), input,
    button("done", t(item ? "rename" : "mkdir"), submit), button("close", t("cancel"), cancel));
  if (item) {
    item.row.before(container);
    item.row.hidden = true;
  } else {
    empty("");
    $("rows").prepend(container);
  }
  input.onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === "Enter") submit();
    if (e.key === "Escape") cancel();
  };
  container.scrollIntoView({ block: "nearest", inline: "nearest" });
  input.focus();
  const dot = item?.kind === "file" && input.value.lastIndexOf(".");
  input.setSelectionRange(0, dot > 0 ? dot : input.value.length);
}

function actions(item, trigger, point) {
  if (!folder || edit || busy()) return;
  if (!item || !selected.has(item)) select(item);
  const single = selected.size <= 1;
  const open = single && item?.kind === "folder";
  const current = item || folder;
  const destination = open ? item : folder;
  showMenu([
    open && ["folder", t("open"), () => load(item.path)],
    item ? ["copy", t("copy"), stage, shortcut("C"), !canCopy()] : false,
    ["paste", t(open ? "pasteIn" : "paste"), () => paste(destination), shortcut("V"), !canPaste(destination)],
    null,
    single && !current.argument && !hasControls(current.path) &&
      ["copy", t("copyPath"), () => copyPath(current)],
    ["bash", t("bash"), () => copyPath(current, true)],
    null,
    Boolean(item && single) && ["rename", t("rename"), () => startEdit(item), mac ? "↵" : "F2",
      !item.stamp || !folder.writable || !folder.canRename],
    ["mkdir", t("mkdir"), () => startEdit(), undefined, !folder.writable],
    ["refresh", t("refresh"), () => load()],
  ], trigger, point);
}

function keyboard(event) {
  if (event.defaultPrevented || event.isComposing || event.target.closest?.("input") || edit) return;
  const key = event.key;
  const command = event.ctrlKey || event.metaKey;
  if (command && !event.altKey && key.toLowerCase() === "v") {
    event.preventDefault();
    if (!event.repeat && !busy()) pasteShortcut();
    return;
  }
  if (busy() || event.target.closest?.("#menu")) return;
  let act;
  if (command && !event.altKey) {
    act = {
      a: () => {
        folder.items.forEach(item => selected.add(item));
        active = rangeStart = folder.items[0];
        paintSelection();
      },
      c: stage, l: editAddress,
      f: () => { search.focus(); search.select(); },
      ".": () => $("hidden").click(),
      ArrowUp: () => $("up").click(),
      ArrowDown: () => { if (active?.kind === "folder") load(active.path); },
    }[key.length === 1 ? key.toLowerCase() : key];
  } else if (event.altKey) {
    if (key === "ArrowLeft") act = () => $("back").click();
    if (key === "ArrowRight") act = () => $("forward").click();
    if (key === "ArrowUp") act = () => $("up").click();
  } else if (event.target === viewport || event.target === document.body || event.target.matches(".dots")) {
    const rows = folder.items, current = rows.indexOf(active);
    const next = { ArrowUp: current < 0 ? rows.length - 1 : current - 1,
      ArrowDown: current + 1, Home: 0, End: rows.length - 1 }[key];
    if (next !== undefined && rows.length) act = () => {
      const row = rows[Math.max(0, Math.min(rows.length - 1, next))];
      select(row, event);
      row.row.scrollIntoView({ block: "nearest" });
    };
    if (key === "Enter" && active && !event.target.matches(".dots")) act = () => {
      if (active.kind === "folder") load(active.path);
      else if (mac && active.stamp) startEdit(active);
      else copyPath(active);
    };
    if (key === "F2" && selected.size === 1) act = () => startEdit(active);
    if (key === "Backspace") act = () => $("up").click();
    if (key === "Escape") act = () => select(null);
    if (key === "ContextMenu" || (event.shiftKey && key === "F10"))
      act = () => actions(active, active?.row.querySelector(".dots"), { x: 16, y: 84 });
  }
  if (act && folder) {
    event.preventDefault();
    act();
  }
}

async function start() {
  const state = await initialize();
  dateTime = new Intl.DateTimeFormat(document.documentElement.lang,
    { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  prefs = { ...restoreColumns(state), hidden: state.hidden === true };
  label(viewport, t("files"));
  label(address, t("path"));
  label(search, t("search"));
  label($("bash"), t("bash"));
  search.placeholder = t("search");
  $("searchBox").prepend(icon("search"));
  $("copyPath").prepend(icon("folder"));
  $("bash").prepend(icon("bash"));
  for (const node of document.querySelectorAll("[data-icon]")) {
    label(node, t(node.id));
    node.append(icon(node.dataset.icon));
  }
  $("places").append(icon("down"));
  $("back").onclick = () => load(back.at(-1), { history: "back" });
  $("forward").onclick = () => load(forward.at(-1), { history: "forward" });
  $("up").onclick = () => load(parentPath(folder.path));
  $("refresh").onclick = () => load();
  $("places").onclick = showLocations;
  $("hidden").onclick = () => { prefs.hidden = !prefs.hidden; load(); };
  $("mkdir").onclick = () => startEdit();
  $("paste").onclick = () => paste();
  $("bash").onclick = () => copyPath(target(), true);
  $("copyPath").onclick = () => copyPath(target());
  $("more").onclick = () => { if (!busy()) load(folder.path, { append: true }); };
  $("retry").textContent = t("retry");
  $("retry").onclick = () => load();
  search.oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(), 150);
  };
  search.onkeydown = event => {
    if (event.key === "Escape") {
      search.value = "";
      load(undefined, { focus: true });
    }
    if (event.key === "Enter" && !event.isComposing) load(undefined, { focus: true });
  };
  address.onblur = () => {
    address.hidden = true;
    $("crumbs").hidden = false;
  };
  address.onkeydown = event => {
    if (event.key === "Escape") viewport.focus();
    if (event.key !== "Enter" || event.isComposing) return;
    const path = address.value.replace(/^~(?=\/|$)/, () => folder.home);
    viewport.focus();
    load(path.startsWith("/") ? path : join(folder.path, path));
  };
  renderHead = setupColumns(prefs, key => {
    if (busy() || edit) return;
    prefs.desc = prefs.sort === key && !prefs.desc;
    prefs.sort = key;
    renderHead();
    load();
  }, save);

  viewport.oncontextmenu = event => {
    if (event.target.closest("input")) return;
    event.preventDefault();
    actions(null, null, event);
  };
  viewport.onclick = e => {
    if (!e.target.closest(".row,button,input,#head") && folder) select(null);
  };
  document.addEventListener("keydown", keyboard);
  for (const action of ["copy", "paste", "cut"]) {
    document.addEventListener(action, event => {
      if (event.target.closest?.("input")) return;
      event.preventDefault();
      if (action === "copy") stage();
      if (action === "paste") pasteShortcut();
    });
  }
  await load(state.path);
}

start().catch(report);
