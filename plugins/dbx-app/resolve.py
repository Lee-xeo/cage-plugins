"""Resolve the stable DBX Debian package and GitHub's published SHA-256."""
import json
import re
import sys
import urllib.request
from html.parser import HTMLParser

RELEASES = "https://github.com/t8y2/dbx/releases"


class Assets(HTMLParser):
    # The maintenance proxy permits github.com but not api.github.com.
    # Only accept a digest in the same release row as the exact package.
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.selected = False
        self.digests = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.selected = False
        elif tag == "a":
            self.selected = dict(attrs).get("href") == self.path

    def handle_endtag(self, tag):
        if tag == "li":
            self.selected = False

    def handle_data(self, text):
        if self.selected and re.fullmatch(r"sha256:[a-f0-9]{64}", text.strip()):
            self.digests.append(text.strip()[7:])


def main(arch):
    if arch not in ("amd64", "arm64"):
        sys.exit("Unsupported DBX architecture")
    with urllib.request.urlopen(f"{RELEASES}/latest", timeout=30) as response:
        release = re.fullmatch(re.escape(RELEASES) + r"/tag/v(\d+\.\d+\.\d+)", response.geturl())
    if not release:
        sys.exit("Unexpected DBX release tag")
    version = release[1]
    path = f"/t8y2/dbx/releases/download/v{version}/DBX_{version}_{arch}.deb"
    assets = Assets(path)
    with urllib.request.urlopen(f"{RELEASES}/expanded_assets/v{version}", timeout=30) as response:
        assets.feed(response.read().decode("utf-8"))
    assets.close()
    if len(assets.digests) != 1:
        sys.exit("Expected exactly one SHA-256 for the DBX package")
    print(json.dumps({"version": version, "url": "https://github.com" + path,
                      "sha256": assets.digests[0]}))


if __name__ == "__main__":
    main(sys.argv[1])
