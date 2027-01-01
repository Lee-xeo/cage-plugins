"""Prints the latest Antigravity release for this processor as JSON.

Google publishes the Linux app only as versioned archives; its download page
reads the list of releases from this service. No checksum is published."""
from email.utils import parsedate_to_datetime
import http.client
import json
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.request

RELEASES = "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/releases"
FOLDERS = {"amd64": "linux-x64", "arm64": "linux-arm"}
BUDGET = 85  # Leave time to report the failure before the installer's 90s limit.


def retry_after(value):
    if not value:
        return 0
    if re.fullmatch(r"[0-9]+", value.strip()):
        return float(value)
    try:
        return parsedate_to_datetime(value).timestamp() - time.time()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def retry_details(error):
    # Only report the final, fixed diagnostic the installer recognizes.
    # Server messages, proxy credentials and URLs must not reach stderr.
    wait = 0
    if isinstance(error, urllib.error.HTTPError):
        error.close()
        status = error.code
        if error.headers:
            wait = retry_after(error.headers.get("Retry-After"))
    else:
        if isinstance(error, urllib.error.URLError):
            error = error.reason
        if isinstance(error, ssl.SSLCertVerificationError):
            sys.exit("CERTIFICATE_VERIFY_FAILED")
        if isinstance(error, TimeoutError):
            return "TimeoutError", 0
        if isinstance(error, ConnectionResetError):
            return "Connection reset", 0
        if (isinstance(error, (ssl.SSLEOFError, http.client.IncompleteRead))
                or isinstance(error, ssl.SSLError) and getattr(error, "reason", None) == "UNEXPECTED_EOF_WHILE_READING"):
            return "UNEXPECTED_EOF_WHILE_READING", 0
        # urllib reports a rejected HTTPS proxy CONNECT as an OSError.
        tunnel = re.match(r"Tunnel connection failed: ([0-9]{3})\b", str(error))
        if not tunnel:
            sys.exit("release request failed")
        status = int(tunnel[1])
    if status not in (408, 429, 500, 502, 503, 504):
        sys.exit(f"HTTP Error {status}")
    return f"HTTP Error {status}", wait


def read_releases():
    deadline = time.monotonic() + BUDGET
    for delay in (1, 2, 0):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sys.exit("TimeoutError")
        try:
            with urllib.request.urlopen(RELEASES, timeout=min(30, remaining)) as response:
                return response.read()
        except (OSError, http.client.HTTPException) as error:
            reason, wait = retry_details(error)
        if not delay or max(delay, wait) >= deadline - time.monotonic():
            sys.exit(reason)
        time.sleep(max(delay, wait))


def key(release):
    return tuple(int(part) for part in release["version"].split("."))


def main():
    folder = FOLDERS[sys.argv[1]]
    data = read_releases()
    try:
        releases = json.loads(data)
    except (ValueError, RecursionError):
        sys.exit("invalid release list")
    if not isinstance(releases, list):
        sys.exit("invalid release list")
    valid = [r for r in releases if isinstance(r, dict)
             and isinstance(r.get("version"), str) and len(r["version"]) <= 64
             and re.fullmatch(r"[0-9]+(\.[0-9]+){1,3}", r["version"])
             and re.fullmatch(r"[0-9]{1,24}", str(r.get("execution_id", "")))]
    if not valid:
        sys.exit("no release listed")
    latest = max(valid, key=key)
    url = ("https://storage.googleapis.com/antigravity-public/antigravity-hub/"
           f"{latest['version']}-{latest['execution_id']}/{folder}/Antigravity.tar.gz")
    print(json.dumps({"version": latest["version"], "url": url}))


if __name__ == "__main__":
    # Socket timeouts are per blocking operation. Bound even a trickling response
    # in this standalone Linux process without intercepting cancellation.
    signal.signal(signal.SIGALRM, lambda *_: sys.exit("TimeoutError"))
    signal.alarm(BUDGET)
    main()
