#!/usr/bin/env python3
"""Stdlib-only MCP server for AutoCAD drafting inside the active project folder.

All model-facing paths are strictly constrained to relative paths inside
PROJECT_DIR, and all model-facing outputs are sanitized to avoid leaking
local filesystem paths, usernames, hostnames, or OS details.
"""

from __future__ import annotations

import base64
import getpass
import glob
import hashlib
import html
import json
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any

SERVER_NAME = "autocad"
SERVER_VERSION = "0.1.0"
MAX_TEXT_CHARS = 20000
MAX_UNDO_SNAPSHOTS = 20

PROJECT_DIR_RAW = Path(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].strip() else Path.cwd()
PROJECT_DIR = PROJECT_DIR_RAW.resolve()
WORK = Path.home() / ".autocad-bridge"
HISTORY_DIR = WORK / "history"

_LOCK = threading.Lock()
_ACTIVE_DWG: Path | None = None

# Standard AutoCAD Color Index (ACI) palette on dark CAD canvas
_ACI_HEX: dict[int, str] = {
    1: "#FF4D4F",
    2: "#FADB14",
    3: "#52C41A",
    4: "#13C2C2",
    5: "#4096FF",
    6: "#EB2F96",
    7: "#F0F4F8",
    8: "#8C95A6",
    9: "#C2CAD6",
    10: "#FF4D4F",
    30: "#FA8C16",
    40: "#FAAD14",
    50: "#FADB14",
    70: "#A0D911",
    90: "#52C41A",
    130: "#13C2C2",
    150: "#1677FF",
    170: "#2F54EB",
    210: "#722ED1",
    230: "#EB2F96",
    250: "#434A57",
    251: "#5C6473",
    252: "#788294",
    253: "#9AA3B5",
    254: "#C4CBD6",
    255: "#FFFFFF",
}


def _app_path_setting() -> str:
    return (os.environ.get("AUTOCAD_APP_PATH") or "/Applications/Autodesk/AutoCAD 2027/AutoCAD 2027.app").strip()


def _bundle_id() -> str:
    return (os.environ.get("AUTOCAD_BUNDLE_ID") or "com.autodesk.AutoCAD2027").strip()


def _dwg_format() -> str:
    fmt = (os.environ.get("AUTOCAD_DWG_FORMAT") or "2018").strip()
    if fmt not in ("2018", "2013", "2010", "2007", "2004", "2000"):
        return "2018"
    return fmt


# ---------------------------------------------------------------------------
# Strict project-relative path sandbox (no absolute paths, no .., no symlinks)
# ---------------------------------------------------------------------------

