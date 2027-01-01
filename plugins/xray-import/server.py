"""Page-only stdio bridge. The CLI owns source storage and core validation."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

HERE = Path(__file__).absolute().parent
CONFIG = HERE.parent.parent / "config.json"
VERSION = json.loads((HERE / "plugin.json").read_bytes())["version"]
TYPES = {"hysteria2", "socks5", "http", "ss", "trojan", "vmess", "vless"}
FIELDS = {"name", "type", "server", "port", "username", "password", "uuid", "cipher", "alterId",
          "flow", "tls", "sni", "servername", "alpn", "pinSHA256", "up", "down", "dialer-proxy"}


def tool(name, description, properties):
    return {"name": name, "description": description, "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(properties), "additionalProperties": False}}


TOOLS = [
    tool("prepare_xray", "Start a one-time import after confirmation.", {}),
    tool("import_xray", "Import the reviewed proxy nodes and check the saved source.", {
        "request": {"type": "string", "pattern": "^[0-9a-f]{12}$"},
        "proxies": {"type": "array", "minItems": 1, "maxItems": 3000, "items": {"type": "object"}},
    }),
]


def executable():
    # No path from the selected document, page, project or current directory.
    names = {"darwin": ["cage"], "linux": ["claude-cage", "cage"], "win32": ["cage.exe"]}[sys.platform]
    paths = [Path(p) / name for name in names for p in os.get_exec_path() if os.path.isabs(p)]
    if sys.platform == "win32":
        import winreg
        try:
            key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
                paths.append(Path(winreg.QueryValueEx(entry, "InstallLocation")[0]) / "resources/cage.exe")
        except OSError:
            pass
    elif sys.platform == "darwin":
        paths += [Path.home() / ".local/bin/cage", Path.home() / "Applications/Cage.app/Contents/Resources/cage",
                  Path("/Applications/Cage.app/Contents/Resources/cage")]
    else:
        paths.append(Path("/usr/bin/claude-cage"))
    for path in paths:
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    raise FileNotFoundError()


def agent(cli, name, body=None):
    command = [name] if name == "capabilities" else ["call", name, "--scope", "local"]
    args = [str(cli), "agent", *command, "--config", str(CONFIG)]
    if body:
        args += ["--input", "-", "--wait", "30s"]
    # Three reads and one mutation stay within the view's 60 second limit.
    proc = subprocess.run(args, input=json.dumps(body).encode() if body else b"",
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=34 if body else 6,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    reply = json.loads(proc.stdout)
    if reply.get("protocol") != 1 or Path(reply.get("config_path", "")) != CONFIG:
        raise ValueError()
    if proc.returncode or reply.get("status") != "completed":
        if body:
            code = (reply.get("error") or {}).get("code")
            if code in ("job_failed", "invalid_input", "request_rejected", "state_conflict", "service_busy"):
                return {"rejected": True}
        raise ValueError()
    return reply["data"]


def verify(status, label, proxies, job, before):
    matches = [s for s in status["sources"] if s["name"] == label]
    if not matches and job.get("rejected"):
        return {"state": "rejected"}
    if len(matches) != 1:
        return {"state": "unknown"}
    src = matches[0]
    nodes = src["nodes"]
    skipped = [s["index"] for s in (src.get("skipped") or [])]
    if not all(type(i) is int and 1 <= i <= len(proxies) for i in skipped):
        return {"state": "unknown"}
    omitted = set(skipped)
    expected = [n for i, n in enumerate(proxies, 1) if i not in omitted]
    if (not nodes or src["remote"] or not src["id"] or len(expected) + len(skipped) != len(proxies)
            or len(nodes) != len(expected)):
        return {"state": "unknown"}
    for saved, wanted in zip(nodes, expected):
        if (not saved.get("id") or saved.get("blocked_reason") or saved.get("relay_required")
                or any(saved[k] != wanted[k] for k in ("name", "type", "server", "port"))):
            return {"state": "unknown"}
    info = job.get("proxy_import") or {}
    complete = (info.get("source_id") == src["id"] and info.get("imported") == len(nodes)
                and info.get("skipped") == len(skipped) and before["selected"] == status["selected"]
                and before.get("route") == status.get("route") and not job.get("network_check_failed")
                and not job.get("running") and not job.get("error") and not job.get("canceled"))
    return {"state": "done" if complete else "review", "imported": len(nodes), "skipped": skipped}


def import_nodes(request, proxies, authorized):
    if not re.fullmatch("[0-9a-f]{12}", request) or not isinstance(proxies, list) or not 1 <= len(proxies) <= 3000:
        raise ValueError()
    for node in proxies:
        if (not node.keys() <= FIELDS or node["type"] not in TYPES or
                not re.fullmatch(r"Xray #[1-9][0-9]{0,3}", node["name"])):
            raise ValueError()
    if HERE.parent.name != "plugins" or not CONFIG.is_file() or CONFIG.is_symlink():
        raise ValueError()
    cli = executable()
    ops = {op["name"] for op in agent(cli, "capabilities")["operations"]}
    if not {"proxy.status", "proxy.import"} <= ops:
        raise ValueError()
    before = agent(cli, "proxy.status")
    label = "Xray " + request
    # The workbench may replay a failed MCP call after restarting the service.
    # A replaced process has no outstanding ticket. It can only read the result.
    if not authorized or any(s["name"] == label for s in before["sources"]):
        return verify(before, label, proxies, {}, before)
    if not before["core_available"]:
        return {"state": "unavailable"}
    # The native YAML reader folds a literal U+0085 in a credential to a space.
    body = {"name": label, "content": json.dumps({"proxies": proxies})}
    try:
        job = agent(cli, "proxy.import", body)
    except Exception:
        job = {}
    try:
        return verify(agent(cli, "proxy.status"), label, proxies, job, before)
    except Exception:
        return {"state": "unknown"}


def main():
    ticket = None
    for line in sys.stdin.buffer:
        msg = params = args = None
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or "id" not in msg:
                continue
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            method, params = msg.get("method"), msg.get("params", {})
            if method == "initialize":
                reply["result"] = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "xray-import", "version": VERSION}}
            elif method == "ping":
                reply["result"] = {}
            elif method == "tools/list":
                reply["result"] = {"tools": TOOLS}
            elif method == "tools/call":
                name, args = params.get("name"), params.get("arguments", {})
                if name == "prepare_xray" and args == {}:
                    ticket = secrets.token_hex(6)
                    data = {"request": ticket}
                elif name == "import_xray" and set(args) == {"request", "proxies"}:
                    authorized, ticket = ticket is not None and ticket == args["request"], None
                    data = import_nodes(args["request"], args["proxies"], authorized)
                else:
                    raise ValueError()
                reply["result"] = {"structuredContent": data, "content": [{"type": "text", "text": "OK"}]}
            else:
                reply["error"] = {"code": -32601, "message": "Method not found"}
        except Exception:
            # Never echo the input, process errors, CLI replies or tracebacks.
            if not isinstance(msg, dict) or "id" not in msg:
                continue
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {
                "isError": True, "content": [{"type": "text", "text": "Unavailable"}]}}
        finally:
            del line, msg, params, args
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
