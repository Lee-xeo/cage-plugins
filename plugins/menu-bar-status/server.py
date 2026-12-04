#!/usr/bin/env python3
"""Shows, hides and reports on the menu bar status icon.

The app ships inside this plugin under app/. Showing it copies the app to
the user's Application Support folder and opens that copy, so the running app
does not depend on the plugin folder, which is replaced on every update.
"""
import json
import os
import shutil
import subprocess
import sys

BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "CageBar.app")
INSTALL_DIR = os.path.expanduser("~/Library/Application Support/CageBar")
INSTALLED = os.path.join(INSTALL_DIR, "CageBar.app")
BINARY = os.path.join("Contents", "MacOS", "CageBar")
PLIST = os.path.join("Contents", "Info.plist")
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


def run(*command):
    return subprocess.run(command, capture_output=True, text=True)


def is_running():
    return run("/usr/bin/pgrep", "-x", "CageBar").returncode == 0


def read(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def install():
    """Copies the bundled app into place unless the same build is already there."""
    same = all(
        read(os.path.join(BUNDLED, part)) == read(os.path.join(INSTALLED, part))
        for part in (BINARY, PLIST)
    )
    if not same or not os.path.isdir(INSTALLED):
        os.makedirs(INSTALL_DIR, exist_ok=True)
        shutil.rmtree(INSTALLED, ignore_errors=True)
        shutil.copytree(BUNDLED, INSTALLED)
    # Copying a plugin between machines can drop the executable bit and with
    # it the signature Apple silicon requires; restore both.
    os.chmod(os.path.join(INSTALLED, BINARY), 0o755)
    if run("/usr/bin/codesign", "--verify", INSTALLED).returncode != 0:
        signed = run("/usr/bin/codesign", "--force", "--sign", "-", INSTALLED)
        if signed.returncode != 0:
            raise RuntimeError("Could not sign the app: " + signed.stderr.strip())


def show():
    if is_running():
        return "The status icon is already in the menu bar."
    if not os.path.isfile(os.path.join(BUNDLED, BINARY)):
        raise RuntimeError("The plugin is missing its app at " + BUNDLED)
    install()
    opened = run("/usr/bin/open", INSTALLED)
    if opened.returncode != 0:
        raise RuntimeError("Could not open the app: " + opened.stderr.strip())
    return "The status icon is now in the menu bar. Click it to see running sessions and account quota."


def hide():
    if not is_running():
        return "The status icon was not in the menu bar."
    run("/usr/bin/pkill", "-x", "CageBar")
    return "The status icon has been removed from the menu bar."


def status():
    return "The status icon is in the menu bar." if is_running() else "The status icon is not in the menu bar."


ACTIONS = {"show_menu_bar_icon": show, "hide_menu_bar_icon": hide, "menu_bar_icon_status": status}


def handle_call(tool_name):
    action = ACTIONS.get(tool_name)
    if action is None:
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool: " + tool_name}]}
    if sys.platform != "darwin":
        return {"isError": True, "content": [{"type": "text", "text": "This needs macOS."}]}
    try:
        return {"content": [{"type": "text", "text": action()}]}
    except (OSError, RuntimeError) as error:
        return {"isError": True, "content": [{"type": "text", "text": str(error)}]}


def answer(message):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "menu-bar-status", "version": "0.1.0"},
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return handle_call(params.get("name", ""))
    if method == "ping":
        return {}
    return None


def main():
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        request = json.loads(line)
        if "id" not in request:
            continue
        result = answer(request)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
