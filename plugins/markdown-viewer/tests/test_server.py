from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
SERVER_PATH = PLUGIN_DIR / "server.py"
MANIFEST_PATH = PLUGIN_DIR / "plugin.json"
RESERVED = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")


def contains_reserved(text: str) -> str | None:
    lowered = text.lower()
    words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", lowered))
    for word in RESERVED:
        if (word in lowered) if (" " in word or not word.isascii()) else (word in words):
            return word
    return None


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "README.md").write_text("# Hello\n\nWorld\n", encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "guide.markdown").write_text(
            "## Guide\n\nSee [[README]] and [Demo](demo.mdx).\n",
            encoding="utf-8",
        )
        (self.root / "docs" / "demo.mdx").write_text("# MDX\n\nBack to [[guide]].\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("not markdown", encoding="utf-8")

        for ignored in (".git", "node_modules", "_output", "__pycache__", ".venv"):
            d = self.root / ignored
            d.mkdir()
            (d / "ignored.md").write_text("# Ignored\n", encoding="utf-8")

        self.outside = tempfile.TemporaryDirectory()
        self.outside_file = pathlib.Path(self.outside.name) / "secret.md"
        self.outside_file.write_text("# Secret\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()
        self.outside.cleanup()

    def run_rpc(self, messages: list[str]) -> list[dict]:
        proc = subprocess.run(
            [sys.executable, str(SERVER_PATH), str(self.root)],
            input="\n".join(messages) + "\n",
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]

    def test_missing_or_invalid_root_cli(self):
        missing_arg = subprocess.run(
            [sys.executable, str(SERVER_PATH)],
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertNotEqual(missing_arg.returncode, 0)
        self.assertIn("project root", missing_arg.stderr.lower())

        bad_dir = subprocess.run(
            [sys.executable, str(SERVER_PATH), str(self.root / "nonexistent")],
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertNotEqual(bad_dir.returncode, 0)

    def test_stdio_lifecycle_and_listing(self):
        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "  ",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_markdown_files", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "unknown/method"}),
            "{not-json",
        ])
        self.assertEqual(len(replies), 6)
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(replies[0]["result"]["serverInfo"], {"name": manifest["name"], "version": manifest["version"]})
        self.assertEqual(replies[1]["result"], {})
        tool_names = [t["name"] for t in replies[2]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "list_markdown_files",
                "read_markdown_file",
                "search_markdown_files",
                "get_backlinks",
                "save_markdown_file",
                "read_markdown_asset",
                "list_project_tags",
                "list_project_tasks",
                "toggle_markdown_task",
                "inspect_project_links",
                "update_markdown_task_meta",
                "get_project_graph",
                "rename_markdown_file",
                "save_markdown_asset",
                "replace_in_markdown_files",
                "read_office_document",
                "save_exported_file",
            ],
        )
        tools_by_name = {t["name"]: t for t in replies[2]["result"]["tools"]}
        for app_only in ("read_markdown_asset", "save_markdown_asset", "save_exported_file"):
            self.assertEqual(tools_by_name[app_only].get("_meta", {}).get("ui", {}).get("visibility"), ["app"])
        for model_tool in ("list_markdown_files", "read_markdown_file", "search_markdown_files", "read_office_document"):
            self.assertNotIn("_meta", tools_by_name[model_tool])
        self.assertIn("includeDocs", tools_by_name["list_markdown_files"]["inputSchema"]["properties"])
        for no_docs_tool in ("list_project_tags", "inspect_project_links", "get_project_graph"):
            self.assertNotIn("includeDocs", tools_by_name[no_docs_tool]["inputSchema"]["properties"])
        self.assertEqual(manifest["contributes"]["views"][0]["title"], "Markdown Viewer")

        listed = replies[3]["result"]["structuredContent"]
        self.assertEqual(listed["project"], self.root.name)
        paths = [item["path"] for item in listed["files"]]
        self.assertEqual(paths, ["README.md", "docs/demo.mdx", "docs/guide.markdown"])
        self.assertFalse(listed["truncated"])
        for item in listed["files"]:
            self.assertIsInstance(item["bytes"], int)
            self.assertIsInstance(item["mtime"], int)

        self.assertEqual(replies[4]["error"]["code"], -32601)
        self.assertEqual(replies[5]["error"]["code"], -32700)

    def test_read_markdown_and_security_rejections(self):
        escape_link = self.root / "escape.md"
        os.symlink(self.outside_file, escape_link)
        (self.root / "binary.md").write_bytes(b"\x00\xff\xfe\xfd")
        big_text = ("中文内容测试ABC\n" * 40000)
        (self.root / "large.md").write_text(big_text, encoding="utf-8")

        calls = [
            ("ok", {"path": "docs/guide.markdown"}),
            ("traversal", {"path": "../secret.md"}),
            ("abs", {"path": "/etc/passwd"}),
            ("nul", {"path": "README.md\x00.txt"}),
            ("symlink", {"path": "escape.md"}),
            ("non_md", {"path": "notes.txt"}),
            ("missing", {"path": "does-not-exist.md"}),
            ("binary", {"path": "binary.md"}),
            ("large", {"path": "large.md"}),
        ]
        msgs = [
            json.dumps({"jsonrpc": "2.0", "id": idx + 1, "method": "tools/call", "params": {"name": "read_markdown_file", "arguments": args}})
            for idx, (_, args) in enumerate(calls)
        ]
        replies = self.run_rpc(msgs)

        by_tag = {calls[i][0]: replies[i]["result"] for i in range(len(calls))}
        self.assertFalse(by_tag["ok"].get("isError", False))
        self.assertEqual(by_tag["ok"]["structuredContent"]["path"], "docs/guide.markdown")
        self.assertIn("## Guide", by_tag["ok"]["structuredContent"]["content"])
        self.assertFalse(by_tag["ok"]["structuredContent"]["truncated"])

        for err_tag in ("traversal", "abs", "nul", "symlink", "non_md", "missing", "binary"):
            self.assertTrue(by_tag[err_tag].get("isError"), f"{err_tag} should have failed")

        self.assertFalse(by_tag["large"].get("isError", False))
        self.assertTrue(by_tag["large"]["structuredContent"]["truncated"])
        self.assertTrue(by_tag["large"]["structuredContent"]["readOnly"])
        self.assertTrue(by_tag["large"]["structuredContent"]["etag"])
        self.assertLessEqual(len(by_tag["large"]["structuredContent"]["content"].encode("utf-8")), 512 * 1024)

    def test_search_backlinks_and_save(self):
        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_markdown_files", "arguments": {"query": "guide"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_backlinks", "arguments": {"path": "docs/demo.mdx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_backlinks", "arguments": {"path": "README.md"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "docs/new-note.md", "content": "# New\n\nSaved!"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "../outside.md", "content": "nope"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "docs/bad.txt", "content": "nope"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "docs/new-note.md", "content": "# Conflict", "expectedEtag": "stale00000000000"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "docs/new-note.md", "content": "# Forced", "expectedEtag": "stale00000000000", "force": True}}}),
        ])
        search_res = replies[0]["result"]["structuredContent"]
        self.assertGreaterEqual(len(search_res["matches"]), 2)
        self.assertIn("column", search_res["matches"][0])
        self.assertEqual(replies[1]["result"]["structuredContent"]["backlinks"][0]["path"], "docs/guide.markdown")
        self.assertEqual(replies[1]["result"]["structuredContent"]["backlinks"][0]["kind"], "markdown")
        self.assertEqual(replies[2]["result"]["structuredContent"]["backlinks"][0]["path"], "docs/guide.markdown")
        self.assertEqual(replies[2]["result"]["structuredContent"]["backlinks"][0]["kind"], "wikilink")

        save_ok = replies[3]["result"]["structuredContent"]
        self.assertTrue(save_ok["saved"])
        self.assertFalse(save_ok["conflict"])
        self.assertTrue(save_ok["etag"])

        self.assertTrue(replies[4]["result"].get("isError"))
        self.assertTrue(replies[5]["result"].get("isError"))

        conflict_res = replies[6]["result"]["structuredContent"]
        self.assertFalse(conflict_res["saved"])
        self.assertTrue(conflict_res["conflict"])
        self.assertEqual(conflict_res["diskEtag"], save_ok["etag"])

        force_res = replies[7]["result"]["structuredContent"]
        self.assertTrue(force_res["saved"])
        self.assertEqual((self.root / "docs" / "new-note.md").read_text(encoding="utf-8"), "# Forced")

    def test_read_markdown_asset_and_sandbox(self):
        (self.root / "docs" / "assets").mkdir()
        svg_path = self.root / "docs" / "assets" / "arch.svg"
        svg_path.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")

        outside_img = pathlib.Path(self.outside.name) / "leak.png"
        outside_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        os.symlink(outside_img, self.root / "docs" / "assets" / "escape.png")

        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_markdown_asset", "arguments": {"docPath": "docs/guide.markdown", "assetHref": "assets/arch.svg"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_markdown_asset", "arguments": {"docPath": "docs/guide.markdown", "assetHref": "assets/escape.png"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_markdown_asset", "arguments": {"docPath": "docs/guide.markdown", "assetHref": "../../etc/passwd"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_markdown_asset", "arguments": {"docPath": "docs/guide.markdown", "assetHref": "https://example.com/a.png"}}}),
        ])
        ok = replies[0]["result"]["structuredContent"]
        self.assertEqual(ok["resolvedPath"], "docs/assets/arch.svg")
        self.assertEqual(ok["mimeType"], "image/svg+xml")
        self.assertEqual(ok["encoding"], "base64")
        self.assertTrue(isinstance(ok.get("data"), str) and len(ok["data"]) > 0)
        ok_text = replies[0]["result"]["content"][0]["text"]
        self.assertNotIn(ok["data"], ok_text)
        self.assertNotIn('"data"', ok_text)

        for idx in (1, 2, 3):
            self.assertTrue(replies[idx]["result"].get("isError"))

    def test_knowledge_base_tags_tasks_toggle_and_links(self):
        (self.root / "kb.md").write_text(
            "---\ntags: [alpha, beta]\n---\n\n# KB\n\n- [ ] First task #gamma\n- [x] Done task\n\n[[missing-note]] [[guide]]\n",
            encoding="utf-8",
        )
        (self.root / "sub").mkdir()
        (self.root / "sub" / "guide.md").write_text("# Duplicate stem\n", encoding="utf-8")

        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_project_tags", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_markdown_files", "arguments": {"query": "task", "tags": ["alpha", "gamma"]}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_project_tasks", "arguments": {"status": "open"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "inspect_project_links", "arguments": {}}}),
        ])
        tags = {t["name"]: t for t in replies[0]["result"]["structuredContent"]["tags"]}
        self.assertIn("alpha", tags)
        self.assertIn("gamma", tags)

        tag_search = replies[1]["result"]["structuredContent"]["matches"]
        self.assertTrue(all(m["path"] == "kb.md" for m in tag_search))

        tasks = replies[2]["result"]["structuredContent"]["tasks"]
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["path"], "kb.md")
        self.assertFalse(t["checked"])

        links = replies[3]["result"]["structuredContent"]
        self.assertTrue(any(b["rawTarget"] == "missing-note" for b in links["brokenLinks"]))
        self.assertTrue(any(a["key"] == "guide" and len(a["candidates"]) == 2 for a in links["ambiguousTargets"]))
        self.assertIn("graph", links)
        self.assertTrue(any(n["id"] == "kb.md" for n in links["graph"]["nodes"]))

        # Toggle task with valid and stale ETags
        toggle_replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "toggle_markdown_task", "arguments": {"path": "kb.md", "line": t["line"], "checked": True, "expectedEtag": "stale00000000000"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "toggle_markdown_task", "arguments": {"path": "kb.md", "line": t["line"], "checked": True, "expectedEtag": t["etag"]}}}),
        ])
        self.assertTrue(toggle_replies[0]["result"]["structuredContent"]["conflict"])
        self.assertTrue(toggle_replies[1]["result"]["structuredContent"]["saved"])
        self.assertIn("- [x] First task #gamma", (self.root / "kb.md").read_text(encoding="utf-8"))

    def test_task_metadata_update_and_project_graph(self):
        (self.root / "hub.md").write_text(
            "---\ntags: [core]\n---\n\n# Hub\n\n"
            "- [ ] Ship graph view P1 📅 2026-12-01 @alice group:release color:red\n"
            "- [ ] Plain task\n\n"
            "Links: [[guide]] [[ghost-doc]]\n",
            encoding="utf-8",
        )
        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_project_tasks", "arguments": {"status": "open"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_project_graph", "arguments": {}}}),
        ])
        tasks = replies[0]["result"]["structuredContent"]["tasks"]
        by_text = {t["cleanText"]: t for t in tasks}
        self.assertIn("Ship graph view", by_text)
        ship = by_text["Ship graph view"]
        self.assertEqual(ship["priority"], "high")
        self.assertEqual(ship["due"], "2026-12-01")
        self.assertEqual(ship["assignee"], "alice")
        self.assertEqual(ship["group"], "release")
        self.assertEqual(ship["color"], "red")

        plain = by_text["Plain task"]
        self.assertEqual(plain["priority"], "")
        self.assertEqual(plain["assignee"], "")

        # Update plain task metadata (stale ETag conflict + valid ETag update)
        upd_replies = self.run_rpc([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "update_markdown_task_meta",
                    "arguments": {
                        "path": "hub.md",
                        "line": plain["line"],
                        "expectedEtag": "stale00000000000",
                        "priority": "medium",
                    },
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "update_markdown_task_meta",
                    "arguments": {
                        "path": "hub.md",
                        "line": plain["line"],
                        "expectedEtag": plain["etag"],
                        "priority": "medium",
                        "due": "2026-12-15",
                        "assignee": "bob",
                        "group": "qa",
                        "color": "green",
                    },
                },
            }),
        ])
        self.assertTrue(upd_replies[0]["result"]["structuredContent"]["conflict"])
        upd_ok = upd_replies[1]["result"]["structuredContent"]
        self.assertTrue(upd_ok["saved"])
        self.assertEqual(upd_ok["priority"], "medium")
        self.assertEqual(upd_ok["due"], "2026-12-15")
        self.assertEqual(upd_ok["assignee"], "bob")
        self.assertEqual(upd_ok["group"], "qa")
        self.assertEqual(upd_ok["color"], "green")
        updated_src = (self.root / "hub.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] Plain task P2 📅 2026-12-15 @bob group:qa color:green", updated_src)

        # Verify knowledge graph payload
        graph = replies[1]["result"]["structuredContent"]
        node_ids = {n["id"] for n in graph["nodes"]}
        self.assertIn("hub.md", node_ids)
        self.assertIn("docs/guide.markdown", node_ids)
        self.assertIn("ghost::ghost-doc", node_ids)
        hub_node = next(n for n in graph["nodes"] if n["id"] == "hub.md")
        self.assertEqual(hub_node["tasksTotal"], 2)
        self.assertEqual(hub_node["tasksOpen"], 2)
        ghost = next(n for n in graph["nodes"] if n["id"] == "ghost::ghost-doc")
        self.assertTrue(ghost["isGhost"])
        edge_pairs = {(e["source"], e["target"]) for e in graph["edges"]}
        self.assertIn(("hub.md", "docs/guide.markdown"), edge_pairs)
        self.assertIn(("hub.md", "ghost::ghost-doc"), edge_pairs)

    def test_advanced_fulltext_search_operators_regex_context_and_centering(self):
        long_prefix = "filler " * 32  # > 220 chars
        (self.root / "docs" / "engine.md").write_text(
            "---\ntags: [search, core]\n---\n\n"
            "# Search Engine Architecture\n\n"
            "## Query Pipeline\n"
            "Before line context.\n"
            f"{long_prefix}NeedleToken appears twice: NeedleToken!\n"
            "After line context.\n",
            encoding="utf-8",
        )
        (self.root / "docs" / "noise.md").write_text(
            "# Noise Draft\n\nNeedleTokenSubword and draft note.\n",
            encoding="utf-8",
        )

        replies = self.run_rpc([
            # 1. Centered snippet + multi-range + context + wholeWord + caseSensitive
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search_markdown_files",
                    "arguments": {
                        "query": "NeedleToken",
                        "caseSensitive": True,
                        "wholeWord": True,
                        "includeContext": True,
                    },
                },
            }),
            # 2. Inline operators: path:docs/ tag:search -draft heading:Pipeline "appears twice"
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "search_markdown_files",
                    "arguments": {
                        "query": 'path:docs/ tag:search -draft heading:Pipeline "appears twice"',
                    },
                },
            }),
            # 3. Regex search + invalid regex error handling
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "search_markdown_files",
                    "arguments": {
                        "query": r"Needle[A-Z]\w+",
                        "regex": True,
                        "pathPrefix": "docs/",
                    },
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "search_markdown_files",
                    "arguments": {
                        "query": "[unclosed",
                        "regex": True,
                    },
                },
            }),
        ])

        r1 = replies[0]["result"]["structuredContent"]
        self.assertEqual(r1["totalFilesMatched"], 1)
        self.assertEqual(r1["files"][0]["path"], "docs/engine.md")
        hit = r1["files"][0]["hits"][0]
        self.assertIn("NeedleToken", hit["snippet"])
        self.assertTrue(hit["snippet"].startswith("…"))
        self.assertEqual(len(hit["matchRanges"]), 2)
        self.assertEqual(hit["heading"], "Query Pipeline")
        self.assertEqual(hit["contextBefore"], "Before line context.")
        self.assertEqual(hit["contextAfter"], "After line context.")

        r2 = replies[1]["result"]["structuredContent"]
        self.assertEqual(r2["totalFilesMatched"], 1)
        self.assertEqual(r2["files"][0]["path"], "docs/engine.md")

        r3 = replies[2]["result"]["structuredContent"]
        self.assertEqual(r3["totalFilesMatched"], 2)

        self.assertTrue(replies[3]["result"].get("isError"))

    def test_multi_workspace_scope_and_task_workflow_statuses(self):
        with tempfile.TemporaryDirectory() as parent_tmp:
            parent = pathlib.Path(parent_tmp).resolve()
            ws_a = parent / "alpha-ws"
            ws_b = parent / "beta ws"
            ws_a.mkdir()
            ws_b.mkdir()
            (ws_a / "a.md").write_text(
                "# Alpha\n\n- [ ] Task in alpha P1 status:doing @alice\n\nLink to [[b]].\n",
                encoding="utf-8",
            )
            (ws_b / "b.md").write_text(
                "# Beta\n\n- [ ] Task in beta P2 status:review @bob\n",
                encoding="utf-8",
            )

            unshared = parent / "unlisted-ws"
            unshared.mkdir()
            unshared_note = unshared / "x.md"
            unshared_note.write_text("# Private fixture\n", encoding="utf-8")

            mountinfo = parent / "mountinfo"
            records = []
            for mount_id, workspace in enumerate((ws_a, ws_b), start=1):
                escaped = str(workspace).replace("\\", "\\134").replace(" ", "\\040")
                records.append(f"{mount_id} 0 0:{mount_id} / {escaped} rw - fuse.sshfs :/project rw\n")
            mountinfo.write_text("".join(records), encoding="utf-8")
            entrypoint = (
                "import pathlib, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import server\n"
                "server.MOUNTINFO_PATH = pathlib.Path(sys.argv[2])\n"
                "raise SystemExit(server.main(sys.argv[3:]))\n"
            )

            def run_scoped(msgs: list[str]) -> list[dict]:
                proc = subprocess.run(
                    [sys.executable, "-c", entrypoint, str(PLUGIN_DIR), str(mountinfo), str(ws_a)],
                    input="\n".join(msgs) + "\n",
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]

            replies = run_scoped([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_markdown_files", "arguments": {"scope": "all"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_markdown_file", "arguments": {"path": "beta ws/b.md", "scope": "all"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_project_tasks", "arguments": {"status": "open", "scope": "all"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_project_graph", "arguments": {"scope": "all"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read_markdown_file", "arguments": {"path": "unlisted-ws/x.md", "scope": "all"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "unlisted-ws/x.md", "content": "# Changed\n", "scope": "all"}}}),
            ])

            listed = replies[0]["result"]["structuredContent"]
            self.assertEqual(listed["scope"], "all")
            self.assertEqual(set(listed["workspaces"]), {"alpha-ws", "beta ws"})
            self.assertEqual([f["path"] for f in listed["files"]], ["alpha-ws/a.md", "beta ws/b.md"])

            beta_doc = replies[1]["result"]["structuredContent"]
            self.assertEqual(beta_doc["path"], "beta ws/b.md")
            self.assertIn("# Beta", beta_doc["content"])

            tasks = replies[2]["result"]["structuredContent"]["tasks"]
            self.assertEqual(len(tasks), 2)
            by_path = {t["path"]: t for t in tasks}
            self.assertEqual(by_path["alpha-ws/a.md"]["status"], "doing")
            self.assertEqual(by_path["beta ws/b.md"]["status"], "review")

            graph = replies[3]["result"]["structuredContent"]
            node_ids = {n["id"] for n in graph["nodes"]}
            self.assertEqual(node_ids, {"alpha-ws/a.md", "beta ws/b.md"})

            # A sibling containing Markdown still needs a project mount.
            self.assertTrue(replies[4]["result"].get("isError"))
            self.assertTrue(replies[5]["result"].get("isError"))
            self.assertEqual(unshared_note.read_text(encoding="utf-8"), "# Private fixture\n")

            # Move beta task from review -> done via update_markdown_task_meta with scope="all"
            beta_task = by_path["beta ws/b.md"]
            upd = run_scoped([
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "update_markdown_task_meta",
                        "arguments": {
                            "path": beta_task["path"],
                            "line": beta_task["line"],
                            "expectedEtag": beta_task["etag"],
                            "status": "done",
                            "priority": "high",
                            "assignee": "bob",
                            "scope": "all",
                        },
                    },
                }),
            ])[0]["result"]["structuredContent"]
            self.assertTrue(upd["saved"])
            self.assertTrue(upd["checked"])
            self.assertEqual(upd["status"], "done")
            self.assertIn("- [x] Task in beta P1 @bob", (ws_b / "b.md").read_text(encoding="utf-8"))

    def test_no_reserved_words_in_manifest_or_server(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        shown = [
            manifest["name"],
            manifest.get("displayName", ""),
            manifest["description"],
            *[v["title"] for v in manifest.get("contributes", {}).get("views", [])],
        ]
        for text in shown:
            self.assertIsNone(contains_reserved(text), f"Reserved word in manifest text: {text}")

        sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import server as md_server
            for tool in md_server.TOOLS:
                blob = json.dumps(tool, ensure_ascii=False)
                self.assertIsNone(contains_reserved(blob), f"Reserved word in tool: {tool['name']}")
        finally:
            sys.path.pop(0)

        server_source = SERVER_PATH.read_text(encoding="utf-8")
        self.assertIsNone(contains_reserved(server_source), "Reserved word found in server.py")

        i18n_path = PLUGIN_DIR / "i18n.json"
        self.assertTrue(i18n_path.is_file(), "i18n.json is required for marketplace publishing")
        i18n_data = json.loads(i18n_path.read_text(encoding="utf-8"))
        required_locales = (
            "zh-CN", "zh-TW", "ru", "ar", "fa", "ko", "es", "my",
            "be", "ps", "prs", "am", "so", "ti", "fr",
        )
        for code in required_locales:
            self.assertIn(code, i18n_data, f"Missing required locale {code} in i18n.json")
            entry = i18n_data[code]
            self.assertTrue(0 < len(entry.get("displayName", "")) <= 80)
            self.assertTrue(0 < len(entry.get("description", "")) <= 600)
            self.assertIsNone(contains_reserved(json.dumps(entry, ensure_ascii=False)), f"Reserved word in i18n[{code}]")

    def test_v18_lifecycle_assets_batch_replace_and_subtasks(self):
        import base64
        res_create = self.run_rpc([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {
                        "path": "notes/sub/plan.md",
                        "content": "# Plan\n\n- [ ] Parent task P1 📅 2026-11-22 @dp status:todo\n  - [x] Child done\n  - [ ] Child open\n\nSee [[notes/sub/plan]].\n",
                        "createDirs": True,
                    },
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_project_tasks", "arguments": {"pathPrefix": "notes/sub/"}},
            }),
        ])
        self.assertTrue(res_create[0]["result"]["structuredContent"]["saved"])
        tasks = res_create[1]["result"]["structuredContent"]["tasks"]
        parent = [t for t in tasks if t["cleanText"] == "Parent task"][0]
        self.assertEqual(parent["subtasksTotal"], 2)
        self.assertEqual(parent["subtasksDone"], 1)

        res_rename_task = self.run_rpc([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "update_markdown_task_meta",
                    "arguments": {
                        "path": "notes/sub/plan.md",
                        "line": parent["line"],
                        "expectedEtag": parent["etag"],
                        "cleanText": "Renamed parent task",
                    },
                },
            }),
        ])
        self.assertEqual(res_rename_task[0]["result"]["structuredContent"]["cleanText"], "Renamed parent task")

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").decode("ascii")
        res_asset = self.run_rpc([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_asset",
                    "arguments": {"docPath": "notes/sub/plan.md", "filename": "shot.png", "data": png_b64},
                },
            }),
        ])
        asset_out = res_asset[0]["result"]["structuredContent"]
        self.assertTrue(asset_out["assetHref"].startswith("assets/"))
        self.assertTrue((self.root / asset_out["resolvedPath"]).is_file())

        (self.root / "ref.md").write_text("Link to [[plan]] here.\n", encoding="utf-8")
        res_move_replace = self.run_rpc([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "rename_markdown_file",
                    "arguments": {"oldPath": "notes/sub/plan.md", "newPath": "notes/sub/roadmap.md", "updateLinks": True},
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "replace_in_markdown_files",
                    "arguments": {"query": "Renamed parent", "replacement": "Updated parent", "paths": ["notes/sub/roadmap.md"]},
                },
            }),
        ])
        move_out = res_move_replace[0]["result"]["structuredContent"]
        self.assertEqual(move_out["newPath"], "notes/sub/roadmap.md")
        self.assertIn("ref.md", move_out["updatedFiles"])
        self.assertIn("[[roadmap]]", (self.root / "ref.md").read_text(encoding="utf-8"))
        self.assertEqual(res_move_replace[1]["result"]["structuredContent"]["totalReplacements"], 1)

    def test_office_and_pdf_document_reading_and_sandbox(self):
        import zipfile
        import zlib

        # 1. CSV
        (self.root / "docs" / "metrics.csv").write_text("Name,Score\nAlice,95\nBob,88\n", encoding="utf-8")

        # 2. XLSX (ZIP + sharedStrings + workbook + sheet1)
        xlsx_path = self.root / "docs" / "budget.xlsx"
        with zipfile.ZipFile(xlsx_path, "w") as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Q4预算" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
            )
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<si><t>项目</t></si><si><t>金额</t></si><si><t>研发</t></si></sst>',
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>1200</v></c></row>'
                '</sheetData></worksheet>',
            )

        # 3. DOCX
        docx_path = self.root / "docs" / "spec.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body>'
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>架构设计</w:t></w:r></w:p>'
                '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>核心结论</w:t></w:r></w:p>'
                '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>模块</w:t></w:r></w:p></w:tc>'
                '<w:tc><w:p><w:r><w:t>状态</w:t></w:r></w:p></w:tc></w:tr>'
                '<w:tr><w:tc><w:p><w:r><w:t>解析器</w:t></w:r></w:p></w:tc>'
                '<w:tc><w:p><w:r><w:t>完成</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
                '</w:body></w:document>',
            )

        # 4. PPTX
        pptx_path = self.root / "docs" / "deck.pptx"
        with zipfile.ZipFile(pptx_path, "w") as zf:
            zf.writestr(
                "ppt/presentation.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>',
            )
            zf.writestr(
                "ppt/_rels/presentation.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="slides/slide1.xml"/></Relationships>',
            )
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:sp><p:nvSpPr><p:cNvPr id="1" name="Title 1"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
                '<p:txBody><a:p><a:r><a:t>季度汇报</a:t></a:r></a:p></p:txBody></p:sp>'
                '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Content 2"/><p:cNvSpPr/><p:nvPr><p:ph idx="1"/></p:nvPr></p:nvSpPr>'
                '<p:txBody><a:p><a:r><a:t>离线支持 Excel/Word/PPT/PDF</a:t></a:r></a:p></p:txBody></p:sp>'
                '</p:spTree></p:cSld></p:sld>',
            )

        # 5. PDF with /Title, /Type /Page, and FlateDecode stream
        compressed = zlib.compress(b"BT /F1 12 Tf 72 720 Td (Hello Offline PDF) Tj ET")
        pdf_bytes = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
            b"4 0 obj << /Length " + str(len(compressed)).encode("ascii") + b" /Filter /FlateDecode >>\nstream\n"
            + compressed
            + b"\nendstream\nendobj\n"
            b"5 0 obj << /Title (Offline PDF Title) >> endobj\n"
            b"%%EOF\n"
        )
        (self.root / "docs" / "manual.pdf").write_bytes(pdf_bytes)

        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_markdown_files", "arguments": {"includeDocs": False}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_markdown_files", "arguments": {"includeDocs": True}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/metrics.csv"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/budget.xlsx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/spec.docx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/deck.pptx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/manual.pdf"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "../secret.pdf"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "README.md"}}}),
        ])

        md_only_paths = [f["path"] for f in replies[0]["result"]["structuredContent"]["files"]]
        self.assertNotIn("docs/budget.xlsx", md_only_paths)
        all_items = replies[1]["result"]["structuredContent"]["files"]
        types_by_path = {f["path"]: f["docType"] for f in all_items}
        self.assertEqual(types_by_path["docs/metrics.csv"], "excel")
        self.assertEqual(types_by_path["docs/budget.xlsx"], "excel")
        self.assertEqual(types_by_path["docs/spec.docx"], "word")
        self.assertEqual(types_by_path["docs/deck.pptx"], "ppt")
        self.assertEqual(types_by_path["docs/manual.pdf"], "pdf")
        self.assertEqual(types_by_path["README.md"], "markdown")

        csv_out = replies[2]["result"]["structuredContent"]
        self.assertEqual(csv_out["docType"], "excel")
        self.assertIn("Alice", csv_out["markdown"])

        xlsx_out = replies[3]["result"]["structuredContent"]
        self.assertEqual(xlsx_out["sheets"][0]["name"], "Q4预算")
        self.assertEqual(xlsx_out["sheets"][0]["rows"][1], ["研发", "1200"])

        docx_out = replies[4]["result"]["structuredContent"]
        self.assertEqual(docx_out["docType"], "word")
        self.assertEqual(docx_out["blocks"][0]["kind"], "heading")
        self.assertIn("架构设计", docx_out["markdown"])
        self.assertIn("| 模块 | 状态 |", docx_out["markdown"])

        pptx_out = replies[5]["result"]["structuredContent"]
        self.assertEqual(pptx_out["docType"], "ppt")
        self.assertEqual(pptx_out["slides"][0]["title"], "季度汇报")
        self.assertIn("离线支持 Excel/Word/PPT/PDF", pptx_out["markdown"])

        pdf_out = replies[6]["result"]["structuredContent"]
        self.assertEqual(pdf_out["docType"], "pdf")
        self.assertEqual(pdf_out["title"], "Offline PDF Title")
        self.assertEqual(pdf_out["pageCount"], 1)
        self.assertIn("Hello Offline PDF", pdf_out["extractedText"])
        self.assertNotIn("data", pdf_out)
        self.assertNotIn("encoding", pdf_out)
        pdf_text = replies[6]["result"]["content"][0]["text"]
        self.assertIn("Hello Offline PDF", pdf_text)
        self.assertNotIn('"data"', pdf_text)

        self.assertTrue(replies[7]["result"]["isError"])
        self.assertTrue(replies[8]["result"]["isError"])

    def test_pr10_security_and_robustness_fixes(self):
        import base64
        import errno
        import zipfile
        from unittest import mock

        sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import office_reader
            import server as md_server
        finally:
            sys.path.pop(0)

        # 1. _safe_read_zip_bytes streams at most limit + 1 bytes and rejects oversized entries
        spoof_zip = self.root / "docs" / "spoof.zip"
        with zipfile.ZipFile(spoof_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.xml", "<root>" + ("A" * 2048) + "</root>")
        with zipfile.ZipFile(spoof_zip, "r") as zf:
            orig_open = zf.open
            read_sizes = []

            def _tracked_open(member, mode="r"):
                stream = orig_open(member, mode)
                orig_read = stream.read
                def _tracked_read(n=-1):
                    read_sizes.append(n)
                    return orig_read(n)
                stream.read = _tracked_read
                return stream

            with mock.patch.object(zf, "open", side_effect=_tracked_open):
                with self.assertRaises(ValueError):
                    office_reader._safe_read_zip_bytes(zf, "big.xml", limit=128)
            self.assertEqual(read_sizes, [129])

        # Spoofed ZipInfo.file_size in a corrupted zip also surfaces as ValueError via read_office_file
        spoof_docx = self.root / "docs" / "spoof.docx"
        with zipfile.ZipFile(spoof_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", "<w:document/>" + (" " * 1024))
        raw_zip = bytearray(spoof_docx.read_bytes())
        # Corrupt the uncompressed size field in local+central header by flipping a byte in central dir/data
        raw_zip[-12] ^= 0xFF
        spoof_docx.write_bytes(bytes(raw_zip))
        with self.assertRaises(ValueError):
            office_reader.read_office_file(str(spoof_docx))

        # 2. _parse_xml rejects DOCTYPE and ENTITY anywhere (past 4096 bytes & UTF-16)
        padded_doctype = b"<?xml version='1.0'?>" + (b" " * 5000) + b"<!DOCTYPE foo><root/>"
        with self.assertRaises(ValueError):
            office_reader._parse_xml(padded_doctype)
        utf16_entity = "<?xml version='1.0' encoding='utf-16'?><!ENTITY xxe '1'><root/>".encode("utf-16")
        with self.assertRaises(ValueError):
            office_reader._parse_xml(utf16_entity)

        # 3. DOCX embedded base64 images stay in structuredContent, NOT content[0].text
        tiny_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        img_b64 = base64.b64encode(tiny_png).decode("ascii")
        img_docx = self.root / "docs" / "with-img.docx"
        with zipfile.ZipFile(img_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "[Content_Types].xml",
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Default Extension="png" ContentType="image/png"/></Types>',
            )
            zf.writestr(
                "word/_rels/document.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rIdImg1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/logo.png"/>'
                "</Relationships>",
            )
            zf.writestr("word/media/logo.png", tiny_png)
            zf.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<w:body><w:p><w:r><w:t>Doc With Image</w:t></w:r></w:p>"
                '<w:p><w:r><w:drawing><a:blip r:embed="rIdImg1"/></w:drawing></w:r></w:p>'
                "</w:body></w:document>",
            )
        (self.root / "docs" / "corrupt.docx").write_bytes(b"not-a-zip")

        # 4. Corrupt Office archive, invalid regex replacement \9, query > 240, and bool-as-int do NOT crash loop
        readme_etag = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 100, "method": "tools/call", "params": {"name": "read_markdown_file", "arguments": {"path": "README.md"}}}),
        ])[0]["result"]["structuredContent"]["etag"]

        replies = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/with-img.docx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "docs/corrupt.docx"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "Markdown", "replacement": "\\9", "regex": True}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "x" * 241, "replacement": "y"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_markdown_files", "arguments": {"query": "Markdown", "limit": True}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_project_tasks", "arguments": {"limit": True}}}),
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "toggle_markdown_task", "arguments": {"path": "README.md", "line": True, "checked": True, "expectedEtag": readme_etag}}}),
            json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "update_markdown_task_meta", "arguments": {"path": "README.md", "line": False, "expectedEtag": readme_etag, "status": "done"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}),
        ])
        self.assertEqual(len(replies), 9)
        self.assertIn("Doc With Image", replies[0]["result"]["content"][0]["text"])
        self.assertNotIn(img_b64, replies[0]["result"]["content"][0]["text"])
        self.assertEqual(replies[0]["result"]["structuredContent"]["images"]["rIdImg1"]["data"], img_b64)
        for idx in range(1, 8):
            self.assertTrue(replies[idx]["result"]["isError"], f"Expected isError for reply {idx}")
        self.assertEqual(replies[8]["result"], {})

        # 5. save_markdown_asset checks symlink/containment BEFORE makedirs and enforces 512 KiB cap
        outside_assets = pathlib.Path(self.outside.name) / "evil_assets_target"
        sub_dir = self.root / "notes_sym"
        sub_dir.mkdir()
        (sub_dir / "note.md").write_text("# Note\n", encoding="utf-8")
        os.symlink(outside_assets, sub_dir / "assets")
        sym_res = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_asset",
                    "arguments": {"docPath": "notes_sym/note.md", "filename": "x.png", "data": img_b64},
                },
            },
            str(self.root),
        )
        self.assertTrue(sym_res["isError"])
        self.assertFalse(outside_assets.exists())

        big_b64 = base64.b64encode(b"A" * (512 * 1024 + 1)).decode("ascii")
        cap_res = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_asset",
                    "arguments": {"docPath": "notes_sym/note.md", "filename": "big.png", "data": big_b64},
                },
            },
            str(self.root),
        )
        self.assertTrue(cap_res["isError"])

        # 5b. read_markdown_asset retains 4 MiB limit (allows >512 KiB, rejects >4 MiB)
        (sub_dir / "assets_read").mkdir()
        os.unlink(sub_dir / "assets")
        (sub_dir / "assets").mkdir()
        med_png = b"\x89PNG\r\n\x1a\n" + (b"X" * (600 * 1024))
        (sub_dir / "assets" / "med.png").write_bytes(med_png)
        read_med = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 110,
                "method": "tools/call",
                "params": {
                    "name": "read_markdown_asset",
                    "arguments": {"docPath": "notes_sym/note.md", "assetHref": "assets/med.png"},
                },
            },
            str(self.root),
        )
        self.assertFalse(read_med.get("isError", False))
        self.assertEqual(read_med["structuredContent"]["bytes"], len(med_png))

        huge_png = b"\x89PNG\r\n\x1a\n" + (b"Y" * (4 * 1024 * 1024))
        (sub_dir / "assets" / "huge.png").write_bytes(huge_png)
        read_huge = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 111,
                "method": "tools/call",
                "params": {
                    "name": "read_markdown_asset",
                    "arguments": {"docPath": "notes_sym/note.md", "assetHref": "assets/huge.png"},
                },
            },
            str(self.root),
        )
        self.assertTrue(read_huge["isError"])

        # 6. save_exported_file saves .html/.svg and rejects bad extensions & >512 KiB
        exp_ok = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "save_exported_file",
                    "arguments": {"path": "exports/graph.svg", "content": "<svg/>"},
                },
            },
            str(self.root),
        )
        self.assertTrue(exp_ok["structuredContent"]["saved"])
        self.assertEqual((self.root / "exports" / "graph.svg").read_text(encoding="utf-8"), "<svg/>")
        exp_bad = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "save_exported_file",
                    "arguments": {"path": "exports/run.sh", "content": "echo hi"},
                },
            },
            str(self.root),
        )
        self.assertTrue(exp_bad["isError"])

        # 7. rename_markdown_file under scope="all": intra-workspace avoids <ws>/ prefix, cross-workspace handles EXDEV
        with tempfile.TemporaryDirectory() as ws_parent:
            ws_a = pathlib.Path(ws_parent) / "alpha"
            ws_b = pathlib.Path(ws_parent) / "beta"
            (ws_a / "docs").mkdir(parents=True)
            ws_b.mkdir(parents=True)
            (ws_a / "docs" / "plan.md").write_text("# Plan\n", encoding="utf-8")
            (ws_a / "index.md").write_text("See [[docs/plan]] and [[plan]].\n", encoding="utf-8")

            with mock.patch.object(md_server, "discover_workspaces", return_value={"alpha": str(ws_a.resolve()), "beta": str(ws_b.resolve())}):
                same_ws = md_server.rename_markdown_file(
                    str(ws_a), "alpha/docs/plan.md", "alpha/docs/roadmap.md", update_links=True, scope="all"
                )
                self.assertEqual(same_ws["newPath"], "alpha/docs/roadmap.md")
                index_after = (ws_a / "index.md").read_text(encoding="utf-8")
                self.assertEqual(index_after, "See [[docs/roadmap]] and [[roadmap]].\n")
                self.assertNotIn("alpha/", index_after)

                orig_replace = md_server.os.replace
                def _fake_replace(src, dst):
                    if str(src).startswith(str(ws_a.resolve())) and str(dst).startswith(str(ws_b.resolve())):
                        raise OSError(errno.EXDEV, "Cross-device link")
                    return orig_replace(src, dst)

                with mock.patch.object(md_server.os, "replace", side_effect=_fake_replace):
                    cross_ws = md_server.rename_markdown_file(
                        str(ws_a), "alpha/docs/roadmap.md", "beta/notes/roadmap.md", update_links=True, scope="all"
                    )
                self.assertEqual(cross_ws["newPath"], "beta/notes/roadmap.md")
                self.assertTrue((ws_b / "notes" / "roadmap.md").is_file())
                self.assertFalse((ws_a / "docs" / "roadmap.md").exists())
                self.assertEqual((ws_a / "index.md").read_text(encoding="utf-8"), "See [[beta/notes/roadmap]] and [[beta/notes/roadmap]].\n")

    def test_scoped_batch_replace_regression(self):
        """PR #10 [P1] regression: batch replace shares search path/tag scope and handles empty matches."""
        with tempfile.TemporaryDirectory() as scoped_dir:
            scoped_root = pathlib.Path(scoped_dir)
            (scoped_root / "docs").mkdir()
            (scoped_root / "notes").mkdir()
            (scoped_root / "docs" / "example.md").write_text(
                "# Doc Example\n\n#alpha\n\nreplace_me in docs.\n",
                encoding="utf-8",
            )
            (scoped_root / "notes" / "example.md").write_text(
                "# Notes Example\n\n#beta\n\nreplace_me in notes.\n",
                encoding="utf-8",
            )

            import sys as _sys
            _sys.path.insert(0, str(PLUGIN_DIR))
            try:
                import server as md_server
            finally:
                _sys.path.pop(0)

            # 1. Directory prefix filter limits replace to docs/ only (notes/example.md stays intact)
            res_docs = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 201,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "replace_me", "replacement": "done_docs", "pathPrefix": "docs/"},
                    },
                },
                str(scoped_root),
            )
            self.assertFalse(res_docs.get("isError", False))
            self.assertEqual([f["path"] for f in res_docs["structuredContent"]["replacedFiles"]], ["docs/example.md"])
            self.assertIn("done_docs", (scoped_root / "docs" / "example.md").read_text(encoding="utf-8"))
            self.assertIn("replace_me", (scoped_root / "notes" / "example.md").read_text(encoding="utf-8"))

            # 2. Empty filtered prefix must NOT fall back to replacing all project files
            res_empty_dir = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 202,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "replace_me", "replacement": "SHOULD_NOT_HAPPEN", "pathPrefix": "empty_dir/"},
                    },
                },
                str(scoped_root),
            )
            self.assertFalse(res_empty_dir.get("isError", False))
            self.assertEqual(res_empty_dir["structuredContent"]["totalReplacements"], 0)
            self.assertIn("replace_me", (scoped_root / "notes" / "example.md").read_text(encoding="utf-8"))

            # 3. Explicit empty paths=[] must NOT fall back to all files
            res_empty_paths = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 203,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "replace_me", "replacement": "SHOULD_NOT_HAPPEN", "paths": []},
                    },
                },
                str(scoped_root),
            )
            self.assertEqual(res_empty_paths["structuredContent"]["totalReplacements"], 0)
            self.assertIn("replace_me", (scoped_root / "notes" / "example.md").read_text(encoding="utf-8"))

            # 4. Tag filter limits replacement (and nonexistent tag yields 0 without fallback)
            res_no_tag = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 204,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "replace_me", "replacement": "SHOULD_NOT_HAPPEN", "tags": ["missing_tag"]},
                    },
                },
                str(scoped_root),
            )
            self.assertEqual(res_no_tag["structuredContent"]["totalReplacements"], 0)

            res_beta = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 205,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "done_docs", "replacement": "both_ok", "tags": ["alpha"]},
                    },
                },
                str(scoped_root),
            )
            self.assertEqual([f["path"] for f in res_beta["structuredContent"]["replacedFiles"]], ["docs/example.md"])

            # 5. Combining explicit paths + pathPrefix narrows down properly
            res_combo = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 206,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {
                            "query": "both_ok",
                            "replacement": "combo_ok",
                            "paths": ["docs/example.md", "notes/example.md"],
                            "pathPrefix": "docs/",
                        },
                    },
                },
                str(scoped_root),
            )
            self.assertEqual([f["path"] for f in res_combo["structuredContent"]["replacedFiles"]], ["docs/example.md"])
            self.assertIn("replace_me", (scoped_root / "notes" / "example.md").read_text(encoding="utf-8"))

    def test_symlink_to_non_markdown_rejected_for_save_and_replace(self):
        """Symlinks with .md names pointing to non-Markdown files must never be read, saved, or batch-replaced."""
        with tempfile.TemporaryDirectory() as sym_dir:
            sym_root = pathlib.Path(sym_dir)
            (sym_root / "docs").mkdir()
            normal_md = sym_root / "docs" / "normal.md"
            normal_md.write_text("# Normal\n\nsecret_token stays replaceable.\n", encoding="utf-8")
            config_json = sym_root / "config.json"
            original_cfg = '{"token": "secret_token", "env": "prod"}\n'
            config_json.write_text(original_cfg, encoding="utf-8")

            alias_md = sym_root / "docs" / "alias.md"
            os.symlink(os.path.join("..", "config.json"), alias_md)

            import sys as _sys
            _sys.path.insert(0, str(PLUGIN_DIR))
            try:
                import server as md_server
            finally:
                _sys.path.pop(0)

            # 1. list & search exclude docs/alias.md
            listed = md_server.handle_request(
                {"jsonrpc": "2.0", "id": 301, "method": "tools/call", "params": {"name": "list_markdown_files", "arguments": {"includeDocs": True}}},
                str(sym_root),
            )
            listed_paths = [f["path"] for f in listed["structuredContent"]["files"]]
            self.assertIn("docs/normal.md", listed_paths)
            self.assertNotIn("docs/alias.md", listed_paths)

            searched = md_server.handle_request(
                {"jsonrpc": "2.0", "id": 302, "method": "tools/call", "params": {"name": "search_markdown_files", "arguments": {"query": "secret_token"}}},
                str(sym_root),
            )
            self.assertEqual([f["path"] for f in searched["structuredContent"]["files"]], ["docs/normal.md"])

            # 2. Single-file read & save on docs/alias.md are rejected with error; config.json untouched
            read_alias = md_server.handle_request(
                {"jsonrpc": "2.0", "id": 303, "method": "tools/call", "params": {"name": "read_markdown_file", "arguments": {"path": "docs/alias.md"}}},
                str(sym_root),
            )
            self.assertTrue(read_alias.get("isError"))

            save_alias = md_server.handle_request(
                {"jsonrpc": "2.0", "id": 304, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "docs/alias.md", "content": "# overwritten"}}},
                str(sym_root),
            )
            self.assertTrue(save_alias.get("isError"))
            self.assertEqual(config_json.read_text(encoding="utf-8"), original_cfg)

            # 3. Unscoped, pathPrefix-scoped, and explicit paths=[] batch replace only modify docs/normal.md
            repl_unscoped = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 305,
                    "method": "tools/call",
                    "params": {"name": "replace_in_markdown_files", "arguments": {"query": "secret_token", "replacement": "redacted_1"}},
                },
                str(sym_root),
            )
            self.assertEqual([f["path"] for f in repl_unscoped["structuredContent"]["replacedFiles"]], ["docs/normal.md"])
            self.assertEqual(config_json.read_text(encoding="utf-8"), original_cfg)

            repl_scoped = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 306,
                    "method": "tools/call",
                    "params": {"name": "replace_in_markdown_files", "arguments": {"query": "redacted_1", "replacement": "redacted_2", "pathPrefix": "docs/"}},
                },
                str(sym_root),
            )
            self.assertEqual([f["path"] for f in repl_scoped["structuredContent"]["replacedFiles"]], ["docs/normal.md"])
            self.assertEqual(config_json.read_text(encoding="utf-8"), original_cfg)

            repl_explicit = md_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 307,
                    "method": "tools/call",
                    "params": {
                        "name": "replace_in_markdown_files",
                        "arguments": {"query": "redacted_2", "replacement": "redacted_3", "paths": ["docs/normal.md", "docs/alias.md"]},
                    },
                },
                str(sym_root),
            )
            self.assertEqual([f["path"] for f in repl_explicit["structuredContent"]["replacedFiles"]], ["docs/normal.md"])
            self.assertIn("redacted_3", normal_md.read_text(encoding="utf-8"))
            self.assertEqual(config_json.read_text(encoding="utf-8"), original_cfg)

    def test_sibling_audit_backend_and_office_regressions(self):
        """Regression tests for sibling bugs across server.py, index_engine.py, and office_reader.py."""
        import base64 as _b64
        import sys as _sys
        import time as _time
        import unittest.mock as _mock
        import zipfile as _zipfile

        _sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import server as md_server
            import office_reader as md_office
        finally:
            _sys.path.pop(0)

        # 1. update_markdown_task_meta preserves omitted metadata on partial update & rejects bad cleanText
        tasks_md = self.root / "tasks.md"
        tasks_md.write_text(
            "- [ ] Ship release P1 📅 2026-12-01 @alice group:core color:red status:doing\n",
            encoding="utf-8",
        )
        t_read = md_server.read_markdown_file(str(self.root), "tasks.md")
        renamed_task = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 401,
                "method": "tools/call",
                "params": {
                    "name": "update_markdown_task_meta",
                    "arguments": {
                        "path": "tasks.md",
                        "line": 1,
                        "expectedEtag": t_read["etag"],
                        "cleanText": "Ship v2 release",
                    },
                },
            },
            str(self.root),
        )
        self.assertFalse(renamed_task.get("isError", False))
        task_line = tasks_md.read_text(encoding="utf-8")
        self.assertIn("Ship v2 release", task_line)
        self.assertIn("P1", task_line)
        self.assertIn("2026-12-01", task_line)
        self.assertIn("@alice", task_line)
        self.assertIn("group:core", task_line)
        self.assertIn("color:red", task_line)
        self.assertIn("status:doing", task_line)

        bad_clean = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 402,
                "method": "tools/call",
                "params": {
                    "name": "update_markdown_task_meta",
                    "arguments": {
                        "path": "tasks.md",
                        "line": 1,
                        "expectedEtag": renamed_task["structuredContent"]["etag"],
                        "cleanText": "ok\n- [ ] injected",
                    },
                },
            },
            str(self.root),
        )
        self.assertTrue(bad_clean.get("isError"))

        # 2. save_exported_file rejects existing and dangling symlinks before realpath
        real_html = self.root / "real.html"
        real_html.write_text("<h1>Original</h1>", encoding="utf-8")
        exports_dir = self.root / "exports"
        exports_dir.mkdir(exist_ok=True)
        (exports_dir / "link.html").symlink_to(real_html)
        (exports_dir / "dangling.html").symlink_to(self.root / "ghost.html")
        exp_link = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 403, "method": "tools/call", "params": {"name": "save_exported_file", "arguments": {"path": "exports/link.html", "content": "<h1>Hacked</h1>"}}},
            str(self.root),
        )
        exp_dangling = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 404, "method": "tools/call", "params": {"name": "save_exported_file", "arguments": {"path": "exports/dangling.html", "content": "<h1>Hacked</h1>"}}},
            str(self.root),
        )
        self.assertTrue(exp_link.get("isError"))
        self.assertTrue(exp_dangling.get("isError"))
        self.assertEqual(real_html.read_text(encoding="utf-8"), "<h1>Original</h1>")
        self.assertFalse((self.root / "ghost.html").exists())

        # 3. save_markdown_file rejects missing content and protects >512 KiB files when force=False
        missing_content = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 405, "method": "tools/call", "params": {"name": "save_markdown_file", "arguments": {"path": "README.md"}}},
            str(self.root),
        )
        self.assertTrue(missing_content.get("isError"))
        self.assertIn("Hello", (self.root / "README.md").read_text(encoding="utf-8"))

        big_md = self.root / "big.md"
        big_md.write_text("A" * (600 * 1024), encoding="utf-8")
        big_read = md_server.read_markdown_file(str(self.root), "big.md")
        self.assertTrue(big_read["readOnly"])
        big_save = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 406,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {"path": "big.md", "content": big_read["content"], "expectedEtag": big_read["etag"], "force": False},
                },
            },
            str(self.root),
        )
        self.assertTrue(big_save.get("isError"))
        self.assertEqual(big_md.stat().st_size, 600 * 1024)

        # 4. replace_in_markdown_files: NUL check, dedup duplicate paths, ReDoS/empty-regex rejection, wholeWord C++
        cpp_md = self.root / "cpp.md"
        cpp_md.write_text("Use C++ and foo here.\n", encoding="utf-8")
        nul_repl = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 407, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "foo", "replacement": "a\x00b", "paths": ["cpp.md"]}}},
            str(self.root),
        )
        self.assertTrue(nul_repl.get("isError"))

        redos_repl = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 408, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "(a+)+$", "replacement": "x", "regex": True}}},
            str(self.root),
        )
        self.assertTrue(redos_repl.get("isError"))

        empty_repl = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 409, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "a*", "replacement": "x", "regex": True}}},
            str(self.root),
        )
        self.assertTrue(empty_repl.get("isError"))

        dedup_repl = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 410, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "foo", "replacement": "foobar", "paths": ["cpp.md", "./cpp.md"]}}},
            str(self.root),
        )
        self.assertEqual(dedup_repl["structuredContent"]["totalReplacements"], 1)
        self.assertIn("foobar", cpp_md.read_text(encoding="utf-8"))
        self.assertNotIn("foobarbar", cpp_md.read_text(encoding="utf-8"))

        ww_repl = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 411, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "C++", "replacement": "Rust", "wholeWord": True, "paths": ["cpp.md"]}}},
            str(self.root),
        )
        self.assertEqual(ww_repl["structuredContent"]["totalReplacements"], 1)
        self.assertIn("Use Rust", cpp_md.read_text(encoding="utf-8"))

        # 5. list_project_tasks non-string pathPrefix and search_markdown_files non-list tags return clean tool errors
        bad_prefix = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 412, "method": "tools/call", "params": {"name": "list_project_tasks", "arguments": {"pathPrefix": 123}}},
            str(self.root),
        )
        self.assertTrue(bad_prefix.get("isError"))
        bad_tags = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 413, "method": "tools/call", "params": {"name": "search_markdown_files", "arguments": {"query": "Hello", "tags": "not-a-list"}}},
            str(self.root),
        )
        self.assertTrue(bad_tags.get("isError"))

        # 6. rename_markdown_file updates relative Markdown links outside code fences & rejects symlink source
        ref_md = self.root / "docs" / "ref.md"
        ref_md.write_text(
            "Link: [Demo](demo.mdx#top)\nInline: `[Demo](demo.mdx)`\n```\n[Demo](demo.mdx)\n```\n",
            encoding="utf-8",
        )
        ren_res = md_server.rename_markdown_file(str(self.root), "docs/demo.mdx", "docs/renamed.mdx", update_links=True)
        self.assertIn("docs/ref.md", ren_res["updatedFiles"])
        ref_after = ref_md.read_text(encoding="utf-8")
        self.assertIn("Link: [Demo](renamed.mdx#top)", ref_after)
        self.assertIn("Inline: `[Demo](demo.mdx)`", ref_after)
        self.assertIn("```\n[Demo](demo.mdx)\n```", ref_after)

        # 7. save_markdown_asset accepts multiline wrapped base64
        wrapped_b64 = _b64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")
        wrapped_b64 = wrapped_b64[:20] + "\n" + wrapped_b64[20:]
        asset_res = md_server.save_markdown_asset(str(self.root), "README.md", "pic.png", wrapped_b64)
        self.assertTrue(asset_res["assetHref"].startswith("assets/"))

        # 8. Office reader: PPTX r:id ordering, PDF ReDoS speed, oversized CSV field error, _cell_ref_to_col bounds
        pptx_path = self.root / "order.pptx"
        with _zipfile.ZipFile(pptx_path, "w") as zf:
            zf.writestr(
                "ppt/presentation.xml",
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/></p:sldIdLst>'
                "</p:presentation>",
            )
            zf.writestr(
                "ppt/_rels/presentation.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
                "</Relationships>",
            )
            for num, text_val in ((1, "SECOND"), (2, "FIRST")):
                zf.writestr(
                    f"ppt/slides/slide{num}.xml",
                    '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    f'<p:cSld><p:spTree><p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
                    f"<p:txBody><a:p><a:r><a:t>{text_val}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
                )
        ppt_data = md_office.read_office_file(str(pptx_path))
        self.assertEqual([s["title"] for s in ppt_data["slides"]], ["FIRST", "SECOND"])

        self.assertEqual(md_office._cell_ref_to_col("A" * 50000 + "1"), md_office.MAX_XLSX_COLS)
        self.assertEqual(md_office._cell_ref_to_col("中1"), -1)

        pdf_redos = self.root / "redos.pdf"
        pdf_redos.write_bytes(b"%PDF-1.4\n" + b"stream\n" * 15000)
        t0 = _time.monotonic()
        md_office.read_office_file(str(pdf_redos))
        self.assertLess(_time.monotonic() - t0, 1.5)

        big_csv = self.root / "huge_field.csv"
        big_csv.write_text("col\n" + ("x" * 200000) + "\n", encoding="utf-8")
        csv_res = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 414, "method": "tools/call", "params": {"name": "read_office_document", "arguments": {"path": "huge_field.csv"}}},
            str(self.root),
        )
        self.assertTrue(csv_res.get("isError"))

        # 9. save_exported_file rejects paths outside exports/
        outside_exp = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 415,
                "method": "tools/call",
                "params": {"name": "save_exported_file", "arguments": {"path": "index.html", "content": "<html></html>"}},
            },
            str(self.root),
        )
        self.assertTrue(outside_exp.get("isError"))
        self.assertFalse((self.root / "index.html").exists())

        # 10. replace_in_markdown_files does not escape pathPrefix through in-repo symlink & checks symlink-keyed ETag
        secret_dir = self.root / "secret"
        secret_dir.mkdir(exist_ok=True)
        secret_doc = secret_dir / "target.md"
        secret_doc.write_text("TOKEN_KEEP\n", encoding="utf-8")
        docs_link = self.root / "docs" / "link_to_secret.md"
        if not docs_link.exists() and not docs_link.is_symlink():
            os.symlink("../secret/target.md", docs_link)
        md_server._INDEX.invalidate()
        rep_pref = md_server.replace_in_markdown_files(
            str(self.root), "TOKEN_KEEP", "MUTATED", path_prefix="docs/"
        )
        self.assertEqual(rep_pref["totalReplacements"], 0)
        self.assertEqual(secret_doc.read_text(encoding="utf-8"), "TOKEN_KEEP\n")
        rep_pref_explicit = md_server.replace_in_markdown_files(
            str(self.root), "TOKEN_KEEP", "MUTATED", paths=["secret/target.md"], path_prefix="docs/"
        )
        self.assertEqual(rep_pref_explicit["totalReplacements"], 0)
        self.assertEqual(secret_doc.read_text(encoding="utf-8"), "TOKEN_KEEP\n")
        rep_etag = md_server.replace_in_markdown_files(
            str(self.root),
            "TOKEN_KEEP",
            "MUTATED",
            paths=["secret/target.md", "docs/link_to_secret.md"],
            expected_etags={"docs/link_to_secret.md": "stale-etag"},
        )
        self.assertEqual(rep_etag["totalReplacements"], 0)
        self.assertEqual(len(rep_etag["conflicts"]), 1)
        self.assertEqual(secret_doc.read_text(encoding="utf-8"), "TOKEN_KEEP\n")

        # 11. Required write params reject omitted/invalid values
        bad_toggle_missing = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 416, "method": "tools/call", "params": {"name": "toggle_markdown_task", "arguments": {"path": "README.md", "line": 1, "expectedEtag": "x"}}},
            str(self.root),
        )
        self.assertTrue(bad_toggle_missing.get("isError"))
        bad_toggle_str = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 417, "method": "tools/call", "params": {"name": "toggle_markdown_task", "arguments": {"path": "README.md", "line": 1, "checked": "false", "expectedEtag": "x"}}},
            str(self.root),
        )
        self.assertTrue(bad_toggle_str.get("isError"))
        bad_rep_missing = md_server.handle_request(
            {"jsonrpc": "2.0", "id": 418, "method": "tools/call", "params": {"name": "replace_in_markdown_files", "arguments": {"query": "Hello"}}},
            str(self.root),
        )
        self.assertTrue(bad_rep_missing.get("isError"))

        # 12. Unsafe regex (a?)+ & Unicode line separator in task cleanText rejected
        with self.assertRaises(ValueError):
            md_server.compile_search_pattern("(a?)+", False, False, True)
        with self.assertRaises(ValueError):
            md_server.format_task_metadata("task", clean_text="line1\u2028line2")

        # 13. Lone UTF-16 surrogate in JSON-RPC request does not crash stdio server
        proc = subprocess.run(
            [sys.executable, str(SERVER_PATH), str(self.root)],
            input='{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n',
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"server crashed on lone surrogate: {proc.stderr}")
        reply = json.loads(proc.stdout.strip())
        self.assertEqual(reply["id"], "\ud800")
        self.assertEqual(reply["result"], {})

    def test_exclusive_create_preserves_existing_gbk_binary_large_symlink_and_concurrency(self):
        """PR #10 regression: createOnly never overwrites GBK/binary/large/symlink targets or races."""
        import errno
        import hashlib
        import threading
        from unittest import mock

        sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import server as md_server
        finally:
            sys.path.pop(0)

        # 1. Schema advertises createOnly and server validates boolean/force combination
        tools_reply = self.run_rpc([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        ])[0]["result"]["tools"]
        save_schema = next(t for t in tools_reply if t["name"] == "save_markdown_file")["inputSchema"]
        self.assertIn("createOnly", save_schema["properties"])
        self.assertEqual(save_schema["properties"]["createOnly"]["type"], "boolean")

        bad_type = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {"path": "docs/x.md", "content": "# x", "createOnly": "true"},
                },
            },
            str(self.root),
        )
        self.assertTrue(bad_type.get("isError"))

        bad_combo = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {"path": "docs/x.md", "content": "# x", "createOnly": True, "force": True},
                },
            },
            str(self.root),
        )
        self.assertTrue(bad_combo.get("isError"))

        # 2. Existing GBK-encoded note (read_markdown_file fails UTF-8 decoding) is never overwritten
        gbk_bytes = "# 原有GBK笔记\n重要中文内容不可覆盖\n".encode("gbk")
        gbk_note = self.root / "docs" / "gbk-note.md"
        gbk_note.write_bytes(gbk_bytes)
        read_gbk = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "read_markdown_file", "arguments": {"path": "docs/gbk-note.md"}},
            },
            str(self.root),
        )
        self.assertTrue(read_gbk.get("isError"))

        create_gbk = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {
                        "path": "docs/gbk-note.md",
                        "content": "# 新模板会毁掉原文\n",
                        "createDirs": True,
                        "createOnly": True,
                    },
                },
            },
            str(self.root),
        )
        self.assertFalse(create_gbk.get("isError", False))
        gbk_sc = create_gbk["structuredContent"]
        self.assertFalse(gbk_sc["saved"])
        self.assertTrue(gbk_sc["conflict"])
        self.assertTrue(gbk_sc["exists"])
        self.assertEqual(gbk_sc["diskBytes"], len(gbk_bytes))
        self.assertEqual(gbk_sc["diskEtag"], hashlib.sha256(gbk_bytes).hexdigest()[:16])
        self.assertEqual(gbk_note.read_bytes(), gbk_bytes)

        # 3. Existing GBK daily note under journal/ is preserved byte-for-byte
        (self.root / "journal").mkdir()
        daily_gbk_bytes = "2026-12-01 旧日记内容（GBK）\n".encode("gbk")
        daily_path = self.root / "journal" / "2026-12-01.md"
        daily_path.write_bytes(daily_gbk_bytes)
        create_daily = md_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "save_markdown_file",
                    "arguments": {
                        "path": "journal/2026-12-01.md",
                        "content": "# 今日日记模板\n",
                        "createDirs": True,
                        "createOnly": True,
                    },
                },
            },
            str(self.root),
        )
        self.assertFalse(create_daily.get("isError", False))
        self.assertTrue(create_daily["structuredContent"]["exists"])
        self.assertFalse(create_daily["structuredContent"]["saved"])
        self.assertEqual(daily_path.read_bytes(), daily_gbk_bytes)

        # 4. Binary file, >512 KiB file, and symlinks are never overwritten
        bin_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\xff\xfe"
        bin_file = self.root / "docs" / "bin.md"
        bin_file.write_bytes(bin_bytes)
        res_bin = md_server.save_markdown_file(str(self.root), "docs/bin.md", "# overwrite", create_only=True)
        self.assertFalse(res_bin["saved"])
        self.assertTrue(res_bin["exists"])
        self.assertEqual(bin_file.read_bytes(), bin_bytes)

        big_bytes = b"B" * (520 * 1024)
        big_file = self.root / "docs" / "big.md"
        big_file.write_bytes(big_bytes)
        res_big = md_server.save_markdown_file(str(self.root), "docs/big.md", "# overwrite", create_only=True)
        self.assertFalse(res_big["saved"])
        self.assertTrue(res_big["exists"])
        self.assertEqual(res_big["diskBytes"], len(big_bytes))
        self.assertNotIn("diskEtag", res_big)
        self.assertEqual(big_file.read_bytes(), big_bytes)

        target_md = self.root / "docs" / "target.md"
        target_md.write_text("# Target\n", encoding="utf-8")
        sym_md = self.root / "docs" / "sym.md"
        os.symlink("target.md", sym_md)
        res_sym = md_server.save_markdown_file(str(self.root), "docs/sym.md", "# overwrite", create_only=True)
        self.assertFalse(res_sym["saved"])
        self.assertTrue(res_sym["exists"])
        self.assertTrue(sym_md.is_symlink())
        self.assertEqual(target_md.read_text(encoding="utf-8"), "# Target\n")

        dangling_md = self.root / "docs" / "dangling.md"
        os.symlink("ghost.md", dangling_md)
        res_dangling = md_server.save_markdown_file(str(self.root), "docs/dangling.md", "# overwrite", create_only=True)
        self.assertFalse(res_dangling["saved"])
        self.assertTrue(res_dangling["exists"])
        self.assertTrue(dangling_md.is_symlink())
        self.assertFalse((self.root / "docs" / "ghost.md").exists())

        cfg_json = self.root / "config.json"
        cfg_json.write_text('{"keep":true}\n', encoding="utf-8")
        bad_sym = self.root / "docs" / "bad.md"
        os.symlink("../config.json", bad_sym)
        with self.assertRaises(ValueError):
            md_server.save_markdown_file(str(self.root), "docs/bad.md", "# nope", create_only=True)
        self.assertEqual(cfg_json.read_text(encoding="utf-8"), '{"keep":true}\n')

        # 5. Concurrent exclusive creation (os.link primary path)
        def _run_concurrent_create(rel_target: str):
            workers = 6
            barrier = threading.Barrier(workers)
            outcomes = []
            lock = threading.Lock()

            def _worker(idx: int):
                content = f"# Winner {idx}\n" + (f"payload-{idx}-" * 32)
                barrier.wait(timeout=5)
                res = md_server.save_markdown_file(
                    str(self.root),
                    rel_target,
                    content,
                    create_dirs=True,
                    create_only=True,
                )
                with lock:
                    outcomes.append((content.encode("utf-8"), res))

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(len(outcomes), workers)

            winners = [(payload, res) for payload, res in outcomes if res.get("saved")]
            losers = [(payload, res) for payload, res in outcomes if not res.get("saved")]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(losers), workers - 1)
            winner_payload, winner_res = winners[0]
            self.assertFalse(winner_res["conflict"])
            self.assertFalse(winner_res["exists"])
            for _, loser_res in losers:
                self.assertTrue(loser_res["conflict"])
                self.assertTrue(loser_res["exists"])
            self.assertEqual((self.root / rel_target).read_bytes(), winner_payload)
            leftovers = [p.name for p in (self.root / "journal").iterdir() if p.name.startswith(".mdsave-")]
            self.assertEqual(leftovers, [])

        _run_concurrent_create("journal/race-link.md")

        # 6. Concurrent exclusive creation (O_EXCL fallback when os.link raises EOPNOTSUPP)
        with mock.patch.object(
            md_server.os,
            "link",
            side_effect=OSError(errno.EOPNOTSUPP, "Operation not supported"),
        ):
            _run_concurrent_create("journal/race-excl.md")

    def test_rename_link_rewriting_respects_case_sensitivity(self):
        """PR #10 regression: rename rewrites only links matching filesystem case semantics."""
        from unittest import mock

        sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import server as md_server
        finally:
            sys.path.pop(0)

        # 1. Unit tests for _is_entry_case_sensitive across FS behaviors
        st_a = os.stat_result((0o100644, 101, 1, 1, 0, 0, 10, 0, 0, 0))
        st_b = os.stat_result((0o100644, 202, 1, 1, 0, 0, 10, 0, 0, 0))

        def _lstat_missing_alt(path):
            if os.path.basename(path) == "a.MD":
                raise FileNotFoundError(path)
            return st_a

        with mock.patch.object(md_server.os, "lstat", side_effect=_lstat_missing_alt):
            self.assertTrue(md_server._is_entry_case_sensitive("/tmp", "A.md"))

        with mock.patch.object(md_server.os, "lstat", side_effect=[st_a, st_b]):
            self.assertTrue(md_server._is_entry_case_sensitive("/tmp", "A.md"))

        with mock.patch.object(md_server.os, "lstat", side_effect=[st_a, st_a]), mock.patch.object(
            md_server.os, "listdir", return_value=["A.md", "a.MD"]
        ):
            self.assertTrue(md_server._is_entry_case_sensitive("/tmp", "A.md"))

        with mock.patch.object(md_server.os, "lstat", side_effect=[st_a, st_a]), mock.patch.object(
            md_server.os, "listdir", return_value=["A.md"]
        ):
            self.assertFalse(md_server._is_entry_case_sensitive("/tmp", "A.md"))

        # Detect whether the host temp filesystem is natively case-sensitive
        probe_dir = self.root / "fs_probe"
        probe_dir.mkdir()
        (probe_dir / "Probe_A.md").write_text("probe", encoding="utf-8")
        native_case_sensitive = md_server._is_entry_case_sensitive(str(probe_dir), "Probe_A.md")

        # 2. Case-sensitive behavior: renaming A.md rewrites A.md/A links and leaves a.md/a untouched
        with tempfile.TemporaryDirectory() as cs_tmp:
            cs_root = pathlib.Path(cs_tmp)
            (cs_root / "docs").mkdir()
            (cs_root / "docs" / "A.md").write_text("# Upper A\n", encoding="utf-8")
            if native_case_sensitive:
                (cs_root / "docs" / "a.md").write_text("# Lower a\n", encoding="utf-8")
            ref_before = (
                "[Upper](A.md)\n"
                "[Lower](a.md)\n"
                "[UpperRel](./A.md#top)\n"
                "[LowerRel](./a.md#top)\n"
                "[[A]] [[a]] [[docs/A]] [[docs/a]] [[A.md]] [[a.md]]\n"
            )
            (cs_root / "docs" / "ref.md").write_text(ref_before, encoding="utf-8")

            if native_case_sensitive:
                res_cs = md_server.rename_markdown_file(str(cs_root), "docs/A.md", "docs/B.md", update_links=True)
            else:
                with mock.patch.object(md_server, "_is_entry_case_sensitive", return_value=True):
                    res_cs = md_server.rename_markdown_file(str(cs_root), "docs/A.md", "docs/B.md", update_links=True)

            self.assertEqual(res_cs["newPath"], "docs/B.md")
            self.assertTrue((cs_root / "docs" / "B.md").is_file())
            self.assertEqual((cs_root / "docs" / "B.md").read_text(encoding="utf-8"), "# Upper A\n")
            if native_case_sensitive:
                self.assertEqual((cs_root / "docs" / "a.md").read_text(encoding="utf-8"), "# Lower a\n")
            ref_after = (cs_root / "docs" / "ref.md").read_text(encoding="utf-8")
            self.assertIn("[Upper](B.md)", ref_after)
            self.assertIn("[Lower](a.md)", ref_after)
            self.assertIn("[UpperRel](./B.md#top)", ref_after)
            self.assertIn("[LowerRel](./a.md#top)", ref_after)
            self.assertIn("[[B]] [[a]] [[docs/B]] [[docs/a]] [[B]] [[a.md]]", ref_after)

        # 3. Case-insensitive behavior: renaming A.md rewrites both A.md and a.md links
        with tempfile.TemporaryDirectory() as ci_tmp:
            ci_root = pathlib.Path(ci_tmp)
            (ci_root / "docs").mkdir()
            (ci_root / "docs" / "A.md").write_text("# Upper A\n", encoding="utf-8")
            (ci_root / "docs" / "ref.md").write_text(
                "[Upper](A.md)\n[Lower](a.md)\n[[A]] [[a]]\n",
                encoding="utf-8",
            )
            if not native_case_sensitive:
                md_server.rename_markdown_file(str(ci_root), "docs/A.md", "docs/B.md", update_links=True)
            else:
                with mock.patch.object(md_server, "_is_entry_case_sensitive", return_value=False):
                    md_server.rename_markdown_file(str(ci_root), "docs/A.md", "docs/B.md", update_links=True)

            ci_after = (ci_root / "docs" / "ref.md").read_text(encoding="utf-8")
            self.assertIn("[Upper](B.md)", ci_after)
            self.assertIn("[Lower](B.md)", ci_after)
            self.assertIn("[[B]] [[B]]", ci_after)

    def test_rename_wikilink_respects_resolution_precedence(self):
        """PR #10 regression: renaming other/Guide.md does not rewrite root [[Guide]] pointing to Guide.md."""
        sys.path.insert(0, str(PLUGIN_DIR))
        try:
            import index_engine as md_index
            import server as md_server
        finally:
            sys.path.pop(0)

        def _resolve_in_dir(base_dir: pathlib.Path, raw_target: str, src_path: str) -> list[str]:
            all_paths = sorted(
                p.relative_to(base_dir).as_posix()
                for p in base_dir.rglob("*.md")
                if p.is_file()
            )
            lower_paths = {p.lower(): p for p in all_paths}
            lower_no_ext = {md_index._strip_ext(p).lower(): p for p in all_paths}
            stem_map: dict[str, list[str]] = {}
            for p in all_paths:
                stem = pathlib.PurePosixPath(md_index._strip_ext(p)).name.lower()
                stem_map.setdefault(stem, []).append(p)
            return md_index._resolve_wikilink_candidates(
                raw_target, src_path, "", lower_paths, lower_no_ext, stem_map
            )

        # 1. Root Guide.md + other/Guide.md + Index.md: renaming other/Guide.md -> other/New.md
        #    preserves [[Guide]] and its navigation target (root Guide.md) while rewriting [[other/Guide]].
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "other").mkdir()
            (root / "Guide.md").write_text("# Root Guide\n", encoding="utf-8")
            (root / "other" / "Guide.md").write_text("# Other Guide\n", encoding="utf-8")
            (root / "Index.md").write_text(
                "Root [[Guide]] and [[Guide.md]] vs [[other/Guide]] and [[other/Guide#Sec|Alias]].\n",
                encoding="utf-8",
            )

            self.assertEqual(_resolve_in_dir(root, "Guide", "Index.md"), ["Guide.md"])
            self.assertEqual(_resolve_in_dir(root, "other/Guide", "Index.md"), ["other/Guide.md"])

            res = md_server.rename_markdown_file(str(root), "other/Guide.md", "other/New.md", update_links=True)
            self.assertEqual(res["newPath"], "other/New.md")
            index_after = (root / "Index.md").read_text(encoding="utf-8")
            self.assertEqual(
                index_after,
                "Root [[Guide]] and [[Guide.md]] vs [[other/New]] and [[other/New#Sec|Alias]].\n",
            )
            self.assertEqual(_resolve_in_dir(root, "Guide", "Index.md"), ["Guide.md"])
            self.assertEqual(_resolve_in_dir(root, "other/New", "Index.md"), ["other/New.md"])

        # 2. Renaming root Guide.md -> MainGuide.md rewrites [[Guide]] and preserves [[other/Guide]].
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "other").mkdir()
            (root / "Guide.md").write_text("# Root Guide\n", encoding="utf-8")
            (root / "other" / "Guide.md").write_text("# Other Guide\n", encoding="utf-8")
            (root / "Index.md").write_text("Root [[Guide]] vs [[other/Guide]].\n", encoding="utf-8")

            md_server.rename_markdown_file(str(root), "Guide.md", "MainGuide.md", update_links=True)
            index_after = (root / "Index.md").read_text(encoding="utf-8")
            self.assertEqual(index_after, "Root [[MainGuide]] vs [[other/Guide]].\n")
            self.assertEqual(_resolve_in_dir(root, "MainGuide", "Index.md"), ["MainGuide.md"])
            self.assertEqual(_resolve_in_dir(root, "other/Guide", "Index.md"), ["other/Guide.md"])

        # 3. Ambiguous bare [[Guide]] (a/Guide.md & other/Guide.md, no root file) is NOT rewritten.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "a").mkdir()
            (root / "other").mkdir()
            (root / "a" / "Guide.md").write_text("# A Guide\n", encoding="utf-8")
            (root / "other" / "Guide.md").write_text("# Other Guide\n", encoding="utf-8")
            (root / "Index.md").write_text("Ambiguous [[Guide]] vs explicit [[other/Guide]].\n", encoding="utf-8")

            md_server.rename_markdown_file(str(root), "other/Guide.md", "other/New.md", update_links=True)
            index_after = (root / "Index.md").read_text(encoding="utf-8")
            self.assertEqual(index_after, "Ambiguous [[Guide]] vs explicit [[other/New]].\n")

        # 4. Unique bare [[Guide]] pointing to other/Guide.md uses full path when root New.md already exists.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "other").mkdir()
            (root / "New.md").write_text("# Root New\n", encoding="utf-8")
            (root / "other" / "Guide.md").write_text("# Other Guide\n", encoding="utf-8")
            (root / "Index.md").write_text("Unique [[Guide]].\n", encoding="utf-8")

            md_server.rename_markdown_file(str(root), "other/Guide.md", "other/New.md", update_links=True)
            index_after = (root / "Index.md").read_text(encoding="utf-8")
            self.assertEqual(index_after, "Unique [[other/New]].\n")
            self.assertEqual(_resolve_in_dir(root, "other/New", "Index.md"), ["other/New.md"])


if __name__ == "__main__":
    unittest.main()
