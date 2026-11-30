#!/usr/bin/env python3
"""Mount Guardian: reports shared project folder health, and for explicitly
authorized projects mirrors their git metadata locally and can restore it
when a mapping drops. Standard library only; stdio JSON-RPC 2.0.
"""

from __future__ import annotations

import concurrent.futures
import errno
import getpass
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

VERSION = "0.3.0"
# sshfs mounts report as fuse.sshfs; a bare "fuse" is far too broad (loopback
# FUSE mounts of all kinds), so it is deliberately not treated as shared.
LIVE_FSTYPES = {"fuse.sshfs", "sshfs", "9p", "virtiofs", "fuse.9p"}
DEAD_ERRNOS = {errno.ENOTCONN, errno.EIO, errno.EHOSTUNREACH, errno.ETIMEDOUT, errno.ECONNREFUSED}
STATE_LOCK = threading.Lock()
PROJECT_LOCKS: dict[str, threading.Lock] = defaultdict(threading.Lock)
LOCK_GUARD = threading.Lock()
STOP = threading.Event()
PROBE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="mg-probe")

TOOLS = [
    {
        "name": "mount_health",
        "description": "Report for each watched project folder whether it is currently shared and reachable, whether its git metadata resolves, and the state of its local mirror. Call this first before work that depends on a shared project folder, or when a workspace listing unexpectedly comes back empty.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mount_mirror_sync",
        "description": "Copy the git metadata of an authorized project folder into its local mirror directory. Only projects explicitly listed in the settings are mirrored; other folders are only watched, never copied. Safe to run repeatedly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project name to sync; omit to sync all authorized projects."}
            },
        },
    },
    {
        "name": "mount_heal",
        "description": "Restore a project folder's git metadata from its local mirror, after verifying the mirror was taken from that exact folder. Never runs while the folder is still shared, never deletes the existing metadata, and requires healing to be enabled in the settings. Call when mount_health reports broken, and continue only after healed is true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project name to heal; omit to heal all broken projects."}
            },
        },
    },
    {
        "name": "mount_release",
        "description": "Undo a previous restore: move the restored git metadata away from the project folder so an empty folder can be shared into it again. Only touches folders this tool restored itself; the existing metadata is kept as a dated backup. Call before re-sharing a folder that was restored earlier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project name to release; omit to release all restorable projects."}
            },
        },
    },
]

MARKER = "mount-guardian.restore.json"


def log(msg: str) -> None:
    sys.stderr.write(f"[mount-guardian] {msg}\n")
    sys.stderr.flush()


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    return default


def data_dir() -> Path:
    return Path(os.environ.get("MG_DATA_DIR", "~/.local/share/mount-guardian")).expanduser()


