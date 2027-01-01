"""Page-only JSON-RPC server. No paths, flags or commands are accepted from the page."""
import json
from pathlib import Path
import subprocess
import sys


TOOLS = [{"name": "color_emoji_" + action, "description": description,
          "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
          "_meta": {"ui": {"visibility": ["app"]}}}
         for action, description in (
             ("status", "Check the installed fonts and color emoji setting."),
             ("apply", "Apply color emoji fallback to local copies of DejaVu fonts."),
             ("restore", "Remove the color emoji setting and unchanged copies."))]
# Snapshot the packaged helper at startup. Never import from a writable
# working directory or execute a caller-provided script with sudo.
HELPER = Path(__file__).with_name("fonts.py").read_bytes()


def operate(action):
    try:
        if sys.platform != "linux" or Path("/etc/debian_version").read_text().strip().split(".")[0] != "13":
            return {"state": "missing", "active": False, "restorable": False, "error": "missing"}
        command = ["/usr/bin/python3", "-I", "-S", "-B", "-", action]
        if action != "status":
            command = ["/usr/bin/sudo", "-n", "--", *command]
        result = subprocess.run(command, input=HELPER, capture_output=True, cwd="/", timeout=40)
        if result.returncode:
            raise PermissionError
        return json.loads(result.stdout)
    except (FileNotFoundError, PermissionError):
        if action != "status":
            return {**operate("status"), "error": "denied"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {"state": "failed", "error": "failed"}


def answer(request):
    method = request.get("method")
    params = request.get("params") or {}
    if not isinstance(params, dict):
        return None
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "color-emoji", "version": "0.1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        if params.get("arguments", {}) != {} or name not in [tool["name"] for tool in TOOLS]:
            return {"isError": True, "content": [{"type": "text", "text": "Invalid operation."}]}
        report = operate(name.removeprefix("color_emoji_"))
        return {"content": [{"type": "text", "text": json.dumps(report)}],
                "structuredContent": report, "isError": "error" in report}


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        result = answer(request)
        if result is None:
            reply["error"] = {"code": -32601, "message": "Method not found."}
        else:
            reply["result"] = result
        print(json.dumps(reply), flush=True)
