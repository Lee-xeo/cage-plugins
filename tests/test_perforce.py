import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError


repo = Path(__file__).resolve().parents[1]
plugin = repo / "perforce"
sys.path.insert(0, str(plugin if plugin.is_dir() else repo / "plugins" / "perforce"))
import server


def output(*rows):
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    return subprocess.CompletedProcess([], 0, stdout=data, stderr=b"")


def setting(value, returncode=0, stderr=b""):
    return subprocess.CompletedProcess([], returncode, stdout=value, stderr=stderr)


PORT = "tcp:example.test:1666"


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.directory = Path(self.scratch.name).resolve()
        self.project = self.directory / "project"
        self.project.mkdir()
        self.patch_project = patch.object(server, "project", self.project, create=True)
        self.patch_project.start()
        self.addCleanup(self.patch_project.stop)

    def test_startup_requires_one_existing_absolute_directory(self):
        file = self.directory / "file.txt"
        file.touch()
        for args in ([], [""], ["."], ["${PROJECT_DIR}"], [str(file)], [str(file.with_suffix(".missing"))],
                     [str(self.project), "extra"]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as raised:
                server.project_directory(["server.py", *args])
            self.assertNotIn(str(self.directory), str(raised.exception))
        self.assertEqual(server.project_directory(["server.py", str(self.project)]), self.project)

    def test_startup_rejects_reparse_points_in_project_or_parent(self):
        real_lstat = Path.lstat
        for reparse in (self.project, self.directory):
            def lstat(path):
                if path == reparse:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return real_lstat(path)

            with self.subTest(path=reparse), patch.object(Path, "lstat", lstat):
                with self.assertRaisesRegex(SystemExit, "reparse points"):
                    server.project_directory(["server.py", str(self.project)])

    def test_p4_search_ignores_project_and_plugin_subtrees(self):
        cwd = self.directory / "plugin"
        trusted = self.directory / "tools"
        locations = (cwd, cwd / "bin", self.project, self.project / "bin", trusted)
        for directory in locations:
            directory.mkdir(exist_ok=True, parents=True)
            (directory / "p4.exe").touch()
        path = os.pathsep.join(("", ".", "relative", *map(str, locations)))
        with (
            patch.object(Path, "cwd", return_value=cwd),
            patch.object(server, "__file__", str(cwd / "server.py")),
            patch.dict(os.environ, {"PATH": path}),
        ):
            self.assertEqual(server.p4_executable(), trusted / "p4.exe")

    def test_p4_search_skips_paths_resolving_into_project(self):
        linked, trusted, junction = (self.directory / name for name in ("link", "tools", "junction"))
        for directory in (linked, trusted, junction):
            directory.mkdir()
        target = self.project / "p4.exe"
        for exe in (target, linked / "p4.exe", trusted / "p4.exe"):
            exe.touch()
        resolve = Path.resolve

        def resolve_link(path, *args, **kwargs):
            target_path = {linked / "p4.exe": target, junction: self.project}.get(path, path)
            return resolve(target_path, *args, **kwargs)

        with (
            patch.object(Path, "resolve", resolve_link),
            patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, (junction, linked, trusted)))}),
        ):
            self.assertEqual(server.p4_executable(), trusted / "p4.exe")

    def test_p4_process_removes_only_diff_fallbacks_from_environment(self):
        env = {"DIFF": "custom-diff", "SHELL": "custom-shell", "P4CONFIG": ".p4config", "P4CLIENT": "work"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(server, "p4_executable", return_value=self.directory / "p4.exe"),
            patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True),
            patch.object(subprocess, "run") as run,
        ):
            server.p4_process("info", port=PORT)
            self.assertEqual(dict(os.environ), env)
        self.assertEqual(run.call_args.args[0][-3:], ["-p", PORT, "info"])
        self.assertEqual(run.call_args.kwargs["env"], {"P4CONFIG": ".p4config", "P4CLIENT": "work"})

    def test_local_file_blocks_paths_outside_the_project(self):
        for path in ("../private.txt", "sub/../../private.txt", str(self.directory / "private.txt")):
            with self.subTest(path=path), patch.object(server, "p4_process") as p4:
                with self.assertRaises(ToolError):
                    server.local_file(path, "client", PORT)
                p4.assert_not_called()

    def test_workspace_rejects_an_effective_full_exclusion(self):
        scope = str(self.project / "...")
        info = output({"clientName": "client", "clientRoot": str(self.directory), "userName": "user"})
        where = output({"path": scope}, {"path": scope.upper().replace("\\", "/"), "unmap": ""})
        with patch.object(server, "p4_process", side_effect=[setting(b""), info, where]) as p4:
            with self.assertRaisesRegex(ToolError, "no files mapped"):
                server.p4_opened()
            self.assertEqual(p4.call_count, 3)

    def test_workspace_keeps_partial_mappings_and_later_add_backs(self):
        scope = str(self.project / "...")
        sub_scope = str(self.project / "sub" / "...")
        info = output({"clientName": "client", "clientRoot": str(self.directory), "userName": "user"})
        cases = (
            [{"path": scope}, {"path": sub_scope, "unmap": ""}],
            [{"path": scope}, {"path": scope, "unmap": ""}, {"path": sub_scope}],
        )
        for mappings in cases:
            responses = [setting(b"P4PORT=tcp:example.test:1666\r\n"), info, output(*mappings)]
            with self.subTest(mappings=mappings), patch.object(server, "p4_process", side_effect=responses):
                self.assertEqual(server.workspace(), ("client", "user", scope, PORT))
        self.assertFalse(server.has_project_mapping([{"path": sub_scope}, {"path": scope, "unmap": ""}]))

    def test_workspace_redacts_an_invalid_client_root(self):
        info = output({"clientName": "client", "clientRoot": "invalid\0root", "userName": "user"})
        with patch.object(server, "p4_process", side_effect=[setting(b""), info]) as p4:
            with self.assertRaisesRegex(ToolError, "^Perforce returned an invalid workspace directory"):
                server.workspace()
            self.assertEqual(p4.call_count, 2)

    def test_read_tool_pins_validated_port_across_all_commands(self):
        scope = str(self.project / "...")
        responses = [
            setting(b"P4PORT=example.test:1666\r\n"),
            output({"clientName": "client", "clientRoot": str(self.project), "userName": "user"}),
            output({"path": scope}),
            output(),
        ]
        with patch.object(server, "p4_process", side_effect=responses) as p4:
            self.assertEqual(server.p4_opened()["files"], [])
        first, *network = p4.call_args_list
        self.assertEqual(first.args, ("set", "-q", "P4PORT"))
        self.assertEqual([call.kwargs["port"] for call in network], [PORT] * 3)

    def test_all_tools_fail_before_network_if_port_is_invalid(self):
        operations = (
            (server.p4_opened, ()), (server.p4_pending_changes, ()), (server.p4_diff, ("file.txt",)),
            (server.p4_edit, ("file.txt",)), (server.p4_create_change, ("Example",)),
            (server.p4_move_to_change, ("file.txt", 42)),
        )
        for operation, args in operations:
            with (
                self.subTest(tool=operation.__name__),
                patch.object(server, "p4_process", return_value=setting(b"P4PORT=jsh:1666\r\n")) as p4,
            ):
                with self.assertRaisesRegex(ToolError, "^P4PORT must select"):
                    operation(*args)
                p4.assert_called_once_with("set", "-q", "P4PORT", timeout=5)


