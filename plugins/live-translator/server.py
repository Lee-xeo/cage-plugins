#!/usr/bin/env python3
"""App-only MCP backend for live bilingual Markdown translation."""

from __future__ import annotations

import atexit
import base64
import collections
import copy
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any

BRIDGE_BIN = shutil.which("claude-cage") or "/usr/bin/claude-cage"
LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 18765
LOCAL_MODEL = "hy-mt2"
MAX_MESSAGES = 120
TOOL_KINDS = frozenset(("tool", "plan", "wrap_up", "subagent"))
MAX_CACHE = 800
MAX_SSE_LINE = 64 * 1024
MAX_SSE_BYTES = 2 * 1024 * 1024
STREAM_SECONDS = 45
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")

# 仅对插件浮窗开放，不向对话模型暴露任何工具。
TOOLS: list[dict[str, Any]] = [
    {
        "name": "translator_service",
        "description": "Inspect, test or select a translation service in the floating panel.",
        "inputSchema": {
            "type": "object", "required": ["action"],
            "properties": {k: {"type": "string"} for k in ("action", "engine", "base", "model", "ticket", "images", "instance", "anchor")},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "translator_get_state",
        "description": "Read active session list, bilingual Markdown timeline, and engine status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional session identifier; empty follows the latest active session.",
                },
                "before": {"type": "integer", "description": "Load preceding records at the current history cursor."},
                "history_session": {"type": "string", "description": "Session owning the history cursor."},
                "anchor": {"type": "string", "description": "Read a page before this message."},
                "revision": {"type": "integer", "description": "Last timeline revision already displayed."}
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "translator_select_session",
        "description": "Switch between automatic active session following and a specific session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Target session identifier, or empty string for automatic follow.",
                }
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "translator_set_options",
        "description": "Adjust runtime display and translation options.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "anchor": {"type": "string"},
                "cloud_scope": {"type": "string"},
                "hidden": {"type": "boolean"},
                "cloud_session": {"type": "string", "description": "Visible session approved for cloud translation."},
                "paused": {"type": "boolean", "description": "Pause or resume background translation."},
                "show_thinking": {"type": "boolean", "description": "Show and translate reasoning blocks."},
                "show_tools": {"type": "boolean", "description": "Show tool activity and option cards."},
                "translate_images": {"type": "boolean", "description": "Extract and translate text inside images."},
                "translate_user": {"type": "boolean", "description": "Also translate user messages."},
                "retry_errors": {"type": "boolean", "description": "Retry failed translation items."},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "translator_clear_cache",
        "description": "Clear in-memory translation cache and re-translate visible messages.",
        "inputSchema": {"type": "object", "properties": {"anchor": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]

# 单条常驻流式监听脚本：在工作区内高频轻量检测焦点切换与 .jsonl 增量，按行瘦身并实时 push。
REMOTE_WATCHER_SCRIPT = r"""
import base64, collections, hashlib, io, json, os, pathlib, select, stat, sys, time

try:
    from PIL import Image as _PILImage
except Exception:
    _PILImage = None

home = pathlib.Path.home()
show_tools = False
read_images = read_user_images = False
active_guard = hint_guard = ""
active_stat = None
max_reset_bytes = 16 * 1024 * 1024
page_bytes = 4 * 1024 * 1024
want_sid = ""
active_path = ""
active_offset = 0
selection_id = 0
max_line = 8 * 1024 * 1024
max_meta = 1024 * 1024
discard_tail = False
resume_hint = ("", 0)
last_scan = 0.0
last_sessions_sig = ""
cached_sessions = []
meta_file_cache = {}
STRUCTURED_TOOLS = ("wrap_up", "update_plan", "todowrite", "update_steps", "askuserquestion", "ask_question", "exitplanmode")

def make_tool_thumb(b64_data):
    if not isinstance(b64_data, str) or not b64_data or _PILImage is None or len(b64_data) > 6_000_000:
        return ""
    try:
        raw = base64.b64decode(b64_data, validate=True)
        im = _PILImage.open(io.BytesIO(raw))
        if im.width * im.height > 24_000_000:
            return ""
        im.thumbnail((240, 160))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=68)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""

def extract_relevant_line(raw_line, pos=None, images_only=False):
    # 快速过滤非对话内部行（如几百 KB 的 api-request-blob / api-request-shape / attachment）
    if b'"user"' not in raw_line and b'"assistant"' not in raw_line:
        return None
    try:
        obj = json.loads(raw_line)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    rtype = obj.get("type")
    if rtype not in ("user", "assistant"):
        return None
    if obj.get("isMeta") or obj.get("isSidechain"):
        return None

    # 仅桥接解析时间线需要的字段。原始记录中的 mcpMeta 等可能重复携带整张截图。
    obj = {k: obj[k] for k in ("type", "message", "text", "uuid", "timestamp", "apiBlockIndex",
           "thinkingDisplay", "isCompactSummary", "isVisibleInTranscriptOnly", "origin", "turnOrigin") if k in obj}
    if pos is not None:
        obj["_pos"] = pos
    msg = obj.get("message")
    if images_only:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            return None
        images = [b if isinstance(b, dict) and b.get("type") == "image" else {} for b in content]
        if not any(images):
            return None
        msg["content"] = images
    if isinstance(msg, dict):
        obj["message"] = {k: msg[k] for k in ("id", "content") if k in msg}
        content = msg.get("content")
        if isinstance(content, list) and not (read_images and (rtype != "user" or read_user_images)):
            # 保留块下标，禁用时不把图片原始数据传到宿主机。
            for i, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "image":
                    content[i] = {}
        if rtype == "user" and isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                    continue
                rc = blk.get("content")
                if isinstance(rc, str) and len(rc) > 1200:
                    blk["content"] = rc[:1200] + "\n..."
                elif isinstance(rc, list):
                    new_rc = []
                    thumb_cnt = 0
                    blk_changed = False
                    for sub in rc:
                        if not isinstance(sub, dict):
                            continue
                        st_type = sub.get("type")
                        if st_type == "image":
                            blk_changed = True
                            src = sub.get("source") or {}
                            if not isinstance(src, dict) or src.get("media_type") not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                                continue
                            b64 = src.get("data") if src.get("type") == "base64" else ""
                            uri = make_tool_thumb(b64) if show_tools and thumb_cnt < 4 else ""
                            if uri:
                                new_rc.append({"type": "image_thumb", "uri": uri})
                                thumb_cnt += 1
                        elif st_type == "text":
                            st = sub.get("text")
                            if isinstance(st, str) and len(st) > 1200:
                                new_rc.append({"type": "text", "text": st[:1200] + "\n..."})
                                blk_changed = True
                            else:
                                new_rc.append(sub)
                    if blk_changed:
                        blk["content"] = new_rc
        elif rtype == "assistant" and isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                bt = blk.get("type")
                if bt == "thinking":
                    sig = blk.get("signature")
                    if isinstance(sig, str) and len(sig) > 128:
                        blk["signature"] = sig[:128]
                elif bt == "tool_use":
                    tname = str(blk.get("name") or "").lower()
                    inp = blk.get("input")
                    if isinstance(inp, dict) and not any(k in tname for k in STRUCTURED_TOOLS):
                        for ik, iv in list(inp.items()):
                            if isinstance(iv, str) and len(iv) > 1200:
                                inp[ik] = iv[:1200] + "\n..."
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"

def open_regular(path):
    # 打开后再核验文件描述符，防止检查与读取之间文件被替换为软链或管道。
    # 从受信任的主目录逐层打开，禁止跟随中间目录链接。
    parts = pathlib.Path(path).relative_to(home).parts
    parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            if part == "..":
                raise OSError("invalid parent")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("expected regular file")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise

def scan_sessions():
    meta_by_cli = {}
    dp_root = home / ".local/share/desktop-profiles"
    seen_meta = set()
    if dp_root.is_dir():
        for mf in dp_root.glob("*/data/claude-code-sessions/*/*/local_*.json"):
            mkey = str(mf)
            seen_meta.add(mkey)
            try:
                mst = mf.lstat()
                if not stat.S_ISREG(mst.st_mode) or mst.st_size > max_meta:
                    continue
            except OSError:
                continue
            sig = (mst.st_ino, mst.st_mtime_ns, mst.st_size)
            cached = meta_file_cache.get(mkey)
            if cached and cached[0] == sig:
                cid, info = cached[1]
            else:
                try:
                    with open_regular(mf) as f:
                        raw = f.read(max_meta + 1)
                    if len(raw) > max_meta:
                        continue
                    d = json.loads(raw)
                    cid = d.get("cliSessionId")
                    if not isinstance(cid, str) or not cid:
                        continue
                    info = {
                        "title": (d.get("title") or "").strip()[:80],
                        "cwd": (d.get("cwd") or "").strip()[:4096],
                        "focused_at": int(d.get("lastFocusedAt") or 0),
                        "archived": bool(d.get("isArchived")),
                    }
                except (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
                    continue
                meta_file_cache[mkey] = (sig, (cid, info))
            if cid:
                meta_by_cli.setdefault(cid, []).append(info)

    for key in meta_file_cache.keys() - seen_meta:
        del meta_file_cache[key]
    roots = []
    wb = home / ".local/share/workbench/claude-accounts"
    if wb.is_dir():
        roots.extend(wb.glob("*/config/projects"))
    default_proj = home / ".claude/projects"
    if default_proj.is_dir():
        roots.append(default_proj)

    sessions = []
    paths = list(dict.fromkeys(jf for r in roots for jf in r.glob("*/*.jsonl")))
    allowed_dirs = {parent for parent in {f.parent for f in paths}
                    if not any(d.is_symlink() for d in (parent, *parent.parents) if d != home)}
    paths = [f for f in paths if f.parent in allowed_dirs]
    counts = collections.Counter(jf.stem for jf in paths)
    for jf in paths:
        if jf.is_symlink() or not jf.is_file():
            continue
        rp = str(jf)
        try:
            st = jf.stat()
        except OSError:
            continue
        if st.st_size < 20:
            continue
        sid = hashlib.sha256(os.fsencode(rp)).hexdigest()
        candidates = meta_by_cli.get(jf.stem, [])
        # 不同账号可能复用相同的 CLI ID，无法唯一确定归属时不借用别的配置的聚焦时间。
        unique = counts[jf.stem] == 1 and len(candidates) == 1
        m = candidates[0] if unique else {}
        archived = bool(m.get("archived"))
        proj_slug = jf.parent.name
        cwd = m.get("cwd") or ""
        project = pathlib.Path(cwd).name if cwd else proj_slug.split("-")[-1]
        title = m.get("title") or project or sid[:8]
        if counts[jf.stem] > 1 or len(candidates) > 1:
            project = proj_slug
            title = f"{proj_slug[:60]} · {sid[:8]}"
        if archived:
            title = f"[已归档] {title}"
        mtime_ms = int(st.st_mtime * 1000)
        focused_at = int(m.get("focused_at") or 0)
        sessions.append({
            "id": sid,
            "path": rp,
            "title": title[:80],
            "project": project[:40],
            "size": st.st_size,
            "mtime_ms": mtime_ms,
            "focused_at": focused_at,
            "archived": archived,
        })
    # 自动跟随以 Claude Desktop 实际聚焦时间 focused_at 为第一优先级，避免被后台跑任务的会话抢走焦点
    sessions.sort(
        key=lambda x: (not x["archived"], 1 if x["focused_at"] > 0 else 0, x["focused_at"], x["mtime_ms"]),
        reverse=True,
    )
    return sessions

def emit(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
    sys.stdout.flush()

def pick_session(sessions):
    if want_sid:
        return next((s for s in sessions if s["id"] == want_sid), None)
    return sessions[0] if sessions else None

def file_guard(f, offset):
    # 校验文件身份和已读边界，追加新行不会让已读快照失效。
    st = os.fstat(f.fileno())
    # 增长也可能伴随中段改写。复核旧前缀后，本轮只需再计算新增部分。
    checked, digest = getattr(f, "_verified_prefix", (0, None))
    if digest is None or checked >= offset:
        digest = hashlib.sha256()
        checked = 0
    f.seek(checked)
    remaining = offset - checked
    while remaining:
        chunk = f.read(min(1048576, remaining))
        if not chunk:
            raise OSError("file changed during verification")
        digest.update(chunk)
        remaining -= len(chunk)
    after = os.fstat(f.fileno())
    if (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise OSError("file changed during verification")
    f._verified_prefix = (offset, digest)
    return f"{st.st_dev}:{st.st_ino}:{digest.hexdigest()}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def can_resume(f, offset, guard):
    st = os.fstat(f.fileno())
    old = guard.split(":")
    if len(old) != 6 or not old[3].isdecimal() or len(old[3]) > 20 or offset < 0:
        return False
    if old[:2] != [str(st.st_dev), str(st.st_ino)] or offset > st.st_size:
        return False
    if old[3:] == [str(st.st_size), str(st.st_mtime_ns), str(st.st_ctime_ns)]:
        return True
    current = file_guard(f, offset)
    if current.split(":")[:3] != old[:3]:
        f._verified_prefix = (0, None)
        return False
    # 文件增长且整个旧前缀一致才允许增量恢复。
    return st.st_size > int(old[3])

def read_delta(f, start, end, skipping, reset, positioned=False, images_only=False):
    # 超长行跨轮次跳过；尚未写完的普通行保留起点，下次追加后再解析。
    kept = []
    f.seek(start)
    while f.tell() < end:
        pos = f.tell()
        if not reset and pos - start >= max_reset_bytes:
            break
        line = f.readline(min(max_line + 1, end - pos))
        if not line:
            break
        if skipping or len(line) > max_line:
            skipping = not line.endswith(b"\n")
            continue
        if not line.endswith(b"\n"):
            f.seek(pos)
            break
        try:
            rel = extract_relevant_line(line, pos if positioned else None, images_only)
        except (TypeError, ValueError, RecursionError):
            continue
        if rel:
            kept.append(rel)
    return "".join(kept), f.tell(), skipping

def page_start(f, end):
    # 用正文密度确定起点。连续截图、工具记录不应把第一页挤成空白。
    cut = end
    visible = 0
    while cut > 0 and end - cut < 2 * max_reset_bytes and visible < 18:
        start = max(0, cut - page_bytes)
        f.seek(start)
        for line in f.read(cut - start).split(b"\n"):
            if b'"assistant"' not in line or b'"message"' not in line:
                continue
            if b'"text"' not in line and b'"updates"' not in line:
                continue
            try:
                row = json.loads(line)
                if row.get("type") != "assistant" or row.get("isSidechain") or row.get("isMeta"):
                    continue
                blocks = row["message"]["content"]
                if isinstance(blocks, str) or any(
                    b.get("type") == "text" and b.get("text")
                    or b.get("type") == "thinking" and b.get("thinking") and row.get("thinkingDisplay") == "updates"
                    for b in blocks
                ):
                    visible += 1
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                continue
        cut = start
    if not cut:
        return 0
    # 跨页记录完整归入较新页，游标始终落在行首。
    floor = max(0, cut - max_line)
    f.seek(floor)
    boundary = f.read(cut - floor).rfind(b"\n")
    return floor + boundary + 1 if boundary >= 0 else floor

replay = want_replay = None
commands = b""
while True:
    # 用同一个缓冲区处理连续切换指令，避免 readline 预读后 select 等不到下一条。
    rlist, _, _ = select.select([sys.stdin], [], [], 0.08)
    force_scan = False
    history = None
    if rlist:
        chunk = os.read(sys.stdin.fileno(), 65536)
        if not chunk:
            break
        commands += chunk
        while b"\n" in commands:
            line, commands = commands.split(b"\n", 1)
            cmd = json.loads(line)
            if "show_tools" in cmd:
                show_tools = cmd["show_tools"]
            read_images = cmd.get("translate_images", read_images)
            read_user_images = cmd.get("translate_user", read_user_images)
            if cmd.get("options_only"):
                if not read_images:
                    replay = None
                elif "replay_from" in cmd and cmd["req_id"] == selection_id:
                    replay = (cmd["image_session"], cmd["replay_from"], active_offset, False)
                continue
            if "before" in cmd:
                if cmd["req_id"] == selection_id:
                    history = cmd
                continue
            history = None
            replay = None
            want_sid = cmd["session_id"]
            resume_hint = (cmd.get("hint_session_id") or want_sid, cmd.get("offset", 0))
            hint_guard = cmd.get("guard", "")
            want_replay = cmd.get("replay_from")
            selection_id = cmd["req_id"]
            active_path = ""
            active_offset = 0
            force_scan = True

    now = time.monotonic()
    if force_scan or not last_scan or (now - last_scan >= 0.16):
        cached_sessions = scan_sessions()
        last_scan = now

    chosen = pick_session(cached_sessions)
    sess_pub = [{k: s[k] for k in ("id", "title", "project", "mtime_ms")} for s in cached_sessions]
    sess_sig = json.dumps(sess_pub, ensure_ascii=False)

    if not chosen:
        active_path = ""
        active_offset = 0
        resume_hint = ("", 0)
        if sess_sig != last_sessions_sig or force_scan:
            last_sessions_sig = sess_sig
            emit({"sessions": sess_pub, "active": None, "reset": True, "offset": 0, "delta": "", "req_id": selection_id})
        continue

    p = pathlib.Path(chosen["path"])
    before = None
    try:
        with open_regular(p) as f:
            info = os.fstat(f.fileno())
            size = info.st_size
            current_stat = (size, info.st_mtime_ns, info.st_ctime_ns)
            reset = chosen["path"] != active_path or size < active_offset
            if not reset and active_stat != current_stat and not can_resume(f, active_offset, active_guard):
                reset = True
            start, skipping = active_offset, discard_tail
            if reset:
                hint_sid, hint_off = resume_hint
                if (chosen["id"] == hint_sid and 0 < hint_off <= size
                        and can_resume(f, hint_off, hint_guard)):
                    start = hint_off
                    reset = False
                    if read_images and want_replay is not None:
                        replay = (chosen["id"], want_replay, start, False)
                else:
                    start = before = page_start(f, size)
                # 快照可能正处于一条被跳过的大行中。
                if start:
                    f.seek(start - 1)
                skipping = bool(start and f.read(1) != b"\n")
            if reset:
                replay = None
            if replay and replay[0] == chosen["id"] and read_images:
                # 每轮最多回读一个有界块。保持正文游标不动，并允许插入会话切换指令。
                sid, cursor, end, skip = replay
                photos, next_pos, skip = read_delta(f, cursor, end, skip, False, True, True)
                replay = (sid, next_pos, end, skip) if cursor < next_pos < end else None
                emit({"req_id": selection_id, "image_session": sid, "delta": photos, "complete": not replay})
            if history and not reset and history["history_session"] == chosen["id"]:
                end = min(history["before"], size)
                prior = page_start(f, end)
                older, _, _ = read_delta(f, prior, end, False, True, True)
                emit({"req_id": selection_id, "history_session": chosen["id"],
                      "history_end": end, "before": prior, "delta": older})
            delta_text, offset, discard_tail = read_delta(f, start, size, skipping, reset, True)
            if reset or offset != active_offset or active_stat != current_stat:
                active_guard = file_guard(f, offset)
            latest = os.fstat(f.fileno())
            if (latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns) != current_stat:
                # 读取期间有写入时放弃本轮，保留原断点再次验证。
                active_guard = ""
                active_stat = None
                continue
            active_stat = current_stat
    except OSError:
        # 文件消失或权限变化时先让宿主机撤销任务，下一轮再尝试。
        if active_path or force_scan:
            emit({"sessions": sess_pub, "active": None, "reset": True, "offset": 0, "delta": "", "req_id": selection_id})
        active_path = ""
        resume_hint = ("", 0)
        continue

    resume_hint = ("", 0)
    active_path = chosen["path"]
    advanced = offset != active_offset
    active_offset = offset
    if reset or advanced or sess_sig != last_sessions_sig or force_scan:
        last_sessions_sig = sess_sig
        emit({
            "sessions": sess_pub,
            "active": {k: chosen[k] for k in ("id", "path", "title", "project", "mtime_ms")},
            "reset": reset,
            "offset": active_offset,
            "guard": active_guard,
            "before": before,
            "delta": delta_text,
            "req_id": selection_id,
        })
"""


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize_lang_label(raw: str) -> tuple[str, str]:
    val = (raw or "简体中文").strip()
    if val in ("English", "en", "英文"):
        return "English", "English"
    if val in ("繁體中文", "繁体中文", "Traditional Chinese", "zh-TW"):
        return "繁體中文", "Traditional Chinese"
    return "简体中文", "Simplified Chinese"


def strip_internal_tags(text: str) -> str:
    cleaned = re.sub(
        r"<(?:system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)[^>]*>.*?</(?:system-reminder|command-name|command-message|command-args|local-command-stdout|local-command-caveat)>",
        "",
        text,
        flags=re.S,
    )
    return cleaned.strip()


def needs_translation(text: str, target_en: str) -> bool:
    if "\n" in text:
        return any(needs_translation(line, target_en) for line in text.splitlines())
    stripped = text.strip()
    if len(stripped) < 2:
        return False
    # 剥离占位符后再判断是否需要翻译
    plain = re.sub(r"\[\[[A-Z]\d+\]\]", "", stripped)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", plain))
    latin_words = len(re.findall(r"[A-Za-z]{2,}", plain))
    if target_en == "English":
        return cjk >= 2
    if latin_words == 0:
        return False
    if cjk > 0 and latin_words < 2 and not re.search(r"[。！？]\s*[A-Z][a-z]{2,}", plain) and cjk >= latin_words * 1.4:
        return False
    return True


def is_table_sep(line: str) -> bool:
    s = line.strip()
    return bool(s) and "|" in s and bool(re.fullmatch(r"[\s|:\-]+", s)) and "-" in s


def table_cells(line: str) -> list[str]:
    # 转义竖线和行内代码中的竖线属于单元格内容。
    cells = [""]
    for token in re.findall(r"\\.|\x60[^\x60]*\x60|[^\x60\\|]+|.", line.strip()):
        if token == "|":
            cells.append("")
        else:
            cells[-1] += token
    return cells[int(cells[0] == ""):len(cells) - int(cells[-1] == "")]


def split_markdown_blocks(text: str) -> list[tuple[str, str]]:
    """
    将任意 Markdown 拆分为结构化块，确保代码块、表格、有序/无序列表、引用块与普通段落 1:1 保序保形：
    - ('code', raw): 围栏代码块
    - ('table', raw): Markdown 表格
    - ('line_struct', raw): 需要逐行精确保留结构前缀的行（标题、有序列表、无序/任务列表、引用、分割线、纯加粗小标题）
    - ('paragraph', raw): 普通连续自然段
    """
    lines = text.replace("\r\n", "\n").split("\n")
    blocks: list[tuple[str, str]] = []
    para_buf: list[str] = []

    def flush_para() -> None:
        if para_buf:
            blocks.append(("paragraph", "\n".join(para_buf)))
            para_buf.clear()

    line_struct_re = re.compile(
        r"^(\s*)(#{1,6}\s+|>\s?|[-*+•]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+|(?:-{3,}|\*{3,}|_{3,})\s*$)"
    )

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.lstrip()

        # 1. 围栏代码块
        container = re.sub(r"^(?:>\s*|(?:[-+*]|\d+[.)])\s+)+", "", stripped)
        fence_m = re.match(r"^(`{3,}|~{3,})", container)
        if fence_m:
            flush_para()
            fch = fence_m.group(1)[0]
            flen = len(fence_m.group(1))
            code_lines = [line]
            i += 1
            while i < n:
                code_lines.append(lines[i])
                if re.match(rf"^{re.escape(fch)}{{{flen},}}\s*$", re.sub(r"^(?:>\s*)+", "", lines[i].lstrip())):
                    i += 1
                    break
                i += 1
            blocks.append(("code", "\n".join(code_lines)))
            continue

        if line.startswith(("    ", "\t")) and stripped:
            flush_para()
            blocks.append(("code", line))
            i += 1
            continue

        # 2. Markdown 表格
        if "|" in line and i + 1 < n and is_table_sep(lines[i + 1]):
            flush_para()
            tbl = [line, lines[i + 1]]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i] and not lines[i].startswith(("    ", "\t")) and not re.match(r"^\s*(?:\x60{3,}|~{3,})", lines[i]):
                tbl.append(lines[i])
                i += 1
            blocks.append(("table", "\n".join(tbl)))
            continue

        # 3. 空行
        if not line.strip():
            flush_para()
            blocks.append(("blank", ""))
            i += 1
            continue

        # 4. 结构化行（标题、列表项含多行续行、引用、分割线）
        if line_struct_re.match(line):
            flush_para()
            # 续行单独解析，避免把后续代码围栏并入列表文本。
            blocks.append(("line_struct", line))
            i += 1
            continue

        # 5. 独立整行加粗小标题（如 **What I'd do first**）
        if re.fullmatch(r"\s*\*\*[^*\n]+\*\*\s*", line):
            flush_para()
            blocks.append(("line_struct", line))
            i += 1
            continue

        if para_buf and needs_translation(line, "Simplified Chinese") != needs_translation(para_buf[-1], "Simplified Chinese"):
            flush_para()
        para_buf.append(line)
        i += 1

    flush_para()
    return blocks


def protect_inline_tokens(text: str) -> tuple[str, list[str]]:
    """
    保护行内代码、Markdown 链接（含相对路径与 URL）以及常见绝对路径，确保 1:1 精准回填。
    对于 `[label](target)`：
    - 若 label 像代码标识符/文件名（无空格或含 `.`/`/`/`_`，如 `CallbackSender`），整体保护；
    - 否则保留 label 让模型翻译，仅保护 `(target)` 目标路径。
    """
    saved: list[str] = []

    def put(val: str) -> str:
        idx = len(saved)
        saved.append(val)
        return f"[[C{idx}]]"

    # 原文若含占位符形状的内容，和行内代码一起一次性转义，回填不递归。
    out = re.sub(r"(\x60+)[^\n]*?\1|\[\[\s*[Cc]\s*\d+\s*\]\]", lambda m: put(m.group(0)), text)

    # 2. Markdown 链接 [label](target)（支持 URL 和任意相对路径如 docs/foo.md、src/Main.java）
    def repl_link(m: re.Match[str]) -> str:
        label, target = m.group(1), m.group(2)
        is_ident = bool(re.fullmatch(r"[A-Za-z0-9_./:-]+", label.strip()))
        if is_ident and "[[" not in label:
            return put(m.group(0))
        return f"[{label}]({put(target)})"

    out = re.sub(r"\[([^\]\n]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)", repl_link, out)

    # 3. 裸 URL 与绝对路径
    out = re.sub(
        r"https?://[^\s)>\]\"']+|(?:~/|/(?:home|usr|etc|var|opt|tmp)/)[^\s,;:)>\]\"']+",
        lambda m: put(m.group(0)),
        out,
    )
    return out, saved


INLINE_MARKER_RE = re.compile(r"\[\[\s*[Cc]\s*(\d+)\s*\]\]")
# 小模型常见占位符变形：全角括号（【【C0】】/［［C0］］）、混用双括号或双括号间插入空格
_LOOSE_DOUBLE_MARKER_RE = re.compile(r"[\[【［]\s*[\[【［]\s*[Cc]\s*(\d+)\s*[\]】］]\s*[\]】］]")
_SINGLE_MARKER_RE = re.compile(r"(?<![\[【［])[\[【［]\s*[Cc]\s*(\d+)\s*[\]】］](?![\]】］])")
_PROTECTED_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((\[\[\s*[Cc]\s*\d+\s*\]\])\)")
_SENTENCE_SPLIT_RE = re.compile(r"((?<=[.!?;。！？；])\s+)")


def normalize_inline_markers(text: str, expected_ids: list[str] | None = None, source_part: str = "") -> str:
    """归一化小模型产生的占位符标点/空格变形；仅在确实缺失且无原文冲突时兼容单层括号。"""
    out = _LOOSE_DOUBLE_MARKER_RE.sub(lambda m: f"[[C{m.group(1)}]]", text)
    if expected_ids:
        missing: dict[str, int] = {}
        for mid in expected_ids:
            missing[mid] = missing.get(mid, 0) + 1
        for mid in INLINE_MARKER_RE.findall(out):
            if mid in missing:
                missing[mid] -= 1
        source_singles = set(_SINGLE_MARKER_RE.findall(source_part)) if source_part else set()

        def fix_single(m: re.Match[str]) -> str:
            mid = m.group(1)
            if missing.get(mid, 0) > 0 and mid not in source_singles:
                missing[mid] -= 1
                return f"[[C{mid}]]"
            return m.group(0)

        if any(v > 0 for v in missing.values()):
            out = _SINGLE_MARKER_RE.sub(fix_single, out)
    return out


def restore_inline_tokens(text: str, saved: list[str]) -> str:
    def restore(match):
        key = match.group(1)
        if len(key) <= 8 and int(key) < len(saved):
            return saved[int(key)]
        return match.group(0)

    out = INLINE_MARKER_RE.sub(restore, normalize_inline_markers(text))
    # 清理小模型偶尔在 Markdown 链接括号两侧多加的空格 `[ 文字 ]( 路径 )` -> `[文字](路径)`
    out = re.sub(r"\[\s+([^\]\n]+?)\s+\]\(", r"[\1](", out)
    out = re.sub(r"\]\(\s+([^)\s]+)\s+\)", r"](\1)", out)
    return out


def extract_image_text(image_bytes: bytes) -> str:
    binary = shutil.which("tesseract")
    if not binary:
        return ""
    try:
        proc = subprocess.run(
            [binary, "stdin", "stdout", "-l", "eng", "--psm", "6"],
            input=image_bytes, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, env=child_environment(),
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("本机 OCR 不可用或已超时") from exc
    raise RuntimeError("图片识别失败，请检查图片和英文语言包")


def child_environment() -> dict[str, str]:
    # 桥接进程和 OCR 都不需要翻译服务凭据。
    return {k: v for k, v in os.environ.items() if not k.startswith("LIVE_TRANS_")}


def is_auto_user_row(row: dict[str, Any], text: str = "") -> bool:
    """识别 Claude 内部自动注入的非人类 user 提示词（如上下文压缩续接、技能注入、后台任务通知）。"""
    if row.get("isMeta") or row.get("isCompactSummary") or row.get("isVisibleInTranscriptOnly"):
        return True
    origin = row.get("origin")
    if isinstance(origin, dict):
        okind = str(origin.get("kind") or "").strip().lower()
        if okind and okind != "human":
            return True
    turn_origin = str(row.get("turnOrigin") or "").strip().lower()
    if turn_origin and turn_origin != "human":
        return True
    clean = text.lstrip()
    if clean.startswith("This session is being continued from a previous conversation"):
        return True
    return False


def is_narration_thinking(row: dict[str, Any], block: dict[str, Any]) -> bool:
    """识别 Claude Desktop 面向用户直接展示的阶段进展播报（thinkingDisplay='updates' / narration）。"""
    if str(row.get("thinkingDisplay") or "").strip().lower() == "updates":
        return True
    sig = str(block.get("signature") or "").strip()
    if sig:
        try:
            head = base64.b64decode(sig[:128] + "===")
            if b"narration" in head:
                return True
        except Exception:
            pass
    return False


def normalize_plan_status(raw: Any) -> str:
    st = str(raw or "").strip().lower()
    if st in ("in_progress", "active", "running", "current"):
        return "in_progress"
    if st in ("completed", "done", "finished"):
        return "completed"
    if st in ("skipped", "cancelled", "canceled"):
        return "skipped"
    if st in ("failed", "error"):
        return "failed"
    return "pending"


def apply_plan_delta(items: list[dict[str, Any]], delta: dict[str, Any]) -> bool:
    """将 update_plan 的增量推进参数（advance / done / start，1-based）应用到任务列表。"""
    if not items:
        return False
    changed = False

    def to_indices(val: Any) -> list[int]:
        if isinstance(val, int) and not isinstance(val, bool):
            return [val]
        if isinstance(val, list):
            return [x for x in val if isinstance(x, int) and not isinstance(x, bool)]
        return []

    done_idxs = to_indices(delta.get("done"))
    start_idxs = to_indices(delta.get("start"))
    advance = bool(delta.get("advance"))

    if done_idxs:
        for idx1 in done_idxs:
            pos = idx1 - 1
            if 0 <= pos < len(items) and items[pos]["status"] != "completed":
                items[pos]["status"] = "completed"
                changed = True

    if start_idxs:
        for pos, it in enumerate(items):
            if it["status"] == "in_progress" and (pos + 1) not in start_idxs and (pos + 1) not in done_idxs:
                it["status"] = "completed"
                changed = True
        for idx1 in start_idxs:
            pos = idx1 - 1
            if 0 <= pos < len(items) and items[pos]["status"] != "in_progress":
                items[pos]["status"] = "in_progress"
                changed = True

    if advance:
        last_active = -1
        for pos, it in enumerate(items):
            if it["status"] == "in_progress":
                it["status"] = "completed"
                last_active = pos
                changed = True
        search_from = last_active + 1 if last_active >= 0 else 0
        for pos in range(search_from, len(items)):
            if items[pos]["status"] == "pending":
                items[pos]["status"] = "in_progress"
                changed = True
                break

    return changed


QUESTION_TOOLS = frozenset(("askuserquestion", "ask_question", "mcp__ccd_turn__ask_question"))


def format_tool_use(name: str, inp: Any) -> tuple[str, str, str, bool, dict[str, Any] | None]:
    """
    将 tool_use 转成渲染数据结构：
    返回 (kind, title, markdown_body, should_translate, structured_payload)
    """
    if not isinstance(inp, dict):
        return "tool", f"调用工具 · {name}", f"```\n{str(inp)[:600]}\n```", False, None

    lname = name.lower()

    # 1. Claude Desktop 专用回合收尾与 A/B/C 交互选项卡片 (mcp__ccd_turn__wrap_up)
    if lname in ("wrap_up", "mcp__ccd_turn__wrap_up"):
        recap = str(inp.get("recap") or "").strip()
        ask = str(inp.get("ask") or "").strip()
        raw_actions = inp.get("actions") or []
        actions = []
        for idx, act in enumerate(raw_actions[:26] if isinstance(raw_actions, list) else []):
            if not isinstance(act, dict):
                continue
            letter = chr(ord("A") + idx)
            label = str(act.get("label") or act.get("title") or act.get("name") or "").strip()
            desc = str(
                act.get("description") or act.get("line") or act.get("detail") or act.get("subtitle") or ""
            ).strip()
            recommended = bool(act.get("recommended") or act.get("isRecommended") or act.get("default"))
            actions.append({"letter": letter, "label": label, "desc": desc, "recommended": recommended})
        structured = {"recap": recap, "ask": ask, "actions": actions}
        source_preview = "\n".join(filter(None, [recap, ask] + [f"{a['letter']}. {a['label']} — {a['desc']}" for a in actions]))
        return "wrap_up", "下一步选择", source_preview, True, structured

    # 2. 提问卡片 (AskUserQuestion)
    if lname in QUESTION_TOOLS:
        qs = inp.get("questions") or []
        if not isinstance(qs, list) or not qs:
            return "tool", "提问与选项", "", False, None
        md_lines = []
        for idx, q in enumerate(qs, 1):
            if not isinstance(q, dict) or not isinstance(q.get("question"), str):
                continue
            md_lines.append(f"**{idx}. {q.get('question') or ''}**")
            for opt in q["options"] if isinstance(q.get("options"), list) else []:
                if isinstance(opt, dict):
                    lbl = opt.get("label") or opt.get("text") or ""
                    desc = opt.get("description") or ""
                    md_lines.append(f"- **{lbl}**" + (f"：{desc}" if desc else ""))
                else:
                    md_lines.append(f"- {opt}")
        body = "\n".join(md_lines)
        return "tool", "提问与选项", body, bool(body), {"questions_only": True}

    # 3. 任务队列卡片 (mcp__ccd_turn__update_plan / TodoWrite / update_steps)
    if lname in ("update_plan", "mcp__ccd_turn__update_plan", "todowrite", "update_steps"):
        raw_items = inp.get("items") or inp.get("todos") or inp.get("steps")
        intro = str(inp.get("intro") or "").strip()
        if isinstance(raw_items, list) and raw_items:
            plan_items = []
            for t in raw_items:
                if not isinstance(t, dict):
                    continue
                content = str(t.get("content") or t.get("title") or t.get("label") or "").strip()
                if not content:
                    continue
                plan_items.append({"content": content, "status": normalize_plan_status(t.get("status"))})
            structured_plan = {
                "mode": "replace",
                "intro": intro,
                "items": plan_items,
            }
            preview_lines = ([intro] if intro else []) + [
                f"- [{'x' if it['status'] == 'completed' else ' '}] {it['content']}" for it in plan_items
            ]
            return "plan", "任务进度", "\n".join(preview_lines) or "更新任务列表", True, structured_plan
        if any(k in inp for k in ("advance", "done", "start")):
            delta_payload = {
                "mode": "delta",
                "advance": bool(inp.get("advance")),
                "done": inp.get("done"),
                "start": inp.get("start"),
            }
            return "plan", "任务进度", "", False, delta_payload
        return "tool", "任务进度更新", intro or "更新任务列表", bool(intro), None

    # 4. 计划方案
    if lname == "exitplanmode" or isinstance(inp.get("plan"), str):
        plan_text = str(inp.get("plan") or inp.get("content") or "").strip()
        if plan_text:
            return "tool", "执行计划方案", plan_text[:5000], False, None

    # 5. Subagent 子代理与后台任务卡片 (Agent / Task / command_job / background run_command)
    if lname.split("__")[-1] in ("agent", "task"):
        agent_type = str(inp.get("subagent_type") or inp.get("role") or inp.get("type") or "subagent").strip()
        desc = str(inp.get("description") or inp.get("summary") or "").strip()
        # 子代理指令不属于用户授权的摘要，即使缺少描述也不截取 prompt。
        summary = desc or "执行子代理任务"
        structured_sub = {
            "kind_label": "子代理",
            "badge": agent_type,
            "desc": summary,
            "done": False,
        }
        return "subagent", f"子代理 · {agent_type}", summary, bool(desc), structured_sub

    if lname.split("__")[-1] == "command_job" or (lname.split("__")[-1] == "run_command" and bool(inp.get("background"))):
        job_id = str(inp.get("job") or "").strip()
        cmd_preview = str(inp.get("command") or "").strip().partition("\n")[0][:100] if inp.get("command") else ""
        desc = str(inp.get("description") or cmd_preview or (f"等待后台任务 {job_id}" if job_id else "运行后台命令")).strip()
        structured_bg = {
            "kind_label": "后台任务",
            "badge": job_id or "background",
            "desc": desc,
            "done": False,
        }
        return "subagent", f"后台任务 · {job_id or 'bg'}", desc, bool(inp.get("description")), structured_bg

    # 6. 普通开发工具
    short_name = name.split("__")[-1]
    cmd = inp.get("command") or inp.get("CommandLine") or inp.get("cmd")
    desc = inp.get("description") or inp.get("summary") or ""
    path = inp.get("file_path") or inp.get("path") or inp.get("Path") or inp.get("pattern") or inp.get("query")
    lines = []
    if isinstance(desc, str) and desc:
        lines.append(desc)
    if path:
        lines.append(f"目标：`{path}`")
    if cmd:
        lines.append(f"```bash\n{str(cmd)[:600]}\n```")
    if not lines:
        preview = json.dumps(inp, ensure_ascii=False, indent=2)
        lines.append(f"```json\n{preview[:700]}\n```")
    title = f"工具 · {short_name}"
    if path and len(str(path)) <= 48:
        title = f"{short_name} · {path}"
    elif desc and len(str(desc)) <= 42:
        title = f"{short_name} · {desc}"
    # 仅此字段用于普通工具的翻译。命令、路径和输入预览只用于本机展示。
    description = desc if isinstance(desc, str) and desc.strip() else ""
    details = {"description": description} if description else None
    return "tool", title, "\n\n".join(lines), bool(description), details


def cloud_endpoint(base: str, engine: str) -> urllib.parse.SplitResult:
    if not base:
        raise RuntimeError("请在插件设置中填写当前协议的接口地址")
    if not base.isascii() or re.search(r"[\x00-\x20\x7f\\?#]", base):
        raise RuntimeError("接口地址含非法字符")
    try:
        url = urllib.parse.urlsplit(base)
        host = url.hostname or ""
        port = url.port
    except ValueError:
        raise RuntimeError("接口地址格式错误") from None
    if (not host or url.username is not None or port == 0 or url.netloc.endswith(":")
            or "%" in url.netloc or (url.netloc.startswith("[") and
            not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", url.netloc))):
        raise RuntimeError("接口地址必须包含有效主机且不能嵌入凭据")
    if url.scheme != "https" and not (url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        raise RuntimeError("远端接口必须使用 HTTPS，仅回环地址可使用 HTTP")
    host = host.rstrip(".")
    path = url.path.rstrip("/")
    if host in ("api.minimax.cn", "api.minimax.io", "api.minimaxi.com"):
        if (engine == "anthropic") != (path.split("/")[1:2] == ["anthropic"]):
            raise RuntimeError("MiniMax 的 Anthropic 接口请使用 /anthropic，OpenAI 兼容接口请使用 /v1")
    if engine == "anthropic":
        if host in ("api.openai.com", "api.deepseek.com") or path.endswith("/chat/completions"):
            raise RuntimeError("接口地址与 Anthropic 协议不匹配")
        if not path.endswith("/messages"):
            path += "/messages" if path.endswith("/v1") else "/v1/messages"
    else:
        if host == "api.anthropic.com" or path.endswith("/messages"):
            raise RuntimeError("接口地址与 OpenAI 兼容协议不匹配")
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
    return url._replace(path=path)


SAMPLE = "The build completed successfully."
LOCAL_PRESETS = (
    ("Ollama", 11434), ("LM Studio", 1234), ("llama.cpp", 8080), ("Hy-MT2", LOCAL_PORT),
)


def local_endpoint(base: str) -> urllib.parse.SplitResult:
    # 仅允许本机固定 API 路径，避免把模型检测变成任意地址请求。
    if not isinstance(base, str) or not re.fullmatch(
        r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/v1/?", base
    ):
        raise RuntimeError("请填写本机回环地址、端口和 /v1，例如 http://127.0.0.1:11434/v1")
    url = urllib.parse.urlsplit(base.rstrip("/"))
    try:
        if url.port:
            return url
    except ValueError:
        pass
    raise RuntimeError("本地服务端口无效")


def valid_model(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable() and value == value.strip()


def list_local_models(base: str) -> list[str]:
    url = local_endpoint(base)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = connection(url.hostname, url.port, timeout=1.5)
    timer = None
    try:
        conn.connect()
        # 读超时只限制相邻字节的间隔，另设整次查询的截止时间。
        sock = conn.sock

        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(1.5, expire)
        timer.daemon = True
        timer.start()
        conn.request("GET", "/v1/models")
        res = conn.getresponse()
        if res.status != 200:
            raise RuntimeError(f"模型列表返回 HTTP {res.status}，可手动填写模型名")
        data = res.read(262145)
        if len(data) > 262144:
            raise RuntimeError("模型列表过大，请手动填写模型名")
        items = json.loads(data).get("data")
        if not isinstance(items, list):
            raise ValueError
        return list(dict.fromkeys(x["id"] for x in items if isinstance(x, dict) and valid_model(x.get("id"))))[:128]
    except (OSError, http.client.HTTPException, ValueError, AttributeError, RecursionError) as exc:
        raise RuntimeError("无法读取本地模型列表，请确认服务已启动，或手动填写模型名") from exc
    finally:
        if timer:
            timer.cancel()
        conn.close()


def provider(engine):
    prefix = f"LIVE_TRANS_{engine.upper()}_"
    return (os.environ.get(prefix + "BASE", ""), os.environ.get(prefix + "MODEL", "").strip(),
            os.environ.get(prefix + "KEY", "").strip())


def profile(args):
    engine = args.get("engine")
    if engine == "local":
        if set(args) - {"engine", "base", "model"}:
            raise RuntimeError("本地服务参数无效")
        base = args.get("base", f"http://{LOCAL_HOST}:{LOCAL_PORT}/v1")
        model = args.get("model", LOCAL_MODEL)
        if not valid_model(model):
            raise RuntimeError("请输入当前服务的模型名称")
        return engine, local_endpoint(base).geturl(), model, ""
    # 浮窗只能选择整套已保存的云端配置，不能覆盖已有密钥对应的主机。
    if engine not in ("openai", "anthropic") or set(args) != {"engine"}:
        raise RuntimeError("请在原生插件设置中配置云端服务")
    base, model, key = provider(engine)
    cloud_endpoint(base, engine)
    if not key or not valid_model(model):
        raise RuntimeError("请在原生插件设置中填写所选协议的模型名称与密钥")
    return engine, base, model, key


def ocr_ready():
    binary = shutil.which("tesseract")
    if binary:
        try:
            proc = subprocess.run([binary, "--list-langs"], capture_output=True, timeout=3, env=child_environment())
            return proc.returncode == 0 and b"eng" in proc.stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return False


def test_service(args, cancel=None):
    # 试译使用独立对象，不启动监听，不读取历史，不改变真实会话的授权和缓存。
    engine, base, model, key = profile(args)
    probe = TranslatorState()
    if cancel is not None:
        probe.stop_event = cancel
        probe.is_probe = True
    probe.engine, probe.api_base, probe.api_model, probe.api_key = engine, base, model, key
    first = None
    start = time.monotonic()

    def delta(value):
        nonlocal first
        if value.strip() and first is None:
            first = time.monotonic()

    sample = "构建已成功完成。" if probe.target_en == "English" else SAMPLE
    translation = probe._translate_one_segment(sample, delta)
    end = time.monotonic()
    return dict(source=sample, translation=translation[:512], model=model,
                first_ms=round(((first or end) - start) * 1000), total_ms=round((end - start) * 1000))


def detect_local(cancel=None):
    found = []
    for name, port in LOCAL_PRESETS:
        if cancel and cancel.is_set():
            break
        base = f"http://127.0.0.1:{port}/v1"
        try:
            models = list_local_models(base)
        except RuntimeError:
            continue
        found.append(dict(name=name, base=base, models=models))
    return found


class TranslatorState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.native_engine = (os.environ.get("LIVE_TRANS_ENGINE") or "setup").strip().lower()
        self.setup_required = self.native_engine not in ("local", "openai", "anthropic")
        self.instance = os.urandom(16).hex()
        self.cloud_scope = os.urandom(16).hex()
        self.manual_pause = False
        self.wait_for_ui = False
        self.engine = "local" if self.setup_required else self.native_engine
        self.local_base = f"http://{LOCAL_HOST}:{LOCAL_PORT}/v1"
        self.local_model = LOCAL_MODEL
        self.probe_result = {}
        self.probe_ticket = ""
        self.probe_deadline = 0.0
        self.probe_lock = threading.Lock()
        self.probe_slots = threading.BoundedSemaphore(2)
        self.probe_cancel = threading.Event()
        # 不继承旧版跨协议共用的地址和密钥，防止升级时误发。
        self.api_base, self.api_model, self.api_key = (
            (self.local_base, self.local_model, "") if self.engine == "local" else provider(self.engine)
        )
        self.target_label, self.target_en = normalize_lang_label(os.environ.get("LIVE_TRANS_TARGET_LANG") or "简体中文")
        self.translate_user = env_bool("LIVE_TRANS_TRANSLATE_USER", False)
        self.show_thinking = env_bool("LIVE_TRANS_TRANSLATE_THINKING", True)
        self.show_tools = env_bool("LIVE_TRANS_SHOW_TOOLS", False)
        self.translate_images = env_bool("LIVE_TRANS_TRANSLATE_IMAGES", False)
        self.paused = False

        self.cloud_until = 0.0
        self.cloud_guarded = False
        self.cloud_session = ""
        self.guard = ""
        self.unmatched_plan = []
        self.show_summary = env_bool("LIVE_TRANS_SUMMARY", True)
        self.last_window = None
        self.selected_session_id = ""
        self.sessions: list[dict[str, Any]] = []
        self.active_session: dict[str, Any] | None = None
        self.active_offset = 0
        self.replaying_images = False
        self.row_order = (0, 0)
        self.delayed_results = collections.OrderedDict()
        self.current_members = None
        self.row_members = {}
        self._image_replay = False
        self.messages: list[dict[str, Any]] = []
        self.msg_index: dict[str, int] = {}
        self.active_plan_id = ""
        self.session_cache: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self.loading = True
        self.history_before = 0
        self.history_loading = False
        self.revision = time.monotonic_ns() // 1000
        self.last_req_id = 0
        self.acked_req_id = 0
        self.cache: collections.OrderedDict[str, str] = collections.OrderedDict()
        self.last_error = ""
        self.engine_ready = False
        self.generation = 0

        self.command_lock = threading.Lock()
        self.worker = threading.local()
        self.live_sockets: dict[object, socket.socket] = {}
        self.watcher_proc: subprocess.Popen[str] | None = None
        self.wake_translate = threading.Event()
        self.is_probe = False
        self.stop_event = threading.Event()

        self.watch_thread = threading.Thread(target=self._watch_loop, daemon=True)

        # -1 只做 OCR，0 负责本地单槽推理，云端由 0、1、2 并发处理。
        self.workers = [threading.Thread(target=self._translate_loop, args=(i,), daemon=True) for i in (-1, 0, 1, 2)]

    def service_info(self):
        providers = {}
        for engine in ("openai", "anthropic"):
            base, model, key = provider(engine)
            error = ""
            try:
                cloud_endpoint(base, engine)
            except RuntimeError as exc:
                base, error = "", str(exc)
            # 不返回密钥，也不回显可能含凭据的非法 URL。
            providers[engine] = dict(base=base if not key or key not in base else "",
                                     model=model if not key or key not in model else "",
                                     has_key=bool(key), error=error)
        return dict(instance=self.instance, providers=providers, engine=self.engine, native=self.native_engine,
                    setup_required=self.setup_required, local_base=self.local_base, local_model=self.local_model,
                    presets=[dict(name=n, base=f"http://127.0.0.1:{p}/v1") for n, p in LOCAL_PRESETS],
                    ocr_ready=ocr_ready(), translate_images=self.translate_images, translate_user=self.translate_user)

    def switch_service(self, args):
        images = args.get("images")
        if images is not None and images not in ("true", "false"):
            raise RuntimeError("图片识别选项无效")
        # 先完整验证，再在同一把锁内切换服务和识别范围，防止旧服务处理新启用的图片。
        service = profile({k: v for k, v in args.items() if k not in ("images", "anchor")})
        options = {} if images is None else {"translate_images": images == "true"}
        options["anchor"] = args.get("anchor", "")
        return self.set_options(options, window=True, service=service)

    def _switch_service_locked(self, service):
        engine, base, model, key = service
        changed = self.setup_required or (engine, base, model) != (self.engine, self.api_base, self.api_model)
        if not changed:
            return False
        self.engine, self.api_base, self.api_model, self.api_key = engine, base, model, key
        if engine == "local":
            self.local_base, self.local_model = base, model
        self.setup_required = False
        self.cloud_guarded = engine != "local"
        self.paused = self.manual_pause or self.cloud_guarded
        self.cloud_scope = os.urandom(16).hex()
        self.cloud_session, self.cloud_until = "", 0
        self.engine_ready, self.last_error, self.last_window = False, "", None
        self._reset_translations_locked()
        return True

    def service_request(self, args):
        action = args.get("action")
        params = {k: v for k, v in args.items() if k != "action"}
        if action == "info" and not params:
            return self.service_info()
        if action == "ready":
            # 普通轮询不能解锁新进程。浮窗完成服务和会话恢复后显式确认当前实例。
            if params != {"instance": self.instance}:
                raise RuntimeError("翻译服务已重启，请重新恢复设置")
            with self.lock:
                self.wait_for_ui = False
                self.revision += 1
            self.wake_translate.set()
            return {"instance": self.instance}
        if action == "apply":
            return self.switch_service(params)
        with self.probe_lock:
            if self.probe_result.get("pending") and time.monotonic() >= self.probe_deadline:
                self.probe_cancel.set()
                self.probe_result = {"error": "检测超时，请重试"}
            if action == "cancel" and set(params) == {"ticket"}:
                if self.probe_ticket == params["ticket"]:
                    self.probe_cancel.set()
                    self.probe_result = {"error": "已取消检测"}
                return {}
        if action == "result" and set(params) == {"ticket"}:
            if not self.probe_ticket or params["ticket"] != self.probe_ticket:
                raise RuntimeError("本次检测已结束，请重试")
            return self.probe_result
        if action not in ("test", "discover", "models"):
            raise RuntimeError("不支持的服务操作")
        if self.probe_result.get("pending"):
            raise RuntimeError("已有检测正在进行，请稍后再试")
        if action == "test":
            profile(params)
        elif action == "models":
            if set(params) != {"base"}:
                raise RuntimeError("模型列表参数无效")
            local_endpoint(params["base"])
        elif params:
            raise RuntimeError("自动检测仅允许预设端口")

        # 独立执行检测，避免长请求阻塞 MCP 轮询、暂停与切换。
        def run():
            try:
                if action == "test":
                    result = test_service(params, cancel)
                elif action == "discover":
                    result = {"services": detect_local(cancel)}
                else:
                    result = {"models": list_local_models(params["base"])}
            except RuntimeError as exc:
                result = {"error": self._redact(str(exc))[:160]}
            except Exception:
                result = {"error": "检测失败，请检查服务配置"}
            finally:
                self.probe_slots.release()
            with self.probe_lock:
                if self.probe_ticket == ticket and self.probe_result.get("pending"):
                    self.probe_result = result if time.monotonic() < self.probe_deadline else {"error": "检测超时，请重试"}

        with self.probe_lock:
            if not self.probe_slots.acquire(blocking=False):
                raise RuntimeError("上次检测正在退出，请稍后重试")
            cancel = self.probe_cancel = threading.Event()
            ticket = self.probe_ticket = str(time.monotonic_ns())
            self.probe_result = {"pending": True}
            self.probe_deadline = time.monotonic() + (50 if action == "test" else 14)
        threading.Thread(target=run, daemon=True).start()
        return {"ticket": ticket}

    def start(self) -> None:
        # 云端服务启动、重连、切换后均需浮窗确认，不能由 MCP 初始化代为授权。
        if self.engine != "local":
            self.paused = self.cloud_guarded = True
        self.watch_thread.start()
        for w in self.workers:
            w.start()

    def _cache_key(self, text: str) -> str:
        raw = f"{self.engine}|{self.api_base}|{self.api_model}|{self.target_en}|{text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _cache_get(self, key: str) -> str | None:
        with self.lock:
            val = self.cache.get(key)
            if val is not None:
                self.cache.move_to_end(key)
            return val

    def _cache_put(self, key: str, val: str) -> None:
        with self.lock:
            if not self._job_current_locked():
                return
            self.cache[key] = val
            self.cache.move_to_end(key)
            while len(self.cache) > MAX_CACHE:
                self.cache.popitem(last=False)

    def _send_watcher_cmd(self, payload: dict[str, Any]) -> None:
        with self.command_lock:
            proc = self.watcher_proc
            if proc and proc.poll() is None and proc.stdin:
                with self.lock:
                    if payload["req_id"] != self.last_req_id:
                        return
                try:
                    proc.stdin.write(json.dumps(payload) + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    proc.terminate()

    def _watch_loop(self) -> None:
        while not self.stop_event.is_set():
            proc = None
            try:
                proc = subprocess.Popen(
                    [BRIDGE_BIN, "run", "python3", "-u", "-IB", "-c", REMOTE_WATCHER_SCRIPT],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    cwd="/tmp",
                    env=child_environment(),
                )
                self.watcher_proc = proc
                if self.stop_event.is_set():
                    break
                with self.lock:
                    cmd = {"session_id": self.selected_session_id, "req_id": self.last_req_id,
                           "show_tools": self.show_tools, "translate_images": self.translate_images,
                           "translate_user": self.translate_user}
                self._send_watcher_cmd(cmd)

                assert proc.stdout is not None
                for raw in proc.stdout:
                    if self.stop_event.is_set():
                        break
                    line = raw.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        self._ingest_poll_data(data)
            except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
                pass  # finally 统一撤销任务并提示重连
            finally:
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.kill()
                        proc.wait()
                if proc:
                    for pipe in (proc.stdin, proc.stdout):
                        if pipe:
                            pipe.close()
                self.watcher_proc = None
                with self.lock:
                    if not self.stop_event.is_set():
                        self.last_error = "正在重连实时会话通道…"
                    self.history_loading = False
                    self.revision += 1
                    self.acked_req_id = -1
                    self._interrupt_jobs_locked()
            if not self.stop_event.is_set():
                self.stop_event.wait(1.8)

    def _save_current_session_locked(self) -> None:
        if not self.active_session or not self.active_session.get("id"):
            return
        sid = str(self.active_session["id"])
        self.session_cache[sid] = {
            "active_session": dict(self.active_session),
            "active_offset": self.active_offset,
            "guard": self.guard,
            "replaying_images": self.replaying_images,
            "unmatched_plan": list(self.unmatched_plan),
            "before": self.history_before,
            "delayed_results": self.delayed_results.copy(),
            "row_members": dict(self.row_members),
            "messages": list(self.messages),
            "msg_index": dict(self.msg_index),
            "active_plan_id": self.active_plan_id,
        }
        self.session_cache.move_to_end(sid)
        while len(self.session_cache) > 8:
            self.session_cache.popitem(last=False)

    def _restore_session_locked(self, sid: str) -> int:
        snap = self.session_cache.get(sid)
        if not snap:
            return 0
        self.session_cache.move_to_end(sid)
        self.active_session = dict(snap["active_session"])
        self.active_offset = int(snap["active_offset"] or 0)
        self.guard = snap["guard"]
        self.replaying_images = snap["replaying_images"]
        self.unmatched_plan = list(snap["unmatched_plan"])
        self.history_before = snap["before"]
        self.delayed_results = snap["delayed_results"].copy()
        self.row_members = dict(snap["row_members"])
        self.messages = list(snap["messages"])
        for item in self.messages:
            if item["status"] == "streaming":
                item["status"] = "pending"
        self._refresh_visibility_locked()
        self.msg_index = dict(snap["msg_index"])
        self.active_plan_id = str(snap["active_plan_id"] or "")
        self.loading = False
        self.generation += 1
        return self.active_offset

    def _snapshot_valid(self, snap, active, offset, same_session):
        if snap["active_session"].get("path") != active.get("path") or snap["active_offset"] > offset:
            return False
        if not self.guard:
            return not snap["guard"]
        # 同一会话被监听器重置时，原来的断点已无法验证。
        if same_session or snap["guard"].split(":")[:2] != self.guard.split(":")[:2]:
            return False
        return snap["guard"] == self.guard

    def _ingest_poll_data(self, data: dict[str, Any]) -> None:
        sessions = data.get("sessions") or []
        active = data.get("active")
        reset = bool(data.get("reset"))
        delta = data.get("delta") or ""
        offset = int(data.get("offset") or 0)
        req_id = int(data.get("req_id") or 0)

        new_work = False

        with self.lock:
            if req_id != self.last_req_id:
                return
            if "image_session" in data:
                if self.translate_images and data["image_session"] == (self.active_session or {}).get("id"):
                    self._image_replay = True
                    try:
                        self._append_delta_locked(delta)
                    finally:
                        self._image_replay = False
                    self.messages.sort(key=lambda m: m["_order"])
                    self.msg_index = {m["id"]: i for i, m in enumerate(self.messages)}
                    self.replaying_images = not data.get("complete", True)
                    self.revision += 1
                    self.wake_translate.set()
                return
            if "history_end" in data:
                if (data.get("history_session") == (self.active_session or {}).get("id")
                        and data["history_end"] == self.history_before and self.history_loading):
                    self._prepend_history_locked(delta)
                    self.history_before = data["before"]
                    self.history_loading = False
                    self._save_current_session_locked()
                    self.revision += 1
                    self.wake_translate.set()
                return
            self.revision += 1
            if self.selected_session_id and (active or {}).get("id") != self.selected_session_id:
                # 指定会话失效时，即使监听器误回了其它内容，也绝不入队。
                active = None
            if not active:
                delta, offset, reset = "", 0, True
            self.last_error = ""
            self.loading = False

            if not active and self.selected_session_id:
                self.last_error = "所选会话已不可用，已停止翻译。请重新选择会话或切回自动跟随。"
            self.sessions = sessions
            available = {s["id"] for s in sessions}
            for sid in list(self.session_cache):
                if sid not in available:
                    self.session_cache.pop(sid)

            prev_sid = str((self.active_session or {}).get("id") or "")
            next_sid = str((active or {}).get("id") or "")
            if prev_sid != next_sid:
                reset = True
                if prev_sid in available:
                    self._save_current_session_locked()

            if reset:
                self.cloud_scope = os.urandom(16).hex()
            if self.engine != "local" and reset:
                self.paused = True
                self.cloud_session = ""
            self.guard = data.get("guard", "")
            self.active_session = active
            if offset > 0 or reset:
                self.active_offset = offset

            if reset:
                self._cancel_streams_locked()
                self.history_loading = False
                self.replaying_images = False
                self.history_before = int(data.get("before") or 0)
                # 若曾缓存过目标会话，复用既有译文避免切回时重复翻译闪烁
                prev_translated: dict[str, dict[str, Any]] = {}
                snap = self.session_cache.get(next_sid) if next_sid else None
                if snap and not self._snapshot_valid(snap, active, offset, prev_sid == next_sid):
                    self.session_cache.pop(next_sid, None)
                    snap = None
                if snap:
                    for old_m in snap.get("messages") or []:
                        if old_m.get("status") == "done":
                            prev_translated[old_m["id"]] = old_m
                self.delayed_results.clear()
                self.row_members = {}
                self.messages = []
                self.msg_index = {}
                self.active_plan_id = ""
                self.unmatched_plan = []
                self.generation += 1
            else:
                prev_translated = {}

            if delta:
                new_work = self._append_delta_locked(delta)

            # 自动跟随切回时保留快照中已加载的更早页面，重叠部分以当前文件为准。
            if (reset and snap and snap["before"] < self.history_before
                    and self.history_before <= snap["active_offset"]):
                current_ids = self.row_members.keys()
                stale = {mid for key in current_ids & snap["row_members"].keys()
                         for mid in snap["row_members"][key]}
                self.row_members = {**snap["row_members"], **self.row_members}
                self._merge_older_locked([m for m in snap["messages"] if m["id"] not in stale])
                if not self.active_plan_id and snap["active_plan_id"] in self.msg_index:
                    self.active_plan_id = snap["active_plan_id"]
                self.history_before = snap["before"]
                self._refresh_visibility_locked()

            if prev_translated:
                for m in self.messages:
                    old = prev_translated.get(m["id"])
                    if (old and m["kind"] != "image" and old.get("source") == m.get("source")
                            and old.get("structured") == m.get("structured") and m["status"] == "pending"):
                        m["translation"] = old.get("translation", "")
                        if old.get("structured_tr") is not None:
                            m["structured_tr"] = old["structured_tr"]
                        m["status"] = "done"

            if len(self.messages) > MAX_MESSAGES:
                self._trim_messages_locked()

            if next_sid:
                self._save_current_session_locked()

            if req_id > self.acked_req_id:
                self.acked_req_id = req_id
                new_work = True

        if new_work:
            self.wake_translate.set()

    def _append_delta_locked(self, delta: str) -> bool:
        new_work = False
        for line in delta.split("\n"):
            try:
                row = json.loads(line) if line.strip() else None
                if isinstance(row, dict) and self._append_jsonl_row_locked(row) == "work":
                    new_work = True
            except (TypeError, AttributeError, ValueError, IndexError, KeyError, OverflowError, RecursionError):
                continue
        return new_work

    def _merge_older_locked(self, older: list[dict[str, Any]]) -> None:
        preceding = [item for item in older if item["id"] not in self.msg_index]
        for item in preceding:
            if item["status"] == "streaming":
                item["status"] = "pending"
                item.pop("_job", None)
        self.messages = preceding + self.messages
        self.msg_index = {item["id"]: idx for idx, item in enumerate(self.messages)}

    def _prepend_history_locked(self, delta: str) -> None:
        # 较新页开头的进度属于此前最近的计划，按实际日志顺序重放一次。
        current = self.messages, self.msg_index, self.active_plan_id
        newer_members, self.row_members = self.row_members, {}
        waiting, self.unmatched_plan = self.unmatched_plan, []
        self.messages, self.msg_index, self.active_plan_id = [], {}, ""
        try:
            self._append_delta_locked(delta)
            for change, ts in waiting:
                self._upsert_plan_locked("", "", "", ts, change)
            older, older_plan = self.messages, self.active_plan_id
            superseded = {mid for key in self.row_members.keys() & newer_members.keys() for mid in self.row_members[key]}
        finally:
            self.messages, self.msg_index, self.active_plan_id = current
            self.row_members.update(newer_members)
        self._merge_older_locked([m for m in older if m["id"] not in superseded])
        for tid in list(self.delayed_results):
            if f"t:{tid}" in self.msg_index:
                self._attach_tool_result_locked(tid, self.delayed_results.pop(tid))
        self.active_plan_id = self.active_plan_id or older_plan
        self._trim_messages_locked()

    def _trim_messages_locked(self) -> None:
        # 只限制附属工具日志，不能让批量调用挤掉用户对话和可见播报。
        excess = min(len(self.messages) - MAX_MESSAGES, sum(m["kind"] == "tool" for m in self.messages) - 32)
        if excess <= 0:
            return
        kept = []
        for item in self.messages:
            if excess and item["kind"] == "tool":
                excess -= 1
                continue
            kept.append(item)
        self.messages = kept
        self.msg_index = {m["id"]: idx for idx, m in enumerate(kept)}
        if self.history_before == 0:
            self.row_members = {
                k: mids.intersection(self.msg_index)
                for k, mids in self.row_members.items() if not mids.isdisjoint(self.msg_index)
            }

    def _append_jsonl_row_locked(self, row: dict[str, Any]) -> str:
        if row.get("type") not in ("assistant", "user") or row.get("isMeta") or row.get("isSidechain"):
            return self._ingest_blocks_locked(row)
        msg = row.get("message")
        if msg is None and isinstance(row.get("text"), str):
            msg = {"content": row["text"]}
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), (str, list)):
            return self._ingest_blocks_locked(row)
        block = row.get("apiBlockIndex")
        owner = ((msg.get("id") or row.get("uuid"), block) if isinstance(block, int)
                 else (row.get("uuid"), None))
        if not isinstance(owner[0], str) or not owner[0]:
            return self._ingest_blocks_locked(row)
        owner = (row["type"], *owner)
        # 图片补读只含图片块，不能把空占位解释为撤回正文。
        if self._image_replay:
            existing = self.row_members.setdefault(owner, set())
            self.current_members = existing
            try:
                return self._ingest_blocks_locked(row)
            finally:
                self.current_members = None
        previous = self.row_members.get(owner, set())
        self.current_members = set()
        try:
            result = self._ingest_blocks_locked(row)
            removed = previous - self.current_members
            # 空快照也要覆盖较早页里的同一条记录。
            self.row_members[owner] = self.current_members
            if removed:
                self.messages = [m for m in self.messages if m["id"] not in removed]
                self.msg_index = {m["id"]: i for i, m in enumerate(self.messages)}
                if self.active_plan_id in removed:
                    self.active_plan_id = ""
                self.revision += 1
                return result or "changed"
            return result
        finally:
            self.current_members = None

    def _ingest_blocks_locked(self, row: dict[str, Any]) -> str:
        rtype = row.get("type")
        if rtype not in ("user", "assistant"):
            return ""
        if row.get("isMeta") or row.get("isSidechain"):
            return ""
        msg = row.get("message")
        if msg is None and isinstance(row.get("text"), str):
            msg = {"content": row["text"]}
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        ts = row.get("timestamp") or ""
        pos = row.get("_pos")
        self.row_order = (pos or 0, 0)
        uuid = row.get("uuid") or msg.get("id")
        if not uuid:
            # 回读和实时增量共享文件偏移，缺少上游 ID 时仍能稳定去重。
            uuid = f"row:{pos}" if pos is not None else hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:20]
        outcome = ""

        if rtype == "user":
            text = ""
            images = []
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                parts = []
                for idx, b in enumerate(content):
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_result":
                        tid = b.get("tool_use_id")
                        if isinstance(tid, str) and tid and self._attach_tool_result_locked(tid, b):
                            outcome = outcome or "changed"
                    elif bt == "text" and isinstance(b.get("text"), str):
                        parts.append(b["text"])
                    elif bt == "image":
                        src = b.get("source") or {}
                        if isinstance(src, dict) and src.get("type") == "base64" and isinstance(src.get("data"), str):
                            images.append((idx, str(src.get("media_type") or "image/png"), str(src["data"])))
                text = "\n".join(parts)

            # 同一条用户记录的连续文字合并，图片边界两侧分别保留各自顺序。
            if not is_auto_user_row(row, text):
                groups = [(0, text)]
                if images:
                    groups = []
                    run = []
                    first = 0
                    for i, entry in enumerate(content):
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("type") == "image" and run:
                            groups.append((first, "\n".join(run)))
                            run = []
                        elif entry.get("type") == "text" and isinstance(entry.get("text"), str):
                            if not run:
                                first = i
                            run.append(entry["text"])
                    if run:
                        groups.append((first, "\n".join(run)))
                ordered = [(i, t, None) for i, t in groups]
                ordered.extend((i, "", (mime, data)) for i, mime, data in images)
                for idx, part, photo in sorted(ordered, key=lambda item: item[0]):
                    self.row_order = (pos or 0, idx)
                    if photo:
                        mime, data = photo
                        if self._upsert_image_locked(f"img:{uuid}:{idx}", "user", mime, data, ts):
                            outcome = "work"
                        continue
                    part = strip_internal_tags(part)
                    if part:
                        mid = f"u:{uuid}" + (f":part:{idx}" if idx else "")
                        if self._upsert_message_locked(mid, "user", "text", part, ts):
                            outcome = "work"
                        else:
                            outcome = outcome or "changed"
        else:
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                return ""
            # 桌面端会把同一消息的多个 API 块拆为多行，每行 content 都从 0 开始。
            base_id = msg.get("id") or uuid
            block_no = row.get("apiBlockIndex")
            if isinstance(block_no, int):
                base_id = f"{base_id}:block:{block_no}"
            elif row.get("uuid"):
                base_id = row["uuid"]
            for idx, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                self.row_order = (pos or 0, idx)
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    mid = f"a:{base_id}:text:{idx}"
                    if self._upsert_message_locked(mid, "assistant", "text", text, ts):
                        outcome = "work"
                    else:
                        outcome = outcome or "changed"
                elif btype == "thinking":
                    text = block.get("thinking")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    # Claude Desktop 的阶段进展播报（thinkingDisplay='updates' / narration）作为正文直接展示翻译
                    if is_narration_thinking(row, block):
                        mid = f"a:{base_id}:narration:{idx}"
                        if self._upsert_message_locked(mid, "assistant", "text", text, ts):
                            outcome = "work"
                        else:
                            outcome = outcome or "changed"
                    else:
                        mid = f"a:{base_id}:thinking:{idx}"
                        if self._upsert_message_locked(mid, "assistant", "thinking", text, ts):
                            outcome = "work"
                elif btype == "image":
                    src = block.get("source") or {}
                    if isinstance(src, dict) and src.get("type") == "base64" and isinstance(src.get("data"), str):
                        mid = f"img:{base_id}:{idx}"
                        if self._upsert_image_locked(mid, "assistant", str(src.get("media_type") or "image/png"), str(src["data"]), ts):
                            outcome = "work"
                elif btype == "tool_use":
                    tname = str(block.get("name") or "tool")
                    tid = str(block.get("id") or f"{base_id}:{idx}")
                    try:
                        kind, title, body, want_tr, structured = format_tool_use(tname, block.get("input"))
                    except (ValueError, TypeError, IndexError, AttributeError):
                        continue
                    if kind == "plan" and isinstance(structured, dict):
                        plan_res = self._upsert_plan_locked(f"t:{tid}", title, body, ts, structured)
                        if plan_res == "work":
                            outcome = "work"
                        elif plan_res:
                            outcome = outcome or "changed"
                        continue
                    mid = f"t:{tid}"
                    if self.show_summary and tname.lower() in QUESTION_TOOLS:
                        data = block.get("input")
                        questions = data.get("questions") if isinstance(data, dict) else None
                        if isinstance(questions, list):
                            plain = "\n\n".join(q["question"].strip() for q in questions if isinstance(q, dict)
                                                and isinstance(q.get("question"), str) and q["question"].strip())
                            if plain and self._upsert_message_locked("summary:" + mid, "assistant", "summary", plain, ts):
                                outcome = "work"
                    if kind == "wrap_up" and structured and self.show_summary:
                        parts = []
                        for field in ("recap", "ask"):
                            value = structured.get(field)
                            if value and value not in parts and not any(
                                m["kind"] == "text" and m["source"].strip() == value for m in self.messages[-8:]
                            ):
                                parts.append(value)
                        if parts and self._upsert_message_locked(
                            "summary:" + mid, "assistant", "summary", "\n\n".join(parts), ts
                        ):
                            outcome = "work"
                    if self._upsert_message_locked(
                        mid,
                        "assistant",
                        kind,
                        body,
                        ts,
                        title=title,
                        translate_tool=want_tr,
                        structured=structured,
                    ):
                        outcome = "work"
                    else:
                        outcome = outcome or "changed"
        return outcome

    def _upsert_plan_locked(
        self, mid: str, title: str, body: str, ts: str, structured: dict[str, Any]
    ) -> str:
        mode = structured.get("mode")
        if mode == "delta":
            if not self.active_plan_id or self.active_plan_id not in self.msg_index:
                self.unmatched_plan.append((structured, ts))
                return ""
            plan_msg = self.messages[self.msg_index[self.active_plan_id]]
            plan_st = plan_msg.get("structured")
            if not isinstance(plan_st, dict):
                return ""
            items = plan_st.get("items") or []
            if not apply_plan_delta(items, structured):
                return ""
            # 同步状态到已翻译结构，避免重复调用翻译模型
            tr_st = plan_msg.get("structured_tr")
            if isinstance(tr_st, dict) and isinstance(tr_st.get("items"), list):
                for pos, it in enumerate(items):
                    if pos < len(tr_st["items"]):
                        tr_st["items"][pos]["status"] = it["status"]
            if ts:
                plan_msg["timestamp"] = ts
            return "changed"

        new_items = [dict(it) for it in (structured.get("items") or [])]
        new_intro = str(structured.get("intro") or "").strip()
        clean_struct = {"intro": new_intro, "items": new_items}

        # 若与当前活跃计划条目内容完全一致，仅原地更新状态避免刷屏
        if self.active_plan_id and self.active_plan_id in self.msg_index:
            prev_msg = self.messages[self.msg_index[self.active_plan_id]]
            prev_st = prev_msg.get("structured") or {}
            prev_items = prev_st.get("items") or []
            if [it.get("content") for it in prev_items] == [it.get("content") for it in new_items] and (
                not new_intro or new_intro == prev_st.get("intro")
            ):
                changed = False
                for pos, it in enumerate(new_items):
                    if prev_items[pos].get("status") != it["status"]:
                        prev_items[pos]["status"] = it["status"]
                        changed = True
                tr_st = prev_msg.get("structured_tr")
                if isinstance(tr_st, dict) and isinstance(tr_st.get("items"), list):
                    for pos, it in enumerate(new_items):
                        if pos < len(tr_st["items"]):
                            tr_st["items"][pos]["status"] = it["status"]
                if ts:
                    prev_msg["timestamp"] = ts
                return "changed" if changed else ""

        self.active_plan_id = mid
        started = self._upsert_message_locked(
            mid,
            "assistant",
            "plan",
            body,
            ts,
            title=title,
            translate_tool=True,
            structured=clean_struct,
        )
        return "work" if started else "changed"

    def _attach_tool_result_locked(self, tool_use_id: str, block: dict[str, Any]) -> bool:
        mid = f"t:{tool_use_id}"
        idx = self.msg_index.get(mid)
        raw = block.get("content")
        text = ""
        thumbs: list[str] = []
        if isinstance(raw, str):
            text = raw.strip()
        elif isinstance(raw, list):
            parts = []
            for b in raw:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and isinstance(b.get("text"), str):
                    parts.append(b["text"])
                elif bt == "image_thumb" and isinstance(b.get("uri"), str) and len(thumbs) < 6:
                    if len(b["uri"]) <= 160_000 and re.fullmatch(r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/]+={0,2}", b["uri"]):
                        thumbs.append(b["uri"])
            text = "\n".join(parts).strip()

        if idx is None:
            # 分页结果可先于调用到达，仅暂存有界纯文本摘要。
            self.delayed_results[tool_use_id] = {"content": text[:500], "is_error": bool(block.get("is_error"))}
            while len(self.delayed_results) > MAX_MESSAGES:
                self.delayed_results.popitem(last=False)
            return False
        item = self.messages[idx]
        changed = item.get("tool_is_error") != bool(block.get("is_error"))
        item["tool_is_error"] = bool(block.get("is_error"))
        if text:
            if len(text) > 500:
                text = text[:500] + "\n..."
            if item.get("tool_result") != text:
                item["tool_result"] = text
                item["tool_is_error"] = bool(block.get("is_error"))
                changed = True
        if thumbs and item.get("tool_thumbs") != thumbs:
            item["tool_thumbs"] = thumbs
            changed = True
        if item.get("kind") == "subagent":
            for key in ("structured", "structured_tr"):
                st_obj = item.get(key)
                if isinstance(st_obj, dict) and not st_obj.get("done"):
                    st_obj["done"] = True
                    changed = True
        return changed

    def _upsert_image_locked(self, mid: str, role: str, media_type: str, b64: str, ts: str) -> bool:
        if not self.translate_images or (role == "user" and not self.translate_user):
            return False
        if media_type not in IMAGE_TYPES or not b64 or len(b64) >= 2_500_000:
            return False
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except ValueError:
            return False
        digest = hashlib.sha256(raw_bytes).hexdigest()
        existing = self.msg_index.get(mid)
        if existing is not None and self.messages[existing].get("_image_digest") == digest:
            if self.current_members is not None:
                self.current_members.add(mid)
            return False
        # 控制内存中保留的缩略预览大小，大图做压缩防止浮窗传输超限
        thumb_uri = ""
        try:
            from PIL import Image

            im = Image.open(io.BytesIO(raw_bytes))
            if im.width * im.height > 24_000_000:
                return False
            im.thumbnail((520, 420))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=72)
            thumb_uri = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            if len(b64) < 120_000:
                thumb_uri = f"data:{media_type};base64,{b64}"

        status = "pending"
        item = {
            "id": mid,
            "_order": self.row_order,
            "role": role,
            "kind": "image",
            "title": "图片内文字翻译",
            "source": "",
            "translation": "",
            "image_thumb": thumb_uri,
            "image_b64": b64,
            "_image_digest": digest,
            "image_mime": media_type,
            "tool_result": "",
            "tool_is_error": False,
            "tool_thumbs": [],
            "structured": None,
            "structured_tr": None,
            "status": status,
            "error": "",
            "timestamp": ts,
            "translate_tool": False,
        }
        if self.current_members is not None:
            self.current_members.add(mid)
        if existing is not None:
            self.messages[existing] = item
        else:
            self.msg_index[mid] = len(self.messages)
            self.messages.append(item)
        return status == "pending"

    def _upsert_message_locked(
        self,
        mid: str,
        role: str,
        kind: str,
        source: str,
        ts: str,
        *,
        title: str = "",
        translate_tool: bool = False,
        structured: dict[str, Any] | None = None,
    ) -> bool:
        if self.current_members is not None:
            self.current_members.add(mid)
        status = "pending"
        translation = ""
        if kind in ("tool", "subagent") and not translate_tool:
            status = "done"
            translation = source
        elif kind not in ("wrap_up", "plan", "subagent") and not needs_translation(source, self.target_en):
            status = "done"
            translation = source
        elif kind == "summary" and self.show_tools:
            status = "skipped"
        elif role == "user" and not self.translate_user:
            status = "skipped"
        elif kind == "thinking" and not self.show_thinking:
            status = "skipped"
        elif kind in TOOL_KINDS and not self.show_tools:
            status = "skipped"

        existing_idx = self.msg_index.get(mid)
        if existing_idx is not None:
            item = self.messages[existing_idx]
            if item["source"] == source and item.get("structured") == structured and item["kind"] == kind:
                return False
            item.update(kind=kind, source=source, status=status, translation=translation, structured=structured,
                        structured_tr=None, error="", timestamp=ts or item["timestamp"],
                        title=title or item["title"], translate_tool=translate_tool)
            item.pop("_job", None)
            return status == "pending"

        item = {
            "id": mid,
            "_order": self.row_order,
            "role": role,
            "kind": kind,
            "title": title,
            "source": source,
            "translation": translation,
            "image_thumb": "",
            "image_b64": "",
            "image_mime": "",
            "tool_result": "",
            "tool_is_error": False,
            "tool_thumbs": [],
            "structured": structured,
            "structured_tr": None,
            "status": status,
            "error": "",
            "timestamp": ts,
            "translate_tool": translate_tool,
        }
        self.msg_index[mid] = len(self.messages)
        self.messages.append(item)
        return status == "pending"

    def _cancel_streams_locked(self) -> None:
        # 切换后及时释放单槽本地模型，让新会话不必等上一条长回复读完。
        for sock in self.live_sockets.values():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _interrupt_jobs_locked(self) -> None:
        self._cancel_streams_locked()
        self.generation += 1
        for item in self.messages:
            if item["status"] == "streaming":
                item["status"] = "pending"
                item.pop("_job", None)

    def _expire_cloud_locked(self) -> None:
        if self.cloud_guarded and not self.paused and (
            time.monotonic() >= self.cloud_until or self.cloud_session != (self.active_session or {}).get("id")
        ):
            self.paused = True
            self.cloud_scope = os.urandom(16).hex()
            self._interrupt_jobs_locked()
            self.revision += 1

    def _job_current_locked(self) -> bool:
        self._expire_cloud_locked()
        job = getattr(self.worker, "job", None)
        if self.wait_for_ui or self.paused or self.stop_event.is_set() or self.acked_req_id != self.last_req_id:
            return False
        if job is None:
            return True
        gen, mid, token = job
        idx = self.msg_index.get(mid)
        return gen == self.generation and idx is not None and self.messages[idx].get("_job") is token

    def _check_job(self) -> None:
        with self.lock:
            if not self._job_current_locked():
                raise RuntimeError("翻译任务已取消")

    def _next_pending_job(self) -> tuple[int, str, str] | None:
        with self.lock:
            self._expire_cloud_locked()
            index = getattr(self.worker, "index", None)
            if self.setup_required or self.wait_for_ui or (self.engine == "local" and index in (1, 2)):
                return None
            if self.paused or self.acked_req_id != self.last_req_id:
                return None
            if self.selected_session_id and (self.active_session or {}).get("id") != self.selected_session_id:
                return None
            # 优先级分组：主视图最新内容（正文/总结/任务队列/收尾卡片）按时间倒序统一优先，
            # 避免底部最新 wrap_up/plan 被大量历史正文长时间阻塞；其次再处理子代理、工具、图片与思考过程。
            priority_groups = (
                (frozenset(("image",)),)
                if index == -1
                else (
                    frozenset(("text", "summary", "plan", "wrap_up")),
                    frozenset(("subagent",)),
                    frozenset(("tool",)),
                    frozenset(("image",)),
                    frozenset(("thinking",)),
                )
            )
            # 连续分配最新工作时，定期让最早的待办前进一条。
            picks = getattr(self.worker, "picks", 0)
            oldest_first = picks % 16 == 15
            if oldest_first:
                priority_groups = (frozenset().union(*priority_groups),)
            for group in priority_groups:
                for item in self.messages if oldest_first else reversed(self.messages):
                    if item["kind"] not in group:
                        continue
                    # OCR 独立执行。只有提取完成的文字才交给模型工作线程。
                    if item["kind"] == "image" and index is not None and (index == -1) != (not item.get("source")):
                        continue
                    if self._hidden_locked(item):
                        continue
                    if item["status"] == "pending":
                        self.revision += 1
                        item["status"] = "streaming"
                        item["error"] = ""
                        # 同一会话内同一消息也可能改写，每次领取分配独立标识。
                        self.worker.picks = picks + 1
                        item["_job"] = object()
                        self.worker.job = (self.generation, item["id"], item["_job"])
                        return self.generation, item["id"], item["kind"]
        return None

    def _update_item(
        self,
        gen: int,
        mid: str,
        *,
        source: str | None = None,
        translation: str | None = None,
        structured_tr: dict[str, Any] | None = None,
        status: str | None = None,
        error: str | None = None,
        clear_b64: bool = False,
    ) -> None:
        with self.lock:
            if gen != self.generation or not self._job_current_locked():
                return
            idx = self.msg_index.get(mid)
            if idx is None:
                return
            item = self.messages[idx]
            self.revision += 1
            if source is not None:
                item["source"] = source
            if translation is not None:
                item["translation"] = translation
            if structured_tr is not None:
                item["structured_tr"] = structured_tr
            if status is not None:
                item["status"] = status
                if status == "pending":
                    item.pop("_job", None)
                if status in ("done", "error"):
                    self.engine_ready = status == "done"
                    item.pop("_job", None)
            if error is not None:
                item["error"] = self._redact(error)[:180]
            if clear_b64:
                item["image_b64"] = ""

    def _stream_chunk_local(self, text: str, on_delta) -> str:
        lang_map = {
            "Simplified Chinese": "Chinese",
            "Traditional Chinese": "Traditional Chinese",
            "English": "English",
        }
        lang = lang_map.get(self.target_en, "Chinese")
        # 小模型可能把示例当作短句的一部分。仅为确实出现的结构和术语添加提示。
        prompt = f"Translate the following software development text into {lang}, without additional explanation."
        if first_marker := INLINE_MARKER_RE.search(text):
            prompt += f" Keep tokens like [[C{first_marker.group(1)}]] exactly unchanged."
        if lang.endswith("Chinese") and re.search(r"\b(?:builds?|shells?)\b", text, re.I):
            build = "構建" if lang == "Traditional Chinese" else "构建"
            prompt += f" Use {build} for build, Shell for shell."
        prompt += f"\n\n{text}"
        with self.lock:
            if self.engine != "local" or not self._job_current_locked():
                raise RuntimeError("翻译任务已取消")
            url = local_endpoint(self.api_base)._replace(path="/v1/chat/completions")
            model = self.api_model
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "stream": True,
            "max_tokens": min(1100, max(96, len(text) * 2)),
        }
        return self._post_stream(url, payload, {}, "本地模型", on_delta)

    def _stream_chunk_openai(self, text: str, on_delta) -> str:
        return self._stream_cloud("openai", text, on_delta)

    def _stream_chunk_anthropic(self, text: str, on_delta) -> str:
        return self._stream_cloud("anthropic", text, on_delta)

    def _stream_cloud(self, engine: str, text: str, on_delta) -> str:
        with self.lock:
            if self.engine != engine or not self._job_current_locked():
                raise RuntimeError("翻译任务已取消")
            key, model = self.api_key, self.api_model
            if not key or not model:
                raise RuntimeError("请检查当前协议的模型名称与 API 密钥")
            url = cloud_endpoint(self.api_base, engine)
        system_prompt = (
            f"You are a precise technical translator. Translate into natural {self.target_en}. "
            "Use software development terminology (build = 构建, shell = Shell in Chinese). "
            "Output ONLY the translation without extra commentary. "
            "Preserve inline Markdown and keep existing placeholders exactly unchanged."
        )
        messages = [{"role": "user", "content": text}]
        payload = {"model": model, "messages": messages, "temperature": 0.1, "stream": True}
        if engine == "anthropic":
            payload.update(system=system_prompt, max_tokens=4096)
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
            label = "Anthropic"
        else:
            messages.insert(0, {"role": "system", "content": system_prompt})
            headers = {"Authorization": f"Bearer {key}"}
            label = "OpenAI"
        return self._post_stream(url, payload, headers, label, on_delta)

    def _redact(self, text: str) -> str:
        return text.replace(self.api_key, "[已隐藏]") if self.api_key else text

    def _post_stream(self, url, payload, headers, label, on_delta) -> str:
        # 单次直连，不跟随重定向。总时限也覆盖持续滴流、一直不换行的响应。
        deadline = time.monotonic() + STREAM_SECONDS
        connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = connection(url.hostname, url.port, timeout=STREAM_SECONDS)
        timer = None
        finished = None
        stream_id = object()
        try:
            self._check_job()
            conn.timeout = min(STREAM_SECONDS, 5)
            conn.connect()
            sock = conn.sock
            if sock is None:
                raise ConnectionError("连接已关闭")
            sock.settimeout(STREAM_SECONDS)
            with self.lock:
                self.live_sockets[stream_id] = sock

            def expire():
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            if self.is_probe:
                finished = threading.Event()

                def watch_cancel():
                    while not finished.wait(0.1):
                        if self.stop_event.is_set():
                            expire()
                            return
                threading.Thread(target=watch_cancel, daemon=True).start()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            timer = threading.Timer(remaining, expire)
            timer.daemon = True
            timer.start()
            headers.update({"Content-Type": "application/json", "Accept": "text/event-stream"})
            self._check_job()
            conn.request("POST", url.path, json.dumps(payload).encode("utf-8"), headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"{label} 返回 HTTP {response.status}")
                return self._read_sse(response, on_delta, deadline)
        except ConnectionRefusedError as exc:
            if self.engine == "local":
                raise RuntimeError(
                    f"本地翻译服务（{url.netloc}）未启动，请先启动本地模型服务或在设置中切换云端协议"
                ) from exc
            raise RuntimeError(f"{label} 连接失败") from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if isinstance(exc, TimeoutError) or time.monotonic() >= deadline:
                raise RuntimeError(f"{label} 响应超时") from exc
            raise RuntimeError(f"{label} 请求失败，请检查接口与密钥配置") from exc
        finally:
            with self.lock:
                self.live_sockets.pop(stream_id, None)
            if finished is not None:
                finished.set()
            if timer:
                timer.cancel()
            conn.close()

    def _read_sse(self, response, on_delta, deadline: float) -> str:
        total = 0
        buf = []
        complete = False
        while True:
            self._check_job()
            raw = response.readline(MAX_SSE_LINE + 1)
            if time.monotonic() >= deadline:
                raise TimeoutError
            if not raw:
                break
            total += len(raw)
            if len(raw) > MAX_SSE_LINE or total > MAX_SSE_BYTES:
                raise RuntimeError("流式响应超出大小限制")
            if not raw.startswith(b"data:"):
                continue
            body = raw[5:].strip()
            if body == b"[DONE]" and self.engine != "anthropic":
                complete = True
                break
            if not body:
                continue
            try:
                obj = json.loads(body)
            except (ValueError, RecursionError):
                raise RuntimeError("流式响应数据损坏，请重试") from None
            if not isinstance(obj, dict):
                raise RuntimeError("流式响应格式无效，请重试")
            if obj.get("type") == "message_delta" and isinstance(obj.get("delta"), dict):
                if obj["delta"].get("stop_reason") == "max_tokens":
                    raise RuntimeError("译文达到模型长度上限，请检查模型配置后重试")
                if obj["delta"].get("stop_reason") not in (None, "end_turn", "stop_sequence"):
                    raise RuntimeError("翻译接口未正常完成")
            if obj.get("type") == "error" or obj.get("error"):
                # 不透传上游错误正文，其中可能包含请求头或用户文本。
                raise RuntimeError("翻译接口返回错误，请检查模型、密钥与额度")
            if self.engine == "anthropic":
                if obj.get("type") == "message_stop":
                    complete = True
                    break
                delta = obj.get("delta")
                if obj.get("type") != "content_block_delta" or not isinstance(delta, dict) or delta.get("type") != "text_delta":
                    continue
                token = delta.get("text")
            else:
                choices = obj.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    continue
                if choices[0].get("finish_reason") == "length":
                    raise RuntimeError("译文达到模型长度上限，请检查模型配置后重试")
                reason = choices[0].get("finish_reason")
                if reason and reason != "stop":
                    raise RuntimeError("翻译接口未正常完成")
                if reason == "stop":
                    complete = True
                delta = choices[0].get("delta")
                token = delta.get("content") if isinstance(delta, dict) else None
            if token is not None and not isinstance(token, str):
                raise RuntimeError("翻译正文片段格式无效，请重试")
            if isinstance(token, str) and token:
                if len(buf) >= 16384:
                    raise RuntimeError("流式响应片段过多")
                buf.append(token)
                partial = "".join(buf)
                # 防止服务将同一密钥分帧回显，在最后一个片段到达前展示可识别前缀。
                if self.api_key and self.api_key[:5] in partial:
                    continue
                on_delta(self._redact(partial))
        if not buf:
            raise RuntimeError("翻译接口未返回译文")
        if not complete or not "".join(buf).strip():
            raise RuntimeError("翻译流中断，请重试")
        return self._redact("".join(buf).strip())

    def _translate_plain_fragment(self, text: str, send) -> str:
        """翻译不含占位符的纯文本片段，保留首尾空白并校验模型未凭空伪造占位符。"""
        if not needs_translation(text, self.target_en):
            return text
        lead_len = len(text) - len(text.lstrip())
        trail_len = len(text) - len(text.rstrip())
        lead = text[:lead_len]
        trail = text[len(text) - trail_len :] if trail_len else ""
        core = text[lead_len : len(text) - trail_len] if trail_len else text[lead_len:]
        if not core or not needs_translation(core, self.target_en):
            return text
        res = normalize_inline_markers(send(core, lambda _p: None))
        if not res.strip() or INLINE_MARKER_RE.search(res):
            raise RuntimeError("译文中的代码或链接标记缺失，请重试")
        return f"{lead}{res.strip()}{trail}"

    def _translate_piece_by_markers(self, piece: str, send) -> str:
        """第三层兜底：按占位符与保护链接切分，只翻译纯自然语言片段，确保代码与链接 100% 精确回填。"""
        out_parts: list[str] = []
        pos = 0
        # 先保护 `[label]([[C0]])` 链接结构，避免把 `(` 或 `]` 切进纯文本片段导致链接语法损坏
        for lm in _PROTECTED_LINK_RE.finditer(piece):
            if lm.start() > pos:
                out_parts.append(self._translate_segment_around_markers(piece[pos : lm.start()], send))
            label, target_marker = lm.group(1), lm.group(2)
            tr_label = (
                self._translate_segment_around_markers(label, send)
                if INLINE_MARKER_RE.search(label)
                else self._translate_plain_fragment(label, send)
            )
            out_parts.append(f"[{tr_label.strip()}]({target_marker})")
            pos = lm.end()
        if pos < len(piece):
            out_parts.append(self._translate_segment_around_markers(piece[pos:], send))
        rebuilt = "".join(out_parts)
        if not rebuilt.strip() or sorted(INLINE_MARKER_RE.findall(piece)) != sorted(INLINE_MARKER_RE.findall(rebuilt)):
            raise RuntimeError("译文中的代码或链接标记缺失，请重试")
        return rebuilt

    def _translate_segment_around_markers(self, text: str, send) -> str:
        parts: list[str] = []
        for tok in re.split(r"(\[\[\s*[Cc]\s*\d+\s*\]\])", text):
            if not tok:
                continue
            if INLINE_MARKER_RE.fullmatch(tok):
                parts.append(tok)
            else:
                parts.append(self._translate_plain_fragment(tok, send))
        return "".join(parts)

    def _translate_protected_part(self, part: str, send, on_part_delta) -> tuple[str, bool]:
        """翻译单个保护后片段，返回 (译文, 是否适合写入缓存)。"""
        expected = INLINE_MARKER_RE.findall(part)

        def match_markers(src: str, candidate: str) -> tuple[str, bool]:
            exp = INLINE_MARKER_RE.findall(src)
            norm = normalize_inline_markers(candidate, exp, src)
            return norm, bool(norm.strip()) and sorted(exp) == sorted(INLINE_MARKER_RE.findall(norm))

        # 第一层：常规整段翻译 + 标点/空格归一化
        raw = send(part, lambda p: on_part_delta(normalize_inline_markers(p, expected, part)))
        norm, ok = match_markers(part, raw)
        if ok:
            return norm, True
        if not expected:
            # 原段不含任何占位符，但译文为空或模型凭空伪造了占位符，拒绝接收
            raise RuntimeError("译文中的代码或链接标记缺失，请重试")

        # 第二层：多句段落按句边界拆分重试，缩小上下文以保持自然语序
        chunks = _SENTENCE_SPLIT_RE.split(part)
        if len(chunks) >= 3:
            rebuilt_chunks: list[str] = []
            all_cacheable = True
            for chunk in chunks:
                if not chunk or not needs_translation(chunk, self.target_en):
                    rebuilt_chunks.append(chunk)
                    continue
                self._check_job()
                sub_expected = INLINE_MARKER_RE.findall(chunk)
                sub_raw = send(chunk, lambda _p: None)
                sub_norm, sub_ok = match_markers(chunk, sub_raw)
                if sub_ok:
                    rebuilt_chunks.append(sub_norm)
                elif sub_expected:
                    rebuilt_chunks.append(self._translate_piece_by_markers(chunk, send))
                    all_cacheable = False
                else:
                    raise RuntimeError("译文中的代码或链接标记缺失，请重试")
            merged = "".join(rebuilt_chunks)
            if sorted(expected) == sorted(INLINE_MARKER_RE.findall(merged)):
                on_part_delta(merged)
                return merged, all_cacheable

        # 第三层：单句仍丢失占位符时，按占位符切分纯文本兜底（不写入缓存）
        fallback = self._translate_piece_by_markers(part, send)
        on_part_delta(fallback)
        return fallback, False

    def _translate_one_segment(self, text: str, on_delta) -> str:
        self._check_job()
        if not needs_translation(text, self.target_en):
            return text
        if "\n" in text:
            blocks = split_markdown_blocks(text)
            if any(kind == "code" for kind, _ in blocks):
                return "\n".join(body if kind == "code" else self._translate_one_segment(body, lambda _: None)
                                 for kind, body in blocks)
        protected, saved = protect_inline_tokens(text)
        if not needs_translation(protected, self.target_en):
            return text
        ckey = self._cache_key(protected)
        cached = self._cache_get(ckey)
        if cached is not None:
            return restore_inline_tokens(cached, saved)

        def wrapped_delta(partial: str) -> None:
            on_delta(restore_inline_tokens(partial, saved))

        send = {"openai": self._stream_chunk_openai, "anthropic": self._stream_chunk_anthropic,
                "local": self._stream_chunk_local}[self.engine]
        translated = ""
        remaining = protected
        cacheable = True
        while remaining:
            self._check_job()
            cut = min(len(remaining), 650)
            if cut < len(remaining):
                boundary = remaining.rfind(" ", 300, cut)
                if boundary >= 0:
                    cut = boundary + 1
                opening = remaining.rfind("[[", 0, cut)
                if opening >= 0 and (match := INLINE_MARKER_RE.match(remaining, opening)) and match.end() > cut:
                    cut = opening
                if remaining[cut-1:cut+1] == "[[":
                    cut -= 1
            part, remaining = remaining[:cut], remaining[cut:]
            if not needs_translation(part, self.target_en):
                translated += part
                continue
            suffix = part[len(part.rstrip()):]
            result, part_cacheable = self._translate_protected_part(
                part.rstrip(), send, lambda p: wrapped_delta(translated + p)
            )
            cacheable = cacheable and part_cacheable
            translated += result + suffix
        self._check_job()
        if cacheable:
            self._cache_put(ckey, translated)
        return restore_inline_tokens(translated, saved)

    def _translate_structured_line(self, line: str, on_delta) -> str:
        """
        1:1 保留单行 Markdown 结构外壳（缩进、标题 #、有序编号 3./4./5.、无序圆点 - 、任务框 - [x] 、引用 > 、整行粗体 **...**、项首粗体 **Lead:**）。
        只翻译纯自然语言部分，再精确套回原外壳！
        """
        if re.fullmatch(r"\s*(?:-{3,}|\*{3,}|_{3,})\s*", line):
            return line

        # 提取行首 Markdown 结构前缀
        m = re.match(r"^(\s*(?:#{1,6}\s+|>\s?|[-*+•]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)?)(.*)$", line)
        prefix, rest = (m.group(1), m.group(2)) if m else ("", line)
        rest_s = rest.strip()
        if not rest_s:
            return line

        # 情况 1：整行加粗标题，如 **What I'd do first**
        bold_whole = re.fullmatch(r"\*\*([^*\n]+)\*\*", rest_s)
        if bold_whole:
            tr = self._translate_one_segment(bold_whole.group(1), lambda p: on_delta(f"{prefix}**{p}**"))
            return f"{prefix}**{tr}**"

        # 情况 2：项首粗体小标题 + 正文，如 **Your side:** get the 3.0.0 work... 或 **One slow receiver.** They are...
        bold_lead = re.match(r"^\*\*([^*\n]+)\*\*(\s*[:：]?\s*)(.+)$", rest_s)
        if bold_lead:
            lead_txt, sep, tail_txt = bold_lead.group(1), bold_lead.group(2), bold_lead.group(3)
            # 仅在含英文字母时分别翻译小标题和正文，确保粗体边界永不丢失
            tr_lead = self._translate_one_segment(lead_txt, lambda p: on_delta(f"{prefix}**{p}**{sep}"))
            # 规范中英文冒号视觉
            nice_sep = "：" if (":" in sep and self.target_en != "English") else (sep or " ")
            tr_tail = self._translate_one_segment(
                tail_txt, lambda p: on_delta(f"{prefix}**{tr_lead}**{nice_sep}{p}")
            )
            return f"{prefix}**{tr_lead}**{nice_sep}{tr_tail}"

        # 情况 3：普通结构行
        tr_body = self._translate_one_segment(rest_s, lambda p: on_delta(f"{prefix}{p}"))
        return f"{prefix}{tr_body}"

    def _translate_table_block(self, gen: int, mid: str, completed_parts: list[str], table_text: str) -> str:
        out_lines: list[str] = []
        prefix = "\n".join(completed_parts) + ("\n" if completed_parts else "")
        for line in table_text.split("\n"):
            if gen != self.generation or self.stop_event.is_set():
                return "\n".join(out_lines)
            if is_table_sep(line):
                out_lines.append(line)
                continue
            stripped = line.strip()
            has_lead = stripped.startswith("|")
            has_trail = stripped.endswith("|")
            cells = table_cells(stripped)
            new_cells = []
            for cell in cells:
                c = cell.strip()
                if c and needs_translation(c, self.target_en):
                    tr = self._translate_one_segment(c, lambda _p: None).replace("\n", " ")
                    tr = re.sub(r"\x60[^\x60]*\x60|(?<!\\)\|", lambda m: "\\|" if m[0] == "|" else m[0], tr)
                    new_cells.append(f" {tr} ")
                else:
                    new_cells.append(f" {c} " if c else " ")
            rebuilt = ("|" if has_lead else "") + "|".join(new_cells) + ("|" if has_trail else "")
            out_lines.append(rebuilt)
            self._update_item(gen, mid, translation=prefix + "\n".join(out_lines))
        return "\n".join(out_lines)

    def _translate_subagent(self, gen: int, mid: str, structured: dict[str, Any]) -> None:
        try:
            desc = str(structured.get("desc") or "").strip()
            tr_desc = (
                self._translate_one_segment(
                    desc,
                    lambda p: self._update_item(
                        gen, mid, structured_tr={**structured, "desc": p}
                    ),
                )
                if desc
                else ""
            )
            with self.lock:
                idx = self.msg_index.get(mid)
                latest_done = bool(((self.messages[idx].get("structured") or {}).get("done")) if idx is not None else structured.get("done"))
            tr_obj = {**structured, "desc": tr_desc or desc, "done": latest_done}
            self._update_item(gen, mid, translation=tr_obj["desc"], structured_tr=tr_obj, status="done", error="")
        except Exception as exc:
            self._update_item(gen, mid, status="error", error=str(exc))

    def _translate_plan(self, gen: int, mid: str, structured: dict[str, Any]) -> None:
        raw_items = list(structured.get("items") or [])
        tr_obj: dict[str, Any] = {"intro": "", "items": []}

        def sync_latest_statuses(items_tr: list[dict[str, Any]]) -> list[dict[str, Any]]:
            # 读取最新状态，避免翻译耗时期间收到的增量状态推进被旧快照覆盖
            with self.lock:
                idx = self.msg_index.get(mid)
                latest_items = (
                    ((self.messages[idx].get("structured") or {}).get("items") or [])
                    if idx is not None and gen == self.generation
                    else []
                )
            merged = []
            for pos, it in enumerate(items_tr):
                cur_status = latest_items[pos]["status"] if pos < len(latest_items) else it["status"]
                merged.append({"content": it["content"], "status": cur_status})
            return merged

        try:
            intro = str(structured.get("intro") or "").strip()
            if intro:
                tr_obj["intro"] = self._translate_one_segment(
                    intro,
                    lambda p: self._update_item(
                        gen, mid, structured_tr={"intro": p, "items": sync_latest_statuses(tr_obj["items"])}
                    ),
                )
                self._update_item(
                    gen, mid, structured_tr={"intro": tr_obj["intro"], "items": sync_latest_statuses(tr_obj["items"])}
                )
            tr_items: list[dict[str, Any]] = []
            for it in raw_items:
                if gen != self.generation or self.stop_event.is_set():
                    return
                src_content = str(it.get("content") or "").strip()
                st_val = str(it.get("status") or "pending")
                if not src_content:
                    continue
                tr_text = self._translate_one_segment(
                    src_content,
                    lambda p, prev=list(tr_items), s=st_val: self._update_item(
                        gen,
                        mid,
                        structured_tr={
                            "intro": tr_obj["intro"],
                            "items": sync_latest_statuses(prev + [{"content": p, "status": s}]),
                        },
                    ),
                )
                tr_items.append({"content": tr_text, "status": st_val})
                tr_obj["items"] = sync_latest_statuses(tr_items)
                self._update_item(gen, mid, structured_tr=dict(tr_obj))
            final_items = sync_latest_statuses(tr_items)
            tr_obj["items"] = final_items
            summary = "\n".join(filter(None, [tr_obj["intro"]] + [it["content"] for it in final_items]))
            self._update_item(gen, mid, translation=summary, structured_tr=tr_obj, status="done", error="")
        except Exception as exc:
            self._update_item(gen, mid, status="error", error=str(exc))

    def _translate_wrap_up(self, gen: int, mid: str, structured: dict[str, Any]) -> None:
        tr_obj: dict[str, Any] = {"recap": "", "ask": "", "actions": []}
        try:
            recap = structured.get("recap") or ""
            ask = structured.get("ask") or ""
            if recap:
                tr_obj["recap"] = self._translate_one_segment(
                    recap, lambda p: self._update_item(gen, mid, structured_tr={**tr_obj, "recap": p})
                )
                self._update_item(gen, mid, structured_tr=dict(tr_obj))
            if ask:
                tr_obj["ask"] = self._translate_one_segment(
                    ask, lambda p: self._update_item(gen, mid, structured_tr={**tr_obj, "ask": p})
                )
                self._update_item(gen, mid, structured_tr=dict(tr_obj))
            tr_actions = []
            choices = {"yes": "是", "no": "否"} if self.target_en.endswith("Chinese") else {}
            for act in structured.get("actions") or []:
                label = act.get("label") or ""
                lbl = choices.get(label.casefold()) or self._translate_one_segment(label, lambda _p: None)
                desc = self._translate_one_segment(act.get("desc") or "", lambda _p: None)
                tr_actions.append({
                    "letter": act.get("letter") or "",
                    "label": lbl,
                    "desc": desc,
                    "recommended": bool(act.get("recommended")),
                })
                tr_obj["actions"] = list(tr_actions)
                self._update_item(gen, mid, structured_tr=dict(tr_obj))
            summary_txt = "\n".join(filter(None, [tr_obj["recap"], tr_obj["ask"]]))
            self._update_item(gen, mid, translation=summary_txt, structured_tr=tr_obj, status="done", error="")
        except Exception as exc:
            self._update_item(gen, mid, status="error", error=str(exc))

    def _translate_image(self, gen: int, mid: str, b64: str, ocr_text: str = "") -> None:
        try:
            if not ocr_text:
                if not shutil.which("tesseract"):
                    raise RuntimeError("本机未安装 tesseract，无法识别图片文字")
                if not b64:
                    raise RuntimeError("图片数据不可用，请重新载入会话")
                ocr_text = extract_image_text(base64.b64decode(b64))
            if not ocr_text:
                self._update_item(gen, mid, source="", translation="未在图片中检测到可识别的文字。", status="done", clear_b64=True)
                return
            if getattr(self.worker, "index", None) == -1:
                self._update_item(gen, mid, source=ocr_text, status="pending", clear_b64=True)
                self.wake_translate.set()
                return
            self._update_item(gen, mid, source=ocr_text)
            if not needs_translation(ocr_text, self.target_en):
                self._update_item(gen, mid, translation=ocr_text, status="done", clear_b64=True)
                return
            tr = self._translate_one_segment(ocr_text, lambda p: self._update_item(gen, mid, translation=p))
            self._update_item(gen, mid, translation=tr, status="done", error="", clear_b64=True)
        except Exception as exc:
            self._update_item(gen, mid, status="error", error=str(exc), clear_b64=not ocr_text)

    def _translate_markdown_message(self, gen: int, mid: str, source: str) -> None:
        blocks = split_markdown_blocks(source)
        completed: list[str] = []
        try:
            for btype, btext in blocks:
                if gen != self.generation or self.stop_event.is_set():
                    return
                prefix = "\n".join(completed) + ("\n" if completed else "")

                if btype == "blank":
                    completed.append("")
                    continue
                if btype == "code":
                    completed.append(btext)
                    self._update_item(gen, mid, translation="\n".join(completed))
                    continue
                if btype == "table":
                    tr_tbl = self._translate_table_block(gen, mid, completed, btext)
                    completed.append(tr_tbl)
                    self._update_item(gen, mid, translation="\n".join(completed))
                    continue
                if btype == "line_struct":
                    tr_line = self._translate_structured_line(
                        btext, lambda p, pfx=prefix: self._update_item(gen, mid, translation=pfx + p)
                    )
                    completed.append(tr_line)
                    self._update_item(gen, mid, translation="\n".join(completed))
                    continue

                completed.append(self._translate_one_segment(
                    btext, lambda p, pfx=prefix: self._update_item(gen, mid, translation=pfx + p)
                ))
                self._update_item(gen, mid, translation="\n".join(completed))

            self._update_item(gen, mid, translation="\n".join(completed), status="done", error="")
        except Exception as exc:
            self._update_item(gen, mid, status="error", error=str(exc))

    def _translate_loop(self, index=0) -> None:
        self.worker.index = index
        while not self.stop_event.is_set():
            job = self._next_pending_job()
            if job is None:
                self.wake_translate.wait(0.35)
                self.wake_translate.clear()
                continue
            gen, mid, kind = job
            with self.lock:
                idx = self.msg_index.get(mid)
                if idx is None or not self._job_current_locked():
                    continue
                item = dict(self.messages[idx])
            try:
                self._process_job(gen, mid, kind, item)
            except Exception as exc:
                # 单项损坏不能让整个工作线程退出。
                self._update_item(gen, mid, status="error", error=str(exc))

    def _process_job(self, gen: int, mid: str, kind: str, item: dict[str, Any]) -> None:
        if kind == "wrap_up" and item.get("structured"):
            self._translate_wrap_up(gen, mid, item["structured"])
        elif kind == "plan" and item.get("structured"):
            self._translate_plan(gen, mid, item["structured"])
        elif kind == "subagent" and item.get("structured"):
            self._translate_subagent(gen, mid, item["structured"])
        elif kind == "tool":
            desc = (item.get("structured") or {}).get("description")
            if desc:
                translated = self._translate_one_segment(desc, lambda _: None)
                self._update_item(gen, mid, translation=translated + item["source"][len(desc):], status="done")
            elif (item.get("structured") or {}).get("questions_only"):
                self._translate_markdown_message(gen, mid, item["source"])
            else:
                self._update_item(gen, mid, translation=item["source"], status="done")
        elif kind == "image":
            self._translate_image(gen, mid, item.get("image_b64") or "", item.get("source", ""))
        else:
            self._translate_markdown_message(gen, mid, item["source"])

    def load_earlier(self, sid: str, before: int, *, window=False, anchor="") -> dict[str, Any]:
        cmd = None
        with self.lock:
            if (sid and sid == (self.active_session or {}).get("id") and before == self.history_before
                    and before > 0 and not self.history_loading and self.acked_req_id == self.last_req_id):
                self.history_loading = True
                self.revision += 1
                cmd = {"history_session": sid, "before": before, "req_id": self.last_req_id}
        if cmd:
            self._send_watcher_cmd(cmd)
        return self.get_state(window=window, anchor=anchor)

    def get_state(self, requested_session: str | None = None, revision: int | None = None,
                  *, window: bool = False, anchor: str = "", heartbeat: bool = False) -> dict[str, Any]:
        if requested_session is not None and requested_session != self.selected_session_id:
            return self.select_session(requested_session, window=window)
        with self.lock:
            self._expire_cloud_locked()
            if heartbeat and self.cloud_guarded and not self.paused:
                self.cloud_until = time.monotonic() + 5
            prior = self.last_window
            if not self.wait_for_ui and revision == self.revision and (not window or (prior and prior[:2] == (revision, anchor))):
                return {"unchanged": True, "revision": revision}
            # 翻译状态变化只传当前窗口中变化的行。游标用消息 ID，追加和向前翻页均不偏移。
            visible = []
            failed_total = 0
            has_active_jobs = False
            for message in self.messages:
                if message["status"] in ("pending", "streaming", "error") and not self._hidden_locked(message):
                    if message["status"] == "error":
                        failed_total += 1
                    else:
                        has_active_jobs = True
            more = False
            if window and anchor and anchor not in self.msg_index:
                requested_anchor = anchor
                # 窗口边界被清理时，优先保留上一页末尾仍存在的正文。
                anchor = ""
                if prior and prior[1] == requested_anchor and prior[2] == (self.active_session or {}).get("id"):
                    for mid in reversed(prior[3]):
                        if mid in self.msg_index:
                            at = self.msg_index[mid] + 1
                            if at < len(self.messages):
                                anchor = self.messages[at]["id"]
                            break
            stop = self.msg_index.get(anchor, len(self.messages)) if window else len(self.messages)
            for index in range(stop - 1, -1, -1):
                m = self.messages[index]
                if m["role"] != "user" and self._hidden_locked(m):
                    continue
                if m["kind"] == "image" and self._hidden_locked(m):
                    continue
                if window and len(visible) >= 80:
                    more = True
                    break
                if m["status"] in ("pending", "streaming"):
                    has_active_jobs = True
                item = {k: v for k, v in m.items()
                        if not k.startswith("_") and k not in ("translate_tool", "image_b64", "image_mime")}
                if item["kind"] == "tool":
                    item["structured"] = None
                if item["kind"] == "summary":
                    item["kind"] = "text"
                visible.append(item)
            visible.reverse()
            page = {"messages": visible, "more": more, "anchor": anchor}
            if window:
                rows = {m["id"]: m for m in visible}
                sid = (self.active_session or {}).get("id")
                if prior and prior[:3] == (revision, anchor, sid) and list(prior[3]) == list(rows):
                    page = {"patch": [m for key, m in rows.items() if m != prior[3][key]],
                            "base": revision, "more": more, "anchor": anchor}
                self.last_window = (self.revision, anchor, sid, copy.deepcopy(rows))

            if window and self.show_tools and self.active_plan_id in self.msg_index:
                plan = self.messages[self.msg_index[self.active_plan_id]]
                page["current_plan"] = {k: v for k, v in plan.items() if not k.startswith("_") and k != "translate_tool"}

            if self.engine == "openai":
                engine_label = f"OpenAI · {self.api_model}"
            elif self.engine == "anthropic":
                engine_label = f"Anthropic · {self.api_model}"
            else:
                engine_label = "选择翻译服务" if self.setup_required else f"本地 · {self.api_model}"

            needs_key = self.engine in ("openai", "anthropic") and not self.api_key
            config_error = cloud_host = ""
            if self.engine != "local":
                try:
                    cloud_host = cloud_endpoint(self.api_base, self.engine).netloc
                    if not self.api_model:
                        config_error = "请填写当前协议的模型名称"
                except RuntimeError as exc:
                    config_error = str(exc)
            return {
                "revision": self.revision,
                "instance": self.instance,
                "cloud_scope": self.cloud_scope,
                "manual_pause": self.manual_pause,
                "before": self.history_before,
                "history_loading": self.history_loading,
                "setup_required": self.setup_required,
                "engine": self.engine,
                "engine_label": self._redact(engine_label),
                "engine_ready": self.engine_ready and not needs_key and not config_error,
                "needs_api_key": needs_key,
                "loading": self.loading,
                "target_lang": self.target_label,
                "paused": self.paused,
                "show_thinking": self.show_thinking,
                "show_summary": self.show_summary,
                "show_tools": self.show_tools,
                "translate_images": self.translate_images,
                "translate_user": self.translate_user,
                "selected_session_id": self.selected_session_id,
                "active_session": {
                    "id": self.active_session["id"],
                    "title": self.active_session["title"],
                    "project": self.active_session["project"],
                    "mtime_ms": self.active_session["mtime_ms"],
                }
                if self.active_session
                else None,
                "sessions": list(self.sessions),
                **page,
                "confirming": self.acked_req_id != self.last_req_id,
                "cloud_host": self._redact(cloud_host),
                "failed_total": failed_total,
                "has_active_jobs": has_active_jobs,
                "error": self._redact(self.last_error or config_error),
            }

    def select_session(self, session_id: str, *, window=False) -> dict[str, Any]:
        sid = (session_id or "").strip()
        with self.lock:
            self._save_current_session_locked()
            self.revision += 1
            self.history_loading = False
            self._cancel_streams_locked()
            if self.engine != "local":
                self.paused = True
                self.cloud_session = ""
            self.cloud_scope = os.urandom(16).hex()
            self.selected_session_id = sid
            self.last_error = ""
            target_sid = sid or (self.sessions[0]["id"] if self.sessions else "")
            self.last_req_id += 1
            req_id = self.last_req_id
            restored_offset = self._restore_session_locked(target_sid) if target_sid else 0
            if not restored_offset:
                self.active_session = None
                self.delayed_results.clear()
                self.row_members = {}
                self.messages = []
                self.msg_index = {}
                self.active_plan_id = ""
                self.unmatched_plan = []
                self.active_offset = 0
                self.replaying_images = False
                self.history_before = 0
                self.loading = True
                self.generation += 1
        # 快照可先展示，待收到同版本的监听确认后再恢复翻译。
        self._send_watcher_cmd({"session_id": sid, "hint_session_id": target_sid, "show_tools": self.show_tools,
                                "guard": self.guard, "translate_images": self.translate_images,
                                "replay_from": self.history_before if self.replaying_images else None,
                                "translate_user": self.translate_user, "offset": restored_offset, "req_id": req_id})
        return self.get_state(window=window)

    def _hidden_locked(self, item: dict[str, Any]) -> bool:
        return (
            (item["role"] == "user" and not self.translate_user)
            or (item["kind"] == "summary" and self.show_tools)
            or (item["kind"] == "thinking" and not self.show_thinking)
            or (item["kind"] in TOOL_KINDS and not self.show_tools)
            or (item["kind"] == "image" and not self.translate_images)
        )

    def _refresh_visibility_locked(self) -> None:
        for item in self.messages:
            if item["role"] == "user" and not self.translate_user and item["kind"] == "text":
                item.update(translation="", status="skipped", error="")
                item.pop("_job", None)
                continue
            if item["status"] in ("pending", "skipped"):
                item["status"] = "skipped" if self._hidden_locked(item) else "pending"

    def set_options(self, args: dict[str, Any], *, window=False, service=None) -> dict[str, Any]:
        with self.lock:
            trigger = service is not None and self._switch_service_locked(service)
            self.revision += 1
            image_changed = any(k in args and args[k] != getattr(self, k) for k in ("translate_user", "translate_images"))
            if any(
                k in args and args[k] != getattr(self, k) for k in ("show_tools", "show_thinking", "translate_user", "translate_images")
            ):
                self.cloud_scope = os.urandom(16).hex()
                if self.cloud_guarded:
                    args = {**args, "paused": True}
            elif args.get("paused") is True:
                if not args.get("hidden"):
                    self.manual_pause = True
                self.cloud_scope = os.urandom(16).hex()
            if self.cloud_guarded and args.get("paused") is False:
                sid = (self.active_session or {}).get("id")
                if (not sid or args.get("cloud_session") != sid or self.last_req_id != self.acked_req_id
                        or args.get("cloud_scope") != self.cloud_scope or self.wait_for_ui):
                    args = {**args, "paused": True}
                else:
                    self.cloud_session = sid
                    self.cloud_until = time.monotonic() + 5
            if args.get("paused") is False:
                self.manual_pause = False
            tools_changed = "show_tools" in args and args["show_tools"] != self.show_tools
            for key in ("paused", "show_thinking", "show_tools", "translate_images", "translate_user"):
                if key in args and getattr(self, key) != args[key]:
                    setattr(self, key, args[key])
                    trigger = True
            if trigger:
                if "paused" in args:
                    self._interrupt_jobs_locked()
                else:
                    # 隐藏工具时不要打断正在翻译的正文。
                    for item in self.messages:
                        if item["status"] == "streaming" and self._hidden_locked(item):
                            item.pop("_job", None)
                            item["status"] = "skipped"
            if args.get("retry_errors"):
                if self.translate_images and self.active_session and self.watcher_proc and any(
                    m["kind"] == "image" and m["status"] == "error" and not m["source"] for m in self.messages
                ):
                    image_changed = True
                    self.messages = [m for m in self.messages if not (m["kind"] == "image" and m["status"] == "error" and not m["source"])]
                    self.msg_index = {m["id"]: i for i, m in enumerate(self.messages)}
                for m in self.messages:
                    if m["status"] == "error":
                        m["status"] = "pending"
                        m["error"] = ""
                        trigger = True
            anchor = args.get("anchor", "")
            if image_changed:
                # 当前页的边界图片被移除时，以后一条保留的消息作为同一页的边界。
                at = self.msg_index.get(anchor)
                if at is not None and self.messages[at]["kind"] == "image" and self._hidden_locked(self.messages[at]):
                    anchor = next((m["id"] for m in self.messages[at + 1:]
                                   if m["kind"] != "image" or not self._hidden_locked(m)), "")
                # 清除当前和已缓存会话里被禁用的原图。重新启用时从文件读取，避免常驻 Base64。
                for snapshot in self.session_cache.values():
                    rows = [m for m in snapshot["messages"] if m["kind"] != "image" or not self._hidden_locked(m)]
                    snapshot["messages"] = rows
                    snapshot["msg_index"] = {m["id"]: i for i, m in enumerate(rows)}
                    snapshot["replaying_images"] = self.translate_images
                self.messages = [m for m in self.messages if m["kind"] != "image" or not self._hidden_locked(m)]
                self.msg_index = {m["id"]: i for i, m in enumerate(self.messages)}
                self.last_window = None
                self.replaying_images = bool(self.translate_images and self.active_session and self.watcher_proc)
            self._refresh_visibility_locked()
            options = {"options_only": True, "show_tools": self.show_tools, "translate_images": self.translate_images,
                       "translate_user": self.translate_user, "req_id": self.last_req_id}
            if image_changed and self.replaying_images:
                options.update(replay_from=self.history_before, image_session=self.active_session["id"])
        if tools_changed or image_changed:
            self._send_watcher_cmd(options)
        if trigger:
            self.wake_translate.set()
        return self.get_state(window=window, anchor=anchor)

    def _reset_translations_locked(self):
        self.cache.clear()
        self.session_cache.clear()
        self._interrupt_jobs_locked()
        for m in self.messages:
            if m["kind"] in ("tool", "subagent") and not m.get("translate_tool"):
                m["status"] = "done"
                m["translation"] = m["source"]
            elif m["kind"] == "image":
                if m.get("source") or m.get("image_b64"):
                    m.update(status="skipped" if self._hidden_locked(m) else "pending", translation="", error="")
                continue
            elif m["kind"] not in ("wrap_up", "plan", "subagent") and not needs_translation(m["source"], self.target_en):
                m["status"] = "done"
                m["translation"] = m["source"]
            elif (
                (m["role"] == "user" and not self.translate_user)
                or (m["kind"] == "thinking" and not self.show_thinking)
                or (m["kind"] in TOOL_KINDS and not self.show_tools)
            ):
                m["status"] = "skipped"
                m["translation"] = ""
                m["structured_tr"] = None
            else:
                m["status"] = "pending"
                m["translation"] = ""
                m["structured_tr"] = None
                m["error"] = ""
        self._refresh_visibility_locked()

    def clear_cache(self, *, window=False, anchor="") -> dict[str, Any]:
        with self.lock:
            self.revision += 1
            self._reset_translations_locked()
        self.wake_translate.set()
        return self.get_state(window=window, anchor=anchor)


STATE: TranslatorState | None = None


def get_translator() -> TranslatorState:
    global STATE
    if STATE is None:
        # 先登记清理对象，再启动子进程，确保初始化期间收到退出信号也能回收。
        STATE = TranslatorState()
        # 等待浮窗恢复上次选择，避免在此之前将记录发往默认端口。
        STATE.wait_for_ui = True
        STATE.start()
    return STATE


def ok_json(payload: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def err_result(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name not in {tool["name"] for tool in TOOLS}:
        return err_result("unknown tool")
    st = get_translator()
    if name == "translator_service":
        if any(not isinstance(v, str) or len(v) > 512 for v in args.values()):
            return err_result("服务参数无效")
        try:
            return ok_json(st.service_request(args))
        except RuntimeError as exc:
            return err_result(str(exc))
    if name == "translator_get_state":
        anchor = args.get("anchor", "")
        if not isinstance(anchor, str) or type(args.get("revision", 0)) is not int:
            return err_result("invalid cursor")
        if "before" in args:
            return ok_json(st.load_earlier(args.get("history_session"), args["before"], window=True, anchor=anchor))
        return ok_json(st.get_state(args.get("session_id"), args.get("revision"), window=True,
                                    anchor=anchor, heartbeat=True))
    if name == "translator_select_session":
        return ok_json(st.select_session(str(args.get("session_id") or ""), window=True))
    if name == "translator_set_options":
        return ok_json(st.set_options(args, window=True))
    if not isinstance(args.get("anchor", ""), str):
        return err_result("invalid cursor")
    return ok_json(st.clear_cache(window=True, anchor=args.get("anchor", "")))


def answer(message: Any) -> dict[str, Any] | None:
    reply = {"jsonrpc": "2.0", "id": None}

    def failure(code: int, reason: str) -> dict[str, Any]:
        return {**reply, "error": {"code": code, "message": reason}}

    if (not isinstance(message, dict) or message.get("jsonrpc", "2.0") != "2.0"
            or not isinstance(message.get("method"), str)):
        return failure(-32600, "invalid request")
    if "id" not in message:
        return None
    request_id = message["id"]
    if request_id is not None and type(request_id) not in (int, str):
        return failure(-32600, "invalid request id")
    reply["id"] = request_id
    method = message["method"]
    params = message.get("params", {})
    if not isinstance(params, dict):
        return failure(-32602, "invalid params")
    try:
        if method == "initialize":
            supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            requested = params.get("protocolVersion", supported[0])
            get_translator()
            result = {
                "protocolVersion": requested if requested in supported else supported[-1],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "live-translator", "version": "0.6.2"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            args = params.get("arguments", {})
            name = params.get("name")
            if not isinstance(args, dict) or not isinstance(name, str):
                return failure(-32602, "invalid tool arguments")
            if name in ("translator_select_session", "translator_get_state"):
                sid = args.get("session_id", "" if name == "translator_get_state" else None)
                if not isinstance(sid, str) or len(sid) > 255 or sid != sid.strip():
                    return failure(-32602, "invalid session id")
            if "before" in args and (type(args["before"]) is not int or not isinstance(args.get("history_session"), str)):
                return failure(-32602, "invalid history cursor")
            if name == "translator_set_options" and any(
                type(v) is not (str if k in ("cloud_session", "cloud_scope", "anchor") else bool) for k, v in args.items()
            ):
                return failure(-32602, "invalid options")
            result = handle_tool_call(name, args)
        elif method == "ping":
            result = {}
        else:
            return failure(-32601, "method not found")
        return {**reply, "result": result}
    except Exception:
        return failure(-32603, "internal error")


def shutdown(signum, frame) -> None:
    raise SystemExit(0)


def close_translator() -> None:
    # EOF 可能与退出信号同时到达，统一在解释器退出时回收桥接进程。
    if STATE is None:
        return
    STATE.stop_event.set()
    STATE.probe_cancel.set()
    STATE.wake_translate.set()
    with STATE.lock:
        STATE._cancel_streams_locked()
    proc = STATE.watcher_proc
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if STATE.watch_thread.is_alive():
        STATE.watch_thread.join(timeout=2.5)


def main() -> None:
    atexit.register(close_translator)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        serve_requests()
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)


def serve_requests() -> None:
    for raw in sys.stdin.buffer:
        try:
            request = json.loads(raw)
            reply = answer(request)
            if reply is None:
                continue
            line = json.dumps(reply)
        except (ValueError, RecursionError):
            line = '{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"parse error"}}'
        except Exception:
            line = '{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"internal error"}}'
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
