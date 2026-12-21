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

    def test_exit_only_uses_receiver_front_and_drops_sender_middle(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        preview = self.preview()
        self.assertTrue(preview["needs_front"])
        self.assertTrue(preview["can_replace"])
        self.assertNotIn("EXIT-PASS", json.dumps(preview))
        settings = self.app.preview[1]
        self.assertEqual(settings["node"], {"name": "SOCKS5 · US", "type": "socks5",
                         "server": "198.51.100.24", "port": 10800, "username": "EXIT-USER", "password": "EXIT-PASS"})
        self.assertNotIn("MIDDLE-SECRET", json.dumps(settings))
        self.assertNotIn("never-use-this-uri", json.dumps(settings))
        first = {"relay": {"strategy": "fallback", "node_ids": ["local-a", "local-b"]}}
        middle = {"node_id": "second-middle"}
        prior = {"sources": [{"id": "local", "nodes": [{"id": "local-a", "name": "Local A"}]}],
                 "route_hops": [first, middle, {"node_id": "old-exit"}]}
        after_import = dict(prior, sources=prior["sources"] + [{"id": "incoming", "nodes": [{"id": "new-exit"}]}])
        replies = [prior, {"ready": True, "vm_running": True}, prior,
                   {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}},
                   {"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}}, after_import,
                   {}, {"selected": "new-exit", "network_open": False,
                        "route_hops": [first, middle, {"node_id": "new-exit"}]}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_cookies", return_value=1):
            front = self.app.call("prepare_front", preview)
            self.assertTrue(front["available"])
            result = self.app.call("import_here", dict(preview, network="replace"))
        self.assertEqual(result["network"], "pending")
        self.assertEqual(api.call_args_list[6].args[1:], ("call", "proxy.route"))
        self.assertEqual(api.call_args_list[6].kwargs["body"], {"hops": [first, middle, {"node_id": "new-exit"}]})
        content = api.call_args_list[4].kwargs["body"]["content"]
        self.assertNotIn("MIDDLE-SECRET", content)
        self.assertIn("EXIT-PASS", content)
        self.assertNotIn("EXIT-PASS", json.dumps(result))

    def test_exit_requires_confirmed_front_and_detects_changed_route(self):
        self.path.write_text(json.dumps(fixture(with_exit)))
        preview = self.preview()
        with patch.object(server.current, "agent") as api, self.assertRaisesRegex(bundle.ImportFailure, "前置"):
            self.app.call("import_here", dict(preview, network="replace"))
        api.assert_not_called()
        with patch.object(server.current, "agent", return_value={"sources": [], "route_hops": []}):
            self.assertFalse(self.app.call("prepare_front", preview)["available"])
        prior = {"sources": [{"id": "local", "nodes": [{"id": "local-a", "name": "Local A"}]}],
                 "route_hops": [{"node_id": "local-a"}]}
        with patch.object(server.current, "agent", return_value=prior):
            self.assertTrue(self.app.call("prepare_front", preview)["available"])
        replies = [{"ready": True, "vm_running": True}, dict(prior, route_hops=[{"node_id": "changed"}])]
        with patch.object(server.current, "agent", side_effect=replies) as api, self.assertRaisesRegex(bundle.ImportFailure, "线路已变化"):
            self.app.call("import_here", dict(preview, network="replace"))
        self.assertEqual(api.call_count, 2)

    def test_changed_route_during_source_import_never_falls_back_to_direct(self):
        settings = bundle.unpack(json.dumps(fixture(with_exit)).encode(), PASSWORD)
        replies = [{"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}},
                   {"sources": [{"id": "incoming", "nodes": [{"id": "exit"}]}],
                    "route_hops": [{"node_id": "changed"}]}]
        with patch.object(server.current, "agent", side_effect=replies) as api:
            result = server.current.replace_route(self.root, settings["node"], local_route=[{"node_id": "front"}])
        self.assertEqual(result, "unselected")
        self.assertEqual(api.call_count, 2)

    def test_in_place_restores_cookies_and_resumes_a_lost_receipt(self):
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
            payload = json.loads(kwargs["input"])
            self.assertEqual(payload, {"account": "a" * 24, "cookies": cookie_settings["cookies"]})
            env = dict(kwargs["env"], HOME=str(guest_home), USERPROFILE=str(guest_home))
            proc = run([sys.executable, *command[5:]], **dict(kwargs, env=env))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(b"SECRET", proc.stdout)
            deliveries.append(proc)
            # Restore finished, but its acknowledgement was interrupted.
            if len(deliveries) == 1:
                raise subprocess.TimeoutExpired(command, 18)
            return proc

        with patch.object(server.current, "agent", side_effect=controller), \
                patch.object(server.current.subprocess, "run", side_effect=deliver), \
                patch.object(native, "binaries", return_value=(Path(sys.executable), Path(sys.executable))):
            preview = self.preview()
            first = self.app.call("import_here", dict(preview, network="keep"))
            self.assertEqual(first["cookies"], "pending")
            # Restarting the importer still resumes the same newly allocated account.
            self.app = server.Importer(self.app.root)
            preview = self.preview()
            result = self.app.call("import_here", dict(preview, network="keep"))
            self.assertEqual((result["cookies"], result["cookie_count"], result["network"]), ("restored", 1, "kept"))
            self.assertEqual(created, ["a" * 24])
            self.assertEqual(len(deliveries), 2)
            new_db = guest_home / ".local/share/desktop-profiles" / ("a" * 24) / "home/.mozilla/firefox/default/cookies.sqlite"
            with sqlite3.connect(new_db) as db:
                self.assertEqual(db.execute("select value, originAttributes from moz_cookies").fetchall(),
                                 [("SECRET", "^partitionKey=(https,google.com)")])
                db.execute("delete from moz_cookies")
            # Reopening the same import must not resurrect a logged-out session.
            with self.assertRaisesRegex(bundle.ImportFailure, "已导入"):
                self.app.call("import_here", dict(self.preview(), network="keep"))
            self.assertEqual(len(deliveries), 2)
            with sqlite3.connect(new_db) as db:
                self.assertEqual(db.execute("select count(*) from moz_cookies").fetchone(), (0,))
        self.assertEqual(old_db.read_bytes(), old_data)
        self.assertFalse(self.app.root.exists())
        for file in (self.root / "browser-imports").glob("*.json"):
            self.assertNotIn(b"SECRET", file.read_bytes())

    def test_in_place_requires_a_decision_and_preserves_network(self):
        p = self.preview()
        for decision in [None, "replace", "yes"]:
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", dict(p, network=decision))
        self.assertFalse(self.app.root.exists())
        with patch.object(server.current, "agent", side_effect=[
                {"ready": True, "vm_running": True},
                {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}}]) as api, \
                patch.object(server.current, "restore_cookies", return_value=1):
            result = self.app.call("import_here", dict(p, network="keep"))
            self.assertEqual(result["network"], "kept")
            self.assertEqual(api.call_count, 2)
            self.assertEqual(api.call_args.args, (self.root, "request", "POST", "/api/claude-account-browsers"))
            self.assertEqual(api.call_args.kwargs["body"], {"label": "Example"})
            self.assertNotIn("SECRET", json.dumps(result))
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", dict(p, network="keep"))
        self.assertFalse(self.app.root.exists())

    def test_legacy_vmess_keeps_local_relays_and_only_replaces_exit(self):
        self.path.write_text(json.dumps(fixture(with_line)))
        p = self.preview()
        self.assertTrue(p["can_replace"])
        self.assertTrue(p["needs_front"])
        self.assertNotIn(TEST_UUID, json.dumps(p))
        local_route = [{"relay": {"strategy": "fallback", "node_ids": ["a", "b"]}},
                       {"node_id": "middle-2"}, {"node_id": "previous"}]
        expected = local_route[:-1] + [{"node_id": "new"}]
        self.app.preview[1]["local_route"] = local_route
        replies = [{"network_paused": False, "ready": True, "vm_running": True},
            {"route_hops": local_route},
            {"http_status": 200, "body": {"account_id": "a" * 24, "id": "a" * 24, "browser_profile": True}},
            {"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}},
            {"sources": [{"id": "old", "nodes": [{"id": "else"}]},
                         {"id": "incoming", "nodes": [{"id": "new"}]}], "route_hops": local_route},
            {}, {"selected": "new", "network_open": True, "route_hops": expected}]
        with patch.object(server.current, "agent", side_effect=replies) as api, \
                patch.object(server.current, "restore_cookies", return_value=1):
            result = self.app.call("import_here", dict(p, network="replace"))
        self.assertEqual(result["network"], "selected")
        self.assertNotIn(TEST_UUID, json.dumps(result))
        self.assertEqual(api.call_args_list[5].args[1:], ("call", "proxy.route"))
        self.assertEqual(api.call_args_list[5].kwargs["body"], {"hops": expected})
        source = api.call_args_list[3].kwargs["body"]
        self.assertIn(TEST_UUID, source["content"])
        self.assertNotIn("SECRET", source["content"])

    def test_unsupported_chain_cannot_be_imported_as_single_hop(self):
        def change(data):
            with_line(data)
            data["proxyConfig"]["mihomoNode"]["relayId"] = "upstream"
        self.path.write_text(json.dumps(fixture(change)))
        p = self.preview()
        self.assertFalse(p["can_replace"])
        with patch.object(server.current, "agent") as api, self.assertRaises(bundle.ImportFailure):
            self.app.call("import_here", dict(p, network="replace"))
        api.assert_not_called()

    def test_unbound_browser_and_existing_account_are_untouched(self):
        p = self.preview()
        registry = self.root / "claude-accounts.json"
        for roster in ({"accounts": [], "unbound_browser": "a" * 24},
                       {"accounts": [{"label": "eXaMpLe", "status": "active"}]}):
            registry.write_text(json.dumps(roster))
            with patch.object(server.current, "agent") as api, self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", dict(p, network="keep"))
            api.assert_not_called()
            self.assertEqual(json.loads(registry.read_bytes()), roster)

    def test_route_failure_does_not_repeat_creation_or_claim_connectivity(self):
        self.path.write_text(json.dumps(fixture(with_line)))
        p = self.preview()
        local_route = [{"node_id": "relay"}, {"node_id": "old-exit"}]
        self.app.preview[1]["local_route"] = local_route
        args = dict(p, network="replace")
        with patch.object(server.current, "agent", return_value={"network_paused": True}) as api:
            with self.assertRaisesRegex(bundle.ImportFailure, "暂停"):
                self.app.call("import_here", args)
            self.assertEqual(api.call_count, 1)
        replies = [{"network_paused": False, "ready": True, "vm_running": True},
            {"route_hops": local_route},
            {"http_status": 200, "body": {"account_id": "b" * 24, "id": "b" * 24, "browser_profile": True}},
            {"proxy_import": {"source_id": "incoming", "imported": 1, "skipped": 0}},
            {"sources": [{"id": "incoming", "nodes": [{"id": "new"}]}], "route_hops": local_route},
            bundle.ImportFailure("failed check"), {"selected": "new", "network_open": False,
                 "route_hops": [{"node_id": "relay"}, {"node_id": "new"}]}]
        with patch.object(server.current, "agent", side_effect=replies), \
                patch.object(server.current, "restore_cookies", return_value=1):
            self.assertEqual(self.app.call("import_here", args)["network"], "pending")
            with self.assertRaisesRegex(bundle.ImportFailure, "失效"):
                self.app.call("import_here", args)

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

    def test_plan_only_no_config_or_grants(self):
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
        self.assertNotIn("TEST-GRANT", json.dumps(self.app.preview))
        with patch.object(native, "start", side_effect=self.initialize):
            result = self.app.call("create_profile", info)
        root = self.app.root / result["id"]
        self.assertFalse((root / "plugins").exists())
        for file in root.rglob("*"):
            if file.is_file():
                for forbidden in (b"TEST-GRANT", b"DANGER", b"SECRET", b"Europe/Paris", b"fr-FR"):
                    self.assertNotIn(forbidden, file.read_bytes())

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
        path.mkdir()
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
        with sqlite3.connect(dbpath) as db:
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
