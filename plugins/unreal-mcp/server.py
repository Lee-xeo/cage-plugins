"""Expose a fixed catalog of Unreal Editor tools over stdio."""

import json
import os
import sys
from pathlib import Path

from unreal_http import EditorError, EditorSession, PROTOCOL, PROTOCOLS, load_json


HERE = Path(__file__).resolve().parent
TOOLS = json.loads((HERE / "tools.json").read_text(encoding="utf-8"))
TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
VERSION = json.loads((HERE / "plugin.json").read_text(encoding="utf-8"))["version"]
TOOL_SEARCH = {"call_tool", "list_toolsets", "describe_toolset"}
MAX_REQUEST = 4 * 1024 * 1024


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def error_reply(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def as_tool_result(value, *, error=False):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)
    result = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


def validate_tool_call(params):
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOL_SCHEMAS:
        raise RpcError(-32602, "Unknown Unreal Editor tool.")
    arguments = params.get("arguments", {})
    schema = TOOL_SCHEMAS[name]
    properties = schema["properties"]
    if (
        not isinstance(arguments, dict)
        or arguments.keys() - properties.keys()
        or set(schema.get("required", ())) - arguments.keys()
    ):
        raise RpcError(-32602, "Invalid Unreal Editor tool arguments.")
    for key, value in arguments.items():
        rule = properties[key]
        if rule["type"] == "string":
            valid = isinstance(value, str) and rule["minLength"] <= len(value) <= rule["maxLength"] and value.strip()
        else:
            valid = isinstance(value, dict)
            if valid and key == "arguments" and name == "unreal_get_prompt":
                valid = all(isinstance(item, str) for item in value.values())
        if not valid:
            raise RpcError(-32602, "Invalid Unreal Editor tool arguments.")
    return name, arguments


def upstream_tool(editor, name, arguments):
    result = editor.rpc("tools/call", {"name": name, "arguments": arguments})
    if not isinstance(result.get("content"), list):
        raise EditorError("Unreal Editor returned an invalid tool result.")
    return result


def run_tool(editor, name, args):
    if name == "unreal_list_tools":
        return as_tool_result(editor.rpc("tools/list", args))
    if name == "unreal_list_prompts":
        result = editor.rpc("prompts/list", args) if "prompts" in editor.capabilities else {"prompts": []}
        return as_tool_result(result)
    if name == "unreal_get_prompt":
        if "prompts" not in editor.capabilities:
            raise EditorError("The running Unreal Editor does not provide prompts.")
        return as_tool_result(editor.rpc("prompts/get", args))
    # In 5.8 the gateway advertises all three Tool Search commands in one list.
    listing = editor.rpc("tools/list")
    tools = listing.get("tools")
    if not isinstance(tools, list):
        raise EditorError("Unreal Editor returned an invalid tool catalog.")
    native_names = {tool["name"] for tool in tools if isinstance(tool, dict) and isinstance(tool.get("name"), str)}
    if name in ("unreal_list_toolsets", "unreal_describe_toolset"):
        if not TOOL_SEARCH <= native_names:
            raise EditorError("Tool Search is disabled. Use unreal_list_tools to discover the available tools.")
        return upstream_tool(editor, name.removeprefix("unreal_"), args)
    tool_name = args["tool_name"]
    toolset = args.get("toolset_name")
    arguments = args.get("arguments", {})
    if TOOL_SEARCH <= native_names:
        if toolset:
            tool_name = tool_name.removeprefix(toolset + ".")
            return upstream_tool(editor, "call_tool", {
                "toolset_name": toolset, "tool_name": tool_name, "arguments": arguments,
            })
        if tool_name not in TOOL_SEARCH:
            return upstream_tool(editor, "call_tool", {"tool_name": tool_name, "arguments": arguments})
    elif toolset and not tool_name.startswith(toolset + "."):
        tool_name = toolset + "." + tool_name
    return upstream_tool(editor, tool_name, arguments)


def open_editor():
    return EditorSession(
        os.environ.get("UNREAL_MCP_ADDRESS", "127.0.0.1"),
        os.environ.get("UNREAL_MCP_PORT", "8000"),
    )


def answer(method, params, editor_factory):
    if method == "initialize":
        requested = params.get("protocolVersion")
        return {
            "protocolVersion": requested if requested in (*PROTOCOLS, "2024-11-05") else PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "Unreal Editor", "version": VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "prompts/list":
        return {"prompts": []}
    if method == "tools/call":
        name, args = validate_tool_call(params)
        try:
            with editor_factory() as editor:
                return run_tool(editor, name, args)
        except EditorError as error:
            return as_tool_result(str(error), error=True)
    raise RpcError(-32601, "Method not found.")


def handle_line(line, editor_factory=open_editor):
    try:
        request = load_json(line)
    except (ValueError, RecursionError):
        return error_reply(None, -32700, "Parse error.")
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return error_reply(None, -32600, "Invalid request.")
    if "id" not in request:
        return None  # Notifications must not receive a response.
    request_id = request["id"]
    if type(request_id) not in (str, int):
        return error_reply(None, -32600, "Invalid request ID.")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error_reply(request_id, -32602, "Invalid parameters.")
    try:
        result = answer(request["method"], params, editor_factory)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except RpcError as error:
        return error_reply(request_id, error.code, str(error))
    except (ValueError, RecursionError):
        return error_reply(request_id, -32603, "Invalid Unreal Editor response.")


def main():
    source = sys.stdin.buffer
    for line in iter(lambda: source.readline(MAX_REQUEST + 1), b""):
        if len(line) > MAX_REQUEST:
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_REQUEST + 1)
            reply = error_reply(None, -32600, "Request exceeds the size limit.")
        elif line.strip():
            reply = handle_line(line)
        else:
            continue
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
