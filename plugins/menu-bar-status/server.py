#!/usr/bin/env python3
"""Shows, hides and reports on the menu bar status icon.

The app ships inside this plugin under app/. Showing it copies the app to
the user's Application Support folder and opens that copy, so the running app
does not depend on the plugin folder, which is replaced on every update.

What a tool returns goes to the model, so it never names a path on this
computer: a failure is reported in general words, and the particulars go to
stderr, which stays in the host's log.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

VERSION = "0.1.2"
PROCESS = "CageBar"
BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "CageBar.app")
INSTALL_DIR = os.path.expanduser("~/Library/Application Support/CageBar")
INSTALLED = os.path.join(INSTALL_DIR, "CageBar.app")
# Records which build of the bundled app the installed copy was made from.
RECEIPT = os.path.join(INSTALL_DIR, "installed.json")
BINARY = os.path.join("Contents", "MacOS", "CageBar")
COMMAND_TIMEOUT = 15
NO_INPUT = {"type": "object", "properties": {}, "additionalProperties": False}

TOOLS = [
    {
        "name": "show_menu_bar_icon",
        "description": "Puts a status icon in the macOS menu bar. Clicking the icon opens a panel "
                       "listing running sessions and each Claude account's five-hour and seven-day quota.",
        "inputSchema": NO_INPUT,
    },
    {
        "name": "hide_menu_bar_icon",
        "description": "Removes the status icon from the macOS menu bar by quitting its app.",
        "inputSchema": NO_INPUT,
    },
    {
        "name": "menu_bar_icon_status",
        "description": "Reports whether the status icon is currently in the macOS menu bar.",
        "inputSchema": NO_INPUT,
    },
]


class Failure(Exception):
    """A tool could not do its work. The message is what the model is told."""


def note(*parts):
    """Particulars of a failure, for the host's log only."""
    print("menu-bar-status:", *parts, file=sys.stderr, flush=True)


def run(*command):
    """The finished command, or None when it could not be run or took too long."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        note("could not run", command[0], "-", repr(error))
        return None


def user_processes(tool, *options):
    """pgrep or pkill, limited to this user's own processes of the app."""
    return run("/usr/bin/" + tool, "-u", str(os.getuid()), *options, "-x", PROCESS)


def is_running():
    found = user_processes("pgrep")
    if found is None or found.returncode not in (0, 1):
        note("pgrep failed:", found and found.stderr.strip())
        raise Failure("Could not find out whether the status icon is in the menu bar.")
    return found.returncode == 0


def wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def quit_app():
    """Asks the app to quit, then forces it, and confirms that it is gone."""
    user_processes("pkill")
    if wait_until(lambda: not is_running(), 3):
        return
    note("the app ignored the request to quit; forcing it")
    user_processes("pkill", "-9")
    if not wait_until(lambda: not is_running(), 2):
        raise Failure("The status icon's app did not quit.")


def fingerprint(folder):
    """One digest over every file under folder: its path, kind and contents."""
    if os.path.islink(folder) or not os.path.isdir(folder):
        return None
    digest = hashlib.sha256()
    for parent, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(files + [f for f in folders if os.path.islink(os.path.join(parent, f))]):
            path = os.path.join(parent, name)
            digest.update(os.path.relpath(path, folder).encode() + b"\0")
            if os.path.islink(path):
                digest.update(b"link\0" + os.readlink(path).encode() + b"\0")
            else:
                with open(path, "rb") as handle:
                    digest.update(b"file\0" + hashlib.sha256(handle.read()).digest())
    return digest.hexdigest()


def read_receipt():
    try:
        with open(RECEIPT, encoding="utf-8") as handle:
            receipt = json.load(handle)
        return receipt if isinstance(receipt, dict) else {}
    except (OSError, ValueError):
        return {}


def up_to_date():
    """Whether the installed copy is the bundled build, whole and unaltered.

    Signing can change the copy, so it is compared not with the bundled app
    but with what the receipt says the copy was right after it was installed.
    """
    receipt = read_receipt()
    return (receipt.get("bundled") == fingerprint(BUNDLED)
            and receipt.get("installed") is not None
            and receipt.get("installed") == fingerprint(INSTALLED))


def remove(path):
    """Removes whatever is at path: a folder, or a file or link in its place."""
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.exists(path):
        shutil.rmtree(path)


