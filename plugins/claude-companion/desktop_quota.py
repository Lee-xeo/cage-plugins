"""Account quota for Cage's default Desktop display. No model prompt is sent."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time
from guest_paths import OLD_DESKTOP, account_profiles, desktop_runtime, run_account_helper
from turn_records import instant, private_dir


METER = Path.home() / ".local/state/cage-xiaoke/default-account-meter.json"
INTERVAL = 60
PROFILE_ID = re.compile(r"default|[0-9a-f]{24}")
WINDOWS = (("five_hour", "fiveHour", 5 * 3600), ("seven_day", "sevenDay", 7 * 86400))


def _read_runtime(path, limit):
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return b""
            data = handle.read(limit + 1)
        return data if len(data) <= limit else b""
    except OSError:
        return b""


def _scope():
    # Read only the official ephemeral desktop identity summary, never login
    # storage. Match Cage's subject() calculation, without returning the email.
    runtime = desktop_runtime()
    if runtime is None:
        return None
    data = _read_runtime(runtime / "account-scope", 1024)
    binding = None
    try:
        fields = data.splitlines()[0].split()
        if len(fields) == 4:
            code, subject = (value.decode("ascii") for value in fields[2:])
            if PROFILE_ID.fullmatch(code) and re.fullmatch(r"[a-f0-9]{64}", subject):
                binding = code, subject
    except (IndexError, UnicodeError):
        pass
    data = _read_runtime(runtime / "account.json", 16384)
    if desktop_runtime() != runtime:
        return None
    if not data:
        return binding
    try:
        info = json.loads(data)
        if not isinstance(info, dict) or info.get("logged_in") is not True:
            return None
        email = info.get("email")
        org = info.get("organization") or ""
        if not isinstance(email, str) or not email.strip() or not isinstance(org, str):
            return None
        key = email.strip().lower() + "\n" + org.strip()
        subject = hashlib.sha256(key.encode()).hexdigest()
        if binding:
            return binding if binding[1] == subject else None
        return None, subject
    except (ValueError, UnicodeError, RecursionError):
        return None


def _invoke(*arguments):
    try:
        proc = run_account_helper(arguments, timeout=17 if arguments[0] == "usage" else 4)
        if proc.returncode == 0 and len(proc.stdout) <= 131072:
            result = json.loads(proc.stdout)
            if isinstance(result, dict):
                return result
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        pass
    return None


@contextmanager
def _profile_directory(path, parent_fd=None):
    # Open every component relative to the previous descriptor; a path lookup
    # must never cross a symlink while inspecting the account profile store.
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = parent_fd
        for part in path.parts:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError("unsafe quota directory")
        yield fd


def _quota_file(root_fd, name, subject):
    try:
        with _profile_directory(Path(name), root_fd) as profile_fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open("quota.json", flags, dir_fd=profile_fd), "rb") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                        or info.st_mode & 0o077 or not 0 < info.st_size <= 8192):
                    return None
                data = file.read(8193)
            if len(data) > 8192:
                return None
            raw = json.loads(data)
        seen = raw.get("observed_at") if isinstance(raw, dict) else None
        if type(seen) is int and 0 < seen <= time.time() and _summary(raw, subject):
            return raw
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _named_profiles(root):
    try:
        with _profile_directory(root) as store:
            names = sorted(n for n in os.listdir(store) if n != "default" and PROFILE_ID.fullmatch(n))
    except OSError:
        return
    yield from names


def _account_quotas(code, subject):
    if code is not None and not PROFILE_ID.fullmatch(code):
        return {}
    root = account_profiles()
    names = [code] if code else ["default", *_named_profiles(root)]
    caches = _invoke("quotas", *names)
    if caches is not None:
        return caches
    # Some Cage builds cannot launch the helper. Only its own quota snapshots
    # can supplement that failure; a successful empty response is authoritative.
    try:
        with _profile_directory(root) as fd:
            caches = {n: row for n in names if (row := _quota_file(fd, n, subject)) is not None}
        return caches if root == account_profiles() else {}
    except OSError:
        return {}


def _configured_profiles(preferred):
    root = account_profiles()
    seen = set()
    for name in chain((preferred, "default"), _named_profiles(root)):
        if not isinstance(name, str) or not PROFILE_ID.fullmatch(name) or name in seen:
            continue
        seen.add(name)
        try:
            if name == "default":
                with _profile_directory(Path.home() / ".claude"):
                    pass
            else:
                # The official usage command initializes a missing config. Only
                # ask it about existing profiles, without opening any login file.
                with (_profile_directory(root) as store, _profile_directory(Path(name), store) as profile,
                      _profile_directory(Path("config"), profile)):
                    pass
        except OSError:
            continue
        yield name


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def identity_generation():
    """Identify a login generation without exposing the account's identity."""
    runtime = desktop_runtime()
    if runtime is None:
        return None
    try:
        info = os.stat(runtime / "account.json", follow_symlinks=False)
        if stat.S_ISREG(info.st_mode) and info.st_size and desktop_runtime() == runtime:
            return str(runtime), info.st_mtime_ns // 1_000_000
    except OSError:
        pass
    return None