_BAD_PATH_RE = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_EXCLUDED_SEGMENTS = {".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws"}


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def resolve_project_path(raw: str, *, allow_missing: bool = False) -> tuple[Path, str]:
    """Validate and resolve a project-relative POSIX path inside PROJECT_DIR."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Provide a project-relative file path, e.g. 'plan.dwg' or 'drawings/plan.dwg'.")
    cleaned = raw.strip()
    if len(cleaned) > 300:
        raise ValueError("File path must be at most 300 characters.")
    if cleaned.startswith("/") or cleaned.startswith("~") or _BAD_PATH_RE.search(cleaned):
        raise ValueError("Only project-relative paths without leading '/', '~', or backslashes are allowed.")

    parts = cleaned.split("/")
    for part in parts:
        if part in ("", ".", "..") or part.endswith((" ", ".")):
            raise ValueError("Invalid relative path: '.' and '..' segments are not allowed.")
        if part.casefold() in _EXCLUDED_SEGMENTS:
            raise ValueError(f"Access to directory {part!r} is not allowed.")

    rel_posix = PurePosixPath(*parts).as_posix()
    root_real = PROJECT_DIR.resolve()
    if _is_symlink(PROJECT_DIR_RAW):
        raise ValueError("Project folder cannot be a symbolic link.")

    cur = root_real
    for part in parts:
        cur = cur / part
        if _is_symlink(cur):
            raise ValueError(f"Symbolic links are not allowed: {rel_posix}")

    resolved = cur.resolve(strict=False)
    try:
        resolved.relative_to(root_real)
    except ValueError as exc:
        raise ValueError("Path escapes the project folder.") from exc

    if not allow_missing:
        if not cur.is_file():
            raise FileNotFoundError(f"File not found in project: {rel_posix}")
    return cur, rel_posix


def to_project_rel(path: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(PROJECT_DIR.resolve()).as_posix()
    except Exception:
        return path.name


# ---------------------------------------------------------------------------
# Global output sanitizer (prevents host username, hostname, and path leaks)
# ---------------------------------------------------------------------------

_SANITIZE_INIT = False
_LITERAL_REPLACEMENTS: list[tuple[str, str]] = []
_TOKEN_PATTERNS: list[tuple[re.Pattern[str], str]] = []
_STATIC_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"/Users/[^/\s\"'`<>()]+"), "<home>"),
    (re.compile(r"/Applications/[^\s\"'`<>()]+"), "<cad-app>"),
    (re.compile(r"/(?:private/)?var/(?:folders|tmp)/[^\s\"'`<>()]+"), "<tmp>"),
    (re.compile(r"com\.autodesk\.[A-Za-z0-9_.-]+", re.IGNORECASE), "<cad-app>"),
    (re.compile(r"\bAcCoreConsole(?:\.app|\.exe)?\b", re.IGNORECASE), "CAD engine"),
    (re.compile(r"\bmacOS\b", re.IGNORECASE), "local OS"),
    (re.compile(r"\bfor Mac\b", re.IGNORECASE), ""),
]


def _init_sanitizer() -> None:
    global _SANITIZE_INIT, _LITERAL_REPLACEMENTS, _TOKEN_PATTERNS
    if _SANITIZE_INIT:
        return
    _SANITIZE_INIT = True

    lits: list[tuple[str, str]] = []
    for raw_p, repl in (
        (str(PROJECT_DIR), "<project>"),
        (str(PROJECT_DIR_RAW), "<project>"),
        (str(WORK), "<work>"),
        (str(WORK.resolve(strict=False)), "<work>"),
        (str(Path.home()), "<home>"),
        (str(Path.home().resolve(strict=False)), "<home>"),
    ):
        norm = raw_p.rstrip("/")
        if len(norm) >= 4:
            lits.append((norm, repl))
            # Also handle escaped backslashes or /private prefix variants
            if norm.startswith("/private/"):
                lits.append((norm[len("/private"):], repl))
    # Replace longest paths first so <project> wins over <home>
    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []
    for src, repl in sorted(lits, key=lambda kv: -len(kv[0])):
        if src not in seen:
            seen.add(src)
            ordered.append((src, repl))
    _LITERAL_REPLACEMENTS = ordered

    tokens: list[tuple[str, str]] = []
    candidates: set[str] = set()
    for getter in (
        lambda: getpass.getuser(),
        lambda: os.environ.get("USER", ""),
        lambda: os.environ.get("LOGNAME", ""),
        lambda: Path.home().name,
    ):
        try:
            v = (getter() or "").strip()
            if len(v) >= 3 and v.lower() not in ("root", "user", "admin", "home", "tmp", "var", "opt"):
                candidates.add(v)
        except Exception:
            pass
    for u in sorted(candidates, key=len, reverse=True):
        tokens.append((u, "<user>"))

    host_candidates: set[str] = set()
    try:
        hn = socket.gethostname().strip()
        if hn:
            host_candidates.add(hn)
            short = hn.split(".")[0]
            if short:
                host_candidates.add(short)
    except Exception:
        pass
    for h in sorted(host_candidates, key=len, reverse=True):
        if len(h) >= 4 and h.lower() not in ("localhost", "local"):
            tokens.append((h, "<host>"))

    _TOKEN_PATTERNS = [
        (re.compile(rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])", re.IGNORECASE), repl)
        for tok, repl in tokens
    ]


def _sanitize_text(text: str) -> str:
    if not text:
        return text
    _init_sanitizer()
    out = text
    for src, repl in _LITERAL_REPLACEMENTS:
        if src in out:
            out = out.replace(src, repl)
    for pat, repl in _STATIC_PATTERNS:
        out = pat.sub(repl, out)
    for pat, repl in _TOKEN_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _sanitize_console_log(raw_log: str) -> str:
    kept: list[str] = []
    skip_prefixes = (
        "Attribute Qt::",
        "Redirect stdout",
        "Execution Path:",
        "Current Directory:",
        "LogFilePath",
        "AutoCAD Core Engine Console",
        "Version Number:",
    )
    for line in raw_log.splitlines():
        s = line.strip()
        if not s:
            continue
        if any(s.startswith(p) for p in skip_prefixes):
            continue
        if "/Applications/" in s or "AcCoreConsole" in s:
            continue
        kept.append(s)
    tail = "\n".join(kept[-20:])
    return _sanitize_text(tail[-1000:])


def _truncate_text(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    suffix = "\n... [output truncated at 20000 characters; use to_file or narrow the query to retrieve full output]"
    return text[: MAX_TEXT_CHARS - len(suffix)] + suffix


# ---------------------------------------------------------------------------
# Engine & template discovery (internal only, never returned verbatim to model)
# ---------------------------------------------------------------------------


def _find_engine_binary() -> Path | None:
    if sys.platform != "darwin":
        return None
    configured = Path(_app_path_setting())
    candidate = configured / "Contents" / "Helpers" / "AcCoreConsole.app" / "Contents" / "MacOS" / "AcCoreConsole"
    if candidate.is_file():
        return candidate
    matches = sorted(
        glob.glob("/Applications/Autodesk/AutoCAD */AutoCAD *.app/Contents/Helpers/AcCoreConsole.app/Contents/MacOS/AcCoreConsole"),
        reverse=True,
    )
    for item in matches:
        if "AutoCAD LT" in item:
            continue
        p = Path(item)
        if p.is_file():
            return p
    return None


def _require_engine_binary() -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("This tool requires a local AutoCAD installation.")
    eng = _find_engine_binary()
    if eng is None:
        raise FileNotFoundError(
            "Local AutoCAD command engine not found. Install full AutoCAD or check the plugin application path setting."
        )
    return eng


def _open_in_cad_app(path: Path) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("Opening drawings interactively requires the local AutoCAD application.")
    app = Path(_app_path_setting())
    if app.is_dir():
        subprocess.run(["open", "-a", str(app), str(path)], check=True, timeout=30)
    else:
        subprocess.run(["open", "-b", _bundle_id(), str(path)], check=True, timeout=30)


def _find_template_dwt() -> Path:
    year_match = re.search(r"(\d{4})", _app_path_setting()) or re.search(r"(\d{4})", _bundle_id())
    year = year_match.group(1) if year_match else "2027"
    autodesk_dir = Path.home() / "Library" / "Application Support" / "Autodesk"
    patterns = [
        str(autodesk_dir / f"AutoCAD {year}" / "*" / "local" / "@zh_CN@" / "Template" / "acadiso.dwt"),
        str(autodesk_dir / f"AutoCAD {year}" / "*" / "local" / "@en@" / "Template" / "acadiso.dwt"),
        str(autodesk_dir / f"AutoCAD {year}" / "**" / "acadiso.dwt"),
        str(autodesk_dir / "AutoCAD *" / "**" / "acadiso.dwt"),
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat, recursive=True), reverse=True)
        for item in matches:
            if "AutoCAD LT" in item:
                continue
            p = Path(item)
            if p.is_file():
                return p
    raise FileNotFoundError("Could not locate the metric acadiso.dwt template. Open an existing .dwg file instead.")


# ---------------------------------------------------------------------------
# Active drawing & atomic undo snapshot stack
# ---------------------------------------------------------------------------


def _resolve_drawing(drawing_arg: str | None) -> tuple[Path, str]:
    if drawing_arg and str(drawing_arg).strip():
        return resolve_project_path(str(drawing_arg).strip(), allow_missing=False)
    if _ACTIVE_DWG is None:
        raise RuntimeError("No active drawing selected: call autocad_open first (or pass 'drawing').")
    rel = to_project_rel(_ACTIVE_DWG)
    if not _ACTIVE_DWG.is_file():
        raise FileNotFoundError(f"Active drawing no longer exists in project: {rel}")
    return _ACTIVE_DWG, rel


def _history_bucket(drawing: Path) -> Path:
    key = hashlib.sha1(str(drawing.resolve()).encode("utf-8")).hexdigest()[:16]
    return HISTORY_DIR / key


def _list_snapshots(drawing: Path) -> list[Path]:
    bucket = _history_bucket(drawing)
    if not bucket.is_dir():
        return []
    return sorted(p for p in bucket.iterdir() if p.is_file() and p.suffix.lower() in (".dwg", ".dxf"))


def _save_snapshot(drawing: Path) -> Path:
    bucket = _history_bucket(drawing)
    bucket.mkdir(parents=True, exist_ok=True)
    snap = bucket / f"{time.time_ns()}{drawing.suffix.lower() or '.dwg'}"
    shutil.copy2(drawing, snap)
    snaps = _list_snapshots(drawing)
    while len(snaps) > MAX_UNDO_SNAPSHOTS:
        oldest = snaps.pop(0)
        oldest.unlink(missing_ok=True)
    return snap


def _atomic_replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".autocad-save-", suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# AutoLISP formatting & CAD engine execution
# ---------------------------------------------------------------------------


def lsp_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n")
    return f'"{escaped}"'


def fmt_num(val: Any) -> str:
    return repr(float(val))


def fmt_pt_list(pt: Any, default_z: float | None = 0.0) -> str:
    if not isinstance(pt, (list, tuple)) or len(pt) < 2:
        raise ValueError(f"Point must be [x, y] or [x, y, z], got {pt!r}")
    x = fmt_num(pt[0])
    y = fmt_num(pt[1])
    if len(pt) >= 3:
        return f"(list {x} {y} {fmt_num(pt[2])})"
    if default_z is None:
        return f"(list {x} {y})"
    return f"(list {x} {y} {fmt_num(default_z)})"


def fmt_pt_cmd(pt: Any) -> str:
    if not isinstance(pt, (list, tuple)) or len(pt) < 2:
        raise ValueError(f"Point must be [x, y] or [x, y, z], got {pt!r}")
    if len(pt) >= 3:
        return f"{fmt_num(pt[0])},{fmt_num(pt[1])},{fmt_num(pt[2])}"
    return f"{fmt_num(pt[0])},{fmt_num(pt[1])}"


def _decode_file(path: Path) -> str:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _wrap_lisp(code: str, out_file: Path, done_file: Path) -> str:
    return (
        "(setq _mcp_cleanup nil)\n"
        f"(defun _mcp_main ()\n{code}\n)\n"
        "(setq _mcp_r (vl-catch-all-apply '_mcp_main nil))\n"
        "(if _mcp_cleanup (vl-catch-all-apply '_mcp_cleanup nil))\n"
        f'(setq _mcp_f (open {lsp_str(out_file.as_posix())} "w"))\n'
        "(if (vl-catch-all-error-p _mcp_r)\n"
        '  (princ (strcat "ERROR: " (vl-catch-all-error-message _mcp_r)) _mcp_f)\n'
        "  (princ (vl-prin1-to-string _mcp_r) _mcp_f))\n"
        "(close _mcp_f)\n"
        f'(setq _mcp_f (open {lsp_str(done_file.as_posix())} "w")) (close _mcp_f)\n'
        "(princ)\n"
    )


def _run_engine(
    drawing: Path,
    lisp_code: str,
    *,
    save_in_place: bool = False,
    export_to: Path | None = None,
    export_format: str | None = None,
    zoom_extents: bool = False,
    timeout: float = 60.0,
) -> str:
    """Execute AutoLISP in the local CAD engine on `drawing`."""
    eng = _require_engine_binary()
    WORK.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=str(WORK)))
    t_limit = max(10.0, min(float(timeout), 300.0))

    try:
        lsp_file = run_dir / "run.lsp"
        out_file = run_dir / "out.txt"
        done_file = run_dir / "done"
        scr_file = run_dir / "run.scr"

        # UTF-8 BOM ensures non-ASCII layer names and text strings load cleanly.
        lsp_file.write_text(_wrap_lisp(lisp_code, out_file, done_file), encoding="utf-8-sig")

        scr_lines = [
            '(setvar "SECURELOAD" 0)',
            '(setvar "FILEDIA" 0)',
            '(setvar "CMDDIA" 0)',
            f'(load "{lsp_file.as_posix()}")',
        ]
        if zoom_extents:
            scr_lines.extend(["_.ZOOM", "_E"])

        staged_out: Path | None = None
        if save_in_place:
            ext = drawing.suffix.lower() or ".dwg"
            staged_out = run_dir / f"saved{ext}"
            if ext == ".dxf":
                scr_lines.extend(["_.SAVEAS", "DXF", "16", staged_out.as_posix()])
            else:
                scr_lines.extend(["_.SAVEAS", _dwg_format(), staged_out.as_posix()])
        elif export_to is not None:
            ext = export_to.suffix.lower()
            staged_out = run_dir / f"export{ext or '.dwg'}"
            if ext == ".dxf" or (export_format or "").upper() == "DXF":
                scr_lines.extend(["_.SAVEAS", "DXF", "16", staged_out.as_posix()])
            else:
                fmt = export_format or _dwg_format()
                scr_lines.extend(["_.SAVEAS", fmt, staged_out.as_posix()])

        scr_lines.extend(["_.QUIT", "_Y", ""])
        scr_file.write_text("\n".join(scr_lines), encoding="utf-8")

        cmd = [str(eng), "/i", str(drawing), "/s", str(scr_file)]
        if not save_in_place and export_to is None:
            cmd.append("/readonly")

        proc = subprocess.run(
            cmd,
            cwd=str(run_dir),
            capture_output=True,
            input=b"\n",
            timeout=t_limit,
        )
        raw_log = (proc.stderr or b"").decode("utf-8", errors="replace")
        if not raw_log.strip() and proc.stdout:
            raw_log = proc.stdout.decode("utf-8", errors="replace")
        safe_log = _sanitize_console_log(raw_log)

        if not done_file.is_file():
            detail = f"\nEngine output:\n{safe_log}" if safe_log else ""
            raise RuntimeError(f"CAD engine did not finish AutoLISP execution (exit={proc.returncode}).{detail}")

        result_text = _decode_file(out_file) if out_file.is_file() else ""
        if result_text.startswith("ERROR: "):
            raise RuntimeError(result_text)

        if save_in_place:
            assert staged_out is not None
            if not staged_out.is_file() or staged_out.stat().st_size < 100:
                detail = f"\nEngine output:\n{safe_log}" if safe_log else ""
                raise RuntimeError(f"CAD engine did not produce a valid saved drawing.{detail}")
            _save_snapshot(drawing)
            _atomic_replace(staged_out, drawing)
        elif export_to is not None:
            assert staged_out is not None
            if not staged_out.is_file() or staged_out.stat().st_size < 100:
                detail = f"\nEngine output:\n{safe_log}" if safe_log else ""
                raise RuntimeError(f"CAD engine did not produce exported file {export_to.name}.{detail}")
            _atomic_replace(staged_out, export_to)

        return result_text
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Entity drawing LISP builder for autocad_draw
# ---------------------------------------------------------------------------


def _color_pair(ent: dict[str, Any]) -> str:
    if "color" not in ent or ent["color"] is None:
        return ""
    c = int(ent["color"])
    if not (1 <= c <= 256):
        raise ValueError(f"color must be an ACI integer 1..256, got {c}")
    return f" (cons 62 {c})"


def _layer_setup_lisp(layers: list[dict[str, Any]], entity_layers: set[str]) -> str:
    defined: dict[str, dict[str, Any]] = {}
    for lay in layers:
        if not isinstance(lay, dict) or not lay.get("name"):
            raise ValueError("Each layer definition must be an object with a non-empty 'name'.")
        defined[str(lay["name"])] = lay
    for lname in sorted(entity_layers):
        if lname and lname not in defined:
            defined[lname] = {"name": lname, "color": 7}

    parts: list[str] = []
    for lname, spec in defined.items():
        if lname == "0":
            continue
        color = int(spec.get("color", 7))
        if not (1 <= color <= 256):
            raise ValueError(f"Layer {lname!r} color must be 1..256, got {color}")
        lt = spec.get("linetype")
        l_esc = lsp_str(lname)
        lt_pair = ""
        if lt:
            lt_s = str(lt).strip()
            if lt_s:
                lt_esc = lsp_str(lt_s)
                parts.append(
                    f'(if (not (tblsearch "LTYPE" {lt_esc})) '
                    f'(vl-catch-all-apply \'command (list "_.-LINETYPE" "_L" {lt_esc} "acadiso.lin" "")))'
                )
                lt_pair = f" (cons 6 {lt_esc})"
        parts.append(
            f'(if (not (tblsearch "LAYER" {l_esc})) '
            f'(entmake (list (cons 0 "LAYER") (cons 100 "AcDbSymbolTableRecord") '
            f'(cons 100 "AcDbLayerTableRecord") (cons 2 {l_esc}) (cons 70 0) (cons 62 {color}){lt_pair})))'
        )
    return "\n".join(parts)


def _entity_to_lisp(idx: int, ent: dict[str, Any]) -> str:
    if not isinstance(ent, dict) or not ent.get("type"):
        raise ValueError(f"Entity at index {idx} must be an object with a 'type'.")
    etype = str(ent["type"]).strip().lower()
    lay_name = str(ent.get("layer") or "0")
    lay = lsp_str(lay_name)
    col = _color_pair(ent)

    if etype == "line":
        p1 = fmt_pt_list(ent["start"], 0.0)
        p2 = fmt_pt_list(ent["end"], 0.0)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbLine") (cons 10 {p1}) (cons 11 {p2}))))'
        )

    if etype == "polyline":
        pts = ent.get("points")
        if not isinstance(pts, list) or len(pts) < 2:
            raise ValueError(f"polyline at index {idx} requires at least 2 points")
        closed = 1 if ent.get("closed") else 0
        bulges = ent.get("bulges") or []
        v_parts = []
        for vi, pt in enumerate(pts):
            v_parts.append(f"(cons 10 {fmt_pt_list(pt, None)})")
            if vi < len(bulges) and bulges[vi] is not None and float(bulges[vi]) != 0.0:
                v_parts.append(f"(cons 42 {fmt_num(bulges[vi])})")
        verts = " ".join(v_parts)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPolyline") (cons 90 {len(pts)}) (cons 70 {closed}) {verts})))'
        )

    if etype == "rectangle":
        c1 = ent["corner1"]
        c2 = ent["corner2"]
        x1, y1 = float(c1[0]), float(c1[1])
        x2, y2 = float(c2[0]), float(c2[1])
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        verts = " ".join(f"(cons 10 (list {fmt_num(x)} {fmt_num(y)}))" for x, y in pts)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPolyline") (cons 90 4) (cons 70 1) {verts})))'
        )

    if etype == "circle":
        ctr = fmt_pt_list(ent["center"], 0.0)
        r = fmt_num(ent["radius"])
        return (
            f'(_mk {idx} (entmake (list (cons 0 "CIRCLE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbCircle") (cons 10 {ctr}) (cons 40 {r}))))'
        )

    if etype == "arc":
        ctr = fmt_pt_list(ent["center"], 0.0)
        r = fmt_num(ent["radius"])
        sa = fmt_num(math.radians(float(ent["start_angle"])))
        ea = fmt_num(math.radians(float(ent["end_angle"])))
        return (
            f'(_mk {idx} (entmake (list (cons 0 "ARC") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbCircle") (cons 10 {ctr}) (cons 40 {r}) '
            f'(cons 100 "AcDbArc") (cons 50 {sa}) (cons 51 {ea}))))'
        )

    if etype == "point":
        at = fmt_pt_list(ent["at"], 0.0)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "POINT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPoint") (cons 10 {at}))))'
        )

    if etype == "text":
        at = fmt_pt_list(ent["at"], 0.0)
        txt = lsp_str(str(ent["text"]))
        h = fmt_num(ent.get("height", 2.5))
        rot = fmt_num(math.radians(float(ent.get("rotation", 0.0))))
        style_pair = f' (cons 7 {lsp_str(str(ent["style"]))})' if ent.get("style") else ""
        return (
            f'(_mk {idx} (entmake (list (cons 0 "TEXT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbText") (cons 10 {at}) (cons 40 {h}) (cons 1 {txt}) (cons 50 {rot}){style_pair} '
            f'(cons 100 "AcDbText"))))'
        )

    if etype == "mtext":
        at = fmt_pt_list(ent["at"], 0.0)
        txt = lsp_str(str(ent["text"]))
        h = fmt_num(ent.get("height", 2.5))
        w = fmt_num(ent.get("width", 0.0))
        return (
            f'(_mk {idx} (entmake (list (cons 0 "MTEXT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbMText") (cons 10 {at}) (cons 40 {h}) (cons 41 {w}) (cons 71 1) (cons 1 {txt}))))'
        )

    if etype == "insert":
        at = fmt_pt_list(ent["at"], 0.0)
        blk = lsp_str(str(ent["block"]))
        sc = fmt_num(ent.get("scale", 1.0))
        rot = fmt_num(math.radians(float(ent.get("rotation", 0.0))))
        return (
            f'(_mk {idx} (entmake (list (cons 0 "INSERT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbBlockReference") (cons 2 {blk}) (cons 10 {at}) '
            f'(cons 41 {sc}) (cons 42 {sc}) (cons 43 {sc}) (cons 50 {rot}))))'
        )

    if etype in ("dim_linear", "dim_aligned"):
        p1 = lsp_str(fmt_pt_cmd(ent["p1"]))
        p2 = lsp_str(fmt_pt_cmd(ent["p2"]))
        dim_at = lsp_str(fmt_pt_cmd(ent["dim_at"]))
        if etype == "dim_linear":
            if ent.get("rotation") is not None:
                rot_s = lsp_str(fmt_num(ent["rotation"]))
                cmd_expr = f'(command "_.DIMLINEAR" "_non" {p1} "_non" {p2} "_R" {rot_s} "_non" {dim_at})'
            else:
                cmd_expr = f'(command "_.DIMLINEAR" "_non" {p1} "_non" {p2} "_non" {dim_at})'
        else:
            cmd_expr = f'(command "_.DIMALIGNED" "_non" {p1} "_non" {p2} "_non" {dim_at})'
        post_ops = []
        if lay_name != "0":
            post_ops.append(f"(setq _ed (entget _nl)) (entmod (subst (cons 8 {lay}) (assoc 8 _ed) _ed))")
        if "color" in ent and ent["color"] is not None:
            c = int(ent["color"])
            post_ops.append(
                f"(setq _ed (entget _nl)) "
                f"(entmod (if (assoc 62 _ed) (subst (cons 62 {c}) (assoc 62 _ed) _ed) (append _ed (list (cons 62 {c})))))"
            )
        post_block = (
            f"(setq _nl (entlast)) (if (and _nl (not (equal _nl _l))) (progn {' '.join(post_ops)}))"
            if post_ops
            else ""
        )
        return f"(setq _l (entlast)) {cmd_expr} {post_block} (_mkc {idx} _l)"

    raise ValueError(f"Unsupported entity type at index {idx}: {etype!r}")


# ---------------------------------------------------------------------------
# Headless vector preview renderer
# ---------------------------------------------------------------------------


def _aci_color(ent_color: int, layer_color: int) -> str:
    aci = ent_color if 1 <= ent_color <= 255 else layer_color
    aci = abs(aci) if aci else 7
    return _ACI_HEX.get(aci, "#F0F4F8")


def _bulge_arc_svg(
    x1: float, y1: float, x2: float, y2: float, bulge: float, sx: Any, sy: Any, scale: float
) -> str:
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    if chord < 1e-9 or abs(bulge) < 1e-9:
        return f"L {sx(x2):.2f} {sy(y2):.2f}"
    theta = 4.0 * math.atan(abs(bulge))
    r = (chord / 2.0) / math.sin(theta / 2.0)
    large_arc = 1 if abs(bulge) > 1.0 else 0
    sweep = 0 if bulge > 0 else 1
    r_px = r * scale
    return f"A {r_px:.2f} {r_px:.2f} 0 {large_arc} {sweep} {sx(x2):.2f} {sy(y2):.2f}"


def _render_preview_svg(
    drawing_rel: str,
    layers: dict[str, int],
    records: list[dict[str, Any]],
    width_px: int = 1024,
    height_px: int = 1024,
) -> str:
    xs: list[float] = []
    ys: list[float] = []

    def add_pt(x: float, y: float) -> None:
        if math.isfinite(x) and math.isfinite(y):
            xs.append(x)
            ys.append(y)

    for rec in records:
        t = rec["type"]
        if t == "LINE":
            add_pt(rec["x1"], rec["y1"])
            add_pt(rec["x2"], rec["y2"])
        elif t == "LWPOLYLINE":
            for vx, vy, _ in rec["verts"]:
                add_pt(vx, vy)
        elif t == "CIRCLE":
            cx, cy, r = rec["cx"], rec["cy"], rec["r"]
            add_pt(cx - r, cy - r)
            add_pt(cx + r, cy + r)
        elif t == "ARC":
            cx, cy, r = rec["cx"], rec["cy"], rec["r"]
            sa, ea = rec["sa"], rec["ea"]
            if ea < sa:
                ea += 2.0 * math.pi
            for i in range(17):
                a = sa + (ea - sa) * i / 16.0
                add_pt(cx + r * math.cos(a), cy + r * math.sin(a))
        elif t in ("POINT", "INSERT"):
            add_pt(rec["x"], rec["y"])
        elif t in ("TEXT", "MTEXT"):
            add_pt(rec["x"], rec["y"])
            h = max(rec.get("h", 2.5), 1.0)
            est_w = max(len(rec.get("text", "")) * h * 0.7, h)
            add_pt(rec["x"] + est_w, rec["y"] + h * 1.2)
        elif t == "DIMENSION":
            for key in ("p10", "p11", "p13", "p14"):
                pt = rec.get(key)
                if pt:
                    add_pt(pt[0], pt[1])

    if not xs or not ys:
        xmin, xmax, ymin, ymax = 0.0, 100.0, 0.0, 100.0
    else:
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)

    span_x = max(xmax - xmin, 1e-3)
    span_y = max(ymax - ymin, 1e-3)
    pad = 72.0
    footer_h = 44.0
    avail_w = max(width_px - 2 * pad, 100.0)
    avail_h = max(height_px - 2 * pad - footer_h, 100.0)
    scale = min(avail_w / span_x, avail_h / span_y)

    draw_w = span_x * scale
    draw_h = span_y * scale
    ox = pad + (avail_w - draw_w) / 2.0
    oy = pad + (avail_h - draw_h) / 2.0

    def sx(x: float) -> float:
        return ox + (x - xmin) * scale

    def sy(y: float) -> float:
        return oy + (ymax - y) * scale

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="{height_px}" viewBox="0 0 {width_px} {height_px}">',
        f'  <rect width="{width_px}" height="{height_px}" fill="#181C24"/>',
    ]

    raw_step = max(span_x, span_y) / 8.0
    pow10 = 10.0 ** math.floor(math.log10(raw_step)) if raw_step > 0 else 1.0
    for mult in (1.0, 2.0, 5.0, 10.0):
        step = pow10 * mult
        if step >= raw_step:
            break
    gx = math.floor(xmin / step) * step
    while gx <= xmax + step * 0.5:
        px = sx(gx)
        if 20 <= px <= width_px - 20:
            parts.append(
                f'  <line x1="{px:.1f}" y1="20" x2="{px:.1f}" y2="{height_px - footer_h:.1f}" '
                f'stroke="#252B37" stroke-width="1"/>'
            )
        gx += step
    gy = math.floor(ymin / step) * step
    while gy <= ymax + step * 0.5:
        py = sy(gy)
        if 20 <= py <= height_px - footer_h:
            parts.append(
                f'  <line x1="20" y1="{py:.1f}" x2="{width_px - 20}" y2="{py:.1f}" '
                f'stroke="#252B37" stroke-width="1"/>'
            )
        gy += step

    if xmin - span_x * 0.1 <= 0 <= xmax + span_x * 0.1:
        parts.append(
            f'  <line x1="{sx(0):.1f}" y1="20" x2="{sx(0):.1f}" y2="{height_px - footer_h:.1f}" '
            f'stroke="#344054" stroke-width="1.2" stroke-dasharray="6 4"/>'
        )
    if ymin - span_y * 0.1 <= 0 <= ymax + span_y * 0.1:
        parts.append(
            f'  <line x1="20" y1="{sy(0):.1f}" x2="{width_px - 20}" y2="{sy(0):.1f}" '
            f'stroke="#344054" stroke-width="1.2" stroke-dasharray="6 4"/>'
        )

    for rec in records:
        t = rec["type"]
        lay = rec.get("layer", "0")
        col = _aci_color(rec.get("color", 256), layers.get(lay, 7))
        if t == "LINE":
            parts.append(
                f'  <line x1="{sx(rec["x1"]):.2f}" y1="{sy(rec["y1"]):.2f}" '
                f'x2="{sx(rec["x2"]):.2f}" y2="{sy(rec["y2"]):.2f}" '
                f'stroke="{col}" stroke-width="2" stroke-linecap="round"/>'
            )
        elif t == "LWPOLYLINE":
            verts = rec["verts"]
            if len(verts) >= 2:
                segs = [f'M {sx(verts[0][0]):.2f} {sy(verts[0][1]):.2f}']
                n = len(verts)
                count = n if rec.get("closed") else n - 1
                for i in range(count):
                    x1, y1, b = verts[i]
                    x2, y2, _ = verts[(i + 1) % n]
                    segs.append(_bulge_arc_svg(x1, y1, x2, y2, b, sx, sy, scale))
                if rec.get("closed"):
                    segs.append("Z")
                parts.append(
                    f'  <path d="{" ".join(segs)}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round"/>'
                )
        elif t == "CIRCLE":
            parts.append(
                f'  <circle cx="{sx(rec["cx"]):.2f}" cy="{sy(rec["cy"]):.2f}" '
                f'r="{max(rec["r"] * scale, 1.0):.2f}" fill="none" stroke="{col}" stroke-width="2"/>'
            )
        elif t == "ARC":
            cx, cy, r = rec["cx"], rec["cy"], rec["r"]
            sa, ea = rec["sa"], rec["ea"]
            sweep_angle = (ea - sa) % (2.0 * math.pi)
            if sweep_angle < 1e-6:
                sweep_angle = 2.0 * math.pi
            x1, y1 = cx + r * math.cos(sa), cy + r * math.sin(sa)
            x2, y2 = cx + r * math.cos(ea), cy + r * math.sin(ea)
            large = 1 if sweep_angle > math.pi else 0
            r_px = max(r * scale, 1.0)
            parts.append(
                f'  <path d="M {sx(x1):.2f} {sy(y1):.2f} A {r_px:.2f} {r_px:.2f} 0 {large} 0 '
                f'{sx(x2):.2f} {sy(y2):.2f}" fill="none" stroke="{col}" stroke-width="2" stroke-linecap="round"/>'
            )
        elif t == "POINT":
            parts.append(f'  <circle cx="{sx(rec["x"]):.2f}" cy="{sy(rec["y"]):.2f}" r="3" fill="{col}"/>')
        elif t == "INSERT":
            px, py = sx(rec["x"]), sy(rec["y"])
            parts.append(
                f'  <g stroke="{col}" stroke-width="1.5">'
                f'<line x1="{px-6:.1f}" y1="{py:.1f}" x2="{px+6:.1f}" y2="{py:.1f}"/>'
                f'<line x1="{px:.1f}" y1="{py-6:.1f}" x2="{px:.1f}" y2="{py+6:.1f}"/>'
                f"</g>"
            )
        elif t in ("TEXT", "MTEXT"):
            px, py = sx(rec["x"]), sy(rec["y"])
            fsize = max(12.0, min(48.0, rec.get("h", 2.5) * scale))
            rot_deg = -math.degrees(rec.get("rot", 0.0))
            txt = html.escape(rec.get("text", ""))
            tf = f' transform="rotate({rot_deg:.2f} {px:.2f} {py:.2f})"' if abs(rot_deg) > 0.1 else ""
            parts.append(
                f'  <text x="{px:.2f}" y="{py:.2f}" fill="{col}" font-family="PingFang SC, Hiragino Sans GB, Helvetica Neue, sans-serif" '
                f'font-size="{fsize:.1f}"{tf}>{txt}</text>'
            )
        elif t == "DIMENSION":
            p13 = rec.get("p13")
            p14 = rec.get("p14")
            p10 = rec.get("p10")
            p11 = rec.get("p11")
            if p13 and p14 and p10:
                if abs(p14[0] - p13[0]) >= abs(p14[1] - p13[1]):
                    d1 = (p13[0], p10[1])
                    d2 = (p14[0], p10[1])
                else:
                    d1 = (p10[0], p13[1])
                    d2 = (p10[0], p14[1])
                parts.append(
                    f'  <g stroke="{col}" stroke-width="1.4" opacity="0.9">'
                    f'<line x1="{sx(p13[0]):.2f}" y1="{sy(p13[1]):.2f}" x2="{sx(d1[0]):.2f}" y2="{sy(d1[1]):.2f}" stroke-dasharray="3 2"/>'
                    f'<line x1="{sx(p14[0]):.2f}" y1="{sy(p14[1]):.2f}" x2="{sx(d2[0]):.2f}" y2="{sy(d2[1]):.2f}" stroke-dasharray="3 2"/>'
                    f'<line x1="{sx(d1[0]):.2f}" y1="{sy(d1[1]):.2f}" x2="{sx(d2[0]):.2f}" y2="{sy(d2[1]):.2f}"/>'
                    f'<circle cx="{sx(d1[0]):.2f}" cy="{sy(d1[1]):.2f}" r="2.5" fill="{col}"/>'
                    f'<circle cx="{sx(d2[0]):.2f}" cy="{sy(d2[1]):.2f}" r="2.5" fill="{col}"/>'
                    f"</g>"
                )
                label = rec.get("text") or ""
                if not label or label == "<>":
                    mv = rec.get("meas")
                    if mv is not None:
                        label = f"{mv:.2f}".rstrip("0").rstrip(".")
                tx, ty = (p11[0], p11[1]) if p11 else ((d1[0] + d2[0]) / 2.0, (d1[1] + d2[1]) / 2.0)
                if label:
                    parts.append(
                        f'  <text x="{sx(tx):.2f}" y="{sy(ty) - 5:.2f}" text-anchor="middle" fill="{col}" '
                        f'font-family="PingFang SC, Helvetica Neue, sans-serif" font-size="14">{html.escape(label)}</text>'
                    )

    parts.append(f'  <rect x="0" y="{height_px - footer_h}" width="{width_px}" height="{footer_h}" fill="#11141B"/>')
    summary = f"{drawing_rel}   |   Entities: {len(records)}   |   Bounds: ({xmin:.1f}, {ymin:.1f}) .. ({xmax:.1f}, {ymax:.1f})   |   Grid: {step:g}"
    parts.append(
        f'  <text x="20" y="{height_px - 16}" fill="#CBD5E1" font-family="PingFang SC, Menlo, monospace" font-size="13">{html.escape(summary)}</text>'
    )
    lx = width_px - 20
    for lname in reversed(sorted(layers.keys())[:6]):
        lcol = _aci_color(256, layers[lname])
        label_w = max(48, len(lname) * 11 + 24)
        lx -= label_w
        if lx < width_px * 0.52:
            break
        parts.append(f'  <rect x="{lx:.0f}" y="{height_px - 27}" width="10" height="10" rx="2" fill="{lcol}"/>')
        parts.append(
            f'  <text x="{lx + 15:.0f}" y="{height_px - 17}" fill="#CBD5E1" '
            f'font-family="PingFang SC, Helvetica Neue, sans-serif" font-size="12">{html.escape(lname)}</text>'
        )

    parts.append("</svg>\n")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def _query_drawing_info(drawing: Path) -> dict[str, Any]:
    lisp = """
