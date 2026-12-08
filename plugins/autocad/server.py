#!/usr/bin/env python3
"""Stdlib-only single-tool MCP server for AutoCAD drafting inside PROJECT_DIR.

Supports macOS (full AutoCAD AcCoreConsole) and includes cross-platform Windows
(accoreconsole.exe) helpers with zero third-party Python dependencies.

Exposes one unified `autocad` tool routed by `action`, with automatic first-use
local environment discovery (application/engine path, bundle identifier on macOS,
DWG format, and metric template) persisted to ~/.autocad-bridge/config.json and
overridden by plugin settings environment variables whenever configured.

Structured drafting actions strictly constrain file paths to project-relative
paths inside PROJECT_DIR; raw `lisp` and `command` actions execute on the local
AutoCAD engine under per-call user approval. All model-facing outputs are
sanitized against local path, username, hostname, and OS fingerprint leaks.
"""

from __future__ import annotations

import base64
import datetime
import getpass
import glob
import hashlib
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

# Manifest uses Python isolated mode (-I); add this plugin directory for local imports.
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import cad_render  # noqa: E402

# Re-export renderer helpers for direct callers and unit tests
_ACI_HEX = cad_render.ACI_HEX
_aci_color = cad_render.aci_color
_bulge_arc_svg = cad_render.bulge_arc_svg
_sample_ellipse_pts = cad_render.sample_ellipse_pts
_eval_bspline = cad_render.eval_bspline
_render_preview_svg = cad_render.render_preview_svg

SERVER_NAME = "autocad"
SERVER_VERSION = "0.1.0"
MAX_TEXT_CHARS = 20000
MAX_UNDO_SNAPSHOTS = 20
MAX_POLYGON_SIDES = 1024
VALID_DWG_FORMATS = ("2018", "2013", "2010", "2007", "2004", "2000")

PROJECT_DIR_RAW: Path | None = None
PROJECT_DIR: Path | None = None
WORK = Path.home() / ".autocad-bridge"
CONFIG_FILE = WORK / "config.json"
HISTORY_DIR = WORK / "history"

_LOCK = threading.Lock()
_ACTIVE_DWG: Path | None = None
_RESOLVED_CFG: dict[str, Any] | None = None


def _is_windows() -> bool:
    return sys.platform == "win32"


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _is_supported_os() -> bool:
    return _is_macos() or _is_windows()


# ---------------------------------------------------------------------------
# Strict PROJECT_DIR startup validation (no silent fallback to cwd)
# ---------------------------------------------------------------------------


def _is_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse and (getattr(st, "st_file_attributes", 0) & reparse))


def configure_project_dir(raw_arg: str) -> Path:
    """Validate and bind PROJECT_DIR from an explicit absolute existing directory."""
    global PROJECT_DIR_RAW, PROJECT_DIR, _SANITIZE_INIT, _ACTIVE_DWG
    if not isinstance(raw_arg, str) or not raw_arg.strip():
        raise ValueError("Project directory argument is missing or empty.")
    cleaned = raw_arg.strip()
    if "${PROJECT_DIR}" in cleaned:
        raise ValueError("Project directory placeholder '${PROJECT_DIR}' was not expanded.")
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        raise ValueError("Project directory must be an absolute path.")
    if _is_symlink(candidate):
        raise ValueError("Project directory cannot be a symbolic link or reparse point.")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Project directory does not exist or cannot be accessed.") from exc
    if not resolved.is_dir():
        raise ValueError("Project path must be an existing directory.")
    PROJECT_DIR_RAW = candidate
    PROJECT_DIR = resolved
    _ACTIVE_DWG = None
    _SANITIZE_INIT = False
    return resolved


def _require_project_dir() -> tuple[Path, Path]:
    if PROJECT_DIR is None or PROJECT_DIR_RAW is None:
        raise RuntimeError("Project directory is not configured.")
    if not PROJECT_DIR.is_absolute() or _is_symlink(PROJECT_DIR_RAW) or not PROJECT_DIR.is_dir():
        raise RuntimeError("Configured project directory is invalid or unavailable.")
    return PROJECT_DIR_RAW, PROJECT_DIR


# ---------------------------------------------------------------------------
# Cross-platform AutoCAD discovery & auto-configuration (macOS + Windows)
# ---------------------------------------------------------------------------


def _engine_in_app(app_path: Path) -> Path:
    """Return the AcCoreConsole executable path given an AutoCAD app/install/binary path."""
    if _is_windows():
        low = app_path.name.lower()
        if app_path.is_file() and low == "accoreconsole.exe":
            return app_path
        if app_path.is_file() and low in ("acad.exe", "acadlt.exe"):
            return app_path.parent / "accoreconsole.exe"
        return app_path / "accoreconsole.exe"
    if app_path.is_file() and app_path.name == "AcCoreConsole":
        return app_path
    return app_path / "Contents" / "Helpers" / "AcCoreConsole.app" / "Contents" / "MacOS" / "AcCoreConsole"


def _gui_in_app(app_path: Path) -> Path | None:
    """Return the interactive AutoCAD GUI executable/bundle path if present."""
    if _is_windows():
        base = app_path.parent if app_path.is_file() else app_path
        for name in ("acad.exe", "acadlt.exe"):
            cand = base / name
            if cand.is_file():
                return cand
        return None
    if app_path.is_dir() and app_path.suffix == ".app":
        return app_path
    return None


def _read_bundle_id_from_app(app_path: Path) -> str:
    if not _is_macos():
        return ""
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return ""
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        return str(info.get("CFBundleIdentifier") or "").strip()
    except Exception:
        return ""


def _parse_year_and_release(text: str) -> tuple[int, tuple[int, int]]:
    ym = re.search(r"(20\d{2})", text)
    year = int(ym.group(1)) if ym else 0
    rm = re.search(r"R(\d+)\.(\d+)", text, re.IGNORECASE)
    rel = (int(rm.group(1)), int(rm.group(2))) if rm else (0, 0)
    return year, rel


def _discover_windows_registry_dirs() -> list[tuple[str, Path]]:
    """Query Windows Registry for Autodesk AutoCAD / AutoCAD LT install locations."""
    if not _is_windows():
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []

    found: list[tuple[str, Path]] = []
    access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for subkey in (r"SOFTWARE\Autodesk\AutoCAD", r"SOFTWARE\Autodesk\AutoCAD LT"):
            tag_prefix = "AutoCAD LT/" if subkey.endswith("LT") else ""
            try:
                with winreg.OpenKey(hive, subkey, 0, access) as root_key:
                    i = 0
                    while True:
                        try:
                            rel_name = winreg.EnumKey(root_key, i)
                            i += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(root_key, rel_name, 0, access) as rel_key:
                                j = 0
                                while True:
                                    try:
                                        prod_name = winreg.EnumKey(rel_key, j)
                                        j += 1
                                    except OSError:
                                        break
                                    try:
                                        with winreg.OpenKey(rel_key, prod_name, 0, access) as prod_key:
                                            for val_name in ("AcadLocation", "Location"):
                                                try:
                                                    loc, _ = winreg.QueryValueEx(prod_key, val_name)
                                                    if isinstance(loc, str) and loc.strip():
                                                        found.append((f"{tag_prefix}{rel_name}/{prod_name}", Path(loc.strip().strip('"'))))
                                                        break
                                                except OSError:
                                                    continue
                                    except OSError:
                                        continue
                        except OSError:
                            continue
            except OSError:
                continue

    # App Paths fallback (acad.exe / acadlt.exe): prefer default value "" (full exe path),
    # then expand semicolon-separated entries from "Path".
    for exe_name in ("acad.exe", "acadlt.exe"):
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
                0,
                access,
            ) as k:
                try:
                    default_loc, _ = winreg.QueryValueEx(k, "")
                    if isinstance(default_loc, str) and default_loc.strip():
                        p = Path(default_loc.strip().strip('"'))
                        found.append((exe_name, p.parent if (p.is_file() or p.suffix.lower() == ".exe") else p))
                except OSError:
                    pass
                try:
                    path_val, _ = winreg.QueryValueEx(k, "Path")
                    if isinstance(path_val, str) and path_val.strip():
                        for entry in path_val.split(";"):
                            cleaned = entry.strip().strip('"')
                            if cleaned:
                                p = Path(cleaned)
                                found.append((exe_name, p.parent if (p.is_file() or p.suffix.lower() == ".exe") else p))
                except OSError:
                    pass
        except OSError:
            continue
    return found


