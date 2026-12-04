#!/usr/bin/env python3
"""Stdlib-only single-tool MCP server for AutoCAD drafting inside PROJECT_DIR.

Exposes one unified `autocad` tool routed by `action`, with automatic first-use
local environment discovery (application path, bundle identifier, DWG format,
and metric template) persisted to ~/.autocad-bridge/config.json and overridden
by plugin settings environment variables whenever configured.

All model-facing paths are strictly constrained to project-relative paths inside
PROJECT_DIR, and all model-facing outputs are sanitized against local path,
username, hostname, and OS fingerprint leaks.
"""

from __future__ import annotations

import base64
import datetime
import getpass
import glob
import hashlib
import html
import json
import math
import os
import plistlib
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
VALID_DWG_FORMATS = ("2018", "2013", "2010", "2007", "2004", "2000")

PROJECT_DIR_RAW = Path(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].strip() else Path.cwd()
PROJECT_DIR = PROJECT_DIR_RAW.resolve()
WORK = Path.home() / ".autocad-bridge"
CONFIG_FILE = WORK / "config.json"
HISTORY_DIR = WORK / "history"

_LOCK = threading.Lock()
_ACTIVE_DWG: Path | None = None
_RESOLVED_CFG: dict[str, Any] | None = None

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


# ---------------------------------------------------------------------------
# First-use auto-configuration & env-var override (strictly host-local)
# ---------------------------------------------------------------------------


def _engine_in_app(app_path: Path) -> Path:
    return app_path / "Contents" / "Helpers" / "AcCoreConsole.app" / "Contents" / "MacOS" / "AcCoreConsole"


def _read_bundle_id_from_app(app_path: Path) -> str:
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return ""
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        bid = str(info.get("CFBundleIdentifier") or "").strip()
        return bid
    except Exception:
        return ""


def _discover_app_bundle() -> Path | None:
    if sys.platform != "darwin":
        return None
    candidates: list[tuple[int, str, Path]] = []
    for raw in glob.glob("/Applications/Autodesk/AutoCAD */AutoCAD *.app"):
        if "AutoCAD LT" in raw or "Plot Style" in raw or "Remove " in raw:
            continue
        p = Path(raw)
        if _engine_in_app(p).is_file():
            ym = re.search(r"(\d{4})", p.name)
            year = int(ym.group(1)) if ym else 0
            candidates.append((year, p.name, p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _discover_template_dwt(app_path: str, bundle_id: str) -> Path | None:
    if sys.platform != "darwin":
        return None
    ym = re.search(r"(\d{4})", app_path) or re.search(r"(\d{4})", bundle_id)
    year = ym.group(1) if ym else ""
    autodesk_dir = Path.home() / "Library" / "Application Support" / "Autodesk"
    patterns: list[str] = []
    if year:
        patterns.extend(
            [
                str(autodesk_dir / f"AutoCAD {year}" / "*" / "local" / "@zh_CN@" / "Template" / "acadiso.dwt"),
                str(autodesk_dir / f"AutoCAD {year}" / "*" / "local" / "@en@" / "Template" / "acadiso.dwt"),
                str(autodesk_dir / f"AutoCAD {year}" / "**" / "acadiso.dwt"),
            ]
        )
    patterns.append(str(autodesk_dir / "AutoCAD *" / "**" / "acadiso.dwt"))
    for pat in patterns:
        matches = sorted(glob.glob(pat, recursive=True), reverse=True)
        for item in matches:
            if "AutoCAD LT" in item:
                continue
            p = Path(item)
            if p.is_file():
                return p
    return None


def _load_saved_config() -> dict[str, Any]:
    if not CONFIG_FILE.is_file():
        return {}
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_saved_config(cfg: dict[str, Any]) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=str(WORK))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, CONFIG_FILE)
    except Exception:
        tmp_path.unlink(missing_ok=True)


def ensure_configured(*, force_redetect: bool = False) -> dict[str, Any]:
    """Resolve effective local AutoCAD config, auto-detecting and persisting on first use.

    Precedence:
      1. Explicit plugin settings env vars (AUTOCAD_APP_PATH, AUTOCAD_BUNDLE_ID, AUTOCAD_DWG_FORMAT)
      2. Persisted auto-detected config (~/.autocad-bridge/config.json) if still valid on disk
      3. Fresh local discovery (newest full AutoCAD .app, Info.plist bundle ID, acadiso.dwt, DWG 2018)
    """
    global _RESOLVED_CFG
    if _RESOLVED_CFG is not None and not force_redetect:
        return _RESOLVED_CFG

    env_app = (os.environ.get("AUTOCAD_APP_PATH") or "").strip()
    env_bundle = (os.environ.get("AUTOCAD_BUNDLE_ID") or "").strip()
    env_fmt = (os.environ.get("AUTOCAD_DWG_FORMAT") or "").strip()

    saved = {} if force_redetect else _load_saved_config()
    changed = force_redetect or not CONFIG_FILE.is_file()

    # 1. Application path
    app_path = ""
    app_source = "auto"
    if env_app:
        app_path = env_app
        app_source = "env"
    else:
        saved_app = str(saved.get("app_path") or "").strip()
        if saved_app and _engine_in_app(Path(saved_app)).is_file():
            app_path = saved_app
            app_source = "saved"
        else:
            found = _discover_app_bundle()
            if found is not None:
                app_path = str(found)
                changed = True

    # 2. Bundle identifier
    bundle_id = ""
    bundle_source = "auto"
    if env_bundle:
        bundle_id = env_bundle
        bundle_source = "env"
    elif app_path:
        detected_bid = _read_bundle_id_from_app(Path(app_path))
        if detected_bid:
            bundle_id = detected_bid
            if saved.get("bundle_id") != bundle_id:
                changed = True
        elif saved.get("bundle_id"):
            bundle_id = str(saved["bundle_id"]).strip()
            bundle_source = "saved"

    # 3. Default DWG format
    if env_fmt in VALID_DWG_FORMATS:
        dwg_format = env_fmt
        fmt_source = "env"
    elif str(saved.get("dwg_format") or "") in VALID_DWG_FORMATS:
        dwg_format = str(saved["dwg_format"])
        fmt_source = "saved"
    else:
        dwg_format = "2018"
        fmt_source = "auto"
        changed = True

    # 4. Metric template
    template_dwt = ""
    saved_tpl = str(saved.get("template_dwt") or "").strip()
    if not force_redetect and saved_tpl and Path(saved_tpl).is_file():
        template_dwt = saved_tpl
    else:
        tpl = _discover_template_dwt(app_path, bundle_id)
        if tpl is not None:
            template_dwt = str(tpl)
            if template_dwt != saved_tpl:
                changed = True

    engine_path = str(_engine_in_app(Path(app_path))) if app_path and _engine_in_app(Path(app_path)).is_file() else ""

    cfg: dict[str, Any] = {
        "app_path": app_path,
        "engine_path": engine_path,
        "bundle_id": bundle_id,
        "dwg_format": dwg_format,
        "template_dwt": template_dwt,
        "sources": {
            "app_path": app_source,
            "bundle_id": bundle_source,
            "dwg_format": fmt_source,
        },
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }

    if changed and sys.platform == "darwin":
        try:
            _write_saved_config(
                {
                    "app_path": app_path,
                    "bundle_id": bundle_id,
                    "dwg_format": dwg_format,
                    "template_dwt": template_dwt,
                    "updated_at": cfg["updated_at"],
                }
            )
        except Exception as exc:
            print(f"[autocad] could not persist local config: {exc}", file=sys.stderr)

    _RESOLVED_CFG = cfg
    return cfg


def _require_engine_binary() -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("This tool requires a local AutoCAD installation.")
    cfg = ensure_configured()
    eng = Path(cfg["engine_path"]) if cfg.get("engine_path") else None
    if eng is None or not eng.is_file():
        cfg = ensure_configured(force_redetect=True)
        eng = Path(cfg["engine_path"]) if cfg.get("engine_path") else None
    if eng is None or not eng.is_file():
        raise FileNotFoundError(
            "Local AutoCAD command engine not found. Install full AutoCAD or set the application path in plugin settings."
        )
    return eng


def _require_template_dwt() -> Path:
    cfg = ensure_configured()
    tpl = Path(cfg["template_dwt"]) if cfg.get("template_dwt") else None
    if tpl is None or not tpl.is_file():
        cfg = ensure_configured(force_redetect=True)
        tpl = Path(cfg["template_dwt"]) if cfg.get("template_dwt") else None
    if tpl is None or not tpl.is_file():
        raise FileNotFoundError("Could not locate the metric acadiso.dwt template. Open an existing .dwg file instead.")
    return tpl


