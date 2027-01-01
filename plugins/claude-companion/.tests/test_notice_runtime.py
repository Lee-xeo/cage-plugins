"""Run with python3 -B -m unittest discover -s .tests from the plugin directory on Linux."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from uuid import uuid4

from turn_records import DATABASE, archive_once, claim_desktop_notice


class NoticeMigrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        (self.state / "inbox").mkdir(mode=0o700)
        self.stamp = 12345

    def queue(self, runtime=None):
        event_id = str(uuid4())
        event = {"id": event_id, "kind": "success", "at": datetime.now(timezone.utc).isoformat()}
        notice = {"desktop": "default", "accountMtimeMs": self.stamp}
        if runtime is not None:
            notice["accountRuntime"] = runtime
        payload = {"event": event, "sessionId": "1" * 32, "notice": notice}
        (self.state / "inbox" / (event_id + ".json")).write_text(json.dumps(payload))
        return event_id

    def claim(self, runtime, sound):
        result = claim_desktop_notice(self.state, self.stamp, 0, time.time(), for_sound=sound,
                                      account_runtime=runtime)
        return result["event"]["id"] if result else None

    def test_equal_timestamps_are_isolated_by_runtime(self):
        old = self.queue()  # Already running bridge 0.3.3.
        new = self.queue("/run/desktop-session")
        self.queue("/run/desktop-other")  # Keep accounting, suppress this notification.
        self.assertEqual(archive_once(self.state), 3)
        for runtime, expected in (("/run/desktop-session", new), ("/run/cage-desktop", old)):
            self.assertEqual(self.claim(runtime, True), expected)
            self.assertEqual(self.claim(runtime, False), expected)
            self.assertIsNone(self.claim(runtime, True))
        self.assertIsNone(self.claim("/run/desktop-other", True))
        with closing(sqlite3.connect(self.state / DATABASE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 3)

    def test_pending_legacy_database_row_can_only_notify_legacy_desktop(self):
        event_id = self.queue()
        self.assertEqual(archive_once(self.state), 1)
        with closing(sqlite3.connect(self.state / DATABASE)) as db, db:
            db.execute("DROP TABLE desktop_notices")
            db.execute("""CREATE TABLE desktop_notices (event_id TEXT PRIMARY KEY, account_stamp INTEGER NOT NULL,
                          host_key TEXT, cli_key TEXT, sounded INTEGER NOT NULL DEFAULT 0)""")
            db.execute("INSERT INTO desktop_notices(event_id,account_stamp) VALUES(?,?)", (event_id, self.stamp))
        self.assertIsNone(self.claim("/run/desktop-session", True))
        self.assertEqual(self.claim("/run/cage-desktop", True), event_id)
        self.assertEqual(self.claim("/run/cage-desktop", False), event_id)


if __name__ == "__main__":
    unittest.main()
