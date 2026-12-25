"""Behaviour tests for plugins/file-directory.

Run from the repository root: python3 -m unittest -v scripts.test_file_directory
The server tests need Linux (macOS refuses file names that are not UTF-8), the
quoting tests Bash, and the page tests Node.js. On Windows, or where Bash or
Node.js is missing, the tests that need them are skipped.
"""
import ast
import errno
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "file-directory"
VIEW = PLUGIN / "view"
BASH = shutil.which("bash")
NODE = shutil.which("node")
POSIX = os.name == "posix"


def load_module(name, path):
    writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = writes


server = load_module("file_directory_server", PLUGIN / "server.py")
build = load_module("cage_plugins_build", ROOT / "scripts" / "build.py")

AWKWARD = [
    b"plain.txt", b"with space", b"it's", b'double"quote', b"$HOME", b"$(touch pwned)", b"`id`", b"a;b&c|d",
    b"star*?[x]", b"bang!bang", b"back\\slash", b"\\'", b"it's !! \n", b"new\nline", b"tab\there", b"cr\rhere",
    b"esc\x1b[31m", b"ctrl\x03c", b"-rf", b"--help", b"~", b"#hash", b" lead", b"trail ", b"{a,b}", b"a=b",
    "中文 目录".encode(), f"全角{chr(0x3000)}空格".encode(), f"bidi{chr(0x202e)}txt.exe".encode(), f"zero{chr(0x200b)}width".encode(),
    f"line{chr(0x2028)}separator".encode(),
    f"emoji 👩{chr(0x200d)}💻".encode(), b"\xff\xfe", b"latin\xe9'! 1", b"\xe4\xb8 7", b"\x7f1", b"<img src=x onerror=alert(1)>",
]