def _open_in_cad_app(path: Path) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("Opening drawings interactively requires the local AutoCAD application.")
    cfg = ensure_configured()
    app = Path(cfg["app_path"]) if cfg.get("app_path") else None
    if app is not None and app.is_dir():
        subprocess.run(["open", "-a", str(app), str(path)], check=True, timeout=30)
    elif cfg.get("bundle_id"):
        subprocess.run(["open", "-b", cfg["bundle_id"], str(path)], check=True, timeout=30)
    else:
        raise FileNotFoundError("Local AutoCAD application not found. Configure application path in plugin settings.")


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

    if not allow_missing and not cur.is_file():
        raise FileNotFoundError(f"File not found in project: {rel_posix}")
    return cur, rel_posix


def _list_project_drawings(max_items: int = 50) -> list[str]:
    """Return sorted project-relative .dwg/.dxf paths without exposing host paths."""
    skip_dirs = _EXCLUDED_SEGMENTS | {"node_modules", ".venv", "venv", "__pycache__", ".idea", ".vscode"}
    found: list[str] = []
    if not PROJECT_DIR.is_dir():
        return found
    for root, dirs, files in os.walk(PROJECT_DIR, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if d not in skip_dirs and not d.startswith(".") and not _is_symlink(Path(root) / d)
        )
        for fname in sorted(files):
            low = fname.lower()
            if not (low.endswith(".dwg") or low.endswith(".dxf")):
                continue
            fp = Path(root) / fname
            if _is_symlink(fp):
                continue
            rel = to_project_rel(fp)
            if rel and not rel.startswith("/"):
                found.append(rel)
                if len(found) >= max_items:
                    return found
    return found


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
            if norm.startswith("/private/"):
                lits.append((norm[len("/private"):], repl))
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
    return _sanitize_text("\n".join(kept[-20:])[-1000:])


def _truncate_text(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    suffix = "\n... [output truncated at 20000 characters; use to_file or narrow the query to retrieve full output]"
    return text[: MAX_TEXT_CHARS - len(suffix)] + suffix


# ---------------------------------------------------------------------------
# Active drawing & atomic undo snapshot stack
# ---------------------------------------------------------------------------


def _resolve_drawing(drawing_arg: str | None) -> tuple[Path, str]:
    if drawing_arg and str(drawing_arg).strip():
        return resolve_project_path(str(drawing_arg).strip(), allow_missing=False)
    if _ACTIVE_DWG is None:
        raise RuntimeError("No active drawing selected: call autocad(action='open', path='...') first (or pass 'drawing').")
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
    eng = _require_engine_binary()
    cfg = ensure_configured()
    dwg_fmt = cfg.get("dwg_format") or "2018"

    WORK.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=str(WORK)))
    t_limit = max(10.0, min(float(timeout), 300.0))

    try:
        lsp_file = run_dir / "run.lsp"
        out_file = run_dir / "out.txt"
        done_file = run_dir / "done"
        scr_file = run_dir / "run.scr"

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
                scr_lines.extend(["_.SAVEAS", dwg_fmt, staged_out.as_posix()])
        elif export_to is not None:
            ext = export_to.suffix.lower()
            staged_out = run_dir / f"export{ext or '.dwg'}"
            if ext == ".dxf" or (export_format or "").upper() == "DXF":
                scr_lines.extend(["_.SAVEAS", "DXF", "16", staged_out.as_posix()])
            else:
                fmt = export_format or dwg_fmt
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
# Entity drawing LISP builder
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
    explicit: set[str] = set()
    for lay in layers:
        if not isinstance(lay, dict) or not lay.get("name"):
            raise ValueError("Each layer definition must be an object with a non-empty 'name'.")
        lname = str(lay["name"])
        defined[lname] = lay
        explicit.add(lname)
    for lname in sorted(entity_layers):
        if lname and lname not in defined:
            defined[lname] = {"name": lname, "color": 7}

    parts: list[str] = []
    for lname, spec in defined.items():
        if lname == "0" and lname not in explicit:
            continue
        has_color = "color" in spec and spec["color"] is not None
        color = int(spec.get("color", 7)) if has_color else 7
        if not (1 <= color <= 256):
            raise ValueError(f"Layer {lname!r} color must be 1..256, got {color}")
        lt = spec.get("linetype")
        lw_raw = spec.get("lineweight")
        plot_raw = spec.get("plot")
        l_esc = lsp_str(lname)
        lt_pair = ""
        lt_esc = ""
        if lt:
            lt_s = str(lt).strip()
            if lt_s:
                lt_esc = lsp_str(lt_s)
                parts.append(
                    f'(if (not (tblsearch "LTYPE" {lt_esc})) '
                    f'(vl-catch-all-apply \'command (list "_.-LINETYPE" "_L" {lt_esc} "acadiso.lin" "")))'
                )
                lt_pair = f" (cons 6 {lt_esc})"
        lw_pair = ""
        lw_val: int | None = None
        if lw_raw is not None:
            lw_val = int(lw_raw)
            if lw_val not in (-3, -2, -1) and not (0 <= lw_val <= 211):
                raise ValueError(f"Layer {lname!r} lineweight must be -3 or 0..211 (hundredths of mm), got {lw_val}")
            lw_pair = f" (cons 370 {lw_val})"
        plot_pair = ""
        plot_flag: int | None = None
        if plot_raw is not None:
            plot_flag = 1 if bool(plot_raw) else 0
            plot_pair = f" (cons 290 {plot_flag})"

        create_expr = (
            f'(entmake (list (cons 0 "LAYER") (cons 100 "AcDbSymbolTableRecord") '
            f'(cons 100 "AcDbLayerTableRecord") (cons 2 {l_esc}) (cons 70 0) '
            f'(cons 62 {color}){lt_pair}{lw_pair}{plot_pair}))'
        )
        if lname in explicit:
            mod_ops: list[str] = []
            if has_color:
                mod_ops.append(f"(setq _le (subst (cons 62 {color}) (assoc 62 _le) _le))")
            if lt_esc:
                mod_ops.append(
                    f"(setq _le (if (assoc 6 _le) (subst (cons 6 {lt_esc}) (assoc 6 _le) _le) (append _le (list (cons 6 {lt_esc})))))"
                )
            if lw_val is not None:
                mod_ops.append(
                    f"(setq _le (if (assoc 370 _le) (subst (cons 370 {lw_val}) (assoc 370 _le) _le) (append _le (list (cons 370 {lw_val})))))"
                )
            if plot_flag is not None:
                mod_ops.append(
                    f"(setq _le (if (assoc 290 _le) (subst (cons 290 {plot_flag}) (assoc 290 _le) _le) (append _le (list (cons 290 {plot_flag})))))"
                )
            if mod_ops:
                update_expr = (
                    f'(progn (setq _le (entget (tblobjname "LAYER" {l_esc}))) '
                    f'{" ".join(mod_ops)} (entmod _le))'
                )
                parts.append(f'(if (not (tblsearch "LAYER" {l_esc})) {create_expr} {update_expr})')
            else:
                parts.append(f'(if (not (tblsearch "LAYER" {l_esc})) {create_expr})')
        else:
            parts.append(f'(if (not (tblsearch "LAYER" {l_esc})) {create_expr})')
    return "\n".join(parts)


def _post_cmd_props(lay_name: str, lay: str, ent: dict[str, Any]) -> str:
    post_ops: list[str] = []
    if lay_name != "0":
        post_ops.append(f"(setq _ed (entget _nl)) (entmod (subst (cons 8 {lay}) (assoc 8 _ed) _ed))")
    if "color" in ent and ent["color"] is not None:
        c = int(ent["color"])
        if not (1 <= c <= 256):
            raise ValueError(f"color must be an ACI integer 1..256, got {c}")
        post_ops.append(
            f"(setq _ed (entget _nl)) "
            f"(entmod (if (assoc 62 _ed) (subst (cons 62 {c}) (assoc 62 _ed) _ed) (append _ed (list (cons 62 {c})))))"
        )
    if not post_ops:
        return ""
    return f"(setq _nl (entlast)) (if (and _nl (not (equal _nl _l))) (progn {' '.join(post_ops)}))"


_TEXT_ALIGN_MAP: dict[str, tuple[int, int]] = {
    "left": (0, 0),
    "center": (1, 0),
    "right": (2, 0),
    "middle": (4, 0),
    "bottom_left": (0, 1),
    "bottom_center": (1, 1),
    "bottom_right": (2, 1),
    "middle_left": (0, 2),
    "middle_center": (1, 2),
    "middle_right": (2, 2),
    "top_left": (0, 3),
    "top_center": (1, 3),
    "top_right": (2, 3),
}

