"""One user-initiated EasyTier mapping. Only the bound page can manage it."""
import ctypes
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import json
import os
from pathlib import Path
import re
import resource
import select
import signal
import socket
import subprocess
import sys
import time
import uuid

CORE = Path.home() / ".local/bin/easytier-core"
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
FIELDS = {key: {"type": "string"} for key in ("network", "secret", "peer", "local_ip", "target_ip")}
FIELDS["target_port"] = {"type": "integer", "minimum": 1, "maximum": 65535}


def tool(action, description, fields):
    return {"name": "easytier_" + action, "description": description,
            "inputSchema": {"type": "object", "properties": fields, "required": list(fields),
                            "additionalProperties": False},
            "_meta": {"ui": {"visibility": ["app"]}}}


TOOLS = [
    tool("status", "Check the local mapping.", {}),
    tool("connect", "Map one TCP service on a private network.", FIELDS),
    tool("disconnect", "Stop the private network connection and mapping.", {}),
]


def valid_peer(uri):
    match = re.fullmatch(r"tcp://([a-zA-Z0-9.-]{1,253}):([1-9][0-9]{0,4})", uri)
    if not match or int(match[2]) > 65535:
        return False
    host = match[1]
    try:
        ip = IPv4Address(host)
        return not (ip.is_unspecified or ip.is_multicast or ip.is_reserved or ip.is_link_local)
    except ValueError:
        labels = host.split(".")
        return (len(labels) > 1 and labels[-1].isalpha() and
                all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                    for label in labels))


