"""Unit tests for live-translator Markdown 1:1 preservation, wrap_up cards, and 3-protocol SSE."""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PLUGIN_DIR = pathlib.Path(__file__).resolve().parents[1] / "plugins/live-translator"
sys.path.insert(0, str(PLUGIN_DIR))
import server  # noqa: E402


def make_isolated_state(engine: str = "local") -> server.TranslatorState:
    # 使用真实初始化逻辑，但禁止启动后台线程或读取本机翻译配置。
    with mock.patch.dict(os.environ, {"LIVE_TRANS_ENGINE": engine}, clear=True):
        st = server.TranslatorState()
    st.api_model = "test-model"
    st.loading = False
    return st


class LiveTranslatorTests(unittest.TestCase):
    def test_markdown_block_splitting(self) -> None:
        md = (
            "## Summary\n\n"
            "3. **First item.** Body text.\n"
            "4. **Second item.** More text.\n\n"
            "| Name | Status |\n"
            "| --- | --- |\n"
            "| DB | Ready |\n\n"
            "```python\n"
            "print(1)\n"
            "```\n\n"
            "- **Side A:** check `mvn test`."
        )
        blocks = server.split_markdown_blocks(md)
        kinds = [k for k, _ in blocks if k != "blank"]
        self.assertEqual(kinds, ["line_struct", "line_struct", "line_struct", "table", "code", "line_struct"])

    def test_inline_link_and_code_protection(self) -> None:
        src = "Review [CallbackSender](src/main/CallbackSender.java) and [refactor guides](docs/guide.md) with `mvn test`."
        prot, saved = server.protect_inline_tokens(src)
        # 标识符链接整段保护，自然语言链接仅保护路径
        self.assertIn("[refactor guides](", prot)
        self.assertNotIn("src/main/CallbackSender.java", prot)
        self.assertNotIn("docs/guide.md", prot)
        self.assertNotIn("`mvn test`", prot)
        restored = server.restore_inline_tokens(prot.replace("refactor guides", "重构指南"), saved)
        self.assertIn("[CallbackSender](src/main/CallbackSender.java)", restored)
        self.assertIn("[重构指南](docs/guide.md)", restored)
        self.assertIn("`mvn test`", restored)

    def test_structured_line_preserves_numbering_and_bold(self) -> None:
        st = make_isolated_state("openai")
        st._translate_one_segment = lambda txt, _cb: f"ZH({txt})"  # type: ignore[method-assign]
        out1 = st._translate_structured_line("4. **Slow receiver.** Delays callbacks.", lambda _p: None)
        self.assertTrue(out1.startswith("4. **ZH(Slow receiver.)**"))
        out2 = st._translate_structured_line("- **Your side:** check alerts.", lambda _p: None)
        self.assertTrue(out2.startswith("- **ZH(Your side:)**"))
        out3 = st._translate_structured_line("**What I'd do first**", lambda _p: None)
        self.assertEqual(out3, "**ZH(What I'd do first)**")

    def test_wrap_up_tool_formatting(self) -> None:
        kind, title, _body, want_tr, structured = server.format_tool_use(
            "mcp__ccd_turn__wrap_up",
            {
                "recap": "Reviewed both repos.",
                "ask": "Which part next?",
                "actions": [
                    {"label": "Plan fixes", "description": "Draft plan", "recommended": True},
                    {"label": "Write tests", "description": "Add edge cases"},
                ],
            },
        )
        self.assertEqual(kind, "wrap_up")
        self.assertTrue(want_tr)
        assert structured is not None
        self.assertEqual([a["letter"] for a in structured["actions"]], ["A", "B"])
        self.assertTrue(structured["actions"][0]["recommended"])

    def test_openai_and_anthropic_sse_protocols(self) -> None:
        class MockHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = json.loads(self.rfile.read(length).decode())
                if self.path == "/v1/chat/completions":
                    assert self.headers.get("Authorization") == "Bearer k-openai"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for tok in ["你好", " OpenAI"]:
                        self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'content': tok}}]})}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                elif self.path == "/v1/messages":
                    assert self.headers.get("x-api-key") == "k-anth"
                    assert self.headers.get("anthropic-version") == "2023-06-01"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for tok in ["你好", " Anthropic"]:
                        ev = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": tok}}
                        self.wfile.write(f"event: content_block_delta\ndata: {json.dumps(ev)}\n\n".encode())
                    self.wfile.write(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = http.server.HTTPServer(("127.0.0.1", 0), MockHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st = make_isolated_state("openai")
            st.api_base = f"http://127.0.0.1:{port}/v1"
            st.api_key = "k-openai"
            chunks_o: list[str] = []
            self.assertEqual(st._stream_chunk_openai("Hello", chunks_o.append), "你好 OpenAI")
            self.assertEqual(len(chunks_o), 2)

            st.engine = "anthropic"
            st.api_base = f"http://127.0.0.1:{port}"
            st.api_key = "k-anth"
            chunks_a: list[str] = []
            self.assertEqual(st._stream_chunk_anthropic("Hello", chunks_a.append), "你好 Anthropic")
            self.assertEqual(len(chunks_a), 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_local_connection_refused_message(self) -> None:
        # 分配一个临时空闲端口并立即关闭，模拟本地 Hy-MT2 服务未启动
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]

        orig_port = server.LOCAL_PORT
        try:
            server.LOCAL_PORT = unused_port
            st = make_isolated_state("local")
            with self.assertRaises(RuntimeError) as ctx:
                st._stream_chunk_local("Hello", lambda _p: None)
            msg = str(ctx.exception)
            self.assertIn(f"127.0.0.1:{unused_port}", msg)
            self.assertIn("未启动", msg)
        finally:
            server.LOCAL_PORT = orig_port

    def test_narration_thinking_treated_as_text(self) -> None:
        st = make_isolated_state("local")
        st.show_thinking = False
        st.show_tools = False
        sig_narration = base64.b64encode(b"\x08\x04\x12\x10\n\x0bnarration\x00\x01").decode("ascii")

        # 1. 带 thinkingDisplay='updates' 的播报应作为正文展示
        st._append_jsonl_row_locked({
            "type": "assistant",
            "thinkingDisplay": "updates",
            "timestamp": "2026-12-28T11:16:00Z",
            "message": {
                "id": "msg_1",
                "content": [{"type": "thinking", "thinking": "Your Figma account is on Starter."}],
            },
        })
        # 2. signature 含 narration 标记的播报也作为正文展示
        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:17:00Z",
            "message": {
                "id": "msg_2",
                "content": [{"type": "thinking", "thinking": "Next I'll build tokens.", "signature": sig_narration}],
            },
        })
        # 3. 普通内部思考仍受 show_thinking 控制
        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:18:00Z",
            "message": {
                "id": "msg_3",
                "content": [{"type": "thinking", "thinking": "Internal chain of thought."}],
            },
        })

        state = st.get_state()
        visible_kinds = [(m["kind"], m["source"]) for m in state["messages"]]
        self.assertEqual(
            visible_kinds,
            [
                ("text", "Your Figma account is on Starter."),
                ("text", "Next I'll build tokens."),
            ],
        )

    def test_update_plan_full_delta_and_translation(self) -> None:
        st = make_isolated_state("local")
        st.show_tools = False
        st._translate_one_segment = lambda txt, _cb: f"ZH({txt})"  # type: ignore[method-assign]

        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:15:15Z",
            "message": {
                "id": "msg_p1",
                "content": [{
                    "type": "tool_use",
                    "id": "tu_plan_1",
                    "name": "mcp__ccd_turn__update_plan",
                    "input": {
                        "intro": "I'll draft the prototype.",
                        "items": [
                            {"content": "Step one", "status": "in_progress"},
                            {"content": "Step two", "status": "pending"},
                            {"content": "Step three", "status": "pending"},
                            {"content": "Step four", "status": "pending"},
                        ],
                    },
                }],
            },
        })

        # 关闭时连队列也应隐藏，重新开启后才翻译和显示。
        self.assertEqual(st.get_state()["messages"], [])
        self.assertIsNone(st._next_pending_job())
        st.set_options({"show_tools": True})
        vis = st.get_state()["messages"]
        self.assertEqual(len(vis), 1)
        self.assertEqual(vis[0]["kind"], "plan")

        # 翻译卡片
        st._translate_plan(st.generation, vis[0]["id"], vis[0]["structured"])
        # 增量 advance 与 done/start 推进，应原地同步状态且保留译文
        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:16:00Z",
            "message": {
                "id": "msg_p2",
                "content": [{
                    "type": "tool_use",
                    "id": "tu_plan_2",
                    "name": "mcp__ccd_turn__update_plan",
                    "input": {"advance": True},
                }],
            },
        })
        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:17:00Z",
            "message": {
                "id": "msg_p3",
                "content": [{
                    "type": "tool_use",
                    "id": "tu_plan_3",
                    "name": "mcp__ccd_turn__update_plan",
                    "input": {"done": [2, 3], "start": 4},
                }],
            },
        })

        vis_after = st.get_state()["messages"]
        self.assertEqual(len(vis_after), 1)
        tr_st = vis_after[0]["structured_tr"]
        self.assertEqual(tr_st["intro"], "ZH(I'll draft the prototype.)")
        self.assertEqual(
            [(it["content"], it["status"]) for it in tr_st["items"]],
            [
                ("ZH(Step one)", "completed"),
                ("ZH(Step two)", "completed"),
                ("ZH(Step three)", "completed"),
                ("ZH(Step four)", "in_progress"),
            ],
        )

    def test_wrap_up_line_field_and_trim_preserves_text(self) -> None:
        kind, _title, _body, want_tr, structured = server.format_tool_use(
            "mcp__ccd_turn__wrap_up",
            {
                "recap": "Done.",
                "ask": "Next?",
                "actions": [{"label": "Configure Git", "line": "Ask for name and email first."}],
            },
        )
        self.assertEqual(kind, "wrap_up")
        self.assertTrue(want_tr)
        assert structured is not None
        self.assertEqual(structured["actions"][0]["desc"], "Ask for name and email first.")

        # 模拟大量普通 tool_use 超过 MAX_MESSAGES，正文与 plan 应被保留
        st = make_isolated_state("local")
        st._upsert_message_locked("a:keep:text", "assistant", "text", "Important reply.", "t0")
        for i in range(server.MAX_MESSAGES + 15):
            st._upsert_message_locked(f"t:bash:{i}", "assistant", "tool", f"cmd {i}", f"t{i}")
        st._trim_messages_locked()
        self.assertEqual(len(st.messages), server.MAX_MESSAGES)
        self.assertIn("a:keep:text", st.msg_index)

    def test_auto_user_prompt_filtered_but_tool_result_kept(self) -> None:
        st = make_isolated_state("local")
        st.translate_user = True
        st.show_tools = False

        # 先记录一次工具调用
        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:20:00Z",
            "message": {
                "id": "msg_read_1",
                "content": [{
                    "type": "tool_use",
                    "id": "tu_read_img",
                    "name": "Read",
                    "input": {"file_path": "/tmp/ref.png"},
                }],
            },
        })
        # Claude 自动压缩续接产生的非人类 user 消息：正文应被过滤，但 tool_result 缩略图应绑定成功
        st._append_jsonl_row_locked({
            "type": "user",
            "isCompactSummary": True,
            "isVisibleInTranscriptOnly": True,
            "timestamp": "2026-12-28T11:20:01Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_read_img",
                        "content": [
                            {"type": "text", "text": "Loaded reference image"},
                            {"type": "image_thumb", "uri": "data:image/jpeg;base64,AAA="},
                        ],
                    },
                    {"type": "text", "text": "This session is being continued from a previous conversation..."},
                ],
            },
        })

        self.assertEqual(st.get_state()["messages"], [])
        vis = st.set_options({"show_tools": True})["messages"]
        self.assertEqual(len(vis), 1)
        self.assertEqual(vis[0]["kind"], "tool")
        self.assertEqual(vis[0]["tool_thumbs"], ["data:image/jpeg;base64,AAA="])

    def test_subagent_and_background_job_cards(self) -> None:
        st = make_isolated_state("local")
        st.show_tools = False
        st._translate_one_segment = lambda txt, _cb: f"ZH({txt})"  # type: ignore[method-assign]

        st._append_jsonl_row_locked({
            "type": "assistant",
            "timestamp": "2026-12-28T11:21:00Z",
            "message": {
                "id": "msg_ag1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_ag_1",
                        "name": "Agent",
                        "input": {
                            "description": "Read Qt-Rust binding pages",
                            "subagent_type": "web-fetch",
                            "prompt": "Fetch docs...",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "tu_bg_1",
                        "name": "mcp__computer__command_job",
                        "input": {"job": "job-1", "wait_seconds": 30},
                    },
                ],
            },
        })
        self.assertEqual(st.get_state()["messages"], [])
        self.assertIsNone(st._next_pending_job())
        vis = st.set_options({"show_tools": True})["messages"]
        self.assertEqual([m["kind"] for m in vis], ["subagent", "subagent"])
        st._translate_subagent(st.generation, vis[0]["id"], vis[0]["structured"])
        # 收到 tool_result 后自动标为完成
        st._append_jsonl_row_locked({
            "type": "user",
            "timestamp": "2026-12-28T11:21:05Z",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu_ag_1", "content": "Fetched OK"}],
            },
        })
        vis2 = st.get_state()["messages"]
        self.assertEqual(vis2[0]["structured_tr"]["desc"], "ZH(Read Qt-Rust binding pages)")
        self.assertTrue(vis2[0]["structured_tr"]["done"])

    def test_session_snapshot_instant_restore(self) -> None:
        st = make_isolated_state("local")
        sent_cmds: list[dict[str, object]] = []
        st._send_watcher_cmd = lambda payload: sent_cmds.append(dict(payload))  # type: ignore[method-assign]

        st._ingest_poll_data({
            "sessions": [
                {"id": "s1", "title": "S1", "project": "P1", "mtime_ms": 2},
                {"id": "s2", "title": "S2", "project": "P2", "mtime_ms": 1},
            ],
            "active": {"id": "s1", "title": "S1", "project": "P1", "mtime_ms": 2},
            "reset": True,
            "offset": 4096,
            "delta": json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-28T11:00:00Z",
                "message": {"id": "m1", "content": [{"type": "text", "text": "Hello S1"}]},
            }) + "\n",
        })
        st.messages[0]["translation"] = "你好 S1"
        st.messages[0]["status"] = "done"

        # 切到未缓存的 s2（无后台线程回包，先模拟切回 s1 时验证快照瞬时恢复）
        st._save_current_session_locked()
        st.active_session = {"id": "s2", "title": "S2", "project": "P2", "mtime_ms": 1}
        st.messages = []
        st.msg_index = {}

        res = st.select_session("s1")
        self.assertFalse(res["loading"])
        self.assertEqual(len(res["messages"]), 1)
        self.assertEqual(res["messages"][0]["translation"], "你好 S1")
        self.assertEqual(sent_cmds[-1]["offset"], 4096)


