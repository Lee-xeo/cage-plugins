"""Use the Linux release selected by AdsPower's official download page."""
import json
import re
import sys
import urllib.request

LATEST = "https://api.adspower.com/client/sys-client-version/get-latest-version?system=com_linux"


def main():
    if sys.argv[1] != "amd64":
        sys.exit("AdsPower for Linux requires x86-64. ARM64 is not supported.")

    with urllib.request.urlopen(LATEST, timeout=30) as response:
        release = json.load(response)
    data = release.get("data")
    if release.get("code") != 0 or not isinstance(data, dict):
        sys.exit("AdsPower did not return a Linux release.")
    version = data.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version):
        sys.exit("Invalid AdsPower version.")
    url = data.get("url")
    if url != (f"https://version-v2.adspower.net/software/linux-x64-global/{version}/"
               f"AdsPower-Global-{version}-x64.deb"):
        sys.exit("Unexpected AdsPower Linux package URL.")
    print(json.dumps({"version": version, "url": url}))


if __name__ == "__main__":
    main()