def validate(args):
    if args.keys() != FIELDS.keys() or any(not isinstance(args[k], str) for k in FIELDS if k != "target_port"):
        return "invalid"
    for key, limit in (("network", 128), ("secret", 512)):
        value = args[key]
        if not value.strip() or not value.isprintable() or len(value) > limit:
            return "identity"
    if not valid_peer(args["peer"]):
        return "peer"
    port = args["target_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        return "port"
    # EasyTier can route off-subnet destinations via advertised subnet proxies.
    # Allow only unicast addresses on the same private virtual subnet.
    try:
        raw = args["local_ip"]
        local = IPv4Interface(raw if "/" in raw else raw + "/24")
        target = IPv4Address(args["target_ip"])
    except ValueError:
        return "subnet"
    net = local.network
    if (not any(net.subnet_of(block) for block in PRIVATE) or target not in net or
            len({local.ip, target, net.network_address, net.broadcast_address}) != 4):
        return "subnet"


def config(args):
    # Only a pipe: no key in argv, the environment, a settings file or a log.
    return f"""[network_identity]
network_name = {json.dumps(args["network"], ensure_ascii=False)}
network_secret = {json.dumps(args["secret"], ensure_ascii=False)}

[[acl.acl_v1.chains]]
name = "deny_inbound"
chain_type = 1
enabled = true
default_action = 2

[[acl.acl_v1.chains]]
name = "only_service"
chain_type = 2
enabled = true
default_action = 2
[[acl.acl_v1.chains.rules]]
name = "selected_tcp"
protocol = 1
action = 1
enabled = true
destination_ips = ["{args["target_ip"]}/32"]
ports = ["{args["target_port"]}"]
""".encode()


SERVER_PID = os.getpid()


def tie_to_server():
    # Linux PR_SET_PDEATHSIG also covers an abrupt stop of this single-threaded server.
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != SERVER_PID:
        os._exit(1)


class Session:
    process = None
    error = None
    deadline = None

    def status(self):
        if not self.process:
            result = {"state": "disconnected", "installed": CORE.is_file() and os.access(CORE, os.X_OK)}
            if self.error and not (self.error == "missing" and result["installed"]):
                result["error"] = self.error
            return result
        if self.deadline:
            return {"state": "connecting", "target": self.target}
        return {"state": "ready", "address": self.address, "target": self.target}

    def stop(self, error=None):
        self.error, self.deadline = error, None
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process.stdout.close()
            self.process = None
            self.partial = b""

    def start(self, args):
        if failure := validate(args):
            return failure
        if not self.status()["installed"]:
            return "missing"
        version = subprocess.run([CORE, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=3, env={}, preexec_fn=tie_to_server)
        if version.returncode or not re.fullmatch(rb"easytier-core 2\.7\.2(?:-2d5d1c9e-[0-9]{8})?", version.stdout.strip()):
            return "version"
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            self.address = f"127.0.0.1:{port.getsockname()[1]}"
        self.target = f"{args['target_ip']}:{args['target_port']}"
        command = [
            CORE, "--config-file", "/dev/stdin", "--disable-env-parsing", "--file-log-level", "off",
            "--machine-id", str(uuid.uuid4()), "--hostname", "tcp-client", "--ipv4", args["local_ip"],
            "--peers", args["peer"], "--private-mode", "--no-tun", "--no-listener", "--disable-ipv6",
            "--disable-p2p", "--disable-tcp-hole-punching", "--disable-udp-hole-punching", "--stun-servers",
            "--disable-upnp", "--disable-relay-data", "--disable-kcp-input", "--disable-quic-input",
            # 2.7.2 otherwise opens a wildcard management socket. Permit no IPv4 RPC clients.
            "--rpc-portal", "127.0.0.1:0", "--rpc-portal-whitelist", "::1/128",
            "--port-forward", f"tcp://{self.address}/{self.target}",
        ]
        self.process = subprocess.Popen(command, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, preexec_fn=tie_to_server)
        with self.process.stdin as pipe:
            pipe.write(config(args))
        self.partial = b""
        self.mapped = self.joined = False
        self.deadline = time.monotonic() + 25

    def events(self):
        # A listener exists even with the wrong key. Require both events from the
        # pinned release. Never echo raw output or probe the application port.
        chunk = os.read(self.process.stdout.fileno(), 65536)
        if not chunk:
            return self.stop("stopped")
        *lines, self.partial = (self.partial + chunk).split(b"\n")
        for line in lines:
            # The startup configuration also contains the user-supplied network name.
            if re.match(rb"\S+ WARN +CORE::INSTANCE::CONNECTION: manual connection failed; .*network identity not match", line):
                return self.stop("identity_mismatch")
            match = re.fullmatch(rb"\S+ INFO +CORE::INSTANCE: \[[0-9a-f-]+\] (.+)", line)
            if not match:
                continue
            event = match[1]
            if event.startswith(b"peer removed peer_id="):
                return self.stop("lost")
            if event.startswith(b"new peer added peer_id="):
                self.joined = True
            if event == f"port forward added local={self.address} remote={self.target} proto=TCP".encode():
                self.mapped = True
        if self.mapped and self.joined:
            self.deadline = None

    def call(self, params):
        name, args = params.get("name"), params.get("arguments", {})
        error = None
        if name == "easytier_connect" and isinstance(args, dict):
            if self.process:
                error = "active"
            else:
                try:
                    self.error = self.start(args)
                except (OSError, subprocess.SubprocessError):
                    self.stop("start")
        elif name == "easytier_disconnect" and args == {}:
            self.stop()
        elif name != "easytier_status" or args != {}:
            error = "invalid"
        result = self.status()
        if error:
            result["error"] = error
        return {"content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result,
                "isError": "error" in result}


def answer(session, request):
    method = request.get("method")
    params = request.get("params", {})
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "easytier", "version": "0.1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return session.call(params)


def requests(session, pending):
    chunk = os.read(sys.stdin.fileno(), 65536)
    if not chunk:
        return None
    *lines, pending = (pending + chunk).split(b"\n")
    for line in lines:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}), flush=True)
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        params = request.get("params", {})
        if not isinstance(params, dict) or (request.get("method") == "initialize" and "protocolVersion" not in params):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        elif (result := answer(session, request)) is None:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        else:
            reply["result"] = result
        print(json.dumps(reply), flush=True)
    return pending


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    session = Session()
    pending = b""
    try:
        while pending is not None:
            inputs = [sys.stdin]
            if session.process:
                inputs.append(session.process.stdout)
            timeout = max(0, session.deadline - time.monotonic()) if session.deadline else None
            readable, _, _ = select.select(inputs, [], [], timeout)
            if session.process and session.process.stdout in readable:
                session.events()
            if session.deadline and time.monotonic() >= session.deadline:
                session.stop("timeout")
            if sys.stdin in readable:
                pending = requests(session, pending)
    finally:
        session.stop()


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    main()