class SessionFidelityTests(unittest.TestCase):
    @staticmethod
    def row(i, text, kind="text"):
        return {"type": "assistant", "uuid": f"row-{i}", "apiBlockIndex": i,
                "thinkingDisplay": "updates", "message": {"id": "shared", "content": [{"type": kind, kind: text}]}}

    def test_split_blocks_do_not_overwrite_each_other(self):
        st = make_isolated_state()
        st.show_thinking = False
        for i, kind in enumerate(("text", "text", "thinking", "thinking")):
            st._append_jsonl_row_locked(self.row(i, f"Output {i}", kind))
        st._append_jsonl_row_locked(self.row(1, "Updated"))
        st._append_jsonl_row_locked({"type": "assistant", "uuid": "five", "message": {"content": "Plain text"}})
        self.assertEqual([m["source"] for m in st.get_state()["messages"]],
                         ["Output 0", "Updated", "Output 2", "Output 3", "Plain text"])

    def test_tool_switch_hides_all_cards_and_keeps_text_job(self):
        st = make_isolated_state()
        st.set_options({"show_tools": True})
        for kind in server.TOOL_KINDS:
            st._upsert_message_locked(kind, "assistant", kind, "Visible card", "", translate_tool=True)
        st._upsert_message_locked("answer", "assistant", "text", "Visible answer", "")
        gen, mid, _ = st._next_pending_job()
        self.assertEqual(mid, "answer")
        off = st.set_options({"show_tools": False})
        self.assertEqual([m["id"] for m in off["messages"]], ["answer"])
        st._update_item(gen, mid, translation="译文", status="done")
        self.assertIsNone(st._next_pending_job())
        self.assertEqual(st.get_state()["messages"][0]["translation"], "译文")
        self.assertEqual(len(st.set_options({"show_tools": True})["messages"]), 5)

    def test_history_is_scoped_ordered_and_cached(self):
        st = make_isolated_state()
        a = dict(id="A", project="P", title="A", mtime_ms=1)
        b = dict(id="B", project="P", title="B", mtime_ms=2)
        rows = [json.dumps(self.row(i, f"Output {i}")) for i in range(260)]
        st._ingest_poll_data(dict(active=a, sessions=[a, b], offset=8000, before=500,
                                  reset=True, delta="\n".join(rows[80:])))
        self.assertEqual(len(st.messages), 180)
        idle = st.get_state(revision=st.get_state()["revision"])
        self.assertTrue(idle["unchanged"])
        sent = []
        st._send_watcher_cmd = sent.append
        st.load_earlier("B", 500)
        self.assertFalse(sent)
        st.load_earlier("A", 500)
        self.assertEqual(sent[-1]["before"], 500)
        page = dict(history_session="A", history_end=500, before=0, delta="\n".join(rows[:81]))
        st._ingest_poll_data(page)
        self.assertEqual([m["source"] for m in st.messages], [f"Output {i}" for i in range(260)])
        self.assertTrue(st.select_session("B")["loading"])
        st._ingest_poll_data({**page, "req_id": 0})
        self.assertFalse(st.messages)
        st._ingest_poll_data(dict(active=b, sessions=[a,b], req_id=1, offset=42, reset=True, delta=rows[0]))
        cached = st.select_session("A")
        self.assertEqual(len(cached["messages"]), 260)
        self.assertEqual(cached["before"], 0)
        self.assertIsNone(st._next_pending_job())
        st._ingest_poll_data(dict(active=a, sessions=[a,b], req_id=2, offset=8000))
        self.assertIsNotNone(st._next_pending_job())

    def test_real_watcher_pages_preserve_crossing_rows(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        ns["page_bytes"] = 1024
        rows = [{**self.row(i, f"Row {i}"), "mcpMeta": "x" * (i % 11)} for i in range(420)]
        raw = "".join(json.dumps(r) + "\n" for r in rows).encode()
        stream = io.BytesIO(raw)
        end, seen, pages = len(raw), [], 0
        while end:
            start = ns["page_start"](stream, end)
            self.assertLess(start, end)
            delta, offset, _ = ns["read_delta"](stream, start, end, False, True)
            self.assertNotIn("mcpMeta", delta)
            self.assertEqual(offset, end)
            seen[:0] = [json.loads(line)["apiBlockIndex"] for line in delta.splitlines()]
            end = start
            pages += 1
        self.assertGreater(pages, 2)
        self.assertEqual(seen, list(range(420)))

    def test_automatic_return_preserves_earlier_page(self):
        st = make_isolated_state()
        a = dict(id="A", project="P", title="A", mtime_ms=1)
        b = dict(id="B", project="P", title="B", mtime_ms=2)
        rows = [json.dumps(self.row(i, f"Output {i}")) for i in range(5)]
        for active, before, lines in ((a, 0, rows[:4]), (b, 0, rows[:1]), (a, 800, rows[2:])):
            st._ingest_poll_data(dict(active=active, sessions=[a,b], reset=True, offset=4000,
                                      before=before, delta="\n".join(lines)))
        self.assertEqual([m["source"] for m in st.messages], [f"Output {i}" for i in range(5)])
        self.assertEqual(st.history_before, 0)

    def test_truncated_translation_is_not_reported_done(self):
        st = make_isolated_state()
        raw = b'data:{"choices":[{"delta":{"content":"partial"}}]}\ndata:{"choices":[{"finish_reason":"length"}]}\n'
        with self.assertRaisesRegex(RuntimeError, "长度上限"):
            st._read_sse(io.BytesIO(raw), lambda _: None, time.monotonic() + 2)


class ReviewTests(unittest.TestCase):
    def test_manifest_and_engine_isolation(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text())
        self.assertIn("files", manifest["permissions"])
        with mock.patch.object(server, "get_translator"):
            reply = server.answer({"method": "initialize", "id": 1})
            self.assertEqual(reply["result"]["serverInfo"]["version"], manifest["version"])
        settings = manifest["contributes"]["settings"]
        self.assertEqual({s["env"] for s in settings if s["type"] == "secret"},
                         {"LIVE_TRANS_OPENAI_KEY", "LIVE_TRANS_ANTHROPIC_KEY"})
        env = {"LIVE_TRANS_ENGINE": "anthropic", "LIVE_TRANS_API_BASE": "https://api.deepseek.com/v1",
               "LIVE_TRANS_API_KEY": "legacy", "LIVE_TRANS_OPENAI_KEY": "other"}
        with mock.patch.dict(os.environ, env, clear=True):
            st = server.TranslatorState()
            self.assertFalse(st.api_base or st.api_key)
            self.assertFalse(server.child_environment())
            self.assertTrue(st.get_state()["needs_api_key"])
            with mock.patch.object(st, "_post_stream") as send:
                with self.assertRaises(RuntimeError):
                    st._stream_chunk_anthropic("Hello", print)
                send.assert_not_called()

    def test_endpoint_restrictions(self):
        for url in ("", "file:///tmp/data", "http://example.org", "https://u:p@example.org",
                    "https://example.org\n", "https://bad host", "https://example.org:65536",
                    "http://localhost.example.org", "https://example.org?key=value", "https://[::1]oops",
                    "https://api.deepseek.com/v1", "https://API.OPENAI.COM./v1", "https://x/chat/completions"):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                server.cloud_endpoint(url, "anthropic")
        with self.assertRaises(RuntimeError):
            server.cloud_endpoint("https://api.anthropic.com", "openai")
        for host in ("localhost", "127.0.0.1", "[::1]"):
            self.assertEqual(server.cloud_endpoint(f"http://{host}:1234", "anthropic").path, "/v1/messages")

    def test_redirect_refused_and_drip_deadline(self):
        paths = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                paths.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/slow/"):
                    self.send_response(200)
                    self.end_headers()
                    for _ in range(100):
                        try:
                            self.wfile.write(b"x")
                        except OSError:
                            break
                        time.sleep(0.02)
                else:
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{self.server.server_port}/destination")
                    self.end_headers()

            def do_GET(self):
                paths.append(self.path)
                self.send_error(404)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for engine in ("openai", "anthropic"):
            st = make_isolated_state(engine)
            st.api_base = f"http://127.0.0.1:{srv.server_port}/v1"
            st.api_key = "fake"
            with self.assertRaisesRegex(RuntimeError, "302"):
                st._stream_cloud(engine, "Hello", print)
        self.assertEqual(paths, ["/v1/chat/completions", "/v1/messages"])
        st.api_base = f"http://127.0.0.1:{srv.server_port}/slow"
        started = time.monotonic()
        with mock.patch.object(server, "STREAM_SECONDS", 0.15), self.assertRaisesRegex(RuntimeError, "超时"):
            st._stream_chunk_anthropic("Hello", print)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_sse_limits_and_null_deltas(self):
        st = make_isolated_state()
        def read(data):
            return st._read_sse(io.BytesIO(data), lambda _: None, time.monotonic() + 2)

        payload = (b'data:{"choices":[]}\ndata:{"choices":[{"delta":null}]}\n'
                   b'data:{"choices":[{"delta":{"content":"OK"}}]}\ndata:[DONE]\n')
        self.assertEqual(read(payload), "OK")
        with self.assertRaisesRegex(RuntimeError, "大小限制"):
            read(b"x" * (server.MAX_SSE_LINE + 1))
        with mock.patch.object(server, "MAX_SSE_BYTES", 80), self.assertRaisesRegex(RuntimeError, "大小限制"):
            read(b":keepalive\n" * 10)

    def test_error_redaction_before_truncation(self):
        st = make_isolated_state("anthropic")
        st.api_key = "fake-sensitive-value"
        data = json.dumps({"type": "error", "error": {"message": st.api_key}})
        with self.assertRaises(RuntimeError) as err:
            st._read_sse(io.BytesIO(("data:" + data).encode()), print, time.monotonic() + 2)
        self.assertNotIn(st.api_key, str(err.exception))
        st._upsert_message_locked("a", "assistant", "text", "Hello world", "")
        st._update_item(st.generation, "a", status="error", error="x" * 175 + st.api_key)
        self.assertNotIn("fake", json.dumps(st.get_state()))

    def test_malformed_rpc_keeps_process_alive(self):
        requests = [123, ["id"], {"id": 1, "method": "ping", "params": []},
                    {"id": 2, "method": "tools/call", "params": {"name": "translator_get_state", "arguments": None}},
                    {"id": 3, "method": "tools/call", "params": {"name": "translator_select_session"}},
                    {"id": 4, "method": "ping"}]
        proc = subprocess.run([sys.executable, "-IB", str(PLUGIN_DIR / "server.py")],
                              input="bad\n" + "".join(json.dumps(r) + "\n" for r in requests),
                              text=True, capture_output=True, timeout=4, check=True)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["error"]["code"] for r in replies[:-1]],
                         [-32700, -32600, -32600, -32602, -32602, -32602])
        self.assertEqual(replies[-1]["result"], {})
        with mock.patch.object(server, "handle_tool_call", side_effect=RuntimeError("sensitive")):
            reply = server.answer({"id": 1, "method": "tools/call", "params": {"name": "translator_get_state"}})
            self.assertEqual(reply["error"]["code"], -32603)
            self.assertNotIn("sensitive", str(reply))

    def test_selection_rejects_stale_and_wrong_session(self):
        st = make_isolated_state("openai")
        other = {"id": "B", "title": "B", "project": "P", "mtime_ms": 1}
        data = {"active": other, "sessions": [other], "reset": True,
                "delta": json.dumps({"type": "assistant", "message": {"id": "b", "content": [
                    {"type": "text", "text": "Other session"}]}})}
        st._ingest_poll_data(data)
        self.assertTrue(st.messages)

        def send(cmd):
            self.assertFalse(st.lock.locked())
            st._ingest_poll_data(data)
            self.assertIsNone(st.active_session)
            self.assertFalse(st.messages)
            st._ingest_poll_data({**data, "req_id": cmd["req_id"]})

        st._send_watcher_cmd = send
        result = st.get_state("A")
        self.assertEqual(result["selected_session_id"], "A")
        self.assertIn("不可用", result["error"])
        self.assertFalse(result["messages"])
        self.assertIsNone(st._next_pending_job())

    def test_message_replaced_and_pause_blocks_followup(self):
        st = make_isolated_state("openai")
        st._upsert_message_locked("a", "assistant", "text", "First message", "")
        gen, mid, _ = st._next_pending_job()
        st._upsert_message_locked("a", "assistant", "text", "Edited message", "")
        st._update_item(gen, mid, translation="stale", status="done")
        self.assertEqual(st.messages[0]["status"], "pending")
        self.assertFalse(st.messages[0]["translation"])
        gen, mid, _ = st._next_pending_job()
        calls = []

        def pause(text, callback):
            calls.append(text)
            st.set_options({"paused": True})
            return "partial"

        st._stream_chunk_openai = pause
        st._translate_markdown_message(gen, mid, "First paragraph.\n\nSecond paragraph.")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(st._next_pending_job())
        st.set_options({"paused": False})
        self.assertIsNotNone(st._next_pending_job())

    def test_skipped_edits_and_image_validation(self):
        st = make_isolated_state()
        for text in ("Hello", "Hello again"):
            st._upsert_message_locked("u", "user", "text", text, "")
        self.assertEqual(st.messages[0]["status"], "skipped")
        with mock.patch.object(base64, "b64decode") as decode:
            for mime, value in (("image/svg+xml", "AAA="), ("image/png", "a" * 2_500_000)):
                self.assertFalse(st._upsert_image_locked("img", "assistant", mime, value, ""))
            decode.assert_not_called()
        with mock.patch.object(server.shutil, "which", return_value=None):
            self.assertEqual(server.extract_image_text(b""), "")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux watcher")
    def test_watcher_metadata_and_missing_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            project = root / ".claude/projects/test"
            project.mkdir(parents=True)
            (project / "B.jsonl").write_text('{"type":"assistant","message":{"content":[]}}\n')
            meta = root / ".local/share/desktop-profiles/p/data/claude-code-sessions/a/b"
            meta.mkdir(parents=True)
            invalid = '{"cliSessionId":"B","title":"forbidden"}'
            (root / "other").write_text(invalid)
            (meta / "local_link.json").symlink_to(root / "other")
            (meta / "local_large.json").write_text(invalid + " " * 1_100_000)
            (meta / "local_bad.json").write_text("[]")
            os.mkfifo(meta / "local_pipe.json")
            proc = subprocess.run([sys.executable, "-IB", "-c", server.REMOTE_WATCHER_SCRIPT],
                                  env={"HOME": tmp}, text=True, capture_output=True, check=True, timeout=5,
                                  input='{"session_id":"A","req_id":7}\n')
            result = json.loads(proc.stdout)
            self.assertIsNone(result["active"])
            self.assertFalse(result["delta"])
            self.assertEqual(result["req_id"], 7)
            self.assertEqual(result["sessions"][0]["title"], "test")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux watcher")
    def test_signals_stop_watcher(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig), tempfile.TemporaryDirectory() as tmp:
                # 独立的假桥接器只记录自身 PID，不读取真实会话。
                root = pathlib.Path(tmp)
                bridge = root / "claude-cage"
                bridge.write_text('#!/bin/sh\necho $$ > "$HOME/pid"\nexec /bin/sleep 10\n')
                bridge.chmod(0o700)
                with subprocess.Popen([sys.executable, "-IB", str(PLUGIN_DIR / "server.py")],
                                      env={"HOME": tmp, "PATH": tmp}, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                    try:
                        proc.stdin.write('{"id":1,"method":"initialize"}\n')
                        proc.stdin.flush()
                        pidfile = root / "pid"
                        for _ in range(150):
                            if pidfile.exists() and pidfile.read_text().strip():
                                break
                            time.sleep(0.02)
                        pid = int(pidfile.read_text())
                        proc.send_signal(sig)
                        output, errors = proc.communicate(timeout=5)
                        self.assertEqual(errors, "")
                        self.assertEqual(proc.returncode, 0)
                        # 信号可以早于初始化响应，清理不能依赖该响应已写出。
                        if output:
                            self.assertEqual(json.loads(output)["result"]["serverInfo"]["version"], "0.6.2")
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)
                    finally:
                        if proc.poll() is None:
                            proc.kill()

    def test_watcher_bounded_reads_and_partial_line(self):
        namespace = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], namespace)
        read = namespace["read_delta"]
        large = b'{"type":"assistant","text":"' + b"x" * 500_000 + b'"}\n'
        tail = b'{"type":"assistant","text":"next"}\n'
        stream = io.BytesIO(large + tail)
        delta, offset, skip = read(stream, 0, len(large) + 3, False, False)
        self.assertEqual(delta, large.decode())
        self.assertEqual(offset, len(large))
        self.assertEqual(read(stream, offset, len(stream.getvalue()), skip, False)[0], tail.decode())
        huge = b"x" * (namespace["max_line"] + 20)
        stream = io.BytesIO(huge + b"\n" + tail)
        delta, offset, skip = read(stream, 0, len(huge), False, False)
        self.assertTrue(skip)
        self.assertEqual(offset, len(huge))
        self.assertEqual(read(stream, offset, len(stream.getvalue()), skip, False)[0], tail.decode())


