import { $, el, icon, t } from "./ui.js";

const limits = { name: 128, size: 72, path: 104, modified: 130 };
const fields = Object.keys(limits);
const clamp = (key, width) => Math.max(limits[key], Math.min(780, Math.round(width)));

export function restoreColumns(state) {
  const valid = Array.isArray(state.order) && state.order.length === fields.length &&
    fields.every(key => state.order.includes(key));
  return {
    order: valid ? state.order : fields,
    widths: Object.fromEntries(fields.filter(key => Number.isFinite(state.widths?.[key]))
      .map(key => [key, clamp(key, state.widths[key])])),
    sort: fields.includes(state.sort) ? state.sort : "name", desc: state.desc === true,
  };
}

// Crossing a neighbour's midpoint moves it into the gap. Always measure from
// pointer-down, not from the neighbouring cells while they are animating.
export function displacement(keys, widths, from, dx) {
  const step = Math.sign(dx);
  const shifts = { [keys[from]]: dx };
  let to = from, moved = 0;
  for (let i = from + step; step && keys[i]; i += step) {
    if (Math.abs(dx) < moved + widths[i] / 2) break;
    moved += widths[i];
    shifts[keys[i]] = -step * widths[from];
    to = i;
  }
  return { to, shifts };
}

export function setupColumns(prefs, sort, save) {
  const grid = $("grid"), head = $("head");
  const rtl = document.dir === "rtl" ? -1 : 1;
  let visible = [];

  function measure() {
    const width = $("viewport").clientWidth;
    const keys = prefs.order.filter(key => key === "name" || key === "path" ||
      (key === "size" && width >= 485) || (key === "modified" && width >= 700));
    const sizes = {
      name: width < 485 ? limits.name : 165, size: width < 700 ? 78 : 92,
      path: limits.path, modified: 155, ...prefs.widths,
    };
    const flex = { name: width < 485 ? 1 : 1.15, path: 1.6 };
    const columns = keys.map(key => flex[key] && !prefs.widths[key] ?
      `minmax(${sizes[key]}px, ${flex[key]}fr)` : sizes[key] + "px");
    const minimum = keys.reduce((sum, key) => sum + sizes[key], 36);
    grid.style.setProperty("--minimum", minimum + "px");
    grid.style.setProperty("--columns", [...columns, "36px"].join(" "));
    if (keys.join() === visible.join()) return;
    visible = keys;
    for (const key of fields) {
      grid.style.setProperty("--order-" + key, keys.indexOf(key) + 1);
      grid.style.setProperty("--show-" + key, keys.includes(key) ? "flex" : "none");
    }
    render();
  }

  function reorder(from, to) {
    const next = [...visible];
    next.splice(to, 0, ...next.splice(from, 1));
    prefs.order = prefs.order.map(key => visible.includes(key) ? next.shift() : key);
    const focus = visible[from];
    measure();
    head.querySelector("." + focus + " button").focus({ preventScroll: true });
    save();
  }

  function begin(event, key, resizing) {
    if (event.button !== 0 || !event.isPrimary) return;
    const cell = event.currentTarget;
    const start = event.clientX;
    const from = visible.indexOf(key);
    const widths = visible.map(id => head.querySelector("." + id).getBoundingClientRect().width);
    const old = prefs.widths[key];
    const pointer = event.pointerId;
    let dragging = false, to = from;
    event.target.setPointerCapture(pointer);
    cell.onpointermove = e => {
      if (e.pointerId !== pointer) return;
      const dx = (e.clientX - start) * rtl;
      if (resizing) {
        prefs.widths[key] = clamp(key, widths[from] + dx);
        measure();
        return;
      }
      if (!dragging && Math.abs(dx) < 5) return;
      dragging = true;
      grid.dataset.drag = key;
      const movement = displacement(visible, widths, from, dx);
      to = movement.to;
      for (const id of visible) grid.style.setProperty("--move-" + id, (movement.shifts[id] || 0) * rtl + "px");
    };
    cell.onlostpointercapture = cell.onpointercancel = cell.onpointerup = e => {
      if (e.pointerId !== pointer) return;
      cell.onpointermove = cell.onpointerup = cell.onlostpointercapture = cell.onpointercancel = null;
      const end = e.type === "pointerup";
      if (resizing) {
        if (!end) {
          if (old) prefs.widths[key] = old;
          else delete prefs.widths[key];
          measure();
        } else save();
      } else if (dragging) {
        delete grid.dataset.drag;
        for (const id of visible) grid.style.removeProperty("--move-" + id);
        if (end && from !== to) reorder(from, to);
      } else if (end) sort(key);
    };
  }

  function render() {
    head.replaceChildren();
    for (const [index, key] of visible.entries()) {
      const cell = el("div", key);
      cell.setAttribute("role", "columnheader");
      const title = el("button", "", t(key));
      if (prefs.sort === key) {
        cell.setAttribute("aria-sort", prefs.desc ? "descending" : "ascending");
        const arrow = icon("down");
        if (!prefs.desc) arrow.style.transform = "rotate(180deg)";
        title.append(arrow);
      }
      title.onclick = event => { if (!event.detail) sort(key); };
      title.onkeydown = event => {
        if (!event.altKey || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
        event.preventDefault();
        const target = index + (event.key === "ArrowRight" ? rtl : -rtl);
        if (visible[target]) reorder(index, target);
      };
      const handle = el("span", "handle");
      handle.ondblclick = () => { delete prefs.widths[key]; measure(); save(); };
      cell.onpointerdown = e => begin(e, key, e.target === handle);
      cell.tabIndex = -1;
      cell.append(title, handle);
      head.append(cell);
    }
  }
  new ResizeObserver(measure).observe($("viewport"));
  measure();
  return render;
}
