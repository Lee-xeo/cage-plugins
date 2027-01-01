import { $, el, icon, shortcut } from "./ui.js";

const menu = $("menu");
let anchor;

// An open menu owns the shortcut, even when its command is disabled.
export function menuShortcut(key) {
  if (menu.hidden) return false;
  menu.querySelector('[data-shortcut="' + shortcut(key) + '"]')?.click();
  return true;
}

export function closeMenu(restore = true) {
  if (menu.hidden) return;
  menu.hidden = true;
  anchor?.setAttribute("aria-expanded", "false");
  if (restore) (anchor || $("viewport")).focus({ preventScroll: true });
  anchor = null;
}

export function showMenu(items, trigger, point) {
  const toggle = !menu.hidden && anchor && anchor === trigger;
  closeMenu(false);
  if (toggle) return;
  anchor = trigger;
  anchor?.setAttribute("aria-expanded", "true");
  menu.replaceChildren();
  for (const entry of items) {
    if (entry === false) continue;
    if (!entry) {
      menu.append(el("hr"));
      continue;
    }
    const [symbol, text, action, hint, disabled] = entry;
    const row = el("button");
    row.type = "button";
    row.disabled = Boolean(disabled);
    row.setAttribute("role", "menuitem");
    const caption = el("bdi", "", text);
    row.append(icon(symbol), caption);
    row.title = text;
    if (hint) {
      row.dataset.shortcut = hint;
      row.append(el("kbd", "", hint));
    }
    row.onclick = () => { closeMenu(); action(); };
    menu.append(row);
  }
  const box = trigger?.getBoundingClientRect();
  menu.hidden = false;
  const { offsetWidth: width, offsetHeight: height } = menu;
  const left = point ? point.x : box.left;
  const top = point ? point.y : box.bottom + 3;
  menu.style.left = Math.max(5, Math.min(left, innerWidth - width - 5)) + "px";
  menu.style.top = Math.max(5, Math.min(top, innerHeight - height - 5)) + "px";
  menu.scrollTop = 0;
  menu.querySelector("button:enabled")?.focus({ preventScroll: true });
}

menu.onkeydown = event => {
  const rows = [...menu.querySelectorAll("button:enabled")];
  const i = rows.indexOf(document.activeElement);
  const target = { Home: 0, End: rows.length - 1, ArrowDown: i + 1, ArrowUp: i - 1 }[event.key];
  if (event.key === "Escape" || event.key === "Tab") closeMenu();
  else if (target !== undefined) rows[(target + rows.length) % rows.length]?.focus();
  else return;
  event.stopPropagation();
  event.preventDefault();
};
document.addEventListener("pointerdown", event => {
  if (!menu.contains(event.target) && !anchor?.contains(event.target)) closeMenu(false);
}, true);
window.addEventListener("blur", () => closeMenu(false));
window.addEventListener("resize", () => closeMenu(false));
$("viewport").addEventListener("scroll", () => closeMenu(false));
