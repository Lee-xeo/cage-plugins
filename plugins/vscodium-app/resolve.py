"""Prints the latest VSCodium release for this processor as JSON.

The release page redirects to the latest tag, so the version is known without
GitHub's API. Each archive has its SHA-256 published beside it."""
import json
import re
import sys
import urllib.request

RELEASES = "https://github.com/VSCodium/vscodium/releases"
FOLDERS = {"amd64": "linux-x64", "arm64": "linux-arm64"}


def main():
    folder = FOLDERS[sys.argv[1]]
    latest = urllib.request.Request(RELEASES + "/latest", method="HEAD")
    with urllib.request.urlopen(latest, timeout=30) as response:
        version = response.geturl().rsplit("/", 1)[-1]
    if not re.fullmatch(r"\d+(\.\d+){1,3}", version):
        sys.exit("no release listed")
    url = f"{RELEASES}/download/{version}/VSCodium-{folder}-{version}.tar.gz"
    with urllib.request.urlopen(url + ".sha256", timeout=30) as response:
        digest = response.read(1024).decode("ascii").split()[0]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        sys.exit("no checksum published")
    print(json.dumps({"version": version, "url": url, "sha256": digest}))


main()
