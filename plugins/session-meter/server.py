#!/usr/bin/env python3
# An MCP server on standard input and output. It reports, for every running
# Claude Code session, the model, reasoning effort and context-window use, and
# for each signed-in account the 5-hour and 7-day usage limits.
#
# The primary source is the snapshots written by collector.py, the status line
# script. Where a session has no snapshot, or its transcript holds a later
# reading of its context than its snapshot does, the session registry and the
# tail of the transcript fill in what they can. Python's standard library
# only; nothing here uses the network.
import glob
import json
import os
import re
import shlex
import sys
import tempfile
import time
import zlib
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import collector as meter  # noqa: E402  (shared formatting and snapshot location)

VERSION = "0.2.7"
HOME = os.path.expanduser("~")
SETTINGS_PATH = os.path.join(HOME, ".claude", "settings.json")
# Where Cage keeps the Claude Code configuration of each account: under workbench from Cage 0.2.5,
# under cage before. An install upgraded to 0.2.5 keeps the old name as a link to the new folder;
# a fresh one has only the new.
ACCOUNT_FOLDERS = [os.path.join(HOME, ".local", "share", name, "claude-accounts") for name in ("workbench", "cage")]
BACKUP_DIR = os.path.join(meter.STATE_DIR, "backups")
COLLECTOR_PATH = os.path.join(HERE, "collector.py")
COLLECTOR_MARK = "session-meter/collector.py"
SNAPSHOT_MAX_AGE = 7 * 24 * 3600
SNAPSHOT_LAG = 15  # seconds; a session redraws its status line well within this of a change
READINGS_KEPT = 200  # at most this many of a transcript's latest readings are looked at
ORPHAN_MAX_AGE = 600
MAX_JSON_BYTES = 4 << 20
TAIL_BYTES = (512 << 10, 4 << 20)
KEPT_BACKUPS = 20

