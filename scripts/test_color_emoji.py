"""Offline tests. Never run sudo or fc-cache or write outside a temporary directory."""
import importlib.util
import os
from pathlib import Path
from struct import pack, pack_into
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET


def load(name):
    path = Path(__file__).resolve().parents[1] / "plugins/color-emoji" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fonts = load("fonts")
server = load("server")
TEXT = "0123456789#*©®™→─█中あ한ا❤"
FACE = "DejaVuSans.ttf"


def fixture(chars, color=False):
    """Small SFNT test data with known glyph IDs, no redistributed fonts."""
    mapping = {ord(c): i + 1 for i, c in enumerate(chars)}
    parts = {b"head": bytes(54), b"cmap": fonts.encode_cmap(mapping, pack(">5H", 6, 10, 0, 0, 0)),
             b"hmtx": b"original widths", b"glyf": b"original outlines"}
    if color:
        parts.update({b"CBDT": b"images", b"CBLC": b"locations"})
    result = bytearray(pack(">IH6x", 0x10000, len(parts)) + bytes(16 * len(parts)))
    for i, (tag, data) in enumerate(sorted(parts.items())):
        padded = data + bytes(-len(data) % 4)
        pack_into(">4sIII", result, 12 + 16*i, tag, fonts.checksum(padded), len(result), len(data))
        if tag == b"head":
            adjustment = len(result) + 8
        result += padded
    pack_into(">I", result, adjustment, (0xB1B0AFBA - fonts.checksum(result)) & 0xFFFFFFFF)
    return result


class OverlayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(fonts, ROOT_UID=os.getuid(), SYSTEM=root/"system",
                                         RULE=root/"conf.d/55-color-emoji.conf", STORE=root/"copies"))
        self.cache = self.enterContext(patch.object(subprocess, "run"))
        fonts.RULE.parent.mkdir()
        self.sans = fonts.SYSTEM / "dejavu" / FACE
        self.noto = fonts.SYSTEM / "noto/NotoColorEmoji.ttf"
        for path in (self.sans, self.noto):
            path.parent.mkdir(parents=True)
        self.sans.write_bytes(fixture(TEXT + "☕⚡😀"))
        self.noto.write_bytes(fixture(TEXT + "☕😀", color=True))

    def test_apply_preserves_text_and_uncovered_emoji(self):
        original = self.sans.read_bytes()
        mono = self.sans.with_name("DejaVuSansMono.ttf")
        mono.write_bytes(fixture("─☕0⚡"))
        self.assertEqual(fonts.run("status")["state"], "ready")
        self.assertFalse(fonts.STORE.exists())
        self.cache.assert_not_called()
        self.assertEqual(fonts.run("apply")["state"], "applied")
        new = (fonts.STORE / FACE).read_bytes()
        self.assertEqual(fonts.checksum(new), 0xB1B0AFBA)
        data, offsets = fonts.cmap(new)
        keep = {ord(c): i + 1 for i, c in enumerate(TEXT + "☕⚡😀") if c not in "☕😀"}
        self.assertEqual(fonts.unicode_map(data, offsets[3, 10]), keep)
        self.assertEqual(fonts.bmp_map(data, offsets[3, 1]), keep)
        self.assertIn(b"original widths", new)
        self.assertIn(b"original outlines", new)
        self.assertEqual(self.sans.read_bytes(), original)
        self.assertEqual((fonts.STORE / fonts.TEXT).read_bytes(), original)
        xml = ET.parse(fonts.RULE)
        self.assertEqual([p.text for p in xml.findall("dir")], [str(fonts.STORE)])
        rejected = xml.findall("selectfont/rejectfont/glob")
        self.assertCountEqual([p.text for p in rejected], [str(self.sans), str(mono)])
        self.assertEqual([int(p.text) for p in xml.findall(".//charset/int")], [ord("☕")] * 2)
        data, offsets = fonts.cmap((fonts.STORE / mono.name).read_bytes())
        self.assertEqual(fonts.bmp_map(data, offsets[3, 1]), {ord("─"): 1, ord("0"): 3, ord("⚡"): 4})
        self.assertEqual(fonts.run("apply")["state"], "applied")
        self.cache.assert_called_once()
        for _ in range(2):
            self.assertEqual(fonts.run("restore")["state"], "ready")
            self.assertFalse(fonts.RULE.exists() or fonts.STORE.exists())

    def test_changed_source_and_interrupted_install(self):
        fonts.run("apply")
        self.noto.write_bytes(fixture("☕⚡😀", color=True))
        self.assertEqual(fonts.run("status")["state"], "outdated")
        self.assertEqual(fonts.run("apply")["state"], "applied")
        data, offsets = fonts.cmap((fonts.STORE / FACE).read_bytes())
        self.assertNotIn(ord("⚡"), fonts.unicode_map(data, offsets[3, 10]))
        fonts.RULE.unlink()  # Process ended before the atomic publication.
        self.assertTrue(fonts.run("status")["restorable"])
        self.assertEqual(fonts.run("apply")["state"], "applied")
        self.assertEqual(self.cache.call_count, 3)

    def test_missing_or_corrupt_source_does_not_install_or_block_restore(self):
        fonts.run("apply")
        self.noto.unlink()
        self.assertEqual(fonts.run("status")["state"], "missing")
        self.assertTrue(fonts.RULE.exists())
        self.assertFalse(fonts.run("restore")["active"])
        self.noto.write_bytes(b"invalid")
        self.assertEqual(fonts.run("apply")["error"], "missing")
        self.assertFalse(fonts.RULE.exists() or fonts.STORE.exists())

    def test_font_cache_failure_exposes_originals_even_on_update(self):
        fonts.run("apply")
        self.noto.write_bytes(fixture("☕⚡", color=True))

        def fail(*args, **kwargs):
            self.assertFalse(fonts.RULE.exists())
            raise subprocess.CalledProcessError(1, "fc-cache")

        self.cache.side_effect = fail
        self.assertEqual(fonts.run("apply")["error"], "cache")
        self.assertFalse(fonts.RULE.exists() or fonts.STORE.exists())
        self.assertEqual(list(fonts.RULE.parent.iterdir()), [])

    def test_cannot_publish(self):
        with patch.object(os, "link", side_effect=PermissionError):
            self.assertEqual(fonts.run("apply")["error"], "failed")
        self.assertFalse(fonts.RULE.exists() or fonts.STORE.exists())

    def test_unowned_directory_and_links_are_never_adopted(self):
        fonts.STORE.mkdir()
        other = fonts.STORE / FACE
        other.write_bytes(b"local font")
        self.assertEqual(fonts.run("apply")["error"], "conflict")
        self.assertEqual(other.read_bytes(), b"local font")
        fonts.RULE.symlink_to(other)
        self.assertEqual(fonts.run("restore")["error"], "conflict")
        self.assertTrue(fonts.RULE.is_symlink())
        self.assertEqual(other.read_bytes(), b"local font")
        self.cache.assert_not_called()

    def test_restore_only_removes_unchanged_owned_files(self):
        fonts.run("apply")
        altered = fonts.STORE / FACE
        altered.write_bytes(b"custom")
        foreign = fonts.STORE / "extra.ttf"
        foreign.write_bytes(b"other")
        self.assertEqual(fonts.run("apply")["error"], "conflict")
        self.assertFalse(fonts.run("restore")["active"])
        self.assertFalse(fonts.RULE.exists())
        self.assertEqual(set(fonts.STORE.iterdir()), {altered, foreign})
        self.assertEqual((altered.read_bytes(), foreign.read_bytes()), (b"custom", b"other"))

    def test_foreign_rule_or_manifest_stops_changes(self):
        fonts.run("apply")
        original = fonts.RULE.read_bytes()
        for file in (fonts.RULE, fonts.STORE / "manifest.json"):
            file.write_bytes(b"custom")
            for action in ("restore", "apply"):
                self.assertEqual(fonts.run(action)["error"], "conflict")
                self.assertEqual(file.read_bytes(), b"custom")
                self.assertTrue((fonts.STORE / FACE).exists())
            fonts.RULE.write_bytes(original)


class ServerTests(unittest.TestCase):
    def test_page_only_and_no_arbitrary_parameters(self):
        listed = server.answer({"method": "tools/list"})["tools"]
        self.assertEqual(len(listed), 3)
        for tool in listed:
            self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"])
        with patch.object(server, "operate") as operate:
            for name, args in [("color_emoji_apply", {"path": "/"}), ("unknown", {})]:
                response = server.answer({"method": "tools/call", "params": {"name": name, "arguments": args}})
                self.assertTrue(response["isError"])
            operate.assert_not_called()

    def test_denial_reports_status_without_privilege(self):
        with patch.object(server.sys, "platform", "linux"), patch.object(Path, "read_text", return_value="13.0"), \
                patch.object(subprocess, "run") as run:
            run.side_effect = [subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0, b'{"state":"ready"}')]
            self.assertEqual(server.operate("apply"), {"state": "ready", "error": "denied"})
            write, status = run.call_args_list
            self.assertEqual(write.args[0][:3], ["/usr/bin/sudo", "-n", "--"])
            self.assertEqual(status.args[0][0], "/usr/bin/python3")
            self.assertEqual(status.args[0][-1], "status")


if __name__ == "__main__":
    unittest.main()
