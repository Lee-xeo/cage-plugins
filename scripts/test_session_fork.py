"""Synthetic Claude Code turns only. No real configuration, login or CLI."""
import json
import os
import shlex
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/environment-import"))
import current
import server
import session_fork as fork
import session_history as history


def encode(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


class ForkTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / "同个项目 c-1"
        self.project.mkdir()
        self.sid = str(uuid.uuid4())
        self.rows = []

        def add(kind, content=None, **fields):
            if content:
                fields["message"] = dict(role=kind, content=content, usage="private")
            self.rows.append(dict(type=kind, sessionId=self.sid, cwd=str(self.project), timestamp="2026-12-01T12:00:00Z",
                                  uuid=str(uuid.uuid4()), parentUuid=self.rows[-1]["uuid"] if self.rows else None, **fields))

        add("user", "blue-orchid-42", permissionMode="private")
        add("attachment", attachment=dict(type="prompt_snapshot", data="private"))
        add("assistant", [dict(type="tool_use", name="Read", id="read", input=dict(file_path="note"))])
        add("user", [dict(type="tool_result", tool_use_id="read", content="mint-river-73")],
            permissionDecision="private", toolUseResult="private")
        add("assistant", [dict(type="text", text="OK")])
        self.rows[-1]["message"]["stop_reason"] = "end_turn"

    @unittest.skipUnless(sys.platform == "darwin", "Mac terminal command")
    def test_fork_uses_the_launching_installation_even_with_an_npm_launcher_on_path(self):
        cli = self.root / "Test App" / "cage"
        cli.parent.mkdir()
        for path in (cli, self.root / "cage", self.root / "claude"):
            path.touch(mode=0o700)
        with patch.object(server.native, "_EXECUTABLE", str(cli)):
            command = server.Importer(self.root).call("session_fork_command", {})["command"]
        args = shlex.split(command)[4:]
        with patch.dict(os.environ, PATH=str(self.root)), patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), patch.object(fork, "choose", side_effect=EOFError):
            with self.assertRaises(EOFError):
                fork.main(*args)
            cli.rename(cli.with_name("old"))
            cli.touch(mode=0o700)
            with self.assertRaisesRegex(history.HistoryError, "安装不匹配"):
                fork.main(*args)

    def test_roundtrip_keeps_one_tool_and_a_connected_main_chain(self):
        rows = self.rows + [dict(type="api-request-blob", message=self.rows[2]["message"]),
                            dict(self.rows[2], isSidechain=True, cwd="/elsewhere")]
        data = history.project_history(encode(rows), self.sid, self.project)
        self.assertNotIn(b"private", data)
        self.assertEqual(data.count(b"tool_use\""), 1)
        self.assertEqual(data.count(b"mint-river-73"), 1)
        saved = list(map(json.loads, data.splitlines()))
        self.assertEqual([r["parentUuid"] for r in saved], [None] + [r["uuid"] for r in saved[:-1]])
        self.assertEqual(history.project_history(data, self.sid, self.project), data)

    def test_interactive_environment_records_are_skipped_on_read_and_resume(self):
        expected = history.project_history(encode(self.rows), self.sid, self.project)
        permission = dict(type="permission-mode", sessionId=self.sid, permissionMode="private")
        rows = [permission, *self.rows[:2]]
        for kind in ("deferred_tools_delta", "agent_listing_delta", "skill_listing", "auto_mode", "remote_session_change"):
            rows.append(dict(self.rows[1], uuid=str(uuid.uuid4()), parentUuid=rows[-1]["uuid"],
                             attachment=dict(type=kind, data="private")))
        rows.extend([dict(self.rows[2], parentUuid=rows[-1]["uuid"]), *self.rows[3:]])
        self.assertEqual(history.project_history(encode(rows), self.sid, self.project), expected)
        saved = encode([permission]) + expected
        self.assertEqual(history.project_history(saved, self.sid, self.project, verify_prefix=4), expected)

    def test_refuse_incomplete_tool_snapshot_branch_queue_and_unknown_data(self):
        rows = self.rows
        bad = [
            rows[:-1], rows + [dict(type="queue-operation", operation="enqueue")],
            [*rows[:3], dict(rows[-1], parentUuid=rows[2]["uuid"])],
            [rows[0], dict(rows[1], attachment=dict(type="unknown")), *rows[2:]],
            rows + [dict(type="summary")], rows + [dict(type="unknown")],
            [*rows[:3], dict(rows[3], type="api-request-blob"), rows[4]],
            [*rows[:3], dict(rows[3], message=dict(role="user", content=[dict(
                type="tool_result", tool_use_id="other", content="orphan")])), rows[4]],
            [*rows[:-1], dict(rows[-1], parentUuid=rows[0]["uuid"])],
            [*rows[:-1], dict(rows[-1], sessionId=str(uuid.uuid4()))],
            [*rows[:-1], dict(rows[-1], message=dict(role="assistant", content=[dict(type="image")]))],
        ]
        for example in bad:
            with self.subTest(example=example[-1]), self.assertRaises(history.HistoryError):
                history.project_history(encode(example), self.sid, self.project)

    def test_nested_project_and_escape_are_rejected(self):
        (self.project / "external").symlink_to(self.root, target_is_directory=True)
        nested = self.project / "nested"
        for cwd in (nested, self.project / "external", self.project.with_name(self.project.name + "0")):
            self.rows[2]["cwd"] = str(cwd)
            with self.assertRaises(history.HistoryError):
                history.project_history(encode(self.rows), self.sid, self.project, [nested])
        self.rows[2]["cwd"] = str(self.project / ".claude/worktrees/feature")
        self.assertIn(b"blue-orchid-42", history.project_history(encode(self.rows), self.sid, self.project))

    def test_changed_source_and_target_collision_never_overwrite(self):
        home = self.root / "config"
        path = home / "projects" / "tag" / (self.sid + ".jsonl")
        path.parent.mkdir(parents=True)
        path.write_bytes(encode(self.rows))
        with patch.object(history, "check_idle"), patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(home)):
            def run(action, sid=self.sid, **args):
                return history.operation(action, "", sid, self.project, (), **args)
            with run("source") as preview:
                self.assertNotIn("data", preview)
            path.write_bytes(path.read_bytes() + encode([dict(type="mode")]))
            before = path.read_bytes()
            with self.assertRaises(history.HistoryError), run("source", expected=preview["stamp"]):
                self.fail()
            with self.assertRaises(history.HistoryError), run("target"):
                self.fail()
            self.assertEqual(path.read_bytes(), before)
            new = str(uuid.uuid4())
            with run("target", new) as target:
                with self.assertRaises(InterruptedError), run("stage", new, data="test", **target) as copy:
                    staged = Path(copy["path"])
                    self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
                    raise InterruptedError
                self.assertFalse(staged.parent.exists())

    def test_changed_default_login_cannot_claim_the_new_users_history(self):
        old = dict(id="a"*24, source="default", status="changed", email="old@example.test")
        new = dict(id="b"*24, source="default", status="ready", email="new@example.test", enabled=False)
        other = dict(id="c"*24, profile_id="d"*24, status="ready", email="other@example.test")
        status = dict(local_vm_storage=True, ready=True, vm_running=True, projects=[], project_groups=[])
        plugin = dict(name="environment-import", enabled=True, loaded=True)
        tools = dict(http_status=200, body=dict(directory=str(fork.HERE.parent), plugins=[plugin]))

        def choices(cards, importing=False):
            (self.root / "claude-accounts.json").write_text(json.dumps(dict(accounts=cards)))
            with patch.object(fork, "PROFILE", self.root), patch.object(current, "run_agent", side_effect=[status, tools]):
                return list(fork.state(None, importing)[1])

        self.assertEqual(choices([new, other]), [new["id"], other["id"]])
        self.assertEqual(choices([old, other]), [other["id"]])
        self.assertEqual(choices([old, new, other]), [other["id"]])
        self.assertEqual(choices([old, new, other], importing=True), [new["id"], other["id"]])
        self.assertEqual(choices([dict(old, status="ready"), new, other], importing=True), [other["id"]])

    def test_selected_code_slot_is_distinct_from_the_account_card(self):
        cards = [dict(id="a"*24, source="default", status="ready", label="one"),
                 dict(id="b"*24, profile_id="c"*24, status="ready", label="two"),
                 dict(id="d"*24, code_unlinked=True, label="three")]
        (self.root / "claude-accounts.json").write_bytes(json.dumps(dict(accounts=cards)).encode())
        selected = current.portable_accounts(self.root, code=True)
        self.assertEqual([item["_code"] for item in selected.values()], ["default", "c"*24, ""])
        self.assertNotIn("_status", current.portable_accounts(self.root)["b"*24])
