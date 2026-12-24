"""Run with uv run python -m unittest scripts.test_environment_import."""
import base64
import gzip
import hashlib
import hmac
import json
import tempfile
import time
import sqlite3
from contextlib import closing
import importlib.util
import subprocess
import shlex
import os
import unittest
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/environment-import"))
import bundle
import native
import server
import restore

PASSWORD = "test-only-密碼"


TEST_UUID = "00000000-aaaa-4bbb-8ccc-111111111111"


def with_line(data):
    data["proxyConfig"] = {"country": "MY", "mihomoNode": {
        "server": "203.0.113.55", "port": 8080, "network": "tcp", "type": "vmess",
        "uuid": TEST_UUID, "alterId": 0, "cipher": "auto", "extraFields": {"private": "SECRET"}}}


def with_exit(data):
    data["proxyConfig"] = {"proxyMode": "chain", "middleProxyStripped": False,
        "middleProxy": {"server": "sender-middle.example", "password": "MIDDLE-SECRET"},
        "exitProxy": {"protocol": "socks5", "host": "198.51.100.24", "port": 10800,
                      "username": "EXIT-USER", "password": "EXIT-PASS", "country": "US",
                      "uri": "socks5://never-use-this-uri.example"}}


def fixture(change=None, iterations=200000):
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
        "workspaceFiles": [{"relPath": "proxy.json", "base64": "U0VDUkVU"}],
    }
    if change:
        change(data)
    plain = gzip.compress(json.dumps(data).encode())
    salt, nonce, aad = bytes(range(16)), bytes(range(16, 32)), b"ai-butler-cage-bundle:v1"
    key = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, iterations, 64)
    mask = b"".join(hashlib.sha256(key[:32] + nonce + n.to_bytes(4, "big")).digest()
                    for n in range((len(plain)+31)//32))
    encrypted = bytes(a ^ b for a, b in zip(plain, mask))
    mac = hmac.digest(key[32:], aad + salt + nonce + encrypted, "sha256")
    values = {"salt": salt, "nonce": nonce, "aad": aad, "ciphertext": encrypted, "mac": mac}
    return dict(format="ai-butler-cage-bundle", version=1, iterations=iterations,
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

    def test_network_stage_imports_only_the_exit_once_and_never_creates_an_account(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        preview = self.preview()
        self.assertTrue(preview["can_replace"])
        self.assertNotIn("EXIT-PASS", json.dumps(preview))
        settings = self.app.preview[1]
        self.assertNotIn("MIDDLE-SECRET", json.dumps(settings))
        self.assertNotIn("never-use-this-uri", json.dumps(settings))
        replies = [{"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}},
                   {"sources": [{"id": "incoming", "nodes": [{"id": "new-exit"}]}]}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_data") as cookies:
            network = self.app.call("prepare_network", preview)
            self.assertEqual(network, {"exit_node_id": "new-exit"})
            self.assertEqual(self.app.call("prepare_network", preview), network)
        self.assertEqual([c.args[1:] for c in api.call_args_list], [("call", "proxy.import"), ("call", "proxy.status")])
        content = api.call_args_list[0].kwargs["body"]["content"]
        self.assertIn("EXIT-PASS", content)
        self.assertNotIn("MIDDLE-SECRET", content)
        self.assertNotIn("EXIT-PASS", json.dumps(network))
        cookies.assert_not_called()
        self.assertFalse((self.root / "claude-accounts.json").exists())
        self.app.call("cancel_preview", {})
        self.assertIsNone(self.app.preview)

    def test_data_import_requires_network_setup_and_a_verified_applied_exit(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        preview = self.preview()
        with patch.object(server.current, "agent") as api, self.assertRaisesRegex(bundle.ImportFailure, "先配置网络"):
            self.app.call("import_here", preview)
        api.assert_not_called()
        self.app.preview[1].update(network_prepared=True, network_node="new-exit")
        for network in [{"network_open": False, "selected": "new-exit"},
                        {"network_open": True, "selected": "other-exit"}]:
            with patch.object(server.current, "agent", side_effect=[{"ready": True, "vm_running": True}, network]) as api, \
                    patch.object(server.current, "restore_data") as cookies, \
                    self.assertRaisesRegex(bundle.ImportFailure, "网络尚未就绪"):
                self.app.call("import_here", preview)
            self.assertEqual(api.call_count, 2)
            cookies.assert_not_called()
        self.assertIsNotNone(self.app.preview)
        self.assertFalse((self.root / "claude-accounts.json").exists())

    def test_failed_exit_preparation_does_not_enable_data_import(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        preview = self.preview()
        with patch.object(server.current, "agent", return_value={"proxy_import": {"source_id": "", "imported": 0, "skipped": 1}}), \
                self.assertRaisesRegex(bundle.ImportFailure, "出口未能导入"):
            self.app.call("prepare_network", preview)
        self.assertNotIn("network_prepared", self.app.preview[1])
        with patch.object(server.current, "agent") as api, self.assertRaises(bundle.ImportFailure):
            self.app.call("import_here", preview)
        api.assert_not_called()

    def test_separate_anonymous_grants_never_share_an_import_receipt(self):
        catalog = self.root / "claude-accounts.json"
        def controller(profile, *args, **kwargs):
            if args == ("call", "status"):
                return dict(vm_running=True, ready=True)
            if args == ("call", "proxy.status"):
                return dict(network_open=True)
            self.assertEqual(args[-1], "/api/claude-account-browsers")
            entry = dict(id="a"*24, label="first", browser_instance_id="a"*24)
            catalog.write_text(json.dumps(dict(accounts=[entry])))
            return dict(http_status=200, body=dict(account_id=entry["id"], id=entry["id"], browser_profile=True))
        def package(grant):
            def change(data):
                data["portableBrowserCookies"] = []
                data["portableDesktopState"] = {"safeStorageSecrets": [
                    {"attributes": {"application": "Claude"}, "secret": grant}]}
            self.path.write_text(json.dumps(fixture(change, 10000)))
            preview = self.preview()
            self.app.call("prepare_network", preview)
            return dict(preview, label="first")
        with patch.object(server.current, "agent", side_effect=controller), \
                patch.object(server.current, "restore_data", return_value=dict(cookie_count=0, desktop="restored")) as send:
            self.app.call("import_here", package("grant-A"))
            with self.assertRaisesRegex(bundle.ImportFailure, "同名"):
                self.app.call("import_here", package("grant-B"))
            with self.assertRaisesRegex(bundle.ImportFailure, "已导入"):
                self.app.call("import_here", package("grant-A"))
            self.assertEqual(send.call_count, 1)

    def test_desktop_settings_are_not_authorization_or_reexported(self):
        def change(data):
            data["vmDesktopExtras"] = {"files": {
                ".config/Claude/" + name: base64.b64encode(b'{"proxy":"PRIVATE"}').decode()
                for name in ("config.json", "Preferences", "Secure Preferences", "Local State")}}
        self.path.write_text(json.dumps(fixture(change, 10000)))
        self.assertFalse(self.preview()["desktop_auth_present"])
        account = bundle.unpack(self.path.read_bytes(), PASSWORD, for_export=True)["account"]
        self.assertNotIn("vmDesktopExtras", account)

    def test_in_place_restores_cookies_and_resumes_a_lost_receipt(self):
        (self.root / 'config.json').write_text('{}')
        guest_home = self.root / "isolated-home"
        guest_home.mkdir()
        catalog = self.root / "claude-accounts.json"
        created = []
        cookie_settings = bundle.unpack(self.path.read_bytes(), PASSWORD)
        # Existing accounts retain their own browser data.
        old_id = "e" * 24
        restore.restore_profile({"account": old_id, "cookies": cookie_settings["cookies"]}, guest_home)
        old_db = next(guest_home.rglob("cookies.sqlite"))
        old_data = old_db.read_bytes()
        catalog.write_text(json.dumps({"accounts": [{"id": old_id, "label": "Existing",
                                                     "browser_instance_id": old_id}]}))

        def controller(profile, *command, body=None, **kwargs):
            if command == ("call", "status"):
                return {"ready": True, "vm_running": True}
            if command == ("call", "proxy.status"):
                return {"network_open": True}
            self.assertEqual(command, ("request", "POST", "/api/claude-account-browsers"))
            new_id = "a" * 24
            accounts = json.loads(catalog.read_bytes())["accounts"]
            accounts.append({"id": new_id, "label": body["label"], "browser_instance_id": new_id})
            catalog.write_text(json.dumps({"accounts": accounts}))
            created.append(new_id)
            return {"http_status": 200, "body": {"account_id": new_id, "id": new_id, "browser_profile": True}}

        run = subprocess.run
        deliveries = []

        def deliver(command, **kwargs):
            self.assertEqual(command[1:4], ["run", "--workdir", "/tmp"])
            self.assertEqual(Path(kwargs["env"]["CLAUDE_CAGE_CONFIG"]), self.root / "config.json")
            self.assertNotIn("SECRET", str(command))
            # Windows must still be able to launch SSH after shell quoting
            # and adding its own options, paths and remote command wrapper.
            self.assertLess(len(shlex.join(command)), 4096)
            program = Path(restore.__file__).read_bytes()
            self.assertTrue(kwargs["input"].startswith(program))
            payload = json.loads(kwargs["input"][len(program):])
            self.assertEqual(payload, {"account": "a" * 24, "cookies": cookie_settings["cookies"]})
            env = dict(kwargs["env"], HOME=str(guest_home), USERPROFILE=str(guest_home))
            proc = run([sys.executable, *command[5:]], **dict(kwargs, env=env))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(b"SECRET", proc.stdout)
            deliveries.append(proc)
            # Restore finished, but its acknowledgement was interrupted.
            if len(deliveries) == 1:
                # The user browsed before the acknowledgement could be retried.
                dbfile = guest_home / ".local/share/desktop-profiles" / ("a"*24) / "home/.mozilla/firefox/default/cookies.sqlite"
                with closing(sqlite3.connect(dbfile)) as db, db:
                    db.execute("INSERT INTO moz_cookies (name, value, host) VALUES ('new', 'local', 'example.org')")
                raise subprocess.TimeoutExpired(command, 18)
            return proc

        with patch.object(server.current, "agent", side_effect=controller), \
                patch.object(server.current.subprocess, "run", side_effect=deliver), \
                patch.object(native, "binaries", return_value=(Path(sys.executable), Path(sys.executable))):
            preview = self.preview()
            self.app.call("prepare_network", preview)
            first = self.app.call("import_here", preview)
            self.assertEqual(first["cookies"], "pending")
            # Restarting the importer still resumes the same newly allocated account.
            self.app = server.Importer(self.app.root)
            preview = self.preview()
            self.app.call("prepare_network", preview)
            result = self.app.call("import_here", preview)
            self.assertEqual((result["cookies"], result["cookie_count"], result["network"]), ("kept", 0, "kept"))
            self.assertEqual(created, ["a" * 24])
            self.assertEqual(len(deliveries), 2)
            new_db = guest_home / ".local/share/desktop-profiles" / ("a" * 24) / "home/.mozilla/firefox/default/cookies.sqlite"
            with closing(sqlite3.connect(new_db)) as db, db:
                self.assertEqual(db.execute("select value, originAttributes from moz_cookies order by id").fetchall(),
                                 [("SECRET", "^partitionKey=(https,google.com)"), ("local", "")])
                db.execute("delete from moz_cookies")
            # Reopening the same import must not resurrect a logged-out session.
            with self.assertRaisesRegex(bundle.ImportFailure, "已导入"):
                retry = self.preview()
                self.app.call("prepare_network", retry)
                self.app.call("import_here", retry)
            self.assertEqual(len(deliveries), 2)
            with closing(sqlite3.connect(new_db)) as db:
                self.assertEqual(db.execute("select count(*) from moz_cookies").fetchone(), (0,))
        self.assertEqual(old_db.read_bytes(), old_data)
        self.assertFalse(self.app.root.exists())
        for file in (self.root / "browser-imports").glob("*.json"):
            self.assertNotIn(b"SECRET", file.read_bytes())

    def test_package_without_an_exit_uses_the_existing_verified_network(self):
        p = self.preview()
        with patch.object(server.current, "agent") as api:
            self.assertEqual(self.app.call("prepare_network", p), {"exit_node_id": ""})
        api.assert_not_called()
        replies = [{"ready": True, "vm_running": True}, {"network_open": True},
                   {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_data", return_value={"cookie_count": 1, "code": "missing", "desktop": "missing"}):
            result = self.app.call("import_here", p)
            self.assertEqual(result["network"], "kept")
            self.assertFalse(result.get("imported_exit"))
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args.args[1:], ("request", "POST", "/api/claude-account-browsers"))
            self.assertEqual(api.call_args.kwargs["body"], {"label": "Example"})
            self.assertNotIn("SECRET", json.dumps(result))
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", p)

    def test_result_distinguishes_package_endpoint_from_verified_public_ip(self):
        self.path.write_text(json.dumps(fixture(with_exit, 10000)))
        for use_local in (False, True):
            preview = self.preview()
            replies = [{"proxy_import": {"source_id": "added", "imported": 1, "skipped": 0}},
                       {"sources": [{"id": "added", "nodes": [{"id": "out"}]}]},
                       {"ready": True, "vm_running": True, "network_open": True,
                        "safety": {"exit_ip": "203.0.113.90"}, "location": {"ip": "192.0.2.8"}},
                       {"network_open": True, "selected": "local" if use_local else "out"},
                       {"http_status": 200, "body": {"account_id": "a"*24, "id": "a"*24, "browser_profile": True}}]
            with patch.object(server.current, "agent", side_effect=replies), \
                    patch.object(server.current, "restore_data", return_value={"cookie_count": 1}):
                self.app.call("prepare_network", preview)
                if use_local:
                    self.app.call("use_local_network", preview)
                result = self.app.call("import_here", preview)
            if use_local:
                self.assertFalse(result.get("imported_exit"))
                self.assertNotIn("198.51.100.24", json.dumps(result))
            else:
                self.assertEqual(result["imported_exit"], {"name": "SOCKS5 · US", "address": "198.51.100.24:10800",
                                                           "ip": "203.0.113.90"})
            for secret in ("EXIT-USER", "EXIT-PASS", "MIDDLE-SECRET", "never-use-this-uri", "192.0.2.8"):
                self.assertNotIn(secret, json.dumps(result))

    def test_legacy_vmess_uses_the_same_network_first_flow(self):
        self.path.write_text(json.dumps(fixture(with_line)))
        p = self.preview()
        self.assertTrue(p["can_replace"])
        self.assertNotIn(TEST_UUID, json.dumps(p))
        replies = [{"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}},
                   {"sources": [{"id": "incoming", "nodes": [{"id": "new-exit"}]}]},
                   {"ready": True, "vm_running": True}, {"network_open": True, "selected": "new-exit"},
                   {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_data", return_value={"cookie_count": 1, "code": "missing", "desktop": "missing"}):
            self.assertEqual(self.app.call("prepare_network", p), {"exit_node_id": "new-exit"})
            result = self.app.call("import_here", p)
        self.assertEqual((result["network"], result["cookies"]), ("selected", "restored"))
        self.assertEqual(result["imported_exit"], {"name": "VMess · MY", "address": "203.0.113.55:8080"})
        self.assertEqual([c.args[1:] for c in api.call_args_list], [
            ("call", "proxy.import"), ("call", "proxy.status"), ("call", "status"),
            ("call", "proxy.status"), ("request", "POST", "/api/claude-account-browsers")])
        self.assertIn(TEST_UUID, api.call_args_list[0].kwargs["body"]["content"])
        self.assertNotIn(TEST_UUID, json.dumps(result))

    def test_unsupported_sender_chain_is_not_installed_as_an_exit(self):
        def change(data):
            with_line(data)
            data["proxyConfig"]["mihomoNode"]["relayId"] = "upstream"
        self.path.write_text(json.dumps(fixture(change)))
        p = self.preview()
        self.assertFalse(p["can_replace"])
        with patch.object(server.current, "agent") as api:
            self.assertEqual(self.app.call("prepare_network", p), {"exit_node_id": ""})
        api.assert_not_called()

    def test_unbound_browser_and_existing_account_are_untouched(self):
        p = self.preview()
        self.app.call("prepare_network", p)
        registry = self.root / "claude-accounts.json"
        for roster in ({"accounts": [], "unbound_browser": "a" * 24},
                       {"accounts": [{"label": "eXaMpLe", "status": "active"}]}):
            registry.write_text(json.dumps(roster))
            with patch.object(server.current, "agent") as api, self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", p)
            api.assert_not_called()
            self.assertEqual(json.loads(registry.read_bytes()), roster)

    def test_failed_network_can_be_fixed_before_any_account_is_created(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        p = self.preview()
        self.app.preview[1].update(network_prepared=True, network_node="new-exit")
        with patch.object(server.current, "agent", return_value={"network_paused": True}), \
                self.assertRaisesRegex(bundle.ImportFailure, "暂停"):
            self.app.call("import_here", p)
        replies = [{"ready": True, "vm_running": True}, {"network_open": False, "selected": "new-exit"}]
        with patch.object(server.current, "agent", side_effect=replies) as api, self.assertRaisesRegex(bundle.ImportFailure, "尚未就绪"):
            self.app.call("import_here", p)
        self.assertEqual(api.call_count, 2)
        replies = [{"ready": True, "vm_running": True}, {"network_open": True, "selected": "new-exit"},
                   {"http_status": 200, "body": {"account_id": "b" * 24, "id": "b" * 24, "browser_profile": True}}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_data", return_value={"cookie_count": 1, "code": "missing", "desktop": "missing"}):
            self.assertEqual(self.app.call("import_here", p)["network"], "selected")
        self.assertEqual(sum(c.args[1] == "request" for c in api.call_args_list), 1)
        self.assertIsNone(self.app.preview)

    def test_web_logins_only_use_importable_first_party_records(self):
        def change(data):
            data["cage"]["email"] = "someone@gmail.com"
            row = dict(data["portableBrowserCookies"][0], name="SID", topFrameSiteKey="")
            data["portableBrowserCookies"] = [
                dict(row, name="NID"), dict(row, hostKey=".notgoogle.com"),
                dict(row, topFrameSiteKey="https://example.org"), dict(row, valueBase64=""),
                dict(row, expiresUtc=0), dict(row, isPersistent=0),
                dict(row, name="sessionKey", hostKey="claude.ai.example"),
                dict(row, name="sessionKey", hostKey=".claude.ai", expiresUtc=0)]
            if google:
                data["portableBrowserCookies"].append(dict(row, lastAccessUtc=str(int(row["lastAccessUtc"]) + 1)))
            if claude:
                data["portableBrowserCookies"].append(dict(row, hostKey=".claude.ai", name="sessionKeyV3"))
        for google, claude in [(True, False), (False, True), (True, True), (False, False)]:
            self.path.write_text(json.dumps(fixture(change, 10000)))
            info = self.preview()
            self.assertEqual((info["google_session"], info["web_session"]), (google, claude))
            self.assertNotIn("SECRET", json.dumps(info))

    def test_preview_follows_the_restored_browser_not_supplemental_cookies(self):
        def preview(engine, files, expected):
            def change(data):
                data["portableBrowserCookies"][0].update(name="SID", topFrameSiteKey="")
                data["browserState"] = {"engine": engine, "files": files}
            self.path.write_text(json.dumps(fixture(change, 10000)))
            with patch.object(server.current, "agent", return_value={"portable_browser_state": 1}):
                info = self.preview()
            self.assertNotIn("SECRET", json.dumps(info))
            self.assertEqual((info["google_session"], info["web_session"]), expected)
            return info
        self.assertFalse(preview("firefox", {}, (True, False))["browser_state_present"])
        home = self.root / "target"
        settings = self.app.preview[1]
        result = restore.restore_account(dict(account="a"*24, cookies=settings["cookies"],
                                              browser_state=settings["browser_state"]), home)
        self.assertEqual(result["cookie_count"], 1)
        preview("firefox", {"storage.sqlite": "AA=="}, (False, False))
        preview("firefox", {"cookies.sqlite": "AA=="}, (None, None))
        firefox = self.root / "firefox"
        firefox.mkdir()
        with closing(sqlite3.connect(firefox / "cookies.sqlite")) as db, db:
            db.execute("CREATE TABLE moz_cookies(host, name, value, expiry, originAttributes, path)")
            future = int(time.time()) + 3600
            db.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?,?,?)", [
                (".claude.ai", "sessionKey", "SECRET", future, "", "/"),
                (".google.com", "SID", "SECRET", future * 1000, "^partitionKey=(https,x.test)", "/"),
                (".google.com", "SID", "SECRET", future - 7200, "", "/")])
        preview("firefox", restore.read_login_files(firefox, "firefox"), (False, True))
        chrome = self.root / "chrome"
        (chrome / "Default/Network").mkdir(parents=True)
        with closing(sqlite3.connect(chrome / "Default/Network/Cookies")) as db, db:
            db.execute("CREATE TABLE cookies(host_key,name,value,encrypted_value,expires_utc,top_frame_site_key,path,is_persistent)")
            expiry = future * 1000000 + bundle.CHROMIUM_EPOCH
            db.executemany("INSERT INTO cookies VALUES (?,?,?,?,?,?,?,?)", [
                (".google.com", "__Secure-1PSID", "", b"SECRET", expiry, "", "/", 1),
                (".claude.ai", "sessionKey", "", b"", expiry, "", "/", 1),
                (".claude.ai", "sessionKeyV3", "", b"SECRET", expiry, "", "/", 0)])
        preview("chrome", restore.read_login_files(chrome, "chrome"), (True, False))

    def test_mixed_delivery(self):
        def change(data):
            cookies = data["portableBrowserCookies"]
            live = cookies[0]
            live.update(creationUtc=13457434879836019, lastAccessUtc="13457434879836049",
                        sameSite=-1, hostKey=".claude.ai", name="sessionKey", topFrameSiteKey="")
            cookies.extend([dict(live, lastAccessUtc="13457434879836048", valueBase64="b2xk",
                                 hasCrossSiteAncestor=1),
                            dict(live, name="temporary", isPersistent=0, expiresUtc=0),
                            dict(live, name="expired", expiresUtc="11644473600000000")])
            data["portableDesktopState"] = {"cookies": [
                dict(live, expiresUtc=0, lastAccessUtc="13457434879836058"),
                dict(live, name="other", hostKey="notclaude.ai"),
                dict(live, name="second", topFrameSiteKey="https://example.com", hasCrossSiteAncestor=1)]}
            data["cage"].update(plan="Max", email="person@example.test")
        self.path.write_text(json.dumps(fixture(change, 10000)), encoding="utf-8-sig")
        info = self.preview()
        self.assertEqual((info["cookie_count"], info["session_count"], info["expired_count"],
                          info["duplicate_count"]), (2, 1, 2, 1))
        self.assertTrue(info["web_session"])
        self.assertFalse(info["desktop_session"])
        self.assertEqual(info["plan"], "Max")
        self.assertNotIn("SECRET", json.dumps(info))
        cookies = self.app.preview[1]["cookies"]
        self.assertEqual(cookies[0]["value"], "SECRET")
        self.assertEqual(cookies[0]["creationTime"], 13457434879836019 - 11644473600000000)
        self.assertEqual(cookies[1]["originAttributes"], "^partitionKey=(https,example.com,f)")
        self.app.call("cancel_preview", {})
        self.assertIsNone(self.app.preview)
        self.assertFalse(self.app.root.exists())

    def test_reject_before_writing(self):
        with self.assertRaisesRegex(bundle.ImportFailure, "密码错误"):
            self.preview("wrong-password")
        f = json.loads(self.path.read_bytes())
        for key in ("ciphertext", "mac", "nonce", "aad"):
            with self.subTest(key=key):
                data = bytearray(base64.b64decode(f[key]))
                data[0] ^= 1
                self.path.write_text(json.dumps(dict(f, **{key: base64.b64encode(data).decode()})))
                with self.assertRaisesRegex(bundle.ImportFailure, "密码错误"):
                    self.preview()
        self.assertFalse(self.app.root.exists())

    def test_unsafe_paths_rejected_before_creation(self):
        for paths in (["../etc/passwd"], [r"C:\tmp"], ["x/NUL.txt"], ["vault.enc"],
                      ["a/B", "A/b"], ["a/b", "a"], ["a", "A/b"], ["folder./a"]):
            with self.subTest(paths=paths):
                def change(data):
                    data["sandboxFiles"] = [{"relPath": name, "base64": ""} for name in paths]
                self.path.write_text(json.dumps(fixture(change, 10000)))
                with self.assertRaisesRegex(bundle.ImportFailure, "路径"):
                    self.preview()
        self.assertFalse(self.app.root.exists())

    def test_code_authorization_is_imported_without_hooks_or_other_grants(self):
        def change(data):
            oauth = dict(claudeAiOauth=dict(accessToken="TEST-GRANT", subscriptionType="max",
                                           rateLimitTier="default_claude_max_20x"))
            data["cage"]["plan"] = "Pro"
            data["vmDesktopExtras"] = {"files": {
                ".claude/.credentials.json": base64.encodebytes(json.dumps(oauth).encode()).decode()}}
            data["sandboxFiles"] = [{"relPath": "claude-home/settings.json",
                                     "base64": base64.b64encode(b'{"hooks":"DANGER"}').decode()}]
            data["portableBrowserCookies"] = []
        self.path.write_text(json.dumps(fixture(change, 10000)))
        info = self.preview()
        self.assertEqual(info["plan"], "Max 20x")
        self.assertTrue(info["code_present"])
        self.assertFalse(info["web_session"])
        self.assertNotIn("TEST-GRANT", json.dumps(info))
        self.assertTrue(info["code_auth_present"])
        with patch.object(native, "start", side_effect=self.initialize):
            result = self.app.call("create_profile", info)
        root = self.app.root / result["id"]
        helper = root / "plugins/browser-restore"
        staged = json.loads((helper / "browser-data.json").read_bytes())
        self.assertEqual(staged["code_auth"]["credentials"]["claudeAiOauth"]["accessToken"], "TEST-GRANT")
        self.assertNotIn("DANGER", json.dumps(staged))
        for file in root.rglob("*"):
            if file.is_file():
                for forbidden in (b"DANGER", b"SECRET", b"Europe/Paris", b"fr-FR"):
                    self.assertNotIn(forbidden, file.read_bytes())

    def test_incomplete_desktop_authorization_does_not_block_browser_or_code(self):
        def change(data):
            data["portableDesktopState"] = {"safeStorageSecrets": [{"secret": "DESKTOP-SECRET"}]}
            data["vmDesktopExtras"] = {"files": {".claude/.credentials.json": base64.b64encode(
                b'{"claudeAiOauth":{"accessToken":"CODE-SECRET"}}').decode()}}
        self.path.write_text(json.dumps(fixture(change, 10000)))
        preview = self.preview()
        self.assertEqual(preview["cookie_count"], 1)
        self.assertTrue(preview["code_auth_present"])
        self.assertEqual(preview["desktop_auth_status"], "unsupported")
        self.assertNotIn("SECRET", json.dumps(preview))
        self.app.call("prepare_network", preview)
        replies = [{"ready": True, "vm_running": True}, {"network_open": True},
                   {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}}, {}]
        home = self.root / "isolated-home"

        def restore_in_home(profile, account, cookies, deadline, **auth):
            return restore.restore_account(dict(account=account, cookies=cookies, **auth), home)

        with patch.object(server.current, "agent", side_effect=replies), \
                patch.object(server.current, "restore_data", side_effect=restore_in_home) as restore_data:
            result = self.app.call("import_here", preview)
        self.assertEqual((result["cookies"], result["code"], result["desktop"]), ("restored", "restored", "unsupported"))
        self.assertEqual(restore_data.call_args.kwargs["code_auth"]["credentials"]["claudeAiOauth"]["accessToken"], "CODE-SECRET")
        self.assertIsNone(restore_data.call_args.kwargs["desktop_auth"])
        with closing(sqlite3.connect(next(home.rglob("cookies.sqlite")))) as db:
            self.assertEqual(db.execute("select value from moz_cookies").fetchall(), [("SECRET",)])
        self.assertEqual(json.loads(next(home.rglob(".credentials.json")).read_bytes())["claudeAiOauth"]["accessToken"], "CODE-SECRET")

    def test_malformed_code_does_not_block_browser_or_desktop_in_independent_environment(self):
        for credentials in ("not-base64", base64.b64encode(b"not-json").decode(),
                            base64.b64encode(b'{"claudeAiOauth":{"accessToken":123}}').decode()):
            with self.subTest(credentials=credentials), tempfile.TemporaryDirectory() as target:
                def change(data):
                    data["vmDesktopExtras"] = {"files": {
                        ".claude/.credentials.json": credentials,
                        ".config/Claude/Local State": base64.b64encode(b'{"os_crypt":{"encrypted_key":"DESKTOP-STATE"},"proxy":"PRIVATE"}').decode()}}
                self.path.write_text(json.dumps(fixture(change, 10000)))
                self.app = server.Importer(Path(target) / "imports")
                preview = self.preview()
                self.assertEqual(preview["cookie_count"], 1)
                self.assertEqual(preview["code_auth_status"], "unsupported")
                self.assertTrue(preview["desktop_auth_present"])
                with patch.object(native, "start", side_effect=self.initialize):
                    result = self.app.call("create_profile", preview)
                data = json.loads((self.app.root / result["id"] / "plugins/browser-restore/browser-data.json").read_bytes())
                self.assertEqual(len(data["cookies"]), 1)
                self.assertIsNone(data["code_auth"])
                local = base64.b64decode(data["desktop_auth"]["files"]["Local State"])
                self.assertEqual(json.loads(local), {"os_crypt": {"encrypted_key": "DESKTOP-STATE"}})

    def test_malformed_desktop_cookies_do_not_block_browser_import(self):
        self.path.write_text(json.dumps(fixture(lambda data: data.update(
            portableDesktopState={"cookies": [{"name": "incomplete"}]}), 10000)))
        preview = self.preview()
        self.assertEqual(preview["cookie_count"], 1)
        self.assertEqual(preview["desktop_auth_status"], "unsupported")

    def test_optional_desktop_errors_do_not_hide_invalid_browser_cookies(self):
        def change(data):
            data["portableBrowserCookies"][0]["valueBase64"] = "not-base64"
            data["portableDesktopState"] = {"cookies": [{"name": "incomplete"}]}
        self.path.write_text(json.dumps(fixture(change, 10000)))
        with self.assertRaises(bundle.ImportFailure):
            self.preview()

    def test_concurrent_duplicate_preserves_first_environment(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        gate = Barrier(2, timeout=5)

        def init(path, initialize):
            self.initialize(path, initialize)
            gate.wait()

        def create(label):
            try:
                return server.profiles.create(self.app.root, dict(width=1600, height=900,
                    email=label + "@example.test"), label + " copy " + str(label.isupper()))
            except bundle.ImportFailure as exc:
                self.assertIn("此邮箱", str(exc))
                return None

        with patch.object(native, "start", side_effect=init), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(filter(None, pool.map(create, ["USER", "user"])))
        self.assertEqual(len(results), 1)
        self.assertEqual(self.app.call("list_profiles", {})["profiles"], results)
        self.assertFalse(list(self.app.root.glob(".new-*")))
        with self.assertRaisesRegex(bundle.ImportFailure, "名称已使用"):
            server.profiles.create(self.app.root, {}, results[0]["label"].swapcase())

    def initialize(self, path, initialize):
        self.assertTrue(initialize)
        path.mkdir(exist_ok=True)
        (path / "config.json").write_text("{}")

    def test_no_secrets_or_mutation(self):
        p = self.preview()
        self.assertEqual((p["width"], p["height"]), (1600, 900))
        self.assertNotIn("Europe/Paris", json.dumps(p))
        self.assertNotIn("cookies", p)
        self.assertEqual(p["cookie_count"], 1)
        args = dict(preview=p["preview"], label="Example")
        with patch.object(native, "start", side_effect=self.initialize):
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
        staged = (helper / "browser-data.json").read_bytes()
        restore.restore(helper, home)
        self.assertFalse((helper / "browser-data.json").exists())
        dbpath = next(home.rglob("cookies.sqlite"))
        with closing(sqlite3.connect(dbpath)) as db, db:
            self.assertEqual(db.execute("select value,originAttributes,isHttpOnly,isSecure from moz_cookies").fetchone(),
                             ("SECRET", "^partitionKey=(https,google.com)", 1, 1))
            self.assertEqual(db.execute("pragma user_version").fetchone(), (17,))
            expiry, = db.execute("select expiry from moz_cookies").fetchone()
            self.assertAlmostEqual(expiry / 1000, time.time() + 86400, delta=10)
            db.execute("delete from moz_cookies")
        # The real MCP entry point consumes the generated payload without model tools.
        message = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        proc = subprocess.run([sys.executable, "-I", "-B", str(helper / "restore.py")],
                              input=message, capture_output=True, text=True,
                              env=dict(os.environ, HOME=str(home), USERPROFILE=str(home)), check=True)
        self.assertEqual(json.loads(proc.stdout)["result"], {"tools": []})
        # Losing the receipt during an interrupted publication also preserves newer data.
        dbpath.with_name('.imported').unlink()
        (helper / '.restored').unlink()
        (helper / 'browser-data.json').write_bytes(staged)
        restore.restore(helper, home)
        self.assertFalse((helper / "browser-data.json").exists())
        # A subsequent plugin startup must not resurrect a signed-out session.
        restore.restore(helper, home)
        with closing(sqlite3.connect(dbpath)) as db:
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
