"""Session Meter regressions, driven through the server's standard input and output.

Each test builds a throwaway HOME with one account folder and one running
session, then does what Claude Code does: appends replies to the session's
transcript and runs the configured status line command with the session's
figures on standard input.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


PLUGIN = Path(__file__).resolve().parents[1]
SESSION = "0d5a1c9e-7b42-4f0e-9a3b-6c1f2e8d4a70"
HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"
WINDOW = 200_000


@unittest.skipIf(os.name == "nt", "the status line command is a POSIX shell command")
class SessionMeterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.env = {**os.environ, "HOME": str(self.home)}
        self.config = self.home / ".claude"
        self.transcript = self.config / "projects" / "-work-app" / (SESSION + ".jsonl")
        self.snapshot = self.home / ".local" / "state" / "session-meter" / "sessions" / (SESSION + ".json")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.touch()
        (self.config / "sessions").mkdir()
        # This process stands in for the session's, so the server finds it running.
        (self.config / "sessions" / ("%d.json" % os.getpid())).write_text(json.dumps({
            "pid": os.getpid(), "sessionId": SESSION, "cwd": "/work/app",
            "startedAt": int((time.time() - 3600) * 1000), "status": "idle",
        }), encoding="utf-8")
        self.server = None
        self.ident = 0
        self.start_server()
        self.addCleanup(self.stop_server)

    # --- the server, over standard input and output ---

    def start_server(self):
        self.stop_server()
        self.server = subprocess.Popen([sys.executable, "-I", "-B", str(PLUGIN / "server.py")], env=self.env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")

    def stop_server(self):
        if self.server:
            self.server.stdin.close()
            self.server.wait(timeout=10)
            self.server.stdout.close()
            self.server = None

    def call(self, name, **arguments):
        self.ident += 1
        self.server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.ident, "method": "tools/call",
                                            "params": {"name": name, "arguments": arguments}}) + "\n")
        self.server.stdin.flush()
        reply = json.loads(self.server.stdout.readline())
        self.assertEqual(reply["id"], self.ident)
        result = reply["result"]
        self.assertFalse(result.get("isError"), result["content"][0]["text"])
        return result

    def usage(self):
        """What session_usage says about the session, and the sentence it words it in."""
        result = self.call("session_usage")
        sessions = [item for account in result["structuredContent"]["accounts"] for item in account["sessions"]]
        self.assertEqual([item["session_id"] for item in sessions], [SESSION])
        line = [line for line in result["content"][0]["text"].splitlines() if line.startswith("- ")][0]
        return sessions[0], line, result["structuredContent"]["auto_compact"]

    # --- what Claude Code does ---

    def reply(self, tokens, model=HAIKU, at=None):
        """One more reply in the session, which leaves its context at this many tokens."""
        at = time.time() if at is None else at
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".%03dZ" % (at % 1 * 1000)
        row = {"type": "assistant", "sessionId": SESSION, "isSidechain": False, "timestamp": stamp, "effort": "high",
               "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "Done."}],
                           "usage": {"input_tokens": 12, "cache_creation_input_tokens": 500,
                                     "cache_read_input_tokens": tokens - 512, "output_tokens": 40}}}
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def redraw(self, tokens, model=HAIKU):
        """The session redraws its status line: the configured command runs with the session's figures."""
        with open(self.config / "settings.json", encoding="utf-8") as file:
            command = json.load(file)["statusLine"]["command"]
        figures = {
            "session_id": SESSION, "transcript_path": str(self.transcript), "version": "2.1.334",
            "workspace": {"current_dir": "/work/app", "project_dir": "/work/app"},
            "model": {"id": model, "display_name": "Haiku 5.5"}, "effort": {"level": "high"},
            "context_window": {"total_input_tokens": tokens, "context_window_size": WINDOW,
                               "used_percentage": tokens * 100 / WINDOW},
        }
        line = subprocess.run(["sh", "-c", command], input=json.dumps(figures).encode(), env=self.env,
                              capture_output=True, check=True, timeout=30).stdout.decode()
        self.assertIn("Haiku 5.5", line)

    def turn(self, tokens):
        """A reply, followed by the redraw a session with a status line makes after it."""
        self.reply(tokens)
        self.redraw(tokens)

    def backdate_snapshot(self, seconds):
        snap = json.loads(self.snapshot.read_text(encoding="utf-8"))
        snap["captured_at"] -= seconds
        self.snapshot.write_text(json.dumps(snap), encoding="utf-8")

    # --- the cases ---

    def test_reply_after_the_line_is_turned_off(self):
        """Enable, collect, disable, then one more reply in the same session."""
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.assertEqual(item["source"], "status_line")
        self.assertIn("context 10k of 200k (5%)", line)

        self.call("status_line_setup", action="disable")
        self.reply(30_000)
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")
        self.assertEqual(item["model"], {"id": HAIKU, "name": "Haiku 5.5"})
        self.assertEqual(item["effort"], "high")
        self.assertIn("context 30k tokens", line)
        self.assertNotIn("%", line)

        self.reply(45_000)
        self.assertEqual(self.usage()[0]["context"]["used_tokens"], 45_000)
        self.start_server()  # nothing of this depends on what a server process remembers
        self.assertEqual(self.usage()[0]["context"],
                         {"used_tokens": 45_000, "window_tokens": WINDOW, "used_percent": None})

    def test_the_percentage_stays_until_a_reply_outdates_it(self):
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        self.call("status_line_setup", action="disable")
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.assertEqual(item["source"], "status_line")

    def test_auto_compact_keeps_the_window_it_learned(self):
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        self.call("auto_compact_setup", enabled=True, percent=60)
        self.call("status_line_setup", action="disable")
        self.reply(30_000)
        for restarted in (False, True):
            if restarted:
                self.start_server()
            item, _, auto = self.usage()
            self.assertEqual(item["context"]["used_tokens"], 30_000)
            self.assertIsNone(item["context"]["used_percent"])
            self.assertEqual(item["context"]["window_tokens"], WINDOW)
            self.assertEqual(item["context"]["compact_at_tokens"], 120_000)
            self.assertEqual(item["context"]["compact_state"], "pending")
            self.assertEqual([(model["id"], model["window_tokens"], model["compact_at_tokens"]) for model in auto["models"]],
                             [(HAIKU, WINDOW, 120_000)])

        # Changing the share, and switching the feature on, still work with the line off.
        self.assertEqual(self.call("auto_compact_setup", enabled=True, percent=80)["structuredContent"]["percent"], 80)
        self.assertEqual(self.usage()[0]["context"]["compact_at_tokens"], 160_000)
        self.call("auto_compact_setup", enabled=False)
        self.call("auto_compact_setup", enabled=True, percent=60)
        self.assertEqual(self.usage()[0]["context"]["compact_at_tokens"], 120_000)

    def test_another_model_after_the_line_is_turned_off(self):
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        self.call("status_line_setup", action="disable")
        self.reply(30_000, model=OPUS)
        item, line, _ = self.usage()
        self.assertEqual(item["model"], {"id": OPUS, "name": "Opus 5.5"})
        # The window the snapshot holds belonged to the model the session was on before.
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": None, "used_percent": None})
        self.assertIn("Opus 5.5", line)

    def test_a_line_that_is_on_is_given_time_to_redraw(self):
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        self.reply(30_000)  # the redraw that follows this reply has not happened yet
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.redraw(30_000)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": 15})
        self.assertEqual(item["source"], "status_line")

    def test_a_session_that_stopped_redrawing_its_line(self):
        """The line is on, yet this session has not redrawn it since an earlier reply."""
        self.call("status_line_setup", action="enable")
        self.turn(10_000)
        self.backdate_snapshot(600)
        self.reply(30_000, at=time.time() - 300)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")

    def test_a_snapshot_newer_than_the_last_reply_stands_while_the_line_is_on(self):
        """A session that was reopened redraws its line before it has had a reply."""
        self.call("status_line_setup", action="enable")
        self.reply(30_000, at=time.time() - 300)
        self.redraw(0)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})
        self.assertEqual(item["source"], "status_line")


if __name__ == "__main__":
    unittest.main()
