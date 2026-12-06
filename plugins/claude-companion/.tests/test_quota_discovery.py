"""Discover the current desktop's account using only the official expected-subject query."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import desktop_quota as quota


class QuotaDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.store = self.home / "profiles"
        self.runtime = self.home / "runtime"
        self.runtime.mkdir()
        self.enterContext(patch.multiple(quota, desktop_runtime=lambda: self.runtime,
                                         account_profiles=lambda: self.store, METER=self.home / "pet/meter"))
        email = "active@example.invalid"
        (self.runtime / "account.json").write_text(json.dumps({"logged_in": True, "email": email}))
        self.subject = hashlib.sha256((email + "\n").encode()).hexdigest()
        self.named = "a" * 24
        self.calls = []
        now = int(time.time())
        self.raw = {"identity": self.subject, "observed_at": now,
                    "five_hour": {"used_percentage": 0, "resets_at": now + 900}}

    def settle(self, meter):
        deadline = time.monotonic() + 4
        while meter._worker and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(meter._worker)

    def helper(self, target, *, caches=None, switch=False):
        def invoke(command, *args):
            self.calls.append((command, *args))
            if command == "quotas":
                return caches or {}
            if args != (target, self.subject):
                return {"usage_status": "identity_changed"}
            if switch:
                (self.runtime / "account.json").write_text('{"logged_in":false}')
            return {"usage_status": "reported", "quota": self.raw}
        return patch.object(quota, "_invoke", side_effect=invoke)

    def test_unbound_cold_start_with_only_default_cli(self):
        (self.home / ".claude").mkdir()
        with self.helper("default"):
            meter = quota.DesktopQuota()
            meter.peek()
            self.settle(meter)
            self.assertEqual(self.calls, [("quotas", "default")])
            meter.refresh()
            self.settle(meter)
            self.assertEqual(meter.peek()["fiveHour"]["remainingPercent"], 100)
            self.assertEqual(meter.peek()["source"], "desktop-account-live")
            meter.refresh()
            self.assertEqual(self.calls.count(("usage", "default", self.subject)), 1)
        self.assertFalse(self.store.exists())

    def test_expired_cache_skips_wrong_and_missing_logins(self):
        (self.home / ".claude").mkdir()
        (self.store / self.named / "config").mkdir(parents=True)
        missing = self.store / ("0" * 24)
        missing.mkdir()
        (self.store / ("1" * 24)).symlink_to(self.store / self.named, target_is_directory=True)
        stale = {**self.raw, "five_hour": {"used_percentage": 100, "resets_at": 1}}
        with self.helper(self.named, caches={self.named: stale}):
            meter = quota.DesktopQuota()
            meter.refresh()
            self.settle(meter)
            self.assertEqual(meter.peek()["fiveHour"]["remainingPercent"], 100)
        self.assertEqual([call[1:] for call in self.calls if call[0] == "usage"],
                         [("default", self.subject), (self.named, self.subject)])
        self.assertFalse((missing / "config").exists())

    def test_missing_or_changed_identity_produces_no_reading(self):
        (self.store / self.named / "config").mkdir(parents=True)
        for target, switch in (("other", False), (self.named, True)):
            with self.subTest(target=target), self.helper(target, switch=switch):
                meter = quota.DesktopQuota()
                meter.refresh()
                self.settle(meter)
                self.assertIsNone(meter.peek())
                self.assertIsNone(quota.read_cached_account_quota())


if __name__ == "__main__":
    unittest.main()
