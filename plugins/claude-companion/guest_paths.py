"""Guest integration paths for the default Cage desktop, including live upgrades."""

import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time


DESKTOP = Path("/run/desktop-session")
OLD_DESKTOP = Path("/run/cage-desktop")
HELPER = Path("/usr/local/libexec/claude-account")
OLD_HELPER = Path("/usr/local/bin/cage-claude-account")
AUDIO = Path("/run/audio-output/native")
OLD_AUDIO = Path("/run/cage-audio/native")


def desktop_runtime():
    """Choose one whole session; never borrow a missing identity from a different one."""
    try:
        mode = DESKTOP.lstat().st_mode
    except FileNotFoundError:
        pass
    except OSError:
        return None
    else:
        if stat.S_ISDIR(mode):
            return DESKTOP
        # Cage points the new name at a still-running old Desktop during upgrade.
        try:
            if not stat.S_ISLNK(mode) or DESKTOP.readlink() != OLD_DESKTOP:
                return None
        except OSError:
            return None
    try:
        return OLD_DESKTOP if stat.S_ISDIR(OLD_DESKTOP.lstat().st_mode) else None
    except OSError:
        return None


def account_helper():
    return HELPER if HELPER.is_file() and os.access(HELPER, os.X_OK) else OLD_HELPER


def _copy_system_script(source, destination):
    # Never execute a user-replaceable script through the layout workaround.
    for parent in source.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted Cage program directory")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or not 0 < info.st_size <= 1024 * 1024):
            raise ValueError("untrusted Cage program")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("Cage program changed during read")
    destination.write_bytes(data)


def run_account_helper(arguments, timeout):
    helper = account_helper()
    deadline = time.monotonic() + timeout
    pipes = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    result = subprocess.run([helper, *arguments], timeout=timeout, **pipes)
    if result.returncode == 0 or helper != HELPER:
        return result

    # Some 0.2.5 guests place the dependency in bin, but the libexec helper
    # looks beside itself and then one directory up. Retry only that failure.
    prefix = helper.parent.parent
    name = "client_runtime.py"
    missing = f"FileNotFoundError: [Errno 2] No such file or directory: '{prefix / name}'"
    if (not result.stderr.rstrip().endswith(missing.encode())
            or os.path.lexists(helper.with_name(name)) or os.path.lexists(prefix / name)):
        return result
    with tempfile.TemporaryDirectory(prefix="xiaoke-account-", dir="/tmp") as folder:
        script = Path(folder) / helper.name
        _copy_system_script(helper, script)
        _copy_system_script(prefix / "bin" / name, script.with_name(name))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        return subprocess.run(["/usr/bin/python3", "-I", "-B", script, *arguments],
                              timeout=remaining, **pipes)


def account_profiles():
    # Each helper uses its own profile root, even if the previous data still exists.
    namespace = "workbench" if account_helper() == HELPER else "cage"
    return Path.home() / ".local/share" / namespace / "claude-accounts"


def audio_server_args():
    # Pulse honors PULSE_SERVER/PULSE_SINK and the server's configured default sink.
    if not os.environ.get("PULSE_SERVER"):
        for socket in (AUDIO, OLD_AUDIO):
            if socket.is_socket():
                return ["--server=unix:" + str(socket)]
    return []
