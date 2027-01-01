"""Page-only MCP service. One stdio reader serializes all preset changes."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).absolute().parent
PROFILE = HERE.parent.parent
CONFIG = PROFILE / "config.json"
STORE = PROFILE / "node-locale.json"
VERSION = json.loads((HERE / "plugin.json").read_bytes())["version"]
FIELDS = ("timezone", "locale", "browser_language")
REQUIRED = {"status", "proxy.status", "proxy.select", "proxy.restart", "settings.get", "settings.patch"}


class Failure(Exception):
    """Only message keys reach the view. CLI output can contain private data."""


def executable():
    # Use only the workbench host's installed commands. Never accept a path from the view.
    paths = [Path(p) for p in os.get_exec_path() if os.path.isabs(p)]
    names = ("cage.exe",) if os.name == "nt" else ("claude-cage", "cage")
    candidates = [p / name for p in paths for name in names]
    if sys.platform == "darwin":
        candidates += [Path.home() / ".local/bin/cage", Path.home() / "Applications/Cage.app/Contents/Resources/cage",
                       Path("/Applications/Cage.app/Contents/Resources/cage")]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    raise Failure("cli")


class Workbench:
    def __init__(self):
        self.cli = executable()
        self.until = time.monotonic() + 53  # The page host has a 60-second call limit.
        available = self.call("capabilities")["operations"]
        if not REQUIRED.issubset(op["name"] for op in available):
            raise Failure("cli")

    def call(self, name, body=None):
        args = [str(self.cli), "agent"]
        args += [name] if name == "capabilities" else ["call", name, "--scope", "local"]
        args += ["--config", str(CONFIG)]
        remaining = int(self.until - time.monotonic())
        writing = body is not None and not body.get("dry_run")
        timeout = min(remaining, 7)
        if body is not None:
            args += ["--input", "-"]
        if writing:
            timeout = min(remaining - 7, 16 if name.startswith("proxy.") else 38)
            args += ["--wait", f"{timeout - 2}s"]
        if timeout < 3:
            raise Failure("pending")
        try:
            proc = subprocess.run(args, input=json.dumps(body).encode() if body is not None else b"",
                                  capture_output=True, timeout=timeout,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            reply = json.loads(proc.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise Failure("pending")
        if reply.get("protocol") != 1 or Path(reply.get("config_path", "")) != CONFIG:
            raise Failure("cli")
        if proc.returncode or reply.get("status") != "completed":
            code = (reply.get("error") or {}).get("code")
            if reply.get("status") == "accepted" or code in ("wait_timeout", "outcome_unknown", "job_not_found"):
                raise Failure("pending")
            raise Failure({
                "controller_mismatch": "cli", "config_path_mismatch": "cli",
                "account_locked": "locked", "service_busy": "pending", "job_canceled": "canceled",
            }.get(code, "invalid" if body and not writing else "failed"))
        return reply["data"]

    def snapshot(self):
        proxy = self.call("proxy.status")
        nodes = {}
        for source in proxy["sources"]:
            for node in source["nodes"]:
                key = node["id"]
                label = " · ".join("".join(c for c in value if c.isprintable())[:80]
                                   for value in (node["name"], source["name"], key[:6]))
                nodes[key] = dict(label=label, blocked=bool(node.get("blocked_reason")),
                                  relay=bool(node.get("relay_required")))
        settings = self.call("settings.get")
        status = self.call("status")
        if status.get("account_locked"):
            raise Failure("locked")
        flags = (proxy["active"], proxy["running"], status["vm_running"], status["ready"],
                 status["network_paused"], status["job"]["running"])
        if not all(isinstance(flag, bool) for flag in flags):
            raise Failure("cli")
        return dict(nodes=nodes, selected=proxy["selected"], active=proxy["active"], core=proxy["running"],
                    chain=len(proxy.get("route") or []) > 1 or bool(proxy.get("route_error")),
                    running=status["vm_running"] or status["ready"], paused=status["network_paused"],
                    busy=status["job"]["running"] or bool(status.get("untracked_base_build")),
                    settings={k: settings[k] for k in (*FIELDS, "auto_timezone", "auto_language")})


def valid(values):
    return (isinstance(values, dict) and set(values) == set(FIELDS)
            and all(isinstance(v, str) and 0 < len(v) <= 128 for v in values.values())
            and re.fullmatch(r"[A-Za-z0-9_+/-]+", values["timezone"])
            and re.fullmatch(r"[A-Za-z]{2,3}_[A-Za-z]{2,3}\.UTF-8", values["locale"])
            and re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", values["browser_language"]))


def presets():
    try:
        if not STORE.is_symlink():
            data = json.loads(STORE.read_bytes())
            if isinstance(data, dict) and all(re.fullmatch("[a-f0-9]{24}", k) and valid(v) for k, v in data.items()):
                return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        pass
    raise Failure("file")


def persist(data):
    if not data:
        STORE.unlink()
        return
    tmp = tempfile.NamedTemporaryFile(dir=PROFILE, delete=False)
    try:
        with tmp:
            tmp.write(json.dumps(data, indent=2).encode())
        os.replace(tmp.name, STORE)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def plan(state, node, preset):
    if state["running"] or state["busy"]:
        raise Failure("stopFirst")
    target = state["nodes"].get(node)
    if not target or target["blocked"] or not preset:
        raise Failure("unavailable")
    patch = dict(preset, auto_timezone=False, auto_language=False)
    same = state["selected"] == node and state["active"]
    if not same and (target["relay"] or state["chain"]):
        raise Failure("relay")
    if same and state["settings"] == patch:
        raise Failure("same")
    if not same:
        return patch, "proxy.select"
    return patch, None if state["core"] else "proxy.restart"


def apply(workbench, node, patch, operation, before):
    submitted = False
    try:
        if operation:
            workbench.call(operation, {"node_id": node} if operation == "proxy.select" else {})
            state = workbench.snapshot()
            if state["paused"]:
                raise Failure("rePaused")
            if state["running"] or state["busy"]:
                raise Failure("stale")
            if state["selected"] != node or not state["active"] or not state["core"]:
                raise Failure("failed")
            if state["settings"] == patch:
                return state
            if state["settings"] != before["settings"]:
                raise Failure("stale")
        submitted = True
        workbench.call("settings.patch", {"patch": patch})
        state = workbench.snapshot()
        if state["running"] or state["busy"]:
            raise Failure("stale")
        if state["selected"] != node or not state["active"] or state["settings"] != patch:
            raise Failure("failed")
        return state
    except Exception as exc:
        # A failed job can already have committed. Read back each effect independently.
        result = list(exc.args) if isinstance(exc, Failure) else ["failed"]
        if not submitted:
            result.append("noPatch")
        try:
            p = workbench.call("proxy.status")
            result.append("targetYes" if p["selected"] == node and p["active"] else "targetNo")
        except Exception:
            result.append("targetUnknown")
        try:
            settings = workbench.call("settings.get")
            result.append("regionYes" if all(settings[k] == v for k, v in patch.items()) else "regionNo")
        except Exception:
            result.append("regionUnknown")
        raise Failure(*result)


def tool(action, description, *keys):
    return {"name": "node_locale_" + action, "description": description, "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "required": list(keys), "additionalProperties": False,
                            "properties": {k: {"type": "boolean" if k == "confirmed" else "string"} for k in keys}}}


TOOLS = [
    tool("list", "读取出口和区域预设。"),
    tool("save", "保存一个出口的区域预设。", "node_id", *FIELDS),
    tool("remove", "删除一个出口的区域预设。", "node_id"),
    tool("preview", "核对预设和应用条件。", "node_id"),
    tool("apply", "确认或取消刚预览的预设。", "ticket", "confirmed"),
]
pending = None


def call(name, args):
    global pending
    if (HERE.parent.name != "plugins" or HERE.parent.is_symlink() or HERE.is_symlink()
            or CONFIG.is_symlink() or not CONFIG.is_file()):
        raise Failure("cli")
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if not schema or not isinstance(args, dict) or set(args) != set(schema["required"]) or not all(
            isinstance(v, bool if k == "confirmed" else str) for k, v in args.items()):
        raise Failure("invalid")
    if name == "node_locale_apply":
        # The host can restart and replay a failed MCP call. Never replay a write.
        if not pending or args["ticket"] != pending[0]:
            raise Failure("stale")
        _, expires, node, preset, before = pending
        pending = None
        if not args["confirmed"]:
            return {"canceled": True}
        workbench = Workbench()
        state = workbench.snapshot()
        data = presets()
        if time.monotonic() > expires or state != before or data.get(node) != preset:
            raise Failure("stale")
        patch, operation = plan(state, node, preset)
        return dict(apply(workbench, node, patch, operation, state), presets=data)

    data = presets()
    node = args.get("node_id")
    if node is not None and not re.fullmatch("[a-f0-9]{24}", node):
        raise Failure("invalid")
    if name == "node_locale_remove":
        if node in data:
            del data[node]
            persist(data)
        return {"presets": data}
    workbench = Workbench()
    state = workbench.snapshot()
    if name == "node_locale_list":
        return dict(state, presets=data)
    if name == "node_locale_save":
        values = {k: args[k] for k in FIELDS}
        if node not in state["nodes"] or state["nodes"][node]["blocked"]:
            raise Failure("unavailable")
        if not valid(values):
            raise Failure("invalid")
        if values != data.get(node):
            # The workbench has IANA data even on hosts without a system time zone database.
            workbench.call("settings.patch", {"patch": values, "dry_run": True})
            data[node] = values
            persist(data)
        return dict(state, presets=data)
    preset = data.get(node)
    patch, _ = plan(state, node, preset)
    workbench.call("settings.patch", {"patch": patch, "dry_run": True})
    ticket = secrets.token_urlsafe(16)
    pending = (ticket, time.monotonic() + 120, node, preset, state)
    return dict(ticket=ticket, label=state["nodes"][node]["label"], paused=state["paused"], **preset)


def respond(method, params):
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "node-locale", "version": VERSION}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            data = call(params.get("name"), params.get("arguments", {}))
            return {"structuredContent": data, "content": [{"type": "text", "text": "OK"}]}
        except Failure as exc:
            keys = exc.args
        except OSError:
            keys = ("file",)
        except Exception:
            keys = ("failed",)
        return {"isError": True, "content": [{"type": "text", "text": key} for key in keys]}


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "id" not in msg:
                continue
            result = respond(msg["method"], msg.get("params", {}))
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
            print(json.dumps(reply), flush=True)
        except (ValueError, KeyError, TypeError):
            continue
