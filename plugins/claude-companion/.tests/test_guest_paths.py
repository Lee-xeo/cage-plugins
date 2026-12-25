"""Linux regression tests for Cage 0.2.4 and 0.2.5 guest layouts; no running Cage required."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop_quota
import guest_paths as paths


class GuestPathsTest(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.old = self.root / "cage-desktop"
        self.new = self.root / "desktop-session"
        stack.enter_context(patch.multiple(paths, OLD_DESKTOP=self.old, DESKTOP=self.new,
            OLD_AUDIO=self.root / "old.sock", AUDIO=self.root / "new.sock",
            OLD_HELPER=self.root / "old-helper", HELPER=self.root / "new-helper"))
        stack.enter_context(patch.multiple(desktop_quota, OLD_DESKTOP=self.old, METER=self.root / "meter"))

    def test_authoritative_directory_and_migration_alias(self):
        self.assertIsNone(paths.desktop_runtime())
        self.old.mkdir()
        (self.old / "account.json").write_text('{"logged_in":true,"email":"old@example.invalid"}')
        self.assertEqual(paths.desktop_runtime(), self.old)
        self.new.symlink_to(self.old)
        self.assertEqual(paths.desktop_runtime(), self.old)
        self.assertIsNotNone(desktop_quota._scope())
        self.new.unlink()
        self.new.mkdir()
        self.assertEqual(paths.desktop_runtime(), self.new)
        self.assertIsNone(desktop_quota._scope())
        self.assertIsNone(desktop_quota.identity_generation())
        self.new.rmdir()
        self.new.symlink_to(self.root)
        self.assertIsNone(paths.desktop_runtime())

    def test_cached_account_is_bound_to_layout_across_migration(self):
        self.old.mkdir()
        old_info = self.old / "account.json"
        old_info.write_text('{"logged_in":true,"email":"same@example.invalid"}')
        scope = desktop_quota._scope()
        _, stamp = desktop_quota.identity_generation()
        now = int(time.time())
        summary = desktop_quota._summary({"identity":scope[1],
            "seven_day":{"used_percentage":12, "observed_at":now,"resets_at":now+3600}}, scope[1])
        desktop_quota._publish_meter(self.old, scope, stamp, summary)
        self.assertEqual(desktop_quota.read_cached_account_quota()["sevenDay"]["remainingPercent"], 88)
        legacy = json.loads(desktop_quota.METER.read_text())
        del legacy["accountRuntime"]
        desktop_quota.METER.write_text(json.dumps(legacy))
        self.assertIsNotNone(desktop_quota.read_cached_account_quota())

        self.new.mkdir()
        new_info = self.new / "account.json"
        new_info.write_bytes(old_info.read_bytes())
        os.utime(new_info, ns=(old_info.stat().st_atime_ns, old_info.stat().st_mtime_ns))
        self.assertEqual(desktop_quota.identity_generation(), (str(self.new), stamp))
        self.assertIsNone(desktop_quota.read_cached_account_quota())
        desktop_quota._publish_meter(self.old, scope, stamp, summary)
        self.assertIsNone(desktop_quota.read_cached_account_quota())
        desktop_quota._publish_meter(self.new, scope, stamp, summary)
        published = desktop_quota.read_cached_account_quota()
        self.assertEqual(published["sevenDay"]["remainingPercent"], 88)
        self.assertNotIn("accountRuntime", published)

    def test_helper_and_profile_directory_match(self):
        paths.OLD_HELPER.touch(mode=0o755)
        self.assertEqual(paths.account_helper(), paths.OLD_HELPER)
        self.assertEqual(paths.account_profiles(), Path.home() / ".local/share/cage/claude-accounts")
        paths.HELPER.touch(mode=0o755)
        self.assertEqual(paths.account_helper(), paths.HELPER)
        self.assertEqual(paths.account_profiles(), Path.home() / ".local/share/workbench/claude-accounts")
        paths.OLD_HELPER.unlink()
        self.assertEqual(paths.account_helper(), paths.HELPER)

    def test_pulse_prefers_environment_then_current_socket_then_legacy(self):
        with patch.dict(os.environ, PULSE_SERVER=""):
            self.assertEqual(paths.audio_server_args(), [])
            for route in (paths.OLD_AUDIO, paths.AUDIO):
                server = self.enterContext(socket.socket(socket.AF_UNIX))
                server.bind(str(route))
                self.assertEqual(paths.audio_server_args(), ["--server=unix:" + str(route)])
            with patch.dict(os.environ, PULSE_SERVER="unix:/custom"):
                self.assertEqual(paths.audio_server_args(), [])


if __name__ == "__main__":
    unittest.main()