def _discover_windows_install() -> Path | None:
    """Locate the best AutoCAD installation directory on Windows.

    Preference order:
      1. Full AutoCAD over any LT install that happens to ship accoreconsole.exe
      2. Newest release year (e.g. 2027 > 2026 > 2025 > 2024)
      3. Newest RXX.X registry version
    """
    candidates: list[tuple[int, int, tuple[int, int], str, Path]] = []
    seen: set[str] = set()

    def _add_candidate(tag: str, folder: Path) -> None:
        try:
            norm_dir = folder.parent if folder.is_file() else folder
            key = str(norm_dir).casefold()
            if key in seen:
                return
            eng = norm_dir / "accoreconsole.exe"
            if not eng.is_file():
                return
            seen.add(key)
            is_lt = (
                "autocad lt" in str(norm_dir).lower()
                or "acadlt" in tag.lower()
                or ((norm_dir / "acadlt.exe").is_file() and not (norm_dir / "acad.exe").is_file())
            )
            year, rel = _parse_year_and_release(f"{tag} {norm_dir.name}")
            candidates.append((0 if is_lt else 1, year, rel, norm_dir.name, norm_dir))
        except OSError:
            return

    for tag, p in _discover_windows_registry_dirs():
        _add_candidate(tag, p)

    # Standard Autodesk install roots on Windows
    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramW6432"):
        v = (os.environ.get(env_key) or "").strip()
        if v:
            roots.append(Path(v) / "Autodesk")
    for drive in ("C:\\Program Files\\Autodesk", "D:\\Program Files\\Autodesk"):
        roots.append(Path(drive))

    for root in roots:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if child.is_dir() and "autocad" in child.name.lower():
                    _add_candidate(child.name, child)
        except OSError:
            continue

    which_eng = shutil.which("accoreconsole.exe")
    if which_eng:
        _add_candidate("PATH", Path(which_eng).parent)

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return candidates[0][4]


def _discover_app_bundle() -> Path | None:
    if _is_windows():
        return _discover_windows_install()
    if not _is_macos():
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
    ym = re.search(r"(20\d{2})", app_path) or re.search(r"(20\d{2})", bundle_id)
    year = ym.group(1) if ym else ""

    if _is_windows():
        app_dir = Path(app_path)
        if app_dir.is_file():
            app_dir = app_dir.parent
        # 1. Install directory UserDataCache / Template (works even before first GUI launch!)
        direct_candidates = [
            app_dir / "UserDataCache" / "Template" / "acadiso.dwt",
            app_dir / "Template" / "acadiso.dwt",
            app_dir / "UserDataCache" / "Template" / "acadltiso.dwt",
            app_dir / "Template" / "acadltiso.dwt",
        ]
        for cand in direct_candidates:
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue

        # 2. %LOCALAPPDATA%\Autodesk\AutoCAD <year>\R*\<lang>\Template\acadiso.dwt
        patterns: list[str] = []
        for env_key in ("LOCALAPPDATA", "APPDATA"):
            base = (os.environ.get(env_key) or "").strip()
            if not base:
                continue
            ad = Path(base) / "Autodesk"
            if year:
                patterns.extend(
                    [
                        str(ad / f"AutoCAD {year}" / "*" / "*" / "Template" / "acadiso.dwt"),
                        str(ad / f"AutoCAD LT {year}" / "*" / "*" / "Template" / "acadltiso.dwt"),
                        str(ad / f"AutoCAD {year}" / "**" / "acadiso.dwt"),
                    ]
                )
            patterns.extend(
                [
                    str(ad / "AutoCAD *" / "*" / "*" / "Template" / "acadiso.dwt"),
                    str(ad / "AutoCAD LT *" / "*" / "*" / "Template" / "acadltiso.dwt"),
                ]
            )
        for pat in patterns:
            matches = sorted(glob.glob(pat, recursive=True), reverse=True)
            for item in matches:
                p = Path(item)
                if p.is_file():
                    return p
        return None

    if not _is_macos():
        return None
    autodesk_dir = Path.home() / "Library" / "Application Support" / "Autodesk"
    patterns = []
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
        if not _is_windows():
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, CONFIG_FILE)
    except Exception:
        tmp_path.unlink(missing_ok=True)


def ensure_configured(*, force_redetect: bool = False) -> dict[str, Any]:
    """Resolve effective local AutoCAD config, auto-detecting and persisting on first use.

    Precedence:
      1. Explicit plugin settings env vars (AUTOCAD_APP_PATH, AUTOCAD_BUNDLE_ID, AUTOCAD_DWG_FORMAT)
      2. Persisted auto-detected config (~/.autocad-bridge/config.json) if still valid on disk
      3. Fresh local discovery (macOS .app or Windows Registry/Program Files/PATH, acadiso.dwt, DWG 2018)
    """
    global _RESOLVED_CFG
    if _RESOLVED_CFG is not None and not force_redetect:
        return _RESOLVED_CFG

    env_app = (os.environ.get("AUTOCAD_APP_PATH") or "").strip().strip('"').strip()
    env_bundle = (os.environ.get("AUTOCAD_BUNDLE_ID") or "").strip()
    env_fmt = (os.environ.get("AUTOCAD_DWG_FORMAT") or "").strip()

    saved = {} if force_redetect else _load_saved_config()
    changed = force_redetect or not CONFIG_FILE.is_file()

    # 1. Application / install directory path
    app_path = ""
    app_source = "auto"
    if env_app:
        app_path = env_app
        app_source = "env"
    else:
        saved_app = str(saved.get("app_path") or "").strip().strip('"').strip()
        if saved_app and _engine_in_app(Path(saved_app)).is_file():
            app_path = saved_app
            app_source = "saved"
        else:
            found = _discover_app_bundle()
            if found is not None:
                app_path = str(found)
                changed = True

    # 2. Bundle identifier (macOS only; empty on Windows)
    bundle_id = ""
    bundle_source = "auto"
    if _is_macos():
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

    if changed and _is_supported_os():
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
    if not _is_supported_os():
        raise RuntimeError("This tool requires a local AutoCAD installation.")
    cfg = ensure_configured()
    eng = Path(cfg["engine_path"]) if cfg.get("engine_path") else None
    if eng is None or not eng.is_file():
        cfg = ensure_configured(force_redetect=True)
        eng = Path(cfg["engine_path"]) if cfg.get("engine_path") else None
    if eng is None or not eng.is_file():
        raise FileNotFoundError(
            "Local AutoCAD command engine not found. Install AutoCAD or set the application path in plugin settings."
        )
    return eng


def _find_template_dwt() -> Path | None:
    cfg = ensure_configured()
    tpl = Path(cfg["template_dwt"]) if cfg.get("template_dwt") else None
    if tpl is None or not tpl.is_file():
        cfg = ensure_configured(force_redetect=True)
        tpl = Path(cfg["template_dwt"]) if cfg.get("template_dwt") else None
    if tpl is not None and tpl.is_file():
        return tpl
    return None


def _open_in_cad_app(path: Path) -> None:
    if not _is_supported_os():
        raise RuntimeError("Opening drawings interactively requires the local AutoCAD application.")
    cfg = ensure_configured()
    app = Path(cfg["app_path"]) if cfg.get("app_path") else None
    if _is_windows():
        gui = _gui_in_app(app) if app is not None else None
        if gui is not None and gui.is_file():
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            subprocess.Popen([str(gui), str(path)], close_fds=True, creationflags=flags)
            return
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            startfile(str(path))
            return
        raise FileNotFoundError("Local AutoCAD application not found. Configure application path in plugin settings.")

    if app is not None and app.is_dir():
        subprocess.run(["open", "-a", str(app), str(path)], check=True, timeout=30)
    elif cfg.get("bundle_id"):
        subprocess.run(["open", "-b", cfg["bundle_id"], str(path)], check=True, timeout=30)
    else:
        raise FileNotFoundError("Local AutoCAD application not found. Configure application path in plugin settings.")


# ---------------------------------------------------------------------------
# Strict project-relative path sandbox (cross-platform macOS + Windows)
# ---------------------------------------------------------------------------

_BAD_PATH_RE = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_EXCLUDED_SEGMENTS = {".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws"}
_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    ra = str(a.resolve(strict=False))
    rb = str(b.resolve(strict=False))
    if _is_windows() or _is_macos():
        return ra.casefold() == rb.casefold()
    return ra == rb


def _assert_safe_output_path(
    target: Path,
    drawing: Path | None,
    *,
    label: str,
    allowed_exts: tuple[str, ...] | None = None,
) -> None:
    if target.exists() and target.is_dir():
        raise ValueError(f"{label} points to an existing directory; provide a file path.")
    if target.exists() and not target.is_file():
        raise ValueError(f"{label} must be a regular file path.")
    if drawing is not None and _is_same_path(target, drawing):
        raise ValueError(f"{label} cannot overwrite the active source drawing.")
    if allowed_exts is not None and target.suffix.lower() not in allowed_exts:
        exts = ", ".join(allowed_exts)
        raise ValueError(f"{label} must have one of these extensions: {exts}.")


