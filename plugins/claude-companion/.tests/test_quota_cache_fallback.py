"""Exercise the official guest quota cache with isolated accounts and no network."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop_quota as quota
import guest_paths


def write_fixture_helper(helper, runtime):
    """Mirror Cage's lookup order and return the normalized official usage shape."""
    runtime.parent.mkdir(parents=True, exist_ok=True)
    runtime.write_text('from pathlib import Path\nroot = Path.home()\n')
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("""#!/usr/bin/python3
import json, runpy, sys
from pathlib import Path
base = Path(__file__).resolve().parent
runtime = base / 'client_runtime.py'
if not runtime.exists():
    runtime = base.parent / 'client_runtime.py'
home = runpy.run_path(str(runtime))['root']
print(json.dumps({} if sys.argv[1] == 'quotas' else json.loads((home/'report.json').read_text())))
""")
    helper.chmod(0o700)


class QuotaCacheFallbackTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = self.root / "desktop-session"
        runtime.mkdir()
        email = "desktop@example.invalid"
        self.subject = hashlib.sha256((email + "\n").encode()).hexdigest()
        (runtime / "account.json").write_text(json.dumps({"logged_in": True, "email": email}))
        self.scope_file = runtime / "account-scope"
        self.scope_file.write_text("v1 active default " + self.subject)
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        helper = self.root / "claude-account"
        helper.write_text("#!/bin/sh\nexit 1\n")
        helper.chmod(0o700)
        self.enterContext(patch.multiple(guest_paths, HELPER=helper, DESKTOP=runtime))
        self.enterContext(patch.object(quota, "METER", self.root / "state/meter.json"))
        self.profiles = guest_paths.account_profiles()
        self.profiles.mkdir(mode=0o700, parents=True)
        self.cache = self.profiles / "default/quota.json"
        self.now = int(time.time())
        self.raw = {"identity": self.subject, "observed_at": self.now - 20,
                    "five_hour": {"used_percentage": 43.5, "resets_at": self.now + 300},
                    "seven_day": {"used_percentage": 17, "resets_at": self.now + 600,
                                  "observed_at": self.now - 30}}

    def write_cache(self, raw, path=None):
        path = path or self.cache
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(raw))
        path.chmod(0o600)
        return path

    def refresh(self, helper=None):
        meter = quota.DesktopQuota()
        mock_helper = patch.object(quota, "_invoke", side_effect=helper) if helper else nullcontext()
        with mock_helper:
            meter.refresh()
            deadline = time.monotonic() + 3
            while meter._worker and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertFalse(meter._worker, "quota refresh worker did not finish")
            return meter.peek()

    def test_failed_helper_uses_matching_cache_with_original_timestamps(self):
        self.write_cache(self.raw)
        original = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
        result = self.refresh()
        self.assertEqual(result["source"], "desktop-account-cache")
        self.assertEqual(result["fiveHour"]["remainingPercent"], 56.5)
        self.assertEqual(result["sevenDay"]["remainingPercent"], 83)
        self.assertEqual(result["fiveHour"]["observedAt"], quota._iso(self.now - 20))
        self.assertEqual(result["sevenDay"]["observedAt"], quota._iso(self.now - 30))
        self.assertEqual((self.cache.read_bytes(), self.cache.stat().st_mtime_ns), original)
        self.assertNotIn(self.subject, json.dumps(result))

    def test_unsupported_expired_and_foreign_readings(self):
        self.write_cache({**self.raw, "identity": "c" * 64})
        self.assertIsNone(self.refresh())
        self.write_cache({**self.raw, "five_hour": {"used_percentage": 0, "resets_at": self.now - 1}})
        result = self.refresh()
        self.assertIsNone(result["fiveHour"])
        self.assertEqual(result["sevenDay"]["remainingPercent"], 83)
        self.write_cache({**self.raw, "five_hour": {"resets_at": self.now + 300}, "seven_day": None})
        self.assertIsNone(self.refresh())

    def test_unbound_desktop_finds_matching_named_profile(self):
        self.scope_file.unlink()
        self.write_cache({**self.raw, "identity": "c" * 64})
        self.write_cache(self.raw, self.profiles / ("a" * 24) / "quota.json")
        result = self.refresh()
        self.assertEqual(result["fiveHour"]["remainingPercent"], 56.5)
        self.assertEqual(result["source"], "desktop-account-cache")

    def test_zero_usage_without_reset_expires_at_each_windows_own_age(self):
        now = self.now
        for age, five_hour, seven_day in ((0, 100, 100), (5 * 3600 - 1, 100, 100),
                                         (5 * 3600, None, 100), (7 * 86400, None, None)):
            with self.subTest(age=age), patch.object(quota.time, "time", return_value=now):
                self.write_cache({"identity": self.subject, "observed_at": now - age,
                                  "five_hour": {"used_percentage": 0, "resets_at": 0},
                                  "seven_day": {"used_percentage": 0, "resets_at": 0, "observed_at": now - age}})
                result = self.refresh()
                if five_hour is None and seven_day is None:
                    self.assertIsNone(result)
                    continue
                self.assertEqual(result["source"], "desktop-account-cache")
                for key, expected in (("fiveHour", five_hour), ("sevenDay", seven_day)):
                    if expected is None:
                        self.assertIsNone(result[key])
                    else:
                        self.assertEqual(result[key]["remainingPercent"], expected)
                        self.assertIsNone(result[key]["resetsAt"])
        self.write_cache({"identity": self.subject, "observed_at": now,
                          "five_hour": {"used_percentage": 0, "resets_at": 0, "observed_at": now - 18001},
                          "seven_day": {"used_percentage": 0, "resets_at": 0}})
        result = self.refresh()
        self.assertIsNone(result["fiveHour"])
        self.assertEqual(result["sevenDay"]["remainingPercent"], 100)

    def test_regular_and_misplaced_helper_report_zero_without_a_reset(self):
        helper = self.root / "usr/local/libexec/claude-account"
        for misplaced in (False, True):
            with self.subTest(misplaced=misplaced):
                dependency = (helper.parent.parent / "bin" if misplaced else helper.parent) / "client_runtime.py"
                write_fixture_helper(helper, dependency)
                with (patch.object(guest_paths, "HELPER", helper),
                      patch.object(quota.time, "time", return_value=self.now),
                      patch.object(guest_paths, "_copy_system_script", side_effect=shutil.copyfile) as copied):
                    self.write_cache({"identity": self.subject, "observed_at": self.now,
                                      "five_hour": {"used_percentage": 42, "resets_at": self.now + 500}})
                    def report(windows, status):
                        now = int(time.time())
                        raw = {"identity": self.subject, "observed_at": now, **windows}
                        (self.root / "report.json").write_text(json.dumps({"usage_status": status, "quota": raw}))
                        return self.refresh()
                    weekly = {"seven_day": {"used_percentage": 17, "resets_at": self.now + 3600}}
                    both = {**weekly, "five_hour": {"used_percentage": 0, "resets_at": 0}}
                    result = report(both, "reported")
                    self.assertEqual(result["source"], "desktop-account-live")
                    self.assertEqual(result["fiveHour"]["remainingPercent"], 100)
                    self.assertIsNone(result["fiveHour"]["resetsAt"])
                    self.assertEqual(result["sevenDay"]["remainingPercent"], 83)
                    result = report(weekly, "partial")
                    self.assertIsNone(result["fiveHour"])
                    self.assertEqual(result["sevenDay"]["remainingPercent"], 83)
                    self.assertIsNone(report({}, "unavailable"))
                    self.assertEqual(bool(copied.call_count), misplaced)
                dependency.unlink()

    def test_only_current_namespace_and_regular_private_cache_are_used(self):
        previous = self.write_cache(self.raw, self.root / ".local/share/cage/claude-accounts/default/quota.json")
        self.assertIsNone(self.refresh())
        self.cache.parent.mkdir(mode=0o700, parents=True)
        self.cache.symlink_to(previous)
        self.assertIsNone(self.refresh())
        self.cache.unlink()
        os.link(previous, self.cache)
        self.assertIsNone(self.refresh())
        self.cache.unlink()
        self.cache.parent.rmdir()
        self.cache.parent.symlink_to(previous.parent, target_is_directory=True)
        self.assertIsNone(self.refresh())
        self.cache.parent.unlink()
        self.profiles.rmdir()
        self.profiles.symlink_to(previous.parent.parent, target_is_directory=True)
        self.assertIsNone(self.refresh())

    def test_successful_helper_remains_authoritative(self):
        self.write_cache(self.raw)
        self.assertIsNone(self.refresh(lambda *_: {}))
        calls = []

        def helper(command, *args):
            calls.append((command, *args))
            live = {"identity": self.subject, "observed_at": int(time.time()),
                    "seven_day": {"used_percentage": 5, "resets_at": self.now + 600}}
            return {"default": live} if command == "quotas" else {"usage_status": "reported", "quota": live}

        result = self.refresh(helper)
        self.assertEqual(calls, [("quotas", "default"), ("usage", "default", self.subject)])
        self.assertEqual(result["source"], "desktop-account-live")
        self.assertIsNone(result["fiveHour"])
        self.assertEqual(result["sevenDay"]["remainingPercent"], 95)


if __name__ == "__main__":
    unittest.main()