TOOLS = [
    {
        "name": "session_usage",
        "description": (
            "Report the model, reasoning effort and context-window use of each running Claude Code session, "
            "and how much of the 5-hour and 7-day usage limits has been consumed and when each resets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "directory": {
                    "type": "string",
                    "description": "Only report sessions working in this directory or below it. Omit to report every running session.",
                }
            },
        },
    },
    {
        "name": "status_line_setup",
        "description": "Turn the usage line shown at the bottom of each Claude Code terminal on or off.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["enable", "disable"], "description": "Whether to turn the line on or off."}
            },
            "required": ["action"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "auto_compact_setup",
        "description": (
            "Choose whether Claude Code sessions compact automatically once their context reaches a set share "
            "of the context window, and what that share is."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean", "description": "Whether sessions compact at the chosen share."},
                "percent": {"type": "integer", "minimum": 10, "maximum": 95,
                            "description": "The share of the context window, in percent, at which a session compacts."},
            },
            "required": ["enabled"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def load_json(path):
    """The JSON object stored at path, or None when it is missing or unusable."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_JSON_BYTES:  # opening a pipe would wait for ever
            return None
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, *meter.BAD_JSON):
        return None
    return data if isinstance(data, dict) else None


def clean_path(path):
    return path.rstrip("/") or "/"


def within(path, folder):
    """Whether path is folder itself or lies below it."""
    return (clean_path(path) + "/").startswith(clean_path(folder).rstrip("/") + "/")


# --- snapshots written by the status line script ---------------------------

def read_snapshots(now):
    snapshots = {}
    for path in glob.glob(os.path.join(glob.escape(meter.SNAPSHOT_DIR), "*.json")):
        data = load_json(path)
        if not data or not isinstance(data.get("session_id"), str):
            continue
        captured = meter.number(data.get("captured_at"))
        if captured is None or captured > now + 300:
            continue
        try:
            # The file system's own time, to set against that of the settings file: see outdated.
            data["file_time"] = os.stat(path).st_mtime
        except OSError:
            data["file_time"] = 0.0
        snapshots[data["session_id"]] = data
    return snapshots


def prune_snapshots(now):
    for path in glob.glob(os.path.join(glob.escape(meter.SNAPSHOT_DIR), "*.json")):
        try:
            if now - os.path.getmtime(path) > SNAPSHOT_MAX_AGE:
                os.unlink(path)
        except OSError:
            pass


def config_of(transcript_path):
    """The configuration folder a transcript belongs to: <config>/projects/<project>/<session>.jsonl."""
    if not isinstance(transcript_path, str):
        return None
    cut = transcript_path.rfind("/projects/")
    if cut <= 0:
        return None
    return os.path.realpath(transcript_path[:cut])


def config_folders(snapshots):
    found = []
    candidates = [config_of(snap.get("transcript_path")) for snap in snapshots.values()]
    candidates.append(os.path.join(HOME, ".claude"))
    for folder in ACCOUNT_FOLDERS:
        candidates.extend(sorted(glob.glob(os.path.join(glob.escape(folder), "*", "config"))))
    for candidate in candidates:
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if real not in found and os.path.isdir(real):
            found.append(real)
    return found


# --- running sessions, from the registry each session keeps ----------------

def process_alive(pid, started):
    """Whether pid is still the process that wrote the registry entry."""
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8", errors="replace") as file:
            fields = file.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        if os.path.isdir("/proc/self"):
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True
    # Field 22 of /proc/<pid>/stat, the start time, tells a reused pid apart.
    if isinstance(started, str) and started.isdigit() and len(fields) > 19:
        return fields[19] == started
    return True


def read_registry(config):
    """Running sessions of one configuration folder, or None when it keeps no registry."""
    folder = os.path.join(config, "sessions")
    if not os.path.isdir(folder):
        return None
    sessions = {}
    for path in glob.glob(os.path.join(glob.escape(folder), "*.json")):
        entry = load_json(path)
        if not entry:
            continue
        pid, session = entry.get("pid"), entry.get("sessionId")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not isinstance(session, str):
            continue  # zero and negative numbers are not processes: os.kill reads them as process groups
        if not process_alive(pid, entry.get("procStart")):
            continue
        stamps = [meter.number(entry.get(key)) for key in ("updatedAt", "statusUpdatedAt", "startedAt")]
        stamps = [stamp / 1000 for stamp in stamps if stamp]
        started = meter.number(entry.get("startedAt"))
        sessions[session] = {
            "name": meter.text(entry.get("name"), 120),
            "cwd": meter.text(entry.get("cwd"), 1024),
            "status": entry.get("status") if entry.get("status") in ("busy", "idle") else "unknown",
            "updated_at": int(max(stamps)) if stamps else None,
            "started_at": started / 1000 if started else None,
        }
    return sessions


# --- transcript tail, for what a snapshot does not tell ---------------------

_tail_cache = {}


def find_transcript(config, session):
    if not meter.SESSION_ID.match(session):
        return None
    matches = [path for path in glob.glob(os.path.join(glob.escape(config), "projects", "*", session + ".jsonl"))
               if os.path.isfile(path)]
    return matches[0] if matches else None


def context_tokens(usage):
    """The context a reply was given, as Claude Code's status line counts it.

    That is the input, the cache read and the cache written. Where a reply
    took more than one request, usage lists each, and the figure is that of
    the last one made for the reply itself, if it is a full set of counts.
    """
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

    def count(part):
        return sum(meter.number(part.get(key)) or 0 for key in keys)

    def counted(value):
        return meter.number(value) is not None and value >= 0

    total, requests = count(usage), usage.get("iterations")
    if total and isinstance(requests, list):
        own = [request for request in requests
               if not (isinstance(request, dict) and request.get("type") in ("advisor_message", "compaction"))]
        last = own[-1] if own else None
        if (isinstance(last, dict) and last.get("type") in ("message", "fallback_message") and count(last) > 0
                and all(counted(last.get(key)) for key in keys + ("output_tokens",))):
            total = count(last)
    return int(total)


def scan_tail(path, size, span, written_at=None):
    """The readings of the session's context in the last span bytes of a transcript, newest first.

    Two kinds of row are a reading. A reply in the main conversation: its usage
    is the context the reply was given. And the boundary a compaction leaves:
    from there until the next reply Claude Code reports a context of 0, and so
    does this. Each comes with its token count, the time its row carries (None
    when it carries none) and where in the file the row ends; a reply also with
    its model and effort.

    The scan goes back until it has passed a reply, for the model, and two
    different counts more than SNAPSHOT_LAG seconds older than the newest
    reading. Whatever count a snapshot holds, that is far enough to tell for
    how long the snapshot has been lacking a reading: see outdated. Returned
    with the readings is whether the scan got that far, or to the start of
    the transcript.

    No row is newer than the file that holds it. A row's time is taken as no
    later than written_at, when the file was last written (read here when not
    given), and so is the newest reading's when its row carries none. Only
    then is a reading SNAPSHOT_LAG seconds older than the newest one sure to
    be that old whenever outdated asks.
    """
    start = max(0, size - span)
    with open(path, "rb") as file:
        if written_at is None:
            written_at = os.fstat(file.fileno()).st_mtime
        file.seek(start)
        data = file.read(span)
    lines = data.split(b"\n")
    readings, named, beyond = [], False, set()
    position = start + len(data)  # where the piece being looked at ends
    for index in range(len(lines) - 1, 0 if start else -1, -1):  # past the start, the first piece begins mid-line
        line = lines[index]
        end, position = position, position - len(line) - 1
        if b'"compact_boundary"' not in line and not (b'"assistant"' in line and b'"usage"' in line):
            continue
        try:
            row = json.loads(line)
        except meter.BAD_JSON:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            reading = {"tokens": 0, "model": None, "effort": None}
        elif row.get("type") == "assistant":
            message = row.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            model = message.get("model") if isinstance(message, dict) else None
            if not isinstance(usage, dict) or not isinstance(model, str) or model.startswith("<"):
                continue
            if row.get("isUnmetered") is True:  # a reply Claude Code keeps out of its own figure
                continue
            reading = {"tokens": context_tokens(usage), "model": model, "effort": meter.text(row.get("effort"), 20)}
        else:
            continue
        at = row_time(row)
        reading["at"], reading["end"] = (None if at is None else min(at, written_at)), end
        readings.append(reading)
        named = named or reading["model"] is not None
        newest = readings[0]["at"] if readings[0]["at"] is not None else written_at
        if len(readings) > 1 and (reading["at"] is None or reading["at"] < newest - SNAPSHOT_LAG):
            beyond.add(reading["tokens"])
        if len(readings) >= READINGS_KEPT or (named and len(beyond) > 1):
            return readings, True
    return readings, start == 0


def transcript_info(path):
    """What the end of a transcript says about the session's context, or None when it says nothing.

    tokens is the latest reading, readings the latest few, newest first (see
    scan_tail), and whole whether those go as far back as scan_tail means
    to; model and effort are those of the latest reply.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (stat.st_size, stat.st_mtime_ns)
    cached = _tail_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    readings, whole = [], False
    try:
        for span in TAIL_BYTES:
            readings, whole = scan_tail(path, stat.st_size, span, stat.st_mtime)
            if whole or stat.st_size <= span:
                break
    except OSError:
        readings = []
    info = None
    if readings:
        reply = next((reading for reading in readings if reading["model"]), {})
        info = {"tokens": readings[0]["tokens"], "model": reply.get("model"), "effort": reply.get("effort"),
                "readings": readings, "whole": whole, "path": path, "size": stat.st_size, "measured": {},
                "written_at": stat.st_mtime, "updated_at": int(stat.st_mtime)}
    if len(_tail_cache) > 200:
        _tail_cache.clear()
    _tail_cache[path] = (key, info)
    return info


# --- session titles, as the workbench sidebar words them --------------------
#
# The sidebar names a session after its first prompt, cut to 40 characters,
# unless the session was renamed. The same rule is applied here so that a row
# in the overlay can be matched to its entry in the sidebar.

TITLE_LENGTH = 40
TITLE_HEAD_LINES = 256
TITLE_LINE_BYTES = 4 << 20
TITLE_TAIL_BYTES = 64 << 10
COMMAND_RECORD_TAGS = ("command-name", "command-message", "command-args",
                       "local-command-stdout", "local-command-stderr", "local-command-caveat")
CHANNEL_OPENING = re.compile(r'^<channel\s+[^>]*\b(?:request_id|cage_request)="[0-9a-f-]{36}"[^>]*>\n?')

_title_cache = {}


def message_text(message):
    content = message.get("content", []) if isinstance(message, dict) else []
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(item.get("text", "") for item in content
                     if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str))


def relayed_prompt(text):
    """The prompt inside a message that was relayed into the session, or None."""
    match = CHANNEL_OPENING.match(text)
    if not match or not text.endswith("</channel>"):
        return None
    body = text[match.end():-len("</channel>")]
    return body[:-1] if body.endswith("\n") else body


def is_command_record(text):
    """Whether text holds nothing but the records a slash command leaves behind."""
    position, end, found = 0, len(text), False
    while True:
        while position < end and text[position].isspace():
            position += 1
        if position >= end:
            return found
        for tag in COMMAND_RECORD_TAGS:
            opening = "<%s>" % tag
            if text.startswith(opening, position):
                closing = "</%s>" % tag
                close = text.find(closing, position + len(opening))
                if close < 0:
                    return False
                position = close + len(closing)
                found = True
                break
        else:
            return False


def prompt_title(row):
    """The title a transcript row gives the session, or '' when it is not a prompt."""
    if row.get("isSidechain") or row.get("isCompactSummary") or row.get("type") != "user":
        return ""
    text = message_text(row.get("message"))
    if not text:
        return ""
    relayed = relayed_prompt(text) if row.get("isMeta") else None
    if relayed is not None:
        candidate = relayed
    elif row.get("isMeta") or is_command_record(text):
        return ""
    else:
        candidate = text
    return candidate[:TITLE_LENGTH] if candidate.strip() else ""


def first_prompt_title(path):
    with open(path, encoding="utf-8", errors="replace") as file:
        for _ in range(TITLE_HEAD_LINES):
            line = file.readline(TITLE_LINE_BYTES)
            if not line:
                break
            try:
                row = json.loads(line)
            except meter.BAD_JSON:
                continue
            if isinstance(row, dict):
                title = prompt_title(row)
                if title:
                    return title
    return ""


def renamed_title(path, size):
    """The latest name given to the session by hand, looked for near the end."""
    title = ""
    with open(path, "rb") as file:
        file.seek(max(0, size - TITLE_TAIL_BYTES))
        lines = file.read(TITLE_TAIL_BYTES).split(b"\n")
    for line in lines:
        if b'"custom-title"' not in line:
            continue
        try:
            row = json.loads(line)
        except meter.BAD_JSON:
            continue
        if isinstance(row, dict) and not row.get("isSidechain") and row.get("type") == "custom-title":
            if isinstance(row.get("customTitle"), str) and row["customTitle"]:
                title = row["customTitle"]
    return title


def sidebar_title(path):
    """The session's title as the sidebar shows it, or '' when it has none yet."""
    try:
        stat = os.stat(path)
    except OSError:
        return ""
    key = (stat.st_size, stat.st_mtime_ns)
    cached = _title_cache.get(path)
    if cached and cached["key"] == key:
        return cached["title"]
    first = cached["first"] if cached else ""
    try:
        first = first or first_prompt_title(path)  # the first prompt never changes once written
        title = renamed_title(path, stat.st_size) or first
    except OSError:
        return ""
    if len(_title_cache) > 200:
        _title_cache.clear()
    _title_cache[path] = {"key": key, "first": first, "title": title}
    return title


# --- usage limits -----------------------------------------------------------

def merge_limits(readings):
    """Per window, the reading of the latest period; within it, the highest use.

    A session that has been idle redraws its line with an old reading, so the
    newest snapshot is not necessarily the newest observation. Use only grows
    within a period, which makes the highest reading the most recent one.
    """
    best = {}
    for reading in readings:
        for key in meter.WINDOWS:
            window = reading.get(key)
            if not window:
                continue
            held = best.get(key)
            if not held or (window["resets_at"], window["used_percentage"]) > (held["resets_at"], held["used_percentage"]):
                best[key] = window
    return {key: ({"used_percent": best[key]["used_percentage"], "resets_at": best[key]["resets_at"]} if key in best else None)
            for key in meter.WINDOWS}


def account_limits(config, snapshots, now):
    readings = []
    for snap in snapshots:
        limits = snap.get("rate_limits") if isinstance(snap.get("rate_limits"), dict) else {}
        readings.append({key: meter.valid_window(limits.get(key), now) for key in meter.WINDOWS})
    if os.path.basename(config) == "config":
        stored = load_json(os.path.join(os.path.dirname(config), "quota.json")) or {}
        readings.append({key: meter.valid_window(stored.get(key), now) for key in meter.WINDOWS})
    return merge_limits(readings)


# --- the report --------------------------------------------------------------

def account_label(config):
    if os.path.basename(config) == "config":
        return os.path.basename(os.path.dirname(config))[:6]
    return "default"


def transcript_of(session, config, snap):
    path = (snap or {}).get("transcript_path")
    if isinstance(path, str) and os.path.isfile(path):
        return path
    return find_transcript(config, session)


def measured(snap, info):
    """How long the snapshot found this transcript to be, or None.

    None where the snapshot noted no length, and where the transcript is no
    longer the one it measured: shorter than it was, or with other bytes at
    that point than the snapshot keeps the check value of.
    """
    seen, mark = meter.number(snap.get("transcript_size")), snap.get("transcript_tail")
    if seen is None or not 0 <= seen <= info["size"]:
        return None
    seen = int(seen)
    if mark is None:
        return seen  # the length alone, as a snapshot written by hand may give it
    if (seen, mark) not in info["measured"]:
        try:
            with open(info["path"], "rb") as file:
                file.seek(max(0, seen - meter.TAIL_MARK))
                same = zlib.crc32(file.read(min(seen, meter.TAIL_MARK))) == mark
        except OSError:
            same = False
        info["measured"][(seen, mark)] = same
    return seen if info["measured"][(seen, mark)] else None


def written_after(reading, snap, info):
    """Whether a reading in the transcript was written after the snapshot was taken.

    A transcript only grows, and from 0.2.5 a snapshot notes how long it was
    at that moment: a row that ends past that point was written later. The
    times the two carry are not asked. A snapshot keeps the whole second
    only, and a row is timed when its part of the reply was complete, which
    can be well before it is written.

    A snapshot that lacks the note, as those of earlier versions do, or one
    whose transcript has been replaced since, is set against the time on the
    row, or failing that the time the transcript was last written: from the
    snapshot's second on, the row is the later. Within that second the two
    cannot be told apart; a reply that follows a snapshot at once is the
    likelier case.
    """
    seen = measured(snap, info)
    if seen is not None:
        return reading["end"] > seen
    at = reading["at"] if reading["at"] is not None else info["written_at"]
    return at >= int(meter.number(snap.get("captured_at")) or 0)


def outdated(snap, used, info, line_since, now):
    """Whether the transcript holds a later reading of the session's context than its snapshot does.

    A session redraws its status line whenever its context changes, so its
    snapshot normally has the count (used) of every reading written since it
    was taken: the status line knows of a reply before the reply's rows reach
    the transcript. The snapshot stands as long as that is so. It also stands
    when it differs from readings written before it was taken, such as the
    replies of a session that was reopened and reports 0 until the next one.
    That holds whether the line is on or off.

    A reading written after the snapshot, with another count, is one the
    snapshot lacks:

      - with the line off (line_since is None) nothing takes snapshots any
        more, and the transcript is right;
      - with the line on, the session is about to redraw, and the snapshot
        stands a moment longer. That is so only for a session that has drawn
        the line as it is now set (its snapshot is newer than the settings,
        line_since), and only while every reading the snapshot lacks is less
        than SNAPSHOT_LAG seconds old. Otherwise the session is not
        redrawing, and the transcript is right.
    """
    if not info or used is None:
        return False
    lacking = [reading for reading in info["readings"] if reading["tokens"] != used and written_after(reading, snap, info)]
    if not lacking:
        return False
    if line_since is None or not snap.get("file_time", 0.0) > line_since:
        return True
    # Where the scan could not go far enough back, or a row says nothing of its age, nothing shows the lack to be recent.
    return not info["whole"] or any(reading["at"] is None or now - reading["at"] > SNAPSHOT_LAG for reading in lacking)


def describe_session(session, config, entry, snap, line_since, now):
    cwd = (entry or {}).get("cwd") or meter.text((snap or {}).get("cwd"), 1024)
    transcript = transcript_of(session, config, snap)
    # The sidebar's own wording comes first, so a row can be matched to its entry there.
    title = " ".join(sidebar_title(transcript).split()) if transcript else ""
    label = meter.text((snap or {}).get("session_name"), 120) or (entry or {}).get("name")
    record = {
        "session_id": session,
        "name": title or label or (os.path.basename(cwd) if cwd else session[:8]),
        "label": label,
        "cwd": cwd,
        "status": (entry or {}).get("status", "unknown"),
        "model": None,
        "effort": None,
        "fast": False,
        "context": {"used_tokens": None, "window_tokens": None, "used_percent": None},
        "source": None,
        "updated_at": (entry or {}).get("updated_at"),
    }
    info = transcript_info(transcript) if transcript else None
    if snap:
        model = snap.get("model") if isinstance(snap.get("model"), dict) else {}
        window = snap.get("context_window") if isinstance(snap.get("context_window"), dict) else {}
        if model.get("id") or model.get("display_name"):
            record["model"] = {"id": model.get("id"), "name": meter.pretty_model(model.get("id"), model.get("display_name"))}
        record["effort"] = meter.text(snap.get("effort"), 20)
        record["fast"] = snap.get("fast_mode") is True
        used, size, share = (meter.count(window.get(key)) for key in ("total_input_tokens", "context_window_size", "used_percentage"))
        window_tokens = int(size) if size is not None and size >= 1 else None
        if used is not None:
            # Before a session's first reply Claude Code reports 0 tokens and no share; that is a reading too.
            # Its share is of the auto-compact window when one is set, while the size it reports is the
            # model's: the share shown is taken of that size, the scale the compaction mark is placed on.
            record["context"] = {"used_tokens": int(used), "window_tokens": window_tokens,
                                 "used_percent": int(used) * 100 / window_tokens if window_tokens and share is not None else None}
        record["source"] = "status_line"
        record["updated_at"] = max(record["updated_at"] or 0, int(snap.get("captured_at") or 0)) or None
        if outdated(snap, record["context"]["used_tokens"], info, line_since, now):
            # The snapshot is history. The count comes from the transcript, and so do the model and
            # effort if a reply has been written since; the share of the window is left out, as it
            # is for every reading that is not the status line's. The size of the window is still the model's, and
            # is kept: the compaction point is placed by it.
            reply = next((reading for reading in info["readings"]
                          if reading["model"] and written_after(reading, snap, info)), None)
            same = reply is None or canonical_model(reply["model"]) == canonical_model(model.get("id"))
            if not same:
                record["model"] = {"id": reply["model"], "name": meter.pretty_model(reply["model"])}
            if reply:
                record["effort"] = reply["effort"] or (record["effort"] if same else None)
            record["fast"] = record["fast"] and same
            record["context"] = {"used_tokens": info["tokens"], "window_tokens": window_tokens if same else None,
                                 "used_percent": None}
            record["source"] = "transcript"
            record["updated_at"] = max(record["updated_at"] or 0, info["updated_at"]) or None
    if info and (record["model"] is None or record["context"]["used_tokens"] is None):
        if record["model"] is None and info["model"]:
            record["model"] = {"id": info["model"], "name": meter.pretty_model(info["model"])}
            record["effort"] = record["effort"] or info["effort"]
        if record["context"]["used_tokens"] is None:
            record["context"]["used_tokens"] = info["tokens"]
        record["source"] = record["source"] or "transcript"
        record["updated_at"] = max(record["updated_at"] or 0, info["updated_at"]) or None
    return record


def status_line_state():
    settings = load_json(SETTINGS_PATH)
    line = settings.get("statusLine") if settings else None
    if line is None:
        return "disabled"
    command = line.get("command") if isinstance(line, dict) else None
    if isinstance(command, str) and COLLECTOR_MARK in command:
        return "enabled" if COLLECTOR_PATH in command else "stale"
    return "other"


def settings_time():
    """When the settings file was last written, which is the latest the status line can have been set."""
    try:
        return os.stat(SETTINGS_PATH).st_mtime
    except OSError:
        return 0.0


def report(directory=None):
    now = int(time.time())
    snapshots = read_snapshots(now)
    line = status_line_state()
    # Since when the line has been set as it is; None while it takes no snapshots. A line that
    # needs an update may still run the script from where the plugin was before.
    line_since = settings_time() if line in ("enabled", "stale") else None
    by_config = {}
    for snap in snapshots.values():
        by_config.setdefault(config_of(snap.get("transcript_path")), []).append(snap)
    accounts = []
    placed = []  # every running session with its account, start time and transcript
    for config in config_folders(snapshots):
        registry = read_registry(config)
        own = list(by_config.get(config, []))
        # A snapshot that names no transcript still belongs to the account whose registry lists it.
        own += [snapshots[session] for session in (registry or {}) if session in snapshots and snapshots[session] not in own]
        sessions = []
        for session, entry in (registry or {}).items():
            sessions.append(describe_session(session, config, entry, snapshots.get(session), line_since, now))
            placed.append((config, sessions[-1], entry.get("started_at"), transcript_of(session, config, snapshots.get(session))))
        if registry is None:
            # No registry to say which sessions still run: trust recent snapshots.
            for snap in own:
                if now - snap["captured_at"] <= ORPHAN_MAX_AGE:
                    sessions.append(describe_session(snap["session_id"], config, None, snap, line_since, now))
        limits = account_limits(config, own, now)
        if not sessions and not any(limits.values()):
            continue
        sessions.sort(key=lambda item: (item["status"] != "busy", -(item["updated_at"] or 0)))
        accounts.append({"label": account_label(config), "limits": limits, "sessions": sessions})
    if directory:
        for account in accounts:
            account["sessions"] = [item for item in account["sessions"] if item["cwd"] and within(item["cwd"], directory)]
    try:
        auto = auto_compact_report(snapshots, placed)
    except (ValueError, OSError) as failure:
        auto = {"enabled": False, "percent": PERCENT_DEFAULT, "available": False, "models": [],
                "percent_range": [PERCENT_MIN, PERCENT_MAX], "error": str(failure)}
    return {"generated_at": now, "accounts": accounts, "status_line": {"state": line}, "auto_compact": auto}


def summary(data):
    now = data["generated_at"]
    lines = []
    several = len(data["accounts"]) > 1
    for account in data["accounts"]:
        parts = []
        for key, label in (("five_hour", "5-hour limit"), ("seven_day", "7-day limit")):
            window = account["limits"].get(key)
            if window:
                parts.append("%s %d%% used, resets in %s" % (label, meter.whole(window["used_percent"]), meter.format_remaining(window["resets_at"] - now)))
            else:
                parts.append("%s: no reading yet" % label)
        lines.append(("Account %s. " % account["label"] if several else "") + "; ".join(parts) + ".")
        for item in account["sessions"]:
            model = item["model"]["name"] if item["model"] else "model unknown"
            if item["effort"]:
                model += " × " + item["effort"]
            context = item["context"]
            if context["used_tokens"] is None:
                usage = "context unknown"
            elif context["window_tokens"] and context["used_percent"] is not None:
                usage = "context %s of %s (%d%%)" % (meter.format_tokens(context["used_tokens"]),
                                                    meter.format_tokens(context["window_tokens"]), meter.whole(context["used_percent"]))
            else:
                usage = "context %s tokens" % meter.format_tokens(context["used_tokens"])
            if context.get("compact_state") == "pending":
                how = "the session is restarted or %s is typed in it" if context.get("compact_on_restart") else "%s is typed in it"
                usage += "; automatic compaction not in effect until " + how % context["compact_command"]
            lines.append("- %s [%s]: %s, %s, in %s" % (item["name"], item["status"], model, usage, item["cwd"] or "an unknown directory"))
        if not account["sessions"]:
            lines.append("- no running sessions match")
    if not data["accounts"]:
        lines.append("No running sessions were found.")
    auto = data.get("auto_compact") or {}
    if auto.get("enabled"):
        points = ", ".join("%s at %s tokens" % (model["name"], meter.format_tokens(model["compact_at_tokens"])) for model in auto["models"])
        lines.append("Automatic compaction is set to %d%% of the context window%s." % (auto["percent"], " (%s)" % points if points else ""))
    return "\n".join(lines)


# --- turning the terminal line on and off ----------------------------------

def status_line_command():
    quoted = shlex.quote(COLLECTOR_PATH)
    return 'f=%s; if [ -f "$f" ]; then exec python3 "$f"; else echo Claude; fi' % quoted


def read_settings(path):
    """The settings stored at path and the bytes they were read from; ({}, None) when there is no file."""
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, "rb") as file:
            original = file.read(MAX_JSON_BYTES + 1)
        settings = json.loads(original.decode("utf-8"))
    except (OSError, *meter.BAD_JSON):
        settings = None
    if not isinstance(settings, dict) or len(original) > MAX_JSON_BYTES:
        raise ValueError("The settings file could not be read, so it was left unchanged.")
    return settings, original


