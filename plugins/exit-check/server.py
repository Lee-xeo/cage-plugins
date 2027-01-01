"""One app-only exit check at a time. No profile files, credentials or raw CLI results in the page."""
from dataclasses import dataclass
from ipaddress import IPv4Address, ip_address
import json
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys


HERE = Path(__file__).resolve().parent
CONFIG = Path.home() / ".claude-cage" / "config.json"
OPERATIONS = {"status", "proxy.status", "settings.get", "settings.probe", "settings.patch", "proxy.edit-node"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COUNT = 4


class Failure(Exception):
    def __init__(self, code, *, saved=False, measured=""):
        self.code, self.saved, self.measured = code, saved, measured


def public_ipv4(value):
    try:
        ip = IPv4Address(value)
        return str(ip) == value and ip.is_global and not ip.is_multicast
    except ValueError:
        return False


def domain(server):
    try:
        ip_address(server)
        return False
    except ValueError:
        return bool(server)


def resolve(server):
    # The system resolver can block past the view's 60 s deadline. This is
    # optional evidence, so bound it separately from the native exit probe.
    try:
        child = subprocess.run([sys.executable, "-I", "-B", __file__, "--resolve"],
                               input=server.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=3, creationflags=NO_WINDOW)
        return sorted(set(child.stdout.decode().split())) if not child.returncode else []
    except (OSError, subprocess.TimeoutExpired):
        return []


def executable():
    # A plugin installed for a different profile must never target the default one.
    if HERE != (CONFIG.parent / "plugins" / "exit-check").resolve():
        raise Failure("profile")
    if sys.platform == "win32":
        import winreg
        path = shutil.which("cage.exe")
        if not path:
            key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage"
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
                    path = Path(winreg.QueryValueEx(entry, "InstallLocation")[0]) / "resources" / "cage.exe"
            except OSError:
                raise Failure("cli")
    elif sys.platform == "darwin":
        path = shutil.which("cage") or "/Applications/Cage.app/Contents/Resources/cage"
    else:
        path = shutil.which("claude-cage") or shutil.which("cage") or "/usr/bin/claude-cage"
    if not Path(path).is_file():
        raise Failure("cli")
    return str(path)


def agent(cli, operation, body=None, *, write=False):
    # No shell, no input values on the command line. Each view call is
    # bounded including the reads before and after the probe or mutation.
    command = ["capabilities"] if operation == "capabilities" else ["call", operation]
    args = [cli, "agent", *command, "--scope", "local", "--config", str(CONFIG)]
    if body is not None:
        args += ["--input", "-"]
    if write:
        args += ["--wait", "26s"]
    timeout = 30 if write else 34 if operation == "settings.probe" else 4
    try:
        process = subprocess.run(args, input=json.dumps(body).encode() if body is not None else b"",
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=timeout, creationflags=NO_WINDOW)
        reply = json.loads(process.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if operation == "settings.probe":
            raise Failure("incomplete")
        raise Failure("unknown" if write else "unavailable")
    if not isinstance(reply, dict) or reply.get("protocol") != 1:
        raise Failure("cli")
    if reply.get("config_path") != str(CONFIG):
        raise Failure("profile" if reply.get("config_path") else "cli")
    data = reply.get("data")
    if process.returncode or reply.get("status") != "completed":
        error = reply.get("error") or {}
        code = error.get("code")
        if code in ("account_locked", "account_missing", "user_action_required", "authentication_failed"):
            raise Failure("locked")
        if operation == "settings.probe":
            ip = error.get("measured_ip")
            if public_ipv4(ip):
                raise Failure("location", measured=ip)
            raise Failure("incomplete")
        if write:
            saved = isinstance(data, dict) and data.get("settings_saved") is True
            if code == "job_canceled":
                raise Failure("canceled", saved=saved)
            if code in ("job_failed", "invalid_input", "request_rejected", "state_conflict", "service_busy"):
                raise Failure("rejected", saved=saved)
            raise Failure("unknown", saved=saved)
        raise Failure("rejected" if operation == "settings.patch" else "unavailable")
    if not isinstance(data, dict):
        raise Failure("unavailable")
    return data


@dataclass(frozen=True)
class Target:
    source: str
    selected: str
    revision: str
    node: str
    server: str
    port: int
    policy: dict
    network: tuple


def snapshot(cli):
    draft = agent(cli, "settings.get")
    proxy = agent(cli, "proxy.status")
    selected, revision = proxy.get("selected"), proxy.get("revision")
    if (not selected or not revision or proxy.get("active") is not True or
            proxy.get("running") is not True or proxy.get("core_available") is not True or proxy.get("route_error")):
        raise Failure("proxy")
    # Keep only the applied endpoint and network settings for comparison.
    # Hand the full, unmodified draft back to the native probe, never to the view.
    policy = draft.get("exit_policy", {})
    if policy.get("mode") not in ("static", "dynamic"):
        raise Failure("unavailable")
    network = tuple(draft.get(k) for k in ("egress_interface", "dns_url", "dns_fallback_urls",
                                          "dns_public_fallback", "dns_bootstrap_urls", "tls_client_hello_split"))
    for source in proxy["sources"]:
        for node in source["nodes"]:
            if node["id"] != selected:
                continue
            server, port = "", 0
            if source.get("remote") is False and not node.get("multiple_endpoints") and node.get("server"):
                value = str(node.get("port", "")).strip()
                if value.isdecimal() and 1 <= int(value) <= 65535:
                    server, port = node["server"], int(value)
            return Target(source["id"], selected, revision, node["name"], server, port, policy, network), draft
    raise Failure("proxy")


def idle(cli):
    status = agent(cli, "status")
    if status.get("account_locked"):
        raise Failure("locked")
    if status["job"]["running"]:
        raise Failure("busy")


class Check:
    def __init__(self):
        self.token = None

    def start(self):
        self.cli = executable()
        caps = agent(self.cli, "capabilities")
        if not OPERATIONS.issubset(op["name"] for op in caps["operations"]):
            raise Failure("cli")
        idle(self.cli)
        self.target, _ = snapshot(self.cli)
        self.samples, self.dns = [], None

    def current(self):
        target, draft = snapshot(self.cli)
        if target != self.target:
            raise Failure("changed")
        return draft

    def can_save(self):
        policy = self.target.policy
        return (len(self.samples) == COUNT and len(set(self.samples)) == 1 and
                not (policy["mode"] == "static" and policy.get("ip") == self.samples[0]))

    def sample(self, dns=False, restart=False):
        draft = self.current()
        if restart:
            self.samples, self.dns = [], None
        if len(self.samples) >= COUNT:
            raise Failure("incomplete")
        try:
            result = agent(self.cli, "settings.probe", draft)
        finally:
            if dns and not self.samples and domain(self.target.server):
                self.dns = resolve(self.target.server)
            # A location failure can include an IP. Even a hint belongs only
            # to the same route and must never qualify for a binding.
            self.current()
        ip, country = result.get("ip"), result.get("country_code", "").upper()
        if (not public_ipv4(ip) or len(country) != 2 or not country.isascii() or
                not country.isalpha() or country in ("CN", "ZZ", "XX")):
            raise Failure("incomplete")
        self.samples.append(ip)

    def change(self, address=None):
        old = self.target
        idle(self.cli)
        if address is None:
            if not self.can_save():
                raise Failure("incomplete")
            operation = "settings.patch"
            rule = {"mode": "static", "ip": self.samples[0]}
            body = {"patch": {"exit_policy": rule}}
            expected = dict(old.policy, **rule)
            preview = agent(self.cli, operation, dict(body, dry_run=True))
            if preview.get("exit_policy") != expected:
                raise Failure("changed")
        else:
            if not old.server or not public_ipv4(address) or address == old.server:
                raise Failure("invalid")
            operation = "proxy.edit-node"
            body = {"id": old.source, "node_id": old.selected, "server": address, "server_port": old.port}

        # The public API has no conditional write. Re-read after confirmation
        # and dry run, submit once, then verify even when the job failed.
        self.current()
        failure = None
        try:
            job = agent(self.cli, operation, body, write=True)
            if (not job.get("id") or job.get("running") is not False or job.get("canceled") or
                    job.get("error") or job.get("network_check_failed") or job.get("settings_saved") is not True):
                failure = Failure("unknown", saved=job.get("settings_saved") is True)
        except Failure as err:
            failure = err

        try:
            new, _ = snapshot(self.cli)
        except Failure:
            raise Failure("partial" if failure and failure.saved else "unknown")
        same_node = new.selected == old.selected and new.source == old.source
        if address is None:
            matches = same_node and new.revision == old.revision and new.policy == expected
        else:
            matches = (same_node and new.revision != old.revision and new.server == address and
                       new.port == old.port and new.policy == old.policy)
        if failure:
            if matches or failure.saved:
                raise Failure("partial")
            raise failure if new == old else Failure("unknown")
        if not matches:
            raise Failure("unknown")
        self.target = new
        if address is not None:
            self.samples, self.dns = [], None

    def call(self, name, args):
        # Each response is good for one next action. A refresh, another
        # window or a server restart cannot reuse a previous confirmation.
        if name != "exit_check_status" and (not self.token or args.get("token") != self.token):
            raise Failure("changed")
        self.token = None
        saved = ""
        if name == "exit_check_status":
            self.start()
        elif name == "exit_check_sample":
            self.sample(args.get("dns") is True, args.get("restart") is True)
        elif name == "exit_check_edit":
            self.change(args["address"])
            saved = "address"
        elif name == "exit_check_save":
            self.change()
            saved = "rule"
        else:
            raise Failure("invalid")
        self.token = secrets.token_hex(16)
        t = self.target
        return {"token": self.token, "node": t.node, "server": t.server, "port": t.port,
                "mode": t.policy["mode"], "ip": t.policy.get("ip", "") if t.policy["mode"] == "static" else "",
                "dnsAvailable": domain(t.server), "dns": self.dns, "samples": self.samples,
                "rotation": len(set(self.samples)) > 1, "canSave": self.can_save(), "saved": saved}


def tool(action, description, **optional):
    required = [] if action == "status" else ["token"]
    if action == "edit":
        required.append("address")
    properties = {k: {"type": "string"} for k in required}
    properties.update({k: {"type": v} for k, v in optional.items()})
    return {"name": "exit_check_" + action, "description": description,
            "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "properties": properties, "required": required,
                            "additionalProperties": False}}


TOOLS = [
    tool("status", "Read the selected proxy node and its current exit rule."),
    tool("sample", "Probe the selected exit once.", dns="boolean", restart="boolean"),
    tool("edit", "Apply a confirmed IPv4 address to the current local node."),
    tool("save", "Save the confirmed static exit rule after matching probes."),
]


def respond(check, method, params):
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "exit-check", "version": "0.1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method != "tools/call":
        return None
    try:
        name, args = params["name"], params.get("arguments", {})
        schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
        if (not schema or not isinstance(args, dict) or set(args) - schema["properties"].keys() or
                any(not isinstance(args.get(k), str) for k in schema["required"])):
            raise Failure("invalid")
        result = check.call(name, args)
        return {"structuredContent": result, "content": [{"type": "text", "text": "OK"}]}
    except Failure as err:
        result = {"error": err.code}
        if err.measured:
            result["measuredIp"] = err.measured
        if err.code in ("location", "incomplete") and name == "exit_check_sample":
            result["dns"] = check.dns
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        result = {"error": "unavailable"}
    return {"isError": True, "structuredContent": result, "content": [{"type": "text", "text": result["error"]}]}


def main():
    check = Check()
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or "id" not in message:
                continue
            result = respond(check, message["method"], message.get("params", {}))
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
            print(json.dumps(reply), flush=True)
        except (ValueError, KeyError, TypeError):
            continue


if __name__ == "__main__":
    if sys.argv[1:] == ["--resolve"]:
        for addr in socket.getaddrinfo(sys.stdin.buffer.read().decode(), None, socket.AF_INET, socket.SOCK_STREAM):
            print(addr[4][0])
    else:
        main()