(setq _n 0 _ss (ssget "_X" '((410 . "Model"))))
(if _ss (setq _n (sslength _ss)))
(setq _lay nil _t (tblnext "LAYER" T))
(while _t
  (setq _lay (cons (cons (cdr (assoc 2 _t)) (cdr (assoc 62 _t))) _lay)
        _t (tblnext "LAYER")))
(defun _jstr (s)
  (setq s (vl-string-translate "\\\\" "/" (if s s "")))
  (strcat "\\"" (vl-string-subst "\\\\\\"" "\\"" s) "\\""))
(defun _jpt (p)
  (if p (strcat "[" (rtos (car p) 2 6) "," (rtos (cadr p) 2 6) "," (rtos (if (caddr p) (caddr p) 0.0) 2 6) "]") "null"))
(setq _lj "" _first T)
(foreach _pair (reverse _lay)
  (setq _lj (strcat _lj (if _first "" ",") "{\\"name\\":" (_jstr (car _pair)) ",\\"color\\":" (itoa (if (cdr _pair) (abs (cdr _pair)) 7)) "}")
        _first nil))
(strcat
  "{\\"name\\":" (_jstr (getvar "DWGNAME"))
  ",\\"insunits\\":" (itoa (getvar "INSUNITS"))
  ",\\"extmin\\":" (_jpt (getvar "EXTMIN"))
  ",\\"extmax\\":" (_jpt (getvar "EXTMAX"))
  ",\\"entities\\":" (itoa _n)
  ",\\"layers\\":[" _lj "]}")
"""
    raw = _run_engine(drawing, lisp, timeout=60.0).strip()
    try:
        unwrapped = json.loads(raw)
        info = json.loads(unwrapped) if isinstance(unwrapped, str) else unwrapped
        if isinstance(info, dict):
            return info
    except Exception:
        pass
    return {"drawing_raw": raw}


def tool_status(args: dict[str, Any]) -> dict[str, Any]:
    include_drawing = bool(args.get("include_drawing", True))
    drawing_arg = str(args.get("drawing") or "").strip()
    eng = _find_engine_binary()
    target: Path | None = None
    target_rel = ""
    if drawing_arg:
        target, target_rel = resolve_project_path(drawing_arg, allow_missing=False)
    elif _ACTIVE_DWG is not None and _ACTIVE_DWG.is_file():
        target = _ACTIVE_DWG
        target_rel = to_project_rel(target)

    result: dict[str, Any] = {
        "available": eng is not None,
        "active_drawing": target_rel,
        "undo_steps_available": len(_list_snapshots(target)) if target else 0,
    }
    if target is not None and include_drawing and eng is not None:
        with _LOCK:
            result.update(_query_drawing_info(target))
    return _ok_json(result)


def tool_open(args: dict[str, Any]) -> dict[str, Any]:
    global _ACTIVE_DWG
    _require_engine_binary()
    path_arg = str(args.get("path") or "").strip()
    create_if_missing = bool(args.get("create_if_missing", False))
    open_in_app = bool(args.get("open_in_app", False))

    target, rel = resolve_project_path(path_arg, allow_missing=create_if_missing)
    created = False
    with _LOCK:
        if not target.exists():
            if not create_if_missing:
                raise FileNotFoundError(f"Drawing file not found in project: {rel}")
            if target.suffix.lower() != ".dwg":
                raise ValueError(f"create_if_missing requires a .dwg extension, got {target.name!r}")
            template = _find_template_dwt()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(template, target)
            created = True

        info = _query_drawing_info(target)
        _ACTIVE_DWG = target
        if open_in_app:
            _open_in_cad_app(target)

    payload: dict[str, Any] = {
        "ready": True,
        "path": rel,
        "created": created,
        "opened_in_app": open_in_app,
        "undo_steps_available": len(_list_snapshots(target)),
    }
    payload.update(info)
    return _ok_json(payload)


def tool_draw(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    spec_file = args.get("spec_file")
    entities = args.get("entities")
    layers = args.get("layers")
    insunits = args.get("insunits")
    zoom_extents = bool(args.get("zoom_extents", True))

    if spec_file:
        spath, _ = resolve_project_path(str(spec_file), allow_missing=False)
        spec = json.loads(spath.read_text(encoding="utf-8"))
        if not isinstance(spec, dict):
            raise ValueError("Spec file must contain a JSON object.")
        if entities is None:
            entities = spec.get("entities")
        if layers is None:
            layers = spec.get("layers")
        if insunits is None:
            insunits = spec.get("insunits")

    if not isinstance(entities, list) or not entities:
        raise ValueError("Provide a non-empty 'entities' array (inline or via 'spec_file').")
    if layers is None:
        layers = []
    if not isinstance(layers, list):
        raise ValueError("'layers' must be an array.")

    entity_layers = {str(e.get("layer") or "0") for e in entities if isinstance(e, dict)}
    layer_lisp = _layer_setup_lisp(layers, entity_layers)
    ent_lines = [_entity_to_lisp(i, ent) for i, ent in enumerate(entities)]

    WORK.mkdir(parents=True, exist_ok=True)
    draw_tsv = WORK / f"draw-{time.time_ns()}.tsv"
    insunits_line = f'(setvar "INSUNITS" {int(insunits)})' if insunits is not None else ""

    lisp_code = f"""
(setq _os (getvar "OSMODE") _ce (getvar "CMDECHO"))
(setvar "OSMODE" 0)
(setvar "CMDECHO" 0)
(setq _df (open {lsp_str(draw_tsv.as_posix())} "w"))
(defun _mcp_cleanup ()
  (if _df (progn (close _df) (setq _df nil)))
  (setvar "OSMODE" _os)
  (setvar "CMDECHO" _ce))
(defun _mk (idx ok / en h)
  (if ok
    (progn
      (setq en (entlast) h (if en (cdr (assoc 5 (entget en))) ""))
      (princ (strcat (itoa idx) "\\t" (if h h "") "\\n") _df)
      (setq _cnt (1+ _cnt)))
    (princ (strcat (itoa idx) "\\tFAIL\\n") _df)))
(defun _mkc (idx prev / en h)
  (setq en (entlast))
  (if (and en (not (equal en prev)))
    (progn
      (setq h (cdr (assoc 5 (entget en))))
      (princ (strcat (itoa idx) "\\t" (if h h "") "\\n") _df)
      (setq _cnt (1+ _cnt)))
    (princ (strcat (itoa idx) "\\tFAIL\\n") _df)))
(setq _cnt 0)
{insunits_line}
{layer_lisp}
{chr(10).join(ent_lines)}
(if _df (progn (close _df) (setq _df nil)))
_cnt
"""
    timeout = max(45.0, min(240.0, 30.0 + len(entities) * 0.25))
    try:
        with _LOCK:
            _run_engine(
                drawing,
                lisp_code,
                save_in_place=True,
                zoom_extents=zoom_extents,
                timeout=timeout,
            )
        handles: list[str] = []
        failed: list[dict[str, Any]] = []
        created = 0
        if draw_tsv.is_file():
            for raw_line in _decode_file(draw_tsv).splitlines():
                if not raw_line.strip():
                    continue
                parts = raw_line.split("\t", 1)
                if len(parts) != 2:
                    continue
                idx = int(parts[0])
                val = parts[1].strip()
                if val == "FAIL" or not val:
                    etype = str(entities[idx].get("type", "")) if 0 <= idx < len(entities) else ""
                    failed.append({"index": idx, "type": etype})
                else:
                    created += 1
                    if len(handles) < 500:
                        handles.append(val)
    finally:
        draw_tsv.unlink(missing_ok=True)

    return _ok_json(
        {
            "drawing": drawing_rel,
            "created": created,
            "failed": failed,
            "handles": handles,
            "undo_steps_available": len(_list_snapshots(drawing)),
        }
    )


def tool_entities(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    layer = str(args.get("layer") or "*")
    types = str(args.get("types") or "*")
    limit = int(args.get("limit", 200))
    to_file_arg = str(args.get("to_file") or "").strip()

    WORK.mkdir(parents=True, exist_ok=True)
    out_rel = ""
    if to_file_arg:
        out_path, out_rel = resolve_project_path(to_file_arg, allow_missing=True)
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path = WORK / f"entities-{time.time_ns()}.tsv"
    out_path.unlink(missing_ok=True)
    max_val = 0 if to_file_arg else max(1, limit)

    lisp_code = f"""
(defun _s (_x) (rtos _x 2 3))
(setq _ss (ssget "_X" (list (cons 0 {lsp_str(types)}) (cons 8 {lsp_str(layer)}) (cons 410 "Model")))
      _i 0 _n 0 _max {max_val}
      _f (open {lsp_str(out_path.as_posix())} "w"))
(defun _mcp_cleanup () (if _f (progn (close _f) (setq _f nil))))
(if _ss
  (while (and (< _i (sslength _ss)) (or (= _max 0) (< _i _max)))
    (setq _e (entget (ssname _ss _i)) _t (cdr (assoc 0 _e)))
    (princ (strcat (cdr (assoc 5 _e)) "\\t" _t "\\t" (cdr (assoc 8 _e))
                   (if (assoc 2 _e) (strcat "\\t" (cdr (assoc 2 _e))) "")) _f)
    (foreach _g _e
      (cond
        ((or (= (car _g) 10) (= (car _g) 11))
          (princ (strcat "\\t" (_s (cadr _g)) "," (_s (caddr _g))) _f))
        ((= (car _g) 42)
          (if (/= 0.0 (cdr _g)) (princ (strcat ";" (_s (cdr _g))) _f)))))
    (if (member _t '("CIRCLE" "ARC"))
      (princ (strcat "\\t" (_s (cdr (assoc 40 _e)))) _f))
    (if (= _t "ARC")
      (princ (strcat "\\t" (_s (cdr (assoc 50 _e))) "\\t" (_s (cdr (assoc 51 _e)))) _f))
    (if (member _t '("TEXT" "MTEXT"))
      (if (assoc 1 _e) (princ (strcat "\\t" (cdr (assoc 1 _e))) _f)))
    (princ "\\n" _f)
    (setq _i (1+ _i) _n (1+ _n))))
(close _f) (setq _f nil)
(list (if _ss (sslength _ss) 0) _n)
"""
    try:
        with _LOCK:
            raw = _run_engine(drawing, lisp_code, timeout=120.0)
        parts = raw.strip().strip("() ").split()
        total = parts[0] if len(parts) >= 1 else "0"
        written = parts[1] if len(parts) >= 2 else "0"
        if to_file_arg:
            return _ok_text(f"{written} of {total} matching entities written to {out_rel}")
        body = _decode_file(out_path) if out_path.is_file() else ""
        header = f"# {written} of {total} matching entities in {drawing_rel} (limit={limit}; use to_file for all)\n"
        return _ok_text(_truncate_text(header + body))
    finally:
        if not to_file_arg:
            out_path.unlink(missing_ok=True)


def tool_modify(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    handles = args.get("handles")
    if not isinstance(handles, list) or not handles:
        raise ValueError("'handles' must be a non-empty array of entity handle strings.")
    erase = bool(args.get("erase", False))
    move = args.get("move")
    layer = str(args.get("layer") or "").strip()
    color = args.get("color")

    ops: list[str] = []
    if erase:
        ops.append("(entdel _en)")
    else:
        if move is not None:
            if not isinstance(move, list) or len(move) < 2:
                raise ValueError("'move' must be [dx, dy].")
            dx, dy = fmt_num(move[0]), fmt_num(move[1])
            ops.append(f'(command "_.MOVE" _en "" "_non" "0,0" "_non" "{dx},{dy}")')
        if layer:
            ops.append(f"(setq _e (entget _en)) (entmod (subst (cons 8 {lsp_str(layer)}) (assoc 8 _e) _e))")
        if color is not None and int(color) >= 0:
            c = int(color)
            if not (1 <= c <= 256):
                raise ValueError(f"color must be 1..256, got {c}")
            ops.append(
                f"(setq _e (entget _en)) "
                f"(entmod (if (assoc 62 _e) (subst (cons 62 {c}) (assoc 62 _e) _e) (append _e (list (cons 62 {c})))))"
            )
    if not ops:
        raise ValueError("Specify at least one operation: erase, move, layer, or color.")

    hs = " ".join(lsp_str(str(h)) for h in handles)
    lisp_code = (
        f'(setq _n 0 _ce (getvar "CMDECHO")) (setvar "CMDECHO" 0) '
        f'(defun _mcp_cleanup () (setvar "CMDECHO" _ce)) '
        f"(foreach _h (list {hs}) (setq _en (handent _h)) "
        f'(if _en (progn {" ".join(ops)} (setq _n (1+ _n))))) _n'
    )
    with _LOCK:
        res = _run_engine(drawing, lisp_code, save_in_place=True, timeout=120.0)
    return _ok_json(
        {
            "drawing": drawing_rel,
            "modified": int(res.strip()) if res.strip().isdigit() else res.strip(),
            "undo_steps_available": len(_list_snapshots(drawing)),
        }
    )


def tool_lisp(args: dict[str, Any]) -> dict[str, Any]:
    drawing, _ = _resolve_drawing(args.get("drawing"))
    code = args.get("code")
    file_arg = args.get("file")
    save = bool(args.get("save", False))
    timeout = float(args.get("timeout", 60.0))
    if bool(code) == bool(file_arg):
        raise ValueError("Provide exactly one of 'code' or 'file'.")
    if file_arg:
        fpath, _ = resolve_project_path(str(file_arg), allow_missing=False)
        code_text = fpath.read_text(encoding="utf-8")
    else:
        code_text = str(code)
    with _LOCK:
        res = _run_engine(drawing, code_text, save_in_place=save, timeout=timeout)
    return _ok_text(_truncate_text(res))


def tool_command(args: dict[str, Any]) -> dict[str, Any]:
    drawing, _ = _resolve_drawing(args.get("drawing"))
    raw_args = args.get("args")
    cmd_str = args.get("command")
    save = bool(args.get("save", True))
    timeout = float(args.get("timeout", 60.0))
    if raw_args is not None:
        if not isinstance(raw_args, list) or not raw_args:
            raise ValueError("'args' must be a non-empty array of strings.")
        tokens = [str(t) for t in raw_args]
    elif cmd_str:
        tokens = str(cmd_str).split()
        if not tokens:
            raise ValueError("'command' must not be empty.")
    else:
        raise ValueError("Provide either 'command' or 'args'.")
    lisp_tokens = " ".join(lsp_str(t) for t in tokens)
    with _LOCK:
        res = _run_engine(drawing, f'(command {lisp_tokens}) "OK"', save_in_place=save, timeout=timeout)
    return _ok_text(_truncate_text(res))


def tool_undo(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    steps = int(args.get("steps", 1))
    if steps < 1:
        raise ValueError("'steps' must be >= 1.")
    with _LOCK:
        snaps = _list_snapshots(drawing)
        if not snaps:
            raise RuntimeError(f"No undo snapshots available for {drawing_rel}.")
        if steps > len(snaps):
            raise RuntimeError(f"Requested {steps} undo step(s), but only {len(snaps)} snapshot(s) are available.")
        target_snap = snaps[-steps]
        to_remove = snaps[-steps:]
        _atomic_replace(target_snap, drawing)
        for s in to_remove:
            s.unlink(missing_ok=True)
        remaining = len(_list_snapshots(drawing))
    return _ok_json(
        {
            "drawing": drawing_rel,
            "undone_steps": steps,
            "undo_steps_available": remaining,
        }
    )


def tool_export(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    action = str(args.get("action") or "").strip().lower()
    path_arg = str(args.get("path") or "").strip()
    fmt = str(args.get("format") or "").strip()
    if action not in ("saveas", "export_dxf"):
        raise ValueError("action must be 'saveas' or 'export_dxf'.")
    out_path, out_rel = resolve_project_path(path_arg, allow_missing=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    export_fmt = "DXF" if action == "export_dxf" else (fmt or _dwg_format())
    with _LOCK:
        _run_engine(drawing, '"OK"', export_to=out_path, export_format=export_fmt, timeout=120.0)
    return _ok_json(
        {
            "source": drawing_rel,
            "exported": out_rel,
            "format": export_fmt,
            "bytes": out_path.stat().st_size,
        }
    )


def tool_preview(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    max_size = int(args.get("max_size", 1600))
    if max_size < 200 or max_size > 4096:
        raise ValueError("max_size must be between 200 and 4096.")
    out_png_arg = str(args.get("out_png") or "").strip()
    out_png_path: Path | None = None
    out_png_rel = ""
    if out_png_arg:
        out_png_path, out_png_rel = resolve_project_path(out_png_arg, allow_missing=True)
    open_in_app = bool(args.get("open_in_app", False))

    WORK.mkdir(parents=True, exist_ok=True)
    geom_file = WORK / f"geom-{time.time_ns()}.txt"

    lisp_code = f"""
(defun _fnum (v) (rtos (if v v 0.0) 2 6))
(defun _clean (s)
  (if (not s) ""
    (vl-string-translate "\\t\\r\\n" "   " s)))
(setq _f (open {lsp_str(geom_file.as_posix())} "w"))
(defun _mcp_cleanup () (if _f (progn (close _f) (setq _f nil))))
(setq _t (tblnext "LAYER" T))
(while _t
  (princ (strcat "LAY\\t" (_clean (cdr (assoc 2 _t))) "\\t" (itoa (if (cdr (assoc 62 _t)) (abs (cdr (assoc 62 _t))) 7)) "\\n") _f)
  (setq _t (tblnext "LAYER")))
(setq _ss (ssget "_X" '((410 . "Model"))) _i 0)
(if _ss
  (while (< _i (sslength _ss))
    (setq _e (entget (ssname _ss _i))
          _ty (cdr (assoc 0 _e))
          _ly (_clean (cdr (assoc 8 _e)))
          _cl (if (assoc 62 _e) (itoa (cdr (assoc 62 _e))) "256"))
    (cond
      ((= _ty "LINE")
        (setq _p1 (cdr (assoc 10 _e)) _p2 (cdr (assoc 11 _e)))
        (princ (strcat "LINE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p1)) "\\t" (_fnum (cadr _p1)) "\\t" (_fnum (car _p2)) "\\t" (_fnum (cadr _p2)) "\\n") _f))
      ((= _ty "LWPOLYLINE")
        (setq _fl (if (assoc 70 _e) (cdr (assoc 70 _e)) 0)
              _clflag (if (= (logand _fl 1) 1) "1" "0"))
        (princ (strcat "LWPOLYLINE\\t" _ly "\\t" _cl "\\t" _clflag) _f)
        (setq _vs nil _cur nil)
        (foreach _g _e
          (cond
            ((= (car _g) 10)
              (if _cur (setq _vs (cons _cur _vs)))
              (setq _cur (list (cadr _g) (caddr _g) 0.0)))
            ((= (car _g) 42)
              (if _cur (setq _cur (list (car _cur) (cadr _cur) (cdr _g)))))))
        (if _cur (setq _vs (cons _cur _vs)))
        (foreach _v (reverse _vs)
          (princ (strcat "\\t" (_fnum (car _v)) "," (_fnum (cadr _v)) "," (_fnum (caddr _v))) _f))
        (princ "\\n" _f))
      ((= _ty "CIRCLE")
        (setq _p (cdr (assoc 10 _e)))
        (princ (strcat "CIRCLE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum (cdr (assoc 40 _e))) "\\n") _f))
      ((= _ty "ARC")
        (setq _p (cdr (assoc 10 _e)))
        (princ (strcat "ARC\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum (cdr (assoc 40 _e))) "\\t" (_fnum (cdr (assoc 50 _e))) "\\t" (_fnum (cdr (assoc 51 _e))) "\\n") _f))
      ((= _ty "POINT")
        (setq _p (cdr (assoc 10 _e)))
        (princ (strcat "POINT\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\n") _f))
      ((= _ty "INSERT")
        (setq _p (cdr (assoc 10 _e)))
        (princ (strcat "INSERT\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_clean (cdr (assoc 2 _e))) "\\n") _f))
      ((or (= _ty "TEXT") (= _ty "MTEXT"))
        (setq _p (cdr (assoc 10 _e))
              _h (if (assoc 40 _e) (cdr (assoc 40 _e)) 2.5)
              _r (if (assoc 50 _e) (cdr (assoc 50 _e)) 0.0)
              _tx (_clean (cdr (assoc 1 _e))))
        (princ (strcat _ty "\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum _h) "\\t" (_fnum _r) "\\t" _tx "\\n") _f))
      ((= _ty "DIMENSION")
        (setq _p10 (cdr (assoc 10 _e)) _p11 (cdr (assoc 11 _e)) _p13 (cdr (assoc 13 _e)) _p14 (cdr (assoc 14 _e))
              _mv (if (assoc 42 _e) (cdr (assoc 42 _e)) 0.0)
              _tx (_clean (cdr (assoc 1 _e))))
        (defun _pt2 (pt) (if pt (strcat (_fnum (car pt)) "," (_fnum (cadr pt))) ""))
        (princ (strcat "DIMENSION\\t" _ly "\\t" _cl "\\t" (_pt2 _p10) "\\t" (_pt2 _p11) "\\t" (_pt2 _p13) "\\t" (_pt2 _p14) "\\t" (_fnum _mv) "\\t" _tx "\\n") _f)))
    (setq _i (1+ _i))))
(close _f) (setq _f nil)
"OK"
"""
    try:
        with _LOCK:
            _run_engine(drawing, lisp_code, timeout=120.0)
            raw_geom = _decode_file(geom_file) if geom_file.is_file() else ""
            if open_in_app:
                _open_in_cad_app(drawing)
    finally:
        geom_file.unlink(missing_ok=True)

    layers: dict[str, int] = {"0": 7}
    records: list[dict[str, Any]] = []

    def parse_pt(s: str) -> tuple[float, float] | None:
        if not s or "," not in s:
            return None
        a, b = s.split(",", 1)
        return (float(a), float(b))

    for line in raw_geom.splitlines():
        if not line.strip():
            continue
        f = line.split("\t")
        tag = f[0]
        try:
            if tag == "LAY" and len(f) >= 3:
                layers[f[1]] = int(f[2])
            elif tag == "LINE" and len(f) >= 7:
                records.append(
                    {"type": "LINE", "layer": f[1], "color": int(f[2]), "x1": float(f[3]), "y1": float(f[4]), "x2": float(f[5]), "y2": float(f[6])}
                )
            elif tag == "LWPOLYLINE" and len(f) >= 5:
                verts = []
                for tok in f[4:]:
                    ps = tok.split(",")
                    if len(ps) >= 3:
                        verts.append((float(ps[0]), float(ps[1]), float(ps[2])))
                records.append({"type": "LWPOLYLINE", "layer": f[1], "color": int(f[2]), "closed": f[3] == "1", "verts": verts})
            elif tag == "CIRCLE" and len(f) >= 6:
                records.append({"type": "CIRCLE", "layer": f[1], "color": int(f[2]), "cx": float(f[3]), "cy": float(f[4]), "r": float(f[5])})
            elif tag == "ARC" and len(f) >= 8:
                records.append(
                    {"type": "ARC", "layer": f[1], "color": int(f[2]), "cx": float(f[3]), "cy": float(f[4]), "r": float(f[5]), "sa": float(f[6]), "ea": float(f[7])}
                )
            elif tag in ("POINT", "INSERT") and len(f) >= 5:
                records.append({"type": tag, "layer": f[1], "color": int(f[2]), "x": float(f[3]), "y": float(f[4])})
            elif tag in ("TEXT", "MTEXT") and len(f) >= 8:
                records.append(
                    {"type": tag, "layer": f[1], "color": int(f[2]), "x": float(f[3]), "y": float(f[4]), "h": float(f[5]), "rot": float(f[6]), "text": f[7]}
                )
            elif tag == "DIMENSION" and len(f) >= 8:
                records.append(
                    {
                        "type": "DIMENSION",
                        "layer": f[1],
                        "color": int(f[2]),
                        "p10": parse_pt(f[3]),
                        "p11": parse_pt(f[4]),
                        "p13": parse_pt(f[5]),
                        "p14": parse_pt(f[6]),
                        "meas": float(f[7]) if f[7] else None,
                        "text": f[8] if len(f) >= 9 else "",
                    }
                )
        except Exception:
            continue

    svg_text = _render_preview_svg(drawing_rel, layers, records)
    tmp_dir = Path(tempfile.mkdtemp(prefix="preview-", dir=str(WORK)))
    try:
        svg_path = tmp_dir / "preview.svg"
        svg_path.write_text(svg_text, encoding="utf-8")
        ql = subprocess.run(
            ["qlmanage", "-t", "-s", str(max_size), "-o", str(tmp_dir), str(svg_path)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        png_path = tmp_dir / "preview.svg.png"
        if ql.returncode != 0 or not png_path.is_file():
            raise RuntimeError("Failed to render preview image.")
        png_bytes = png_path.read_bytes()
        saved_note = ""
        if out_png_path is not None:
            out_png_path.parent.mkdir(parents=True, exist_ok=True)
            out_png_path.write_bytes(png_bytes)
            saved_note = f" Saved PNG to {out_png_rel}."
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    b64 = base64.b64encode(png_bytes).decode("ascii")
    app_note = " Opened drawing in AutoCAD." if open_in_app else ""
    summary = _sanitize_text(
        f"Rendered preview of {drawing_rel} ({len(records)} model-space entities, {len(png_bytes)} bytes).{saved_note}{app_note}"
    )
    return {
        "content": [
            {"type": "image", "data": b64, "mimeType": "image/png"},
            {"type": "text", "text": summary},
        ]
    }


# ---------------------------------------------------------------------------
# Tool & Prompt schemas (platform-neutral, zero reserved words)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "autocad_status",
        "description": "Check AutoCAD engine availability, active project-relative drawing path, undo snapshot count, and optionally query the active drawing's units, extents, entity count, and layers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path to inspect instead of the active drawing.",
                },
                "include_drawing": {
                    "type": "boolean",
                    "description": "When true (default) and a drawing is selected, read its metadata.",
                    "default": True,
                },
            },
        },
    },
    {
        "name": "autocad_open",
        "description": "Select a project-relative .dwg/.dxf drawing as the active working file (or create a new .dwg from the metric template when create_if_missing is true), verify it, and optionally open it in the AutoCAD application.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Project-relative path to a .dwg or .dxf file (e.g. 'plan.dwg' or 'drawings/plan.dwg').",
                },
                "create_if_missing": {
                    "type": "boolean",
                    "description": "When true and a .dwg file does not exist, create it from the metric acadiso.dwt template.",
                    "default": False,
                },
                "open_in_app": {
                    "type": "boolean",
                    "description": "Also open the drawing in the AutoCAD application window (default false).",
                    "default": False,
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "autocad_draw",
        "description": "Create layers and draw entities into the .dwg in one atomic CAD transaction (automatically saving an undo snapshot first). Supports line, polyline, rectangle, circle, arc, point, text, mtext, insert, dim_linear, and dim_aligned. For >30 entities or large inputs, write a JSON spec file in the project folder and pass its relative path via 'spec_file'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "description": "Entity objects with 'type', optional 'layer' and 'color' (ACI 1-256), plus type fields: line{start,end}, polyline{points,closed?,bulges?}, rectangle{corner1,corner2}, circle{center,radius}, arc{center,radius,start_angle,end_angle}, point{at}, text{at,text,height?,rotation?,style?}, mtext{at,text,height?,width?}, insert{block,at,scale?,rotation?}, dim_linear{p1,p2,dim_at,rotation?}, dim_aligned{p1,p2,dim_at}.",
                    "items": {"type": "object"},
                },
                "spec_file": {
                    "type": "string",
                    "description": "Project-relative path to a JSON spec file ({insunits?, layers?, entities: [...]}). Use this for >30 entities.",
                },
                "layers": {
                    "type": "array",
                    "description": "Optional layer definitions [{name, color?, linetype?}] created if missing.",
                    "items": {"type": "object"},
                },
                "insunits": {
                    "type": "integer",
                    "description": "Optional INSUNITS value to set before drawing (e.g. 4=mm, 5=cm, 6=m).",
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
                "zoom_extents": {
                    "type": "boolean",
                    "description": "Run _.ZOOM _E before saving (default true).",
                    "default": True,
                },
            },
        },
    },
    {
        "name": "autocad_entities",
        "description": "Read model-space entities from the .dwg as tab-separated lines (handle, type, layer, coordinates/radius/angles/text). For large drawings, pass a project-relative 'to_file' path to write all matching entities to a TSV file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": {
                    "type": "string",
                    "description": "Layer name or AutoCAD wildcard filter (default '*').",
                    "default": "*",
                },
                "types": {
                    "type": "string",
                    "description": "DXF entity type(s) or wildcard filter, e.g. 'LINE,LWPOLYLINE' (default '*').",
                    "default": "*",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum entities to return inline (default 200; ignored when 'to_file' is set).",
                    "default": 200,
                },
                "to_file": {
                    "type": "string",
                    "description": "Optional project-relative TSV file path to export all matching entities.",
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
            },
        },
    },
    {
        "name": "autocad_modify",
        "description": "Bulk-modify model-space entities by handle (from autocad_draw or autocad_entities) in one atomic transaction with an automatic undo snapshot: erase, move by [dx, dy], change layer, or set ACI color (1-256).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Entity handles to modify.",
                },
                "erase": {
                    "type": "boolean",
                    "description": "When true, delete the specified entities.",
                    "default": False,
                },
                "move": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "Translation vector [dx, dy] in drawing units.",
                },
                "layer": {
                    "type": "string",
                    "description": "Target layer name.",
                },
                "color": {
                    "type": "integer",
                    "description": "ACI color index (1-255, or 256 for ByLayer).",
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
            },
            "required": ["handles"],
        },
    },
    {
        "name": "autocad_lisp",
        "description": "Execute pure AutoLISP against the drawing and return the value of the last expression. ActiveX functions (vla-*/vlax-*) are not supported. Defaults to read-only; set save=true to persist changes atomically. For scripts over ~3 KB, save a .lsp file in the project folder and pass its relative path via 'file'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Inline AutoLISP code (keep under ~3 KB; use 'file' for larger scripts).",
                },
                "file": {
                    "type": "string",
                    "description": "Project-relative path to a .lsp file to execute.",
                },
                "save": {
                    "type": "boolean",
                    "description": "Persist drawing modifications back to disk with an undo snapshot (default false).",
                    "default": False,
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Maximum seconds to wait (10..300, default 60).",
                    "default": 60,
                },
            },
        },
    },
    {
        "name": "autocad_command",
        "description": "Run a native language-independent AutoCAD command sequence (e.g. '_.PURGE _A * _N' or '_.CIRCLE 0,0 10'). Pass 'args' when tokens contain spaces or empty Enter strings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Whitespace-separated command tokens (used when 'args' is omitted).",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Explicit list of command tokens passed to AutoLISP (command ...). Takes precedence over 'command'.",
                },
                "save": {
                    "type": "boolean",
                    "description": "Persist changes back to the drawing with an undo snapshot (default true).",
                    "default": True,
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Maximum seconds to wait (10..300, default 60).",
                    "default": 60,
                },
            },
        },
    },
    {
        "name": "autocad_undo",
        "description": "Roll back the drawing by restoring the pre-write snapshot from the last write operation (or N steps back).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "integer",
                    "description": "Number of write operations to roll back (default 1).",
                    "default": 1,
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
            },
        },
    },
    {
        "name": "autocad_export",
        "description": "Save a copy of the drawing to a new project-relative .dwg file (saveas) or export to .dxf (export_dxf) via native AutoCAD _.SAVEAS.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["saveas", "export_dxf"],
                    "description": "Export operation to perform.",
                },
                "path": {
                    "type": "string",
                    "description": "Project-relative output file path.",
                },
                "format": {
                    "type": "string",
                    "description": "Optional DWG version for saveas (e.g. '2018', '2013', '2010').",
                },
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative source .dwg/.dxf path overriding the active drawing.",
                },
            },
            "required": ["action", "path"],
        },
    },
    {
        "name": "autocad_preview",
        "description": "Render a dark-canvas PNG preview of the drawing's actual geometry read back from the CAD engine for visual inspection. Optionally opens the .dwg in the AutoCAD application when open_in_app is true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "drawing": {
                    "type": "string",
                    "description": "Optional project-relative .dwg/.dxf path overriding the active drawing.",
                },
                "max_size": {
                    "type": "integer",
                    "description": "Maximum pixel dimension of the returned PNG (200..4096, default 1600).",
                    "default": 1600,
                },
                "out_png": {
                    "type": "string",
                    "description": "Optional project-relative path to also save the rendered PNG.",
                },
                "open_in_app": {
                    "type": "boolean",
                    "description": "When true, also open the drawing in the AutoCAD application for interactive review (default false).",
                    "default": False,
                },
            },
        },
    },
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "autocad_drafting_guide",
        "description": "Step-by-step workflow for drafting accurately in AutoCAD.",
        "arguments": [
            {
                "name": "request",
                "description": "What to draw",
                "required": False,
            }
        ],
    }
]

DRAFTING_GUIDE_TEXT = """Follow this measured workflow when drafting in AutoCAD, and reply to the user in the user's language:

1. Check status and select drawing: call `autocad_status`. Then call `autocad_open` with a project-relative `.dwg` path (pass `create_if_missing: true` when starting a new drawing). Always use project-relative paths.
2. Confirm units and dimensions: check `insunits` and list every required dimension from the user's specification. Never invent missing dimensions, tolerances, or coordinates—ask the user to clarify any missing values before drawing.
3. Plan layers and batch geometry: define clean layers (with colors and linetypes) and draw in batches using `autocad_draw`. Whenever a batch exceeds ~30 entities (or arguments approach ~3 KB), write a JSON spec file in the project folder and pass its relative path via `spec_file`.
4. Read back and verify geometry: call `autocad_entities` and `autocad_status` to read actual coordinates, radii, layers, and entity counts back from the saved `.dwg` and verify them against the requirements rather than assuming inputs succeeded.
5. Add annotations and dimensions: place `dim_linear`, `dim_aligned`, `text`, or `mtext` on dedicated annotation layers referencing verified feature coordinates.
6. Visual check and handoff: call `autocad_preview` to inspect layout, overlaps, text readability, and completeness. When finished, pass `open_in_app: true` (or ask the user) to open the verified `.dwg` in AutoCAD.
7. Recovery: every write saves an automatic snapshot—call `autocad_undo` to roll back cleanly if a batch looks wrong.
8. AutoLISP constraints: when using `autocad_lisp`, write pure AutoLISP only (`entmake`, `entget`, `entmod`, `ssget`, `tblsearch`, `getvar`, `setvar`, `command`); ActiveX (`vla-*` / `vlax-*`) functions are not supported. For scripts over ~3 KB, save a `.lsp` file in the project folder and pass its relative path via `file`."""


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 stdio transport
# ---------------------------------------------------------------------------


def _ok_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": _sanitize_text(text)}]}


def _ok_json(payload: Any) -> dict[str, Any]:
    return _ok_text(_truncate_text(json.dumps(payload, indent=2, ensure_ascii=False)))


def _err_result(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": _sanitize_text(message)}]}


TOOL_DISPATCH = {
    "autocad_status": tool_status,
    "autocad_open": tool_open,
    "autocad_draw": tool_draw,
    "autocad_entities": tool_entities,
    "autocad_modify": tool_modify,
    "autocad_lisp": tool_lisp,
    "autocad_command": tool_command,
    "autocad_undo": tool_undo,
    "autocad_export": tool_export,
    "autocad_preview": tool_preview,
}


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    fn = TOOL_DISPATCH.get(name)
    if fn is None:
        return _err_result(f"Unknown tool: {name}")
    try:
        return fn(arguments or {})
    except Exception as exc:
        return _err_result(str(exc) or exc.__class__.__name__)


def handle_prompt_get(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name != "autocad_drafting_guide":
        raise KeyError(f"Unknown prompt: {name}")
    text = DRAFTING_GUIDE_TEXT
    req = str((arguments or {}).get("request") or "").strip()
    if req:
        text = f"{text}\n\nUser request:\n{req}"
    return {
        "description": "Step-by-step workflow for drafting accurately in AutoCAD.",
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": text},
            }
        ],
    }


def dispatch_request(msg: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return (
            {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
            None,
        )
    if method == "ping":
        return {}, None
    if method == "tools/list":
        return {"tools": TOOLS}, None
    if method == "tools/call":
        return handle_tool_call(str(params.get("name") or ""), params.get("arguments") or {}), None
    if method == "prompts/list":
        return {"prompts": PROMPTS}, None
    if method == "prompts/get":
        try:
            return handle_prompt_get(str(params.get("name") or ""), params.get("arguments") or {}), None
        except KeyError as exc:
            return None, {"code": -32602, "message": str(exc)}
    return None, {"code": -32601, "message": f"Method not found: {method}"}


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        result, error = dispatch_request(request)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