def resolve_project_path(raw: str, *, allow_missing: bool = False) -> tuple[Path, str]:
    """Validate and resolve a project-relative POSIX path inside PROJECT_DIR."""
    _, root_real = _require_project_dir()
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
        stem_cf = part.split(".", 1)[0].casefold()
        if stem_cf in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Reserved filename {part!r} is not allowed.")

    rel_posix = PurePosixPath(*parts).as_posix()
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


def _list_project_drawings(max_items: int = 50, max_depth: int = 8, max_dirs: int = 500) -> list[str]:
    """Return sorted project-relative .dwg/.dxf paths with bounded depth and directory count."""
    skip_dirs = _EXCLUDED_SEGMENTS | {"node_modules", ".venv", "venv", "__pycache__", ".idea", ".vscode"}
    found: list[str] = []
    if PROJECT_DIR is None or not PROJECT_DIR.is_dir():
        return found
    base_parts = len(PROJECT_DIR.parts)
    visited_dirs = 0
    for root, dirs, files in os.walk(PROJECT_DIR, followlinks=False):
        visited_dirs += 1
        if visited_dirs > max_dirs:
            break
        cur_path = Path(root)
        depth = len(cur_path.parts) - base_parts
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in skip_dirs and not d.startswith(".") and not _is_symlink(cur_path / d)
            )
        for fname in sorted(files):
            low = fname.lower()
            if not (low.endswith(".dwg") or low.endswith(".dxf")):
                continue
            fp = cur_path / fname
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
        if PROJECT_DIR is not None:
            return path.resolve(strict=False).relative_to(PROJECT_DIR.resolve()).as_posix()
    except Exception:
        pass
    return path.name


def _drawing_lock_files(drawing: Path) -> list[Path]:
    """Detect AutoCAD .dwl/.dwl2 lock sidecar files created when a drawing is open in GUI."""
    locks: list[Path] = []
    for ext in (".dwl", ".dwl2"):
        cand = drawing.with_suffix(ext)
        try:
            if cand.is_file():
                locks.append(cand)
        except OSError:
            continue
    return locks


# ---------------------------------------------------------------------------
# Global output sanitizer (macOS + Windows paths, usernames, hostnames, OS)
# ---------------------------------------------------------------------------

_SANITIZE_INIT = False
_LITERAL_REPLACEMENTS: list[tuple[str, str]] = []
_TOKEN_PATTERNS: list[tuple[re.Pattern[str], str]] = []
_STATIC_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # macOS full app/Autodesk paths (including spaces!) before whitespace-delimited fallback
    (re.compile(r"/Applications/Autodesk/[^\r\n\"'`<>|]+"), "<cad-app>"),
    (re.compile(r"/Applications/[^\r\n\"'`<>|]+\.app(?:/[^\s\"'`<>|]*)?"), "<cad-app>"),
    (re.compile(r"/Applications/[^\s\"'`<>|]+"), "<cad-app>"),
    # Windows Program Files Autodesk paths (including spaces)
    (re.compile(r"[A-Za-z]:[\\/]Program Files(?: \(x86\))?[\\/]Autodesk[\\/][^\r\n\"'`<>|]+", re.IGNORECASE), "<cad-app>"),
    # Windows & macOS user home & temp paths (handles names with spaces cleanly)
    (re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\r\n\"'`<>|]+[\\/]AppData[\\/](?:Local|Roaming)[\\/]Temp[\\/][^\r\n\"'`<>|]*", re.IGNORECASE), "<tmp>"),
    (re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\r\n\"'`<>|]+", re.IGNORECASE), "<home>"),
    (re.compile(r"/Users/[^/\r\n\"'`<>|]+(?:/\.autocad-bridge(?:/[^\r\n\"'`<>|]*)?)?"), "<home>"),
    (re.compile(r"/(?:private/)?var/(?:folders|tmp)/[^\s\"'`<>|]+"), "<tmp>"),
    (re.compile(r"com\.autodesk\.[A-Za-z0-9_.-]+", re.IGNORECASE), "<cad-app>"),
    (re.compile(r"\bAcCoreConsole(?:\.app|\.exe)?\b", re.IGNORECASE), "CAD engine"),
    (re.compile(r"\bmacOS\b", re.IGNORECASE), "local OS"),
    (re.compile(r"\bMicrosoft Windows(?:\s+\[Version [^\]]+\])?", re.IGNORECASE), "local OS"),
    (re.compile(r"[ \t]*\bfor Mac\b", re.IGNORECASE), ""),
]

# Common CAD / JSON / MCP tokens that must never be redacted as usernames
_SAFE_CAD_TOKENS = {
    "root", "user", "admin", "home", "tmp", "var", "opt", "arc", "line", "text", "top", "left",
    "right", "open", "draw", "save", "auto", "cad", "dwg", "dxf", "svg", "png", "red", "nil",
    "true", "false", "data", "file", "path", "name", "type", "size", "undo", "copy", "move",
    "plan", "wall", "door", "room", "grid", "unit", "dim", "lay", "end", "min", "max", "ext",
    "all", "box", "iso", "mac", "win", "app", "run", "out", "log", "err", "info", "code", "list",
    "mode", "base", "zoom", "plot", "fill", "none", "zero", "solid", "point", "scale", "layer",
    "color", "block", "hatch", "model", "paper", "width", "angle", "style", "align", "check",
    "ready", "setup", "limit", "steps", "bytes", "error", "found", "valid", "total", "local",
    "draft", "space", "circle", "mtext", "spline", "mirror", "rotate", "export", "status",
    "insert", "entity", "handle", "radius", "center", "closed", "layers", "format", "default",
    "desktop", "windows", "program", "system", "public",
}


def _init_sanitizer() -> None:
    global _SANITIZE_INIT, _LITERAL_REPLACEMENTS, _TOKEN_PATTERNS
    if _SANITIZE_INIT:
        return
    _SANITIZE_INIT = True

    lits: list[tuple[str, str]] = []
    raw_pairs: list[tuple[str, str]] = [
        (str(WORK), "<work>"),
        (str(WORK.resolve(strict=False)), "<work>"),
        (str(Path.home()), "<home>"),
        (str(Path.home().resolve(strict=False)), "<home>"),
    ]
    if PROJECT_DIR is not None:
        raw_pairs.insert(0, (str(PROJECT_DIR), "<project>"))
    if PROJECT_DIR_RAW is not None:
        raw_pairs.insert(1, (str(PROJECT_DIR_RAW), "<project>"))
    for env_k, tag in (("USERPROFILE", "<home>"), ("LOCALAPPDATA", "<appdata>"), ("APPDATA", "<appdata>"), ("TEMP", "<tmp>"), ("TMP", "<tmp>")):
        ev = (os.environ.get(env_k) or "").strip()
        if ev:
            raw_pairs.append((ev, tag))

    for raw_p, repl in raw_pairs:
        norm = raw_p.rstrip("/\\")
        if len(norm) >= 4:
            lits.append((norm, repl))
            if "\\" in norm:
                lits.append((norm.replace("\\", "/"), repl))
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
        lambda: os.environ.get("USERNAME", ""),
        lambda: os.environ.get("LOGNAME", ""),
        lambda: Path.home().name,
    ):
        try:
            v = (getter() or "").strip()
            # Skip short (<4 chars) or common CAD/English tokens to avoid corrupting JSON fields
            if len(v) >= 4 and v.lower() not in _SAFE_CAD_TOKENS:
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
        if len(h) >= 4 and h.lower() not in ("localhost", "local") and h.lower() not in _SAFE_CAD_TOKENS:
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
        if _is_windows():
            if src.lower() in out.lower():
                out = re.sub(re.escape(src), lambda _: repl, out, flags=re.IGNORECASE)
        elif src in out:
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
        "Regenerating model.",
    )
    for line in raw_log.splitlines():
        s = line.strip()
        if not s:
            continue
        if any(s.startswith(p) for p in skip_prefixes):
            continue
        if "/Applications/" in s or "AcCoreConsole" in s or "accoreconsole.exe" in s.lower():
            continue
        kept.append(s)
    # Sanitize FULL text BEFORE truncating so path prefixes are never clipped in half
    sanitized = _sanitize_text("\n".join(kept[-20:]))
    return sanitized[-1000:] if len(sanitized) > 1000 else sanitized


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
    shutil.copyfile(drawing, snap)
    try:
        os.chmod(snap, 0o644)
    except OSError:
        pass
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
        shutil.copyfile(src, tmp_path)
        try:
            os.chmod(tmp_path, 0o644)
        except OSError:
            pass
        attempts = 4 if _is_windows() else 1
        last_err: OSError | None = None
        for attempt in range(attempts):
            try:
                os.replace(tmp_path, dst)
                return
            except PermissionError as exc:
                last_err = exc
                if attempt + 1 < attempts:
                    time.sleep(0.15)
        if last_err is not None:
            raise PermissionError(
                f"Cannot write {dst.name}: file is locked or open in another application (close it in AutoCAD and retry)."
            ) from last_err
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Strict numeric validators, AutoLISP formatting, & CAD engine runner
# ---------------------------------------------------------------------------


