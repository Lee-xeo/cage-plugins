"""Offline contracts for the ip-check MCP server."""
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest import mock
import urllib.error
import urllib.request


plugin = Path(__file__).resolve().parents[1] / "plugins" / "ip-check" / "server.py"
spec = importlib.util.spec_from_file_location("ip_check", plugin)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def tool(name, **arguments):
    return server.answer({"method": "tools/call", "params": {"name": name, "arguments": arguments}})


class IPCheckTests(unittest.TestCase):
    def test_disallowed_addresses_stay_local(self):
        for ip in ("::1", "192.168.0.1", "100.64.0.1", "ff0e::1", "224.0.0.1",
                   "::127.0.0.1", "64:ff9b::127.0.0.1", "fec0::1", "2606:4700::1111%local"):
            with self.subTest(ip=ip), mock.patch.object(server.HTTP, "open") as send:
                self.assertTrue(tool("ip_check_ip", ip=ip)["isError"])
                send.assert_not_called()

    def test_public_unicast(self):
        for raw, expected in (("1.1.1.1", "1.1.1.1"), ("[2606:4700::1111]", "2606:4700::1111"),
                              ("::ffff:1.1.1.1", "1.1.1.1")):
            with self.subTest(raw=raw):
                self.assertEqual(server.parse_ip(raw), expected)

    def test_one_https_request_to_declared_service(self):
        with mock.patch.dict(os.environ, {"IPCHECK_API_KEY": "test-token"}), mock.patch.object(
            server.HTTP, "open", return_value=io.BytesIO(b'{"ip":"1.1.1.1"}')
        ) as send:
            result = tool("ip_check_ip", ip="1.1.1.1")
        self.assertEqual(result["structuredContent"]["ip"], "1.1.1.1")
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://ip-check.leeguoo.com/?ip=1.1.1.1")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        send.assert_called_once()

    def test_opener_has_only_closed_redirect_policy(self):
        handlers = [h for h in server.HTTP.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        self.assertEqual([type(h) for h in handlers], [server.RejectRedirects])
        self.assertIsNone(handlers[0].redirect_request(None, None, 302, "", {}, "https://example.invalid/"))

    def test_invalid_key_is_rejected_before_transport(self):
        with mock.patch.dict(os.environ, {"IPCHECK_API_KEY": "unit \u2603"}), mock.patch.object(server.HTTP, "open") as send:
            result = tool("ip_check_exit")
        send.assert_not_called()
        self.assertTrue(result["isError"])
        self.assertNotIn("unit", result["content"][0]["text"])

    def test_errors_have_fixed_messages(self):
        payload = b'{"error":"private-marker"}'
        body = io.BytesIO(payload)
        error = urllib.error.HTTPError(server.BASE, 500, "private-marker", {}, body)
        with mock.patch.dict(os.environ, {"IPCHECK_API_KEY": ""}):
            for err in (ValueError("private-marker"), OSError("private-marker"), error):
                with self.subTest(error=type(err)), mock.patch.object(server.HTTP, "open", side_effect=err):
                    report = tool("ip_check_exit")
                    self.assertTrue(report["isError"])
                    self.assertNotIn("private-marker", report["content"][0]["text"])
        self.assertTrue(body.closed)

    def test_bad_params_return_protocol_errors_and_next_request_still_works(self):
        invalid = [[], None, "invalid", {"name": "ip_check_exit", "arguments": []},
                   {"name": "ip_check_exit", "arguments": {"extra": 1}},
                   {"name": "ip_check_ip", "arguments": {"ip": False}}]
        requests = [{"id": i, "method": "tools/call", "params": params} for i, params in enumerate(invalid)]
        requests.append({"id": len(requests), "method": "ping"})
        lines = "\n".join(json.dumps(request) for request in requests)
        with mock.patch("sys.stdin", io.StringIO(lines)), mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            server.main()
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], list(range(len(requests))))
        self.assertEqual([r["error"]["code"] for r in replies[:-1]], [-32602] * len(invalid))
        self.assertEqual(replies[-1]["result"], {})


if __name__ == "__main__":
    unittest.main()