class PackageTest(unittest.TestCase):
    def test_market_checks(self):
        manifest = build.manifest(PLUGIN)
        i18n = build.load_i18n(PLUGIN, "")
        self.assertEqual(set(build.REQUIRED_LOCALES), set(i18n))
        self.assertEqual(manifest["version"], server.VERSION)
        self.assertEqual((manifest["kind"], manifest["permissions"]), ("guest", []))
        self.assertTrue(build.pack(PLUGIN))
        authors = json.loads((ROOT / "authors.json").read_text(encoding="utf-8"))
        self.assertEqual(authors["file-directory"], "caihao373-star")

    def test_both_views_share_one_page(self):
        page, panel = build.manifest(PLUGIN)["contributes"]["views"]
        self.assertEqual(page["entry"], panel["entry"])
        self.assertNotIn("presentation", page)
        self.assertEqual(panel["presentation"], "floating")

    def test_tools_are_for_the_page_only_and_worded_neutrally(self):
        self.assertEqual({tool["name"] for tool in server.TOOLS}, set(server.HANDLERS))
        for tool in server.TOOLS:
            self.assertEqual(tool["_meta"], {"ui": {"visibility": ["app"]}})
            build.check_wording(tool["name"], json.dumps(tool, ensure_ascii=False))

    def test_server_has_no_way_to_write_run_or_connect(self):
        tree = ast.parse((PLUGIN / "server.py").read_text(encoding="utf-8"))
        imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertFalse([node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)])
        self.assertEqual(imports, {"json", "os", "re", "stat", "sys", "threading", "unicodedata"})
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == "os"}
        self.assertEqual(used, {"path", "scandir", "stat", "lstat"})
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        self.assertFalse(names & {"open", "exec", "eval", "compile", "__import__"})

    def test_sources_hold_no_invisible_characters(self):
        # A literal line separator in a JavaScript regular expression is a syntax error.
        paths = [path for path in PLUGIN.rglob("*") if path.suffix in {".py", ".js", ".html", ".css", ".json", ".md", ".svg"}]
        self.assertIn(VIEW / "core.js", paths)
        for path in paths + [pathlib.Path(__file__)]:
            # Persian needs the zero-width non-joiner in its translations.
            allowed = {"\n", " "} | ({chr(0x200c)} if path.name == "i18n.json" else set())
            found = {f"U+{ord(character):04X}" for character in set(path.read_text(encoding="utf-8")) - allowed
                     if unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp", "Zs"}}
            self.assertFalse(found, path)

    def test_page_keeps_to_the_sandbox(self):
        html = (VIEW / "index.html").read_text(encoding="utf-8")
        self.assertFalse(re.search(r"<script(?![^>]*\bsrc=)", html))
        self.assertFalse(re.search(r"\son\w+=", html))
        for reference in re.findall(r'(?:src|href)="([^"]+)"', html):
            self.assertTrue((VIEW / reference).is_file(), reference)
        for path in VIEW.iterdir():
            source = path.read_text(encoding="utf-8")
            self.assertNotRegex(source, r"https?://|localStorage|\bfetch\(|XMLHttpRequest|\balert\(|window\.open")

    def test_page_does_not_rely_on_forms(self):
        # The frame has no allow-forms: the browser drops a submission before
        # sending the submit event, so a handler for it never runs.
        html = (VIEW / "index.html").read_text(encoding="utf-8")
        self.assertNotRegex(html, r"(?i)<form\b|\bform(?:action)?=|type=[\"']?(?:submit|image)\b")
        for button in re.findall(r"<button\b[^>]*>", html):
            self.assertIn('type="button"', button)
        for path in VIEW.glob("*.js"):
            self.assertNotRegex(path.read_text(encoding="utf-8"),
                                r"[\"'`](?:submit|form)[\"'`]|<form\b|\.submit\(|requestSubmit|\bonsubmit\b", path.name)


@unittest.skipUnless(POSIX, "needs a POSIX file system")
class FolderCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = os.path.realpath(os.fsencode(temporary.name))
        patch = mock.patch.dict(os.environ, {"HOME": os.fsdecode(self.root)})
        patch.start()
        self.addCleanup(patch.stop)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def file(self, *parts, data=b""):
        with open(self.path(*parts), "wb") as file:
            file.write(data)
        return self.path(*parts)

    def folder(self, *parts):
        os.makedirs(self.path(*parts))
        return self.path(*parts)

    def ok(self, name, **args):
        result = server.call(name, args)
        self.assertNotIn("isError", result, result)
        return result["structuredContent"]

    def fails(self, code, name, **args):
        result = server.call(name, args)
        self.assertTrue(result.get("isError"), result)
        self.assertEqual(result["structuredContent"]["error"], code)

    def browse(self, path=None, **args):
        return self.ok("browse_directory", path=server.to_wire(path or self.root), **args)

    def names(self, *args, **kwargs):
        return [entry["name"] for entry in self.browse(*args, **kwargs)["entries"]]


class BrowseTest(FolderCase):
    def test_order(self):
        for name in (b"file10", b"file2", b"File1", b"\xc2\xb2"):
            self.file(name)
        self.folder(b"zeta")
        self.folder(b"Alpha")
        self.assertEqual(self.names(), ["Alpha", "zeta", "File1", "file2", "file10", "²"])
        self.assertEqual(self.names(descending=True), ["zeta", "Alpha", "²", "file10", "file2", "File1"])
        self.assertEqual(self.names(folders_first=False), ["Alpha", "File1", "file2", "file10", "zeta", "²"])

    def test_home_is_the_default(self):
        listing = self.ok("browse_directory")
        self.assertEqual(listing["path"], server.to_wire(self.root))
        self.assertEqual(listing["home"], listing["path"])

    def test_empty_folder(self):
        listing = self.browse(self.folder(b"empty"))
        self.assertEqual((listing["entries"], listing["total"], listing["offset"]), ([], 0, 0))

    def test_hidden_entries_are_counted_until_shown(self):
        self.file(b".secret")
        self.file(b"seen")
        listing = self.browse()
        self.assertEqual((listing["total"], listing["concealed"]), (1, 1))
        self.assertEqual(self.names(hidden=True), [".secret", "seen"])
        self.assertEqual(self.browse(query="sec")["concealed"], 1)

    def test_filter_covers_every_page_and_accent_form(self):
        for number in range(30):
            self.file(b"item%d" % number)
        decomposed = f"Cafe{chr(0x301)}.txt"  # as macOS writes it
        self.file(decomposed.encode())
        self.assertEqual(self.names(query="ITEM29", limit=5), ["item29"])
        self.assertEqual(self.names(query=f"caf{chr(0xe9)}"), [decomposed])
        self.assertEqual(self.names(query=".*"), [])

    def test_pages(self):
        for number in range(25):
            self.file(b"f%02d" % number)
        seen = [name for offset in (0, 10, 20) for name in self.names(offset=offset, limit=10)]
        self.assertEqual(seen, ["f%02d" % number for number in range(25)])
        shrunk = self.browse(offset=90, limit=10)
        self.assertEqual((shrunk["offset"], len(shrunk["entries"])), (20, 5))

    def test_reveal_finds_the_page(self):
        for number in range(25):
            self.file(b"f%02d" % number)
        listing = self.browse(limit=10, reveal=server.to_wire(self.path(b"f13")))
        self.assertEqual(listing["offset"], 10)
        self.assertEqual(self.browse(limit=10, reveal="/elsewhere/f13")["offset"], 0)

    def test_long_folder_is_cut_and_says_so(self):
        for number in range(12):
            self.file(b"%d" % number)
        with mock.patch.object(server, "MAX_SCAN", 10):
            listing = self.browse()
        self.assertEqual((listing["total"], listing["truncated"]), (10, True))

    def test_kinds(self):
        self.folder(b"folder")
        self.file(b"file", data=b"12345")
        os.symlink(b"folder", self.path(b"to-folder"))
        os.symlink(b"file", self.path(b"to-file"))
        os.symlink(b"nowhere", self.path(b"to-nothing"))
        os.symlink(b"loop", self.path(b"loop"))
        os.mkfifo(self.path(b"pipe"))  # opening it would block
        found = {entry["name"]: (entry["kind"], entry["link"]) for entry in self.browse()["entries"]}
        self.assertEqual(found, {
            "folder": ("folder", False), "file": ("file", False), "to-folder": ("folder", True),
            "to-file": ("file", True), "to-nothing": ("broken", True), "loop": ("broken", True), "pipe": ("other", False)})
        sizes = {entry["name"]: entry.get("size") for entry in self.browse()["entries"]}
        self.assertEqual((sizes["file"], sizes["to-file"], sizes["folder"]), (5, 5, None))

    def test_awkward_names_survive_the_round_trip(self):
        for name in AWKWARD:
            self.file(name)
        listing = self.browse(hidden=True)
        self.assertEqual(listing["total"], len(AWKWARD))
        # What the page receives has gone through JSON.
        entries = json.loads(json.dumps(listing))["entries"]
        self.assertEqual({server.from_wire(entry["path"]) for entry in entries}, {self.path(name) for name in AWKWARD})
        for entry in entries:
            entry["name"].encode("utf-8")  # no lone surrogates
            self.assertEqual(entry["path"].startswith("hex:"), "�" in entry["name"])

    def test_folder_with_a_name_that_is_not_utf8(self):
        self.folder(b"\xff", b"inner")
        listing = self.browse(self.path(b"\xff"))
        self.assertEqual(server.from_wire(listing["path"]), self.path(b"\xff"))
        self.assertEqual(server.from_wire(listing["entries"][0]["path"]), self.path(b"\xff", b"inner"))

    def test_errors(self):
        self.fails("missing", "browse_directory", path=server.to_wire(self.path(b"none")))
        self.fails("not_folder", "browse_directory", path=server.to_wire(self.file(b"file")))
        for path in ("relative", "", "/nul\0", "hex:zz", "hex:61", "/\udcff", 5, ["/"]):
            self.fails("invalid", "browse_directory", path=path)
        for args in ({"offset": -1}, {"offset": True}, {"offset": "0"}, {"limit": 0}, {"limit": 10 ** 9},
                     {"query": 1}, {"hidden": "yes"}):
            self.fails("invalid", "browse_directory", **args)
        self.fails("invalid", "delete_everything")

    def test_permission_denied(self):
        with mock.patch.object(server.os, "scandir", side_effect=PermissionError(errno.EACCES, "Permission denied")):
            self.fails("denied", "browse_directory")

    @unittest.skipIf(POSIX and os.geteuid() == 0, "root reads every folder")
    def test_private_folder_stays_private(self):
        private = self.folder(b"private")
        os.chmod(private, 0)
        self.addCleanup(os.chmod, private, 0o700)
        self.fails("denied", "browse_directory", path=server.to_wire(private))
        self.assertEqual(self.names(), ["private"])

    def test_nothing_on_disk_changes(self):
        self.folder(b"folder")
        self.file(b"folder", b"file", data=b"content")

        def snapshot():
            return sorted((root, sorted(folders), [(name, os.stat(os.path.join(root, name)).st_mtime_ns) for name in sorted(files)])
                          for root, folders, files in os.walk(self.root))
        before = snapshot()
        self.browse(self.path(b"folder"))
        self.ok("resolve_path", text="folder/file")
        self.ok("quote_paths", paths=[server.to_wire(self.path(b"folder", b"file"))])
        self.assertEqual(snapshot(), before)


class ResolveTest(FolderCase):
    def resolve(self, typed, base=None):
        found = self.ok("resolve_path", text=typed, base=server.to_wire(base or self.root))
        return server.from_wire(found["folder"]), found["reveal"] and server.from_wire(found["reveal"])

    def test_folders(self):
        inner = self.folder(b"outer", b"inner")
        outer = self.path(b"outer")
        self.assertEqual(self.resolve("~"), (self.root, None))
        self.assertEqual(self.resolve("~/outer/"), (outer, None))
        self.assertEqual(self.resolve("inner", outer), (inner, None))
        self.assertEqual(self.resolve("..", inner), (outer, None))
        self.assertEqual(self.resolve("//" + os.fsdecode(outer) + "//inner/."), (inner, None))
        self.assertEqual(self.resolve("/../.."), (b"/", None))
        self.assertEqual(self.resolve("  ~/outer \n"), (outer, None))

    def test_files_are_shown_in_their_folder(self):
        self.file(b"note.txt")
        self.assertEqual(self.resolve("note.txt"), (self.root, self.path(b"note.txt")))
        self.assertFalse(self.ok("resolve_path", text="~/note.txt")["hidden"])
        self.file(b".profile")
        self.assertTrue(self.ok("resolve_path", text="~/.profile")["hidden"])
        os.symlink(b"nowhere", self.path(b"broken"))
        self.assertEqual(self.resolve("broken"), (self.root, self.path(b"broken")))

    def test_spaces_in_a_name_win_over_trimming(self):
        self.folder(b"a")
        spaced = self.folder(b"a ")
        self.assertEqual(self.resolve("a "), (spaced, None))
        leading = self.file(b" a")
        self.assertEqual(self.resolve(" a"), (self.root, leading))

    def test_a_name_of_only_spaces(self):
        # Such a name is allowed, so without one the answer is "missing", not "invalid".
        self.fails("missing", "resolve_path", text="   ")
        blank = self.folder(b"   ")
        self.assertEqual(self.resolve("   "), (blank, None))
        self.assertEqual(self.resolve("~/   "), (blank, None))
        self.fails("missing", "resolve_path", text="  ")

    def test_shell_syntax_is_not_expanded(self):
        self.fails("missing", "resolve_path", text="$HOME")
        self.fails("missing", "resolve_path", text="~/$(id)")

    def test_errors(self):
        self.file(b"file")
        self.fails("missing", "resolve_path", text="~/none")
        self.fails("not_folder", "resolve_path", text="~/file/below")
        for typed in ("", "/nul\0", "/\udcff", None):
            self.fails("invalid", "resolve_path", text=typed)


@unittest.skipUnless(POSIX, "needs POSIX paths")
class QuoteTest(unittest.TestCase):
    def quote(self, paths):
        return server.call("quote_paths", {"paths": [server.to_wire(path) for path in paths]})["structuredContent"]["text"]

    def test_readable_forms(self):
        self.assertEqual(self.quote([b"/usr/lib/x86_64-linux-gnu"]), "/usr/lib/x86_64-linux-gnu")
        self.assertEqual(self.quote([b"/a b/it's"]), "'/a b/it'\\''s'")
        self.assertEqual(self.quote([b"/a\nb"]), "$'/a\\nb'")
        self.assertEqual(self.quote([b"/\xff!'"]), "$'/\\377\\041\\047'")
        self.assertEqual(self.quote(["/中文".encode()]), "'/中文'")

    def test_nothing_a_terminal_acts_on_is_pasted(self):
        every = bytes(range(1, 256)).replace(b"/", b"")
        for name in AWKWARD + [every]:
            quoted = self.quote([b"/" + name])
            self.assertTrue(quoted.isprintable(), quoted)
            if quoted.startswith("$'"):
                # Older versions of Bash end the quotes at any ' while looking for "!".
                self.assertNotRegex(quoted[2:-1], "['!]")

    @unittest.skipUnless(BASH, "needs Bash")
    def test_bash_reads_back_the_same_bytes(self):
        every = bytes(range(1, 256)).replace(b"/", b"")
        paths = [b"/tmp/" + name for name in AWKWARD + [every]]

        def arguments(text):
            for locale in ("C", "C.UTF-8"):
                result = subprocess.run([BASH, "--norc", "--noprofile", "-c", b"printf '%s\\0' " + text.encode()],
                                        capture_output=True, env={"PATH": os.environ["PATH"], "LC_ALL": locale})
                self.assertEqual(result.returncode, 0, result.stderr)
                yield result.stdout.split(b"\0")[:-1]
        for path in paths:
            for read in arguments(self.quote([path])):
                self.assertEqual(read, [path])
        for read in arguments(self.quote(paths)):
            self.assertEqual(read, paths)

    def test_limits(self):
        fits = b"/" + b"a" * (server.COPY_LIMIT - 1)
        self.assertEqual(len(self.quote([fits])), server.COPY_LIMIT)
        for paths, code in (([server.to_wire(fits + b"a")], "too_long"), (["/a", server.to_wire(fits)], "too_long"),
                            ([], "invalid"), ("/a", "invalid"), (["a"], "invalid"), ([None], "invalid")):
            result = server.call("quote_paths", {"paths": paths})
            self.assertEqual(result["structuredContent"]["error"], code)


class ProtocolTest(FolderCase):
    def talk(self, *lines):
        data = b"".join((line if isinstance(line, bytes) else json.dumps(line).encode()) + b"\n" for line in lines)
        result = subprocess.run([sys.executable, "-B", str(PLUGIN / "server.py")], input=data, capture_output=True,
                                timeout=30, env={"HOME": os.fsdecode(self.root), "PATH": os.environ["PATH"], "LC_ALL": "C"})
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        return {message["id"]: message for message in map(json.loads, result.stdout.splitlines())}

    def test_session(self):
        self.file("名字".encode())
        replies = self.talk(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            b"not json", b"\xff", b"[]", b"",
            {"jsonrpc": "2.0", "id": "two", "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "browse_directory"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": ["odd"], "arguments": 5}},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 6, "method": "ping"})
        self.assertEqual(set(replies), {1, "two", 3, 4, 5, 6})
        self.assertEqual(replies[1]["result"]["serverInfo"]["version"], server.VERSION)
        self.assertEqual(len(replies["two"]["result"]["tools"]), 3)
        self.assertEqual(replies[3]["result"]["structuredContent"]["entries"][0]["name"], "名字")
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertEqual(replies[5]["error"]["code"], -32601)

    def test_a_folder_that_never_answers_does_not_block_the_rest(self):
        release, sent = threading.Event(), []

        def request(number, name, args):
            return server.handle({"id": number, "method": "tools/call", "params": {"name": name, "arguments": args}})
        with mock.patch.object(server, "send", sent.append), \
                mock.patch.dict(server.HANDLERS, {"browse_directory": lambda args: release.wait(20) and {}}):
            stuck = [request(number, "browse_directory", {}) for number in range(server.MAX_WORKERS)]
            try:
                request(100, "quote_paths", {"paths": ["/a b"]})
                request(101, "browse_directory", {})
                self.assertEqual([message["id"] for message in sent], [100, 101])
                self.assertEqual(sent[0]["result"]["structuredContent"]["text"], "'/a b'")
                self.assertEqual(sent[1]["result"]["structuredContent"]["error"], "busy")
            finally:
                release.set()
                for thread in stuck:
                    thread.join(20)
            request(102, "browse_directory", {}).join(20)
        self.assertNotIn("isError", sent[-1]["result"])


