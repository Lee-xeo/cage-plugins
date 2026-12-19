"""Run with uv run python -m unittest scripts.test_environment_import."""
import base64
import gzip
import hashlib
import hmac
import json
import tempfile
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
        "portableBrowserCookies": [{"value": "SECRET"}],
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
        self.assertNotIn("SECRET", str(p))
        args = dict(preview=p["preview"], label="Example")
        with patch.object(native, "start", side_effect=init):
            result = self.app.call("create_profile", args)
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("create_profile", args)
        root = self.app.root / result["id"]
        draft = json.loads((root / "claude-accounts.json").read_bytes())["accounts"][0]
        self.assertEqual(draft["status"], "signed_out")
        self.assertNotIn("email", draft)
        self.assertNotIn(b"SECRET", b"".join(path.read_bytes() for path in root.iterdir()))
        self.assertEqual([result], self.app.call("list_profiles", {})["profiles"])
        with self.assertRaises(bundle.ImportFailure):
            self.app.call("open_profile", {"id": "../outside"})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["imports", "test.cagepkg"])

    def test_interrupted_creation_does_not_publish(self):
        p = self.preview()
        with patch.object(native, "start", side_effect=OSError), self.assertRaises(OSError):
            self.app.call("create_profile", p)
        self.assertEqual(list(self.app.root.iterdir()), [])
        self.assertTrue(all(t["_meta"]["ui"]["visibility"] == ["app"] for t in server.TOOLS))


if __name__ == "__main__":
    unittest.main()
