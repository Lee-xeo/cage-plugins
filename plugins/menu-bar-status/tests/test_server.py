"""Offline tests for server.py: no menu bar app is started and no process is
looked up or signalled. The commands the server would run (pgrep, pkill,
codesign, open) are answered by a stand-in, and every path is in a temporary
folder, so these run on any system.

    python3 -m unittest discover -s plugins/menu-bar-status/tests
"""
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


def done(returncode, stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)


class Host:
    """Stands in for the computer: whether the app runs, and how commands end."""

    def __init__(self):
        self.running = False
        self.calls = []
        self.ignores_quit = False   # stays up after a plain pkill
        self.unkillable = False     # stays up after pkill -9 too
        self.signature_valid = True
        self.can_sign = True
        self.can_open = True
        self.starts_when_opened = True
        self.pgrep_fails = False

    def run(self, *command):
        self.calls.append(command)
        tool = os.path.basename(command[0])
        if tool == "pgrep":
            if self.pgrep_fails:
                return None
            return done(0 if self.running else 1)
        if tool == "pkill":
            forced = "-9" in command
            if not self.unkillable and (forced or not self.ignores_quit):
                self.running = False
            return done(0)
        if tool == "codesign":
            if "--verify" in command:
                return done(0 if self.signature_valid else 1)
            return done(0) if self.can_sign else done(1, command[-1] + ": cannot be signed")
        if tool == "open":
            if not self.can_open:
                return done(1, "The file " + command[-1] + " could not be opened.")
            self.running = self.starts_when_opened
            return done(0)
        raise AssertionError("unexpected command: " + repr(command))

    def ran(self, tool):
        return [call for call in self.calls if os.path.basename(call[0]) == tool]


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Shaped like a real install, to prove that neither the folder
        # names nor the home folder reach what a tool returns.
        self.home = os.path.join(self.temp.name, "Users", "somebody")
        plugin = os.path.join(self.home, ".claude-cage", "plugins", "menu-bar-status")
        self.bundled = os.path.join(plugin, "app", "CageBar.app")
        self.install_dir = os.path.join(self.home, "Library", "Application Support", "CageBar")
        self.installed = os.path.join(self.install_dir, "CageBar.app")
        self.write_bundle(binary=b"build one", icon=b"icon one")

        self.host = Host()
        self.clock = 0.0
        patches = [
            mock.patch.object(server, "BUNDLED", self.bundled),
            mock.patch.object(server, "INSTALL_DIR", self.install_dir),
            mock.patch.object(server, "INSTALLED", self.installed),
            mock.patch.object(server, "RECEIPT", os.path.join(self.install_dir, "installed.json")),
            mock.patch.object(server, "run", self.host.run),
            mock.patch.object(server.sys, "platform", "darwin"),
            mock.patch.object(server.os, "getuid", create=True, return_value=501),
            mock.patch.object(server.time, "monotonic", lambda: self.clock),
            mock.patch.object(server.time, "sleep", self.sleep),
            mock.patch.object(server.sys, "stderr", io.StringIO()),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def sleep(self, seconds):
        self.clock += seconds

    def write_bundle(self, binary, icon):
        files = {
            os.path.join("Contents", "MacOS", "CageBar"): binary,
            os.path.join("Contents", "Info.plist"): b"<plist/>",
            os.path.join("Contents", "Resources", "MenuBarIcon.png"): icon,
            os.path.join("Contents", "_CodeSignature", "CodeResources"): b"seal of " + binary + icon,
        }
        for relative, contents in files.items():
            path = os.path.join(self.bundled, relative)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as handle:
                handle.write(contents)

    def installed_file(self, *parts):
        with open(os.path.join(self.installed, *parts), "rb") as handle:
            return handle.read()

    def call(self, tool):
        reply = server.reply_to(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}))
        result = reply["result"]
        return result["content"][0]["text"], result.get("isError", False)

    def assert_says_nothing_private(self, text):
        self.assertNotIn(self.temp.name, text)
        self.assertNotIn("somebody", text)
        self.assertNotIn("/", text)
        self.assertNotIn("cage", text.lower())

    # --- JSON-RPC ---------------------------------------------------------

    def test_a_line_that_is_not_json_gets_a_parse_error(self):
        for line in ("{", "not json", '{"id": 1,', "\x00"):
            reply = server.reply_to(line)
            self.assertEqual(reply["error"]["code"], -32700)
            self.assertIsNone(reply["id"])

    def test_json_that_is_not_an_object_is_an_invalid_request(self):
        for line in ("[]", '[{"id": 1, "method": "ping"}]', "7", '"ping"', "null", "true"):
            self.assertEqual(server.reply_to(line)["error"]["code"], -32600)

    def test_a_notification_gets_no_reply(self):
        self.assertIsNone(server.reply_to('{"jsonrpc": "2.0", "method": "notifications/initialized"}'))

    def test_params_of_the_wrong_kind_do_not_break_a_request(self):
        for params in ([], [1, 2], 5, "text", None, True):
            reply = server.reply_to(json.dumps({"id": 2, "method": "tools/list", "params": params}))
            self.assertEqual(len(reply["result"]["tools"]), 3)
            reply = server.reply_to(json.dumps({"id": 3, "method": "tools/call", "params": params}))
            self.assertTrue(reply["result"]["isError"])

    def test_a_tool_name_of_the_wrong_kind_is_an_unknown_tool(self):
        for name in (None, 5, ["show_menu_bar_icon"], {"a": 1}, "", "no_such_tool"):
            reply = server.reply_to(json.dumps({"id": 4, "method": "tools/call", "params": {"name": name}}))
            self.assertTrue(reply["result"]["isError"])
            self.assertEqual(reply["result"]["content"][0]["text"], "unknown tool")
        self.assertEqual(self.host.calls, [])

    def test_an_unknown_method_is_reported(self):
        for method in ("resources/list", None, 5, ["ping"]):
            reply = server.reply_to(json.dumps({"id": 5, "method": method}))
            self.assertEqual(reply["error"]["code"], -32601)

    def test_initialize_survives_an_odd_protocol_version(self):
        reply = server.reply_to(json.dumps({"id": 6, "method": "initialize", "params": {"protocolVersion": 3}}))
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(reply["result"]["serverInfo"]["version"], server.VERSION)

    def test_an_id_that_is_an_object_is_an_invalid_request(self):
        self.assertEqual(server.reply_to('{"id": {"a": 1}, "method": "ping"}')["error"]["code"], -32600)

    def test_the_server_keeps_answering_after_bad_input(self):
        lines = ["{broken", "[]", "", '{"id": 1, "method": "tools/call", "params": "x"}',
                 '{"id": 2, "method": "tools/call", "params": {"name": null}}', '{"id": 3, "method": "ping"}']
        output = io.StringIO()
        with mock.patch.object(server.sys, "stdin", io.StringIO("\n".join(lines) + "\n")), \
                mock.patch.object(server.sys, "stdout", output):
            server.main()
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(replies), 5)
        self.assertEqual(replies[-1], {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_the_version_matches_the_manifest(self):
        manifest = os.path.join(os.path.dirname(os.path.abspath(server.__file__)), "plugin.json")
        with open(manifest, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["version"], server.VERSION)

    # --- showing, installing, updating ------------------------------------

    def test_showing_installs_the_app_and_opens_it(self):
        text, is_error = self.call("show_menu_bar_icon")
        self.assertFalse(is_error)
        self.assertIn("now in the menu bar", text)
        self.assertEqual(self.installed_file("Contents", "MacOS", "CageBar"), b"build one")
        self.assertEqual(self.installed_file("Contents", "Resources", "MenuBarIcon.png"), b"icon one")
        self.assertEqual(self.host.ran("open"), [("/usr/bin/open", self.installed)])
        self.assertTrue(self.host.running)

    def test_showing_again_changes_nothing(self):
        self.call("show_menu_bar_icon")
        self.host.calls.clear()
        text, is_error = self.call("show_menu_bar_icon")
        self.assertFalse(is_error)
        self.assertIn("already", text)
        self.assertEqual(self.host.ran("open") + self.host.ran("pkill") + self.host.ran("codesign"), [])

    def test_a_stopped_app_is_reopened_without_installing_again(self):
        self.call("show_menu_bar_icon")
        self.host.running = False
        self.host.calls.clear()
        text, _ = self.call("show_menu_bar_icon")
        self.assertIn("now in the menu bar", text)
        self.assertEqual(self.host.ran("codesign"), [])
        self.assertEqual(len(self.host.ran("open")), 1)

    def test_a_running_older_build_is_replaced_when_the_plugin_is_updated(self):
        self.call("show_menu_bar_icon")
        self.write_bundle(binary=b"build two", icon=b"icon one")
        self.host.calls.clear()
        text, is_error = self.call("show_menu_bar_icon")
        self.assertFalse(is_error)
        self.assertIn("updated", text)
        self.assertEqual(len(self.host.ran("pkill")), 1)
        self.assertEqual(self.installed_file("Contents", "MacOS", "CageBar"), b"build two")
        self.assertTrue(self.host.running)

    def test_a_change_to_a_resource_alone_counts_as_an_update(self):
        self.call("show_menu_bar_icon")
        self.write_bundle(binary=b"build one", icon=b"icon two")
        text, _ = self.call("show_menu_bar_icon")
        self.assertIn("updated", text)
        self.assertEqual(self.installed_file("Contents", "Resources", "MenuBarIcon.png"), b"icon two")

    def test_an_altered_installed_copy_is_put_right(self):
        self.call("show_menu_bar_icon")
        self.host.running = False
        with open(os.path.join(self.installed, "Contents", "Resources", "MenuBarIcon.png"), "wb") as handle:
            handle.write(b"tampered")
        self.call("show_menu_bar_icon")
        self.assertEqual(self.installed_file("Contents", "Resources", "MenuBarIcon.png"), b"icon one")

    def test_a_copy_that_had_to_be_signed_is_not_installed_again_every_time(self):
        self.host.signature_valid = False
        self.call("show_menu_bar_icon")
        self.assertEqual(len([c for c in self.host.ran("codesign") if "--sign" in c]), 1)
        self.host.calls.clear()
        text, _ = self.call("show_menu_bar_icon")
        self.assertIn("already", text)
        self.assertEqual(self.host.ran("codesign"), [])

    def test_a_file_where_the_app_should_be_is_replaced(self):
        os.makedirs(self.install_dir)
        with open(self.installed, "wb") as handle:
            handle.write(b"not an app")
        text, is_error = self.call("show_menu_bar_icon")
        self.assertFalse(is_error, text)
        self.assertEqual(self.installed_file("Contents", "MacOS", "CageBar"), b"build one")

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symbolic links")
    def test_a_link_where_the_app_should_be_is_replaced_not_followed(self):
        elsewhere = os.path.join(self.temp.name, "elsewhere")
        os.makedirs(os.path.join(elsewhere, "Contents"))
        with open(os.path.join(elsewhere, "Contents", "keep.txt"), "wb") as handle:
            handle.write(b"keep")
        os.makedirs(self.install_dir)
        try:
            os.symlink(elsewhere, self.installed)
        except OSError:
            self.skipTest("this system does not let the test make links")
        text, is_error = self.call("show_menu_bar_icon")
        self.assertFalse(is_error, text)
        self.assertFalse(os.path.islink(self.installed))
        self.assertTrue(os.path.isfile(os.path.join(elsewhere, "Contents", "keep.txt")))

    def test_an_app_that_does_not_start_is_reported(self):
        self.host.starts_when_opened = False
        text, is_error = self.call("show_menu_bar_icon")
        self.assertTrue(is_error)
        self.assertIn("did not start", text)

    # --- hiding -----------------------------------------------------------

    def test_hiding_quits_the_app_and_confirms_it_is_gone(self):
        self.host.running = True
        text, is_error = self.call("hide_menu_bar_icon")
        self.assertFalse(is_error)
        self.assertIn("removed", text)
        self.assertFalse(self.host.running)

    def test_hiding_when_nothing_runs_signals_nothing(self):
        text, _ = self.call("hide_menu_bar_icon")
        self.assertIn("was not", text)
        self.assertEqual(self.host.ran("pkill"), [])

    def test_an_app_that_ignores_the_request_is_forced_to_quit(self):
        self.host.running = True
        self.host.ignores_quit = True
        text, is_error = self.call("hide_menu_bar_icon")
        self.assertFalse(is_error)
        self.assertTrue(any("-9" in call for call in self.host.ran("pkill")))
        self.assertFalse(self.host.running)

    def test_an_app_that_will_not_quit_is_reported_and_not_waited_on_for_ever(self):
        self.host.running = True
        self.host.unkillable = True
        text, is_error = self.call("hide_menu_bar_icon")
        self.assertTrue(is_error)
        self.assertIn("did not quit", text)
        self.assertLess(self.clock, 10)

    def test_only_this_users_processes_are_looked_up_and_signalled(self):
        self.host.running = True
        self.call("menu_bar_icon_status")
        self.call("hide_menu_bar_icon")
        for call in self.host.ran("pgrep") + self.host.ran("pkill"):
            self.assertEqual(call[1:3], ("-u", "501"))
            self.assertEqual(call[-2:], ("-x", "CageBar"))

    def test_status_reports_both_ways(self):
        self.assertIn("is not in", self.call("menu_bar_icon_status")[0])
        self.host.running = True
        self.assertIn("is in", self.call("menu_bar_icon_status")[0])

    # --- nothing private in what a tool returns ---------------------------

    def test_a_missing_bundled_app_is_reported_without_its_path(self):
        os.remove(os.path.join(self.bundled, "Contents", "MacOS", "CageBar"))
        text, is_error = self.call("show_menu_bar_icon")
        self.assertTrue(is_error)
        self.assert_says_nothing_private(text)
        self.assertEqual(self.host.calls, [])

    def test_a_failed_copy_is_reported_without_its_path(self):
        os.makedirs(os.path.dirname(self.install_dir))
        with open(self.install_dir, "wb") as handle:  # a file where the folder must go
            handle.write(b"in the way")
        text, is_error = self.call("show_menu_bar_icon")
        self.assertTrue(is_error)
        self.assert_says_nothing_private(text)

    def test_a_failed_signing_is_reported_without_what_the_tool_printed(self):
        self.host.signature_valid = False
        self.host.can_sign = False
        text, is_error = self.call("show_menu_bar_icon")
        self.assertTrue(is_error)
        self.assert_says_nothing_private(text)

    def test_a_failed_open_is_reported_without_what_the_tool_printed(self):
        self.host.can_open = False
        text, is_error = self.call("show_menu_bar_icon")
        self.assertTrue(is_error)
        self.assert_says_nothing_private(text)

    def test_a_failed_lookup_is_reported_not_taken_for_not_running(self):
        self.host.pgrep_fails = True
        for tool in ("menu_bar_icon_status", "show_menu_bar_icon", "hide_menu_bar_icon"):
            text, is_error = self.call(tool)
            self.assertTrue(is_error, tool)
            self.assert_says_nothing_private(text)
        self.assertEqual(self.host.ran("open") + self.host.ran("pkill"), [])

    def test_an_unforeseen_error_is_reported_in_general_words(self):
        def explode(*command):
            raise RuntimeError("secret at " + self.home)
        with mock.patch.object(server, "run", explode):
            text, is_error = self.call("menu_bar_icon_status")
        self.assertTrue(is_error)
        self.assert_says_nothing_private(text)

    def test_every_successful_message_is_free_of_private_words(self):
        messages = [self.call("show_menu_bar_icon")[0], self.call("show_menu_bar_icon")[0],
                    self.call("menu_bar_icon_status")[0], self.call("hide_menu_bar_icon")[0],
                    self.call("hide_menu_bar_icon")[0], self.call("menu_bar_icon_status")[0]]
        for text in messages:
            self.assert_says_nothing_private(text)


if __name__ == "__main__":
    unittest.main()
