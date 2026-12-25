"""Synthetic device migration and package round trips."""
import json
import importlib.util
import os
import secrets
import shutil
from pathlib import Path
import subprocess
from unittest.mock import patch
import tempfile
import unittest
import base64
import sqlite3
from contextlib import closing
import time

from scripts.test_environment_import import bundle, native, server, restore, fixture, PASSWORD, TEST_UUID, with_exit


DEVICE = {"hostname": "DESKTOP-TEST", "uuid": TEST_UUID, "macAddress": "02:01:02:03:04:05",
          "gatewayMacAddress": "06:01:02:03:04:05", "systemSerial": "SERIAL123456",
          "boardSerial": "BOARD1234567", "chassisSerial": "FRAME1234567"}
MID = "1234567890abcdef0123456789abcdef"


def device_package(data):
    with_exit(data)
    data["cageIdentity"].update(vmGuestIdentity=dict(DEVICE, machineId=MID),
                                vmMachineId=MID, vmHostname=DEVICE["hostname"],
                                boundCountry="MY", boundTimezone="Asia/Kuala_Lumpur",
                                browserEngine="vm", rules={"name": "PRIVATE"})


class LaunchingApplicationTest(unittest.TestCase):
    def load_native(self, executable):
        spec = importlib.util.spec_from_file_location("migration_native", native.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"WORKBENCH_EXECUTABLE": str(executable)}):
            spec.loader.exec_module(module)
            self.assertNotIn("WORKBENCH_EXECUTABLE", os.environ)
        return module

    def test_commands_and_windows_follow_the_launching_installation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "Second installation"
            profile = root / "profile"
            profile.mkdir(parents=True)
            (profile / "config.json").write_text("{}")
            for platform, backend, window in (
                ("darwin", "Test.app/Contents/Resources/cage", "Test.app/Contents/MacOS/Cage"),
                ("win32", "resources/cage.exe", "Cage.exe"),
                ("linux", "cage", "cage-desktop"),
            ):
                cli, desktop = root / backend, root / window
                for file in (cli, desktop):
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.touch()
                tool = self.load_native(cli)
                with self.subTest(platform=platform), patch.object(tool.sys, "platform", platform), \
                        patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True), \
                        patch.object(subprocess, "Popen") as launch:
                    self.assertEqual(tool.binaries(), (cli, desktop))
                    tool.start(profile)
                    self.assertEqual(launch.call_args.args[0], [str(desktop)])
                    self.assertEqual(launch.call_args.kwargs["env"]["CLAUDE_CAGE_CONFIG"], str(profile / "config.json"))
                    cli.unlink()
                    with self.assertRaises(bundle.ImportFailure):
                        tool.binaries()

    def test_no_fallback_to_another_installation(self):
        for path in ("", "relative/cage"):
            with self.assertRaises(bundle.ImportFailure):
                self.load_native(path).binaries()


