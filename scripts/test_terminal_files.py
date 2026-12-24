"""Run with python3 -m unittest scripts.test_terminal_files on Linux."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/terminal-files"


@unittest.skipUnless(sys.platform == "linux", "The service runs inside Linux")
class TerminalFilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.target = self.home / "out"
        self.target.mkdir()
        manifest = json.loads((PLUGIN / "plugin.json").read_text())
        command = manifest["contributes"]["mcpServers"][0]["command"]
        self.child = subprocess.Popen(command, cwd=PLUGIN, text=True, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env={**os.environ, "HOME": str(self.home)})
        self.addCleanup(self.child.__exit__, None, None, None)
        self.rpc("initialize", protocolVersion="2025-11-25")

    def rpc(self, method, **params):
        msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        print(json.dumps(msg), file=self.child.stdin, flush=True)
        return json.loads(self.child.stdout.readline())["result"]

    def call(self, tool, error=None, **args):
        result = self.rpc("tools/call", name=tool, arguments=args)
        if error:
            self.assertTrue(result.get("isError"), result)
            self.assertEqual(result["content"][0]["text"], error)
        else:
            self.assertFalse(result.get("isError"), result)
            return result["structuredContent"]

    def source(self, entry):
        listing = self.call("list_folder", path=str(entry.parent))
        stamp = next(row["stamp"] for row in listing["items"] if row["name"] == entry.name)
        return {"path": str(entry), "stamp": stamp}

    def destination(self, folder):
        return {"directory": str(folder), "directoryStamp": self.call("list_folder", path=str(folder))["stamp"]}

    def test_page_only(self):
        tools = self.rpc("tools/list")["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"list_folder", "new_folder", "rename_entry", "copy_entry"})
        for tool in tools:
            self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"])

    def test_filter_and_sort_before_paging(self):
        (self.home / ".notes").touch()
        for i in range(251):
            (self.home / f"notes {i}.txt").write_bytes(b"x" * i)
        sizes = []
        while len(sizes) < 251:
            page = self.call("list_folder", query="NOTES", sort="size", desc=True, offset=len(sizes))
            self.assertEqual(page["total"], 251)
            self.assertTrue(page["items"])
            sizes.extend(row["size"] for row in page["items"])
        self.assertEqual(sizes, list(reversed(range(251))))
        self.assertEqual(self.call("list_folder", hidden=True, query=".notes")["total"], 1)

    def test_no_overwrite(self):
        original = self.home / "Lee's $1.txt"
        original.write_text("report")
        existing = self.target / original.name
        existing.write_text("keep")
        dest = self.destination(self.target)
        self.call("copy_entry", **self.source(original), **dest)
        self.assertEqual(existing.read_text(), "keep")
        copy = self.target / "Lee's $1 (2).txt"
        self.assertEqual(copy.read_text(), "report")
        self.call("rename_entry", "exists", name=existing.name, **self.source(copy))
        self.assertEqual(existing.read_text(), "keep")
        self.call("rename_entry", name="final.txt", **self.source(copy))
        self.assertEqual((self.target / "final.txt").read_text(), "report")

    def test_stale_selection_and_redirected_destination(self):
        source = self.home / "input"
        source.write_text("before")
        old = self.source(source)
        dest = self.destination(self.target)
        source.write_text("after")
        self.call("copy_entry", "changed", **old, **dest)
        self.target.rename(self.home / "former")
        self.target.mkdir()
        self.call("new_folder", "changed", name="data", **dest)
        self.target.rmdir()
        self.target.symlink_to(self.home.parent)
        self.call("new_folder", "changed", name="data", **dest)
        self.assertFalse((self.home.parent / "data").exists())

    def test_copy_tree_and_clean_up_after_link(self):
        source = self.home / "folder"
        source.mkdir()
        (source / "input.txt").write_text("data")
        link = source / "pointer"
        link.symlink_to(self.home.parent)
        operation = {**self.source(source), **self.destination(self.target)}
        self.call("copy_entry", "unsafe", **operation)
        self.assertEqual(list(self.target.iterdir()), [])
        link.unlink()
        self.call("copy_entry", **operation)
        self.assertEqual((self.target / "folder/input.txt").read_text(), "data")
        self.call("copy_entry", "nested", **self.source(source), **self.destination(source))

    def test_special_paths_and_invalid_names(self):
        dest = self.destination(self.home)
        for name in ("..", ".", "../outside", "/tmp", "a/b", ""):
            self.call("new_folder", "invalid", name=name, **dest)
        self.call("new_folder", "denied", name="test", **self.destination(self.home.parent))
        for path in ("/proc/self", "/sys", "/dev/"):
            self.call("list_folder", "denied", path=path)

    def test_non_utf8_path_round_trip(self):
        path = os.fsencode(self.home) + b"/odd-\xff"
        with open(path, "wb"):
            pass
        item, = self.call("list_folder", query="odd")["items"]
        result = subprocess.check_output(["bash", "--norc", "-c", "printf %s " + item["argument"]])
        self.assertEqual(result, path)
        self.assertNotIn("stamp", item)
