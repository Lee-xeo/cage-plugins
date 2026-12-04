"""Tie the guest portrait to the lifetime of Cage's MCP service."""

import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

from guest_paths import desktop_runtime


BASE = Path(__file__).resolve().parent
STATE = Path.home() / ".local/state/cage-xiaoke"


def save_json(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(value, file)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_visibility(enabled):
    save_json(STATE / "overlay-enabled.json", enabled)


class OverlayRuntime:
    def __init__(self):
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.preference = STATE / "overlay-enabled.json"
        self.changed = threading.Event()
        self.retry = threading.Event()
        self.stopping = False
        self.phase = "starting"
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()

    def desired(self):
        try:
            return json.loads(self.preference.read_text()) is not False
        except (OSError, ValueError):
            return True

    def set_enabled(self, enabled):
        save_visibility(enabled)
        if enabled:
            self.retry.set()
        self.changed.set()

    def status(self):
        return {"enabled": self.desired(), "state": self.phase}

    def watch(self):
        child = None
        active_runtime = None
        started = 0
        failures = 0
        try:
            with (STATE / "overlay.lock").open("a") as lock:
                while not self.stopping:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        self.phase = "another-service"
                        self.changed.wait(1)
                        self.changed.clear()
                while not self.stopping:
                    delay = 1
                    runtime = desktop_runtime()
                    ready = runtime is not None and (runtime / "vnc.sock").is_socket()
                    if child and child.poll() is not None:
                        # A completed process must not overwrite a newer Show request.
                        child = None
                        failures = failures + 1 if time.monotonic() - started < 5 else 0
                    if self.retry.is_set():
                        failures = 0
                        self.retry.clear()
                    enabled = self.desired()
                    if not enabled or not ready or runtime != active_runtime:
                        if child:
                            self.stop_child(child)
                            child = None
                        failures = 0
                    active_runtime = runtime
                    if not enabled:
                        self.phase = "hidden"
                    elif not ready:
                        self.phase = "waiting-desktop"
                    elif failures >= 3:
                        # Explicit Show or a new desktop session starts a fresh attempt.
                        self.phase = "error"
                    elif child is None:
                        environment = dict(os.environ, DISPLAY=":78", XAUTHORITY=str(runtime / "Xauthority"),
                                           XDG_RUNTIME_DIR=str(runtime),
                                           PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
                        # Inherit stderr so Cage's normal plugin log receives diagnostics.
                        try:
                            child = subprocess.Popen(
                                [sys.executable, "-B", str(BASE / "overlay_runtime.py"), str(os.getpid())],
                                env=environment, cwd=BASE, stdin=subprocess.DEVNULL, stdout=sys.stderr)
                            started = time.monotonic()
                            self.phase = "starting"
                        except OSError as error:
                            failures += 1
                            self.phase = "error"
                            print(f"Could not launch Cage portrait: {error}", file=sys.stderr, flush=True)
                        delay = 2 if failures else 1
                    else:
                        self.phase = "running"
                    self.changed.wait(delay)
                    self.changed.clear()
        except OSError as error:
            self.phase = "error"
            print(f"Could not start Cage portrait: {error}", file=sys.stderr, flush=True)
        finally:
            if child:
                self.stop_child(child)

    @staticmethod
    def stop_child(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def close(self):
        self.stopping = True
        self.changed.set()
        self.thread.join(timeout=3)


if __name__ == "__main__":
    # Cage can terminate the plugin without sending stdin EOF. Linux drops the
    # portrait in that case as well, even when a workspace is switched abruptly.
    parent = int(sys.argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
        sys.exit(1)
    os.execv(sys.executable, [sys.executable, "-B", str(BASE / "overlay.py"), "--desktop-id", "default"])