class ReleaseTests(unittest.TestCase):
    def test_stream_requires_complete_event(self):
        for engine in ("local", "openai", "anthropic"):
            st = make_isolated_state(engine)
            fragment = ({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "half"}}
                        if engine == "anthropic" else {"choices": [{"delta": {"content": "half"}}]})
            stream = io.BytesIO(("data:" + json.dumps(fragment) + "\n").encode())
            st._post_stream = lambda *a: st._read_sse(stream, a[-1], time.monotonic() + 1)
            if engine != "local":
                st.api_base, st.api_key = "https://example.invalid", "dummy"
            with self.assertRaisesRegex(RuntimeError, "中断"):
                st._translate_one_segment("Hello world", lambda _: None)
            self.assertFalse(st.cache)

    def test_protected_code_mixed_and_long(self):
        st = make_isolated_state()
        calls = []
        def translate(text, cb):
            calls.append(text)
            return text
        st._stream_chunk_local = translate
        md = ("- List\n  ```js\n  const secret = `hidden`;\n  ```\n\n    def private(): pass\n"
              "\n这里是一段中文说明，用来测试不同语言的内容是否能保持原样。\n\nBuild now\n\n" + "x"*5950)
        st._upsert_message_locked("m", "assistant", "text", md, "")
        self.assertEqual(st.messages[0]["status"], "pending")
        st._translate_markdown_message(0, "m", md)
        self.assertEqual(st.messages[0]["translation"], md)
        self.assertFalse(any("secret" in t or "private" in t for t in calls))
        self.assertIn("Build now", calls)
        self.assertLessEqual(max(map(len, calls)), 650)
        self.assertTrue(server.needs_translation(md.split("Build now")[0] + "Build now", st.target_en))
        self.assertNotEqual(st._cache_key("a b"), st._cache_key("a\nb"))

    def test_tokens_and_table(self):
        st = make_isolated_state()
        src = "Read [[C0]] and `sample`"
        protected, saved = server.protect_inline_tokens(src)
        self.assertEqual(server.restore_inline_tokens(protected, saved), src)
        # 凭空伪造标记或空输出时仍拒收且不写入缓存
        st._stream_chunk_local = lambda text, cb: "fake [[C9]]"
        with self.assertRaises(RuntimeError):
            st._translate_one_segment(src, lambda _: None)
        self.assertFalse(st.cache)
        # 模型丢弃标记但能翻译纯文本片段时，按占位符兜底回填且不污染缓存
        st._stream_chunk_local = lambda text, cb: {"Read": "阅读", "and": "和"}.get(text, "丢失了标记")
        recovered = st._translate_one_segment(src, lambda _: None)
        self.assertEqual(recovered, "阅读 [[C0]] 和 `sample`")
        self.assertFalse(st.cache)
        self.assertEqual(server.table_cells(r"| a\|b | `c|d` |"), [r" a\|b ", " `c|d` "])

    def test_cloud_scope_and_expiry(self):
        st = make_isolated_state("openai")
        with mock.patch.object(threading.Thread, "start"):
            st.start()
        a = dict(id="A", title="A", project="P", mtime_ms=1)
        st._ingest_poll_data(dict(active=a, sessions=[a], reset=True, offset=40))
        st._upsert_message_locked("m", "assistant", "text", "Translate me", "")
        self.assertIsNone(st._next_pending_job())
        self.assertTrue(st.set_options({"paused": False, "cloud_session": "B", "cloud_scope": st.cloud_scope})["paused"])
        self.assertFalse(st.set_options({"paused": False, "cloud_session": "A", "cloud_scope": st.cloud_scope})["paused"])
        self.assertIsNotNone(st._next_pending_job())
        with mock.patch.object(time, "monotonic", return_value=time.monotonic() + 30):
            self.assertFalse(st._job_current_locked())
        self.assertTrue(st.select_session("B")["paused"])

    def test_sources_and_snapshot_guard(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        with tempfile.TemporaryDirectory() as tmp:
            ns["home"] = pathlib.Path(tmp)
            for name in ("one", "two"):
                path = ns["home"] / ".claude/projects" / name / "same.jsonl"
                path.parent.mkdir(parents=True)
                path.write_text('{"type":"assistant","text":"sample"}\n')
            sessions = ns["scan_sessions"]()
            self.assertNotEqual(sessions[0]["id"], sessions[1]["id"])
            ns["want_sid"] = sessions[0]["id"]
            self.assertIsNone(ns["pick_session"](sessions[1:]))
            with path.open("rb") as f:
                old = ns["file_guard"](f, path.stat().st_size)
            path.write_text(path.read_text().replace("sample", "change"))
            with path.open("rb") as f:
                self.assertNotEqual(old, ns["file_guard"](f, path.stat().st_size))

    def test_plain_recap_and_image_gate(self):
        st = make_isolated_state()
        st._append_jsonl_row_locked({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "wrap_up", "id": "w", "input": {"recap": "Summary", "ask": "Continue?"}}]}})
        rows = st.get_state()["messages"]
        self.assertEqual([m["kind"] for m in rows], ["text"])
        self.assertIn("Continue?", rows[0]["source"])
        self.assertEqual([m["kind"] for m in st.set_options({"show_tools": True})["messages"]], ["wrap_up"])
        st.translate_images = False
        self.assertFalse(st._upsert_image_locked("im", "assistant", "image/png", "YQ==", ""))
        self.assertNotIn("im", st.msg_index)
        st.translate_images = True
        self.assertFalse(st._upsert_image_locked("im", "user", "image/png", "YQ==", ""))
        st._upsert_image_locked("im", "assistant", "image/png", "YQ==", "")
        st.messages[-1].update(source="Sample text", status="done", image_b64="")
        st.clear_cache()
        self.assertEqual(st.messages[-1]["status"], "pending")

    def test_plan_delta_before_history_and_later_updates(self):
        st = make_isolated_state()
        def row(id_, data):
            tool = {"type": "tool_use", "name": "update_plan", "id": id_, "input": data}
            return json.dumps({"type": "assistant", "message": {"content": [tool]}})
        st._append_delta_locked(row("2", {"advance": True}))
        st._prepend_history_locked(row("1", {"items": [
            {"content": "First", "status": "in_progress"}, {"content": "Second", "status": "pending"}]}))
        items = st.messages[0]["structured"]["items"]
        self.assertEqual([it["status"] for it in items], ["completed", "in_progress"])
        st._append_delta_locked(row("3", {"done": [2]}))
        self.assertEqual(items[-1]["status"], "completed")
        self.assertFalse(st.unmatched_plan)

    def test_image_disable_and_clear_during_ocr(self):
        st = make_isolated_state()
        st.translate_images = True
        st._upsert_image_locked("im", "assistant", "image/png", "YQ==", "")
        st.set_options({"translate_images": False})
        self.assertFalse(any(m.get("image_b64") for m in st.messages))
        self.assertFalse(st.get_state()["messages"])

    def test_short_choices_do_not_echo_prompt_examples(self):
        st = make_isolated_state()
        with mock.patch.object(st, "_post_stream", return_value="取消") as send:
            st._stream_chunk_local("Cancel", lambda _: None)
            prompt = send.call_args.args[1]["messages"][0]["content"]
            self.assertNotIn("[[C0]]", prompt)
            self.assertNotIn("构建", prompt)
            send.reset_mock()
            st._upsert_message_locked("w", "assistant", "wrap_up", "Options", "")
            st._translate_wrap_up(0, "w", {"actions": [{"label": "Yes"}, {"label": "No"}]})
            self.assertEqual([a["label"] for a in st.messages[0]["structured_tr"]["actions"]], ["是", "否"])
            send.assert_not_called()

    def test_technical_prompt_and_ocr_error(self):
        st = make_isolated_state()
        st.translate_images = True
        with mock.patch.object(st, "_post_stream", return_value="构建完成") as send:
            st._stream_chunk_local("The build completed successfully.", lambda _: None)
            self.assertIn("构建", send.call_args.args[1]["messages"][0]["content"])
        st._upsert_image_locked("img", "assistant", "image/png", "YQ==", "")
        with mock.patch.object(server.shutil, "which", return_value=None):
            st._translate_image(0, "img", "YQ==")
        self.assertEqual(st.messages[0]["status"], "error")
        self.assertIn("tesseract", st.messages[0]["error"])

    def test_window_retains_current_plan(self):
        st = make_isolated_state()
        st.show_tools = True
        st._upsert_plan_locked("p", "Plan", "", "", {"items": [{"content": "First", "status": "pending"}]})
        for i in range(110):
            st._upsert_message_locked(str(i), "assistant", "text", "Sample", "")
        self.assertEqual(st.get_state(window=True)["current_plan"]["id"], "p")
        self.assertIsNone(st.set_options({"show_tools": False}, window=True).get("current_plan"))

    def test_protected_code_with_quotes_and_tabs(self):
        for sample in ["- ```js\n  let private = 1;\n  ```", "> ```js\n> let private = 1;\n> ```",
                       "    private = 1", "\tprivate = 1", "- Note\n\n    private = 1"]:
            st = make_isolated_state()
            st._stream_chunk_local = mock.Mock(side_effect=lambda s, cb: s)
            st._upsert_message_locked("m", "assistant", "text", sample, "")
            st._translate_markdown_message(0, "m", sample)
            self.assertNotIn("private", str(st._stream_chunk_local.call_args_list))
            self.assertEqual(st.messages[0]["translation"], sample)

    def test_window_delta(self):
        st = make_isolated_state()
        for i in range(2000):
            st._upsert_message_locked(str(i), "assistant", "text", "Sample text", "")
        first = st.get_state(window=True)
        self.assertLessEqual(len(first["messages"]), 100)
        st._update_item(0, "1999", translation="新译文")
        change = st.get_state(revision=first["revision"], window=True)
        self.assertEqual([m["id"] for m in change["patch"]], ["1999"])
        older = st.get_state(window=True, anchor=first["messages"][0]["id"])
        self.assertEqual(older["messages"][-1]["id"], str(int(first["messages"][0]["id"]) - 1))