def load_config() -> dict:
    cfg = {
        "authorized_projects": [],
        "mirror_dir": data_dir() / "mirrors",
        "state_file": data_dir() / "status.json",
        "catalog_cmd": None,
        "auto_mirror": env_bool("MG_AUTO_MIRROR", True),
        "auto_heal": env_bool("MG_AUTO_HEAL", False),
        "use_sudo": env_bool("MG_USE_SUDO", True),
        "watch_interval_sec": 300,
    }
    raw_interval = os.environ.get("MG_WATCH_INTERVAL", "").strip()
    if raw_interval.isdigit():
        cfg["watch_interval_sec"] = int(raw_interval)
    for env_name in ("MG_MIRROR_PROJECTS", "MG_EXTRA_PROJECTS"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            try:
                items = json.loads(raw)
                if isinstance(items, list):
                    cfg["authorized_projects"] += [
                        p for p in items if isinstance(p, dict) and p.get("name") and p.get("path")
                    ]
            except json.JSONDecodeError:
                log(f"{env_name} is not valid JSON; ignored")
    raw_cmd = os.environ.get("MG_CATALOG_CMD", "").strip()
    if raw_cmd:
        try:
            cmd = json.loads(raw_cmd)
            if isinstance(cmd, list) and cmd and all(isinstance(a, str) for a in cmd):
                cfg["catalog_cmd"] = [str(Path(a).expanduser()) if i == 0 else a for i, a in enumerate(cmd)]
        except json.JSONDecodeError:
            log("MG_CATALOG_CMD is not a JSON array; ignored")

    cfg_path = Path(__file__).resolve().parent / "config.json"
    if cfg_path.is_file():
        try:
            local = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            local = {}
            log("config.json is not valid JSON; ignored")
        if isinstance(local.get("projects"), list):
            # An explicit project list in config.json replaces the settings list:
            # listing a project here is the local act of authorizing it.
            cfg["authorized_projects"] = [
                p for p in local["projects"] if isinstance(p, dict) and p.get("name") and p.get("path")
            ]
        for key in ("auto_mirror", "auto_heal", "use_sudo"):
            if isinstance(local.get(key), bool):
                cfg[key] = local[key]
        if isinstance(local.get("watch_interval_sec"), int):
            cfg["watch_interval_sec"] = local["watch_interval_sec"]
        for key in ("mirror_dir", "state_file"):
            if isinstance(local.get(key), str) and local[key]:
                cfg[key] = local[key]
        raw_cc = local.get("catalog_cmd")
        if isinstance(raw_cc, str) and raw_cc.strip():
            cfg["catalog_cmd"] = [str(Path(raw_cc).expanduser())]
    cfg["mirror_dir"] = Path(cfg["mirror_dir"]).expanduser()
    cfg["state_file"] = Path(cfg["state_file"]).expanduser()
    # De-duplicate authorized projects by resolved path.
    seen: dict[str, dict] = {}
    for p in cfg["authorized_projects"]:
        seen.setdefault(str(Path(p["path"]).expanduser()), p)
    cfg["authorized_projects"] = list(seen.values())
    return cfg


def project_lock(path: str) -> threading.Lock:
    with LOCK_GUARD:
        return PROJECT_LOCKS[path]


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def unescape_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mount_table() -> list[tuple[str, str, str]]:
    table = []
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3:
                    table.append((unescape_mount(parts[1]), parts[2], unescape_mount(parts[0])))
    except OSError:
        pass
    return table


def covering_mount(path: str, table: list[tuple[str, str, str]]) -> tuple[str, str, str] | None:
    best = None
    for target, fstype, source in table:
        if path == target or path.startswith(target.rstrip("/") + "/"):
            if best is None or len(target) > len(best[0]):
                best = (target, fstype, source)
    return best


def probe_alive(path: str) -> bool | None:
    """Touch the folder so a hung shared mount is not mistaken for a live one.

    Returns True (reachable), False (definitively dead: ENOTCONN and friends)
    or None (unknown: probe failed for unrelated reasons).
    """
    try:
        future = PROBE_POOL.submit(os.stat, path)
        future.result(timeout=5)
        return True
    except concurrent.futures.TimeoutError:
        return False
    except OSError as exc:
        if exc.errno in DEAD_ERRNOS:
            return False
        return None
    except Exception:
        return None


def is_live_mount(path: str, table: list[tuple[str, str, str]]) -> tuple[bool, str]:
    # Try the path as given, then its normalized form: a configured path that
    # goes through a symlink must still match the canonical mount table, or a
    # live mapping would be misjudged as offline (and healing might write
    # through the symlink into the live mapping).
    for candidate in dict.fromkeys([os.path.normpath(path), normalized(path)]):
        cover = covering_mount(candidate, table)
        if cover is None:
            continue
        target, fstype, _ = cover
        if fstype not in LIVE_FSTYPES:
            return False, f"local {fstype} on {target}"
        alive = probe_alive(candidate)
        if alive is False:
            return False, f"{fstype} on {target} not reachable"
        return True, f"{fstype} on {target}"
    return False, "no covering mount"


def git_ok(path: str) -> tuple[bool, str]:
    rc, out, err = run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"], timeout=20)
    if rc == 0 and out.strip() == "true":
        return True, "ok"
    return False, (err.strip() or out.strip() or f"rc={rc}")[:200]


def safe_name(name: str) -> str:
    # Keep CJK and other word characters; only replace path-hostile ones.
    return re.sub(r'[\\/:*?"<>\x00-\x1f]+', "_", name)


def normalized(path: str) -> str:
    """Resolve the project path once; every identity check uses this."""
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(Path(path).expanduser())


def project_key(proj: dict) -> str:
    """A stable, unique identity: the resolved path, not the display name."""
    return hashlib.sha256(normalized(proj["path"]).encode("utf-8")).hexdigest()[:12] + "-" + safe_name(proj["name"])


def mirror_path(cfg: dict, proj: dict) -> Path:
    return cfg["mirror_dir"] / f"{project_key(proj)}.git"


def mirror_meta_path(cfg: dict, proj: dict) -> Path:
    return cfg["mirror_dir"] / f"{project_key(proj)}.meta.json"


def current_head(path: str) -> str:
    rc, out, _ = run(["git", "-C", path, "rev-parse", "HEAD"], timeout=15)
    return out.strip() if rc == 0 else ""


def needs_root(target: Path) -> bool:
    probe = target if target.exists() else target.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return not os.access(probe, os.W_OK)


def sudo_prefix(cfg: dict, target: Path) -> list[str]:
    if cfg.get("use_sudo") and os.geteuid() != 0 and needs_root(target):
        return ["sudo", "-n", "--"]
    return []


def _rmtree_force(path: Path) -> None:
    """rmtree that clears read-only bits instead of crashing on them."""
    def on_error(func, p, _exc):
        try:
            os.chmod(p, os.stat(p).st_mode | stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
            func(p)
        except OSError:
            raise
    if path.is_symlink():
        raise ValueError(f"refusing to remove symlink {path}")
    shutil.rmtree(path, onerror=on_error)


def _copytree_force(src: Path, dst: Path) -> None:
    """copytree that preserves read-only bits correctly and refuses links."""
    for root, dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for name in dirs + files:
            s = Path(root) / name
            d = dst / rel / name
            if s.is_symlink():
                raise ValueError(f"symlink inside mirror source: {s}")
            if s.is_dir():
                d.mkdir(parents=True, exist_ok=True)
            else:
                shutil.copy2(s, d)


def mirror_sync_project(cfg: dict, proj: dict, table) -> dict:
    name, path = proj["name"], normalized(proj["path"])
    with project_lock(path):
        live, why = is_live_mount(path, table)
        if not live:
            return {"project": name, "synced": False, "reason": f"mapping not live ({why})"}
        ok, why = git_ok(path)
        if not ok:
            return {"project": name, "synced": False, "reason": f"git not resolving ({why})"}
        src = Path(path) / ".git"
        if src.is_symlink():
            return {"project": name, "synced": False, "reason": ".git is a symlink; not supported"}
        if not src.is_dir():
            return {"project": name, "synced": False,
                    "reason": ".git is a file (worktree or submodule checkout); not supported"}
        dst = mirror_path(cfg, proj)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        if tmp.exists():
            _rmtree_force(tmp)
        if shutil.which("rsync"):
            rc, _, err = run(["rsync", "-a", "--delete", str(src) + "/", str(tmp) + "/"], timeout=300)
            if rc != 0:
                return {"project": name, "synced": False, "reason": f"rsync rc={rc}: {err.strip()[:200]}"}
        else:
            try:
                _copytree_force(src, tmp)
            except (OSError, ValueError) as exc:
                if tmp.exists():
                    try:
                        _rmtree_force(tmp)
                    except OSError:
                        pass
                return {"project": name, "synced": False, "reason": f"copy failed: {exc}"[:200]}
        old = dst.with_name(dst.name + ".old")
        switched = False
        try:
            if dst.exists():
                if old.exists():
                    _rmtree_force(old)
                os.rename(dst, old)
            tmp.rename(dst)
            switched = True
        except OSError as exc:
            # The old mirror is the last known-good copy. Restore it if the
            # new copy cannot take its place, and never leave a half mirror.
            try:
                if not dst.exists() and old.exists():
                    os.rename(old, dst)
            except OSError as rollback_exc:
                return {"project": name, "synced": False,
                        "reason": f"switch failed ({exc}); rollback failed ({rollback_exc})"[:200]}
            if tmp.exists():
                try:
                    _rmtree_force(tmp)
                except OSError:
                    pass
            return {"project": name, "synced": False, "reason": f"switch failed: {exc}"[:200]}
        if switched and old.exists():
            try:
                _rmtree_force(old)
            except OSError as exc:
                log(f"old mirror retained after successful switch for {name}: {exc}")
        meta = {
            "synced_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "head": current_head(path),
            "source": path,
        }
        mirror_meta_path(cfg, proj).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return {"project": name, "synced": True, "head": meta["head"]}


def _read_marker(git_dir: Path) -> dict | None:
    marker = git_dir / MARKER
    if not marker.is_file():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def heal_project(cfg: dict, proj: dict, table) -> dict:
    """Restore .git from the mirror into a dropped folder.

    Never deletes: the previous .git (if any) is moved aside and kept, the new
    copy is fully staged before the switch, and the mirror's recorded source
    must match the target path exactly.
    """
    name, path = proj["name"], normalized(proj["path"])
    with project_lock(path):
        live, why = is_live_mount(path, table)
        if live:
            return {"project": name, "healed": False, "reason": f"mapping is live ({why}); nothing to heal"}
        if not Path(path).is_dir():
            return {"project": name, "healed": False, "reason": "folder missing or not a directory"}
        ok, _ = git_ok(path)
        if ok:
            return {"project": name, "healed": False, "reason": "git already resolves; nothing to heal"}
        src = mirror_path(cfg, proj)
        if not src.is_dir():
            return {"project": name, "healed": False, "reason": "no local mirror available"}
        meta_file = mirror_meta_path(cfg, proj)
        meta = None
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = None
        if not isinstance(meta, dict) or meta.get("source") != path:
            return {"project": name, "healed": False,
                    "reason": "mirror was taken from a different folder; refusing to restore"}

        dst = Path(path) / ".git"
        if dst.is_symlink():
            return {"project": name, "healed": False, "reason": ".git is a symlink; refusing"}
        ts = time.strftime("%Y%m%dT%H%M%S")
        staging = Path(path) / f".git.mg-stage-{ts}"
        backup = Path(path) / f".git.mg-kept-{ts}"
        moved_original = False
        try:
            pre = sudo_prefix(cfg, staging)
            if pre:
                rc, _, err = run(pre + ["cp", "-a", "--", str(src), str(staging)], timeout=300)
            else:
                try:
                    _copytree_force(src, staging)
                    rc, err = 0, ""
                except (OSError, ValueError) as exc:
                    rc, err = 1, str(exc)
            if rc != 0:
                return {"project": name, "healed": False, "reason": f"staging copy failed: {str(err)[:200]}"}
            rc, out, _ = run(["git", "--git-dir", str(staging), "rev-parse", "--is-inside-git-dir"], timeout=20)
            if rc != 0:
                return {"project": name, "healed": False, "reason": "staged mirror does not resolve as git metadata"}
            if dst.exists():
                os.rename(dst, backup)
                moved_original = True
            os.rename(staging, dst)
            user = getpass.getuser()
            run(pre + ["chown", "-R", f"{user}:{user}", "--", str(dst)], timeout=300)
            marker = {
                "restored_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "restored_from": str(src),
                "restored_to": str(dst),
            }
            (dst / MARKER).write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
            ok, why = git_ok(path)
            actions = ["staged mirror from " + str(src)]
            if moved_original:
                actions.append(f"kept previous .git as {backup.name}")
            actions.append("switched .git to the restored copy")
            return {"project": name, "healed": ok, "actions": actions, "git": why,
                    "source": str(src), "target": str(dst)}
        except OSError as exc:
            # Put things back before reporting failure.
            if moved_original and not dst.exists() and backup.exists():
                try:
                    os.rename(backup, dst)
                except OSError:
                    pass
            return {"project": name, "healed": False, "reason": f"restore failed: {exc}"[:200]}
        finally:
            if staging.exists():
                try:
                    _rmtree_force(staging)
                except OSError:
                    pass


def release_project(cfg: dict, proj: dict, table) -> dict:
    """Undo a restore: move the restored .git aside so the folder is empty
    again and can be re-shared from the host side."""
    name, path = proj["name"], normalized(proj["path"])
    with project_lock(path):
        dst = Path(path) / ".git"
        marker = _read_marker(dst)
        if marker is None:
            return {"project": name, "released": False,
                    "reason": "no restore marker found; only folders this tool restored can be released"}
        ts = time.strftime("%Y%m%dT%H%M%S")
        aside = Path(path) / f".git.mg-released-{ts}"
        try:
            os.rename(dst, aside)
        except OSError as exc:
            return {"project": name, "released": False, "reason": f"move failed: {exc}"[:200]}
        return {"project": name, "released": True, "moved_to": aside.name,
                "note": "folder is empty again; the restored copy is kept as " + aside.name}


def catalog_status(cfg: dict) -> dict:
    cmd = cfg.get("catalog_cmd")
    if not cmd or not Path(cmd[0]).exists():
        return {"configured": False, "ok": None, "note": "catalog command not configured"}
    rc, out, err = run(cmd + ["worktree", "ps", "--json"], timeout=30)
    if rc != 0:
        return {"configured": True, "ok": False, "error": (err.strip() or f"rc={rc}")[:200]}
    try:
        result = json.loads(out).get("result", {})
        worktrees = result.get("totalCount", len(result.get("worktrees", [])))
    except json.JSONDecodeError:
        return {"configured": True, "ok": False, "error": "unparseable catalog output"}
    rc2, out2, _ = run(cmd + ["agent", "list", "--json"], timeout=30)
    agents = None
    if rc2 == 0:
        try:
            agents = len(json.loads(out2).get("result", {}).get("agents", []))
        except json.JSONDecodeError:
            agents = None
    return {"configured": True, "ok": True, "worktrees": worktrees, "agents": agents}


def discover_projects(cfg: dict, table) -> list[dict]:
    """Authorized projects plus shared mounts that hold a git repository;
    discovery only adds folders to the report, never to mirroring."""
    found: dict[str, dict] = {}

    def consider(path: Path) -> None:
        try:
            if (path / ".git").exists():
                found.setdefault(normalized(str(path)), {"name": path.name, "path": normalized(str(path))})
        except OSError:
            pass

    for target, fstype, _ in table:
        if fstype not in LIVE_FSTYPES:
            continue
        root = Path(target)
        consider(root)
        try:
            children = sorted(root.iterdir())[:50]
        except OSError:
            continue
        for child in children:
            if child.is_dir():
                consider(child)

    for proj in cfg["authorized_projects"]:
        found.setdefault(normalized(proj["path"]), {"name": proj["name"], "path": normalized(proj["path"])})

    state_file = cfg["state_file"]
    with STATE_LOCK:
        saved = {}
        if state_file.is_file():
            try:
                saved = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = {}
    for proj in saved.get("known_projects", []):
        if not isinstance(proj, dict) or not proj.get("name") or not proj.get("path"):
            continue
        saved_path = normalized(proj["path"])
        # Drop paths from an old host/mount namespace once they no longer
        # exist. Keep existing skeletons so an offline shared folder remains
        # diagnosable, and keep every explicitly authorized project.
        if Path(saved_path).is_dir() or is_authorized(cfg, saved_path):
            found.setdefault(saved_path, {"name": proj["name"], "path": saved_path})
    return sorted(found.values(), key=lambda p: p["name"])


def is_authorized(cfg: dict, path: str) -> bool:
    normalized_path = normalized(path)
    return any(normalized(p["path"]) == normalized_path for p in cfg["authorized_projects"])


def collect_status(cfg: dict) -> dict:
    table = mount_table()
    projects = discover_projects(cfg, table)
    rows = []
    worst = "ok"
    for proj in projects:
        name, path = proj["name"], proj["path"]
        live, why = is_live_mount(path, table)
        exists = Path(path).is_dir()
        git, git_why = (git_ok(path) if exists else (False, "path missing"))
        meta = None
        meta_file = mirror_meta_path(cfg, proj)
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = None
        restored = _read_marker(Path(path) / ".git") if (exists and not live) else None
        state = "ok" if (live and git) else ("degraded" if git else "broken")
        if state == "broken":
            worst = "broken"
        elif state == "degraded" and worst == "ok":
            worst = "degraded"
        rows.append({
            "name": name, "path": path, "exists": exists,
            "live_mount": live, "mount_detail": why,
            "git_ok": git, "git_detail": git_why,
            "state": state, "mirror": meta,
            "authorized": is_authorized(cfg, path),
            "restored": bool(restored),
        })
    return {
        "overall": worst,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "projects": rows,
        "known_projects": projects,
        "catalog": catalog_status(cfg),
        "config": {"auto_mirror": cfg["auto_mirror"], "auto_heal": cfg["auto_heal"]},
    }


def write_state(cfg: dict, status: dict) -> None:
    with STATE_LOCK:
        cfg["state_file"].parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg["state_file"].with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(cfg["state_file"])


def pick_projects(cfg: dict, args: dict, table) -> list[dict]:
    wanted = (args or {}).get("project")
    projects = discover_projects(cfg, table)
    if not wanted:
        return projects
    matched = [p for p in projects if p["name"] == wanted]
    if not matched:
        raise ValueError(f"unknown project: {wanted}")
    return matched


def watcher(cfg: dict) -> None:
    while not STOP.is_set():
        try:
            table = mount_table()
            for proj in discover_projects(cfg, table):
                if not is_authorized(cfg, proj["path"]):
                    continue  # discovery reports; only authorized projects act
                live, _ = is_live_mount(proj["path"], table)
                if live and cfg["auto_mirror"]:
                    res = mirror_sync_project(cfg, proj, table)
                    if res.get("synced"):
                        log(f"mirrored {proj['name']} @ {res.get('head', '')[:8]}")
                elif not live and cfg["auto_heal"]:
                    ok, _ = git_ok(proj["path"]) if Path(proj["path"]).is_dir() else (False, "missing")
                    if not ok:
                        res = heal_project(cfg, proj, table)
                        log(f"heal {proj['name']}: {json.dumps(res, ensure_ascii=False)}")
            write_state(cfg, collect_status(cfg))
        except Exception as exc:  # never let the watcher die
            log(f"watcher error: {exc}")
        STOP.wait(max(30, int(cfg.get("watch_interval_sec", 300))))


def handle_tool(cfg: dict, name: str, args: dict) -> dict:
    table = mount_table()
    if name == "mount_health":
        status = collect_status(cfg)
        write_state(cfg, status)
        return ok_json(status)
    if name == "mount_mirror_sync":
        results = []
        for p in pick_projects(cfg, args, table):
            if not is_authorized(cfg, p["path"]):
                results.append({"project": p["name"], "synced": False,
                                "reason": "not authorized for mirroring; add it to the mirror projects setting"})
                continue
            results.append(mirror_sync_project(cfg, p, table))
        write_state(cfg, collect_status(cfg))
        return ok_json({"results": results})
    if name == "mount_heal":
        results = []
        for p in pick_projects(cfg, args, table):
            if not is_authorized(cfg, p["path"]):
                results.append({"project": p["name"], "healed": False,
                                "reason": "not authorized; add it to the mirror projects setting"})
                continue
            if not cfg["auto_heal"]:
                results.append({"project": p["name"], "healed": False,
                                "reason": "healing is disabled; enable it in the settings first"})
                continue
            results.append(heal_project(cfg, p, table))
        status = collect_status(cfg)
        write_state(cfg, status)
        return ok_json({"results": results, "catalog": status["catalog"], "overall": status["overall"]})
    if name == "mount_release":
        results = []
        for p in pick_projects(cfg, args, table):
            results.append(release_project(cfg, p, table))
        write_state(cfg, collect_status(cfg))
        return ok_json({"results": results})
    return err_result(f"unknown tool: {name}")


def ok_json(payload) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=1)}]}


def err_result(message: str) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def answer(cfg: dict, message: dict) -> dict | None:
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mount-guardian", "version": VERSION},
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            return handle_tool(cfg, params.get("name", ""), params.get("arguments") or {})
        except ValueError as exc:
            return err_result(str(exc))
        except Exception as exc:
            return err_result(f"{type(exc).__name__}: {exc}")
    if method == "ping":
        return {}
    return None


def main() -> None:
    cfg = load_config()
    threading.Thread(target=watcher, args=(cfg,), daemon=True).start()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        result = answer(cfg, request)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    STOP.set()


if __name__ == "__main__":
    main()