class MigrationTest(unittest.TestCase):
    def test_ssh_migration_checks_remote_network_and_reuses_receipt(self):
        import transfer
        remote = self.root / "remote"
        remote.mkdir()
        identifier = "a" * 24
        source = dict(id=identifier, label="Selected", email="selected@example.org", proxy_node_id="PRIVATE")
        (self.root / "claude-accounts.json").write_text(json.dumps({"accounts": [source]}))
        account = server.current.portable_accounts(self.root)[identifier]
        with patch.object(server.current, "export_account", return_value={}), \
                self.assertRaisesRegex(bundle.ImportFailure, "没有可导出"):
            transfer.prepare(self.root, source)
        state = {"engine": "firefox", "files": {"cookies.sqlite": base64.b64encode(b"synthetic").decode()}}
        with patch.object(server.current, "export_account", return_value={"browserState": state,
                "cage": {k:v for k,v in account.items() if not k.startswith("_")}}):
            prepared = transfer.prepare(self.root, source)
            with self.assertRaisesRegex(bundle.ImportFailure, "已变化"):
                transfer.prepare(self.root, dict(source, email="other@example.org"))
        self.assertNotIn("PRIVATE", json.dumps(prepared))
        self.assertNotIn("synthetic", json.dumps(prepared))
        self.assertEqual(prepared["summary"], dict(label="Selected", browser=True, code=False, desktop=False))
        self.assertEqual(list(self.root.rglob("*.cagepkg")), [self.source])
        catalog = remote / "claude-accounts.json"
        records = [{"id": "b"*24, "label": "Existing"}]
        catalog.write_text(json.dumps({"accounts": records}))
        online = False
        def controller(profile, *args, **kwargs):
            self.assertEqual(profile, remote)
            if args == ("call", "status"):
                return dict(vm_running=True, ready=True, portable_browser_state=1)
            if args == ("call", "proxy.status"):
                return dict(network_open=online)
            self.assertEqual(args, ("request", "POST", "/api/claude-account-browsers"))
            records.append(dict(id="c"*24, label="Selected", browser_instance_id="d"*24))
            catalog.write_text(json.dumps({"accounts": records}))
            return dict(http_status=200, body=dict(account_id="c"*24, id="d"*24, browser_profile=True))
        with patch.object(server.current, "agent", side_effect=controller), \
                patch.object(server.current, "restore_data", side_effect=[OSError(), dict(cookie_count=0)]) as restore_login:
            with self.assertRaisesRegex(bundle.ImportFailure, "网络尚未就绪"):
                transfer.receive(remote, prepared["transfer"])
            self.assertEqual(len(records), 1)
            online = True
            self.assertEqual(transfer.receive(remote, prepared["transfer"])["cookies"], "pending")
            self.assertEqual(transfer.receive(remote, prepared["transfer"])["cookies"], "restored")
            self.assertEqual(restore_login.call_args.kwargs["browser_state"]["files"], state["files"])
            with self.assertRaisesRegex(bundle.ImportFailure, "已导入"):
                transfer.receive(remote, prepared["transfer"])
            self.assertEqual([a["label"] for a in records], ["Existing", "Selected"])
            with self.assertRaisesRegex(bundle.ImportFailure, "只接受"):
                transfer.receive(remote, {"password": PASSWORD, "package": self.source.read_text()})

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = server.Importer(self.root / "imports")
        caps = patch.object(self.app, "capabilities", return_value={"migration": 1, "disk": True, "restore": True})
        caps.start()
        self.addCleanup(caps.stop)
        self.source = self.root / "original.cagepkg"
        self.source.write_text(json.dumps(fixture(device_package, 10000)))

    def preview(self, path):
        with patch.object(native, "dialog", side_effect=[str(path), PASSWORD]):
            return self.app.call("preview_package", {})

    def test_conflicting_machine_ids_do_not_create_an_unrelated_device(self):
        def conflict(data):
            device_package(data)
            data["cageIdentity"]["vmMachineId"] = "a" * 32
        with self.assertRaisesRegex(bundle.ImportFailure, "不一致"):
            bundle.unpack(json.dumps(fixture(conflict, 10000)), PASSWORD)

    def test_migration_preview_keeps_raw_identifiers_private(self):
        info = self.preview(self.source)
        self.assertTrue(info["has_device"])
        self.assertEqual(info["country"], "MY")
        self.assertEqual(info["timezone"], "Asia/Kuala_Lumpur")
        for item in [*DEVICE.values(), MID, "PRIVATE", "SECRET", "EXIT-PASS"]:
            self.assertNotIn(item, json.dumps(info))
        self.assertEqual(self.app.preview[1]["migration"], {"hardware": DEVICE, "machineId": MID})

    def test_export_roundtrip(self):
        snapshot = dict(migration=dict(hardware=DEVICE, machineId=MID), width=1600, height=900,
                        browserWidth=1024, browserHeight=720, webgl="disabled", canvas="blocked",
                        country="MY", timezone="Asia/Kuala_Lumpur", proxy="PRIVATE")
        target = self.root / "saved.cagepkg"
        with patch.object(native, "snapshot", return_value=snapshot), \
                patch.object(native, "dialog", side_effect=[str(target), PASSWORD, PASSWORD]):
            result = self.app.call("export_package", {"source": "device"})
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertNotIn(MID, target.read_text())
        with self.assertRaises(bundle.ImportFailure):
            bundle.unpack(target.read_bytes(), "wrong-key")
        info = self.preview(target)
        self.assertFalse(info["can_replace"])
        self.assertTrue(info["device_only"])
        settings = self.app.preview[1]
        self.assertEqual(settings["migration"], snapshot["migration"])
        self.assertNotIn("PRIVATE", json.dumps(settings))
        self.assertEqual(settings["display"]["browser_width"], 1024)
        with self.assertRaises(bundle.ImportFailure):
            self.app.call("import_here", info)
        with patch.object(native, "dialog", side_effect=[str(target), PASSWORD, PASSWORD]), \
                patch.object(native, "snapshot", return_value=snapshot), self.assertRaises(bundle.ImportFailure):
            self.app.call("export_package", {"source": "device"})
        self.assertEqual(self.preview(target)["width"], 1600)

    @unittest.skipUnless(os.getenv("MIGRATION_TEST_CLI"), "Requires a built local CLI")
    def test_stopped_workbench_imports_one_exit_with_its_own_cli(self):
        cli = Path(os.environ["MIGRATION_TEST_CLI"]).resolve()
        profile = self.root.resolve()
        config = profile / "config.json"
        env = dict(os.environ, CLAUDE_CAGE_CONFIG=str(config), WORKBENCH_EXECUTABLE="unrelated")

        def agent(*args, data=None):
            command = [cli, "agent", *args, "--config", str(config)]
            if data is not None:
                command.extend(["--input", "-"])
            result = subprocess.run(command, env=env, capture_output=True, timeout=50,
                                    input=json.dumps(data).encode() if data is not None else b"")
            reply = json.loads(result.stdout)
            self.assertEqual(result.returncode, 0, reply.get("error", {}).get("code"))
            self.assertEqual(Path(reply["config_path"]), config)
            return reply.get("data")

        def page(name, **arguments):
            request = dict(plugin="environment-import", view="importer", method="tools/call",
                           name=name, arguments=arguments)
            body = agent("request", "POST", "/api/host-tools/call", data=request)["body"]
            self.assertFalse(body.get("isError"), body.get("content"))
            return body["structuredContent"]

        agent("init")
        target = profile / "plugins/environment-import"
        shutil.copytree(Path(native.__file__).parent, target, ignore=shutil.ignore_patterns("__pycache__"))
        # Substitute only the OS dialogs in this disposable plugin copy.
        with (target / "native.py").open("a", encoding="utf-8") as source:
            source.write(f"\ndef dialog(secret, *args, **kwargs):\n    return {PASSWORD!r} if secret else {str(self.source)!r}\n")
        try:
            agent("service.start")
            password = secrets.token_urlsafe(24)
            agent("call", "account.create", data=dict(username="tester", password=password, confirm_password=password))
            def with_logins(data):
                device_package(data)
                google = data["portableBrowserCookies"][0]
                google.update(name="SID", topFrameSiteKey="")
                data["portableBrowserCookies"].append(dict(google, hostKey=".claude.ai", name="sessionKey"))
            self.source.write_text(json.dumps(fixture(with_logins, 10000)))
            info = page("preview_package")
            self.assertIs(info["google_session"], True)
            self.assertIs(info["web_session"], True)
            self.assertNotIn("SECRET", json.dumps(info))
            page("cancel_preview")
            self.source.write_text(json.dumps(fixture(device_package, 10000)))
            info = page("preview_package")
            self.assertIs(info["google_session"], False)
            self.assertIs(info["web_session"], False)
            preview = info["preview"]
            node = page("prepare_network", preview=preview)["exit_node_id"]
            self.assertTrue(node)
            self.assertEqual(page("prepare_network", preview=preview)["exit_node_id"], node)
            sources = agent("call", "proxy.status")["sources"]
            self.assertEqual([n["id"] for source in sources for n in source["nodes"]], [node])
            # On Windows an elevated importer used to leave a group-owned
            # guest profile that the launching workbench refused to load.
            label = "独立环境 QA"
            created = page("create_profile", preview=preview, label=label)
            self.assertEqual(page("list_profiles")["profiles"], [created])
            imported = profile / "imports" / created["id"]
            check = subprocess.run([cli, "info", "--check-migration"], capture_output=True,
                                   env=dict(env, CLAUDE_CAGE_CONFIG=str(imported / "config.json")),
                                   timeout=15, check=True)
            self.assertEqual(json.loads(check.stdout)["migration"], 1)
            self.assertEqual(json.loads((imported / "claude-accounts.json").read_bytes())["accounts"][0]["label"], label)
            self.assertFalse((profile / "claude-accounts.json").exists())
            self.assertFalse(agent("call", "status")["vm_running"])
        finally:
            closed = subprocess.run([cli, "prepare-update", "--json"], env=env, capture_output=True, timeout=20)
            self.assertEqual(json.loads(closed.stdout)["status"], "prepared")

    @unittest.skipUnless(os.getenv("MIGRATION_TEST_CLI"), "Requires a built local CLI")
    def test_real_cli_accepts_only_valid_unopened_devices(self):
        cli = Path(os.environ["MIGRATION_TEST_CLI"])
        info = self.preview(self.source)
        with patch.object(native, "binaries", return_value=(cli,cli)):
            created = self.app.call("create_profile", info)
            profile = self.app.root / created["id"]
            guest = json.loads((profile / "guest-profile.json").read_bytes())
            self.assertEqual(guest["migration"], dict(hardware=DEVICE, machineId=MID))
            config = json.loads((profile / "config.json").read_bytes())
            self.assertEqual(config["exit_policy"]["country_code"], "MY")
            self.assertEqual(config["timezone"], "Asia/Kuala_Lumpur")
            self.assertNotIn("EXIT-PASS", json.dumps(config))
            info = self.preview(self.source)
            self.app.preview[1]["migration"]["hardware"]["macAddress"] = "ff:ff:ff:ff:ff:ff"
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("create_profile", dict(info, label="Invalid"))
            self.assertEqual(self.app.call("list_profiles", {})["profiles"], [created])

    def test_repackage_user_selected_account_excludes_network(self):
        source = bundle.unpack(self.source.read_bytes(), PASSWORD, for_export=True)
        snapshot = dict(migration=dict(hardware=DEVICE, machineId=MID), width=1600, height=900,
                        browserWidth=1024, browserHeight=720, webgl="native", canvas="native",
                        country="MY", timezone="Asia/Kuala_Lumpur")
        content = bundle.export_payload(snapshot, source)
        self.assertFalse(content["deviceOnly"])
        for key in ["proxyConfig", "keyringUnlockSecret", "workspaceFiles", "PRIVATE", "EXIT-PASS"]:
            self.assertNotIn(key, json.dumps(content))
        decoded = bundle.unpack(bundle.pack(content, PASSWORD), PASSWORD)
        self.assertEqual(decoded["cookies"], source["settings"]["cookies"])
        self.assertIsNone(decoded["node"])
        snapshot["migration"]["machineId"] = "b" * 32
        with self.assertRaises(bundle.ImportFailure):
            bundle.export_payload(snapshot, source)

    def test_account_added_during_preview_blocks_device_change(self):
        info = self.preview(self.source)
        self.assertTrue(info["can_overwrite"])
        (self.root / "claude-accounts.json").write_text(json.dumps({"accounts": [{"id": "existing"}]}))
        with patch.object(server.current, "agent") as api, self.assertRaises(bundle.ImportFailure):
            self.app.call("migrate_device", info)
        api.assert_not_called()
        self.assertFalse(self.preview(self.source)["can_overwrite"])

    def test_device_only_reports_package_exit_after_successful_restart(self):
        def change(data):
            device_package(data)
            data.update(deviceOnly=True, portableBrowserCookies=[])
        self.source.write_text(json.dumps(fixture(change, 10000)))
        info = self.preview(self.source)
        replies = [{"proxy_import": {"source_id": "added", "imported": 1, "skipped": 0}},
                   {"sources": [{"id": "added", "nodes": [{"id": "out"}]}]},
                   {"network_open": True, "selected": "out"},
                   {"http_status": 200, "body": {"kind": "device-migration", "id": "job"}},
                   {"id": "job", "running": True}, {"id": "job", "running": False}]
        with patch.object(server.current, "agent", side_effect=replies):
            self.app.call("prepare_network", info)
            self.app.call("migrate_device", info)
            self.assertNotIn("imported_exit", self.app.call("migration_status", info))
            done = self.app.call("migration_status", info)
        self.assertEqual(done["imported_exit"], {"name": "SOCKS5 · US", "address": "198.51.100.24:10800"})
        self.assertIsNone(self.app.preview)

    def test_account_waits_for_device_verification(self):
        info = self.preview(self.source)
        self.app.preview[1]["network_prepared"] = True
        responses = [{"network_open": True}, {"http_status": 200, "body": {
            "kind": "device-migration", "id": "job", "running": True}},
            {"id": "job", "running": True}, {"id": "job", "running": False}]
        with patch.object(server.current, "agent", side_effect=responses), \
                patch.object(server.current, "create", return_value={"label": "Done"}) as create:
            self.app.call("migrate_device", info)
            self.assertTrue(self.app.call("migration_status", info)["running"])
            with self.assertRaises(bundle.ImportFailure):
                self.app.call("import_here", info)
            create.assert_not_called()
            self.assertFalse(self.app.call("migration_status", info)["running"])
            self.app.call("import_here", info)
            create.assert_called_once()

    def test_disk_backup_requires_confirmation_from_process(self):
        from io import BytesIO
        from unittest.mock import Mock
        for code in (0, 1):
            proc = Mock(returncode=code, stdout=BytesIO(b'{"backed_up":true}'))
            proc.poll.side_effect = [None, code]
            with patch.object(native, "export", return_value=proc):
                self.assertTrue(self.app.call("export_package", {"source": "disk"})["running"])
                self.assertTrue(self.app.call("backup_status", {})["running"])
                if code:
                    with self.assertRaises(bundle.ImportFailure):
                        self.app.call("backup_status", {})
                else:
                    self.assertFalse(self.app.call("backup_status", {})["running"])

    def test_windows_diagnostic_stays_local_and_never_copies_secrets(self):
        info = self.preview(self.source)
        (self.root / "config.json").write_text("{}")
        failure = PermissionError(13, "EXIT-PASS", r"D:\Research\secret-user\cage.exe")
        failure.winerror = 5
        with patch.object(native, "binaries", side_effect=failure):
            reply = self.app.respond("tools/call", {"name": "prepare_network", "arguments": info})
        self.assertTrue(reply["isError"])
        message = reply["content"][0]["text"]
        self.assertIn("PermissionError", message)
        self.assertIn("winerror=5", message)
        log = (self.root / "environment-import-error.json").read_text()
        self.assertIn("proxy.import", log)
        self.assertIn("current.py", log)
        for secret in ("EXIT-PASS", "secret-user", "Research", "198.51.100.24", str(self.root)):
            self.assertNotIn(secret, log + message)

    def test_cli_failure_and_malformed_output_have_different_diagnostics(self):
        (self.root / "config.json").write_text("{}")
        for code, output, expected in (
            (1, b'{"status":"error","error":{"code":"account_locked","http_status":423,"message":"SECRET"}}', "account_locked"),
            (1, b'{"status":"error","error":{"code":"controller_mismatch","message":"SECRET"}}', "controller_mismatch"),
            (0, b"SECRET (bad output)", "JSONDecodeError"),
            (0, json.dumps({"config_path": str(self.root / "config.json"), "status":"completed",
                            "data":{}}).encode(), "proxy_import"),
        ):
            info = self.preview(self.source)
            with patch.object(native, "binaries", return_value=(Path("cage.exe"), None)), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, output, b"SECRET")):
                reply = self.app.respond("tools/call", {"name":"prepare_network","arguments":info})
            self.assertTrue(reply["isError"])
            self.assertIn(expected, reply["content"][0]["text"])
            self.assertNotIn("SECRET", json.dumps(reply) + (self.root / "environment-import-error.json").read_text())

    def test_retry_only_queries_status_and_local_choice_skips_import(self):
        info = self.preview(self.source)
        response = {"proxy_import": {"source_id": "added", "imported": 1, "skipped": 0}}
        with patch.object(server.current, "agent", side_effect=[response, OSError(), {
                "sources": [{"id": "added", "nodes": [{"id": "out"}]}]}]) as api:
            self.assertTrue(self.app.respond("tools/call", {"name":"prepare_network","arguments":info})["isError"])
            self.assertEqual(self.app.call("prepare_network", info), {"exit_node_id":"out"})
            self.assertEqual([c.args[2] for c in api.call_args_list], ["proxy.import","proxy.status","proxy.status"])
        with patch.object(server.current, "agent") as api:
            self.assertEqual(self.app.call("use_local_network", info), {"exit_node_id":""})
            self.assertFalse(self.app.preview[1].get("network_node"))
            api.assert_not_called()
        with patch.object(server.current, "agent", side_effect=[{"ready":True,"vm_running":True},{"network_open":False}]), \
                self.assertRaisesRegex(bundle.ImportFailure, "尚未就绪"):
            self.app.call("import_here", info)

    def test_windows_config_and_running_application_on_separate_drives(self):
        import sys
        from pathlib import PureWindowsPath

        class LocalWindowsPath(PureWindowsPath):
            def exists(self):
                return self.name != "client-only"

            def is_file(self):
                return True

            def is_symlink(self):
                return False

        profile = LocalWindowsPath(r"C:\Users\研究者\.claude-cage")
        config = profile / "config.json"
        def run(command, **opts):
            self.assertEqual(command[0], r"D:\Cage\App\resources\cage.exe")
            self.assertEqual(command[command.index("--config") + 1], str(config))
            self.assertNotIn("EXIT-PASS", str(command))
            result = dict(status="completed", config_path=str(config), data={"network_open":True})
            return subprocess.CompletedProcess(command, 0, json.dumps(result).encode(), b"")

        with patch.object(native, "_EXECUTABLE", r"D:\Cage\App\resources\cage.exe"), patch.object(sys, "platform", "win32"), \
                patch.object(native, "Path", LocalWindowsPath), patch.object(server.current, "Path", LocalWindowsPath), \
                patch.object(subprocess, "run", side_effect=run):
            self.assertTrue(server.current.agent(profile, "call", "proxy.status")["network_open"])

    def test_export_selected_live_account_with_device_does_not_need_original(self):
        self.source.unlink()
        selected = {"id": "d"*24, "email": "me@example.org", "label":"工作", "browser_label":"账号浏览器",
                    "browser_instance_id": "b"*24, "desktop_instance_id": "c"*24,
                    "profile_id": "e"*24, "organization":"Example", "plan":"pro", "proxy_node_id":"PRIVATE"}
        catalog = self.root / "claude-accounts.json"
        catalog.write_text(json.dumps({"accounts":[{"id": "a"*24, "label":"Other"},selected],
                                       "desktop_labels":{"c"*24:"桌面"}}))
        snapshot = dict(migration=dict(hardware=DEVICE, machineId=MID), width=1600, height=900,
                        browserWidth=1024, browserHeight=720, webgl="native", canvas="native",
                        country="MY", timezone="Asia/Kuala_Lumpur")
        home = self.root / 'source-home'
        browser = home / ('.local/share/desktop-profiles/' + 'b'*24 + '/home/.mozilla/firefox/default')
        browser.mkdir(parents=True)
        with closing(sqlite3.connect(browser / 'cookies.sqlite')) as db, db:
            db.execute('CREATE TABLE moz_cookies (name TEXT, value TEXT, expiry INTEGER)')
            db.execute('INSERT INTO moz_cookies VALUES (?, ?, ?)', ('sessionKey', 'BROWSER-GRANT', int(time.time()) + 86400))
        storage = browser / 'storage/default/https+++claude.ai/ls'
        storage.mkdir(parents=True)
        (storage / 'data.sqlite').write_bytes(b'WEBSITE-STATE')
        code = home / ('.local/share/workbench/claude-accounts/' + 'e'*24 + '/config')
        code.mkdir(parents=True)
        (code / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {'accessToken': 'CODE-GRANT', 'refreshToken': 'REFRESH-GRANT'}}))
        (code / 'settings.json').write_text('PRIVATE-PROXY-SETTINGS')
        desktop = home / ('.local/share/desktop-profiles/' + 'c'*24 + '/data')
        desktop.mkdir(parents=True)
        (desktop / 'Cookies').write_bytes(b'ENCRYPTED-DESKTOP-GRANT')
        desktop_config = {'oauth:tokenCache': 'ENCRYPTED-OAUTH-GRANT', 'oauth:tokenCacheV2': 'ENCRYPTED-V2-GRANT',
                          'oauth:staleSessionLatch': 'SIGNED-OUT-MARKER', 'proxy': 'PRIVATE-DESKTOP-CONFIG',
                          'mcpServers': {'private': 'PRIVATE-COMMAND'}}
        (desktop / 'config.json').write_text(json.dumps(desktop_config))
        (desktop / ('wipe-owed-oauth-tokenCache.' + 'f'*64)).touch()
        key = {'label': 'Claude Safe Storage', 'attributes': {'application': 'Claude'},
               'secretBase64': base64.b64encode(b'KEYRING-GRANT').decode(), 'contentType': 'text/plain'}
        calls = []
        def controller(profile, *args, **kwargs):
            calls.append(args)
            if args == ('call', 'status'):
                return {'account_locked': False, 'ready': True, 'vm_running': True, 'portable_browser_state': 1}
            if args == ('request', 'GET', '/api/desktop-instances'):
                return {'http_status': 200, 'body': {'instances': [dict(id='b'*24, running=True, browser_only=True), dict(id='c'*24, running=False)]}}
            return {'http_status': 200}
        def guest(profile, data, *args):
            if data['operation'] == 'inventory':
                return restore.login_inventory(data, home)
            if data['operation'] == 'secrets':
                return {'secrets': [key]}
            with patch.object(restore.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'inactive', '')):
                return restore.snapshot_account(data, home)
        with patch.object(server.current, "agent", side_effect=controller), \
                patch.object(server.current, 'guest_login_data', side_effect=guest), \
                patch.object(native, "snapshot", return_value=snapshot) as device, \
                patch.object(native, "select", side_effect=AssertionError("asked for original")):
            choices = self.app.call("export_choices", {})["accounts"]
            self.assertNotIn(selected["id"], json.dumps(choices))
            for source in ("local", "local_device"):
                path = self.root / (source+".cagepkg")
                with patch.object(native, "dialog", side_effect=[str(path), PASSWORD, PASSWORD]):
                    args = dict(source=source, selection=choices[1]["selection"])
                    self.assertTrue(self.app.call("export_current",args)['running'])
                    self.app.export_job.result(timeout=10)
                    exported = self.app.call('export_status', {})
                    self.assertFalse(exported['cancelled'])
                    self.assertEqual(exported['included'], dict(browser=True, code=True, desktop=True))
                data = bundle.unpack(path.read_bytes(),PASSWORD)
                self.assertEqual(data["email"],"me@example.org")
                self.assertEqual(data["browser_label"],"账号浏览器")
                self.assertEqual(data["desktop_label"],"桌面")
                self.assertEqual(data["organization"],"Example")
                self.assertIsNone(data["node"])
                self.assertEqual(data["migration"], snapshot["migration"] if source=="local_device" else None)
                self.assertNotIn(b"me@example.org",path.read_bytes())
                self.assertEqual(data['code_auth']['credentials']['claudeAiOauth']['refreshToken'], 'REFRESH-GRANT')
                target_home = self.root / ('target-' + source)
                result = restore.restore_account(dict(account='f'*24, cookies=data['cookies'], browser_state=data['browser_state'],
                    code_auth=data['code_auth'], desktop_auth=data['desktop_auth']), target_home)
                self.assertEqual((result['code'], result['desktop']), ('restored', 'queued'))
                restored_browser = next(target_home.rglob('cookies.sqlite'))
                with closing(sqlite3.connect(restored_browser)) as db:
                    self.assertEqual(db.execute('SELECT value FROM moz_cookies').fetchone(), ('BROWSER-GRANT',))
                self.assertEqual(next(target_home.rglob('data.sqlite')).read_bytes(), b'WEBSITE-STATE')
                self.assertEqual(next(target_home.rglob('Cookies')).read_bytes(), b'ENCRYPTED-DESKTOP-GRANT')
                self.assertEqual(json.loads(next(target_home.rglob('authorization.json')).read_bytes())['secrets'], [key])
                restored_config = json.loads(next(target_home.rglob('config.json')).read_bytes())
                self.assertEqual(restored_config, {k:v for k,v in desktop_config.items() if k.startswith('oauth:')})
                self.assertEqual(len(list(target_home.rglob('wipe-owed-oauth-tokenCache.*'))), 1)
                self.assertNotIn('PRIVATE', json.dumps(data))
                with patch.object(native, 'select', return_value=data):
                    self.assertNotIn('GRANT', json.dumps(self.app.call('preview_package', {})))
            self.assertEqual(sum(c[-1].endswith('/browser') for c in calls if c[0] == 'request'), 2)
            self.assertEqual(device.call_count,1)
            catalog.write_text('{"accounts":[]}')
            with self.assertRaisesRegex(bundle.ImportFailure,"变化"):
                self.app.call("export_current",args)

    def test_legacy_plugin_never_modifies_an_existing_guest(self):
        import legacy
        with patch.object(self.app,"capabilities",return_value={"legacy":True}):
            info = self.preview(self.source)
            self.assertTrue(info["legacy"])
            self.assertFalse(info["can_overwrite"])
        template = "provision:\n- mode: dependency\n  script: 'echo ok'\nguestIdentity:\n" + "".join(
            f"  {k}: {v}\n" for k,v in dict(DEVICE, hostname="DESKTOP-A").items())
        device = self.app.preview[1]["migration"]
        rendered = legacy.render(template, device)
        self.assertEqual(legacy.hardware(rendered)[1],DEVICE)
        self.assertIn(MID,rendered)
        self.assertNotIn(MID,template)
        with self.assertRaises(bundle.ImportFailure):
            legacy.render(template,dict(device,machineId="0"*30+";x"))
        with self.assertRaises(bundle.ImportFailure):
            legacy.render(template,dict(device,hardware=dict(DEVICE,hostname="invalid\nname")))

    def test_browser_restore_resumes_interruption_without_resurrecting_signed_out_data(self):
        home = self.root / 'target'
        home.mkdir()
        state = {'engine': 'chrome', 'files': {'Default/Network/Cookies': base64.b64encode(b'logged-in').decode()},
                 'secrets': [{'label': 'Chrome', 'attributes': {'application': 'chrome'}, 'secretBase64': 'dGVzdA=='}]}
        publish = restore.publish
        def interrupted(path, data):
            if path.name == 'browser-state.json':
                raise OSError('interrupted after profile publication')
            return publish(path, data)
        with patch.object(restore, 'publish', side_effect=interrupted), self.assertRaises(OSError):
            restore.restore_browser(state, home, 'a'*24)
        restore.restore_browser(state, home, 'a'*24)
        cookies = next(home.rglob('Cookies'))
        cookies.write_bytes(b'signed-out')
        restore.restore_browser(state, home, 'a'*24)
        self.assertEqual(cookies.read_bytes(), b'signed-out')

    def test_browser_snapshot_rejects_executable_settings(self):
        for name in ('../cookies.sqlite', 'prefs.js', 'user.js', 'extensions/tool.js', 'storage/default/file++++project/ls/data.sqlite'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                restore.validate_browser({'engine': 'firefox', 'files': {name: 'dGVzdA=='}})

    def test_browser_snapshot_rejects_linked_data(self):
        home = self.root / 'source'
        browser = home / ('.local/share/desktop-profiles/' + 'a'*24 + '/home/.mozilla/firefox/default')
        browser.mkdir(parents=True)
        private = self.root / 'private'
        private.write_text('other-account')
        try:
            (browser / 'cookies.sqlite').symlink_to(private)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating a test symlink requires Windows Developer Mode or elevation")
            raise
        with patch.object(restore.subprocess, 'run', return_value=subprocess.CompletedProcess([],0,'inactive','')), self.assertRaises(ValueError):
            restore.snapshot_account({'browser': 'a'*24}, home)

    def test_snapshot_includes_login_rows_committed_only_to_sqlite_wal(self):
        root = self.root / 'browser'
        root.mkdir()
        with closing(sqlite3.connect(root / 'cookies.sqlite')) as source:
            source.execute('PRAGMA journal_mode=WAL')
            source.execute('CREATE TABLE login (value TEXT)')
            source.execute('INSERT INTO login VALUES (?)', ('current-session',))
            source.commit()
            self.assertTrue((root / 'cookies.sqlite-wal').exists())
            snapshot = restore.read_login_files(root, 'firefox')
            self.assertEqual(set(snapshot), {'cookies.sqlite'})
            with closing(sqlite3.connect(':memory:')) as target:
                target.deserialize(base64.b64decode(snapshot['cookies.sqlite']))
                self.assertEqual(target.execute('SELECT value FROM login').fetchall(), [('current-session',)])

    def test_old_core_refuses_native_browser_state_instead_of_claiming_import_success(self):
        data = bundle.unpack(self.source.read_bytes(), PASSWORD)
        data['browser_state'] = {'engine': 'firefox', 'files': {}, 'secrets': []}
        with patch.object(native, 'select', return_value=data), patch.object(server.current, 'agent', return_value={}):
            with self.assertRaisesRegex(bundle.ImportFailure, '先更新'):
                self.app.call('preview_package', {})

    def test_export_waits_for_window_close_and_reopens_it_when_snapshot_fails(self):
        account = {'_browser': 'a'*24, '_desktop': '', '_code': '', 'displayName': 'Test'}
        events = []
        def controller(profile, *args, **kwargs):
            if args == ('call', 'status'):
                return dict(ready=True, vm_running=True)
            if args == ('request', 'GET', '/api/desktop-instances'):
                return {'http_status': 200, 'body': {'instances': [dict(id='a'*24, running=True, browser_only=True)]}}
            if args[0] == 'job':
                events.append(args[1] + '-done')
                self.assertGreater(kwargs['deadline'], time.monotonic())
                return {'running': False}
            verb = args[-1].rsplit('/',1)[1]
            events.append(verb)
            return {'http_status': 200, 'body': {'id': verb, 'running': True}}
        def guest(profile, payload):
            if payload['operation'] == 'inventory':
                return {'keyrings': []}
            self.assertEqual(events, ['stop', 'stop-done'])
            raise bundle.ImportFailure('snapshot interrupted')
        with patch.object(server.current, 'portable_accounts', return_value={'b'*24: account}), \
                patch.object(server.current, 'agent', side_effect=controller), \
                patch.object(server.current, 'guest_login_data', side_effect=guest):
            with self.assertRaisesRegex(bundle.ImportFailure, 'interrupted'):
                server.current.export_account(self.root, 'b'*24, account)
        self.assertEqual(events, ['stop', 'stop-done', 'browser', 'browser-done'])

    def test_restore_publishes_only_after_success(self):
        def initialize(profile,initialize):
            (profile/"config.json").write_text("{}")
        with patch.object(native,"start",side_effect=initialize),patch.object(native,"select_restore",return_value={"password":PASSWORD}):
            for ok in (False,True):
                with patch.object(native,"restore",side_effect=None if ok else bundle.ImportFailure("错误")):
                    status=self.app.call("restore_disk",{})
                    self.assertTrue(status["running"])
                    self.app.pending.exception(timeout=5)
                    if not ok:
                        with self.assertRaises(bundle.ImportFailure):
                            self.app.call("profile_status",{})
                        self.assertEqual(list(self.app.root.iterdir()),[])
                    else:
                        result=self.app.call("profile_status",{})
                        self.assertEqual(self.app.call("list_profiles",{})["profiles"],[result["profile"]])
                        self.assertNotIn(PASSWORD,json.dumps(result))
