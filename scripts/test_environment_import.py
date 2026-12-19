"""Run with uv run python -m unittest scripts.test_environment_import."""
import base64
import gzip
import hashlib
import hmac
import json
import tempfile
import time
import sqlite3
import importlib.util
import subprocess
import os
import unittest
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/environment-import"))
import bundle
import native
import server

PASSWORD = "test-only-密碼"


def fixture():
    # Synthetic envelope; never check in a supplier package or real account data.
    data = {
        "bundleVersion": 1, "cage": {"engineType": "claude", "displayName": "Example",
                                     "boundTimezone": "Europe/Paris", "accountKey": "SECRET"},
        "proxyConfig": {"mihomoNode": {"server": "SECRET", "type": "vless"}},
        "cageIdentity": {"keyringUnlockSecret": "SECRET", "camoufoxProfile": {
            "config": {"screen.width": 1600, "screen.height": 900, "navigator.language": "fr-FR"}}},
        "portableBrowserCookies": [{"valueBase64": base64.b64encode(b"SECRET").decode(),
            "hostKey": ".google.com", "name": "test-login", "path": "/", "isPersistent": 1,
            "expiresUtc": str((int(time.time())+86400+11644473600)*1000000),
            "creationUtc": str((int(time.time())+11644473600)*1000000),
            "lastAccessUtc": str((int(time.time())+11644473600)*1000000),
            "isSecure": 1, "isHttpOnly": 1, "sameSite": 1, "topFrameSiteKey": "https://google.com"}],
        "workspaceFiles": [{"relPath": "../outside", "data": "SECRET"}],
    }
    plain = gzip.compress(json.dumps(data).encode())
    salt, nonce, aad = bytes(range(16)), bytes(range(16, 32)), b"ai-butler-cage-bundle:v1"
    key = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, 200000, 64)
    mask = b"".join(hashlib.sha256(key[:32] + nonce + n.to_bytes(4, "big")).digest()
                    for n in range((len(plain)+31)//32))
    encrypted = bytes(a ^ b for a, b in zip(plain, mask))
    mac = hmac.digest(key[32:], aad + salt + nonce + encrypted, "sha256")
    values = {"salt": salt, "nonce": nonce, "aad": aad, "ciphertext": encrypted, "mac": mac}
    return dict(format="ai-butler-cage-bundle", version=1, iterations=200000,
                kdf="pbkdf2-sha256", cipher="sha256-ctr-hmac-sha256-v1", compression="gzip",
                **{k: base64.b64encode(v).decode() for k, v in values.items()})


class ImportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "test.cagepkg"
        self.path.write_text(json.dumps(fixture()))
        self.app = server.Importer(self.root / "imports")

    def preview(self, password=PASSWORD):
        with patch.object(native, "dialog", side_effect=[str(self.path), password]):
            return self.app.call("preview_package", {})

    def test_reject_before_writing(self):
        with self.assertRaisesRegex(bundle.ImportFailure, "密码错误"):
            self.preview("wrong")
        f = json.loads(self.path.read_bytes())
        f["ciphertext"] = base64.b64encode(b"tampered").decode()
        self.path.write_text(json.dumps(f))
        with self.assertRaisesRegex(bundle.ImportFailure, "密码错误"):
            self.preview()
        self.assertFalse(self.app.root.exists())

    def test_no_secrets_or_mutation(self):
        def init(path, initialize):
            self.assertTrue(initialize)
            path.mkdir()
            (path / "config.json").write_text("{}")

        p = self.preview()
        self.assertEqual((p["timezone"], p["language"], p["width"], p["height"]),
                         ("Europe/Paris", "fr-FR", 1600, 900))
        self.assertNotIn("cookies", p)
        self.assertEqual(p["cookie_count"], 1)
        args = dict(preview=p["preview"], label="Example")
        with patch.object(native, "start", side_effect=init):
            result = self.app.call("create_profile", args)
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("create_profile", args)
        root = self.app.root / result["id"]
        draft = json.loads((root / "claude-accounts.json").read_bytes())["accounts"][0]
        self.assertEqual(draft["status"], "signed_out")
        self.assertNotIn("email", draft)
        self.assertNotIn(b"SECRET", b"".join(path.read_bytes() for path in root.iterdir() if path.is_file()))
        helper = root / "plugins/browser-restore"
        self.assertIn("contributes", json.loads((helper / "plugin.json").read_bytes()))
        spec = importlib.util.spec_from_file_location("restore", helper / "restore.py")
        restore = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restore)
        home = self.root / "isolated-home"
        restore.restore(helper, home)
        dbpath = next(home.rglob("cookies.sqlite"))
        with sqlite3.connect(dbpath) as db:
            self.assertEqual(db.execute("select value,originAttributes,isHttpOnly,isSecure from moz_cookies").fetchone(),
                             ("SECRET", "^partitionKey=(https,google.com)", 1, 1))
            db.execute("delete from moz_cookies")
        # The real MCP entry point consumes the generated payload without model tools.
        message = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        proc = subprocess.run([sys.executable, "-I", "-B", str(helper / "restore.py")],
                              input=message, capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(home)), check=True)
        self.assertEqual(json.loads(proc.stdout)["result"], {"tools": []})
        # Losing the receipt during an interrupted publication also preserves newer data.
        dbpath.with_name('.imported').unlink()
        restore.restore(helper, home)
        # A subsequent plugin startup must not resurrect a signed-out session.
        restore.restore(helper, home)
        with sqlite3.connect(dbpath) as db:
            self.assertEqual(db.execute("select count(*) from moz_cookies").fetchone(), (0,))
        self.assertEqual([result], self.app.call("list_profiles", {})["profiles"])
        with self.assertRaises(bundle.ImportFailure):
            self.app.call("open_profile", {"id": "../outside"})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["imports", "isolated-home", "test.cagepkg"])

    def test_interrupted_creation_does_not_publish(self):
        p = self.preview()
        with patch.object(native, "start", side_effect=OSError), self.assertRaises(OSError):
            self.app.call("create_profile", p)
        self.assertEqual(list(self.app.root.iterdir()), [])
        self.assertTrue(all(t["_meta"]["ui"]["visibility"] == ["app"] for t in server.TOOLS))


if __name__ == "__main__":
    unittest.main()
