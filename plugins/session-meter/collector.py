#!/usr/bin/env python3
# Status line script. Claude Code pipes a JSON description of the session to
# standard input each time the status line refreshes. This script records a
# small snapshot of it for the tool and the overlay, then prints one line:
#
#   Fable 5.2 × xhigh │ ctx 112k/1M 11% │ 5h 7% ↻2h14m │ 7d 14% ↻5d
#
# Python's standard library only. It must never fail loudly: whatever goes
# wrong, it still prints a line, because its output is what the terminal shows.
import json
import math
import os
import re
import sys
import tempfile
import time
import zlib

# Only HOME decides the location: this script and the server that reads the
# snapshots start with different environments, so XDG variables are ignored.
STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "state", "session-meter")
SNAPSHOT_DIR = os.path.join(STATE_DIR, "sessions")
MAX_INPUT = 1 << 20
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
WINDOWS = ("five_hour", "seven_day")
FALLBACK_LINE = "Claude"
TAIL_MARK = 256  # how many of a transcript's last bytes a snapshot keeps a check value of
# What reading JSON can raise. Input nested too deep raises RecursionError, which is not a ValueError.
BAD_JSON = (ValueError, RecursionError)


def number(value):
    """value when it is a number that a count, a share or a time could be, otherwise None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if -1e15 < value < 1e15 else None  # which leaves out NaN and the infinities as well


def count(value):
    """value when it is a number that a count of tokens or a share could be: not below 0. Otherwise None."""
    value = number(value)
    return value if value is not None and value >= 0 else None


def text(value, limit=400):
    return value[:limit] if isinstance(value, str) else None


def format_tokens(count):
    """112000 -> '112k', 1000000 -> '1M', 1250000 -> '1.2M'."""
    count = number(count)
    if count is None or count < 0:
        return "?"
    count = int(count)
    if count < 1000:
        return str(count)
    if count < 10_000:
        return ("%.1f" % (count / 1000)).rstrip("0").rstrip(".") + "k"
    if count < 999_500:
        return "%dk" % round(count / 1000)
    return ("%.1f" % (count / 1_000_000)).rstrip("0").rstrip(".") + "M"


def format_remaining(seconds):
    """Time left as '5d3h', '2h14m', '14m' or '<1m'."""
    seconds = int(seconds)
    if seconds < 60:
        return "<1m"
    minutes = seconds // 60
    if minutes < 60:
        return "%dm" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return "%dh%dm" % (hours, minutes) if minutes else "%dh" % hours
    days, hours = divmod(hours, 24)
    return "%dd%dh" % (days, hours) if hours else "%dd" % days


def pretty_model(model_id, display_name=None):
    """A short readable model name, from the display name when there is one."""
    if isinstance(display_name, str) and display_name.strip():
        return display_name.strip()[:60]
    if not isinstance(model_id, str) or not model_id.strip():
        return "?"
    base = re.sub(r"\[[^\]]*\]$", "", model_id.strip())
    parts = [part for part in base.split("-") if part and part != "claude"]
    words = [part.capitalize() for part in parts if part.isalpha()]
    digits = [part for part in parts if part.isdigit() and len(part) <= 2]
    name = " ".join(words + ([".".join(digits)] if digits else []))
    return name or model_id[:60]


def valid_window(data, now):
    """A usage window with a sane percentage whose reset still lies ahead."""
    if not isinstance(data, dict):
        return None
    used, reset = number(data.get("used_percentage")), number(data.get("resets_at"))
    if used is None or used < 0 or reset is None or int(reset) <= now:
        return None
    return {"used_percentage": used, "resets_at": int(reset)}


def transcript_mark(path):
    """How many bytes the session's transcript holds right now, and a check value of the last of
    them; (None, None) when that cannot be told."""
    if not isinstance(path, str) or not path or "\0" in path:
        return None, None
    try:
        if not os.path.isfile(path):
            # Not written yet is a length of 0; anything else that is no file is not measured.
            return (None, None) if os.path.lexists(path) else (0, zlib.crc32(b""))
        with open(path, "rb") as file:
            size = os.fstat(file.fileno()).st_size
            file.seek(max(0, size - TAIL_MARK))
            return size, zlib.crc32(file.read(min(size, TAIL_MARK)))
    except (OSError, ValueError):
        return None, None


def snapshot(payload, now):
    """The part of the status line input worth keeping."""
    model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    effort = payload.get("effort") if isinstance(payload.get("effort"), dict) else {}
    workspace = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else {}
    window = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else {}
    rate = payload.get("rate_limits") if isinstance(payload.get("rate_limits"), dict) else {}
    size, tail = transcript_mark(payload.get("transcript_path"))
    limits = {}
    for key in WINDOWS:
        reading = valid_window(rate.get(key), now)
        if reading:
            limits[key] = reading
    return {
        "captured_at": now,
        "session_id": text(payload.get("session_id"), 80),
        "session_name": text(payload.get("session_name"), 120),
        "cwd": text(workspace.get("current_dir"), 1024) or text(payload.get("cwd"), 1024),
        "project_dir": text(workspace.get("project_dir"), 1024),
        "model": {"id": text(model.get("id"), 120), "display_name": text(model.get("display_name"), 120)},
        "effort": text(effort.get("level"), 20),
        "fast_mode": payload.get("fast_mode") is True,
        "context_window": {
            "total_input_tokens": count(window.get("total_input_tokens")),
            "context_window_size": count(window.get("context_window_size")),
            "used_percentage": count(window.get("used_percentage")),
        },
        "rate_limits": limits,
        "transcript_path": text(payload.get("transcript_path"), 2048),
        # How long the transcript was at this moment tells which of its rows the session had
        # written by then, which captured_at, a whole second, cannot. The check value of its
        # last bytes tells whether a transcript is still the one that was measured.
        "transcript_size": size,
        "transcript_tail": tail,
        "version": text(payload.get("version"), 40),
    }


def save(snap):
    session = snap.get("session_id")
    if not session or not SESSION_ID.match(session):
        return
    os.makedirs(SNAPSHOT_DIR, mode=0o700, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=SNAPSHOT_DIR, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(snap, file, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, os.path.join(SNAPSHOT_DIR, session + ".json"))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def paint(value, code, color):
    return "\033[%sm%s\033[0m" % (code, value) if color else value


def whole(value):
    """value to the nearest whole number, halves up, as the overlay rounds it."""
    return int(math.floor(value + 0.5))


def percent_text(used, color):
    # The colour goes by the figure shown, so the two never disagree.
    figure = whole(used)
    shown = "%d%%" % figure
    if figure >= 90:
        return paint(shown, "31", color)
    if figure >= 70:
        return paint(shown, "33", color)
    return shown


def model_label(snap):
    model = snap.get("model") or {}
    label = pretty_model(model.get("id"), model.get("display_name"))
    if snap.get("effort"):
        label += " × " + snap["effort"]
    if snap.get("fast_mode"):
        label += " ⚡"
    return label


def segments(snap, now, color, countdown):
    parts = [model_label(snap)]
    window = snap.get("context_window") or {}
    used, size, share = window.get("total_input_tokens"), window.get("context_window_size"), window.get("used_percentage")
    if share is not None and used is not None and size is not None and size >= 1:
        # Claude Code's share is of the auto-compact window when one is set; the one shown is of the whole window.
        parts.append("ctx %s/%s %s" % (format_tokens(used), format_tokens(size), percent_text(used * 100 / size, color)))
    elif used:
        parts.append("ctx " + format_tokens(used))
    limits = snap.get("rate_limits") or {}
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        reading = limits.get(key)
        if not reading:
            continue
        part = "%s %s" % (label, percent_text(reading["used_percentage"], color))
        if countdown:
            part += " ↻" + format_remaining(reading["resets_at"] - now)
        parts.append(part)
    return parts


def render_line(snap, now, columns=None, color=True):
    """The line for the terminal. When space is short the countdowns go first,
    then whole segments from the right."""
    for countdown in (True, False):
        plain = segments(snap, now, False, countdown)
        if not columns or len(" │ ".join(plain)) <= columns:
            return paint(" │ ", "2", color).join(segments(snap, now, color, countdown))
    kept = len(plain)
    while kept > 1 and len(" │ ".join(plain[:kept])) > columns:
        kept -= 1
    return paint(" │ ", "2", color).join(segments(snap, now, color, False)[:kept])


def emit(line):
    # One line, whatever a name in the input held. Bytes, so the separators survive whatever
    # locale the terminal runs under.
    sys.stdout.buffer.write((" ".join(line.split()) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    payload = None
    if len(raw) <= MAX_INPUT:
        try:
            payload = json.loads(raw)
        except (*BAD_JSON, TypeError):
            payload = None
    if not isinstance(payload, dict):
        emit(FALLBACK_LINE)
        return
    now = int(time.time())
    line = ""
    try:
        snap = snapshot(payload, now)
        try:
            save(snap)
        except OSError:
            pass
        columns = os.environ.get("COLUMNS", "")
        line = render_line(snap, now, int(columns) if columns.isdigit() and int(columns) > 20 else None,
                           color="NO_COLOR" not in os.environ)
    except Exception:
        line = ""
    emit(line or FALLBACK_LINE)


if __name__ == "__main__":
    main()
