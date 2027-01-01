"""Run with python3 -B -m unittest scripts.test_xray_import. No real profiles or CLI."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "plugins/xray-import/server.py"
spec = importlib.util.spec_from_file_location("xray_import", path)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
TICKET = "123456789abc"
NODE = {"name": "Xray #1", "type": "http", "server": "host.example.test",
        "port": 443, "username": "mock-user", "password": "mock-password"}


def call(name, **args):
    return {"method": "tools/call", "params": {"name": name, "arguments": args}}


class TestImport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "config.json"
        self.config.write_text("{}")
        self.cli = Path(tmp.name) / "cage"
        self.ops = []
        self.before = dict(sources=[], selected="original", core_available=True)
        self.source = dict(name="Xray " + TICKET, id="source", remote=False, skipped=None,
                           nodes=[dict(id="node", **NODE)])
        self.job = {"proxy_import": {"source_id": "source", "imported": 1, "skipped": 0}}
        self.status = "completed"
        self.reported = str(self.config)
        self.operations = ["proxy.status", "proxy.import"]
        self.proxies = [NODE]

    def cli_run(self, argv, **options):
        self.assertEqual(argv[:2], [str(self.cli), "agent"])
        self.assertTrue(options["timeout"] <= 34)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertNotIn("mock", str(argv))
        self.assertEqual(argv[argv.index("--config") + 1], str(self.config))
        status = "completed"
        if argv[2] == "capabilities":
            data = {"operations": [{"name": k} for k in self.operations]}
        else:
            self.assertEqual(argv[2:3] + argv[4:6], ["call", "--scope", "local"])
            self.ops.append(argv[3])
            if argv[3] == "proxy.status":
                data = dict(self.before)
                if "proxy.import" in self.ops and self.source:
                    data["sources"] = [self.source]
            else:
                self.assertEqual(argv[3], "proxy.import")
                self.assertEqual(argv[-4:], ["--input", "-", "--wait", "30s"])
                body = json.loads(options["input"])
                self.assertEqual(set(body), {"content", "name"})
                self.content = body["content"]
                self.assertEqual(json.loads(self.content), {"proxies": self.proxies})
                self.assertEqual(body["name"], "Xray " + TICKET)
                if self.status == "timeout":
                    raise subprocess.TimeoutExpired(argv, 30)
                status, data = self.status, self.job
        out = dict(status=status, protocol=1, config_path=self.reported, data=data,
                   error={"message": "mock-password", "code": "job_failed"})
        return subprocess.CompletedProcess(argv, int(status != "completed"), json.dumps(out).encode())

    def exchange(self, *requests):
        raw = "\n".join(json.dumps(dict(r, id=i + 1)) for i, r in enumerate(requests))
        inp = io.TextIOWrapper(io.BytesIO(raw.encode()))
        with patch.object(bridge, "CONFIG", self.config), patch.object(bridge, "executable", return_value=self.cli), \
                patch.object(subprocess, "run", side_effect=self.cli_run), patch.object(bridge.secrets, "token_hex", return_value=TICKET), \
                patch.object(sys, "stdin", inp), patch.object(sys, "stdout", new_callable=io.StringIO) as stdout:
            bridge.main()
        result = stdout.getvalue()
        self.assertNotIn("mock-", result)
        self.assertNotIn("example.test", result)
        self.assertNotIn(str(self.config), result)
        return [json.loads(line)["result"] for line in result.splitlines()]

    def run_import(self):
        return self.exchange(call("prepare_xray"), call("import_xray", request=TICKET, proxies=self.proxies))[1]

    def test_page_only_and_no_unconfirmed_or_replayed_write(self):
        submit = call("import_xray", request=TICKET, proxies=self.proxies)
        listing, unconfirmed, prepared, imported, replay = self.exchange(
            {"method": "tools/list"}, submit, call("prepare_xray"), submit, submit)
        self.assertEqual([t["_meta"]["ui"]["visibility"] for t in listing["tools"]], [["app"], ["app"]])
        self.assertEqual(unconfirmed["structuredContent"]["state"], "unknown")
        self.assertEqual(prepared["structuredContent"]["request"], TICKET)
        self.assertEqual(imported["structuredContent"], {"state": "done", "imported": 1, "skipped": []})
        self.assertEqual(replay["structuredContent"]["state"], "review")
        self.assertEqual(self.ops.count("proxy.import"), 1)
        self.ops.clear()
        self.exchange(submit)
        self.assertNotIn("proxy.import", self.ops)

    def test_credentials_keep_unicode_line_breaks_escaped_for_yaml(self):
        self.proxies = [dict(NODE, password="mock-\u0085中文𠮷\\u0085\u2028\u2029end")]
        self.assertEqual(self.run_import()["structuredContent"]["state"], "done")
        self.assertEqual(len(self.content.splitlines()), 1)

    def test_partial_result_uses_verified_source_indexes(self):
        self.proxies.append(dict(NODE, name="Xray #3"))
        self.source["skipped"] = [{"index": 2, "reason": "mock-password"}]
        self.job["proxy_import"]["skipped"] = 1
        self.assertEqual(self.run_import()["structuredContent"], {"state": "done", "imported": 1, "skipped": [2]})
        self.assertEqual(self.ops, ["proxy.status", "proxy.import", "proxy.status"])

    def test_configuration_and_cli_preflight(self):
        self.reported = "different-profile"
        self.assertTrue(self.run_import()["isError"])
        self.reported = str(self.config)
        self.operations.remove("proxy.import")
        self.assertTrue(self.run_import()["isError"])
        self.operations.append("proxy.import")
        self.before["core_available"] = False
        self.assertEqual(self.run_import()["structuredContent"]["state"], "unavailable")
        self.assertNotIn("proxy.import", self.ops)

    def test_only_closed_node_fields_are_accepted(self):
        self.proxies = [dict(NODE, url="https://invalid.example.test")]
        self.assertTrue(self.run_import()["isError"])
        self.assertEqual(self.ops, [])

    def test_failure_after_persistence_and_uncertain_outcomes(self):
        self.status = "error"
        self.assertEqual(self.run_import()["structuredContent"]["state"], "review")
        self.source = None
        self.assertEqual(self.run_import()["structuredContent"]["state"], "rejected")
        self.status = "timeout"
        self.assertEqual(self.run_import()["structuredContent"]["state"], "unknown")
        self.assertEqual(self.ops.count("proxy.import"), 3)

    def test_disagreeing_receipt_or_changed_node_never_shows_success(self):
        self.job["proxy_import"]["source_id"] = "different"
        self.assertEqual(self.run_import()["structuredContent"]["state"], "review")
        self.source["nodes"][0]["port"] = 1080
        self.assertEqual(self.run_import()["structuredContent"]["state"], "unknown")