@unittest.skipUnless(NODE, "needs Node.js")
class PageTest(unittest.TestCase):
    def node(self, body, data=None):
        script = """
const assert = require("node:assert/strict");
require(process.argv[1]); require(process.argv[2]);
const core = globalThis.FileDirectoryCore, texts = globalThis.FileDirectoryStrings;
const tick = () => new Promise(resolve => setTimeout(resolve, 5));
let input = "";
process.stdin.on("data", part => { input += part; }).on("end", async () => {
  const data = JSON.parse(input);
  try { await (async () => { %s })(); } catch (error) { console.error(error); process.exit(1); }
  process.exit(0);
});""" % body
        result = subprocess.run([NODE, "-e", script, str(VIEW / "core.js"), str(VIEW / "strings.js")],
                                input=json.dumps(data).encode(), capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_scripts_parse(self):
        for path in VIEW.glob("*.js"):
            result = subprocess.run([NODE, "--check", str(path)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_every_language_has_every_text(self):
        html = (VIEW / "index.html").read_text(encoding="utf-8")
        script = (VIEW / "app.js").read_text(encoding="utf-8")
        used = set(re.findall(r'data-(?:text|label|aria|placeholder)="(\w+)"', html))
        used |= set(re.findall(r'\bt\("(\w+)"', script))
        used |= {"folder", "file", "other", "broken", "unknown", "retry", "showHidden", "clearFilter"}
        self.node("""
          const holes = text => (text.match(/\\{\\w+\\}/g) || []).sort();
          const english = texts.all.en;
          for (const key of data) assert.ok(english[key], key);
          for (const strings of Object.values(texts.all)) {
            assert.deepEqual(Object.keys(strings).sort(), Object.keys(english).sort());
            for (const key of Object.keys(english)) assert.deepEqual(holes(strings[key]), holes(english[key]), key);
          }
          const zh = texts.pick("zh-CN").strings;
          assert.deepEqual([zh.title, zh.copyPath, zh.copyArgument], ["文件目录", "复制路径", "复制为终端参数"]);
          assert.equal(texts.pick("zh-Hant-HK").tag, "zh-TW");
          assert.equal(texts.pick("fr").tag, "en");
          assert.equal(texts.pick(undefined).tag, "en");
        """, sorted(used))

    def test_paths_match_the_server(self):
        cases = []
        for path in [b"/", b"/a", b"/a/\xff/b", f"/{chr(0xfeff)}bom/中".encode()] + [b"/dir/" + name for name in AWKWARD]:
            parts = [part for part in path.split(b"/") if part]
            crumbs = [["/", "/"]] + [[server.shown(part), server.to_wire(b"/" + b"/".join(parts[:index + 1]))]
                                     for index, part in enumerate(parts)]
            cases.append({"path": server.to_wire(path), "crumbs": crumbs})
        self.node("""
          for (const { path, crumbs } of data) {
            const place = core.placeOf(path);
            assert.deepEqual(place.crumbs.map(crumb => [crumb.name, crumb.path]), crumbs);
            assert.equal(place.parent, crumbs.length > 1 ? crumbs[crumbs.length - 2][1] : null);
          }
        """, cases)

    def test_plain_copy(self):
        self.node("""
          assert.deepEqual(core.plainPaths(["/a b"]), { text: "/a b", control: false });
          assert.deepEqual(core.plainPaths(["/a\\nb"]), { text: "/a\\nb", control: true });
          assert.equal(core.plainPaths(["/a", "/b"]).text, "/a\\n/b");
          assert.equal(core.plainPaths(["/a", "/b\\nc"]).error, "line_break");
          assert.equal(core.plainPaths(["hex:2fff"]).error, "not_text");
          assert.equal(core.plainPaths(["/" + "a".repeat(core.COPY_LIMIT - 1)]).error, undefined);
          assert.equal(core.plainPaths(["/" + "中".repeat(core.COPY_LIMIT / 3 + 1)]).error, "too_long");
        """)

    def test_names_cannot_hide_characters(self):
        shown = [*range(0x20), *range(0x7f, 0xa0), 0xad, 0x61c, 0x200b, 0x200e, 0x200f,
                 *range(0x2028, 0x202f), *range(0x2060, 0x2070), 0xfeff]
        kept = [0x20, 0x7e, 0xa0, 0x200c, 0x200d, 0x2027, 0x202f, 0x3000, 0x4e2d, 0x1f4bb]
        self.node("""
          for (const code of data.shown) {
            const mark = code < 0x20 ? String.fromCodePoint(0x2400 + code)
              : "⟨U+" + code.toString(16).toUpperCase().padStart(4, "0") + "⟩";
            assert.equal(core.visible("a" + String.fromCodePoint(code) + "b"), "a" + mark + "b");
          }
          for (const code of data.kept) {
            const name = "a" + String.fromCodePoint(code) + "b";
            assert.equal(core.visible(name), name);
          }
        """, {"shown": shown, "kept": kept})
        self.node("""
          assert.equal(core.visible("a\\nb\\u001b"), "a\\u240ab\\u241b");
          assert.equal(core.visible("x\\u202etxt.exe"), "x⟨U+202E⟩txt.exe");
          assert.equal(core.visible("中文 👩\\u200d💻 <b>"), "中文 👩\\u200d💻 <b>");
        """)

    def test_selection(self):
        self.node("""
          const entries = ["a", "b", "c", "d"].map(name => ({ path: "/" + name }));
          const selection = new core.Selection();
          selection.only(entries[1]);
          selection.range(entries, 3);
          assert.deepEqual(selection.paths, ["/b", "/c", "/d"]);
          selection.range(entries, 0);
          assert.deepEqual(selection.paths, ["/a", "/b"]);
          selection.toggle(entries[0]);
          selection.toggle({ path: "/other-page" });
          assert.deepEqual(selection.paths, ["/b", "/other-page"]);
          selection.range(entries, 2);  // the anchor is on another page
          assert.deepEqual(selection.paths, ["/c"]);
          selection.all(entries);
          selection.retain(entries.slice(2));
          assert.deepEqual(selection.paths, ["/c", "/d"]);
        """)

    def test_stale_requests(self):
        self.node("""
          const sent = [], outcomes = [];
          const bridge = core.createBridge(message => sent.push(message), () => {});
          const latest = core.createLatest();
          const read = name => {
            const stale = latest.begin();
            bridge.tool(name, {}, { stale, read: true }).then(
              () => outcomes.push([name, stale()]), error => outcomes.push([name, error.code]));
          };
          for (const name of ["1", "2", "3", "4", "5", "6"]) read(name);
          // Four folders are being read. Copying does not wait for them.
          assert.deepEqual(sent.map(message => message.params.name), ["1", "2", "3", "4"]);
          bridge.request("ui/copy", { text: "x" }).catch(() => {});
          assert.equal(sent[4].method, "ui/copy");
          bridge.receive({ jsonrpc: "2.0", id: 2, result: { structuredContent: {} } });
          await tick();
          // 5 was dropped unsent when 6 replaced it; the late answer is known to be stale.
          assert.deepEqual(outcomes, [["5", "stale"], ["2", true]]);
          assert.equal(sent[5].params.name, "6");
          bridge.receive({ jsonrpc: "2.0", id: sent[5].id, result: { structuredContent: {} } });
          await tick();
          assert.deepEqual(outcomes[2], ["6", false]);
        """)

    def test_failures_and_notices(self):
        self.node("""
          const sent = [], notices = [];
          const bridge = core.createBridge(message => sent.push(message), (...notice) => notices.push(notice), 20);
          const failed = promise => promise.then(() => assert.fail("resolved"), error => error.code);
          const refused = failed(bridge.tool("t", {}));
          bridge.receive({ jsonrpc: "2.0", id: 1, result: { isError: true, structuredContent: { error: "denied", message: "no" } } });
          assert.equal(await refused, "denied");
          const stopped = failed(bridge.tool("t", {}));
          bridge.receive({ jsonrpc: "2.0", id: 2, error: { code: -32003, message: "not running" } });
          assert.equal(await stopped, -32003);
          assert.equal(await failed(bridge.request("ui/copy", {})), -32004);  // no answer at all
          bridge.receive({ jsonrpc: "2.0", id: 3, result: {} });               // too late: ignored
          bridge.receive({ jsonrpc: "2.0", method: "ui/themeChanged", params: { scheme: "dark" } });
          bridge.receive(null);
          bridge.receive({ other: true });
          assert.deepEqual(notices, [["ui/themeChanged", { scheme: "dark" }]]);
        """)


if __name__ == "__main__":
    unittest.main()