class ServiceTests(unittest.TestCase):
    def test_setup_and_ocr_are_opt_in(self):
        st = make_isolated_state("setup")
        self.assertTrue(st.get_state()["setup_required"])
        self.assertFalse(st.translate_images)
        st._upsert_message_locked("m", "assistant", "text", "Hello", "")
        self.assertIsNone(st._next_pending_job())
        self.assertFalse(st._upsert_image_locked("im", "assistant", "image/png", "YQ==", ""))
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text())
        defaults = {x["id"]: x.get("default") for x in manifest["contributes"]["settings"]}
        self.assertEqual(defaults["engine"], "setup")
        self.assertEqual(defaults["translate-images"], "false")

    def test_local_scope_and_model_list(self):
        for invalid in ("https://example.org/v1", "http://localhost.example.org:11434/v1",
                        "http://127.0.0.1:9999/admin", "http://foo@localhost:9000/v1",
                        "http://127.0.0.1:8000/v1?secret=1", "file:///tmp/a", "http://localhost/v1"):
            with self.assertRaises(RuntimeError):
                server.local_endpoint(invalid)
        self.assertEqual(server.local_endpoint("http://[::1]:1234/v1/").path, "/v1")
        with mock.patch.object(server.http.client, "HTTPConnection") as conn:
            res = conn.return_value.getresponse.return_value
            res.status = 200
            res.read.return_value = b'{"data":[{"id":"demo:8b"},{"id":"demo:8b"},{"id":"x\\n"}]}'
            self.assertEqual(server.list_local_models("http://localhost:11434/v1"), ["demo:8b"])
            conn.return_value.request.assert_called_once_with("GET", "/v1/models")
            res.status = 302
            with self.assertRaises(RuntimeError):
                server.list_local_models("http://localhost:11434/v1")

    def test_switch_cancels_jobs_keeps_scope_and_secrets(self):
        st = make_isolated_state()
        st._upsert_message_locked("m", "assistant", "text", "Hello", "")
        gen, mid, _ = st._next_pending_job()
        with mock.patch.dict(os.environ, {"LIVE_TRANS_ANTHROPIC_KEY": "fake-credential",
                                          "LIVE_TRANS_ANTHROPIC_MODEL": "MiniMax-M3.1-Flash",
                                          "LIVE_TRANS_ANTHROPIC_BASE": "https://api.minimax.cn/anthropic"}):
            info = st.service_info()
            self.assertTrue(info["providers"]["anthropic"]["has_key"])
            self.assertNotIn("fake-credential", json.dumps(info))
            with self.assertRaises(RuntimeError):
                st.switch_service({"engine": "anthropic", "base": "https://other.invalid"})
            st.switch_service({"engine": "anthropic"})
            self.assertTrue(st.paused)
            self.assertIsNone(st._next_pending_job())
            st._update_item(gen, mid, translation="stale", status="done")
            self.assertFalse(st.messages[0]["translation"])
            st.switch_service({"engine": "local", "base": "http://localhost:11434/v1", "model": "demo:8b"})
            self.assertFalse(st.api_key)
            self.assertIn("demo:8b", st.get_state()["engine_label"])
            self.assertEqual(len(st.messages), 1)
            self.assertFalse(st.get_state()["setup_required"])

    def test_probe_fixed_input_isolated(self):
        def post(st, url, payload, headers, label, callback):
            self.assertEqual(url.path, "/v1/chat/completions")
            self.assertEqual(payload["model"], "test:1")
            self.assertNotIn("Authorization", headers)
            self.assertIn(server.SAMPLE, payload["messages"][-1]["content"])
            callback("测试")
            return "测试通过"
        with mock.patch.object(server.TranslatorState, "_post_stream", post):
            result = server.test_service({"engine": "local", "base": "http://localhost:1234/v1", "model": "test:1"})
            self.assertEqual(result["translation"], "测试通过")
            self.assertGreaterEqual(result["total_ms"], result["first_ms"])
            with self.assertRaises(RuntimeError):
                server.test_service({"engine": "local", "text": "private"})

    def test_minimax_cross_protocol_path_is_rejected(self):
        for engine, base in (("anthropic", "https://api.minimax.cn/v1"), ("openai", "https://api.minimax.io/anthropic")):
            with self.assertRaises(RuntimeError):
                server.cloud_endpoint(base, engine)

    def test_invalid_apply_preserves_image_scope_and_current_profile(self):
        st = make_isolated_state()
        with self.assertRaises(RuntimeError):
            st.service_request({"action": "apply", "engine": "local", "images": "true",
                                "base": "https://example.invalid/v1", "model": "llm"})
        self.assertFalse(st.translate_images)
        self.assertEqual(st.engine, "local")
        with mock.patch.dict(os.environ, {"LIVE_TRANS_ANTHROPIC_KEY": "test-secret",
                                          "LIVE_TRANS_ANTHROPIC_MODEL": "demo",
                                          "LIVE_TRANS_ANTHROPIC_BASE": "https://api.minimax.cn/anthropic"}):
            state = st.service_request({"action": "apply", "engine": "anthropic", "images": "true"})
        self.assertTrue(state["paused"])
        self.assertTrue(state["translate_images"])
        self.assertNotIn("test-secret", json.dumps(state))

    def test_restore_before_scheduling_and_single_local_worker(self):
        st = make_isolated_state()
        st.wait_for_ui = True
        st._upsert_message_locked("m", "assistant", "text", "Build complete.", "")
        self.assertIsNone(st._next_pending_job())
        st.switch_service({"engine": "local", "base": "http://localhost:1234/v1", "model": "example"})
        self.assertIsNone(st._next_pending_job())
        st.get_state(heartbeat=True)
        self.assertIsNone(st._next_pending_job())
        st.service_request({"action": "ready", "instance": st.instance})
        st.worker.index = 2
        self.assertIsNone(st._next_pending_job())
        st.worker.index = 0
        self.assertEqual(st._next_pending_job()[1], "m")

    def test_detection_is_manual_and_scoped(self):
        st = make_isolated_state("setup")
        with mock.patch.object(server, "list_local_models", return_value=["ok"]) as listed:
            with mock.patch.object(server, "ocr_ready", return_value=False):
                self.assertFalse(st.service_info()["ocr_ready"])
            listed.assert_not_called()
            with self.assertRaises(RuntimeError):
                st.service_request({"action": "discover", "base": "http://localhost:9999/v1"})
            token = st.service_request({"action": "discover"})
            for _ in range(100):
                result = st.service_request({"action": "result", **token})
                if not result.get("pending"):
                    break
                time.sleep(.01)
            self.assertEqual([p["base"] for p in result["services"]],
                             [f"http://127.0.0.1:{p}/v1" for p in (11434, 1234, 8080, 18765)])
            self.assertEqual(listed.call_count, 4)
            self.assertTrue(st.setup_required)
            with self.assertRaises(RuntimeError):
                st.service_request({"action": "result", "ticket": "stale"})

    def test_english_target_does_not_skip_probe(self):
        with mock.patch.dict(os.environ, {"LIVE_TRANS_TARGET_LANG": "English"}, clear=True), \
             mock.patch.object(server.TranslatorState, "_post_stream", return_value=server.SAMPLE) as request:
            result = server.test_service({"engine": "local"})
            request.assert_called_once()
            self.assertNotEqual(result["source"], result["translation"])

    def test_ocr_checks_english_and_does_not_pass_cloud_config(self):
        with mock.patch.dict(os.environ, {"LIVE_TRANS_OPENAI_KEY": "dummy"}), \
             mock.patch.object(server.shutil, "which", return_value="/usr/bin/tesseract"), \
             mock.patch.object(server.subprocess, "run") as cmd:
            cmd.return_value.returncode = 0
            cmd.return_value.stdout = b"osd\n"
            self.assertFalse(server.ocr_ready())
            cmd.return_value.stdout = b"eng\nosd\n"
            self.assertTrue(server.ocr_ready())
            self.assertNotIn("LIVE_TRANS_OPENAI_KEY", cmd.call_args.kwargs["env"])
            cmd.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, "图片识别失败"):
                server.extract_image_text(b"corrupt")