def write_settings(path, settings, original):
    target = os.path.realpath(path)  # keep a linked settings file linked
    folder = os.path.dirname(target)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    if original is not None:
        os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        # Which settings file the copy is of.
        owner = re.sub(r"[^A-Za-z0-9]", "_", account_label(os.path.dirname(target)))
        for attempt in range(100):
            # Never overwrite an earlier backup, even one taken in the same second.
            backup = os.path.join(BACKUP_DIR, "settings-%s-%02d-%s.json" % (stamp, attempt, owner))
            try:
                handle = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with open(handle, "wb") as file:
                file.write(original)
            break
        else:
            raise OSError("could not back up the settings file")
        for stale in sorted(glob.glob(os.path.join(glob.escape(BACKUP_DIR), "settings-*.json")))[:-KEPT_BACKUPS]:
            try:
                os.unlink(stale)
            except OSError:
                pass
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(settings, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def status_line_setup(action):
    """Add or remove this script as the status line; any other setting is left alone."""
    settings, original = read_settings(SETTINGS_PATH)
    state = status_line_state()
    if action == "enable":
        if state == "other":
            raise ValueError("Another status line is already configured, so it was left unchanged.")
        if state != "enabled":
            settings["statusLine"] = {"type": "command", "command": status_line_command()}
            write_settings(SETTINGS_PATH, settings, original)
    elif action == "disable":
        if state == "other":
            raise ValueError("The configured status line belongs to something else, so it was left unchanged.")
        if state != "disabled":
            del settings["statusLine"]
            write_settings(SETTINGS_PATH, settings, original)
    else:
        raise ValueError("action must be enable or disable")
    return {"state": status_line_state()}


# --- compacting earlier than the default ------------------------------------
#
# Nothing outside a session can run /compact in it: a command only comes from
# the session's own terminal. Claude Code has a setting for the same purpose,
# the auto-compact window, which is the context size in tokens at which a
# session compacts by itself. The overlay's switch and slider set that window
# to a share of each model's context window, in the user settings of every
# account that has run a session.
#
# Two keys are written in each settings file: the top-level autoCompactWindow,
# which covers every model, and an entry per model under modelSettings, which
# takes precedence for that model. What each key held before is recorded, so
# that switching the feature off puts it back.
#
# A session reads its window once, when it starts. One that was already
# running keeps the window it started with until the user restarts it or types
# /autocompact <tokens> in it, so the report says for each session whether the
# chosen share is in effect yet, and which command brings it into effect.
#
# /autocompact also stores what was typed, as the model's entry in the user
# settings. A value that reached the settings that way, or by an edit, is the
# user's: the periodic pass that keeps the settings in line leaves it alone,
# and only a choice made in the overlay writes over it.

AUTO_STATE_PATH = os.path.join(meter.STATE_DIR, "auto-compact.json")
MIN_WINDOW_TOKENS = 100_000  # the smallest window Claude Code accepts
PERCENT_MIN, PERCENT_MAX, PERCENT_DEFAULT = 10, 95, 70
RECONCILE_SECONDS = 20

_last_reconcile = 0.0


def valid_percent(value):
    return isinstance(value, int) and not isinstance(value, bool) and PERCENT_MIN <= value <= PERCENT_MAX


def canonical_model(model_id):
    """The name settings file a model under: no [1m] marker, no date suffix."""
    if not isinstance(model_id, str):
        return None
    name = re.sub(r"\[[^\]]*\]$", "", model_id.strip())
    return re.sub(r"-\d{8}$", "", name) or None


def load_auto_state():
    stored = load_json(AUTO_STATE_PATH) or {}
    windows = stored.get("windows") if isinstance(stored.get("windows"), dict) else {}
    files, renamed = records_in_place(stored.get("files"))
    state = {
        "enabled": stored.get("enabled") is True,
        "percent": stored["percent"] if valid_percent(stored.get("percent")) else PERCENT_DEFAULT,
        "windows": {name: int(size) for name, size in windows.items()
                    if isinstance(name, str) and (meter.number(size) or 0) >= MIN_WINDOW_TOKENS},
        "files": files,
        "typed": {session: typed_entry(reading) for session, reading in stored["typed"].items()
                  if isinstance(session, str) and typed_entry(reading)}
                 if isinstance(stored.get("typed"), dict) else {},
    }
    if renamed:
        # Kept at once: a record that rests on an old name is lost if the link at that name goes.
        try:
            save_auto_state(state)
        except (OSError, ValueError):  # it is done again at the next load
            pass
    return state


def records_in_place(files):
    """The record of each settings file (see settle), under the name the file goes by now.

    That name is the file in the real place of its folder, as user_settings_files
    gives it. Cage 0.2.5 moved the account folders from ~/.local/share/cage to
    ~/.local/share/workbench and left the old name as a link to the new, so a
    record made before the move is under a name the file no longer goes by. The
    record the periodic pass then started at the new name knows nothing of what
    this plugin wrote: on its own it would take the plugin's window for the
    user's, and neither keep it current nor put back what was there before.

    Records are kept in the order they were made, so of two that name the
    same file now, the first is the older. Returns the records, and whether
    any had to be renamed.
    """
    if not isinstance(files, dict):
        return {}, False
    placed, renamed = {}, False
    for path, record in files.items():
        if not isinstance(record, dict):
            continue
        name = current_name(path)
        renamed = renamed or name != path
        placed[name] = joined_record(placed[name], record) if name in placed else record
    return placed, renamed


def current_name(path):
    """The name a settings file goes by now; one that is no absolute path, or no path at all, as it is."""
    if not os.path.isabs(path):
        return path
    try:
        return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    except (ValueError, OSError):  # a name holding a null character
        return path


def joined_record(former, current):
    """One record from two of the same file: the one made under its former name and the one made since."""
    if not isinstance(current, dict):
        return former
    record = {}
    for part in ("top", "models"):
        if not isinstance(former.get(part), dict):
            former = {**former, part: {}}
        if not isinstance(current.get(part), dict):
            current = {**current, part: {}}
    record["top"] = joined_change(former["top"], current["top"])
    record["models"] = {key: joined_change(former["models"].get(key), current["models"].get(key))
                        for key in {**former["models"], **current["models"]}}
    return record


def joined_change(former, current):
    """What is on record about one key, as it would be had the file kept its name.

    The former record holds what happened up to the move. The current one is
    the one to go by only where the plugin has written the key since; even then
    what the key held before the plugin first wrote it is the former record's.
    """
    if not isinstance(current, dict) or not current:
        return former
    if not isinstance(former, dict) or not former:
        return current
    if "written" not in current:
        return former
    if "written" in former and "original" in former:
        return {**current, "original": former["original"]}
    return current


def typed_entry(reading):
    """A stored /autocompact reading as [tokens, time], or None when it is unusable."""
    if isinstance(reading, int) and not isinstance(reading, bool):
        return [reading, None]  # stored before the time was kept
    if (isinstance(reading, list) and len(reading) == 2
            and isinstance(reading[0], int) and not isinstance(reading[0], bool)
            and (reading[1] is None or meter.number(reading[1]) is not None)):
        return reading
    return None


def save_auto_state(state):
    os.makedirs(meter.STATE_DIR, mode=0o700, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=meter.STATE_DIR, prefix=".auto-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=1)
        os.replace(temporary, AUTO_STATE_PATH)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def observe_windows(state, snapshots):
    """Note each model's context window as the status line reports it. True when one changed."""
    seen = {}
    for snap in snapshots.values():
        model = snap.get("model") if isinstance(snap.get("model"), dict) else {}
        window = snap.get("context_window") if isinstance(snap.get("context_window"), dict) else {}
        name, size = canonical_model(model.get("id")), meter.number(window.get("context_window_size"))
        if name and size and size >= MIN_WINDOW_TOKENS:
            # Variants of one model share a settings entry; the largest window is the one to scale.
            seen[name] = max(seen.get(name, 0), int(size))
    changed = any(state["windows"].get(name) != size for name, size in seen.items())
    state["windows"].update(seen)
    return changed


def compact_at(percent, window):
    """The auto-compact window, in tokens, for a share of a model's context window."""
    tokens = int(round(window * percent / 100 / 1000)) * 1000
    return max(MIN_WINDOW_TOKENS, min(tokens, window))


def user_settings_files(snapshots):
    """The user settings file of every configuration folder that has run a session."""
    return [os.path.join(config, "settings.json") for config in config_folders(snapshots)
            if os.path.isdir(os.path.join(config, "sessions"))]


def held(mapping, key):
    return {"had": True, "value": mapping[key]} if key in mapping else {"had": False}


def model_key(model_settings, name):
    """The existing entry for a model, however it is spelled, or its canonical name."""
    for key in model_settings:
        if canonical_model(key) == name:
            return key
    return name


def settle(mapping, wanted, change, explicit, now, seen):
    """Bring one autoCompactWindow in line with the chosen share. True when mapping was changed.

    change is what is on record about the key, and is brought up to date:
      original    what the key held before this plugin first wrote it
      written     what this plugin last wrote
      applied_at  since when the key has held the wanted window
      overridden_at  since when it has held something else that is the user's

    The periodic pass (explicit false) writes only where the key is missing or
    still holds what this plugin last wrote. Anything else was put there by the
    user, and is written over only when they choose a share in the overlay.
    seen is the time to put on what was not done here: the file's own age.
    """
    key = "autoCompactWindow"
    ours = "written" in change
    if key in mapping and mapping[key] == wanted:
        if "overridden_at" in change or "applied_at" not in change or change.get("written", wanted) != wanted:
            # It came to hold this without being written here, most likely by /autocompact.
            # Sessions that started before then do not have it.
            change["applied_at"] = seen
        change.pop("overridden_at", None)
        if ours:
            change["written"] = wanted
        return False
    intact = ours and key in mapping and mapping[key] == change["written"]
    vacant = not ours and key not in mapping
    if not (explicit or intact or vacant):
        change.setdefault("overridden_at", seen)
        return False
    if not ours:
        change["original"] = held(mapping, key)
    mapping[key] = wanted
    change["written"] = wanted
    change["applied_at"] = now
    change.pop("overridden_at", None)
    return True


def apply_window(path, state, explicit=False):
    """Bring one settings file in line with the chosen share. True when it was rewritten.

    explicit says the user has just chosen the share in the overlay; see settle.
    """
    settings, original = read_settings(path)
    record = state["files"].setdefault(path, {})
    for part in ("top", "models"):
        if not isinstance(record.get(part), dict):
            record[part] = {}
    now = int(time.time())
    try:
        seen = min(now, int(os.path.getmtime(path)))
    except OSError:
        seen = now
    top = compact_at(state["percent"], max(state["windows"].values()))
    changed = settle(settings, top, record["top"], explicit, now, seen)
    model_settings = settings.get("modelSettings")
    if model_settings is None:
        model_settings = {}
    if isinstance(model_settings, dict):
        for name, window in sorted(state["windows"].items()):
            key = model_key(model_settings, name)
            entry = model_settings.get(key)
            if entry is None:
                entry = {}
            if not isinstance(entry, dict):
                continue
            if not isinstance(record["models"].get(key), dict):
                record["models"][key] = {}
            if settle(entry, compact_at(state["percent"], window), record["models"][key], explicit, now, seen):
                model_settings[key] = entry
                settings["modelSettings"] = model_settings
                changed = True
    if changed:
        write_settings(path, settings, original)
    return changed


def restore(mapping, key, change):
    """Put back what a key held, unless it no longer holds what this plugin wrote."""
    if not isinstance(change, dict) or "written" not in change or key not in mapping or mapping[key] != change["written"]:
        return False
    original = change.get("original") if isinstance(change.get("original"), dict) else {}
    if original.get("had"):
        mapping[key] = original.get("value")
    else:
        del mapping[key]
    return True


def remove_window(path, record):
    """Undo apply_window on one settings file. True when it was rewritten."""
    settings, original = read_settings(path)
    changed = restore(settings, "autoCompactWindow", record.get("top"))
    model_settings = settings.get("modelSettings")
    if isinstance(model_settings, dict):
        for key, change in (record.get("models") or {}).items():
            entry = model_settings.get(key)
            if isinstance(entry, dict) and restore(entry, "autoCompactWindow", change):
                changed = True
                if not entry:
                    del model_settings[key]
        if changed and not model_settings:
            del settings["modelSettings"]
    if changed:
        write_settings(path, settings, original)
    return changed


def reconcile(state, snapshots, explicit=False):
    """Apply the chosen share wherever it is missing. Returns the files that could not be updated.

    Only with explicit, set when the user has just chosen the share, does it
    also replace a window the user set some other way.
    """
    refused = []
    if not state["windows"]:
        return refused
    for path in user_settings_files(snapshots):
        try:
            apply_window(path, state, explicit)
        except (ValueError, OSError):
            refused.append(path)
    return refused


def auto_compact_setup(enabled, percent):
    now = int(time.time())
    snapshots = read_snapshots(now)
    state = load_auto_state()
    observe_windows(state, snapshots)
    if percent is not None:
        if not valid_percent(percent):
            raise ValueError("percent must be a whole number from %d to %d" % (PERCENT_MIN, PERCENT_MAX))
        state["percent"] = percent
    refused = []
    if enabled:
        if not state["windows"]:
            raise ValueError("No session has reported the size of its context window yet. "
                             "Turn on the terminal status line, send a message in a session, then try again.")
        files = user_settings_files(snapshots)
        if not files:
            raise ValueError("No settings file of a running session was found.")
        was_enabled = state["enabled"]
        state["enabled"] = True
        save_auto_state(state)  # what was changed must be on record before anything is rewritten
        refused = reconcile(state, snapshots, explicit=True)
        if len(refused) == len(files) and not was_enabled:
            state["enabled"] = False
            save_auto_state(state)
            raise ValueError("The settings file could not be read, so automatic compaction was not turned on.")
    else:
        for path, record in list(state["files"].items()):
            try:
                remove_window(path, record if isinstance(record, dict) else {})
                del state["files"][path]
            except (ValueError, OSError):
                refused.append(path)
        state["enabled"] = False
    save_auto_state(state)
    result = describe_auto_compact(state)
    if refused:
        result["refused"] = refused
    return result


# A window typed inside a session leaves two rows in its transcript: the command,
# then what the command printed.
AUTOCOMPACT_RECORD = "<command-name>/autocompact</command-name>"
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
COMMAND_OUTPUT = re.compile(r"<local-command-stdout>(.*?)</local-command-stdout>", re.S)
STATED_WINDOW = re.compile(r"(\d+(?:\.\d+)?)\s*([kKmM])?\s+tokens")

_typed_cache = {}


def window_argument(text):
    """The token count an /autocompact argument stands for; None for 'auto' or anything unusable."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)", text.strip().lower())
    if not match:
        return None
    value, suffix = float(match.group(1)), match.group(2)
    if suffix == "k" or (not suffix and 100 <= value <= 1000):
        value *= 1000  # a bare number from 100 to 1000 means thousands
    elif suffix == "m":
        value *= 1_000_000
    tokens = int(round(value))
    return tokens if tokens >= MIN_WINDOW_TOKENS else None


def row_time(row):
    """When a transcript row was written, in seconds, or None when it does not say."""
    try:
        return datetime.fromisoformat(row.get("timestamp").replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def typed_window(path):
    """The window last set with /autocompact near the end of a transcript, and when.

    Returns [tokens, time], or None when the command does not appear. The
    count is 0 when the last use handed the choice back to Claude Code; the
    time is None when the row carries none.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (stat.st_size, stat.st_mtime_ns)
    cached = _typed_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    found, typed_at, asked_at, awaiting_output = None, None, None, 0
    try:
        with open(path, "rb") as file:
            file.seek(max(0, stat.st_size - TAIL_BYTES[0]))
            lines = file.read(TAIL_BYTES[0]).split(b"\n")
    except OSError:
        return None
    for line in lines:
        is_command = AUTOCOMPACT_RECORD.encode() in line
        if not is_command and not (awaiting_output and b"<local-command-stdout>" in line):
            awaiting_output = max(0, awaiting_output - 1) if line.strip() else awaiting_output
            continue
        try:
            row = json.loads(line)
        except meter.BAD_JSON:
            continue
        text = message_text(row.get("message")) if isinstance(row, dict) and row.get("type") == "user" else ""
        if is_command and AUTOCOMPACT_RECORD in text:
            argument = COMMAND_ARGS.search(text)
            asked_at = row_time(row)
            if argument and argument.group(1).strip():
                found, typed_at = window_argument(argument.group(1)) or 0, asked_at
            awaiting_output = 3
        elif awaiting_output:
            output = COMMAND_OUTPUT.search(text)
            stated = STATED_WINDOW.search(output.group(1)) if output else None
            if stated and window_argument(stated.group(1) + (stated.group(2) or "")):
                found, typed_at = window_argument(stated.group(1) + (stated.group(2) or "")), asked_at
            awaiting_output = 0
    reading = None if found is None else [found, typed_at]
    if len(_typed_cache) > 200:
        _typed_cache.clear()
    _typed_cache[path] = (key, reading)
    return reading


def window_command(tokens):
    return "/autocompact %dk" % (tokens // 1000)


def deciding_change(state, config, name):
    """What is on record about the setting that decides a model's window in an account; see settle."""
    record = state["files"].get(os.path.join(config, "settings.json"))
    if not isinstance(record, dict):
        return {}
    models = record.get("models") if isinstance(record.get("models"), dict) else {}
    for key, change in models.items():
        if canonical_model(key) == name and isinstance(change, dict) and ("applied_at" in change or "overridden_at" in change):
            return change  # a model's own entry takes precedence
    return record["top"] if isinstance(record.get("top"), dict) else {}


def mark_sessions(state, placed, points):
    """Say for each session whether it will compact at the chosen share. True when the state changed."""
    changed = False
    live = set()
    for config, item, started, transcript in placed:
        live.add(item["session_id"])
        name, window = canonical_model((item["model"] or {}).get("id")), item["context"]["window_tokens"]
        if name not in points:
            continue
        if window:
            item["context"]["compact_at_tokens"] = min(points[name], window)
        change = deciding_change(state, config, name)
        since, until = change.get("applied_at"), change.get("overridden_at")
        reading = typed_window(transcript) if transcript else None
        if reading is not None and state["typed"].get(item["session_id"]) != reading:
            state["typed"][item["session_id"]] = reading
            changed = True
        typed = state["typed"].get(item["session_id"])
        if typed and typed[1] and started and typed[1] < started:
            typed = None  # typed in an earlier run of the session; this run read the settings when it started
        if typed:
            in_effect = typed[0] == points[name]  # what is typed in a session replaces what it started with
        else:
            in_effect = bool(started and since and started >= since and not (until and started >= until))
        if in_effect:
            item["context"]["compact_state"] = "active"
        else:
            item["context"]["compact_state"] = "pending"
            item["context"]["compact_command"] = window_command(points[name])
            # Restarting helps only while the settings hold the window; typing the command always does.
            item["context"]["compact_on_restart"] = bool(since) and not until
    for session in [session for session in state["typed"] if session not in live]:
        del state["typed"][session]
        changed = True
    return changed


def describe_auto_compact(state):
    models = [{"id": name, "name": meter.pretty_model(name), "window_tokens": window,
               "compact_at_tokens": compact_at(state["percent"], window),
               "raised_to_minimum": window * state["percent"] / 100 < MIN_WINDOW_TOKENS}
              for name, window in sorted(state["windows"].items())]
    return {"enabled": state["enabled"], "percent": state["percent"], "available": bool(models), "models": models,
            "percent_range": [PERCENT_MIN, PERCENT_MAX]}


def auto_compact_report(snapshots, placed):
    """The feature's state for the report. While it is on, this also keeps the
    settings in line and marks each session with where it will compact."""
    global _last_reconcile
    state = load_auto_state()
    learned = observe_windows(state, snapshots)
    if not state["enabled"]:
        return describe_auto_compact(state)
    before = json.dumps(state, sort_keys=True)
    if learned or time.time() - _last_reconcile >= RECONCILE_SECONDS:
        _last_reconcile = time.time()
        reconcile(state, snapshots)
    result = describe_auto_compact(state)
    mark_sessions(state, placed, {model["id"]: model["compact_at_tokens"] for model in result["models"]})
    if json.dumps(state, sort_keys=True) != before:
        save_auto_state(state)
    return result


# --- protocol ----------------------------------------------------------------

def failed(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


def call(name, arguments):
    if name == "session_usage":
        directory = arguments.get("directory")
        data = report(directory if isinstance(directory, str) and directory.strip() else None)
        return {"content": [{"type": "text", "text": summary(data)}], "structuredContent": data}
    if name == "status_line_setup":
        try:
            result = status_line_setup(arguments.get("action"))
        except (ValueError, OSError) as failure:
            return failed(str(failure))
        return {"content": [{"type": "text", "text": "Status line: " + result["state"]}], "structuredContent": result}
    if name == "auto_compact_setup":
        if not isinstance(arguments.get("enabled"), bool):
            return failed("enabled must be true or false")
        try:
            result = auto_compact_setup(arguments["enabled"], arguments.get("percent"))
        except (ValueError, OSError) as failure:
            return failed(str(failure))
        text = "Automatic compaction: " + ("on at %d%%" % result["percent"] if result["enabled"] else "off")
        return {"content": [{"type": "text", "text": text}], "structuredContent": result}
    return failed("unknown tool: %s" % name)


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "session-meter", "version": VERSION}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            return call(params.get("name", ""), arguments)
        except Exception as failure:  # one bad file must not take the server down
            return failed("failed: %s" % failure)
    if method == "ping":
        return {}
    return None


def main():
    try:
        prune_snapshots(time.time())
    except OSError:
        pass
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except meter.BAD_JSON:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue  # a notification needs no reply
        result = answer(request)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\n")  # ASCII-only, whatever the locale
        sys.stdout.flush()


if __name__ == "__main__":
    main()