class PortTests(unittest.TestCase):
    def test_accepts_network_port_formats(self):
        for value, expected in (
            (None, "perforce:1666"), ("1666", "tcp:1666"), ("127.0.0.1:1666", "tcp:127.0.0.1:1666"),
            ("[::1]:1666", "tcp:[::1]:1666"), ("ssl46:server.test.:1666", "ssl46:server.test.:1666"),
            ("tcp64:[2001:db8::123]:1818", "tcp64:[2001:db8::123]:1818"),
        ):
            raw = b"" if value is None else f"p4port={value}\r\n".encode()
            with self.subTest(value=value), patch.object(server, "p4_process", return_value=setting(raw)):
                self.assertEqual(server.network_port(), expected)

    def test_rejects_unsupported_transports_and_invalid_addresses(self):
        for value in (
            "rsh:1666", "JSH:1666", "udp:server.test:1666", "ssl:server.test:0",
            "ssl:server.test:65536", " server.test:1666", "server.test:1666 ", "server.test:1666&",
            "", "[::bad::1]:1666", "::1:1666", "a..b:1666", "-host:1666",
        ):
            raw = f"P4PORT={value}\r\n".encode()
            with self.subTest(value=value), patch.object(server, "p4_process", return_value=setting(raw)):
                with self.assertRaisesRegex(ToolError, "^P4PORT must select"):
                    server.network_port()

    def test_rejects_unverifiable_setting_responses(self):
        responses = (
            setting(b"", 1), setting(b"", stderr=b"diagnostic"), setting(b"unexpected\r\n"),
            setting(b"P4PORT=1666\r\nP4PORT=1667\r\n"),
        )
        for response in responses:
            with self.subTest(response=response), patch.object(server, "p4_process", return_value=response):
                with self.assertRaisesRegex(ToolError, "^Could not verify"):
                    server.network_port()


