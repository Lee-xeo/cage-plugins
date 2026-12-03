"""A bounded turn journal with durable cumulative usage totals."""

from contextlib import closing, contextmanager
from datetime import datetime
from decimal import Decimal, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import unicodedata


SESSION_ID = re.compile(r"[0-9a-f]{32}")
EVENT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOKEN_KEYS = ("tokens", "inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
RETAIN = 2000
DATABASE = "turn-history.sqlite3"
HOST_ID = re.compile(r"local_" + EVENT_ID.pattern)


def fingerprint(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def notice_origin(raw):
    if not isinstance(raw, dict) or raw.get("desktop") != "default":
        return None
    stamp, host, cli = (raw.get(k) for k in ("accountMtimeMs", "hostId", "cliId"))
    if type(stamp) is not int or not 0 < stamp < 2**53:
        return None
    if (isinstance(host, str) and HOST_ID.fullmatch(host) and
            isinstance(cli, str) and EVENT_ID.fullmatch(cli)):
        return stamp, fingerprint(host), fingerprint(cli)
    return stamp, None, None


# Read only the three top-level metadata fields. Nested objects and unknown
# strings pass as byte spans, so message previews and notes are never decoded.
JSON_TOKENS = re.compile(rb'"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s{}\[\]:,"]+')
TITLE_FIELDS = {b'"sessionId"', b'"cliSessionId"', b'"title"'}


def title_fields(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not regular(info) or not 0 < info.st_size <= 2**21:
            return {}
        data = handle.read(2**21 + 1)
        if len(data) > 2**21:
            return {}
        fields, depth, expecting_key, key = {}, 0, False, None
        for token in JSON_TOKENS.finditer(data):
            ch = data[token.start():token.start()+1]
            if ch in (b"{", b"["):
                depth += 1
                if depth == 1:
                    expecting_key = True
            elif ch in (b"}", b"]"):
                depth -= 1
            elif depth == 1 and ch == b",":
                expecting_key, key = True, None
            elif depth == 1 and ch == b'"':
                size = token.end() - token.start()
                if expecting_key:
                    key = token.group() if size <= 16 else None
                    expecting_key = False
                elif key in TITLE_FIELDS and size <= 8192:
                    fields[key] = json.loads(token.group())
                    key = None
                    if len(fields) == len(TITLE_FIELDS):
                        break
        return fields


def desktop_title(host_key, cli_key, base=None):
    if not host_key or not cli_key:
        return None
    base = base or Path.home() / ".config/Claude/claude-code-sessions"
    try:
        paths = [p for p in base.glob("*/*/local_*.json") if HOST_ID.fullmatch(p.stem)
                 and fingerprint(p.stem) == host_key and not p.parent.is_symlink()
                 and not p.parent.parent.is_symlink()]
        if len(paths) != 1:
            return None
        path = paths[0]
        row = title_fields(path)
        cli = row.get(b'"cliSessionId"')
        if (row.get(b'"sessionId"') != path.stem or not isinstance(cli, str) or
                not EVENT_ID.fullmatch(cli) or fingerprint(cli) != cli_key):
            return None
        value = row.get(b'"title"')
        if not isinstance(value, str):
            return None
        clean = " ".join("".join(" " if c.isspace() else c for c in value
                                 if c.isspace() or not unicodedata.category(c).startswith("C")).split())
        return (clean[:95] + "…" if len(clean) > 96 else clean) or None
    except (OSError, ValueError, RecursionError):
        return None


def instant(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value if value.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def amount(value, ceiling=2**53 - 1):
    return value if type(value) in (int, float) and 0 <= value <= ceiling and math.isfinite(value) else None


def event_api_usd(usage):
    """One turn's API-equivalent USD estimate, preserving unreported amounts."""
    if not isinstance(usage, dict):
        return None
    cost = amount(usage.get("sessionCostDeltaUsd"))
    if cost is not None:
        return {"min": cost, "max": cost}
    reference = usage.get("referenceApiUsd")
    if isinstance(reference, dict):
        low, high = amount(reference.get("min")), amount(reference.get("max"))
        if low is not None and high is not None and low <= high:
            return {"min": low, "max": high}
    return None


def public_event(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not EVENT_ID.fullmatch(raw["id"]):
        return None
    if raw.get("kind") not in ("success", "failure") or not instant(raw.get("at")):
        return None
    result = {k: raw[k] for k in ("id", "at", "kind")}
    usage = raw.get("usage")
    if not isinstance(usage, dict):
        return result
    clean = {k: amount(usage[k]) if type(usage.get(k)) is int else None for k in TOKEN_KEYS}
    parts = [clean[k] for k in TOKEN_KEYS[1:]]
    if all(v is not None for v in parts) and clean["tokens"] != sum(parts):
        clean["tokens"] = None
    clean["sessionCostDeltaUsd"] = amount(usage.get("sessionCostDeltaUsd"))
    reference = usage.get("referenceApiUsd")
    low = amount(reference.get("min")) if isinstance(reference, dict) else None
    high = amount(reference.get("max")) if isinstance(reference, dict) else None
    clean["referenceApiUsd"] = {"min": low, "max": high} if low is not None and high is not None and low <= high else None
    deltas = usage.get("quotaDelta")
    clean["quotaDelta"] = {k: amount(deltas.get(k), 100) if isinstance(deltas, dict) else None
                          for k in ("fiveHour", "sevenDay")}
    readings = usage.get("quotaReadings")
    ages = usage.get("quotaBaselineAgeSeconds")
    clean["quotaReadings"] = {}
    clean["quotaBaselineAgeSeconds"] = {}
    for key, delta in clean["quotaDelta"].items():
        raw_reading = readings.get(key) if isinstance(readings, dict) else None
        reading = None
        if isinstance(raw_reading, dict) and raw_reading.get("baselineSource") in ("session", "desktop-cache"):
            before = amount(raw_reading.get("beforeRemainingPercent"), 100)
            after = amount(raw_reading.get("afterRemainingPercent"), 100)
            if before is not None and after is not None:
                reading = {"beforeRemainingPercent": before, "afterRemainingPercent": after,
                           "baselineSource": raw_reading["baselineSource"]}
                if after > before or (delta is not None and abs(before - after - delta) > 0.051):
                    clean["quotaDelta"][key] = None
        clean["quotaReadings"][key] = reading
        age = ages.get(key) if isinstance(ages, dict) else None
        cache_baseline = reading["baselineSource"] == "desktop-cache" if reading else delta is not None
        clean["quotaBaselineAgeSeconds"][key] = age if cache_baseline and type(age) is int and 0 <= age <= 90 else None
    result["usage"] = clean
    return result


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("invalid turn history directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)


def regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1


def read_inbox(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if not regular(info) or not 0 < info.st_size <= 8192:
                return None
            os.fchmod(fd, 0o600)
            row = json.loads(handle.read(8193))
        if not isinstance(row, dict) or not isinstance(row.get("sessionId"), str) or not SESSION_ID.fullmatch(row["sessionId"]):
            return None
        event = public_event(row.get("event"))
        if event and event["id"] == path.stem:
            return row["sessionId"], event, notice_origin(row.get("notice")), info
    except (ValueError, UnicodeError, OSError, RecursionError):
        pass  # An SDK write may still be in progress. Retry on the next pass.
    return None


def writable_database(state):
    path = state / DATABASE
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not regular(os.fstat(fd)):
            raise OSError("invalid turn history database")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return sqlite3.connect(path, timeout=1)


def enable_usage_totals(db):
    """Called inside an immediate transaction, before the bounded journal is pruned."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_total'").fetchone():
        return
    db.execute("""CREATE TABLE usage_total (
        id INTEGER PRIMARY KEY CHECK (id=1), turns INTEGER NOT NULL, tokens TEXT NOT NULL,
        token_turns INTEGER NOT NULL, usd_min TEXT NOT NULL, usd_max TEXT NOT NULL,
        priced_turns INTEGER NOT NULL, uncertain_start INTEGER NOT NULL)""")
    # At exactly the old limit, the retained rows cannot tell us whether any
    # earlier rows were pruned. Preserve that uncertainty through every upgrade.
    db.execute("""INSERT INTO usage_total
        SELECT 1,0,'0',0,'0','0',0,COUNT(*)>=? FROM turns""", (RETAIN,))
    db.execute("""CREATE TABLE usage_receipts (
        event_id TEXT PRIMARY KEY, pending TEXT) WITHOUT ROWID""")
    db.execute("CREATE INDEX usage_unfolded ON usage_receipts(event_id) WHERE pending IS NOT NULL")
    db.execute("INSERT INTO usage_receipts SELECT event_id,data FROM turns")
    # Older plugin versions can keep writing their original turns table during
    # a rollback. Preserve their new rows until the next fold, even if pruned.
    db.execute("""CREATE TRIGGER usage_skip_replay BEFORE INSERT ON turns
        WHEN EXISTS (SELECT 1 FROM usage_receipts WHERE event_id=NEW.event_id)
        BEGIN SELECT RAISE(IGNORE); END""")
    db.execute("""CREATE TRIGGER usage_queue AFTER INSERT ON turns
        BEGIN INSERT INTO usage_receipts VALUES(NEW.event_id,NEW.data); END""")


def fold_usage(db):
    pending = db.execute("SELECT event_id,pending FROM usage_receipts WHERE pending IS NOT NULL")
    turns = tokens = token_turns = priced = 0
    # Decimals come from finite JSON numbers. Keep their decimal sums in SQLite
    # as text to avoid binary rounding and SQLite's 64-bit integer sum limit.
    with localcontext() as ctx:
        ctx.prec = 384
        low = high = Decimal(0)
        for event_id, data in pending:
            try:
                event = public_event(json.loads(data))
            except (ValueError, RecursionError):
                event = None
            if not event or event["id"] != event_id:
                continue
            turns += 1
            usage = event.get("usage") or {}
            reading = usage.get("tokens")
            if reading is not None:
                token_turns += 1
                tokens += reading
            cost = event_api_usd(usage)
            if cost is not None:
                priced += 1
                low += Decimal(str(cost["min"]))
                high += Decimal(str(cost["max"]))
        if turns:
            old_tokens, old_low, old_high = db.execute(
                "SELECT tokens,usd_min,usd_max FROM usage_total WHERE id=1").fetchone()
            db.execute("""UPDATE usage_total SET turns=turns+?, tokens=?, token_turns=token_turns+?,
                usd_min=?, usd_max=?, priced_turns=priced_turns+? WHERE id=1""",
                       (turns, str(int(old_tokens) + tokens), token_turns, str(Decimal(old_low) + low),
                        str(Decimal(old_high) + high), priced))
    # The permanent receipt is just the event UUID after its contribution commits.
    db.execute("UPDATE usage_receipts SET pending=NULL WHERE pending IS NOT NULL")


def read_usage_total(db=None):
    row = (0, "0", 0, "0", "0", 0, 0)
    if db is not None:
        row = db.execute("""SELECT turns,tokens,token_turns,usd_min,usd_max,priced_turns,uncertain_start
                            FROM usage_total WHERE id=1""").fetchone()
    turns, tokens, token_turns, low, high, priced, uncertain = row
    return {"turns": turns, "tokens": int(tokens) if token_turns else None, "tokenTurns": token_turns,
            "apiUsd": {"min": float(low), "max": float(high)} if priced else None,
            "pricedTurns": priced, "olderHistoryMayBeMissing": bool(uncertain)}


def lifetime_usage(state):
    """Total all known recorded turns; include coverage counts for each measurement."""
    with read_database(state) as db:
        if db is None:
            return read_usage_total()
        ready = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_total'").fetchone()
        if ready and not db.execute("SELECT 1 FROM usage_receipts WHERE pending IS NOT NULL LIMIT 1").fetchone():
            return read_usage_total(db)
    with closing(writable_database(state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        enable_usage_totals(db)
        fold_usage(db)
        return read_usage_total(db)


def archive_once(state):
    private_dir(state)
    inbox = state / "inbox"
    private_dir(inbox)
    pending = []
    for path in inbox.iterdir():
        if path.suffix != ".json" or not EVENT_ID.fullmatch(path.stem):
            continue
        row = read_inbox(path)
        if row:
            pending.append((path, *row))
            if len(pending) == 64:
                break
    if not pending:
        return 0
    with closing(writable_database(state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS turns (
            event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, ended_at REAL NOT NULL, data TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS turns_by_time ON turns(ended_at DESC, event_id DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_notices (
            event_id TEXT PRIMARY KEY, account_stamp INTEGER NOT NULL, host_key TEXT, cli_key TEXT,
            sounded INTEGER NOT NULL DEFAULT 0)""")
        enable_usage_totals(db)
        for _, sid, event, notice, _ in pending:
            inserted = db.execute("INSERT OR IGNORE INTO turns VALUES(?,?,?,?)", (
                event["id"], sid, instant(event["at"]).timestamp(),
                json.dumps(event, separators=(",", ":"), allow_nan=False)))
            if inserted.rowcount and notice:
                db.execute("INSERT INTO desktop_notices(event_id,account_stamp,host_key,cli_key) VALUES(?,?,?,?)",
                           (event["id"], *notice))
        fold_usage(db)
        db.execute("""DELETE FROM turns WHERE event_id IN (
            SELECT event_id FROM turns ORDER BY ended_at DESC,event_id DESC LIMIT -1 OFFSET ?
        )""", (RETAIN,))
        db.execute("DELETE FROM desktop_notices WHERE event_id NOT IN (SELECT event_id FROM turns)")
    # Only acknowledge files after the whole transaction commits. A crash in
    # this gap is harmless because the public event UUID is the primary key.
    for path, _, _, _, original in pending:
        try:
            current = path.lstat()
            if ((current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) ==
                    (original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns)):
                path.unlink()
        except FileNotFoundError:
            pass
    return len(pending)


def claim_desktop_notice(state, stamp, since, now, session=None, *, for_sound=False):
    """Claim the sound or bubble separately for the next current-login completion."""
    if not stamp or not (state / DATABASE).is_file():
        return None
    with closing(writable_database(state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_notices'").fetchone():
            return None
        query = """SELECT t.event_id,t.session_id,t.data,n.host_key,n.cli_key
            FROM turns t JOIN desktop_notices n USING(event_id)
            WHERE n.account_stamp=? AND n.sounded=? AND t.ended_at>=? AND t.ended_at<=?"""
        args = [stamp, 0 if for_sound else 1, since, now]
        if session:
            query += " AND t.session_id=?"
            args.append(session)
        row = db.execute(query + " ORDER BY t.ended_at,t.event_id LIMIT 1", args).fetchone()
        if row is None:
            return None
        event_id, sid, data, host, cli = row
        if for_sound:
            db.execute("UPDATE desktop_notices SET sounded=1 WHERE event_id=?", (event_id,))
        else:
            db.execute("DELETE FROM desktop_notices WHERE event_id=?", (event_id,))
    return {"sessionId": sid, "event": public_event(json.loads(data)),
            "title": None if for_sound else desktop_title(host, cli)}


@contextmanager
def read_database(state):
    path = state / DATABASE
    try:
        if not regular(path.lstat()):
            raise OSError("invalid turn history database")
    except FileNotFoundError:
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'").fetchone()
        yield db if exists else None


def read_recent(db, limit, session=None):
    if db is None:
        return []
    where, parameters = (" WHERE session_id = ?", (session, limit)) if session else ("", (limit,))
    rows = db.execute("SELECT session_id,data FROM turns" + where +
                      " ORDER BY ended_at DESC,event_id DESC LIMIT ?", parameters)
    result = []
    for sid, data in rows:
        event = public_event(json.loads(data))
        if event and isinstance(sid, str) and SESSION_ID.fullmatch(sid):
            result.append({"sessionId": sid, "event": event})
    return result


def recent_turns(state, limit=12, session=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("记录条数须为 1 至 100 的整数。")
    if session is not None and (not isinstance(session, str) or not SESSION_ID.fullmatch(session)):
        raise ValueError("会话编号无效。")
    with read_database(state) as db:
        return read_recent(db, limit, session)


class TurnRecorder:
    def __init__(self, state):
        self.state = state
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.run, name="xiaoke-turn-history", daemon=True)
        self.worker.start()

    def run(self):
        while not self.stop.is_set():
            try:
                drained = archive_once(self.state)
            except (OSError, sqlite3.Error, OverflowError):
                drained = 0
            self.stop.wait(0.05 if drained == 64 else 1.5)

    def close(self):
        self.stop.set()
        self.worker.join(2)