def _identity_mtime():
    generation = identity_generation()
    return generation[1] if generation else None


def _publish_meter(runtime, scope, before, summary, excluded_through=None):
    if before is None:
        return
    snapshot = {"accountRuntime": str(runtime), "accountMtimeMs": before, "subject": scope[1],
                "excludedThrough": excluded_through or {},
                "fiveHour": summary and summary["fiveHour"], "sevenDay": summary and summary["sevenDay"]}
    tmp = None
    try:
        private_dir(METER.parent)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=METER.parent, delete=False) as file:
            tmp = Path(file.name)
            json.dump(snapshot, file, separators=(",", ":"))
        if _scope() == scope and before == _identity_mtime() and desktop_runtime() == runtime:
            os.replace(tmp, METER)
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _meter_snapshot(runtime, scope, stamp):
    try:
        snapshot = json.loads(_read_runtime(METER, 8192))
    except (ValueError, RecursionError):
        return {}
    if (not isinstance(snapshot, dict) or snapshot.get("subject") != scope[1]
            or snapshot.get("accountRuntime", str(OLD_DESKTOP)) != str(runtime)
            or snapshot.get("accountMtimeMs") != stamp):
        return {}
    return snapshot


def read_cached_account_quota():
    """Return display fields from the active account's meter without starting a refresh."""
    runtime, scope, stamp = desktop_runtime(), _scope(), _identity_mtime()
    if runtime is None or scope is None or stamp is None:
        return None
    snapshot = _meter_snapshot(runtime, scope, stamp)
    # Reuse the native meter's percentage, timestamp and reset validation.
    raw = {"identity": scope[1]}
    for field, key, _ in WINDOWS:
        meter = snapshot.get(key)
        if not isinstance(meter, dict):
            continue
        remaining = meter.get("remainingPercent")
        observed = instant(meter.get("observedAt"))
        reset = instant(meter.get("resetsAt"))
        if (type(remaining) not in (int, float) or not 0 <= remaining <= 100 or not observed
                or (meter.get("resetsAt") is not None and not reset)):
            continue
        raw[field] = {"used_percentage": 100 - remaining, "observed_at": int(observed.timestamp()),
                      "resets_at": int(reset.timestamp()) if reset else 0}
    if _identity_mtime() != stamp or _scope() != scope or desktop_runtime() != runtime:
        return None
    return _summary(raw, scope[1])


def _summary(raw, subject, live_since=None):
    if not isinstance(raw, dict) or raw.get("identity") != subject:
        return None
    now = time.time()
    result = {"fiveHour": None, "sevenDay": None}
    timestamps = []
    for field, name, duration in WINDOWS:
        meter = raw.get(field)
        if not isinstance(meter, dict):
            continue
        used, reset = meter.get("used_percentage"), meter.get("resets_at")
        seen = meter.get("observed_at", raw.get("observed_at"))
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or type(reset) is not int or (reset != 0 and reset <= now)
                or type(seen) is not int or not 0 < seen <= now
                or (reset == 0 and now - seen >= duration)):
            continue
        try:
            result[name] = {"remainingPercent": round(100 - used, 1),
                            "resetsAt": _iso(reset) if reset else None, "observedAt": _iso(seen)}
        except (OverflowError, ValueError, OSError):
            continue
        timestamps.append(seen)
    if not timestamps:
        return None
    oldest = min(timestamps)
    result["quotaAt"] = _iso(oldest)
    current = live_since is not None and oldest >= live_since and now - live_since < INTERVAL
    result["source"] = "desktop-account-live" if current else "desktop-account-cache"
    return result


def _eligible_quota(raw, excluded_through):
    if not isinstance(raw, dict) or not excluded_through:
        return raw
    result = raw.copy()
    for field, cutoff in excluded_through.items():
        meter = raw.get(field)
        if isinstance(meter, dict):
            seen = meter.get("observed_at", raw.get("observed_at"))
            if type(seen) is not int or seen <= cutoff:
                result.pop(field)
    return result


def _partial_exclusions(raw, summary, started, checked):
    # Cage reports the count of fresh windows, but returns its merged quota
    # cache. An unchanged opposite window can still be valid for hours.
    candidates = []
    for field, name, _ in WINDOWS:
        if summary and summary[name]:
            seen = raw[field].get("observed_at", raw.get("observed_at"))
            if started <= seen <= checked:
                candidates.append(field)
    # If two observations share the query interval, its single live window
    # is ambiguous. Wait for new evidence instead of choosing a plan or ring.
    return {field: checked for field, _, _ in WINDOWS
            if len(candidates) != 1 or field != candidates[0]}