def install():
    """Replaces the installed copy with the bundled app."""
    try:
        os.makedirs(INSTALL_DIR, exist_ok=True)
        remove(RECEIPT)
        remove(INSTALLED)
        shutil.copytree(BUNDLED, INSTALLED)
        # Copying a plugin between machines can drop the executable bit and
        # with it the signature Apple silicon requires; restore both.
        os.chmod(os.path.join(INSTALLED, BINARY), 0o755)
    except OSError as error:
        note("install failed:", repr(error))
        raise Failure("Could not put the status icon's app in place.") from None
    verified = run("/usr/bin/codesign", "--verify", INSTALLED)
    if verified is None or verified.returncode != 0:
        signed = run("/usr/bin/codesign", "--force", "--sign", "-", INSTALLED)
        if signed is None or signed.returncode != 0:
            note("codesign failed:", signed and signed.stderr.strip())
            raise Failure("Could not sign the status icon's app.")
    try:
        with open(RECEIPT, "w", encoding="utf-8") as handle:
            json.dump({"bundled": fingerprint(BUNDLED), "installed": fingerprint(INSTALLED)}, handle)
    except OSError as error:
        # Without a receipt the next call installs again; nothing is broken.
        note("could not write the receipt:", repr(error))


def show():
    if not os.path.isfile(os.path.join(BUNDLED, BINARY)):
        note("the bundled app is missing at", BUNDLED)
        raise Failure("This plugin's copy of the app is missing. Reinstall the plugin.")
    running = is_running()
    current = up_to_date()
    if running and current:
        return "The status icon is already in the menu bar."
    if running:
        # The plugin was updated while an older build of the app kept running.
        quit_app()
    if not current:
        install()
    opened = run("/usr/bin/open", INSTALLED)
    if opened is None or opened.returncode != 0:
        note("open failed:", opened and opened.stderr.strip())
        raise Failure("Could not open the status icon's app.")
    if not wait_until(is_running, 5):
        raise Failure("The status icon's app did not start.")
    if running:
        return "The status icon was updated to this plugin's version and is in the menu bar again."
    return "The status icon is now in the menu bar. Click it to see running sessions and account quota."


def hide():
    if not is_running():
        return "The status icon was not in the menu bar."
    quit_app()
    return "The status icon has been removed from the menu bar."


def status():
    return "The status icon is in the menu bar." if is_running() else "The status icon is not in the menu bar."


ACTIONS = {"show_menu_bar_icon": show, "hide_menu_bar_icon": hide, "menu_bar_icon_status": status}


def text_result(text, is_error=False):
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def handle_call(tool_name):
    action = ACTIONS.get(tool_name) if isinstance(tool_name, str) else None
    if action is None:
        return text_result("unknown tool", is_error=True)
    if sys.platform != "darwin":
        return text_result("This needs macOS.", is_error=True)
    try:
        return text_result(action())
    except Failure as failure:
        return text_result(str(failure), is_error=True)
    except Exception as error:  # Anything unforeseen: the particulars may name paths.
        note("unexpected failure in", tool_name, "-", repr(error))
        return text_result("The status icon could not be changed.", is_error=True)


def answer(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {
            "protocolVersion": version if isinstance(version, str) else "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "menu-bar-status", "version": VERSION},
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return handle_call(params.get("name"))
    if method == "ping":
        return {}
    return None


def error_reply(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def reply_to(line):
    """The reply to one line of input, or None when none is due."""
    try:
        request = json.loads(line)
    except ValueError:
        return error_reply(None, -32700, "parse error")
    if not isinstance(request, dict):
        return error_reply(None, -32600, "invalid request")
    if "id" not in request:
        return None  # A notification.
    request_id = request["id"]
    if isinstance(request_id, (dict, list)):
        return error_reply(None, -32600, "invalid request")
    params = request.get("params")
    try:
        result = answer(request.get("method"), params if isinstance(params, dict) else {})
    except Exception as error:  # The server must outlive any one request.
        note("unexpected failure answering a request -", repr(error))
        return error_reply(request_id, -32603, "internal error")
    if result is None:
        return error_reply(request_id, -32601, "method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main():
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        reply = reply_to(line)
        if reply is None:
            continue
        try:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        except OSError:
            return  # Nobody is reading any more.


if __name__ == "__main__":
    main()