def _check_finite_float(val: Any, name: str = "number") -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    try:
        x = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {val!r}") from exc
    if not math.isfinite(x):
        raise ValueError(f"{name} must be finite, got {val!r}")
    return x


def _check_positive_float(val: Any, name: str = "value") -> float:
    x = _check_finite_float(val, name)
    if x <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return x


def _check_int(
    val: Any, name: str, *, min_val: int | None = None, max_val: int | None = None
) -> int:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be an integer, got {val!r}")
    if isinstance(val, int):
        iv = val
    elif isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"{name} must be an integer, got {val!r}")
        iv = int(val)
    elif isinstance(val, str):
        s = val.strip()
        try:
            iv = int(s)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer, got {val!r}") from exc
    else:
        raise ValueError(f"{name} must be an integer, got {val!r}")
    if min_val is not None and iv < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {iv}")
    if max_val is not None and iv > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {iv}")
    return iv


def lsp_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n")
    return f'"{escaped}"'


def _scr_quoted_path(path: Path) -> str:
    """Quote a filesystem path for AutoCAD .scr commands (spaces act as Enter otherwise)."""
    raw = str(path) if _is_windows() else path.as_posix()
    if any(ch in raw for ch in ('"', "\r", "\n")):
        raise ValueError("Working directory path contains characters unsupported by CAD scripts.")
    return f'"{raw}"'


def fmt_num(val: Any) -> str:
    return repr(_check_finite_float(val, "number"))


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


