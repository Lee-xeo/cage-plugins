"""Exercise the shipped resolver's command-line contract without a network."""
import http.client
import io
import json
from pathlib import Path
import runpy
import ssl
import unittest
import urllib.error
from unittest.mock import patch

RESOLVER = Path(__file__).resolve().parents[1] / "plugins/antigravity-app/resolve.py"
RELEASES = "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/releases"
GOOD = b'[{"version":"2.9.1","execution_id":"1"},{"version":"2.10.0","execution_id":42}]'


def response_error(exc):
    class BrokenResponse(io.BytesIO):
        def read(self):
            raise exc
    return BrokenResponse()


def http_error(code, headers=None):
    return urllib.error.HTTPError(RELEASES, code, "private-marker", headers or {}, io.BytesIO())


class TestAntigravity(unittest.TestCase):
    def resolve(self, *replies, arch="arm64", failure=None):
        output = io.StringIO()
        errors = io.StringIO()
        self.timeouts, self.waits = [], []
        now = 0
        replies = iter(replies)

        def sleep(delay):
            nonlocal now
            now += delay
            self.waits.append(delay)

        def request(url, timeout):
            nonlocal now
            self.assertEqual(url, RELEASES)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 30)
            self.timeouts.append(timeout)
            reply = next(replies)
            if isinstance(reply, TimeoutError):
                now += timeout
            if isinstance(reply, BaseException):
                raise reply
            return io.BytesIO(reply) if isinstance(reply, bytes) else reply

        with patch("sys.argv", [str(RESOLVER), arch]), patch("sys.stdout", output), \
                patch("sys.stderr", errors), patch("urllib.request.urlopen", request), \
                patch("time.monotonic", lambda: now), patch("time.sleep", sleep), \
                patch("signal.signal"), patch("signal.alarm"):
            if failure:
                with self.assertRaisesRegex(SystemExit, failure) as caught:
                    runpy.run_path(str(RESOLVER), run_name="__main__")
                self.assertNotIn("private-marker", str(caught.exception))
                self.assertEqual(output.getvalue(), "")
            else:
                runpy.run_path(str(RESOLVER), run_name="__main__")
                folder = {"arm64": "linux-arm", "amd64": "linux-x64"}[arch]
                self.assertEqual(json.loads(output.getvalue()), {
                    "version": "2.10.0",
                    "url": ("https://storage.googleapis.com/antigravity-public/antigravity-hub/"
                            f"2.10.0-42/{folder}/Antigravity.tar.gz")})
        self.assertEqual(errors.getvalue(), "")
        self.assertLess(now, 90)

    def test_open_and_read_interruptions(self):
        broken = response_error(http.client.IncompleteRead(b"private-marker"))
        self.resolve(urllib.error.URLError(ssl.SSLEOFError()), broken, GOOD)
        self.assertTrue(broken.closed)
        self.assertEqual(self.waits, [1, 2])
        self.resolve(http.client.RemoteDisconnected(), response_error(ssl.SSLEOFError()),
                     GOOD, arch="amd64")
        self.assertEqual(self.waits, [1, 2])
        self.resolve(urllib.error.URLError(OSError("Tunnel connection failed: 502 Bad Gateway")), GOOD)
        self.assertEqual(self.waits, [1])

    def test_timeout_budget_includes_backoff(self):
        self.resolve(*[TimeoutError() for _ in range(3)], failure="TimeoutError")
        self.assertEqual(self.waits, [1, 2])
        self.assertEqual(len(self.timeouts), 3)
        self.assertLess(sum(self.timeouts) + sum(self.waits), 90)

    def test_retryable_http_errors(self):
        for status in (408, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                error = http_error(status)
                self.resolve(error, GOOD)
                self.assertTrue(error.fp.closed)
                self.assertEqual(self.waits, [1])
        self.resolve(http_error(429, {"Retry-After": "5"}), GOOD)
        self.assertEqual(self.waits, [5])
        with patch("time.time", return_value=0):
            self.resolve(http_error(503, {"Retry-After": "Thu, 01 Jan 1970 00:00:07 GMT"}), GOOD)
        self.assertEqual(self.waits, [7])
        self.resolve(http_error(429, {"Retry-After": "120"}), failure="429")
        self.assertEqual(self.waits, [])

    def test_permanent_errors_and_invalid_responses_stop(self):
        for reply, failure in (
            (urllib.error.URLError(ssl.SSLCertVerificationError("private-marker")), "CERTIFICATE_VERIFY_FAILED"),
            (ssl.SSLError("private-marker"), "."),
            (urllib.error.URLError("TimeoutError private-marker"), "release request failed"),
            (urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")), "403"),
            (http_error(403), "403"), (http_error(404), "404"), (http_error(501), "501"),
            (b"\xff", "."), (b"invalid", "."), (b"null", "."), (b"[]", "."),
            (b'[{"version":1.2,"execution_id":"123"}]', "."),
            (b'[{"version":"1.2","execution_id":"a/b"}]', "."),
        ):
            with self.subTest(reply=reply):
                self.resolve(reply, failure=failure)
                self.assertEqual(len(self.timeouts), 1)
                self.assertEqual(self.waits, [])

    def test_only_last_failure_reaches_installer(self):
        self.resolve(urllib.error.URLError(TimeoutError("private-marker")),
                     ConnectionResetError(), http_error(403), failure="403")
        self.assertEqual(self.waits, [1, 2])

    def test_cancel_is_not_a_network_error(self):
        with self.assertRaises(KeyboardInterrupt):
            self.resolve(response_error(KeyboardInterrupt()))
        self.assertEqual(self.waits, [])
