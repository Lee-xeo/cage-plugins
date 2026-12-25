"""Direct, per-call Streamable HTTP sessions with Unreal Editor."""

import http.client
import json
import math
import re

from windows_peer import peer_process


PROTOCOL = "2025-11-25"
PROTOCOLS = ("2025-03-26", "2025-06-18", PROTOCOL)
ADDRESSES = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "[::1]": "::1"}
EDITOR_PROCESSES = {"unrealeditor.exe", "unrealeditor-cmd.exe"}
EDITOR_IDENTITIES = {
    "unreal editor", "unreal engine", "unrealeditor", "unrealengine",
    "unreal editor mcp", "unreal engine mcp",
}
MAX_RESPONSE = 64 * 1024 * 1024


class EditorError(Exception):
    """A connection or protocol error safe to return to the caller."""


def load_json(data):
    def finite_number(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Expected a finite JSON number")
        return number

    return json.loads(data, parse_float=finite_number, parse_constant=finite_number)


def endpoint(address, port):
    host = ADDRESSES.get(address)
    if host is None:
        raise EditorError("Choose 127.0.0.1, localhost, or [::1] as the editor address.")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise EditorError("Set the editor port to a number from 1 to 65535.")
    return host, int(port)


class EditorConnection(http.client.HTTPConnection):
    # HTTPConnection uses a direct socket and does not use proxy environment
    # variables, resolve an arbitrary hostname, or follow HTTP redirects.
    def __init__(self, host, port, verify):
        super().__init__(host, port, timeout=3)
        self.verify = verify
        self.response_timeout = 8

    def connect(self):
        super().connect()
        try:
            process = self.verify(self.sock).casefold()
            if process not in EDITOR_PROCESSES:
                raise EditorError("The configured port is in use by a different program. Check the Unreal Editor MCP port.")
            self.sock.settimeout(self.response_timeout)
        except OSError as error:
            self.close()
            raise EditorError("Could not verify the Unreal Editor process at the configured port.") from error
        except EditorError:
            self.close()
            raise


def validate_identity(result):
    info = result.get("serverInfo")
    if not isinstance(info, dict) or not all(isinstance(info.get(key), str) for key in ("name", "version")):
        raise EditorError("The service did not identify itself as an Unreal Editor MCP endpoint.")
    # UE 5.8 can return empty identity fields. The connection has already
    # been checked against the exact Windows peer process in connect().
    for key in ("name", "title"):
        value = info.get(key, "")
        if not isinstance(value, str) or (value.strip() and value.strip().casefold() not in EDITOR_IDENTITIES):
            raise EditorError("The service did not identify itself as an Unreal Editor MCP endpoint.")
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
        raise EditorError("The Unreal Editor MCP endpoint did not advertise tools.")
    version = result.get("protocolVersion")
    if version not in PROTOCOLS:
        raise EditorError("The Unreal Editor MCP protocol version is not supported.")
    return version, capabilities


class EditorSession:
    def __init__(self, address, port, verify=peer_process):
        self.connection = EditorConnection(*endpoint(address, port), verify)
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        self.next_id = 1
        self.session_id = None
        self.capabilities = {}

    def __enter__(self):
        try:
            result = self.rpc("initialize", {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "Unreal Editor MCP Client", "version": "0.1.2"},
            })
            version, self.capabilities = validate_identity(result)
            self.headers["MCP-Protocol-Version"] = version
            self.headers["Mcp-Session-Id"] = self.session_id
            self.request("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=8)
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def close(self):
        try:
            # Only terminate a session whose identity we have validated.
            if "Mcp-Session-Id" in self.headers:
                self.request("DELETE", None, timeout=2)
        except EditorError:
            pass
        finally:
            self.connection.close()

    def request(self, verb, body, *, timeout, request_id=None, initialize=False):
        connection = self.connection
        connection.response_timeout = timeout
        try:
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            payload = None if body is None else json.dumps(body, ensure_ascii=True, allow_nan=False).encode()
            connection.request(verb, "/mcp", body=payload, headers=self.headers)
            with connection.getresponse() as response:
                if request_id is None:
                    if response.status not in (200, 202, 204):
                        raise EditorError("The Unreal Editor MCP endpoint did not accept a session message.")
                    if len(response.read(MAX_RESPONSE + 1)) > MAX_RESPONSE:
                        raise EditorError("The Unreal Editor result exceeded the response size limit.")
                    return None
                if response.status != 200:
                    raise EditorError("The Unreal Editor MCP endpoint did not accept the request. Check the configured port and service.")
                # Unreal Editor sends JSON for calls that do not request progress.
                if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise EditorError("The Unreal Editor MCP endpoint returned an unsupported response format.")
                if initialize:
                    session_id = response.getheader("Mcp-Session-Id", "")
                    if not re.fullmatch(r"[\x21-\x7e]{1,256}", session_id):
                        raise EditorError("The Unreal Editor MCP endpoint did not open a valid session.")
                    self.session_id = session_id
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise EditorError("The Unreal Editor result exceeded the response size limit.")
        except TimeoutError as error:
            raise EditorError("Unreal Editor did not respond in time. Check whether the operation finished before retrying.") from error
        except (ConnectionError, OSError, http.client.HTTPException) as error:
            raise EditorError("Could not reach Unreal Editor. Open the editor and start its MCP service, then retry.") from error

        try:
            message = load_json(data)
        except (ValueError, RecursionError) as error:
            raise EditorError("The Unreal Editor MCP endpoint returned invalid JSON.") from error
        if (
            not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
            or type(message.get("id")) is not int or message["id"] != request_id
        ):
            raise EditorError("The Unreal Editor MCP endpoint returned an invalid response ID.")
        if "error" in message or not isinstance(message.get("result"), dict):
            raise EditorError("Unreal Editor rejected the request. Check the selected tool and its arguments.")
        return message["result"]

    def rpc(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        return self.request(
            "POST", {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
            timeout=90 if method == "tools/call" else 8, request_id=request_id,
            initialize=method == "initialize",
        )