def _decode_console_bytes(data: bytes) -> str:
    """Decode AcCoreConsole stdout/stderr across macOS (UTF-8) and Windows (UTF-16LE/UTF-8/MBCS)."""
    if not data:
        return ""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    # Windows accoreconsole.exe frequently outputs UTF-16LE without BOM when piped
    if len(data) >= 4 and data[1::2].count(0) > len(data) // 4:
        trimmed = data[:-1] if (len(data) % 2 == 1) else data
        return trimmed.decode("utf-16-le", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gb18030", errors="replace")


def _decode_file(path: Path) -> str:
    return _decode_console_bytes(path.read_bytes())


def _wrap_lisp_loader(user_lsp: Path, out_file: Path, done_file: Path) -> str:
    """Generate outer AutoLISP harness that loads user code from an isolated file.

    Loading via (vl-catch-all-apply 'load ...) prevents unbalanced parentheses in user
    AutoLISP from escaping the error handler or bypassing _mcp_cleanup/done signaling.
    """
    return (
        "(setq _mcp_cleanup nil)\n"
        f"(setq _mcp_r (vl-catch-all-apply 'load (list {lsp_str(user_lsp.as_posix())})))\n"
        '(setq _mcp_ca 0) (while (and (< _mcp_ca 10) (> (logand (getvar "CMDACTIVE") 3) 0)) (command) (setq _mcp_ca (1+ _mcp_ca)))\n'
        "(if _mcp_cleanup (vl-catch-all-apply '_mcp_cleanup nil))\n"
        f'(setq _mcp_f (open {lsp_str(out_file.as_posix())} "w"))\n'
        "(if _mcp_f\n"
        "  (progn\n"
        "    (if (vl-catch-all-error-p _mcp_r)\n"
        '      (princ (strcat "ERROR: " (vl-catch-all-error-message _mcp_r)) _mcp_f)\n'
        "      (princ (vl-prin1-to-string _mcp_r) _mcp_f))\n"
        "    (close _mcp_f)))\n"
        f'(setq _mcp_f (open {lsp_str(done_file.as_posix())} "w"))\n'
        "(if _mcp_f (close _mcp_f))\n"
        "(princ)\n"
    )


def _build_script_lines(
    lsp_file: Path,
    *,
    drawing: Path | None,
    dwg_fmt: str,
    save_in_place: bool,
    export_to: Path | None,
    export_format: str | None,
    staged_out: Path | None,
    zoom_extents: bool,
) -> list[str]:
    scr_lines = [
        '(setvar "SECURELOAD" 0)',
        '(setvar "FILEDIA" 0)',
        '(setvar "CMDDIA" 0)',
        '(setvar "EXPERT" 5)',
        f"(load {lsp_str(lsp_file.as_posix())})",
    ]
    if zoom_extents:
        scr_lines.extend(["_.ZOOM", "_E"])

    if save_in_place and staged_out is not None and drawing is not None:
        ext = drawing.suffix.lower() or ".dwg"
        if ext == ".dxf":
            scr_lines.extend(["_.SAVEAS", "DXF", "16", _scr_quoted_path(staged_out)])
        else:
            scr_lines.extend(["_.SAVEAS", dwg_fmt, _scr_quoted_path(staged_out)])
    elif export_to is not None and staged_out is not None:
        ext = export_to.suffix.lower()
        if ext == ".dxf" or (export_format or "").upper() == "DXF":
            scr_lines.extend(["_.SAVEAS", "DXF", "16", _scr_quoted_path(staged_out)])
        else:
            fmt = export_format or dwg_fmt
            scr_lines.extend(["_.SAVEAS", fmt, _scr_quoted_path(staged_out)])

    scr_lines.extend(["_.QUIT", "_Y", ""])
    return scr_lines


def _run_engine(
    drawing: Path | None,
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
    t_limit = max(10.0, min(_check_positive_float(timeout, "timeout"), 300.0))

    try:
        user_lsp = run_dir / "user.lsp"
        lsp_file = run_dir / "run.lsp"
        out_file = run_dir / "out.txt"
        done_file = run_dir / "done"
        scr_file = run_dir / "run.scr"

        # Windows accoreconsole.exe prefers BOM-free UTF-8 (.lsp/.scr); macOS AcCoreConsole handles UTF-8 BOM cleanly for CJK
        lsp_encoding = "utf-8" if _is_windows() else "utf-8-sig"
        user_lsp.write_text(lisp_code, encoding=lsp_encoding)
        lsp_file.write_text(_wrap_lisp_loader(user_lsp, out_file, done_file), encoding=lsp_encoding)

        staged_out: Path | None = None
        if save_in_place:
            if drawing is None:
                raise ValueError("save_in_place requires a source drawing.")
            ext = drawing.suffix.lower() or ".dwg"
            staged_out = run_dir / f"saved{ext}"
        elif export_to is not None:
            ext = export_to.suffix.lower() or ".dwg"
            staged_out = run_dir / f"export{ext}"

        scr_lines = _build_script_lines(
            lsp_file,
            drawing=drawing,
            dwg_fmt=dwg_fmt,
            save_in_place=save_in_place,
            export_to=export_to,
            export_format=export_format,
            staged_out=staged_out,
            zoom_extents=zoom_extents,
        )
        # Always write .scr as BOM-free UTF-8 (BOM breaks line 1 in Windows accoreconsole.exe)
        newline = "\r\n" if _is_windows() else "\n"
        scr_file.write_bytes(newline.join(scr_lines).encode("utf-8"))

        cmd = [str(eng)]
        if drawing is not None:
            cmd.extend(["/i", str(drawing)])
        cmd.extend(["/s", str(scr_file)])
        if drawing is not None and not save_in_place and export_to is None:
            cmd.append("/readonly")

        run_kwargs: dict[str, Any] = {}
        if _is_windows():
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        proc = subprocess.run(
            cmd,
            cwd=str(run_dir),
            capture_output=True,
            input=b"\n",
            timeout=t_limit,
            **run_kwargs,
        )
        stderr_txt = _decode_console_bytes(proc.stderr or b"")
        stdout_txt = _decode_console_bytes(proc.stdout or b"")
        raw_log = "\n".join(part for part in (stderr_txt, stdout_txt) if part.strip())
        safe_log = _sanitize_console_log(raw_log)

        if not done_file.is_file():
            detail = f"\nEngine output:\n{safe_log}" if safe_log else ""
            raise RuntimeError(f"CAD engine did not finish AutoLISP execution (exit={proc.returncode}).{detail}")

        result_text = _decode_file(out_file) if out_file.is_file() else ""
        if result_text.startswith("ERROR: "):
            raise RuntimeError(result_text)

        if save_in_place:
            assert staged_out is not None and drawing is not None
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


def _create_blank_dwg_via_engine(target: Path) -> None:
    """Fallback when acadiso.dwt is absent: initialize a metric blank drawing via CAD engine."""
    cfg = ensure_configured()
    dwg_fmt = cfg.get("dwg_format") or "2018"
    init_lisp = '(setvar "MEASUREMENT" 1) (setvar "INSUNITS" 4) "OK"'
    _run_engine(None, init_lisp, export_to=target, export_format=dwg_fmt, timeout=60.0)


# ---------------------------------------------------------------------------
# Entity drawing LISP builder
# ---------------------------------------------------------------------------


def _color_pair(ent: dict[str, Any]) -> str:
    if "color" not in ent or ent["color"] is None:
        return ""
    c = _check_int(ent["color"], "color", min_val=1, max_val=256)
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
        color = _check_int(spec["color"], f"Layer {lname!r} color", min_val=1, max_val=256) if has_color else 7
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
            lw_val = _check_int(lw_raw, f"Layer {lname!r} lineweight", min_val=-3, max_val=211)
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


def _post_cmd_prop_ops(lay_name: str, lay: str, ent: dict[str, Any]) -> list[str]:
    post_ops: list[str] = []
    if lay_name != "0":
        post_ops.append(f"(setq _ed (entget _nl)) (entmod (subst (cons 8 {lay}) (assoc 8 _ed) _ed))")
    if "color" in ent and ent["color"] is not None:
        c = _check_int(ent["color"], "color", min_val=1, max_val=256)
        post_ops.append(
            f"(setq _ed (entget _nl)) "
            f"(entmod (if (assoc 62 _ed) (subst (cons 62 {c}) (assoc 62 _ed) _ed) (append _ed (list (cons 62 {c})))))"
        )
    return post_ops


def _post_cmd_props(lay_name: str, lay: str, ent: dict[str, Any]) -> str:
    post_ops = _post_cmd_prop_ops(lay_name, lay, ent)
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
        raw_bulges = ent.get("bulges")
        if raw_bulges is None:
            bulges: list[Any] = []
        elif isinstance(raw_bulges, list):
            bulges = raw_bulges
        else:
            raise ValueError(f"polyline at index {idx} requires 'bulges' to be a list of numbers.")
        v_parts = []
        for vi, pt in enumerate(pts):
            v_parts.append(f"(cons 10 {fmt_pt_list(pt, None)})")
            if vi < len(bulges) and bulges[vi] is not None:
                bv = _check_finite_float(bulges[vi], f"polyline bulge[{vi}]")
                if bv != 0.0:
                    v_parts.append(f"(cons 42 {repr(bv)})")
        verts = " ".join(v_parts)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPolyline") (cons 90 {len(pts)}) (cons 70 {closed}) {verts})))'
        )

    if etype == "rectangle":
        c1 = ent["corner1"]
        c2 = ent["corner2"]
        if not isinstance(c1, (list, tuple)) or len(c1) < 2 or not isinstance(c2, (list, tuple)) or len(c2) < 2:
            raise ValueError(f"rectangle at index {idx} requires corner1 and corner2 as [x, y].")
        x1 = _check_finite_float(c1[0], "corner1.x")
        y1 = _check_finite_float(c1[1], "corner1.y")
        x2 = _check_finite_float(c2[0], "corner2.x")
        y2 = _check_finite_float(c2[1], "corner2.y")
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        verts = " ".join(f"(cons 10 (list {fmt_num(x)} {fmt_num(y)}))" for x, y in pts)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbPolyline") (cons 90 4) (cons 70 1) {verts})))'
        )

    if etype == "polygon":
        c = ent["center"]
        if not isinstance(c, (list, tuple)) or len(c) < 2:
            raise ValueError(f"polygon at index {idx} requires center as [x, y].")
        cx = _check_finite_float(c[0], "polygon center.x")
        cy = _check_finite_float(c[1], "polygon center.y")
        r = _check_positive_float(ent["radius"], f"polygon at index {idx} radius")
        sides = _check_int(ent.get("sides", 6), f"polygon at index {idx} sides", min_val=3, max_val=MAX_POLYGON_SIDES)
        rot = math.radians(_check_finite_float(ent.get("rotation", 0.0), "polygon rotation"))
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
        r = fmt_num(_check_positive_float(ent["radius"], f"circle at index {idx} radius"))
        return (
            f'(_mk {idx} (entmake (list (cons 0 "CIRCLE") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbCircle") (cons 10 {ctr}) (cons 40 {r}))))'
        )

    if etype == "arc":
        ctr = fmt_pt_list(ent["center"], 0.0)
        r = fmt_num(_check_positive_float(ent["radius"], f"arc at index {idx} radius"))
        sa = fmt_num(math.radians(_check_finite_float(ent["start_angle"], "arc start_angle")))
        ea = fmt_num(math.radians(_check_finite_float(ent["end_angle"], "arc end_angle")))
        return (
            f'(_mk {idx} (entmake (list (cons 0 "ARC") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbCircle") (cons 10 {ctr}) (cons 40 {r}) '
            f'(cons 100 "AcDbArc") (cons 50 {sa}) (cons 51 {ea}))))'
        )

    if etype == "ellipse":
        ctr = fmt_pt_list(ent["center"], 0.0)
        if "major_axis" in ent and ent["major_axis"] is not None:
            ma = ent["major_axis"]
            if not isinstance(ma, (list, tuple)) or len(ma) < 2:
                raise ValueError(f"ellipse major_axis at index {idx} must be [mx, my].")
            mx = _check_finite_float(ma[0], "ellipse major_axis.x")
            my = _check_finite_float(ma[1], "ellipse major_axis.y")
            if math.hypot(mx, my) <= 0.0:
                raise ValueError(f"ellipse major_axis at index {idx} must be non-zero.")
            ratio = _check_finite_float(ent.get("ratio", 0.5), "ellipse ratio")
        else:
            rx = _check_positive_float(ent["rx"], f"ellipse at index {idx} rx")
            ry = _check_positive_float(ent["ry"], f"ellipse at index {idx} ry")
            rot = math.radians(_check_finite_float(ent.get("rotation", 0.0), "ellipse rotation"))
            if rx >= ry:
                mx, my = rx * math.cos(rot), rx * math.sin(rot)
                ratio = ry / rx
            else:
                mx, my = ry * math.cos(rot + math.pi / 2.0), ry * math.sin(rot + math.pi / 2.0)
                ratio = rx / ry
        if not (0.0 < ratio <= 1.0):
            raise ValueError(f"ellipse ratio at index {idx} must be in (0, 1], got {ratio}")
        sp = fmt_num(_check_finite_float(ent.get("start_param", 0.0), "ellipse start_param"))
        ep = fmt_num(_check_finite_float(ent.get("end_param", 2.0 * math.pi), "ellipse end_param"))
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
        scale = _check_positive_float(ent.get("scale", 1.0), f"hatch at index {idx} scale")
        angle = _check_finite_float(ent.get("angle", 0.0), f"hatch at index {idx} angle")
        boundary = ent.get("boundary")
        b_handles = ent.get("boundary_handles")
        keep_boundary = bool(ent.get("keep_boundary", False))
        if not boundary and not b_handles:
            raise ValueError(f"hatch at index {idx} requires 'boundary' points or 'boundary_handles'.")
        setup_parts: list[str] = ["(setq _hb nil _hs (ssadd))"]
        cleanup_part = ""
        if b_handles:
            if not isinstance(b_handles, list):
                raise ValueError(f"hatch boundary_handles at index {idx} must be a list.")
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
        post_ops = _post_cmd_prop_ops(lay_name, lay, ent)
        post_block = f"(if _hok (progn {' '.join(post_ops)}))" if post_ops else ""
        # Capture newly created hatch BEFORE deleting temporary boundary _hb so failure never reports an older entity
        return (
            f'{" ".join(setup_parts)} (setq _l (entlast)) '
            f'(if (> (sslength _hs) 0) (progn {h_cmd} (setq _ca 0) (while (and (< _ca 10) (> (logand (getvar "CMDACTIVE") 3) 0)) (command) (setq _ca (1+ _ca))))) '
            f"(setq _nl (entlast) _hok (and _nl (not (equal _nl _l)))) "
            f"{post_block} {cleanup_part} (_mke {idx} (if _hok _nl nil))"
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
        h = fmt_num(_check_positive_float(ent.get("height", 2.5), f"text at index {idx} height"))
        rot = fmt_num(math.radians(_check_finite_float(ent.get("rotation", 0.0), "text rotation")))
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
        h = fmt_num(_check_positive_float(ent.get("height", 2.5), f"mtext at index {idx} height"))
        w_val = _check_finite_float(ent.get("width", 0.0), f"mtext at index {idx} width")
        if w_val < 0.0:
            raise ValueError(f"mtext width at index {idx} must be >= 0, got {w_val}")
        w = fmt_num(w_val)
        rot = fmt_num(math.radians(_check_finite_float(ent.get("rotation", 0.0), "mtext rotation")))
        att_raw = ent.get("attachment", 1)
        if isinstance(att_raw, str):
            att_key = att_raw.strip().lower()
            if att_key not in _MTEXT_ATTACH_MAP:
                raise ValueError(f"Unsupported mtext attachment at index {idx}: {att_raw!r}")
            att = _MTEXT_ATTACH_MAP[att_key]
        else:
            att = _check_int(att_raw, f"mtext attachment at index {idx}", min_val=1, max_val=9)
        return (
            f'(_mk {idx} (entmake (list (cons 0 "MTEXT") (cons 100 "AcDbEntity") (cons 8 {lay}){col} '
            f'(cons 100 "AcDbMText") (cons 10 {at}) (cons 40 {h}) (cons 41 {w}) (cons 71 {att}) '
            f'(cons 50 {rot}) (cons 1 {txt}))))'
        )

    if etype == "insert":
        at = fmt_pt_list(ent["at"], 0.0)
        blk = lsp_str(str(ent["block"]))
        sc_val = _check_finite_float(ent.get("scale", 1.0), f"insert at index {idx} scale")
        if sc_val == 0.0:
            raise ValueError(f"insert scale at index {idx} cannot be 0.")
        sc = fmt_num(sc_val)
        rot = fmt_num(math.radians(_check_finite_float(ent.get("rotation", 0.0), "insert rotation")))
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
        ang = math.radians(_check_finite_float(ent.get("angle", 45.0), "dimension angle"))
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
            if not isinstance(c, (list, tuple)) or len(c) < 2:
                raise ValueError(f"{etype} at index {idx} requires center as [x, y].")
            cx = _check_finite_float(c[0], "dimension center.x")
            cy = _check_finite_float(c[1], "dimension center.y")
            r = _check_positive_float(ent["radius"], f"{etype} at index {idx} radius")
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
(defun _jrep (s old new / pos out olen)
  (setq out "" olen (strlen old))
  (while (setq pos (vl-string-search old s))
    (setq out (strcat out (substr s 1 pos) new)
          s (substr s (+ pos olen 1))))
  (strcat out s))
(defun _jstr (s)
  (setq s (if s (vl-string-translate "\\t\\r\\n" "   " s) ""))
  (setq s (_jrep s "\\\\" "\\\\\\\\"))
  (setq s (_jrep s "\\"" "\\\\\\""))
  (strcat "\\"" s "\\""))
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
    if target is not None:
        result["locked_by_app"] = bool(_drawing_lock_files(target))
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
    if target.exists() and not target.is_file():
        raise ValueError(f"Path must be a drawing file, not a directory: {rel}")

    created = False
    with _LOCK:
        if not target.exists():
            if not create_if_missing:
                raise FileNotFoundError(f"Drawing file not found in project: {rel}")
            if target.suffix.lower() != ".dwg":
                raise ValueError(f"create_if_missing requires a .dwg extension, got {target.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            template = _find_template_dwt()
            if template is not None:
                shutil.copyfile(template, target)
                try:
                    os.chmod(target, 0o644)
                except OSError:
                    pass
            else:
                _create_blank_dwg_via_engine(target)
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
        "locked_by_app": bool(_drawing_lock_files(target)),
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
    insunits_line = (
        f'(setvar "INSUNITS" {_check_int(insunits, "insunits", min_val=0, max_val=24)})'
        if insunits is not None
        else ""
    )

    lisp_code = f"""
(setq _os (getvar "OSMODE") _ce (getvar "CMDECHO"))
(setvar "OSMODE" 0)
(setvar "CMDECHO" 0)
(setq _df (open {lsp_str(draw_tsv.as_posix())} "w"))
(defun _mcp_cleanup ()
  (if _df (progn (close _df) (setq _df nil)))
  (setvar "OSMODE" _os)
  (setvar "CMDECHO" _ce))
(defun _mke (idx en / h)
  (if en
    (progn
      (setq h (cdr (assoc 5 (entget en))))
      (princ (strcat (itoa idx) "\\t" (if h h "") "\\n") _df)
      (setq _cnt (1+ _cnt)))
    (princ (strcat (itoa idx) "\\tFAIL\\n") _df)))
(defun _mk (idx ok)
  (_mke idx (if ok (entlast) nil)))
(defun _mkc (idx prev / en)
  (setq en (entlast))
  (_mke idx (if (and en (not (equal en prev))) en nil)))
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
    limit = _check_int(args.get("limit", 200), "limit", min_val=1, max_val=100000)
    to_file_arg = str(args.get("to_file") or "").strip()

    out_path: Path | None = None
    out_rel = ""
    if to_file_arg:
        out_path, out_rel = resolve_project_path(to_file_arg, allow_missing=True)
        _assert_safe_output_path(out_path, drawing, label="to_file")

    # Always stage TSV inside WORK first; publish atomically only after engine succeeds
    WORK.mkdir(parents=True, exist_ok=True)
    staged_tsv = WORK / f"entities-{time.time_ns()}.tsv"
    max_val = 0 if to_file_arg else limit

    lisp_code = f"""
(defun _s (_x) (rtos _x 2 3))
(defun _clean (s) (if s (vl-string-translate "\\t\\r\\n" "   " s) ""))
(setq _ss (ssget "_X" (list (cons 0 {lsp_str(types)}) (cons 8 {lsp_str(layer)}) (cons 410 "Model")))
      _i 0 _n 0 _max {max_val}
      _f (open {lsp_str(staged_tsv.as_posix())} "w"))
(defun _mcp_cleanup () (if _f (progn (close _f) (setq _f nil))))
(if _ss
  (while (and (< _i (sslength _ss)) (or (= _max 0) (< _i _max)))
    (setq _e (entget (ssname _ss _i)) _t (cdr (assoc 0 _e)))
    (princ (strcat (cdr (assoc 5 _e)) "\\t" _t "\\t" (_clean (cdr (assoc 8 _e)))
                   (if (assoc 2 _e) (strcat "\\t" (_clean (cdr (assoc 2 _e)))) "")) _f)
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
      (if (assoc 1 _e) (princ (strcat "\\t" (_clean (cdr (assoc 1 _e)))) _f)))
    (princ "\\n" _f)
    (setq _i (1+ _i) _n (1+ _n))))
(if _f (progn (close _f) (setq _f nil)))
(list (if _ss (sslength _ss) 0) _n)
"""
    try:
        with _LOCK:
            raw = _run_engine(drawing, lisp_code, timeout=120.0)
            if out_path is not None:
                if not staged_tsv.is_file():
                    raise RuntimeError("CAD engine did not produce entities output file.")
                # Normalize CAD engine output (which may use local MBCS/GB18030) to UTF-8
                utf8_tsv = WORK / f"entities-utf8-{time.time_ns()}.tsv"
                try:
                    utf8_tsv.write_text(_decode_file(staged_tsv), encoding="utf-8")
                    _atomic_replace(utf8_tsv, out_path)
                finally:
                    utf8_tsv.unlink(missing_ok=True)
        parts = raw.strip().strip("() ").split()
        total = parts[0] if len(parts) >= 1 else "0"
        written = parts[1] if len(parts) >= 2 else "0"
        if out_path is not None:
            return _ok_text(f"{written} of {total} matching entities written to {out_rel}")
        body = _decode_file(staged_tsv) if staged_tsv.is_file() else ""
        header = f"# {written} of {total} matching entities in {drawing_rel} (limit={limit}; use to_file for all)\n"
        return _ok_text(_truncate_text(header + body))
    finally:
        staged_tsv.unlink(missing_ok=True)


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
            if isinstance(rotate, bool):
                raise ValueError("'rotate' must be a finite angle number or {angle, base?: [x,y]}.")
            if isinstance(rotate, (int, float)):
                r_ang = fmt_num(rotate)
                r_base = "0,0"
            elif isinstance(rotate, dict) and rotate.get("angle") is not None:
                r_ang = fmt_num(rotate["angle"])
                r_base = fmt_pt_cmd(rotate.get("base", [0, 0]))
            else:
                raise ValueError("'rotate' must be a finite angle number or {angle, base?: [x,y]}.")
            ops.append(f'(command "_.ROTATE" _en "" "_non" {lsp_str(r_base)} {r_ang})')
        if scale is not None:
            if isinstance(scale, bool):
                raise ValueError("'scale' must be a positive finite factor or {factor, base?: [x,y]}.")
            if isinstance(scale, (int, float)):
                s_fac = fmt_num(_check_positive_float(scale, "scale"))
                s_base = "0,0"
            elif isinstance(scale, dict) and scale.get("factor") is not None:
                s_fac = fmt_num(_check_positive_float(scale["factor"], "scale.factor"))
                s_base = fmt_pt_cmd(scale.get("base", [0, 0]))
            else:
                raise ValueError("'scale' must be a positive finite factor or {factor, base?: [x,y]}.")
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
        if color is not None:
            c = _check_int(color, "color", min_val=1, max_val=256)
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
        f"(cons _n (reverse _created))"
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
    timeout = _check_positive_float(args.get("timeout", 60.0), "timeout")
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


_BLOCKED_COMMANDS = {"shell", "sh", "startapp", "ai_startapp"}


def act_command(args: dict[str, Any]) -> dict[str, Any]:
    drawing, _ = _resolve_drawing(args.get("drawing"))
    raw_args = args.get("args")
    cmd_str = args.get("command")
    save = bool(args.get("save", True))
    timeout = _check_positive_float(args.get("timeout", 60.0), "timeout")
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
    head_norm = tokens[0].strip().lstrip("_.-'").lower()
    if head_norm in _BLOCKED_COMMANDS:
        raise ValueError(f"Command {tokens[0]!r} is not permitted via autocad(action='command').")
    lisp_tokens = " ".join(lsp_str(t) for t in tokens)
    with _LOCK:
        res = _run_engine(drawing, f'(command {lisp_tokens}) "OK"', save_in_place=save, timeout=timeout)
    return _ok_text(_truncate_text(res))


def act_undo(args: dict[str, Any]) -> dict[str, Any]:
    drawing, drawing_rel = _resolve_drawing(args.get("drawing"))
    steps = _check_int(args.get("steps", 1), "steps", min_val=1, max_val=MAX_UNDO_SNAPSHOTS)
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
    _assert_safe_output_path(out_path, drawing, label="export path", allowed_exts=(".dwg", ".dxf"))

    cfg = ensure_configured()
    ext = out_path.suffix.lower()
    if fmt:
        fmt_u = fmt.upper()
        if fmt_u == "DXF":
            if ext != ".dxf":
                raise ValueError("DXF export requires a '.dxf' output path.")
            export_fmt = "DXF"
        elif fmt in VALID_DWG_FORMATS:
            if ext != ".dwg":
                raise ValueError(f"DWG format {fmt!r} requires a '.dwg' output path.")
            export_fmt = fmt
        else:
            valid_list = ", ".join(("DXF",) + VALID_DWG_FORMATS)
            raise ValueError(f"Unsupported export format {fmt!r}; use one of: {valid_list}.")
    else:
        export_fmt = "DXF" if ext == ".dxf" else (cfg.get("dwg_format") or "2018")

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
    max_size = _check_int(args.get("max_size", 1600), "max_size", min_val=200, max_val=4096)
    out_png_arg = str(args.get("out_png") or args.get("path") or "").strip()
    out_png_path: Path | None = None
    out_png_rel = ""
    if out_png_arg:
        out_png_path, out_png_rel = resolve_project_path(out_png_arg, allow_missing=True)
        _assert_safe_output_path(out_png_path, drawing, label="out_png", allowed_exts=(".png",))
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
(defun _xpt2 (pt tx ty sx sy cr sr)
  (if pt (_pt2 (_xform pt tx ty sx sy cr sr)) ""))
(setq _f (open {lsp_str(geom_file.as_posix())} "w"))
(defun _mcp_cleanup () (if _f (progn (close _f) (setq _f nil))))
(setq _t (tblnext "LAYER" T))
(while _t
  (princ (strcat "LAY\\t" (_clean (cdr (assoc 2 _t))) "\\t" (itoa (if (cdr (assoc 62 _t)) (abs (cdr (assoc 62 _t))) 7)) "\\n") _f)
  (setq _t (tblnext "LAYER")))
(defun _emit_hatch (_e _ly _cl tx ty sx sy cr sr / _sf _tail _in_loop _is_pl _et _p1 _ac _ar _asa _aea _accw _emx _erat _sdeg _sks _scps _g _k _v _tp _tp2 _sc _ang)
  (setq _sf (if (assoc 70 _e) (itoa (cdr (assoc 70 _e))) "0")
        _tail (member (assoc 91 _e) _e)
        _sc (* 0.5 (+ (abs sx) (abs sy)))
        _ang (atan sr cr))
  (defun _flush_e4 ()
    (if _scps
      (progn
        (princ (strcat "\\tE4," (itoa _sdeg) ",") _f)
        (foreach _kv (reverse _sks) (princ (strcat _kv ";") _f))
        (princ "," _f)
        (foreach _cp (reverse _scps) (princ (strcat _cp ";") _f))
        (setq _sks nil _scps nil))))
  (if _tail
    (progn
      (princ (strcat "HATCH\\t" _ly "\\t" _cl "\\t" _sf) _f)
      (setq _in_loop nil _is_pl nil _et 0 _p1 nil _ac nil _ar 0.0 _asa 0.0 _aea 0.0 _accw 1 _emx nil _erat 1.0 _sdeg 3 _sks nil _scps nil)
      (foreach _g (cdr _tail)
        (setq _k (car _g) _v (cdr _g))
        (cond
          ((or (= _k 97) (= _k 75)) (_flush_e4) (setq _in_loop nil))
          ((= _k 92)
            (_flush_e4)
            (setq _in_loop T _is_pl (= (logand _v 2) 2) _et 0 _p1 nil _ac nil _emx nil)
            (princ (if _is_pl "\\tLP" "\\tLE") _f))
          ((and _in_loop _is_pl (= _k 10))
            (setq _tp (_xform _v tx ty sx sy cr sr))
            (princ (strcat "\\tV," (_fnum (car _tp)) "," (_fnum (cadr _tp))) _f))
          ((and _in_loop _is_pl (= _k 42))
            (princ (strcat "," (_fnum (if (< (* sx sy) 0.0) (- _v) _v))) _f))
          ((and _in_loop (not _is_pl) (= _k 72))
            (_flush_e4)
            (setq _et _v _p1 nil _ac nil _emx nil _sdeg 3))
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
                (setq _ac nil))))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 10))
            (setq _ac (_xform _v tx ty sx sy cr sr)))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 11))
            (setq _emx (_xvec _v sx sy cr sr)))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 40)) (setq _erat _v))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 50)) (setq _asa _v))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 51)) (setq _aea _v))
          ((and _in_loop (not _is_pl) (= _et 3) (= _k 73))
            (setq _accw _v)
            (if (and _ac _emx)
              (progn
                (princ (strcat "\\tE3," (_fnum (car _ac)) "," (_fnum (cadr _ac)) "," (_fnum (car _emx)) "," (_fnum (cadr _emx)) "," (_fnum _erat) "," (_fnum _asa) "," (_fnum _aea) "," (itoa _accw)) _f)
                (setq _ac nil _emx nil))))
          ((and _in_loop (not _is_pl) (= _et 4) (= _k 94)) (setq _sdeg _v))
          ((and _in_loop (not _is_pl) (= _et 4) (= _k 40)) (setq _sks (cons (_fnum _v) _sks)))
          ((and _in_loop (not _is_pl) (= _et 4) (= _k 10))
            (setq _tp (_xform _v tx ty sx sy cr sr)
                  _scps (cons (strcat (_fnum (car _tp)) ":" (_fnum (cadr _tp))) _scps)))))
      (_flush_e4)
      (princ "\\n" _f))))
(defun _emit_ent (_en _e tx ty sx sy rot cr sr ovlay ovcol depth / _ty _rawly _ly _rawcl _tc _cl _p1 _p2 _p _r _fl _clflag _vs _cur _g _v _b _ma _sp _ep _deg _ks _cps _fps _ws _h _rr _tx _dt _p10 _p11 _p13 _p14 _p15 _p16 _mv _bn _bdef _ben _ip _bsx _bsy _brot _ntx _nty _nsx _nsy _nrot _ncr _nsr _emitted _tp0 _tp1 _tp2 _tp3 _vn _ve)
  (setq _ty (cdr (assoc 0 _e))
        _rawly (_clean (cdr (assoc 8 _e)))
        _ly (if (and (= _rawly "0") (/= ovlay "")) ovlay _rawly)
        _rawcl (if (assoc 62 _e) (cdr (assoc 62 _e)) 256)
        _tc (if (assoc 420 _e) (cdr (assoc 420 _e)) 0)
        _cl (strcat (itoa (if (and (= _rawcl 0) (/= ovcol 0)) ovcol _rawcl)) (if (> _tc 0) (strcat ":" (itoa _tc)) "")))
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
    ((= _ty "POLYLINE")
      (setq _fl (if (assoc 70 _e) (cdr (assoc 70 _e)) 0)
            _clflag (if (= (logand _fl 1) 1) "1" "0")
            _vs nil
            _vn (if _en (entnext _en) nil))
      (while (and _vn (setq _ve (entget _vn)) (= (cdr (assoc 0 _ve)) "VERTEX"))
        (if (assoc 10 _ve)
          (progn
            (setq _p (_xform (cdr (assoc 10 _ve)) tx ty sx sy cr sr)
                  _b (if (assoc 42 _ve) (cdr (assoc 42 _ve)) 0.0)
                  _b (if (< (* sx sy) 0.0) (- _b) _b)
                  _vs (cons (list (car _p) (cadr _p) _b) _vs))))
        (setq _vn (entnext _vn)))
      (if (>= (length _vs) 2)
        (progn
          (princ (strcat "LWPOLYLINE\\t" _ly "\\t" _cl "\\t" _clflag) _f)
          (foreach _v (reverse _vs)
            (princ (strcat "\\t" (_fnum (car _v)) "," (_fnum (cadr _v)) "," (_fnum (caddr _v))) _f))
          (princ "\\n" _f) 1)
        0))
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
            _ks nil _cps nil _fps nil _ws nil)
      (foreach _g _e
        (cond
          ((= (car _g) 40) (setq _ks (cons (_fnum (cdr _g)) _ks)))
          ((= (car _g) 41) (setq _ws (cons (_fnum (cdr _g)) _ws)))
          ((= (car _g) 10) (setq _p (_xform (cdr _g) tx ty sx sy cr sr) _cps (cons (_pt2 _p) _cps)))
          ((= (car _g) 11) (setq _p (_xform (cdr _g) tx ty sx sy cr sr) _fps (cons (_pt2 _p) _fps)))))
      (princ (strcat "SPLINE\\t" _ly "\\t" _cl "\\t" _deg "\\t") _f)
      (foreach _v (reverse _ks) (princ (strcat _v ";") _f))
      (princ "\\t" _f)
      (foreach _v (reverse _cps) (princ (strcat _v ";") _f))
      (princ "\\t" _f)
      (foreach _v (reverse _fps) (princ (strcat _v ";") _f))
      (princ "\\t" _f)
      (foreach _v (reverse _ws) (princ (strcat _v ";") _f))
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
            (setq _emitted (+ _emitted (_emit_ent _ben (entget _ben) _ntx _nty _nsx _nsy _nrot _ncr _nsr _ly (atoi _cl) (1+ depth)))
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
      (setq _dt (if (assoc 70 _e) (itoa (cdr (assoc 70 _e))) "0")
            _p10 (_xpt2 (cdr (assoc 10 _e)) tx ty sx sy cr sr)
            _p11 (_xpt2 (cdr (assoc 11 _e)) tx ty sx sy cr sr)
            _p13 (_xpt2 (cdr (assoc 13 _e)) tx ty sx sy cr sr)
            _p14 (_xpt2 (cdr (assoc 14 _e)) tx ty sx sy cr sr)
            _p15 (_xpt2 (cdr (assoc 15 _e)) tx ty sx sy cr sr)
            _p16 (_xpt2 (cdr (assoc 16 _e)) tx ty sx sy cr sr)
            _mv (if (assoc 42 _e) (cdr (assoc 42 _e)) 0.0)
            _tx (_clean (cdr (assoc 1 _e))))
      (princ (strcat "DIMENSION\\t" _ly "\\t" _cl "\\t" _dt "\\t" _p10 "\\t" _p11 "\\t" _p13 "\\t" _p14 "\\t" _p15 "\\t" _p16 "\\t" (_fnum _mv) "\\t" _tx "\\n") _f) 1)
    (T 0)))
(setq _ss (ssget "_X" '((410 . "Model"))) _i 0)
(if _ss
  (while (< _i (sslength _ss))
    (setq _cur_en (ssname _ss _i))
    (_emit_ent _cur_en (entget _cur_en) 0.0 0.0 1.0 1.0 0.0 1.0 0.0 "" 0 0)
    (setq _i (1+ _i))))
(if _f (progn (close _f) (setq _f nil)))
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

    layers, records = cad_render.parse_geom_records(raw_geom)
    svg_text = cad_render.render_preview_svg(drawing_rel, layers, records, width_px=max_size, height_px=max_size)

    tmp_dir = Path(tempfile.mkdtemp(prefix="preview-", dir=str(WORK)))
    try:
        png_bytes, backend = cad_render.render_svg_to_png(svg_text, layers, records, max_size, tmp_dir)
        saved_note = ""
        if out_png_path is not None:
            staged_png = tmp_dir / "out.png"
            staged_png.write_bytes(png_bytes)
            _atomic_replace(staged_png, out_png_path)
            saved_note = f" Saved PNG to {out_png_rel}."
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    b64 = base64.b64encode(png_bytes).decode("ascii")
    app_note = " Opened drawing in AutoCAD." if open_in_app else ""
    summary = _sanitize_text(
        f"Rendered preview of {drawing_rel} ({len(records)} model-space entities, {len(png_bytes)} bytes, renderer={backend}).{saved_note}{app_note}"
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
8. AutoLISP & commands: `autocad(action="lisp")` supports pure AutoLISP (`entmake`, `entget`, `entmod`, `ssget`, `command`; no `vla-*`/`vlax-*`), and `autocad(action="command")` runs underscore AutoCAD commands (`_.PURGE`, `_.AUDIT`, `_.FILLET`, `_.CHAMFER`, `_.OFFSET`, `_.TRIM`, `_.ARRAY`, 3D modeling, etc.). For scripts >3 KB, save a `.lsp` file in the project folder and pass `file`."""


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 stdio transport (strictly validated; never crashes on bad input)
# ---------------------------------------------------------------------------


def _ok_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": _sanitize_text(text)}]}


def _ok_json(payload: Any) -> dict[str, Any]:
    return _ok_text(_truncate_text(json.dumps(payload, indent=2, ensure_ascii=False)))


def _err_result(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": _sanitize_text(message)}]}


def handle_tool_call(name: str, arguments: Any) -> dict[str, Any]:
    if name != "autocad":
        return _err_result(f"Unknown tool: {name}")
    if arguments is None:
        args: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        return _err_result("Invalid tool arguments: expected a JSON object.")
    action = str(args.get("action") or "").strip().lower()
    fn = ACTION_DISPATCH.get(action)
    if fn is None:
        valid = ", ".join(ACTION_DISPATCH.keys())
        return _err_result(f"Unknown or missing action {action!r}; choose one of: {valid}.")
    try:
        return fn(args)
    except Exception as exc:
        return _err_result(str(exc) or exc.__class__.__name__)


def handle_prompt_get(name: str, arguments: Any) -> dict[str, Any]:
    if name != "autocad_drafting_guide":
        raise KeyError(f"Unknown prompt: {name}")
    if arguments is not None and not isinstance(arguments, dict):
        raise ValueError("Invalid prompt arguments: expected a JSON object.")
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
    if not isinstance(method, str) or not method:
        return None, {"code": -32600, "message": "Invalid Request: 'method' must be a non-empty string."}

    raw_params = msg.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return None, {"code": -32602, "message": "Invalid params: 'params' must be a JSON object."}
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    if method == "initialize":
        proto = params.get("protocolVersion")
        if proto is not None and not isinstance(proto, str):
            return None, {"code": -32602, "message": "Invalid params: 'protocolVersion' must be a string."}
        return (
            {
                "protocolVersion": proto or "2025-06-18",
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
        tname = params.get("name")
        if not isinstance(tname, str) or not tname:
            return None, {"code": -32602, "message": "Invalid params: 'name' must be a non-empty string."}
        targs = params.get("arguments")
        if targs is not None and not isinstance(targs, dict):
            return None, {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object."}
        return handle_tool_call(tname, targs or {}), None
    if method == "prompts/list":
        return {"prompts": PROMPTS}, None
    if method == "prompts/get":
        pname = params.get("name")
        if not isinstance(pname, str) or not pname:
            return None, {"code": -32602, "message": "Invalid params: 'name' must be a non-empty string."}
        pargs = params.get("arguments")
        if pargs is not None and not isinstance(pargs, dict):
            return None, {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object."}
        try:
            return handle_prompt_get(pname, pargs or {}), None
        except (KeyError, ValueError) as exc:
            return None, {"code": -32602, "message": str(exc)}
    return None, {"code": -32601, "message": f"Method not found: {method}"}


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("autocad: missing required project directory argument.\n")
        sys.exit(2)
    try:
        configure_project_dir(sys.argv[1])
    except ValueError as exc:
        sys.stderr.write(f"autocad: {exc}\n")
        sys.exit(2)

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
        if not isinstance(request, dict):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}}
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if "id" not in request:
            continue
        try:
            result, error = dispatch_request(request)
        except Exception as exc:
            result, error = None, {"code": -32603, "message": _sanitize_text(str(exc) or exc.__class__.__name__)}
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