class DiffTests(unittest.TestCase):
    def setUp(self):
        workspace = patch.object(server, "workspace", return_value=("client", "user", "scope", PORT))
        local_file = patch.object(server, "local_file", return_value="example.txt")
        workspace.start()
        local_file.start()
        self.addCleanup(workspace.stop)
        self.addCleanup(local_file.stop)

    def test_external_diff_settings_block_before_diff(self):
        cases = (
            (b"P4DIFF=(set)\r\n", "P4DIFF"),
            (b"P4DIFF=\r\np4diffunicode=(config 'sample')\r\n", "P4DIFFUNICODE"),
            (b"DIFF=custom-diff\r\n", "DIFF"),
            (b"SHELL=\r\n", "SHELL"),
        )
        for raw, key in cases:
            with self.subTest(key=key), patch.object(server, "p4_process", return_value=setting(raw)) as p4:
                with self.assertRaisesRegex(ToolError, rf"^{key} selects an external"):
                    server.p4_diff("example.txt")
                p4.assert_called_once_with("set", "-q", "P4DIFF", "P4DIFFUNICODE", "DIFF", "SHELL", timeout=5)

    def test_empty_settings_allow_diff_and_diagnostics_are_redacted(self):
        responses = [
            setting(b"p4diff=\r\nP4DIFFUNICODE=\r\n"),
            output(
                {"depotFile": "//depot/example.txt", "clientFile": "C:\\private\\example.txt", "severity": None},
                {"severity": 2, "data": "C:\\private\\other.txt - file(s) not on client.\n"},
                {"code": "error", "severity": None, "data": "C:\\private\\other.txt\n"},
                {"code": "info", "data": "C:\\private\\diagnostic.txt\n"},
                {"level": 0, "data": "C:\\private\\untagged-diagnostic.txt\n"},
                {"data": "@@ -1 +1 @@\n-old\n+new\n"},
                {"code": "text", "data": " context\n"},
                {"code": "other", "data": "C:\\private\\other-record.txt\n"},
            ),
        ]
        with patch.object(server, "p4_process", side_effect=responses) as p4:
            result = server.p4_diff("example.txt")
        self.assertEqual(result["diff"], "==== //depot/example.txt ====\n@@ -1 +1 @@\n-old\n+new\n context")
        self.assertIn("synced revision", result["warning"])
        self.assertNotIn("private", str(result))
        self.assertFalse(result["truncated"])
        self.assertIn("diff", p4.call_args.args)

    def test_failed_setting_check_blocks_diff(self):
        for response in (setting(b"", 1), setting(b"unexpected response\r\n")):
            with self.subTest(response=response), patch.object(server, "p4_process", return_value=response) as p4:
                with self.assertRaisesRegex(ToolError, "Could not verify"):
                    server.p4_diff("example.txt")
                p4.assert_called_once()

    def test_edit_with_missing_changelist_reports_tool_error(self):
        with patch.object(server, "p4_process", side_effect=[output(), output({
            "action": "edit", "depotFile": "//depot/example.txt",
        })]):
            with self.assertRaisesRegex(ToolError, "did not confirm the changelist"):
                server.p4_edit("example.txt")

    def test_create_change_skips_records_with_null_data(self):
        with patch.object(server, "run_p4", return_value=[{"data": None}, {"data": "Change 42 created."}]):
            self.assertEqual(server.p4_create_change("Example"), {"change": 42})


if __name__ == "__main__":
    unittest.main()