class StabilityTests(unittest.TestCase):
    def test_authorization_bound_to_scope(self):
        st = make_isolated_state("anthropic")
        st.cloud_guarded = st.paused = True
        st.active_session = dict(id="A", title="A", project="p", mtime_ms=1)
        old = st.get_state()
        new = st.set_options({"show_tools": True})
        for token in ("", old["cloud_scope"]):
            self.assertTrue(st.set_options(dict(paused=False, cloud_session="A", cloud_scope=token))["paused"])
        self.assertFalse(st.set_options(dict(paused=False, cloud_session="A", cloud_scope=new["cloud_scope"]))["paused"])
        self.assertTrue(st.set_options({"translate_images": True})["paused"])

    def test_task_prompt_never_becomes_translation_input(self):
        for name in ("Task", "Agent", "mcp__provider__Task"):
            result = server.format_tool_use(name, {"prompt": "private sample\nsecond"})
            self.assertNotIn("private sample", repr(result))
            self.assertFalse(result[3])

    def test_old_panel_cannot_release_new_backend(self):
        st = make_isolated_state()
        st.wait_for_ui = True
        st._upsert_message_locked("a", "assistant", "text", "Build project", "")
        st.get_state(heartbeat=True)
        self.assertIsNone(st._next_pending_job())
        with self.assertRaises(RuntimeError):
            st.service_request(dict(action="ready", instance="old"))
        self.assertTrue(st.wait_for_ui)
        st.service_request(dict(action="ready", instance=st.instance))
        self.assertIsNotNone(st._next_pending_job())

    def test_pause_survives_model_switch(self):
        st = make_isolated_state()
        st.set_options({"paused": True})
        self.assertTrue(st.switch_service({"engine": "local", "model": "next"})["paused"])
        st.set_options({"paused": False})
        self.assertFalse(st.switch_service({"engine": "local", "model": "third"})["paused"])

    def test_ocr_replay_keeps_loaded_messages(self):
        st = make_isolated_state()
        st.active_session = dict(id="a", title="A", project="P", mtime_ms=1)
        st.active_offset = 2000
        st.watcher_proc = object()
        sent = []
        st._send_watcher_cmd = sent.append
        for i in range(150):
            st._append_jsonl_row_locked(dict(type="assistant", uuid=str(i), text=f"Example {i}", _pos=i * 10))
        st.messages[0].update(status="done", translation="示例")
        st.set_options({"translate_images": True})
        self.assertEqual(sent[-1]["replay_from"], 0)
        photo = dict(type="assistant", uuid="photo", _pos=5, message=dict(content=[
            dict(type="image", source=dict(type="base64", media_type="image/png", data="YQ=="))]))
        st._ingest_poll_data(dict(image_session="a", delta=json.dumps(photo)))
        self.assertEqual(len(st.messages), 151)
        self.assertEqual(st.messages[1]["kind"], "image")
        self.assertEqual(st.messages[0]["translation"], "示例")
        st.set_options({"translate_images": False})
        self.assertEqual(len(st.messages), 150)

    def test_middle_edit_invalidates_resume(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        with tempfile.TemporaryFile() as f:
            f.write(b"x" * 16000)
            f.flush()
            old = ns["file_guard"](f, 16000)
            time.sleep(.01)
            f.seek(7000)
            f.write(b"EDIT")
            f.flush()
            self.assertNotEqual(ns["file_guard"](f, 16000), old)

    def test_ambiguous_metadata_does_not_override_both_projects(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        with tempfile.TemporaryDirectory() as tmp:
            root = ns["home"] = pathlib.Path(tmp)
            for name in ("one", "two"):
                p = root / ".claude/projects" / name / "same.jsonl"
                p.parent.mkdir(parents=True)
                p.write_text('{"type":"assistant","text":"sample"}\n')
                meta = root / ".local/share/desktop-profiles" / name / "data/claude-code-sessions/a/b/local_same.json"
                meta.parent.mkdir(parents=True)
                meta.write_text(json.dumps(dict(cliSessionId="same", title=name, cwd="/work/" + name)))
            self.assertEqual({r["project"] for r in ns["scan_sessions"]()}, {"one", "two"})

    def test_missing_ids_and_replaced_image(self):
        st = make_isolated_state()
        st.translate_images = st.translate_user = True
        for i in (1, 2):
            st._append_jsonl_row_locked(dict(type="assistant", message=dict(content=f"Part {i}"), apiBlockIndex=0))
            st._append_jsonl_row_locked(dict(type="user", message=dict(content=[
                dict(type="image", source=dict(type="base64", data="YQ==" if i == 1 else "Yg=="))])))
        self.assertEqual(len(st.messages), 4)
        st._upsert_image_locked("im", "assistant", "image/png", "YQ==", "")
        st.messages[-1].update(source="Old", translation="旧", status="done", image_b64="")
        st._upsert_image_locked("im", "assistant", "image/png", "Yg==", "")
        self.assertEqual(len(st.messages), 5)
        self.assertEqual(st.messages[-1]["image_b64"], "Yg==")
        self.assertFalse(st.messages[-1]["source"])

    def test_incomplete_model_replies_not_cached(self):
        for reason in ("bad-json", "refusal", "pause_turn", "tool_use"):
            if reason == "bad-json":
                st = make_isolated_state()
                raw = b'data:{"choices":[{"delta":{"content":"first"}}]}\ndata:{broken\ndata:[DONE]\n'
            else:
                st = make_isolated_state("anthropic")
                st.api_key, st.api_base = "dummy", "https://example.invalid"
                raw = (b'data:{"type":"content_block_delta","delta":{"type":"text_delta","text":"half"}}\n'
                       b'data:{"type":"message_delta","delta":{"stop_reason":"' + reason.encode() +
                       b'"}}\ndata:{"type":"message_stop"}\n')
            st._post_stream = lambda *a: st._read_sse(io.BytesIO(raw), a[-1], time.monotonic() + 2)
            with self.subTest(reason=reason), self.assertRaises(RuntimeError):
                st._translate_one_segment("Translate this", lambda _: None)
            self.assertFalse(st.cache)

    def test_ocr_does_not_occupy_local_model_worker(self):
        st = make_isolated_state()
        st.translate_images = True
        st._upsert_image_locked("im", "assistant", "image/png", "YQ==", "")
        started, release, sent = threading.Event(), threading.Event(), threading.Event()
        def detect(data):
            started.set()
            release.wait(4)
            return "Old image"
        def translate(*args):
            sent.set()
            return "正文"
        with mock.patch.object(server, "extract_image_text", detect), mock.patch.object(st, "_post_stream", translate):
            try:
                for worker in st.workers:
                    worker.start()
                self.assertTrue(started.wait(2))
                st.set_options({"translate_images": False})
                with st.lock:
                    st._upsert_message_locked("msg", "assistant", "text", "Body text", "")
                st.wake_translate.set()
                self.assertTrue(sent.wait(1.5))
            finally:
                release.set()
                st.stop_event.set()
                st.wake_translate.set()
                for worker in st.workers:
                    worker.join(2)
        self.assertNotIn("im", st.msg_index)

    def test_probe_expiry_releases_slot(self):
        st = make_isolated_state()
        gate = threading.Event()
        def delayed(base):
            gate.wait(3)
            return ["old"]
        with mock.patch.object(server, "list_local_models", delayed):
            first = st.service_request(dict(action="models", base="http://localhost:1234/v1"))
            try:
                st.probe_deadline = time.monotonic() - 1
                self.assertIn("error", st.service_request(dict(action="result", **first)))
                with mock.patch.object(server, "detect_local", return_value=[]):
                    second = st.service_request(dict(action="discover"))
                    for _ in range(100):
                        if not st.probe_result.get("pending"):
                            break
                        time.sleep(.01)
            finally:
                gate.set()
        self.assertEqual(st.service_request(dict(action="result", **second)), {"services": []})

    def test_controls_keep_history_anchor(self):
        st = make_isolated_state()
        for i in range(120):
            st._upsert_message_locked(str(i), "assistant", "text", f"Message {i}", "")
        page = st.get_state(window=True, anchor="36")
        for after in (st.set_options({"show_thinking": False, "anchor": "36"}, window=True),
                      st.switch_service({"engine": "local", "model": "other", "anchor": "36"})):
            self.assertEqual(after["anchor"], "36")
            self.assertEqual([m["id"] for m in page["messages"]], [m["id"] for m in after["messages"]])

    def test_question_text_without_options(self):
        st = make_isolated_state()
        st._append_jsonl_row_locked(dict(type="assistant", message=dict(content=[
            dict(type="tool_use", name="AskUserQuestion", id="ask", input=dict(questions=[
                dict(question="Which file?", options=[{"label": "Option A"}])]))])))
        self.assertEqual([m["source"] for m in st.get_state()["messages"]], ["Which file?"])
        visible = st.set_options({"show_tools": True})["messages"]
        self.assertEqual(len(visible), 1)
        self.assertIn("Option A", visible[0]["source"])

    def test_removed_ocr_anchor_uses_adjacent_text(self):
        st = make_isolated_state()
        st.translate_images = True
        st._upsert_message_locked("old", "assistant", "text", "Older row", "")
        st._upsert_image_locked("im", "assistant", "image/png", "YQ==", "")
        st._upsert_message_locked("new", "assistant", "text", "Newer row", "")
        result = st.set_options({"anchor": "im", "translate_images": False}, window=True)
        self.assertEqual(result["anchor"], "new")
        self.assertEqual([m["id"] for m in result["messages"]], ["old"])

    def test_replay_is_bounded_and_only_returns_images(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        ns.update(read_images=True, max_reset_bytes=1)
        data = dict(type="assistant", message=dict(content=[dict(type="text", text="body"),
                    dict(type="image", source=dict(type="base64", media_type="image/png", data="YQ=="))]))
        line = (json.dumps(data) + "\n").encode()
        raw = line * 3
        cursor = 0
        for _ in range(3):
            page, next_pos, skip = ns["read_delta"](io.BytesIO(raw), cursor, len(raw), False, False, True, True)
            self.assertFalse(skip)
            self.assertNotIn("body", page)
            self.assertEqual(json.loads(page)["_pos"], cursor)
            self.assertEqual(json.loads(page)["message"]["content"][1]["type"], "image")
            cursor = next_pos
        self.assertEqual(cursor, len(raw))

    def test_model_list_has_wall_clock_limit(self):
        class Drip(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for part in [b'{"data":', b'[', b'{"id":', b'"model"}]}']:
                        self.wfile.write(part)
                        self.wfile.flush()
                        time.sleep(.65)
                except OSError:
                    pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip) as httpd:
            thread = threading.Thread(target=httpd.handle_request, daemon=True)
            thread.start()
            with self.assertRaises(RuntimeError):
                server.list_local_models(f"http://127.0.0.1:{httpd.server_port}/v1")
            thread.join(2)

    def test_inline_marker_normalization_and_sentence_retry(self):
        # 1. 全角双括号、括号间空格与无冲突单括号自动归一化
        self.assertEqual(
            server.normalize_inline_markers("查看【【C0】】和［［ c 1 ］］以及 [C2]", ["0", "1", "2"], "See [[C0]] [[C1]] [[C2]]"),
            "查看[[C0]]和[[C1]]以及 [[C2]]",
        )
        # 原文已含同名孤立单括号 [C0] 时不误替换
        self.assertEqual(
            server.normalize_inline_markers("保留 [C0] 与 【【C1】】", ["0", "1"], "Keep [C0] [[C0]] and [[C1]]"),
            "保留 [C0] 与 [[C1]]",
        )

        # 2. 全角归一化命中第一层后正常回填并写入缓存
        st = make_isolated_state()
        st._stream_chunk_local = lambda text, cb: "打开【【C0】】并检查 [C1]"
        out = st._translate_one_segment("Open `MeiloX` and check `AGPL`", lambda _: None)
        self.assertEqual(out, "打开`MeiloX`并检查 `AGPL`")
        self.assertTrue(st.cache)

        # 3. 多句整段丢标 -> 自动按句拆分重试并保留完整语序与缓存
        st2 = make_isolated_state()
        calls = []

        def sentence_model(text, cb):
            calls.append(text)
            if "First" in text and "Second" in text:
                return "第一句和第二句都丢了标记"
            if "First" in text:
                return "第一句打开 [[C0]]。"
            return "第二句检查 [[C1]]。"

        st2._stream_chunk_local = sentence_model
        out2 = st2._translate_one_segment("First open `MeiloX`. Second check `README`.", lambda _: None)
        self.assertEqual(out2, "第一句打开 `MeiloX`。 第二句检查 `README`。")
        self.assertTrue(st2.cache)
        self.assertEqual(len(calls), 3)

        # 4. 带 Markdown 链接的短句触发第三层切分兜底时，不破坏 [label](target) 结构
        st3 = make_isolated_state()

        def link_drop_model(text, cb):
            if "[[C" in text:
                return "模型吞掉了链接"
            return {"See": "查看", "the guide": "这份指南", "now": "现在"}.get(text, text)

        st3._stream_chunk_local = link_drop_model
        out3 = st3._translate_one_segment("See [the guide](docs/guide.md) now", lambda _: None)
        self.assertEqual(out3, "查看 [这份指南](docs/guide.md) 现在")
        self.assertFalse(st3.cache)

        # 5. 本地模型 prompt 在含占位符时精准示例实际编号
        st4 = make_isolated_state()
        with mock.patch.object(st4, "_post_stream", return_value="查看 [[C0]]") as send:
            st4._stream_chunk_local("See [[C0]]", lambda _: None)
            prompt = send.call_args.args[1]["messages"][0]["content"]
            self.assertIn("[[C0]]", prompt)

    def test_latest_wrap_up_not_starved_by_older_text(self):
        st = make_isolated_state()
        st.show_tools = True
        st.show_thinking = True
        st._upsert_message_locked("old_txt", "assistant", "text", "Older message", "")
        st._upsert_message_locked("old_think", "assistant", "thinking", "Deep thought", "")
        st._upsert_message_locked(
            "new_wrap", "assistant", "wrap_up", "Done", "",
            title="下一步选择", translate_tool=True,
            structured={"recap": "Done", "ask": "Next?", "actions": []},
        )
        st._upsert_message_locked("new_think", "assistant", "thinking", "Latest thought", "")
        # 主视图最新 wrap_up 应优先于更早的 text 以及最新的 thinking
        first = st._next_pending_job()
        self.assertEqual(first[1:], ("new_wrap", "wrap_up"))
        st._update_item(first[0], first[1], status="done", translation="完成")
        second = st._next_pending_job()
        self.assertEqual(second[1:], ("old_txt", "text"))
        st._update_item(second[0], second[1], status="done", translation="旧消息")
        third = st._next_pending_job()
        self.assertEqual(third[1:], ("new_think", "thinking"))


class PatchReleaseTests(unittest.TestCase):
    @staticmethod
    def row(*blocks):
        return {"type": "assistant", "uuid": "same", "message": {"content": list(blocks)}}

    @staticmethod
    def text(value):
        return {"type": "text", "text": value}

    def test_negative_plan_input_cannot_become_tool_request(self):
        st = make_isolated_state()
        st.show_tools = True
        st._append_jsonl_row_locked(self.row(dict(type="tool_use", name="ExitPlanMode", id="p",
                                                  input={"plan": "Secret plan", "description": "Secret plan"})))
        st._reset_translations_locked()
        self.assertIsNone(st._next_pending_job())

    def test_replacement_releases_withdrawn_image_even_when_corrupt(self):
        st = make_isolated_state()
        st.translate_images = True
        def photo(value):
            return dict(type="image", source=dict(type="base64", media_type="image/png", data=value))
        st._append_jsonl_row_locked(self.row(photo("YQ==")))
        self.assertEqual(len(st.messages), 1)
        st._append_jsonl_row_locked(self.row(photo("bad.")))
        self.assertFalse(st.messages)

    def test_assistant_edits_and_added_blocks_are_separate(self):
        st = make_isolated_state()
        for pos in (0, 1):
            row = self.row(self.text("Field " + str(pos)))
            row["apiBlockIndex"] = pos
            row["message"]["id"] = "shared"
            st._append_jsonl_row_locked(row)
        self.assertEqual([m["source"] for m in st.messages], ["Field 0", "Field 1"])
        st._append_jsonl_row_locked({**row, "message": {"id": "shared", "content": []}})
        self.assertEqual([m["source"] for m in st.messages], ["Field 0"])

    def test_user_images_preserve_interleaved_order(self):
        st = make_isolated_state()
        st.translate_images = st.translate_user = True
        im = dict(type="image", source=dict(type="base64", media_type="image/png", data="YQ=="))
        row = self.row(self.text("first"), im, self.text("last"))
        row["type"] = "user"
        st._append_jsonl_row_locked(row)
        self.assertEqual([m["source"] for m in st.messages], ["first", "", "last"])
        row["message"]["content"] = [self.text("new")]
        st._append_jsonl_row_locked(row)
        self.assertEqual([m["source"] for m in st.messages], ["new"])

    def test_command_without_description_or_disguised_summary_is_not_scheduled(self):
        st = make_isolated_state()
        st.show_tools = True
        for name in ("mcp__custom__wrap_up_task", "Bash", "ExitPlanMode"):
            st._append_jsonl_row_locked(self.row(dict(
                type="tool_use", name=name, id="call", input=dict(
                    command="echo example", plan="Private proposal", recap="Hidden content"))))
            self.assertIsNone(st._next_pending_job())
            self.assertEqual(len(st.messages), 1)

    def test_historical_row_cannot_resurrect_removed_block(self):
        st = make_isolated_state()
        st._append_jsonl_row_locked(self.row(self.text("New reply")))
        st._prepend_history_locked(json.dumps(self.row(self.text("Previous"), self.text("Obsolete"))))
        self.assertEqual([m["source"] for m in st.messages], ["New reply"])

    def test_older_text_advances_during_constant_append(self):
        st = make_isolated_state()
        for i in range(40):
            st._upsert_message_locked(str(i), "assistant", "text", "English reply", "")
        self.assertIn("0", [st._next_pending_job()[1] for _ in range(16)])

    def test_wrong_content_version_does_not_pass_ping(self):
        self.assertEqual(server.answer({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"], -32600)

    def test_empty_snapshot_suppresses_earlier_page(self):
        st = make_isolated_state()
        st._append_jsonl_row_locked(self.row())
        st._prepend_history_locked(json.dumps(self.row(self.text("Withdrawn"))))
        self.assertFalse(st.messages)

    def test_tool_filter_applies_after_retry_and_model_change(self):
        st = make_isolated_state()
        st.show_tools = True
        st._append_jsonl_row_locked(self.row(dict(type="tool_use", id="t", name="Bash", input=dict(
            description="Build the project", command="test\n```\nDO NOT SEND", path="demo-path"))))
        for _ in range(2):
            gen, mid, kind = st._next_pending_job()
            with mock.patch.object(st, "_translate_one_segment", return_value="构建") as send:
                st._process_job(gen, mid, kind, dict(st.messages[0]))
            self.assertEqual(send.call_args.args[0], "Build the project")
            self.assertIn("demo-path", st.messages[0]["translation"])
            st._reset_translations_locked()

    def test_bad_image_error_releases_original(self):
        st = make_isolated_state()
        st.translate_images = True
        st._upsert_image_locked("broken", "assistant", "image/png", "YQ==", "")
        gen, mid, kind = st._next_pending_job()
        with mock.patch.object(server.shutil, "which", return_value=None):
            st._process_job(gen, mid, kind, dict(st.messages[0]))
        self.assertEqual(st.messages[0]["status"], "error")
        self.assertFalse(st.messages[0]["image_b64"])

    def test_origin_scope_is_not_implicit_after_service_change(self):
        st = make_isolated_state()
        st._upsert_message_locked("u", "user", "text", "Example text", "")
        st.set_options({"translate_user": True})
        st.messages[0].update(status="done", translation="示例文字")
        st.set_options({"translate_user": False})
        self.assertEqual(st.messages[0]["translation"], "")
        self.assertIsNone(st._next_pending_job())

    def test_tool_translation_uses_description_instead_of_command(self):
        st = make_isolated_state()
        st.show_tools = True
        st._append_jsonl_row_locked(self.row(
            {"type": "tool_use", "name": "Bash", "id": "b", "input": {
                "description": "Explain build", "command": "echo demo\n```\nDO NOT SEND",
                "file_path": "demo-file"}},
            {"type": "tool_use", "name": "ExitPlanMode", "id": "p", "input": {"plan": "HIDDEN PLAN"}},
        ))
        received = []
        def send(text, callback):
            received.append(text)
            st.stop_event.set()
            return "构建说明"
        with mock.patch.object(st, "_translate_one_segment", send):
            st._translate_loop(0)
        self.assertEqual(received, ["Explain build"])
        self.assertIn("DO NOT SEND", st.messages[0]["source"])

    def test_replaced_row_drops_siblings_and_pending_translation(self):
        st = make_isolated_state()
        st._append_jsonl_row_locked(self.row(self.text("First"), self.text("Withdrawn")))
        gen, mid, _ = st._next_pending_job()
        st._append_jsonl_row_locked(self.row(self.text("Replacement")))
        st._update_item(gen, mid, translation="late", status="done")
        self.assertEqual([item["source"] for item in st.messages], ["Replacement"])
        self.assertEqual(st.messages[0]["translation"], "")
        self.assertNotIn(mid, st.msg_index)

    def test_invalid_tool_input_does_not_lose_body(self):
        st = make_isolated_state()
        for name, params in [("AskUserQuestion", {"questions": 2}), ("command_job", {"command": " "})]:
            st._append_jsonl_row_locked(self.row(dict(type="tool_use", name=name, input=params),
                                                  self.text("Important answer")))
            self.assertEqual([m["source"] for m in st.get_state()["messages"]], ["Important answer"])

    def test_guard_rejects_edit_plus_growth_and_resumes_plain_append(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        with tempfile.TemporaryFile() as f:
            f.write(b"x" * 25000)
            f.flush()
            guard = ns["file_guard"](f, 25000)
            f.seek(25000)
            f.write(b"row\n")
            f.flush()
            self.assertTrue(ns["can_resume"](f, 25000, guard))
            guard = ns["file_guard"](f, 25004)
            f.seek(12000)
            f.write(b"EDIT")
            f.seek(0, 2)
            f.write(b"tail\n")
            f.flush()
            self.assertFalse(ns["can_resume"](f, 25004, guard))

    def test_project_parent_link_rejected(self):
        ns = {}
        exec(server.REMOTE_WATCHER_SCRIPT.split("commands = b")[0], ns)
        with tempfile.TemporaryDirectory() as tmp:
            root = ns["home"] = pathlib.Path(tmp)
            folder = root / ".claude/projects"
            folder.mkdir(parents=True)
            (root / "outside").mkdir()
            (root / "outside/sample.jsonl").write_text('{"type":"assistant","text":"test"}\n')
            (folder / "shortcut").symlink_to(root / "outside")
            self.assertEqual(ns["scan_sessions"](), [])
            with self.assertRaises(OSError):
                ns["open_regular"](folder / "shortcut/sample.jsonl")

    def test_result_before_older_call(self):
        st = make_isolated_state()
        st.show_tools = True
        st._append_jsonl_row_locked(dict(type="user", message=dict(content=[
            dict(type="tool_result", tool_use_id="x", content="Completed", is_error=True)])))
        st._prepend_history_locked(json.dumps(self.row(dict(type="tool_use", id="x", name="Task", input={}))))
        self.assertEqual(st.messages[0]["tool_result"], "Completed")
        self.assertTrue(st.messages[0]["tool_is_error"])

    def test_bad_delta_never_marks_partial_translation_done(self):
        st = make_isolated_state()
        frames = b'data:{"choices":[{"delta":{"content":"first"}}]}\ndata:{"choices":[{"delta":{"content":[]}}]}\ndata:[DONE]\n'
        with self.assertRaises(RuntimeError):
            st._read_sse(io.BytesIO(frames), lambda _: None, time.monotonic()+2)

    def test_no_mcp_echo_of_unsupported_version(self):
        with mock.patch.object(server, "get_translator"):
            result = server.answer(dict(id=5, method="initialize", params=dict(protocolVersion="unknown")))
        self.assertNotEqual(result["result"]["protocolVersion"], "unknown")

    def test_failed_rows_counted_beyond_window(self):
        st = make_isolated_state()
        for i in range(130):
            st._upsert_message_locked(str(i), "assistant", "text", "中文", "")
        st.messages[0]["status"] = "error"
        self.assertEqual(st.get_state(window=True)["failed_total"], 1)
        self.assertTrue(st.set_options({"retry_errors": True}, window=True)["has_active_jobs"])

    def test_markdown_link_with_nested_parentheses(self):
        protected, tokens = server.protect_inline_tokens("[See this](docs/hello_(test)/a)")
        self.assertNotIn("/a", protected)
        self.assertEqual(server.restore_inline_tokens(protected, tokens), "[See this](docs/hello_(test)/a)")
        self.assertEqual(server.split_markdown_blocks("    - sample command")[0][0], "code")


if __name__ == "__main__":
    unittest.main()