_MTEXT_ATTACH_MAP: dict[str, int] = {
    "tl": 1, "top_left": 1,
    "tc": 2, "top_center": 2,
    "tr": 3, "top_right": 3,
    "ml": 4, "middle_left": 4,
    "mc": 5, "middle_center": 5,
    "mr": 6, "middle_right": 6,
    "bl": 7, "bottom_left": 7,
    "bc": 8, "bottom_center": 8,
    "br": 9, "bottom_right": 9,
}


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

    if etype == "polygon":
        c = ent["center"]
        cx, cy = float(c[0]), float(c[1])
        r = float(ent["radius"])
        sides = int(ent.get("sides", 6))
        if sides < 3 or r <= 0:
            raise ValueError(f"polygon at index {idx} requires sides >= 3 and radius > 0")
        rot = math.radians(float(ent.get("rotation", 0.0)))
        if ent.get("inscribed", True) is False:
            r = r / math.cos(math.pi / sides)
        verts = " ".join(
            f"(cons 10 (list {fmt_num(cx + r * math.cos(rot + 2.0 * math.pi * k / sides))} "
            f"{fmt_num(cy + r * math.sin(rot + 2.0 * math.pi * k / sides))}))"
            for k in range(sides)
        )
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPolyline") (cons 90 {sides}) (cons 70 1) {verts})))'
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

    if etype == "ellipse":
        ctr = fmt_pt_list(ent["center"], 0.0)
        if "major_axis" in ent and ent["major_axis"] is not None:
            ma = ent["major_axis"]
            mx, my = float(ma[0]), float(ma[1])
            ratio = float(ent.get("ratio", 0.5))
        else:
            rx = float(ent["rx"])
            ry = float(ent["ry"])
            if rx <= 0 or ry <= 0:
                raise ValueError(f"ellipse at index {idx} requires positive rx and ry")
            rot = math.radians(float(ent.get("rotation", 0.0)))
            if rx >= ry:
                mx, my = rx * math.cos(rot), rx * math.sin(rot)
                ratio = ry / rx
            else:
                mx, my = ry * math.cos(rot + math.pi / 2.0), ry * math.sin(rot + math.pi / 2.0)
                ratio = rx / ry
        if not (0.0 < ratio <= 1.0):
            raise ValueError(f"ellipse ratio at index {idx} must be in (0, 1], got {ratio}")
        sp = fmt_num(float(ent.get("start_param", 0.0)))
        ep = fmt_num(float(ent.get("end_param", 2.0 * math.pi)))
        maj = f"(list {fmt_num(mx)} {fmt_num(my)} 0.0)"
        return (
            f'(_mk {idx} (entmake (list (cons 0 "ELLIPSE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbEllipse") (cons 10 {ctr}) (cons 11 {maj}) (cons 40 {fmt_num(ratio)}) '
            f'(cons 41 {sp}) (cons 42 {ep}))))'
        )

    if etype == "spline":
        pts = ent.get("points")
        closed = bool(ent.get("closed", False))
        min_pts = 3 if closed else 2
        if not isinstance(pts, list) or len(pts) < min_pts:
            raise ValueError(f"spline at index {idx} requires at least {min_pts} points")
        pt_tokens = " ".join(f'"_non" {lsp_str(fmt_pt_cmd(p))}' for p in pts)
        tail = '"_C" ""' if closed else '"" "" ""'
        cmd_expr = f'(command "_.SPLINE" {pt_tokens} {tail})'
        return f"(setq _l (entlast)) {cmd_expr} {_post_cmd_props(lay_name, lay, ent)} (_mkc {idx} _l)"

    if etype == "hatch":
        pattern = str(ent.get("pattern") or "SOLID").strip() or "SOLID"
        scale = float(ent.get("scale", 1.0))
        angle = float(ent.get("angle", 0.0))
        boundary = ent.get("boundary")
        b_handles = ent.get("boundary_handles")
        keep_boundary = bool(ent.get("keep_boundary", False))
        if not boundary and not b_handles:
            raise ValueError(f"hatch at index {idx} requires 'boundary' points or 'boundary_handles'.")
        setup_parts: list[str] = ["(setq _hb nil _hs (ssadd))"]
        cleanup_part = ""
        if b_handles:
            for bh in b_handles:
                setup_parts.append(f"(if (setq _he (handent {lsp_str(str(bh))})) (ssadd _he _hs))")
        if boundary:
            if not isinstance(boundary, list) or len(boundary) < 3:
                raise ValueError(f"hatch boundary at index {idx} requires at least 3 points")
            verts = " ".join(f"(cons 10 {fmt_pt_list(pt, None)})" for pt in boundary)
            setup_parts.append(
                f'(if (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}) '
                f'(cons 100 "AcDbPolyline") (cons 90 {len(boundary)}) (cons 70 1) {verts})) '
                f'(progn (setq _hb (entlast)) (ssadd _hb _hs)))'
            )
            if not keep_boundary:
                cleanup_part = "(if _hb (entdel _hb))"
        if pattern.upper() == "SOLID":
            h_cmd = '(command "_.-HATCH" "_P" "SOLID" "_S" _hs "" "")'
        else:
            h_cmd = f'(command "_.-HATCH" "_P" {lsp_str(pattern)} {fmt_num(scale)} {fmt_num(angle)} "_S" _hs "" "")'
        return (
            f'{" ".join(setup_parts)} (setq _l (entlast)) '
            f'(if (> (sslength _hs) 0) {h_cmd}) '
            f'{_post_cmd_props(lay_name, lay, ent)} {cleanup_part} (_mkc {idx} _l)'
        )

    if etype == "solid":
        pts = ent.get("points")
        if not isinstance(pts, list) or len(pts) not in (3, 4):
            raise ValueError(f"solid at index {idx} requires 3 or 4 points")
        p0 = fmt_pt_list(pts[0], 0.0)
        p1 = fmt_pt_list(pts[1], 0.0)
        p2 = fmt_pt_list(pts[3] if len(pts) == 4 else pts[2], 0.0)
        p3 = fmt_pt_list(pts[2], 0.0)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "SOLID") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbTrace") (cons 10 {p0}) (cons 11 {p1}) (cons 12 {p2}) (cons 13 {p3}))))'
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
        align_key = str(ent.get("align") or "left").strip().lower()
        if align_key not in _TEXT_ALIGN_MAP:
            raise ValueError(f"Unsupported text align at index {idx}: {align_key!r}")
        h_al, v_al = _TEXT_ALIGN_MAP[align_key]
        align_pairs = f" (cons 72 {h_al}) (cons 11 {at})" if (h_al or v_al) else ""
        valign_pair = f" (cons 73 {v_al})" if v_al else ""
        return (
            f'(_mk {idx} (entmake (list (cons 0 "TEXT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbText") (cons 10 {at}) (cons 40 {h}) (cons 1 {txt}) (cons 50 {rot}){style_pair}{align_pairs} '
            f'(cons 100 "AcDbText"){valign_pair})))'
        )

    if etype == "mtext":
        at = fmt_pt_list(ent["at"], 0.0)
        txt = lsp_str(str(ent["text"]))
        h = fmt_num(ent.get("height", 2.5))
        w = fmt_num(ent.get("width", 0.0))
        rot = fmt_num(math.radians(float(ent.get("rotation", 0.0))))
        att_raw = ent.get("attachment", 1)
        if isinstance(att_raw, str):
            att_key = att_raw.strip().lower()
            if att_key not in _MTEXT_ATTACH_MAP:
                raise ValueError(f"Unsupported mtext attachment at index {idx}: {att_raw!r}")
            att = _MTEXT_ATTACH_MAP[att_key]
        else:
            att = int(att_raw)
            if not (1 <= att <= 9):
                raise ValueError(f"mtext attachment at index {idx} must be 1..9, got {att}")
        return (
            f'(_mk {idx} (entmake (list (cons 0 "MTEXT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbMText") (cons 10 {at}) (cons 40 {h}) (cons 41 {w}) (cons 71 {att}) '
            f'(cons 50 {rot}) (cons 1 {txt}))))'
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
        return f"(setq _l (entlast)) {cmd_expr} {_post_cmd_props(lay_name, lay, ent)} (_mkc {idx} _l)"

    if etype in ("dim_radius", "dim_diameter"):
        cmd_name = "_.DIMRADIUS" if etype == "dim_radius" else "_.DIMDIAMETER"
        dim_at = lsp_str(fmt_pt_cmd(ent["dim_at"]))
        ang = math.radians(float(ent.get("angle", 45.0)))
        if ent.get("handle"):
            h_s = lsp_str(str(ent["handle"]))
            if ent.get("pick_point"):
                pk = fmt_pt_list(ent["pick_point"], 0.0)
                find_expr = f"(setq _dt (handent {h_s}) _dp {pk})"
            else:
                find_expr = (
                    f"(setq _dt (handent {h_s}) _de (if _dt (entget _dt)) "
                    f"_dc (cdr (assoc 10 _de)) _dr (if (assoc 40 _de) (cdr (assoc 40 _de)) 1.0) "
                    f"_dp (if _dc (list (+ (car _dc) (* _dr {fmt_num(math.cos(ang))})) (+ (cadr _dc) (* _dr {fmt_num(math.sin(ang))})) 0.0)))"
                )
        else:
            c = ent["center"]
            cx, cy = float(c[0]), float(c[1])
            r = float(ent["radius"])
            px, py = cx + r * math.cos(ang), cy + r * math.sin(ang)
            find_expr = (
                f'(setq _dt nil _dp (list {fmt_num(px)} {fmt_num(py)} 0.0) '
                f'_dss (ssget "_X" (list (cons 0 "CIRCLE,ARC") (cons 410 "Model"))) _di 0) '
                f'(if _dss (while (and (not _dt) (< _di (sslength _dss))) '
                f'(setq _cand (ssname _dss _di) _ce2 (entget _cand) _cc (cdr (assoc 10 _ce2)) _cr (cdr (assoc 40 _ce2))) '
                f'(if (and _cc _cr (< (abs (- (car _cc) {fmt_num(cx)})) 1e-3) (< (abs (- (cadr _cc) {fmt_num(cy)})) 1e-3) '
                f'(< (abs (- _cr {fmt_num(r)})) 1e-3)) (setq _dt _cand)) (setq _di (1+ _di))))'
            )
        return (
            f"{find_expr} (setq _l (entlast)) "
            f'(if (and _dt _dp) (command "{cmd_name}" (list _dt _dp) "_non" {dim_at})) '
            f"{_post_cmd_props(lay_name, lay, ent)} (_mkc {idx} _l)"
        )

    if etype == "dim_angular":
        vx = lsp_str(fmt_pt_cmd(ent["vertex"]))
        p1 = lsp_str(fmt_pt_cmd(ent["p1"]))
        p2 = lsp_str(fmt_pt_cmd(ent["p2"]))
        dim_at = lsp_str(fmt_pt_cmd(ent["dim_at"]))
        cmd_expr = f'(command "_.DIMANGULAR" "" "_non" {vx} "_non" {p1} "_non" {p2} "_non" {dim_at})'
        return f"(setq _l (entlast)) {cmd_expr} {_post_cmd_props(lay_name, lay, ent)} (_mkc {idx} _l)"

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


def _sample_ellipse_pts(
    cx: float, cy: float, mx: float, my: float, ratio: float, sp: float, ep: float, steps: int = 48
) -> list[tuple[float, float]]:
    nx, ny = -my * ratio, mx * ratio
    span = ep - sp
    if span <= 1e-9:
        span += 2.0 * math.pi
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = sp + span * (i / steps)
        ct, st = math.cos(t), math.sin(t)
        pts.append((cx + mx * ct + nx * st, cy + my * ct + ny * st))
    return pts


def _eval_bspline(
    degree: int, knots: list[float], ctrl: list[tuple[float, float]], samples: int = 48
) -> list[tuple[float, float]]:
    n = len(ctrl)
    if n < 2:
        return list(ctrl)
    p = max(1, min(degree, n - 1))
    if len(knots) < n + p + 1:
        return list(ctrl)
    t_min = knots[p]
    t_max = knots[n]
    if not (math.isfinite(t_min) and math.isfinite(t_max)) or t_max <= t_min:
        return list(ctrl)

    def de_boor(t: float) -> tuple[float, float]:
        if t >= t_max:
            return ctrl[-1]
        k = p
        for idx in range(p, n):
            if knots[idx] <= t < knots[idx + 1]:
                k = idx
                break
        d = [ctrl[j] for j in range(k - p, k + 1)]
        for r in range(1, p + 1):
            for j in range(p, r - 1, -1):
                denom = knots[j + 1 + k - r] - knots[j + k - p]
                alpha = (t - knots[j + k - p]) / denom if abs(denom) > 1e-12 else 0.0
                x0, y0 = d[j - 1]
                x1, y1 = d[j]
                d[j] = ((1.0 - alpha) * x0 + alpha * x1, (1.0 - alpha) * y0 + alpha * y1)
        return d[p]

    out: list[tuple[float, float]] = []
    for i in range(samples + 1):
        t = t_min + (t_max - t_min) * (i / samples)
        out.append(de_boor(t))
    return out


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
        elif t == "ELLIPSE":
            pts = _sample_ellipse_pts(
                rec["cx"], rec["cy"], rec["mx"], rec["my"], rec["ratio"], rec["sp"], rec["ep"]
            )
            rec["_pts"] = pts
            for px, py in pts:
                add_pt(px, py)
        elif t == "SPLINE":
            if rec.get("ctrl") and rec.get("knots"):
                pts = _eval_bspline(rec.get("deg", 3), rec["knots"], rec["ctrl"])
            else:
                pts = rec.get("fit") or rec.get("ctrl") or []
            rec["_pts"] = pts
            for px, py in pts:
                add_pt(px, py)
        elif t in ("SOLID", "3DFACE"):
            for px, py in rec["pts"]:
                add_pt(px, py)
        elif t == "HATCH":
            for loop in rec.get("loops", []):
                for px, py in loop:
                    add_pt(px, py)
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
        elif t in ("ELLIPSE", "SPLINE"):
            pts = rec.get("_pts") or []
            if len(pts) >= 2:
                d_str = " ".join(
                    (f"M {sx(px):.2f} {sy(py):.2f}" if i == 0 else f"L {sx(px):.2f} {sy(py):.2f}")
                    for i, (px, py) in enumerate(pts)
                )
                parts.append(
                    f'  <path d="{d_str}" fill="none" stroke="{col}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
                )
        elif t in ("SOLID", "3DFACE"):
            pts = rec.get("pts") or []
            if len(pts) >= 3:
                p_str = " ".join(f"{sx(px):.2f},{sy(py):.2f}" for px, py in pts)
                fill_op = "0.45" if t == "SOLID" else "0.18"
                parts.append(
                    f'  <polygon points="{p_str}" fill="{col}" fill-opacity="{fill_op}" stroke="{col}" stroke-width="1.5"/>'
                )
        elif t == "HATCH":
            loops = rec.get("loops") or []
            is_solid = bool(rec.get("solid", False))
            path_segs: list[str] = []
            for loop in loops:
                if len(loop) >= 2:
                    path_segs.append(f"M {sx(loop[0][0]):.2f} {sy(loop[0][1]):.2f}")
                    for px, py in loop[1:]:
                        path_segs.append(f"L {sx(px):.2f} {sy(py):.2f}")
                    path_segs.append("Z")
            if path_segs:
                fill_op = "0.35" if is_solid else "0.16"
                dash = "" if is_solid else ' stroke-dasharray="4 3"'
                parts.append(
                    f'  <path d="{" ".join(path_segs)}" fill="{col}" fill-opacity="{fill_op}" fill-rule="evenodd" '
                    f'stroke="{col}" stroke-width="1.2"{dash}/>'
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
# Action implementations (routed through the single `autocad` tool)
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


def act_setup(args: dict[str, Any]) -> dict[str, Any]:
    force = bool(args.get("redetect", True))
    with _LOCK:
        cfg = ensure_configured(force_redetect=force)
    return _ok_json(
        {
            "configured": bool(cfg.get("engine_path")),
            "available": bool(cfg.get("engine_path")),
            "template_available": bool(cfg.get("template_dwt")),
            "dwg_format": cfg.get("dwg_format", "2018"),
            "config_sources": cfg.get("sources", {}),
        }
    )


def act_status(args: dict[str, Any]) -> dict[str, Any]:
    include_drawing = bool(args.get("include_drawing", True))
    drawing_arg = str(args.get("drawing") or args.get("path") or "").strip()
    with _LOCK:
        cfg = ensure_configured()
    available = bool(cfg.get("engine_path"))

    target: Path | None = None
    target_rel = ""
    if drawing_arg:
        target, target_rel = resolve_project_path(drawing_arg, allow_missing=False)
    elif _ACTIVE_DWG is not None and _ACTIVE_DWG.is_file():
        target = _ACTIVE_DWG
        target_rel = to_project_rel(target)

    result: dict[str, Any] = {
        "available": available,
        "template_available": bool(cfg.get("template_dwt")),
        "dwg_format": cfg.get("dwg_format", "2018"),
        "config_sources": cfg.get("sources", {}),
        "active_drawing": target_rel,
        "project_drawings": _list_project_drawings(),
        "undo_steps_available": len(_list_snapshots(target)) if target else 0,
    }
    if target is not None and include_drawing and available:
        with _LOCK:
            result.update(_query_drawing_info(target))
    return _ok_json(result)


def act_open(args: dict[str, Any]) -> dict[str, Any]:
    global _ACTIVE_DWG
    _require_engine_binary()
    path_arg = str(args.get("path") or args.get("drawing") or "").strip()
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
            template = _require_template_dwt()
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


def act_draw(args: dict[str, Any]) -> dict[str, Any]:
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


def act_entities(args: dict[str, Any]) -> dict[str, Any]:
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
    (if (member _t '("CIRCLE" "ARC" "ELLIPSE"))
      (princ (strcat "\\t" (_s (cdr (assoc 40 _e)))) _f))
    (if (= _t "ARC")
      (princ (strcat "\\t" (_s (cdr (assoc 50 _e))) "\\t" (_s (cdr (assoc 51 _e)))) _f))
    (if (= _t "ELLIPSE")
      (princ (strcat "\\t" (_s (cdr (assoc 41 _e))) "\\t" (_s (cdr (assoc 42 _e)))) _f))
    (if (= _t "LWPOLYLINE")
      (princ (strcat "\\tclosed=" (if (= (logand (if (assoc 70 _e) (cdr (assoc 70 _e)) 0) 1) 1) "1" "0")) _f))
    (if (= _t "INSERT")
      (princ (strcat "\\tsc=" (_s (if (assoc 41 _e) (cdr (assoc 41 _e)) 1.0)) "," (_s (if (assoc 42 _e) (cdr (assoc 42 _e)) 1.0))
                     "\\trot=" (_s (if (assoc 50 _e) (cdr (assoc 50 _e)) 0.0))) _f))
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


def act_modify(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    handles = args.get("handles")
    if not isinstance(handles, list) or not handles:
        raise ValueError("'handles' must be a non-empty array of entity handle strings.")
    erase = bool(args.get("erase", False))
    move = args.get("move")
    copy = args.get("copy")
    rotate = args.get("rotate")
    scale = args.get("scale")
    mirror = args.get("mirror")
    layer = str(args.get("layer") or "").strip()
    color = args.get("color")

    ops: list[str] = []
    creates_new = False
    if erase:
        ops.append("(entdel _en)")
    else:
        if copy is not None:
            if not isinstance(copy, list) or len(copy) < 2:
                raise ValueError("'copy' must be [dx, dy].")
            dx, dy = fmt_num(copy[0]), fmt_num(copy[1])
            creates_new = True
            ops.append(
                f'(setq _prev (entlast)) (command "_.COPY" _en "" "_non" "0,0" "_non" "{dx},{dy}") '
                f'(setq _ne (entlast)) (if (and _ne (not (equal _ne _prev))) (setq _created (cons (cdr (assoc 5 (entget _ne))) _created)))'
            )
        if move is not None:
            if not isinstance(move, list) or len(move) < 2:
                raise ValueError("'move' must be [dx, dy].")
            dx, dy = fmt_num(move[0]), fmt_num(move[1])
            ops.append(f'(command "_.MOVE" _en "" "_non" "0,0" "_non" "{dx},{dy}")')
        if rotate is not None:
            if isinstance(rotate, (int, float)):
                r_ang = fmt_num(rotate)
                r_base = "0,0"
            elif isinstance(rotate, dict) and rotate.get("angle") is not None:
                r_ang = fmt_num(rotate["angle"])
                r_base = fmt_pt_cmd(rotate.get("base", [0, 0]))
            else:
                raise ValueError("'rotate' must be an angle number or {angle, base?: [x,y]}.")
            ops.append(f'(command "_.ROTATE" _en "" "_non" {lsp_str(r_base)} {r_ang})')
        if scale is not None:
            if isinstance(scale, (int, float)):
                s_fac = fmt_num(scale)
                s_base = "0,0"
            elif isinstance(scale, dict) and scale.get("factor") is not None:
                s_fac = fmt_num(scale["factor"])
                s_base = fmt_pt_cmd(scale.get("base", [0, 0]))
            else:
                raise ValueError("'scale' must be a factor number or {factor, base?: [x,y]}.")
            ops.append(f'(command "_.SCALE" _en "" "_non" {lsp_str(s_base)} {s_fac})')
        if mirror is not None:
            if not isinstance(mirror, dict) or "p1" not in mirror or "p2" not in mirror:
                raise ValueError("'mirror' must be {p1: [x,y], p2: [x,y], delete_source?: bool}.")
            mp1 = lsp_str(fmt_pt_cmd(mirror["p1"]))
            mp2 = lsp_str(fmt_pt_cmd(mirror["p2"]))
            del_src = bool(mirror.get("delete_source", False))
            del_tok = '"_Y"' if del_src else '"_N"'
            if not del_src:
                creates_new = True
                ops.append(
                    f'(setq _prev (entlast)) (command "_.MIRROR" _en "" "_non" {mp1} "_non" {mp2} {del_tok}) '
                    f'(setq _ne (entlast)) (if (and _ne (not (equal _ne _prev))) (setq _created (cons (cdr (assoc 5 (entget _ne))) _created)))'
                )
            else:
                ops.append(f'(command "_.MIRROR" _en "" "_non" {mp1} "_non" {mp2} {del_tok})')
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
        raise ValueError("Specify at least one operation: erase, move, copy, rotate, scale, mirror, layer, or color.")

    hs = " ".join(lsp_str(str(h)) for h in handles)
    lisp_code = (
        f'(setq _n 0 _created nil _os (getvar "OSMODE") _ce (getvar "CMDECHO")) '
        f'(setvar "OSMODE" 0) (setvar "CMDECHO" 0) '
        f'(defun _mcp_cleanup () (setvar "OSMODE" _os) (setvar "CMDECHO" _ce)) '
        f"(foreach _h (list {hs}) (setq _en (handent _h)) "
        f'(if _en (progn {" ".join(ops)} (setq _n (1+ _n))))) '
        f'(cons _n (reverse _created))'
    )
    with _LOCK:
        res = _run_engine(drawing, lisp_code, save_in_place=True, timeout=120.0)
    raw = res.strip()
    mod_count: Any = raw
    created_handles: list[str] = []
    if raw.startswith("(") and raw.endswith(")"):
        toks = [t.strip('"') for t in raw[1:-1].split() if t != "."]
        if toks and toks[0].isdigit():
            mod_count = int(toks[0])
            created_handles = [t for t in toks[1:] if t and t.upper() != "NIL"]
    payload: dict[str, Any] = {
        "drawing": drawing_rel,
        "modified": mod_count,
        "undo_steps_available": len(_list_snapshots(drawing)),
    }
    if creates_new:
        payload["created_handles"] = created_handles
    return _ok_json(payload)


def act_lisp(args: dict[str, Any]) -> dict[str, Any]:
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


def act_command(args: dict[str, Any]) -> dict[str, Any]:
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


def act_undo(args: dict[str, Any]) -> dict[str, Any]:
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


def act_export(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    path_arg = str(args.get("path") or "").strip()
    fmt = str(args.get("format") or "").strip()
    out_path, out_rel = resolve_project_path(path_arg, allow_missing=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = ensure_configured()
    if out_path.suffix.lower() == ".dxf" or fmt.upper() == "DXF":
        export_fmt = "DXF"
    else:
        export_fmt = fmt if fmt in VALID_DWG_FORMATS else (cfg.get("dwg_format") or "2018")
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


def act_preview(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    max_size = int(args.get("max_size", 1600))
    if max_size < 200 or max_size > 4096:
        raise ValueError("max_size must be between 200 and 4096.")
    out_png_arg = str(args.get("out_png") or args.get("path") or "").strip()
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
(defun _pt2 (pt) (if pt (strcat (_fnum (car pt)) "," (_fnum (cadr pt))) ""))
(defun _xform (pt tx ty sx sy cr sr / lx ly)
  (setq lx (* (car pt) sx) ly (* (cadr pt) sy))
  (list (+ tx (- (* lx cr) (* ly sr))) (+ ty (+ (* lx sr) (* ly cr)))))
(defun _xvec (pt sx sy cr sr / lx ly)
  (setq lx (* (car pt) sx) ly (* (cadr pt) sy))
  (list (- (* lx cr) (* ly sr)) (+ (* lx sr) (* ly cr))))
(setq _f (open {lsp_str(geom_file.as_posix())} "w"))
(defun _mcp_cleanup () (if _f (progn (close _f) (setq _f nil))))
(setq _t (tblnext "LAYER" T))
(while _t
  (princ (strcat "LAY\\t" (_clean (cdr (assoc 2 _t))) "\\t" (itoa (if (cdr (assoc 62 _t)) (abs (cdr (assoc 62 _t))) 7)) "\\n") _f)
  (setq _t (tblnext "LAYER")))
(defun _emit_hatch (_e _ly _cl tx ty sx sy cr sr / _sf _tail _in_loop _is_pl _et _p1 _ac _ar _asa _aea _accw _lp_started _g _k _v _tp _tp2 _sc _ang)
  (setq _sf (if (assoc 70 _e) (itoa (cdr (assoc 70 _e))) "0")
        _tail (member (assoc 91 _e) _e)
        _sc (* 0.5 (+ (abs sx) (abs sy)))
        _ang (atan sr cr))
  (if _tail
    (progn
      (princ (strcat "HATCH\\t" _ly "\\t" _cl "\\t" _sf) _f)
      (setq _in_loop nil _is_pl nil _et 0 _p1 nil _ac nil _ar 0.0 _asa 0.0 _aea 0.0 _accw 1)
      (foreach _g (cdr _tail)
        (setq _k (car _g) _v (cdr _g))
        (cond
          ((or (= _k 97) (= _k 75)) (setq _in_loop nil))
          ((= _k 92)
            (setq _in_loop T _is_pl (= (logand _v 2) 2) _et 0 _p1 nil _ac nil)
            (princ (if _is_pl "\\tLP" "\\tLE") _f))
          ((and _in_loop _is_pl (= _k 10))
            (setq _tp (_xform _v tx ty sx sy cr sr))
            (princ (strcat "\\tV," (_fnum (car _tp)) "," (_fnum (cadr _tp))) _f))
          ((and _in_loop _is_pl (= _k 42))
            (princ (strcat "," (_fnum (if (< (* sx sy) 0.0) (- _v) _v))) _f))
          ((and _in_loop (not _is_pl) (= _k 72))
            (setq _et _v _p1 nil _ac nil))
          ((and _in_loop (not _is_pl) (= _et 1) (= _k 10))
            (setq _p1 (_xform _v tx ty sx sy cr sr)))
          ((and _in_loop (not _is_pl) (= _et 1) (= _k 11))
            (if _p1
              (progn
                (setq _tp2 (_xform _v tx ty sx sy cr sr))
                (princ (strcat "\\tE1," (_fnum (car _p1)) "," (_fnum (cadr _p1)) "," (_fnum (car _tp2)) "," (_fnum (cadr _tp2))) _f)
                (setq _p1 nil))))
          ((and _in_loop (not _is_pl) (= _et 2) (= _k 10))
            (setq _ac (_xform _v tx ty sx sy cr sr)))
          ((and _in_loop (not _is_pl) (= _et 2) (= _k 40)) (setq _ar (* _v _sc)))
          ((and _in_loop (not _is_pl) (= _et 2) (= _k 50)) (setq _asa _v))
          ((and _in_loop (not _is_pl) (= _et 2) (= _k 51)) (setq _aea _v))
          ((and _in_loop (not _is_pl) (= _et 2) (= _k 73))
            (setq _accw _v)
            (if _ac
              (progn
                (princ (strcat "\\tE2," (_fnum (car _ac)) "," (_fnum (cadr _ac)) "," (_fnum _ar) "," (_fnum (+ _asa _ang)) "," (_fnum (+ _aea _ang)) "," (itoa _accw)) _f)
                (setq _ac nil))))))
      (princ "\\n" _f))))
(defun _emit_ent (_e tx ty sx sy rot cr sr ovlay ovcol depth / _ty _rawly _ly _rawcl _cl _p1 _p2 _p _r _fl _clflag _vs _cur _g _v _b _ma _sp _ep _deg _ks _cps _fps _h _rr _tx _p10 _p11 _p13 _p14 _mv _bn _bdef _ben _ip _bsx _bsy _brot _ntx _nty _nsx _nsy _nrot _ncr _nsr _emitted _p12 _tp0 _tp1 _tp2 _tp3)
  (setq _ty (cdr (assoc 0 _e))
        _rawly (_clean (cdr (assoc 8 _e)))
        _ly (if (and (= _rawly "0") (/= ovlay "")) ovlay _rawly)
        _rawcl (if (assoc 62 _e) (cdr (assoc 62 _e)) 256)
        _cl (itoa (if (and (= _rawcl 0) (/= ovcol 0)) ovcol _rawcl)))
  (cond
    ((= _ty "LINE")
      (setq _p1 (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _p2 (_xform (cdr (assoc 11 _e)) tx ty sx sy cr sr))
      (princ (strcat "LINE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p1)) "\\t" (_fnum (cadr _p1)) "\\t" (_fnum (car _p2)) "\\t" (_fnum (cadr _p2)) "\\n") _f) 1)
    ((= _ty "LWPOLYLINE")
      (setq _fl (if (assoc 70 _e) (cdr (assoc 70 _e)) 0)
            _clflag (if (= (logand _fl 1) 1) "1" "0"))
      (princ (strcat "LWPOLYLINE\\t" _ly "\\t" _cl "\\t" _clflag) _f)
      (setq _vs nil _cur nil)
      (foreach _g _e
        (cond
          ((= (car _g) 10)
            (if _cur (setq _vs (cons _cur _vs)))
            (setq _p (_xform (cdr _g) tx ty sx sy cr sr)
                  _cur (list (car _p) (cadr _p) 0.0)))
          ((= (car _g) 42)
            (if _cur (setq _b (if (< (* sx sy) 0.0) (- (cdr _g)) (cdr _g))
                           _cur (list (car _cur) (cadr _cur) _b))))))
      (if _cur (setq _vs (cons _cur _vs)))
      (foreach _v (reverse _vs)
        (princ (strcat "\\t" (_fnum (car _v)) "," (_fnum (cadr _v)) "," (_fnum (caddr _v))) _f))
      (princ "\\n" _f) 1)
    ((= _ty "CIRCLE")
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _r (cdr (assoc 40 _e)))
      (if (< (abs (- (abs sx) (abs sy))) 1e-4)
        (princ (strcat "CIRCLE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum (* _r (abs sx))) "\\n") _f)
        (progn
          (setq _ma (_xvec (list _r 0.0) sx sy cr sr))
          (princ (strcat "ELLIPSE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum (car _ma)) "\\t" (_fnum (cadr _ma)) "\\t" (_fnum (/ (abs sy) (max (abs sx) 1e-6))) "\\t0\\t6.28318530718\\n") _f)))
      1)
    ((= _ty "ARC")
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _r (* (cdr (assoc 40 _e)) (* 0.5 (+ (abs sx) (abs sy)))))
      (princ (strcat "ARC\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum _r) "\\t" (_fnum (+ (cdr (assoc 50 _e)) rot)) "\\t" (_fnum (+ (cdr (assoc 51 _e)) rot)) "\\n") _f) 1)
    ((= _ty "ELLIPSE")
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _ma (_xvec (cdr (assoc 11 _e)) sx sy cr sr)
            _r (if (assoc 40 _e) (cdr (assoc 40 _e)) 1.0)
            _sp (if (assoc 41 _e) (cdr (assoc 41 _e)) 0.0)
            _ep (if (assoc 42 _e) (cdr (assoc 42 _e)) 6.28318530718))
      (princ (strcat "ELLIPSE\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum (car _ma)) "\\t" (_fnum (cadr _ma)) "\\t" (_fnum _r) "\\t" (_fnum _sp) "\\t" (_fnum _ep) "\\n") _f) 1)
    ((= _ty "SPLINE")
      (setq _deg (if (assoc 71 _e) (itoa (cdr (assoc 71 _e))) "3")
            _ks nil _cps nil _fps nil)
      (foreach _g _e
        (cond
          ((= (car _g) 40) (setq _ks (cons (_fnum (cdr _g)) _ks)))
          ((= (car _g) 10) (setq _p (_xform (cdr _g) tx ty sx sy cr sr) _cps (cons (_pt2 _p) _cps)))
          ((= (car _g) 11) (setq _p (_xform (cdr _g) tx ty sx sy cr sr) _fps (cons (_pt2 _p) _fps)))))
      (princ (strcat "SPLINE\\t" _ly "\\t" _cl "\\t" _deg "\\t") _f)
      (setq _ks (reverse _ks) _cps (reverse _cps) _fps (reverse _fps))
      (foreach _v _ks (princ (strcat _v ";") _f))
      (princ "\\t" _f)
      (foreach _v _cps (princ (strcat _v ";") _f))
      (princ "\\t" _f)
      (foreach _v _fps (princ (strcat _v ";") _f))
      (princ "\\n" _f) 1)
    ((or (= _ty "SOLID") (= _ty "3DFACE"))
      (setq _tp0 (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _tp1 (_xform (cdr (assoc 11 _e)) tx ty sx sy cr sr)
            _tp2 (_xform (cdr (assoc 12 _e)) tx ty sx sy cr sr)
            _tp3 (_xform (if (assoc 13 _e) (cdr (assoc 13 _e)) (cdr (assoc 12 _e))) tx ty sx sy cr sr))
      (if (= _ty "SOLID")
        (princ (strcat "SOLID\\t" _ly "\\t" _cl "\\t" (_pt2 _tp0) "\\t" (_pt2 _tp1) "\\t" (_pt2 _tp3) "\\t" (_pt2 _tp2) "\\n") _f)
        (princ (strcat "3DFACE\\t" _ly "\\t" _cl "\\t" (_pt2 _tp0) "\\t" (_pt2 _tp1) "\\t" (_pt2 _tp2) "\\t" (_pt2 _tp3) "\\n") _f))
      1)
    ((= _ty "HATCH")
      (_emit_hatch _e _ly _cl tx ty sx sy cr sr) 1)
    ((= _ty "POINT")
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr))
      (princ (strcat "POINT\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\n") _f) 1)
    ((= _ty "INSERT")
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _bn (cdr (assoc 2 _e))
            _emitted 0)
      (if (and (< depth 3) _bn (setq _bdef (tblsearch "BLOCK" _bn)) (setq _ben (cdr (assoc -2 _bdef))))
        (progn
          (setq _bsx (if (assoc 41 _e) (cdr (assoc 41 _e)) 1.0)
                _bsy (if (assoc 42 _e) (cdr (assoc 42 _e)) 1.0)
                _brot (if (assoc 50 _e) (cdr (assoc 50 _e)) 0.0)
                _ntx (car _p) _nty (cadr _p)
                _nsx (* sx _bsx) _nsy (* sy _bsy)
                _nrot (+ rot _brot)
                _ncr (cos _nrot) _nsr (sin _nrot))
          (while _ben
            (setq _emitted (+ _emitted (_emit_ent (entget _ben) _ntx _nty _nsx _nsy _nrot _ncr _nsr _ly (atoi _cl) (1+ depth)))
                  _ben (entnext _ben)))))
      (if (= _emitted 0)
        (progn
          (princ (strcat "INSERT\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_clean _bn) "\\n") _f)
          1)
        _emitted))
    ((or (= _ty "TEXT") (= _ty "MTEXT"))
      (setq _p (_xform (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _h (* (if (assoc 40 _e) (cdr (assoc 40 _e)) 2.5) (abs sy))
            _rr (+ (if (assoc 50 _e) (cdr (assoc 50 _e)) 0.0) rot)
            _tx (_clean (cdr (assoc 1 _e))))
      (princ (strcat _ty "\\t" _ly "\\t" _cl "\\t" (_fnum (car _p)) "\\t" (_fnum (cadr _p)) "\\t" (_fnum _h) "\\t" (_fnum _rr) "\\t" _tx "\\n") _f) 1)
    ((= _ty "DIMENSION")
      (setq _p10 (cdr (assoc 10 _e)) _p11 (cdr (assoc 11 _e)) _p13 (cdr (assoc 13 _e)) _p14 (cdr (assoc 14 _e))
            _mv (if (assoc 42 _e) (cdr (assoc 42 _e)) 0.0)
            _tx (_clean (cdr (assoc 1 _e))))
      (princ (strcat "DIMENSION\\t" _ly "\\t" _cl "\\t" (_pt2 _p10) "\\t" (_pt2 _p11) "\\t" (_pt2 _p13) "\\t" (_pt2 _p14) "\\t" (_fnum _mv) "\\t" _tx "\\n") _f) 1)
    (T 0)))
(setq _ss (ssget "_X" '((410 . "Model"))) _i 0)
(if _ss
  (while (< _i (sslength _ss))
    (_emit_ent (entget (ssname _ss _i)) 0.0 0.0 1.0 1.0 0.0 1.0 0.0 "" 0 0)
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

    def _expand_bulge_seg(x1: float, y1: float, x2: float, y2: float, b: float) -> list[tuple[float, float]]:
        if abs(b) < 1e-6:
            return [(x2, y2)]
        dx, dy = x2 - x1, y2 - y1
        chord = math.hypot(dx, dy)
        if chord < 1e-9:
            return [(x2, y2)]
        theta = 4.0 * math.atan(b)
        r = chord / (2.0 * abs(math.sin(theta / 2.0)))
        mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        h = math.sqrt(max(r * r - (chord / 2.0) ** 2, 0.0))
        sign = 1.0 if b > 0 else -1.0
        if abs(b) > 1.0:
            sign = -sign
        cx = mx - sign * h * (dy / chord)
        cy = my + sign * h * (dx / chord)
        a1 = math.atan2(y1 - cy, x1 - cx)
        steps = max(6, int(abs(theta) / (math.pi / 12.0)))
        return [
            (cx + r * math.cos(a1 + theta * k / steps), cy + r * math.sin(a1 + theta * k / steps))
            for k in range(1, steps + 1)
        ]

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
            elif tag == "ELLIPSE" and len(f) >= 10:
                records.append(
                    {
                        "type": "ELLIPSE",
                        "layer": f[1],
                        "color": int(f[2]),
                        "cx": float(f[3]),
                        "cy": float(f[4]),
                        "mx": float(f[5]),
                        "my": float(f[6]),
                        "ratio": float(f[7]),
                        "sp": float(f[8]),
                        "ep": float(f[9]),
                    }
                )
            elif tag == "SPLINE" and len(f) >= 7:
                knots = [float(x) for x in f[4].split(";") if x]
                ctrl = [pt for s in f[5].split(";") if (pt := parse_pt(s)) is not None]
                fit = [pt for s in f[6].split(";") if (pt := parse_pt(s)) is not None]
                records.append({"type": "SPLINE", "layer": f[1], "color": int(f[2]), "deg": int(f[3]), "knots": knots, "ctrl": ctrl, "fit": fit})
            elif tag in ("SOLID", "3DFACE") and len(f) >= 6:
                pts = [pt for s in f[3:7] if (pt := parse_pt(s)) is not None]
                records.append({"type": tag, "layer": f[1], "color": int(f[2]), "pts": pts})
            elif tag == "HATCH" and len(f) >= 5:
                loops: list[list[tuple[float, float]]] = []
                cur_mode = ""
                pl_verts: list[tuple[float, float, float]] = []
                edge_pts: list[tuple[float, float]] = []

                def flush_loop() -> None:
                    nonlocal pl_verts, edge_pts
                    if cur_mode == "LP" and len(pl_verts) >= 2:
                        poly: list[tuple[float, float]] = [(pl_verts[0][0], pl_verts[0][1])]
                        n = len(pl_verts)
                        for idx in range(n):
                            x1, y1, b = pl_verts[idx]
                            x2, y2, _ = pl_verts[(idx + 1) % n]
                            poly.extend(_expand_bulge_seg(x1, y1, x2, y2, b))
                        loops.append(poly)
                    elif cur_mode == "LE" and len(edge_pts) >= 2:
                        loops.append(list(edge_pts))
                    pl_verts = []
                    edge_pts = []

                for tok in f[4:]:
                    if tok in ("LP", "LE"):
                        flush_loop()
                        cur_mode = tok
                    elif tok.startswith("V,") and cur_mode == "LP":
                        ps = tok.split(",")
                        if len(ps) >= 3:
                            pl_verts.append((float(ps[1]), float(ps[2]), float(ps[3]) if len(ps) >= 4 else 0.0))
                    elif tok.startswith("E1,") and cur_mode == "LE":
                        ps = tok.split(",")
                        if len(ps) >= 5:
                            p1 = (float(ps[1]), float(ps[2]))
                            p2 = (float(ps[3]), float(ps[4]))
                            if not edge_pts or math.hypot(edge_pts[-1][0] - p1[0], edge_pts[-1][1] - p1[1]) > 1e-4:
                                edge_pts.append(p1)
                            edge_pts.append(p2)
                    elif tok.startswith("E2,") and cur_mode == "LE":
                        ps = tok.split(",")
                        if len(ps) >= 7:
                            cx, cy, r = float(ps[1]), float(ps[2]), float(ps[3])
                            sa, ea = float(ps[4]), float(ps[5])
                            ccw = int(ps[6]) != 0
                            span = (ea - sa) if ccw else (sa - ea)
                            while span <= 1e-6:
                                span += 2.0 * math.pi
                            steps = max(16, int(span / (math.pi / 16.0)))
                            for k in range(steps + 1):
                                a = (sa + span * k / steps) if ccw else (sa - span * k / steps)
                                edge_pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
                flush_loop()
                if loops:
                    records.append({"type": "HATCH", "layer": f[1], "color": int(f[2]), "solid": f[3] == "1", "loops": loops})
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
# Unified single-tool schema & Prompt (platform-neutral, zero reserved words)
# ---------------------------------------------------------------------------

ACTION_DISPATCH = {
    "setup": act_setup,
    "status": act_status,
    "open": act_open,
    "draw": act_draw,
    "entities": act_entities,
    "modify": act_modify,
    "lisp": act_lisp,
    "command": act_command,
    "undo": act_undo,
    "export": act_export,
    "preview": act_preview,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "autocad",
        "description": (
            "Unified AutoCAD tool for project-relative .dwg/.dxf files (auto-detects AutoCAD on first use). "
            "Actions: setup, status (engine/drawings list), open, "
            "draw (layers + line/polyline/rectangle/polygon/circle/arc/ellipse/spline/hatch/solid/point/text/mtext/insert/dim_*; spec_file for >30), "
            "entities (list/TSV), modify (erase/move/copy/rotate/scale/mirror/layer/color), "
            "lisp (pure AutoLISP; no ActiveX), command, undo, export, preview (PNG + open_in_app)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["setup", "status", "open", "draw", "entities", "modify", "lisp", "command", "undo", "export", "preview"],
                    "description": "Operation.",
                },
                "drawing": {"type": "string", "description": "Relative .dwg/.dxf override."},
                "path": {"type": "string", "description": "Relative path (open/export/preview)."},
                "create_if_missing": {"type": "boolean", "description": "open: create .dwg from template."},
                "open_in_app": {"type": "boolean", "description": "open/preview: open in AutoCAD."},
                "include_drawing": {"type": "boolean", "description": "status: query active drawing."},
                "redetect": {"type": "boolean", "description": "setup: re-detect config."},
                "layers": {"type": "array", "items": {"type": "object"}, "description": "draw: [{name,color?,linetype?,lineweight?,plot?}]."},
                "entities": {"type": "array", "items": {"type": "object"}, "description": "draw: entity specs (spec_file for >30)."},
                "spec_file": {"type": "string", "description": "draw: relative JSON spec file."},
                "insunits": {"type": "integer", "description": "draw: INSUNITS (4=mm,5=cm,6=m)."},
                "zoom_extents": {"type": "boolean", "description": "draw: zoom extents (default true)."},
                "layer": {"type": "string", "description": "entities filter or modify layer."},
                "types": {"type": "string", "description": "entities: DXF type filter."},
                "limit": {"type": "integer", "description": "entities: max inline rows."},
                "to_file": {"type": "string", "description": "entities: relative TSV path."},
                "handles": {"type": "array", "items": {"type": "string"}, "description": "modify: entity handles."},
                "erase": {"type": "boolean", "description": "modify: delete entities."},
                "move": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2, "description": "modify: [dx,dy]."},
                "copy": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2, "description": "modify: duplicate by [dx,dy]."},
                "rotate": {"description": "modify: angle deg or {angle,base?}."},
                "scale": {"description": "modify: factor or {factor,base?}."},
                "mirror": {"type": "object", "description": "modify: {p1,p2,delete_source?}."},
                "color": {"type": "integer", "description": "modify: ACI color 1-256."},
                "code": {"type": "string", "description": "lisp: inline AutoLISP (<=3 KB)."},
                "file": {"type": "string", "description": "lisp: relative .lsp file."},
                "command": {"type": "string", "description": "command: underscore command string."},
                "args": {"type": "array", "items": {"type": "string"}, "description": "command: explicit token list."},
                "save": {"type": "boolean", "description": "lisp(false)/command(true): save."},
                "steps": {"type": "integer", "description": "undo: snapshot steps."},
                "format": {"type": "string", "description": "export: DWG version or DXF."},
                "out_png": {"type": "string", "description": "preview: relative PNG path."},
                "max_size": {"type": "integer", "description": "preview: max pixels 200..4096."},
                "timeout": {"type": "number", "description": "lisp/command timeout (s)."},
            },
        },
    }
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "autocad_drafting_guide",
        "description": "Step-by-step workflow for drafting accurately with the unified autocad tool.",
        "arguments": [
            {
                "name": "request",
                "description": "What to draw",
                "required": False,
            }
        ],
    }
]

DRAFTING_GUIDE_TEXT = """Follow this measured workflow using the single `autocad` tool, and reply in the user's language:

1. Status & drawing selection: call `autocad(action="status")` (auto-configures on first use and lists existing `project_drawings`), then `autocad(action="open", path="<relative>.dwg", create_if_missing=true)`. Always use project-relative paths.
2. Confirm units & dimensions: verify `insunits` and list all required dimensions. Never invent missing dimensions or tolerances—ask the user first.
3. Plan layers & batch draw: call `autocad(action="draw", layers=[{name, color?, linetype?, lineweight?, plot?}], entities=[...])`. Existing layers passed in `layers` are updated in place. Entity types:
   - `line{start,end}`, `polyline{points,closed?,bulges?}`, `rectangle{corner1,corner2}`, `polygon{center,radius,sides,rotation?,inscribed?}`
   - `circle{center,radius}`, `arc{center,radius,start_angle,end_angle}`, `ellipse{center,(major_axis,ratio)|(rx,ry,rotation?),start_param?,end_param?}`
   - `spline{points,closed?}`, `hatch{pattern?,scale?,angle?,boundary?|boundary_handles?,keep_boundary?}`, `solid{points}`, `point{at}`
   - `text{at,text,height?,rotation?,style?,align?}`, `mtext{at,text,height?,width?,rotation?,attachment?}`, `insert{block,at,scale?,rotation?}`
   - `dim_linear{p1,p2,dim_at,rotation?}`, `dim_aligned{p1,p2,dim_at}`, `dim_radius{handle|(center,radius),dim_at,angle?}`, `dim_diameter{handle|(center,radius),dim_at,angle?}`, `dim_angular{vertex,p1,p2,dim_at}`
   For >30 entities (or arguments approaching ~3 KB), write a JSON spec file in the project folder and pass `spec_file`.
4. Edit & transform: call `autocad(action="modify", handles=[...], move?|copy?|rotate?|scale?|mirror?|layer?|color?|erase?)`.
5. Read back & verify geometry: call `autocad(action="entities")` and `autocad(action="status")` to verify actual coordinates, radii, layers, and counts from the saved `.dwg`.
6. Visual check & open: call `autocad(action="preview")` to inspect the rendered PNG (renders lines, polylines, circles, arcs, ellipses, splines, hatches, solids, text, dims, and expanded blocks). Pass `open_in_app=true` when ready to open the verified `.dwg` in AutoCAD.
7. Export & recovery: use `autocad(action="export", path="...", format="2018"|"DXF")` to save copies, or `autocad(action="undo", steps=1)` to roll back any write batch.
8. AutoLISP & commands: `autocad(action="lisp")` supports pure AutoLISP (`entmake`, `entget`, `entmod`, `ssget`, `command`; no `vla-*`/`vlax-*`), and `autocad(action="command")` runs any underscore AutoCAD command (`_.PURGE`, `_.AUDIT`, `_.FILLET`, `_.CHAMFER`, `_.OFFSET`, `_.TRIM`, `_.ARRAY`, 3D modeling, etc.). For scripts >3 KB, save a `.lsp` file in the project folder and pass `file`."""


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 stdio transport
# ---------------------------------------------------------------------------


def _ok_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": _sanitize_text(text)}]}


def _ok_json(payload: Any) -> dict[str, Any]:
    return _ok_text(_truncate_text(json.dumps(payload, indent=2, ensure_ascii=False)))


def _err_result(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": _sanitize_text(message)}]}


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name != "autocad":
        return _err_result(f"Unknown tool: {name}")
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    fn = ACTION_DISPATCH.get(action)
    if fn is None:
        valid = ", ".join(ACTION_DISPATCH.keys())
        return _err_result(f"Unknown or missing action {action!r}; choose one of: {valid}.")
    try:
        return fn(args)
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
        "description": "Step-by-step workflow for drafting accurately with the unified autocad tool.",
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
