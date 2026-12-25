from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(PLUGIN_DIR))

import server


class ToolVisibilityTests(unittest.TestCase):
    def test_detailed_tools_are_app_only_in_both_declarations(self) -> None:
        declared = json.loads((PLUGIN_DIR / "tools.json").read_text(encoding="utf-8"))
        self.assertEqual(declared, server.TOOLS)
        for tool in declared:
            expected = ["model", "app"] if tool["name"] == "privacy_web_login_triage" else ["app"]
            self.assertEqual(tool["_meta"]["ui"]["visibility"], expected, tool["name"])

    def test_stateless_triage_does_not_collect_host_data(self) -> None:
        from unittest.mock import patch

        with (
            patch.object(server.environment_report, "build_report", side_effect=AssertionError("collection")),
            patch.object(server.audit_client_boundary, "collect_boundary_audit", side_effect=AssertionError("collection")),
        ):
            result = server.handle_tool_call("privacy_web_login_triage", {"stage": "all"})
        self.assertEqual(len(result["stages"]), 3)


if __name__ == "__main__":
    unittest.main()
