"""Resolve the stable DBX Debian package and GitHub's published SHA-256."""
import json
import re
import sys
import urllib.request
from html.parser import HTMLParser

RELEASES = "https://github.com/t8y2/dbx/releases"
MAX_ASSETS_BYTES = 4 * 1024 * 1024


class Assets(HTMLParser):
    # The maintenance proxy permits github.com but not api.github.com.
    # Only accept a digest in the same release row as the exact package.
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.rows = []
        self.digests = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.rows.append(False)
        elif tag == "a" and self.rows:
            href = dict(attrs).get("href") or ""
            if "/releases/download/" in href:
                self.rows[-1] = href == self.path

    def handle_endtag(self, tag):
        if tag == "li" and self.rows:
            self.rows.pop()

    def handle_data(self, text):
        if self.rows and self.rows[-1] and re.fullmatch(r"sha256:[a-f0-9]{64}", text.strip()):
            self.digests.append(text.strip()[7:])


def main(arch):
    if arch not in ("amd64", "arm64"):
        sys.exit("Unsupported DBX architecture")
    with urllib.request.urlopen(f"{RELEASES}/latest", timeout=30) as response:
        release = re.fullmatch(re.escape(RELEASES) + r"/tag/v([0-9]+\.[0-9]+\.[0-9]+)", response.geturl())
    if not release:
        sys.exit("Unexpected DBX release tag")
    version = release[1]
    path = f"/t8y2/dbx/releases/download/v{version}/DBX_{version}_{arch}.deb"
    assets = Assets(path)
    url = f"{RELEASES}/expanded_assets/v{version}"
    with urllib.request.urlopen(url, timeout=30) as response:
        if response.geturl() != url:
            sys.exit("Unexpected DBX assets URL")
        page = response.read(MAX_ASSETS_BYTES + 1)
    if len(page) > MAX_ASSETS_BYTES:
        sys.exit("DBX assets page exceeds 4 MiB")
    try:
        assets.feed(page.decode("utf-8"))
    except UnicodeDecodeError:
        sys.exit("DBX assets page is not valid UTF-8")
    assets.close()
    if len(assets.digests) != 1:
        sys.exit("Expected exactly one SHA-256 for the DBX package")
    print(json.dumps({"version": version, "url": "https://github.com" + path,
                      "sha256": assets.digests[0]}))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: resolve.py <amd64|arm64>")
    main(sys.argv[1])
