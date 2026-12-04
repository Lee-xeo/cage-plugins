"""Manage the native companion from the Cage settings view over MCP stdio."""

import json
from pathlib import Path
import sys
from turn_records import SESSION_ID, TurnRecorder, instant

runtime = None  # Only the Cage MCP entry point owns the overlay.


STATE_DIR = Path.home() / ".local" / "state" / "cage-xiaoke"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def tool(name, description, properties, required):
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required,
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    }


TOOLS = [
    tool("xiaoke_overlay_status", "查看默认 Claude Desktop 挂件的启动状态，可选读取已缓存的账号额度",
         {"includeQuota": {"type": "boolean"}}, []),
    tool("xiaoke_overlay_visible", "在默认 Claude Desktop 显示或隐藏小克",
         {"enabled": {"type": "boolean"}}, ["enabled"]),
]
TOOLS[-1]["annotations"]["readOnlyHint"] = False


def call_tool(params):
    name = params.get("name")
    args = params.get("arguments", {})
    try:
        if (name == "xiaoke_overlay_status" and isinstance(args, dict) and not (set(args) - {"includeQuota"})
              and type(args.get("includeQuota", False)) is bool and runtime):
            payload = runtime.status()
            if args.get("includeQuota"):
                from desktop_quota import read_cached_account_quota
                payload["quota"] = read_cached_account_quota()
        elif (name == "xiaoke_overlay_visible" and isinstance(args, dict) and set(args) == {"enabled"}
              and type(args["enabled"]) is bool and runtime):
            runtime.set_enabled(args["enabled"])
            payload = runtime.status()
        else:
            raise ValueError("工具名或参数无效。")
    except (OSError, ValueError) as error:
        message = str(error) if isinstance(error, ValueError) else "无法读取本地小克状态目录。"
        return {"isError": True, "content": [{"type": "text", "text": message}]}
    return {"structuredContent": payload, "content": [{"type": "text", "text": json.dumps(payload)}]}


def dispatch(request):
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or ("id" in request and type(request["id"]) not in (int, str))):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in request:
        return None
    response = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    params = request.get("params", {})
    if not isinstance(params, dict):
        response["error"] = {"code": -32602, "message": "Invalid params"}
    elif method == "initialize":
        version = params.get("protocolVersion")
        client = params.get("clientInfo")
        if (not isinstance(version, str) or not isinstance(params.get("capabilities"), dict)
                or not isinstance(client, dict) or not all(isinstance(client.get(k), str) for k in ("name", "version"))):
            response["error"] = {"code": -32602, "message": "Invalid initialize parameters"}
        else:
            response["result"] = {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}}, "serverInfo": {"name": "cage-xiaoke", "version": "0.1.0"},
            }
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list":
        if "cursor" in params:
            response["error"] = {"code": -32602, "message": "Invalid cursor"}
        else:
            response["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not isinstance(params.get("arguments", {}), dict):
            response["error"] = {"code": -32602, "message": "Expected a tool name and an arguments object"}
        elif not any(tool["name"] == name for tool in TOOLS):
            response["error"] = {"code": -32602, "message": "Unknown tool"}
        else:
            response["result"] = call_tool(params)
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


def invalid_number(value):
    raise ValueError("Non-JSON number: " + value)


def serve():
    version = None
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line.decode("utf-8"), parse_constant=invalid_number)
        except (UnicodeError, ValueError, RecursionError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            # The March 2025 protocol requires receivers to handle batches.
            # Later revisions removed them. Initialize itself is never batched.
            if isinstance(message, list) and message and version == "2025-03-26":
                response = [reply for item in message if (reply := dispatch(item)) is not None] or None
            else:
                response = dispatch(message)
                if isinstance(message, dict) and message.get("method") == "initialize" and response and "result" in response:
                    version = response["result"]["protocolVersion"]
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    from overlay_runtime import OverlayRuntime
    from bridge_marketplace import prepare_marketplace
    try:
        prepare_marketplace()
    except (OSError, ValueError):
        print("Xiaoke: could not prepare the optional local bridge marketplace.", file=sys.stderr, flush=True)
    runtime = OverlayRuntime()
    recorder = TurnRecorder(STATE_DIR)
    try:
        serve()
    finally:
        recorder.close()
        runtime.close()
