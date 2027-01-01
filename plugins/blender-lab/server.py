"""Blender Lab MCP client. Only Blender executes the Python sent over TCP."""
import json
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time


TOOLS = json.loads(Path(__file__).with_name("tools.json").read_text(encoding="utf-8"))
MAX_REPLY = 256 * 1024
SCENE = """\
import bpy
from itertools import islice

scene = bpy.context.scene
count = len(scene.objects)
result = {
    "scene": scene.name,
    "frame": scene.frame_current,
    "object_count": count,
    "objects": [{"name": obj.name, "type": obj.type} for obj in islice(scene.objects, 50)],
    "truncated": count > 50,
}
"""


class ToolError(Exception):
    """A failure to return as an MCP tool result, keeping the session alive."""


def read_reply(conn):
    # Bound the whole read, even if a different service keeps sending bytes.
    deadline = time.monotonic() + 15
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        conn.settimeout(remaining)
        chunk = conn.recv(16384)
        if not chunk:
            raise ConnectionError("missing terminator")
        part, end, _ = chunk.partition(b"\0")
        data.extend(part)
        if len(data) > MAX_REPLY:
            raise ValueError("reply too large")
        if end:
            return json.loads(data.decode("utf-8"))


def execute(code):
    port = os.environ.get("BLENDER_LAB_PORT", "9876")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ToolError("Set the Blender Lab MCP port to a number from 1 to 65535.")
    request = json.dumps({"type": "execute", "code": code, "strict_json": True},
                         ensure_ascii=False).encode("utf-8") + b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        try:
            conn.connect(("127.0.0.1", int(port)))
        except OSError:
            raise ToolError(f"Cannot connect to 127.0.0.1:{port}. Start the Blender Lab MCP "
                            "server in Blender and check its port.")
        try:
            conn.sendall(request)
            reply = read_reply(conn)
            if not isinstance(reply, dict):
                raise ValueError()
            if reply.get("status") == "error" and isinstance(reply.get("message"), str):
                raise ToolError("Blender Lab reported an error. Check for partial changes before "
                                "running more code. " + reply["message"][:2048])
            if reply.get("status") != "ok" or not isinstance(reply.get("result"), dict):
                raise ValueError()
            if code == SCENE:
                objects = reply["result"].get("objects")
                if not isinstance(objects, list) or len(objects) > 50:
                    raise ValueError()
            output = {"result": reply["result"]}
            for key in ("stdout", "stderr"):
                if key in reply:
                    if not isinstance(reply[key], str):
                        raise ValueError()
                    output[key] = reply[key]
            return json.dumps(output, ensure_ascii=False, allow_nan=False)
        except (OSError, ValueError, RecursionError):
            # A transport error at the MCP layer may trigger a replay by the caller.
            raise ToolError(f"No valid Blender Lab reply from 127.0.0.1:{port} within 15 seconds "
                            "and 256 KiB. Check whether the community BlenderMCP add-on owns this "
                            "port. Execution outcome unknown. Check Blender before retrying.")


def call(name, args):
    if name == "blender_lab_scene_summary" and args == {}:
        return execute(SCENE)
    if name == "blender_lab_execute_python" and isinstance(args, dict) and args.keys() == {"code"}:
        code = args["code"]
        if isinstance(code, str) and code.strip() and "\0" not in code:
            encoded = json.dumps(args, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) <= 4000:
                return execute(code)
        raise ToolError("Provide non-empty Python source in code, within 4000 bytes of JSON arguments.")
    raise ToolError("Unknown tool or invalid arguments.")


def tool_error(message):
    return {"result": {"isError": True, "content": [{"type": "text", "text": message}]}}


def answer(request):
    method = request.get("method")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return {"error": {"code": -32602, "message": "Invalid parameters"}}
    if method == "initialize":
        return {"result": {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "blender-lab", "version": "0.1.0"},
        }}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            text = call(params.get("name"), params.get("arguments", {}))
        except (ToolError, UnicodeError, OSError) as error:
            return tool_error(str(error))
        return {"result": {"content": [{"type": "text", "text": text}]}}
    return {"error": {"code": -32601, "message": "Method not found"}}


def write_reply(request, reply):
    reply["jsonrpc"] = "2.0"
    reply["id"] = request.get("id") if isinstance(request, dict) else None
    sys.stdout.buffer.write(json.dumps(reply).encode("ascii") + b"\n")
    sys.stdout.buffer.flush()


def main():
    # Serialize complete replies and the transition back to idle together.
    lock = threading.Lock()
    busy = False

    def run_tool(request):
        nonlocal busy
        try:
            reply = answer(request)
        except Exception:
            # A worker failure must not leave the session stuck or cause a replay.
            reply = tool_error("Unexpected failure. Execution outcome unknown. Check Blender before retrying.")
        with lock:
            busy = False
            write_reply(request, reply)

    # Binary stdio avoids the Windows console code page for non-ASCII names.
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            request = None
            reply = {"error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                reply = {"error": {"code": -32600, "message": "Invalid request"}}
            elif request.get("id") is None:
                continue
            elif type(request["id"]) not in (int, str):
                reply = {"error": {"code": -32600, "message": "Invalid request ID"}}
                request = None
            elif request.get("method") == "tools/call":
                # Never queue Python behind a slow call: it may be cancelled while waiting.
                with lock:
                    if not busy:
                        busy = True
                        threading.Thread(target=run_tool, args=(request,)).start()
                        continue
                reply = tool_error("Blender Lab is busy. This request was not sent to Blender.")
            else:
                reply = answer(request)
        with lock:
            write_reply(request, reply)


if __name__ == "__main__":
    main()
