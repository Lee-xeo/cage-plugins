"""Guest integration paths for the default Cage desktop, including live upgrades."""

import os
from pathlib import Path
import stat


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
