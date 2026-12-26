#!/usr/bin/env python3
"""Offline unit and adversarial regression tests for Agent Mesh (v1.1.0)."""

from __future__ import annotations

import http.client
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = PLUGIN_ROOT.parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))


def _reload_mesh(state_dir: Path, workbench_dir: Path | None = None):
    os.environ["AGENT_MESH_STATE_DIR"] = str(state_dir)
    if workbench_dir is not None:
        os.environ["AGENT_MESH_WORKBENCH_DATA_DIR"] = str(workbench_dir)
    else:
        os.environ.pop("AGENT_MESH_WORKBENCH_DATA_DIR", None)
    os.environ.pop("AGENT_MESH_ACTIVE_PROJECT_DIR", None)

    for name in sorted(list(sys.modules), key=len, reverse=True):
        if name == "mesh_core" or name.startswith("mesh_core.") or name == "server":
            sys.modules.pop(name, None)

    import mesh_core  # noqa: F401
    import server
    return sys.modules["mesh_core"], server


class ManifestAndToolsTests(unittest.TestCase):
    def test_tools_json_matches_server_and_reserved_words_clean(self) -> None:
        import build
        import server

        tools_path = PLUGIN_ROOT / "tools.json"
        self.assertTrue(tools_path.is_file(), "tools.json must exist")
        tools_data = json.loads(tools_path.read_text(encoding="utf-8"))
        self.assertEqual(tools_data.get("tools"), server.TOOLS)

        # Verify build.py checks pass (reserved wording + schema) without error.
        manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        cmd = manifest["contributes"]["mcpServers"][0]["command"]
        self.assertNotIn("${PROJECT_DIR}", " ".join(cmd))
        self.assertEqual(manifest["version"], "1.1.0")
        build.check_tools_file(PLUGIN_ROOT)
        build.load_i18n(PLUGIN_ROOT, "")


class ServerJsonRpcTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.wb_dir = self.root / "workbench"
        self.wb_dir.mkdir(parents=True)
        (self.wb_dir / "config.json").write_text(
            json.dumps({"preferences": {"workspace": str(self.root / "ws_active")}}),
            encoding="utf-8",
        )
        (self.root / "ws_active").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _spawn(self) -> subprocess.Popen[str]:
        env = dict(os.environ)
        env["AGENT_MESH_STATE_DIR"] = str(self.state_dir)
        env["AGENT_MESH_WORKBENCH_DATA_DIR"] = str(self.wb_dir)
        return subprocess.Popen(
            [sys.executable, "-X", "utf8", str(PLUGIN_ROOT / "server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )

    def test_malformed_jsonrpc_and_non_dict_params_do_not_crash(self) -> None:
        proc = self._spawn()
        assert proc.stdin and proc.stdout
        inputs = [
            "{bad json",
            json.dumps(["array-not-object"]),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["bad"]}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mesh_health", "arguments": "bad"}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mesh_health", "arguments": {}}}),
        ]
        out, _ = proc.communicate("\n".join(inputs) + "\n", timeout=10)
        self.assertEqual(proc.returncode, 0)
        replies = [json.loads(line) for line in out.splitlines() if line.strip()]
        by_id = {r.get("id"): r for r in replies}
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[1]["error"]["code"], -32600)
        # Notification without id produced no extra response before id=1
        self.assertEqual(by_id[1]["error"]["code"], -32602)
        self.assertEqual(by_id[2]["error"]["code"], -32602)
        health_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertTrue(health_payload["ok"])
        self.assertEqual(Path(health_payload["active_project_dir"]), (self.root / "ws_active"))

    def test_dynamic_workspace_switch_without_restart(self) -> None:
        with self._spawn() as proc:
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mesh_health", "arguments": {}}}) + "\n")
            proc.stdin.flush()
            first = json.loads(proc.stdout.readline())
            h1 = json.loads(first["result"]["content"][0]["text"])
            self.assertEqual(Path(h1["active_project_dir"]), self.root / "ws_active")

            new_ws = self.root / "ws_switched"
            new_ws.mkdir()
            (self.wb_dir / "config.json").write_text(
                json.dumps({"preferences": {"workspace": str(new_ws)}}),
                encoding="utf-8",
            )
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mesh_health", "arguments": {}}}) + "\n")
            proc.stdin.flush()
            second = json.loads(proc.stdout.readline())
            h2 = json.loads(second["result"]["content"][0]["text"])
            self.assertEqual(Path(h2["active_project_dir"]), new_ws)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.wait(timeout=5)

    def test_wait_executor_isolation_prevents_health_starvation(self) -> None:
        with self._spawn() as proc:
            assert proc.stdin and proc.stdout and proc.stderr
            cid = str(uuid.uuid4())
            # Launch 20 concurrent wait_reply calls (>16 rpc_executor size), then a health call.
            for idx in range(1, 21):
                proc.stdin.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": idx,
                            "method": "tools/call",
                            "params": {"name": "mesh_wait_reply", "arguments": {"conversation_id": cid, "timeout_seconds": 30}},
                        }
                    )
                    + "\n"
                )
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 999,
                        "method": "tools/call",
                        "params": {"name": "mesh_health", "arguments": {}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            t0 = time.monotonic()
            got_health = False
            while time.monotonic() - t0 < 4.0:
                line = proc.stdout.readline()
                if not line:
                    break
                msg = json.loads(line)
                if msg.get("id") == 999:
                    got_health = True
                    break
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.wait(timeout=5)
            self.assertTrue(got_health, "mesh_health should respond promptly without waiting for 20 wait_reply workers")


class DiscoveryAndStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.wb_dir = self.root / "wb"
        self.wb_dir.mkdir()
        self.mesh_core, self.server = _reload_mesh(self.state_dir, self.wb_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_projects_json_preserves_groups_and_uncovered_paths(self) -> None:
        g1 = self.root / "g1"
        g2_sub = self.root / "g2_sub"
        standalone = self.root / "standalone"
        for d in (g1, g2_sub, standalone):
            d.mkdir()
        (self.wb_dir / "projects.json").write_text(
            json.dumps(
                {
                    "groups": [{"workspace": str(g1), "name": "Group One", "folders": [str(g1), str(g2_sub)]}],
                    "paths": [str(g1), str(g2_sub), str(standalone)],
                }
            ),
            encoding="utf-8",
        )
        from mesh_core import discovery

        found = discovery.list_local_workspace_projects()
        names = [x["name"] for x in found]
        self.assertEqual(names, ["Group One", "standalone"])

    def test_desktop_instances_enabled_quota_and_desktop_only_plan(self) -> None:
        (self.wb_dir / "claude-accounts.json").write_text(
            json.dumps(
                {
                    "accounts": [
                        {
                            "id": "acc_disabled",
                            "number": 1,
                            "email": "off@example.com",
                            "enabled": False,
                            "status": "ready",
                            "desktop_status": "ready",
                            "plan": "max",
                        },
                        {
                            "id": "acc_desktop",
                            "number": 2,
                            "email": "desk@example.com",
                            "enabled": True,
                            "status": "unknown",
                            "desktop_status": "ready",
                            "plan": "",
                            "quota": {"five_hour": {"used_percentage": 42.3, "resets_at": 0}},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        from mesh_core import discovery

        instances = discovery.list_local_desktop_instances()
        self.assertEqual([i["id"] for i in instances], ["acc_desktop", "acc_disabled"])
        desk = instances[0]
        self.assertFalse(desk["is_free"])
        self.assertTrue(desk["desktop_ready"])
        self.assertTrue(desk["has_code_access"])
        self.assertEqual(desk["five_hour_used"], 42.3)
        self.assertFalse(instances[1]["enabled"])

    def test_reconcile_interrupted_running_conversations(self) -> None:
        from mesh_core import orchestrator, storage

        cid = str(uuid.uuid4())
        storage.ensure_dirs()
        storage.save_json_file(
            storage.CONVS_FILE,
            {cid: {"conversation_id": cid, "provider": "openai_compat", "status": "running", "fully_idle": False}},
        )
        storage.save_api_session(cid, {"conversation_id": cid, "status": "running", "turns": [{"role": "user", "step_index": 0, "content": "hi"}]})
        fixed = orchestrator.reconcile_interrupted_conversations()
        self.assertEqual(fixed, 1)
        sess = storage.load_api_session(cid)
        self.assertEqual(sess["status"], "error")
        self.assertTrue(sess["turns"][-1]["is_error"])

    def test_resolve_safe_project_file_blocks_traversal(self) -> None:
        ws = self.root / "ws"
        ws.mkdir()
        (self.root / "secret.txt").write_text("secret", encoding="utf-8")
        (ws / "prompt.txt").write_text("hello", encoding="utf-8")
        ok_path = self.mesh_core.resolve_safe_project_file("prompt.txt", str(ws))
        self.assertEqual(ok_path.name, "prompt.txt")
        with self.assertRaises(PermissionError):
            self.mesh_core.resolve_safe_project_file("../secret.txt", str(ws))


class OrchestratorAndOpenAICompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.mesh_core, self.server = _reload_mesh(self.state_dir, None)
        self.captured_requests: list[dict] = []
        self.mode = "sse"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _install_mock_http(self):
        test_case = self

        class FakeHTTPResponse:
            def __init__(self, url: str, status: int, headers_dict: dict[str, str], body_bytes: bytes) -> None:
                self.url = url
                self.status = status
                self.code = status
                self.reason = "OK" if status < 400 else "Error"
                self.headers = http.client.HTTPMessage()
                for k, v in headers_dict.items():
                    self.headers[k] = v
                self.msg = self.headers
                self._buf = io.BytesIO(body_bytes)

            def info(self):
                return self.headers

            def geturl(self) -> str:
                return self.url

            def getcode(self) -> int:
                return self.code

            def read(self, amt: int | None = None) -> bytes:
                return self._buf.read() if amt is None else self._buf.read(amt)

            def readline(self, amt: int | None = None) -> bytes:
                return self._buf.readline() if amt is None else self._buf.readline(amt)

            def close(self) -> None:
                self._buf.close()

        class FakeHTTPSocket:
            def shutdown(self, _how: int) -> None:
                pass

            def close(self) -> None:
                pass

        def fake_do_open(handler_self, http_class, req, **http_conn_args):
            body = json.loads((req.data or b"{}").decode("utf-8"))
            test_case.captured_requests.append({"headers": dict(req.header_items()), "body": body})
            conn = http_class("127.0.0.1", 8080)
            conn.sock = FakeHTTPSocket()

            if test_case.mode == "redirect":
                return FakeHTTPResponse(req.full_url, 302, {"Location": "http://127.0.0.1:9/secret"}, b"")
            if test_case.mode == "probe":
                return FakeHTTPResponse(req.full_url, 200, {"Content-Type": "application/json"}, json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode("utf-8"))
            if test_case.mode == "error500":
                return FakeHTTPResponse(req.full_url, 500, {"Content-Type": "application/json"}, b'{"error":"boom"}')
            if test_case.mode == "list_json":
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": [{"type": "text", "text": "part1 "}, {"type": "text", "text": "part2"}],
                                "reasoning": "thought steps",
                            }
                        }
                    ]
                }
                return FakeHTTPResponse(req.full_url, 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8"))

            lines = [
                {"choices": [{"delta": {"reasoning_content": "step1 "}}]},
                {"choices": [{"delta": {"content": "hello "}}]},
                {"choices": [{"delta": {"content": "world"}}]},
            ]
            sse = "".join(f"data: {json.dumps(c)}\n\n" for c in lines) + "data: [DONE]\n\n"
            return FakeHTTPResponse(req.full_url, 200, {"Content-Type": "text/event-stream"}, sse.encode("utf-8"))

        return mock.patch("urllib.request.AbstractHTTPHandler.do_open", fake_do_open)

    def test_sse_streaming_error_isolation_and_reasoning_in_wait(self) -> None:
        self.mesh_core.save_model(
            {
                "key": "mock",
                "name": "Mock",
                "api_base": "https://api.example.test",
                "model_id": "mock-reasoner",
                "thinking_level": "high",
                "api_key": "sk-test-secret",
            }
        )
        self.mesh_core.save_project(
            {
                "key": "proj1",
                "display_name": "Proj 1",
                "workspace_path": str(self.root),
                "collaborators": [{"id": "model:mock", "type": "openai_compat", "model_ref": "mock"}],
            }
        )

        with self._install_mock_http():
            created = self.mesh_core.create_conversation(prompt="Turn 1", project="proj1")
            cid = created["conversation_id"]
            w1 = self.mesh_core.wait_reply(cid, timeout_seconds=5, include_reasoning=True)
            self.assertTrue(w1["done"])
            self.assertEqual(w1["status"], "completed", msg=repr(w1))
            self.assertEqual(w1["latest_reply"], "hello world")
            self.assertEqual(w1["reasoning"], "step1")

            # Turn 2 fails -> error turn must NOT be resent in Turn 3 messages!
            self.mode = "error500"
            s2 = self.mesh_core.send_message(cid, "Turn 2")
            w2 = self.mesh_core.wait_reply(cid, timeout_seconds=5, after_step=s2["previous_step_index"])
            self.assertTrue(w2["done"])
            self.assertEqual(w2["status"], "error")
            self.assertIn("HTTP 500", w2["error"])

            self.mode = "list_json"
            s3 = self.mesh_core.send_message(cid, "Turn 3")
            w3 = self.mesh_core.wait_reply(cid, timeout_seconds=5, after_step=s3["previous_step_index"], include_reasoning=True)
            self.assertEqual(w3["status"], "completed")
            self.assertEqual(w3["latest_reply"], "part1 part2")
            self.assertEqual(w3["reasoning"], "thought steps")

            sent_msgs = self.captured_requests[-1]["body"]["messages"]
            self.assertEqual(
                [m["content"] for m in sent_msgs],
                ["Turn 1", "hello world", "Turn 2", "Turn 3"],
            )

            # Model connection probe works without creating conversation
            self.mode = "probe"
            res = self.mesh_core.test_model({"key": "mock"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["reply_preview"], "OK")

    def test_redirect_ssrf_is_blocked(self) -> None:
        from mesh_core import storage
        from mesh_core.providers import openai_compat

        opener, _, _ = openai_compat._make_cancellable_opener(storage.ActiveTaskHandle(str(uuid.uuid4())), bypass_proxy=True)
        handler_names = {type(h).__name__ for h in opener.handlers}
        self.assertNotIn("HTTPRedirectHandler", handler_names)
        self.assertNotIn("FileHandler", handler_names)
        self.assertIn("_NoRedirectHandler", handler_names)

        self.mode = "redirect"
        self.mesh_core.save_model(
            {
                "key": "redir",
                "api_base": "https://api.example.test",
                "model_id": "m",
                "api_key": "sk-secret",
            }
        )
        with self._install_mock_http():
            res = self.mesh_core.test_model({"key": "redir"})
        self.assertFalse(res["ok"])
        self.assertIn("302", res["error"])

    def test_cancel_then_immediate_followup_and_chunked_inbox(self) -> None:
        self.mesh_core.save_project(
            {
                "key": "relayproj",
                "workspace_path": str(self.root),
                "collaborators": [
                    {"id": "claude:acc1", "type": "claude_instance", "account_id": "acc1", "account_number": 2}
                ],
            }
        )
        created = self.mesh_core.create_conversation(prompt="First relay", project="relayproj")
        cid = created["conversation_id"]
        self.mesh_core.cancel_conversation(cid)

        # Verify synchronous status flip before wait_reply avoids stale 'cancelled' race!
        s2 = self.mesh_core.send_message(cid, "chunk1 ", append=True, finalize=False)
        self.assertEqual(s2["status"], "drafting")
        s3 = self.mesh_core.send_message(cid, "chunk2", append=True, finalize=True)
        w = self.mesh_core.wait_reply(cid, timeout_seconds=1, after_step=s3["previous_step_index"])
        self.assertEqual(w["status"], "waiting_relay")
        self.assertFalse(w["done"])

        # Chunked inbox reply
        r1 = self.mesh_core.reply_inbox(cid, "Hello ", append=True, finalize=False)
        self.assertEqual(r1["status"], "waiting_relay")
        r2 = self.mesh_core.reply_inbox(cid, "World!", responder="#2", append=True, finalize=True)
        self.assertEqual(r2["status"], "completed")
        hist = self.mesh_core.get_history(cid)
        self.assertEqual(hist["turns"][-2]["content"], "chunk1 chunk2")
        self.assertEqual(hist["turns"][-1]["content"], "Hello World!")


class CodexAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.mesh_core, self.server = _reload_mesh(self.state_dir, None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_out_of_order_turn_completed_server_request_and_will_retry(self) -> None:
        from mesh_core.providers import codex
        from mesh_core.storage import ActiveTaskHandle

        # Simulate Codex emitting turn/completed BEFORE turn/start id=3 response, plus server request & retry notice.
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "thr_abc"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 99, "method": "item/commandExecution/requestApproval", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "error", "params": {"willRetry": True, "message": "transient"}}),
            json.dumps({"jsonrpc": "2.0", "method": "item/completed", "params": {"item": {"type": "agentMessage", "phase": "commentary", "text": "thinking note"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "item/completed", "params": {"item": {"type": "agentMessage", "phase": "final_answer", "text": "final answer text"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"status": "completed"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "turn_1"}}}),
        ]

        written: list[str] = []

        class FakeStdin(io.StringIO):
            def write(self, s: str) -> int:
                written.append(s)
                return len(s)

        class FakeProc:
            def __init__(self) -> None:
                self.pid = 99999
                self.stdin = FakeStdin()
                self.stdout = io.StringIO("\n".join(lines) + "\n")
                self.stderr = io.StringIO("")
                self._rc: int | None = None

            def poll(self):
                return self._rc

            def terminate(self):
                self._rc = 0

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def kill(self):
                self._rc = -9

        t0 = time.monotonic()
        with mock.patch("subprocess.Popen", return_value=FakeProc()):
            supported, tid, reply, _, err = codex._run_codex_via_app_server(
                codex_bin="codex",
                workspace_path=str(self.root),
                user_message="check",
                codex_thread_id="",
                model="gpt-5",
                thinking_level="medium",
                sandbox_mode="read-only",
                handle=ActiveTaskHandle(str(uuid.uuid4())),
                timeout=30,
            )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, "Must return immediately instead of hanging 30s on out-of-order turn/completed")
        self.assertTrue(supported)
        self.assertEqual(tid, "thr_abc")
        self.assertIsNone(err)
        self.assertEqual(reply, "final answer text")
        self.assertTrue(any('"id": 99' in w and '"decline"' in w for w in written))


if __name__ == "__main__":
    unittest.main()
