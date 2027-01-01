#!/usr/bin/env python3
"""Regression tests for privacy-boundary-audit read-only collectors and MCP server."""
from __future__ import annotations

import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
AUDIT_KIT_DIR = PLUGIN_DIR / "audit_kit"
REPO_ROOT = PLUGIN_DIR.parent.parent

for candidate in (str(PLUGIN_DIR), str(AUDIT_KIT_DIR)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import audit_client_boundary  # noqa: E402
import claude_local_data  # noqa: E402
import config_snapshot  # noqa: E402
import environment_report  # noqa: E402
import inspect_unix_network  # noqa: E402
import server  # noqa: E402


def _check_map(summary: dict) -> dict[str, dict]:
    return {item["id"]: item for item in summary["checks"]}


def _split_routes_without_candidates():
    return {"ipv6": inspect_unix_network.route_summary([], "test", {}, "split_route_count")}


class PrivacyBoundaryAuditRegressionTests(unittest.TestCase):
    def test_macos_utun_default_route_marks_pass(self) -> None:
        netstat_sample = "\n".join(
            [
                "Routing tables",
                "Internet:",
                "Destination        Gateway            Flags           Netif Expire",
                "default            link#20            UCSg            utun4",
            ]
        )
        parsed_v4 = inspect_unix_network.mac_defaults(netstat_sample)
        network_data = {
            "default_routes": {
                "ipv4": inspect_unix_network.route_summary(parsed_v4, "netstat", {}),
                "ipv6": inspect_unix_network.route_summary([], "netstat", {}),
            },
            "split_tunnel_routes": _split_routes_without_candidates(),
        }
        check = environment_report._evaluate_routing_check(network_data)
        self.assertEqual(check["status"], "pass")
        self.assertIn("tunnel", check["detail"].lower())

    def test_unix_ipv6_default_without_tunnel_marks_gap_and_with_tunnel_marks_pass(self) -> None:
        eth_v6 = inspect_unix_network.iproute_defaults(
            json.dumps([{"dst": "default", "gateway": "fe80::1", "dev": "eth0"}]),
            "ipv6",
        )
        tun_v4 = inspect_unix_network.iproute_defaults(
            json.dumps([{"dst": "default", "dev": "tun0"}]),
            "ipv4",
        )
        gap_check = environment_report._evaluate_routing_check(
            {
                "default_routes": {
                    "ipv4": inspect_unix_network.route_summary(tun_v4, "iproute2", {}),
                    "ipv6": inspect_unix_network.route_summary(eth_v6, "iproute2", {}),
                },
                "split_tunnel_routes": _split_routes_without_candidates(),
            }
        )
        self.assertEqual(gap_check["status"], "gap")

        tun_v6 = inspect_unix_network.iproute_defaults(
            json.dumps([{"dst": "default", "dev": "tun0"}]),
            "ipv6",
        )
        pass_check = environment_report._evaluate_routing_check(
            {
                "default_routes": {
                    "ipv4": inspect_unix_network.route_summary(tun_v4, "iproute2", {}),
                    "ipv6": inspect_unix_network.route_summary(tun_v6, "iproute2", {}),
                },
                "split_tunnel_routes": _split_routes_without_candidates(),
            }
        )
        self.assertEqual(pass_check["status"], "pass")

    def test_unix_ipv6_incomplete_or_mixed_route_evidence_marks_unknown(self) -> None:
        def route(*interfaces):
            return inspect_unix_network.route_summary(
                [(True, (name,) if name else ()) for name in interfaces], "test", {}
            )

        unavailable = {"status": "unavailable"}
        cases = (
            ("default unavailable", unavailable, route("tun0")),
            ("split unavailable", route("tun0"), unavailable),
            ("mixed default candidates", route("tun0", "eth0"), route()),
            ("mixed default and split candidates", route("eth0"), route("tun0")),
            ("unclassified candidate", route("tun0", None), route()),
        )
        for case, ipv6_default, ipv6_split in cases:
            with self.subTest(case=case):
                check = environment_report._evaluate_routing_check({
                    "default_routes": {"ipv4": route("tun0"), "ipv6": ipv6_default},
                    "split_tunnel_routes": {"ipv6": ipv6_split},
                })
                self.assertEqual(check["status"], "unknown")

    def test_mcp_bridge_counts_distinguish_missing_unreadable_and_configured(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            state = home / ".claude.json"
            settings = home / ".claude" / "settings.json"
            settings.parent.mkdir()

            def assert_audit(count, observation, status):
                data = audit_client_boundary.collect_boundary_audit(system="Darwin", home=home, env={})
                bridges = data["localMcpBridges"]
                self.assertEqual(bridges["claudeCliMcpServerCount"], count)
                self.assertEqual(bridges["claudeCliMcpObservation"], observation)
                summary = environment_report.build_tri_state_summary({
                    "clientBoundary": {"status": "collected", "data": data}
                })
                self.assertEqual(_check_map(summary)["local_mcp_host_bridges"]["status"], status)

            assert_audit(0, "observed", "unknown")
            state.write_text('{"mcpServers":{}}', encoding="utf-8")
            assert_audit(0, "observed", "unknown")
            with mock.patch.object(pathlib.Path, "open", side_effect=PermissionError):
                assert_audit(None, "unknown", "unknown")

            for case, config in (
                ("oversized", json.dumps({"mcpServers": {"fixture": {}}, "padding": "x" * (1024 * 1024)})),
                ("malformed", '{"mcpServers":'),
                ("invalid field", '{"mcpServers":[]}'),
            ):
                with self.subTest(case=case):
                    state.write_text(config, encoding="utf-8")
                    assert_audit(None, "unknown", "unknown")

            settings.write_text('{"mcpServers":{"fixture":{"command":"python3"}}}', encoding="utf-8")
            assert_audit(None, "unknown", "gap")
            state.write_text('{}', encoding="utf-8")
            assert_audit(1, "observed", "gap")

    def test_manifest_entry_initializes_mcp_and_lists_three_tools(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        _, *args = manifest["contributes"]["mcpServers"][0]["command"]
        requests = (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "regression-test", "version": "1"},
            }},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        result = subprocess.run(
            [sys.executable, *args], cwd=PLUGIN_DIR,
            input="".join(json.dumps(request) + "\n" for request in requests),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = {reply["id"]: reply for reply in map(json.loads, result.stdout.splitlines())}
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(len(replies[2]["result"]["tools"]), 3)

    def test_windows_all_unavailable_marks_network_collector_unknown(self) -> None:
        report = {
            "platform": "Windows",
            "network": {
                "status": "collected",
                "data": {
                    "Routing": {"ActiveStore": "unavailable", "DefaultRouteCount": None, "Routes": []},
                    "Dns": {"AdapterResolvers": "unavailable", "DohAutoServers": "unavailable"},
                    "Firewall": {"ActiveStore": "unavailable", "Profiles": []},
                },
            },
            "clientBoundary": {"status": "unavailable"},
            "claudeLocalData": {"status": "unavailable"},
        }
        checks = _check_map(environment_report.build_tri_state_summary(report))
        self.assertEqual(checks["network_collector"]["status"], "unknown")
        self.assertEqual(checks["routing_and_ipv6_surface"]["status"], "unknown")
        self.assertEqual(checks["system_dns_observations"]["status"], "unknown")
        self.assertEqual(checks["firewall_and_fail_closed"]["status"], "unknown")

    def test_windows_routing_distinguishes_standard_route_from_tunnel_candidate(self) -> None:
        direct_only = {
            "Routing": {
                "ActiveStore": "observed",
                "Candidates": [
                    {
                        "AddressFamily": "IPv4",
                        "DestinationPrefix": "0.0.0.0/0",
                        "InterfaceState": "Connected",
                        "InterfaceCategory": "other",
                    }
                ],
            }
        }
        self.assertEqual(
            environment_report._evaluate_routing_check(direct_only)["status"],
            "gap",
        )

        with_tunnel = {
            "Routing": {
                "ActiveStore": "observed",
                "Candidates": [
                    {
                        "AddressFamily": "IPv4",
                        "DestinationPrefix": "0.0.0.0/1",
                        "InterfaceState": "Connected",
                        "InterfaceCategory": "tunnel_candidate",
                    }
                ],
            }
        }
        self.assertEqual(
            environment_report._evaluate_routing_check(with_tunnel)["status"],
            "pass",
        )

    def test_windows_firewall_detects_msix_outbound_allow_bypass(self) -> None:
        base_profiles = [
            {"Profile": "Domain", "Enabled": "True", "DefaultOutboundAction": "Block"},
            {"Profile": "Private", "Enabled": "True", "DefaultOutboundAction": "Block"},
            {"Profile": "Public", "Enabled": "True", "DefaultOutboundAction": "Block"},
        ]
        with_bypass = {
            "Firewall": {
                "ActiveStore": "observed",
                "Profiles": base_profiles,
                "OutboundAllowBypass": {
                    "Status": "observed",
                    "ClaudeAllowRuleCount": 1,
                    "MsixPackageAllowRuleCount": 1,
                },
            },
            "FailClosedVerified": True,
        }
        bypass_check = environment_report._evaluate_firewall_check("Windows", with_bypass)
        self.assertEqual(bypass_check["status"], "gap")
        self.assertIn("MSIX=1", bypass_check["detail"])

        clean_block = {
            "Firewall": {
                "ActiveStore": "observed",
                "Profiles": base_profiles,
                "OutboundAllowBypass": {
                    "Status": "observed",
                    "ClaudeAllowRuleCount": 0,
                    "MsixPackageAllowRuleCount": 0,
                },
            },
            "FailClosedVerified": False,
        }
        clean_check = environment_report._evaluate_firewall_check("Windows", clean_block)
        self.assertEqual(clean_check["status"], "unknown")

    def test_server_redacts_unexpected_exception_paths_and_exposes_controlled_validation(self) -> None:
        buf = io.StringIO()
        secret_path = "/Users/alice_secret_name/.claude/private_token.json"
        with mock.patch.object(sys, "stdout", buf):
            with mock.patch.object(
                server,
                "handle_tool_call",
                side_effect=PermissionError(f"Permission denied: {secret_path}"),
            ):
                server._execute_tool_call(42, "privacy_client_boundary", {})
            server._execute_tool_call(43, "privacy_web_login_triage", {"stage": "invalid_stage"})

        lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        err_text = lines[0]["result"]["content"][0]["text"]
        self.assertTrue(lines[0]["result"]["isError"])
        self.assertIn("PermissionError", err_text)
        self.assertNotIn("alice_secret_name", err_text)
        self.assertNotIn(secret_path, err_text)

        val_text = lines[1]["result"]["content"][0]["text"]
        self.assertTrue(lines[1]["result"]["isError"])
        self.assertIn("Unsupported stage filter", val_text)

    def test_tools_json_matches_server_and_modules_stay_strictly_read_only(self) -> None:
        tools_json = json.loads((PLUGIN_DIR / "tools.json").read_text(encoding="utf-8"))
        self.assertEqual(tools_json, server.TOOLS)

        for forbidden_attr in ("safe_rmtree", "copy_tree", "restore_snapshot", "write_restore_launcher"):
            self.assertFalse(hasattr(config_snapshot, forbidden_attr))
        for forbidden_attr in ("backup", "recover", "copy_file", "publish"):
            self.assertFalse(hasattr(claude_local_data, forbidden_attr))
        for forbidden_attr in ("render_html_report", "_write_text_safely"):
            self.assertFalse(hasattr(environment_report, forbidden_attr))

    def test_version_alignment_v0_1_2_and_kit_v0_4_3(self) -> None:
        source_meta = json.loads((PLUGIN_DIR / "source.json").read_text(encoding="utf-8"))
        plugin_meta = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(source_meta["version"], "0.4.3")
        self.assertEqual(environment_report.KIT_VERSION, "0.4.3")
        self.assertEqual(plugin_meta["version"], "0.1.2")
        self.assertEqual(server.SERVER_INFO["version"], "0.1.2")

    def test_windows_onedrive_synced_storage_flags_local_data_gap_and_excludes_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = pathlib.Path(temp)
            onedrive = base / "OneDrive"
            claude_dir = onedrive / ".claude"
            (claude_dir / "projects" / "demo").mkdir(parents=True)
            (claude_dir / "projects" / "demo" / "session.jsonl").write_text("{}", encoding="utf-8")
            (claude_dir / "history.jsonl").write_text("{}", encoding="utf-8")
            (claude_dir / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")

            if sys.platform == "win32":
                with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}, clear=False):
                    self.assertIsNotNone(config_snapshot.storage_problem(claude_dir))
                    full_inv = claude_local_data.audit(claude_dir, include_sessions=True)
                    no_sess = claude_local_data.audit(claude_dir, include_sessions=False)
            else:
                fake_win = r"C:\Users\alice\OneDrive\.claude"
                with mock.patch.object(sys, "platform", "win32"), \
                     mock.patch.object(config_snapshot, "_windows_drive_type", return_value=3), \
                     mock.patch.dict(os.environ, {"OneDrive": r"C:\Users\alice\OneDrive"}, clear=False):
                    self.assertIsNotNone(config_snapshot.storage_problem(pathlib.PureWindowsPath(fake_win)))
                with mock.patch.object(config_snapshot, "storage_problem", return_value="synced"):
                    full_inv = claude_local_data.audit(claude_dir, include_sessions=True)
                    no_sess = claude_local_data.audit(claude_dir, include_sessions=False)

            self.assertTrue(full_inv.get("network_or_synced_storage"))
            self.assertEqual(full_inv["files"], 3)
            self.assertTrue(no_sess.get("sessions_excluded"))
            self.assertEqual(no_sess["files"], 1)

            synced_summary = environment_report.build_tri_state_summary(
                {"claudeLocalData": {"status": "collected", "data": full_inv}}
            )
            synced_check = _check_map(synced_summary)["claude_local_data_audit"]
            self.assertEqual(synced_check["status"], "gap")
            self.assertIn("OneDrive", synced_check["detail"])
            self.assertIn("Plaintext session/history", synced_check["detail"])

            incomplete_inv = dict(full_inv, network_or_synced_storage=False, unsafe_or_unavailable=2)
            incomplete_summary = environment_report.build_tri_state_summary(
                {"claudeLocalData": {"status": "collected", "data": incomplete_inv}}
            )
            self.assertEqual(_check_map(incomplete_summary)["claude_local_data_audit"]["status"], "unknown")

    def test_cli_presence_switches_tradeoff_note_and_unreadable_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            cli_dir = home / ".claude"
            cli_dir.mkdir()

            data = audit_client_boundary.collect_boundary_audit(
                system="Linux",
                home=home,
                env={"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"},
            )
            self.assertTrue(data["cliAntiTelemetryFlags"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC_enabled"])
            self.assertIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", data["cliFalsyPresenceFlags"])
            self.assertTrue(
                any("GrowthBook feature-flag" in note and "unset" in note for note in data["boundaryNotes"])
            )
            summary = environment_report.build_tri_state_summary(
                {"clientBoundary": {"status": "collected", "data": data}}
            )
            switch_check = _check_map(summary)["cli_anti_telemetry_switches"]
            self.assertEqual(switch_check["status"], "pass")
            self.assertIn("falsy-looking", switch_check["detail"])

            (cli_dir / "settings.json").write_text("{broken", encoding="utf-8")
            broken = audit_client_boundary.collect_boundary_audit(system="Linux", home=home, env={})
            self.assertEqual(broken["cliSettingsReadState"], "unreadable")
            broken_summary = environment_report.build_tri_state_summary(
                {"clientBoundary": {"status": "collected", "data": broken}}
            )
            self.assertEqual(_check_map(broken_summary)["cli_anti_telemetry_switches"]["status"], "unknown")

    def test_macos_interface_scoped_routes_and_linux_kernel_disabled_ipv6(self) -> None:
        netstat_v6 = "\n".join([
            "Routing tables",
            "Internet6:",
            "Destination Gateway Flags Netif Expire",
            "default fe80::1%en0 UGcIg en0",
            "default fe80::2%utun4 UGc utun4",
        ])
        default_summary, _ = inspect_unix_network.mac_routes("ipv6", lambda *_a: netstat_v6)
        self.assertEqual(default_summary["forwarding_candidate_count"], 1)
        self.assertEqual(default_summary["interface_scoped_route_count"], 1)
        self.assertEqual(default_summary["candidate_interface_types"], {"tunnel_candidate": 1})

        tun_v4 = inspect_unix_network.route_summary([(True, ("tun0",))], "iproute2", {})
        disabled_v6 = {"status": "unavailable", "reason": "address_family_unsupported"}
        kernel_disabled_check = environment_report._evaluate_routing_check({
            "default_routes": {"ipv4": tun_v4, "ipv6": disabled_v6},
            "split_tunnel_routes": {"ipv6": disabled_v6},
        })
        self.assertEqual(kernel_disabled_check["status"], "pass")
        self.assertIn("disabled in the kernel", kernel_disabled_check["detail"])

    def test_no_reserved_words_or_missing_external_script_names_in_plugin_files(self) -> None:
        build_script = REPO_ROOT / "scripts" / "build.py"
        reserved = (
            "ca" + "ge",
            "gu" + "est",
            "v" + "m",
            "virtual" + " machine",
            "\u865a\u62df\u673a",
            "\u5ba2\u673a",
        )
        if build_script.is_file():
            self.assertEqual(len(reserved), 6)
        stale_scripts = ("Test-ProxyState.ps1", "Manage-WindowsKillSwitch.ps1", "Inspect-WindowsFirewall.ps1")

        for path in sorted(PLUGIN_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix in (".pyc", ".png", ".svg"):
                continue
            rel = path.relative_to(PLUGIN_DIR).as_posix()
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("\r\n", path.read_bytes().decode("utf-8"), f"CRLF found in {rel}")
            if rel != "tests/test_regressions.py":
                for script_name in stale_scripts:
                    self.assertNotIn(script_name, text, f"Stale script {script_name} referenced in {rel}")
            if rel == "plugin.json":
                data = json.loads(text)
                data.pop("engines", None)
                text = json.dumps(data, ensure_ascii=False)
            lowered = text.lower()
            words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", lowered))
            for word in reserved:
                hit = (word in lowered) if (" " in word or not word.isascii()) else (word in words)
                self.assertFalse(hit, f"{rel} contains reserved term {word!r}")


if __name__ == "__main__":
    unittest.main()