class DesktopQuota:
    """peek() returns safe display fields; refresh() queues a throttled official check."""

    def __init__(self, profile_hint=None):
        self._hint = profile_hint if isinstance(profile_hint, str) and PROFILE_ID.fullmatch(profile_hint) else None
        self._lock = threading.Lock()
        self._scope = None
        self._runtime = None
        self._stamp = None
        self._excluded_through = None
        self._generation = 0
        self._worker = False
        self._want_live = False
        self._next_live = 0
        self._next_cache = 0
        self._raw = None
        self._verified_code = None
        self._live_since = None
        self._mismatch = False

    def _update(self, request_live):
        with self._lock:
            runtime, scope, stamp = desktop_runtime(), _scope(), _identity_mtime()
            if scope != self._scope or runtime != self._runtime or stamp != self._stamp:
                self._scope = scope
                self._runtime = runtime
                self._stamp = stamp
                self._excluded_through = None
                self._generation += 1
                self._raw = self._live_since = None
                self._verified_code = None
                self._worker = self._want_live = self._mismatch = False
                self._next_live = self._next_cache = 0
            if runtime is None or scope is None:
                return None
            now = time.monotonic()
            if request_live and now >= self._next_live:
                self._want_live = True
                self._next_live = now + INTERVAL
            if not self._worker and (self._want_live or now >= self._next_cache):
                self._worker = True
                self._next_cache = now + INTERVAL
                threading.Thread(target=self._load, args=(runtime, scope, stamp, self._generation, self._verified_code),
                                 daemon=True).start()
            return _summary(self._raw, scope[1], self._live_since)

    def peek(self):
        return self._update(False)

    def refresh(self):
        return self._update(True)

    def _load(self, runtime, scope, before, generation, previously_verified):
        code, subject = scope
        caches = _account_quotas(code, subject)
        if code is None:
            # 'quotas' returns summaries for the requested profiles. Directory
            # names alone never establish which account the Desktop is using.
            matches = [name for name, row in caches.items() if PROFILE_ID.fullmatch(name) and _summary(row, subject)]
            code = self._hint if self._hint in matches else max(
                matches, key=lambda name: caches[name].get("observed_at", 0),
                default=previously_verified or self._hint)
        cached = caches.get(code)
        with self._lock:
            if (generation != self._generation or scope != _scope() or desktop_runtime() != runtime
                    or _identity_mtime() != before):
                if generation == self._generation:
                    self._worker = False
                return
            if self._excluded_through is None:
                saved = _meter_snapshot(runtime, scope, before).get("excludedThrough")
                self._excluded_through = {field: saved[field] for field, _, _ in WINDOWS
                                          if isinstance(saved, dict) and type(saved.get(field)) is int
                                          and 0 < saved[field] <= time.time()}
            cached = _eligible_quota(cached, self._excluded_through)
            summary = _summary(cached, subject)
            if not self._mismatch and summary:
                self._raw = cached
                self._live_since = None
                self._verified_code = code
                _publish_meter(runtime, scope, before, summary, self._excluded_through)
            if not self._want_live:
                self._worker = False
                return
            self._want_live = False
        started = int(time.time())
        reading = {}
        candidates = (code,) if scope[0] else _configured_profiles(code)
        for candidate in candidates:
            if desktop_runtime() != runtime or _scope() != scope or _identity_mtime() != before:
                break
            # Cage verifies the expected subject before its network request and
            # rechecks it afterwards. A different login can be skipped locally.
            reading = _invoke("usage", candidate, subject) or {}
            code = candidate
            if reading.get("usage_status") not in ("identity_changed", "error"):
                break
        with self._lock:
            if generation != self._generation:
                return
            self._worker = False
            if scope != _scope() or desktop_runtime() != runtime or _identity_mtime() != before:
                return
            status = reading.get("usage_status")
            checked = reading.get("usage_checked_at")
            if type(checked) is not int or not started <= checked <= time.time():
                checked = int(time.time())
            if status in ("identity_changed", "not_applicable"):
                self._mismatch = True
                self._raw = self._live_since = None
                self._verified_code = None
                self._excluded_through = {field: checked for field, _, _ in WINDOWS}
                _publish_meter(runtime, scope, before, None, self._excluded_through)
                return
            quota = reading.get("quota")
            if not isinstance(quota, dict) or quota.get("identity") != subject:
                return
            if status == "partial":
                self._excluded_through = _partial_exclusions(quota, _summary(quota, subject), started, checked)
            elif status == "reported":
                self._excluded_through = {}
            quota = _eligible_quota(quota, self._excluded_through)
            summary = _summary(quota, subject)
            if status == "partial" or (status in ("reported", "cached") and summary):
                self._mismatch = False
                self._raw = quota
                self._verified_code = code
                self._live_since = started if status in ("reported", "partial") else None
                _publish_meter(runtime, scope, before, summary, self._excluded_through)
