# An MCP server on standard input and output that asks ip-check.leeguoo.com
# how risky a public IP address looks. Python's standard library only.
#
# The only network destination is https://ip-check.leeguoo.com. A request
# carries the address being looked up (or nothing, for the exit address) and,
# when IPCHECK_API_KEY is set, that key as a bearer token.
import http.client
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.1.0"
BASE = "https://ip-check.leeguoo.com/"
TIMEOUT = 20
KEY_PAGE = "https://account.leeguoo.com/apikeys"
NOTE = "The network risk score is an estimate from public network signals."
SERVICE = "The service at ip-check.leeguoo.com is operated by leeguooooo and sees your public exit IP. "

TOOLS = [
    {
        "name": "ip_check_exit",
        "description": (
            SERVICE + "Check the public IP address that this tool's own internet traffic leaves from. Returns a 0-100 "
            "risk score (higher is riskier), the network type (residential, hosting, VPN, Tor, China cloud), "
            "the reasons, the country and ASN. The exit address is judged from "
            "ASN and edge data only: residential-proxy, mobile and abuse feeds are not applied to it, and passing "
            "the same address to ip_check_ip from this network gives the same result. " + NOTE
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "ip_check_ip",
        "description": (
            SERVICE + "This tool also sends the public IPv4 or IPv6 address you supply. For the current exit use "
            "ip_check_exit. Returns a 0-100 risk score (higher is riskier), the "
            "network type (residential, hosting, VPN, residential proxy, Tor, mobile, China cloud), the reasons, "
            "the country and ASN, and abuse reputation. Without an API key the service "
            "allows 10 lookups a day per caller address. " + NOTE
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ip": {"type": "string", "description": "A public IPv4 or IPv6 address, for example 1.1.1.1 or 2606:4700::1111."},
            },
            "required": ["ip"],
            "additionalProperties": False,
        },
    },
]


class CheckError(Exception):
    pass


class InvalidParams(Exception):
    pass


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = urllib.request.build_opener(RejectRedirects())


def parse_ip(value):
    if not isinstance(value, str) or not value.strip():
        raise CheckError("ip is required: pass a public IPv4 or IPv6 address.")
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if "%" in text:
        raise CheckError("IPv6 addresses with a local interface identifier cannot be checked.")
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise CheckError("ip must be a public IPv4 or IPv6 address.")
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    if not address.is_global or address.is_multicast or address.is_reserved or (
        address.version == 6 and address.is_site_local
    ):
        raise CheckError("Only public unicast addresses can be checked.")
    return str(address)


def fetch(ip=None):
    url = BASE if ip is None else BASE + "?" + urllib.parse.urlencode({"ip": ip})
    headers = {"Accept": "application/json", "User-Agent": f"ip-check-mcp/{VERSION}"}
    key = os.environ.get("IPCHECK_API_KEY", "")
    if key:
        if not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", key, flags=re.ASCII):
            raise CheckError("Invalid API key format. Check the plugin's API key setting.")
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(url, headers=headers)
    try:
        with HTTP.open(request, timeout=TIMEOUT) as response:
            body = response.read(1 << 20)
    except urllib.error.HTTPError as failure:
        with failure:
            raise CheckError(explain_http(failure))
    except (OSError, http.client.HTTPException):
        raise CheckError("Could not reach ip-check.leeguoo.com. Check the network connection and try again.")
    try:
        data = json.loads(body)
    except ValueError:
        raise CheckError("ip-check.leeguoo.com returned a response that is not JSON; try again later.")
    if not isinstance(data, dict) or "ip" not in data:
        raise CheckError("ip-check.leeguoo.com returned an unexpected response; try again later.")
    return data


def explain_http(failure):
    if 300 <= failure.code < 400:
        return "The service returned a redirect. The request was stopped."
    try:
        data = json.loads(failure.read(1 << 16))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    error = data.get("error")
    if failure.code == 429 and error == "quota_exceeded":
        return (f"daily lookup limit reached. A free API key from {KEY_PAGE} raises the limit to 100 a day; "
                "set it as the plugin's API key.")
    if failure.code == 429:
        wait = data.get("reset_seconds")
        if type(wait) is int and 0 < wait <= 86400:
            return f"Too many requests in a short time. Try again in {wait} seconds."
        return "Too many requests in a short time. Try again later."
    if failure.code == 401 or error == "invalid_key":
        return f"the API key was rejected (invalid or revoked). Create a new one at {KEY_PAGE}, or clear the key to use the anonymous limit."
    return f"ip-check.leeguoo.com answered HTTP {failure.code}. Try again later."


def english(value):
    if isinstance(value, dict):
        return value.get("en") or value.get("zh")
    return value


def summarize(data, exit_check):
    signals = data.get("signals") if isinstance(data.get("signals"), dict) else {}
    flags = sorted(name for name, on in signals.items() if on is True)
    score = data.get("score") if isinstance(data.get("score"), dict) else None
    ip = data.get("ip")
    out = {
        "ip": ip,
        "asn": data.get("asn") or None,
        "org": data.get("org"),
        "country": data.get("country"),
        "city": data.get("city"),
        "risk": data.get("risk"),
        "level": data.get("level"),
        "label": english(data.get("label")),
        "type": data.get("type"),
        "reasons": data.get("reasons") or [],
        "signals": flags,
        "sources": data.get("source"),
        "report_url": BASE + "?" + urllib.parse.urlencode({"ip": ip}) if ip else BASE,
        "note": NOTE,
    }
    if signals.get("abuser") not in (None, "none") or signals.get("abuserScore"):
        out["abuse"] = {"level": signals.get("abuser"), "score": signals.get("abuserScore")}
    if exit_check:
        out["coverage"] = "ASN and edge data only; use ip_check_ip for residential-proxy and abuse feeds on another address."
    if score is None:
        out["lookup"] = "ASN lookup failed; the score may be incomplete."
    return out


def call(name, arguments):
    if name == "ip_check_exit":
        if arguments:
            raise InvalidParams("ip_check_exit takes an empty arguments object.")
        return summarize(fetch(), exit_check=True)
    if name == "ip_check_ip":
        if set(arguments) != {"ip"} or not isinstance(arguments["ip"], str):
            raise InvalidParams("ip_check_ip requires one string argument named ip.")
        return summarize(fetch(parse_ip(arguments.get("ip"))), exit_check=False)
    raise InvalidParams("Unknown tool.")


def answer(message):
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(params, dict):
        raise InvalidParams("params must be an object.")
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "ip-check", "version": VERSION}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise InvalidParams("arguments must be an object.")
        try:
            report = call(params.get("name"), arguments)
        except InvalidParams:
            raise
        except CheckError as failure:
            return {"content": [{"type": "text", "text": f"failed: {failure}"}], "isError": True}
        except Exception:  # exception messages can contain headers
            return {"content": [{"type": "text", "text": "The lookup failed unexpectedly."}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False)}], "structuredContent": report}
    if method == "ping":
        return {}
    return None


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue  # a notification needs no reply
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            result = answer(request)
        except InvalidParams as failure:
            reply["error"] = {"code": -32602, "message": str(failure)}
        else:
            if result is None:
                reply["error"] = {"code": -32601, "message": "method not found"}
            else:
                reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
