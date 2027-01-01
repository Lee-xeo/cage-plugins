"""Run with python3 -m unittest scripts.test_node_locale. No workbench required."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

SOURCE = Path(__file__).resolve().parents[1] / "plugins" / "node-locale" / "server.py"
TARGET = "b" * 24
US = dict(timezone="America/Los_Angeles", locale="en_US.UTF-8", browser_language="en-US")


class NodeLocaleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location("node_locale", SOURCE)
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.plugin.PROFILE = Path(tmp.name)
        self.plugin.STORE = Path(tmp.name) / "node-locale.json"
        self.plugin.CONFIG = Path(tmp.name) / "config.json"
        self.plugin.CONFIG.write_text("{}")
        self.state = dict(running=False, busy=False, paused=True, active=True, core=False,
                          selected="a" * 24, chain=False, settings={"timezone": "Asia/Singapore"},
                          nodes={TARGET: dict(label="US", blocked=False, relay=False)})
        host = Mock()
        self.plugin.Workbench = lambda: host
        host.snapshot.side_effect = lambda: deepcopy(self.state)
        host.call.side_effect = self.command
        self.writes = []
        self.pause = False
        self.request("save", node_id=TARGET, **US)
        self.ticket = self.request("preview", node_id=TARGET)["ticket"]

    def request(self, action, **args):
        return self.plugin.call("node_locale_" + action, args)

    def command(self, name, body=None):
        if name == "proxy.status":
            return self.state
        if name == "settings.get":
            return self.state["settings"]
        if body and body.get("dry_run"):
            return {}
        self.writes.append(name)
        if name == "proxy.select":
            self.state.update(selected=body["node_id"], core=True, paused=self.pause)
            return {}
        raise self.plugin.Failure("pending")

    def test_save_cancel_and_replay_do_not_write(self):
        self.request("apply", ticket=self.ticket, confirmed=False)
        with self.assertRaises(self.plugin.Failure):
            self.request("apply", ticket=self.ticket, confirmed=True)
        self.assertEqual(self.writes, [])

    def test_start_during_confirmation_aborts(self):
        self.state["running"] = True
        with self.assertRaises(self.plugin.Failure):
            self.request("apply", ticket=self.ticket, confirmed=True)
        self.assertEqual(self.writes, [])

    def test_new_pause_after_switch_stops_before_settings(self):
        self.pause = True
        with self.assertRaises(self.plugin.Failure) as error:
            self.request("apply", ticket=self.ticket, confirmed=True)
        self.assertIn("noPatch", error.exception.args)
        self.assertEqual(self.writes, ["proxy.select"])

    def test_uncertain_settings_result_does_not_revert_or_retry(self):
        with self.assertRaises(self.plugin.Failure) as error:
            self.request("apply", ticket=self.ticket, confirmed=True)
        self.assertIn("pending", error.exception.args)
        self.assertIn("targetYes", error.exception.args)
        self.assertIn("regionNo", error.exception.args)
        with self.assertRaises(self.plugin.Failure):
            self.request("apply", ticket=self.ticket, confirmed=True)
        self.assertEqual(self.writes, ["proxy.select", "settings.patch"])
