"""Synthetic regression tests for redacted MCP configuration scope coverage."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

AUDIT_KIT = Path(__file__).resolve().parent.parent / "audit_kit"
if str(AUDIT_KIT) not in sys.path:
    sys.path.insert(0, str(AUDIT_KIT))

import audit_client_boundary
import environment_report


class McpScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.home = Path(self.temp_directory.name)
        self.state = self.home / ".claude.json"
        self.locale_patch = mock.patch.object(audit_client_boundary, "_detect_locale", return_value="en_US")
        self.locale_patch.start()
        self.addCleanup(self.locale_patch.stop)
        self.timezone_patch = mock.patch.object(
            audit_client_boundary, "_detect_timezone_name", return_value="UTC"
        )
        self.timezone_patch.start()
        self.addCleanup(self.timezone_patch.stop)

    def write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def collect(self, **kwargs):
        return audit_client_boundary.collect_boundary_audit(
            system="Linux", home=self.home, env={}, **kwargs
        )

    def summary_check(self, data):
        summary = environment_report.build_tri_state_summary(
            {"clientBoundary": {"status": "collected", "data": data}}
        )
        return next(check for check in summary["checks"] if check["id"] == "local_mcp_host_bridges")

    def test_stored_project_local_command_is_detected_and_redacted(self):
        self.write_json(self.state, {
            "projects": {
                "/DO_NOT_SHARE_PROJECT": {
                    "mcpServers": {"DO_NOT_SHARE_NAME": {"command": "DO_NOT_SHARE_COMMAND"}}
                }
            }
        })
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeCliMcpServerCount"], 1)
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 1)
        self.assertEqual(self.summary_check(data)["status"], "gap")
        rendered = json.dumps(data)
        self.assertNotIn("DO_NOT_SHARE", rendered)
        self.assertNotIn(str(self.home), rendered)
        self.assertIn("cli_project_local", {
            scope["scope"] for scope in bridges["checkedScopes"]
        })

    def test_remote_endpoints_do_not_assert_a_local_process(self):
        self.write_json(self.state, {
            "mcpServers": {
                "first": {"type": "http", "url": "https://DO_NOT_SHARE.example/service"},
                "second": {"type": "sse", "url": "http://127.0.0.1:8080/events"}
            }
        })
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeCliMcpServerCount"], 2)
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 0)
        self.assertEqual(bridges["claudeCliMcpRemoteServerCount"], 2)
        self.assertEqual(self.summary_check(data)["status"], "unknown")
        self.assertFalse(any("Local MCP / host-tool bridge configuration detected" in note
                             for note in data["boundaryNotes"]))
        self.assertNotIn("DO_NOT_SHARE", json.dumps(data))

    def test_missing_files_report_bounded_scope_without_global_absence(self):
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeCliMcpServerCount"], 0)
        self.assertEqual(bridges["coverageStatus"], "partial")
        self.assertTrue(bridges["uninspectedScopes"])
        self.assertEqual(self.summary_check(data)["status"], "unknown")
        self.assertNotIn("No local Claude Desktop or CLI MCP server bridges configured",
                         self.summary_check(data)["detail"])

    def test_unknown_transports_do_not_become_local_or_remote_counts(self):
        for definition in (
            {},
            {"type": "other", "command": "DO_NOT_SHARE"},
            {"type": "http", "url": 42},
            {"type": "http", "url": "invalid"},
            {"type": "stdio"},
            {"type": "stdio", "command": "process", "url": "https://example.invalid"},
            {"url": "https://example.invalid"},
            [],
        ):
            with self.subTest(definition=definition):
                self.write_json(self.state, {"mcpServers": {"entry": definition}})
                data = self.collect()
                bridges = data["localMcpBridges"]
                self.assertEqual(bridges["claudeCliMcpUnknownTransportCount"], 1)
                self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 0)
                self.assertEqual(self.summary_check(data)["status"], "unknown")

    def test_malformed_project_scope_is_unknown_while_preserving_local_evidence(self):
        self.write_json(self.state, {
            "projects": {
                "/first": {"mcpServers": {"local": {"command": "process"}}},
                "/second": {"mcpServers": []},
            }
        })
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertIsNone(bridges["claudeCliMcpServerCount"])
        self.assertEqual(bridges["claudeCliMcpObservation"], "unknown")
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 1)
        self.assertIs(bridges["claudeCliMcpConfigured"], True)
        self.assertEqual(self.summary_check(data)["status"], "gap")
        self.assertIn("unreadable_or_malformed_configuration", bridges["limitations"])

    def test_invalid_projects_container_is_unknown(self):
        self.write_json(self.state, {"projects": []})
        data = self.collect()
        self.assertIsNone(data["localMcpBridges"]["claudeCliMcpServerCount"])
        self.assertEqual(self.summary_check(data)["status"], "unknown")

    def test_unreadable_or_oversized_state_does_not_become_zero(self):
        for contents in ("{", json.dumps({"padding": "x" * (1024 * 1024)})):
            with self.subTest(contents_length=len(contents)):
                self.state.write_text(contents, encoding="utf-8")
                data = self.collect()
                self.assertIsNone(data["localMcpBridges"]["claudeCliMcpServerCount"])
                self.assertEqual(self.summary_check(data)["status"], "unknown")
        self.write_json(self.state, {})
        with mock.patch.object(Path, "open", side_effect=PermissionError):
            data = self.collect()
        self.assertIsNone(data["localMcpBridges"]["claudeCliMcpServerCount"])
        self.assertEqual(self.summary_check(data)["status"], "unknown")

    def test_explicit_project_file_is_bounded_and_other_stored_paths_are_not_opened(self):
        selected = self.home / "selected"
        ignored = self.home / "ignored"
        self.write_json(selected / ".mcp.json", {
            "mcpServers": {"selected": {"command": "process"}}
        })
        self.write_json(ignored / ".mcp.json", {
            "mcpServers": {"ignored": {"command": "other"}}
        })
        self.write_json(self.state, {"projects": {str(ignored): {}}})
        data = self.collect(project_dir=selected)
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 1)
        self.assertEqual(bridges["claudeCliMcpServerCount"], 1)
        self.assertIn("cli_selected_project", {
            scope["scope"] for scope in bridges["checkedScopes"]
        })
        self.assertIn("cli_other_project_files", bridges["uninspectedScopes"])

    def test_config_override_uses_state_inside_selected_configuration_directory(self):
        custom_dir = self.home / "custom"
        self.write_json(custom_dir / ".claude.json", {
            "mcpServers": {"selected": {"command": "process"}}
        })
        self.write_json(self.state, {
            "mcpServers": {"ignored": {"type": "http", "url": "https://example.invalid"}}
        })
        data = self.collect(config_dir=custom_dir)
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 1)
        self.assertEqual(bridges["claudeCliMcpRemoteServerCount"], 0)
        data = audit_client_boundary.collect_boundary_audit(
            system="Linux", home=self.home, env={"CLAUDE_CONFIG_DIR": str(custom_dir)}
        )
        self.assertEqual(data["localMcpBridges"]["claudeCliMcpLocalProcessCount"], 1)

    def test_desktop_remote_and_stdio_entries_remain_distinct(self):
        self.write_json(self.home / ".config" / "Claude" / "claude_desktop_config.json", {
            "mcpServers": {
                "local": {"type": "stdio", "command": "process"},
                "remote": {"type": "http", "url": "https://example.invalid"}
            }
        })
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertEqual(bridges["claudeDesktopMcpServerCount"], 2)
        self.assertEqual(bridges["claudeDesktopMcpLocalProcessCount"], 1)
        self.assertEqual(bridges["claudeDesktopMcpRemoteServerCount"], 1)
        self.assertEqual(self.summary_check(data)["status"], "gap")

    def test_invalid_scope_shape_cannot_override_an_observed_local_process(self):
        settings = self.home / ".claude" / "settings.json"
        self.write_json(settings, {"mcpServers": {"local": {"command": "process"}}})
        self.write_json(self.state, [])
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertIsNone(bridges["claudeCliMcpServerCount"])
        self.assertEqual(bridges["claudeCliMcpLocalProcessCount"], 1)
        self.assertEqual(self.summary_check(data)["status"], "gap")

    def test_environment_report_forwards_only_explicit_selected_project(self):
        with mock.patch.object(environment_report, "_ensure_unlinked_script", return_value=True):
            with mock.patch.object(audit_client_boundary, "collect_boundary_audit",
                                   return_value={}) as collector:
                environment_report._collect_client_boundary("Linux", project_dir=self.home)
        self.assertEqual(collector.call_args.kwargs["project_dir"], self.home)

    def test_hard_linked_configuration_is_not_read(self):
        self.write_json(self.state, {"mcpServers": {"local": {"command": "process"}}})
        audit_client_boundary.os.link(self.state, self.home / "extra-link.json")
        data = self.collect()
        bridges = data["localMcpBridges"]
        self.assertIsNone(bridges["claudeCliMcpServerCount"])
        self.assertEqual(self.summary_check(data)["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
