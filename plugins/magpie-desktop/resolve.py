import json
import sys
import urllib.request
import xml.etree.ElementTree as ElementTree


REPOSITORY = "https://github.com/1093244813/magpie-cage-desktop"

architecture = sys.argv[1]
# GitHub caches releases/latest/download; the feed names the exact tag.
with urllib.request.urlopen(REPOSITORY + "/releases.atom", timeout=30) as response:
    feed = ElementTree.fromstring(response.read())
link = feed.find("entry/link", {"": "http://www.w3.org/2005/Atom"})
tag = link.attrib["href"].rsplit("/", 1)[-1]
with urllib.request.urlopen(f"{REPOSITORY}/releases/download/{tag}/release-assets.json", timeout=30) as response:
    release = json.load(response)
if architecture not in release:
    sys.exit(f"No Magpie desktop release for {architecture}")

asset = release[architecture]
print(json.dumps({
    "version": release["version"],
    "url": asset["url"],
    "sha256": asset["sha256"],
}))
