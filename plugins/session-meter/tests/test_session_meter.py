"""Session Meter regressions, driven through the server's standard input and output.

Each test builds a throwaway HOME with one account folder and one running
session, then does what Claude Code does: appends replies to the session's
transcript and runs the configured status line command with the session's
figures on standard input.
"""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest


PLUGIN = Path(__file__).resolve().parents[1]
SESSION = "0d5a1c9e-7b42-4f0e-9a3b-6c1f2e8d4a70"
HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-5-5"
ACCOUNT = "4f1c0a9e2b7d36580e1a9c4b"
WINDOW = 200_000


@unittest.skipIf(os.name == "nt", "the status line command is a POSIX shell command")
class SessionMeterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="home [1] ")  # a path that is not safe to use as a pattern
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
        watchdog = threading.Timer(60, self.server.kill)  # a server that hangs fails the test instead of stalling it
        watchdog.start()
        try:
            reply = json.loads(self.server.stdout.readline())
        finally:
            watchdog.cancel()
        self.assertEqual(reply["id"], self.ident)
        result = reply["result"]
        self.assertFalse(result.get("isError"), result["content"][0]["text"])
        return result

    def enable(self):
        """Turn the line on, and wait for the file system's clock to move on. A file written right
        after another can carry the same time, and a session redraws later than that."""
        self.call("status_line_setup", action="enable")
        self.settle()

    def settle(self):
        settings = (self.config / "settings.json").stat().st_mtime_ns
        probe = self.home / "clock"
        while True:
            probe.write_bytes(b"")
            if probe.stat().st_mtime_ns > settings:
                break
            time.sleep(0.001)

    def set_line(self, command):
        """Put a status line in the settings by hand."""
        (self.config / "settings.json").write_text(json.dumps({"statusLine": {"type": "command", "command": command}}),
                                                   encoding="utf-8")
        self.settle()

    def state(self):
        return self.call("session_usage")["structuredContent"]["status_line"]["state"]

    def usage(self):
        """What session_usage says about the session, and the sentence it words it in."""
        result = self.call("session_usage")
        sessions = [item for account in result["structuredContent"]["accounts"] for item in account["sessions"]]
        self.assertEqual([item["session_id"] for item in sessions], [SESSION])
        line = [line for line in result["content"][0]["text"].splitlines() if line.startswith("- ")][0]
        return sessions[0], line, result["structuredContent"]["auto_compact"]

    # --- what Claude Code does ---

    def reply(self, tokens, model=HAIKU, at=None, stamp=None):
        """One more reply in the session, which leaves its context at this many tokens.

        Its row is timed now, or at the given moment, or carries the given stamp as it is (none at all for "").
        """
        at = time.time() if at is None else at
        if stamp is None:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".%03dZ" % (at % 1 * 1000)
        row = {"type": "assistant", "sessionId": SESSION, "isSidechain": False, "timestamp": stamp, "effort": "high",
               "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "Done."}],
                           "usage": {"input_tokens": 12, "cache_creation_input_tokens": 500,
                                     "cache_read_input_tokens": tokens - 512, "output_tokens": 40}}}
        if not stamp:
            del row["timestamp"]
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def run_line(self, data):
        """Run the configured status line command with data on its standard input; what it printed."""
        with open(self.config / "settings.json", encoding="utf-8") as file:
            command = json.load(file)["statusLine"]["command"]
        done = subprocess.run(["sh", "-c", command], input=data, env=self.env, capture_output=True, check=True, timeout=30)
        self.assertEqual(done.stderr, b"")
        return done.stdout.decode()

    def redraw(self, tokens, model=HAIKU, name="Haiku 5.5", effort="high", change=None):
        """The session redraws its status line: the configured command runs with the session's figures."""
        figures = {
            "session_id": SESSION, "transcript_path": str(self.transcript), "version": "2.1.334",
            "workspace": {"current_dir": "/work/app", "project_dir": "/work/app"},
            "model": {"id": model, "display_name": name}, "effort": {"level": effort},
            "context_window": {"total_input_tokens": tokens, "context_window_size": WINDOW,
                               "used_percentage": tokens * 100 / WINDOW},
        }
        if change:
            change(figures)
        line = self.run_line(json.dumps(figures).encode())
        self.assertIn(name.split()[0], line)
        return line

    def turn(self, tokens):
        """A reply, followed by the redraw a session with a status line makes after it."""
        self.reply(tokens)
        self.redraw(tokens)

    def compact(self):
        """The session compacts its conversation, which leaves a boundary in the transcript and no reply."""
        row = {"type": "system", "subtype": "compact_boundary", "sessionId": SESSION, "isSidechain": False,
               "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000Z",
               "compactMetadata": {"trigger": "auto", "preTokens": 120_000, "postTokens": 9_000}}
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def edit_snapshot(self, change):
        snap = json.loads(self.snapshot.read_text(encoding="utf-8"))
        change(snap)
        self.snapshot.write_text(json.dumps(snap), encoding="utf-8")

    def move_session(self, account):
        """Run the session from a Cage account's configuration folder, as Cage does, instead of from
        ~/.claude, which keeps the user's own settings and with them the status line."""
        config = account / "config"
        config.mkdir(parents=True)
        for name in ("sessions", "projects"):
            (self.config / name).rename(config / name)
        self.transcript = config / "projects" / "-work-app" / (SESSION + ".jsonl")
        return config

    def backdate_snapshot(self, seconds):
        self.edit_snapshot(lambda snap: snap.update(captured_at=snap["captured_at"] - seconds))

    # --- the cases ---

    def test_reply_after_the_line_is_turned_off(self):
        """Enable, collect, disable, then one more reply in the same session."""
        self.enable()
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
        self.enable()
        self.turn(10_000)
        self.call("status_line_setup", action="disable")
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.assertEqual(item["source"], "status_line")

    def test_auto_compact_keeps_the_window_it_learned(self):
        self.enable()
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
        self.enable()
        self.turn(10_000)
        self.call("status_line_setup", action="disable")
        self.reply(30_000, model=OPUS)
        item, line, _ = self.usage()
        self.assertEqual(item["model"], {"id": OPUS, "name": "Opus 5.5"})
        # The window the snapshot holds belonged to the model the session was on before.
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": None, "used_percent": None})
        self.assertIn("Opus 5.5", line)

    def test_a_line_that_is_on_is_given_time_to_redraw(self):
        self.enable()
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
        self.enable()
        self.turn(10_000)
        self.backdate_snapshot(600)
        self.reply(30_000, at=time.time() - 300)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")

    def test_a_snapshot_newer_than_the_last_reply_stands_while_the_line_is_on(self):
        """The status line reports 0 some time after the latest reply, as for a session reopened since."""
        self.enable()
        self.reply(30_000, at=time.time() - 300)
        self.redraw(0)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})
        self.assertEqual(item["source"], "status_line")

    def test_turning_the_line_off_changes_nothing_by_itself(self):
        """A session reopened five minutes after its latest reply, whose status line then reports 0;
        nothing is said in it, and the line is turned off."""
        self.enable()
        self.reply(30_000, at=time.time() - 300)
        self.redraw(0)
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})

        self.call("status_line_setup", action="disable")
        after, line_after, _ = self.usage()
        self.assertEqual(after["context"], item["context"])
        self.assertEqual(after["source"], "status_line")
        self.assertEqual(line_after, line)
        self.start_server()
        self.assertEqual(self.usage()[0]["context"], item["context"])

        self.reply(45_000)  # and from its next reply on, the transcript is the later of the two again
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 45_000, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")
        self.assertIn("context 45k tokens", line)

    def test_a_reply_and_a_snapshot_within_the_same_second(self):
        """A snapshot keeps the whole second; which rows the transcript held then tells the order."""
        second = int(time.time())
        self.enable()
        self.reply(30_000, at=second + 0.2)
        self.redraw(0)
        self.edit_snapshot(lambda snap: snap.update(captured_at=second))
        self.call("status_line_setup", action="disable")
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})

        self.reply(45_000, at=second + 0.9)  # written after the snapshot was taken, in the second it carries
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 45_000, "window_tokens": WINDOW, "used_percent": None})

    def test_a_snapshot_written_before_0_2_5(self):
        """It does not say how long the transcript was, so the times decide, and from the
        snapshot's second on a reply counts as the later."""
        second = int(time.time())
        self.enable()
        self.reply(30_000, at=second - 300)
        self.redraw(0)
        self.call("status_line_setup", action="disable")
        self.edit_snapshot(lambda snap: (snap.pop("transcript_size"), snap.pop("transcript_tail"), snap.update(captured_at=second)))
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})
        self.reply(45_000, at=second + 0.2)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 45_000, "window_tokens": WINDOW, "used_percent": None})

    def test_a_status_line_given_no_transcript_path(self):
        """Then the snapshot cannot note the transcript's length either; a reply right after it still counts."""
        self.enable()
        self.reply(10_000)
        self.redraw(10_000, change=lambda figures: figures.pop("transcript_path"))
        self.call("status_line_setup", action="disable")
        self.reply(30_000)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})

    def test_a_transcript_written_afresh_instead_of_added_to(self):
        """Then it is not the transcript the snapshot measured, and the times decide."""
        self.enable()
        self.turn(20_000)
        self.call("status_line_setup", action="disable")
        self.transcript.unlink()
        self.reply(30_000)  # one row, as long as the one that was there
        self.assertEqual(self.transcript.stat().st_size, json.loads(self.snapshot.read_text(encoding="utf-8"))["transcript_size"])
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})

    def test_the_times_on_rows_are_not_asked_where_the_place_is_known(self):
        """Rows timed ahead of the clock, long ago, without a zone or not at all, in the order they are written."""
        ahead = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 120))
        self.enable()
        self.reply(30_000, stamp=ahead)
        self.redraw(0)
        self.call("status_line_setup", action="disable")
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0})
        tokens = 30_000
        for stamp in ("2020-01-01T00:00:00.000Z", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                      time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 14 * 3600)),
                      time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 14 * 3600)), "", "yesterday"):
            tokens += 5_000
            self.reply(tokens, stamp=stamp)
            self.assertEqual(self.usage()[0]["context"], {"used_tokens": tokens, "window_tokens": WINDOW, "used_percent": None}, stamp)

    def test_the_share_is_of_the_whole_window(self):
        """With an auto-compact window set, Claude Code takes its share of that window and still reports
        the model's as the size. The share shown is of the size: on one scale with the bar's mark."""
        self.enable()
        self.reply(100_000)
        compact_window = 120_000
        line = self.redraw(100_000, change=lambda figures: figures["context_window"].update(
            used_percentage=round(100_000 * 100 / compact_window)))
        self.assertIn("ctx 100k/200k 50%", line)
        item, sentence, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 100_000, "window_tokens": WINDOW, "used_percent": 50})
        self.assertIn("context 100k of 200k (50%)", sentence)

    def test_halves_round_up_and_colours_follow_the_figure_shown(self):
        """The terminal line, the tool's text and the overlay all round a half up, and a colour goes by the
        whole number shown: 52.5% is 53% everywhere, and 89.5% is a red 90%."""
        self.enable()
        self.reply(105_000)
        self.assertIn("ctx 105k/200k 53%", self.redraw(105_000))
        item, sentence, _ = self.usage()
        self.assertEqual(item["context"]["used_percent"], 52.5)
        self.assertIn("context 105k of 200k (53%)", sentence)
        self.reply(179_000)
        self.assertIn("\x1b[31m90%", self.redraw(179_000))

    def test_a_window_size_under_one(self):
        """A size that rounds down to nothing gives no window and no share, and costs the report nothing."""
        self.enable()
        self.turn(10_000)
        self.edit_snapshot(lambda snap: snap["context_window"].update(context_window_size=0.5))
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 10_000, "window_tokens": None, "used_percent": None})

    def test_a_status_line_that_reports_no_share(self):
        """Claude Code reports 0 tokens and no percentage while it has no figure; that is a reading as well."""
        self.enable()
        self.reply(30_000, at=time.time() - 300)
        self.redraw(0, change=lambda figures: figures["context_window"].update(used_percentage=None))
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "status_line")
        self.assertIn("context 0 tokens", line)
        self.call("status_line_setup", action="disable")
        self.assertEqual(self.usage()[0]["context"], item["context"])

    def test_turning_the_line_on_does_not_bring_an_old_snapshot_back(self):
        self.enable()
        self.turn(10_000)
        self.call("status_line_setup", action="disable")
        self.reply(30_000)
        latest = {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None}
        self.assertEqual(self.usage()[0]["context"], latest)

        self.enable()  # the session has not drawn the new line yet
        item, _, _ = self.usage()
        self.assertEqual(item["context"], latest)
        self.assertEqual(item["source"], "transcript")

        self.redraw(30_000)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": 15})
        self.assertEqual(item["source"], "status_line")

    def test_a_compaction_with_the_line_on(self):
        """After it, Claude Code reports a context of 0 until the next reply; turning the line off keeps that."""
        self.enable()
        self.turn(120_000)
        self.compact()
        self.redraw(0)
        empty = {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": 0}
        self.assertEqual(self.usage()[0]["context"], empty)
        self.call("status_line_setup", action="disable")
        item, _, _ = self.usage()
        self.assertEqual(item["context"], empty)
        self.assertEqual(item["source"], "status_line")

    def test_a_compaction_after_the_line_is_turned_off(self):
        self.enable()
        self.turn(120_000)
        self.call("status_line_setup", action="disable")
        self.compact()
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")
        self.assertEqual(item["model"], {"id": HAIKU, "name": "Haiku 5.5"})
        self.assertIn("context 0 tokens", line)

        self.reply(40_000)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 40_000, "window_tokens": WINDOW, "used_percent": None})

    def test_a_compaction_in_a_session_that_never_had_a_status_line(self):
        self.reply(120_000)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 120_000, "window_tokens": None, "used_percent": None})
        self.compact()
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": None, "used_percent": None})
        self.assertEqual(item["model"], {"id": HAIKU, "name": "Haiku 5.5"})

    def test_a_busy_session_that_stopped_redrawing_its_line(self):
        """Replies keep coming, each newer than the allowance, but the first one the snapshot lacks is not."""
        self.enable()
        self.turn(10_000)
        self.backdate_snapshot(60)
        now = time.time()
        for tokens, age in ((17_000, 40), (24_000, 20), (31_000, 2)):
            self.reply(tokens, at=now - age)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 31_000, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["source"], "transcript")

    def test_a_line_that_needs_an_update_still_takes_snapshots(self):
        """The settings run this script from where the plugin was before: the session still redraws."""
        before = self.home / "before" / "session-meter"
        before.parent.mkdir()
        before.symlink_to(PLUGIN, target_is_directory=True)
        self.set_line("exec python3 %s" % shlex.quote(str(before / "collector.py")))
        self.assertEqual(self.state(), "stale")
        self.turn(10_000)
        self.reply(30_000)  # the redraw that follows this reply has not happened yet
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})

    def test_a_status_line_that_is_not_this_plugins(self):
        """Whatever it runs, nothing says it takes snapshots: a reply is not kept waiting for one."""
        other = self.home / "other" / "line.py"
        other.parent.mkdir()
        other.symlink_to(PLUGIN / "collector.py")
        self.set_line("exec python3 %s" % shlex.quote(str(other)))
        self.assertEqual(self.state(), "other")
        self.turn(10_000)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.reply(30_000)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 30_000, "window_tokens": WINDOW, "used_percent": None})

    def test_a_compaction_with_no_reply_near_it(self):
        """Nothing at the end of the transcript names a model: the one in the snapshot stays."""
        self.enable()
        self.redraw(120_000)
        self.call("status_line_setup", action="disable")
        self.compact()
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual(item["model"], {"id": HAIKU, "name": "Haiku 5.5"})

        self.snapshot.unlink()
        self.start_server()
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": None, "used_percent": None})
        self.assertIsNone(item["model"])
        self.assertIn("model unknown, context 0 tokens", line)

    def test_files_that_hold_nonsense(self):
        """Numbers that are none, and a row nested deeper than can be read, cost the report nothing else."""
        self.enable()
        self.turn(10_000)
        stray = "11111111-2222-4333-8444-555555555555"
        self.snapshot.with_name(stray + ".json").write_text(
            '{"session_id": "%s", "captured_at": NaN, "context_window": {"total_input_tokens": Infinity}}' % stray, encoding="utf-8")
        self.snapshot.with_name("22222222-2222-4333-8444-555555555555.json").write_text("[" * 100_000, encoding="utf-8")
        self.edit_snapshot(lambda snap: snap["context_window"].update(context_window_size=float("inf")))
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write("[" * 100_000 + "\n")
        # No size to take a share of, so no share, whatever Claude Code's own was.
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 10_000, "window_tokens": None, "used_percent": None})

    def test_the_status_line_is_one_line_whatever_it_is_given(self):
        self.enable()
        line = self.redraw(10_000, name="Haiku\n5.5\r\nand more")
        self.assertEqual(line.count("\n"), 1)
        self.assertTrue(line.startswith("Haiku 5.5 and more"))
        self.assertEqual(self.run_line(b"[" * 200_000), "Claude\n")
        self.assertEqual(self.run_line(b'{"session_id": NaN, "context_window": {"total_input_tokens": 1e999}}').count("\n"), 1)

    def test_a_compaction_after_the_model_was_changed(self):
        """The snapshot shows the model the session was switched to; no reply has been written since."""
        self.enable()
        self.turn(10_000)
        self.redraw(10_000, model=OPUS, name="Opus 5.5", effort="low")
        self.call("status_line_setup", action="disable")
        self.compact()
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": WINDOW, "used_percent": None})
        self.assertEqual((item["model"], item["effort"]), ({"id": OPUS, "name": "Opus 5.5"}, "low"))

    def test_two_compactions_with_a_reply_between_them(self):
        """The snapshot's 0 is the first compaction's; the reply since, by another model, is not in it."""
        self.enable()
        self.turn(120_000)
        self.compact()
        self.redraw(0)
        self.call("status_line_setup", action="disable")
        self.reply(40_000, model=OPUS)
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 40_000, "window_tokens": None, "used_percent": None})
        self.compact()
        item, _, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 0, "window_tokens": None, "used_percent": None})
        self.assertEqual(item["model"], {"id": OPUS, "name": "Opus 5.5"})
        self.assertEqual(item["source"], "transcript")

    def test_a_large_row_between_the_replies_of_a_session_that_stopped_redrawing(self):
        """The first look at the transcript's end holds the latest reply alone; the one before it is the old one."""
        self.enable()
        self.turn(10_000)
        self.backdate_snapshot(120)
        now = time.time()
        self.reply(30_000, at=now - 60)
        self.assertEqual(self.usage()[0]["context"]["used_tokens"], 30_000)
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "user", "message": {"content": "x" * 600_000}}) + "\n")
        self.reply(45_000, at=now - 2)
        self.assertEqual(self.usage()[0]["context"], {"used_tokens": 45_000, "window_tokens": WINDOW, "used_percent": None})

    def test_what_is_in_the_snapshot_folder_besides_snapshots(self):
        self.enable()
        self.turn(10_000)
        self.edit_snapshot(lambda snap: snap.update(effort=5, session_name=["a"], cwd=7, fast_mode="yes"))
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.snapshot.with_name("33333333-2222-4333-8444-555555555555.json"))
        (self.snapshot.parent / "44444444-2222-4333-8444-555555555555.json").mkdir()
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": WINDOW, "used_percent": 5})
        self.assertIsNone(item["effort"])
        self.assertEqual((item["name"], item["fast"]), ("app", False))
        self.assertIn("Haiku 5.5, context 10k of 200k (5%)", line)

    def test_an_account_where_cage_0_2_5_keeps_it(self):
        """From 0.2.5 Cage keeps its accounts under ~/.local/share/workbench, and a fresh install has nothing
        under the old name. A session there is found with no snapshot to point at it, and so are the limits
        Cage notes for its account."""
        account = self.home / ".local" / "share" / "workbench" / "claude-accounts" / ACCOUNT
        self.move_session(account)
        resets = int(time.time()) + 3600
        (account / "quota.json").write_text(json.dumps({
            "five_hour": {"used_percentage": 7, "resets_at": resets, "observed_at": resets - 3600},
            "seven_day": {"used_percentage": 14, "resets_at": resets + 86400, "observed_at": resets - 3600}}), encoding="utf-8")
        self.reply(30_000)
        self.assertFalse((self.home / ".local" / "share" / "cage").exists())
        item, sentence, _ = self.usage()
        self.assertEqual(item["context"]["used_tokens"], 30_000)
        accounts = self.call("session_usage")["structuredContent"]["accounts"]
        self.assertEqual([account["limits"]["five_hour"]["used_percent"] for account in accounts], [7])

    def moved_account(self, since=None):
        """Auto-compact on at 60% with the account under ~/.local/share/cage, then the move Cage 0.2.5 makes:
        the folder renamed to workbench, the old name left as a link to it, the server started again.

        since is what 0.2.6, run after the move, left behind: (share, window in the file, record of the file's
        keys at the new name), or None where 0.2.7 is the first to run. Returns the settings file."""
        share = self.home / ".local" / "share"
        config = self.move_session(share / "cage" / "claude-accounts" / ACCOUNT)
        self.enable()
        self.turn(10_000)
        self.call("auto_compact_setup", enabled=True, percent=60)
        self.assertEqual(json.loads((config / "settings.json").read_text(encoding="utf-8"))["autoCompactWindow"], 120_000)
        self.stop_server()
        (share / "cage").rename(share / "workbench")
        (share / "cage").symlink_to("workbench")
        config = share / "workbench" / "claude-accounts" / ACCOUNT / "config"
        self.transcript = config / "projects" / "-work-app" / (SESSION + ".jsonl")
        if since:
            percent, window, change = since
            settings = json.loads((config / "settings.json").read_text(encoding="utf-8"))
            settings["autoCompactWindow"] = settings["modelSettings"][HAIKU]["autoCompactWindow"] = window
            (config / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            state = json.loads(self.auto_state.read_text(encoding="utf-8"))
            state["percent"] = percent
            state["files"][str(config / "settings.json")] = {"top": dict(change), "models": {HAIKU: dict(change)}}
            self.auto_state.write_text(json.dumps(state), encoding="utf-8")
        self.start_server()
        return config / "settings.json"

    @property
    def auto_state(self):
        return self.home / ".local" / "state" / "session-meter" / "auto-compact.json"

    def settings_after_turning_off(self, settings):
        """Look once, check the records are kept under the new name alone, remove the link, turn the feature off."""
        self.usage()
        self.assertEqual(list(json.loads(self.auto_state.read_text(encoding="utf-8"))["files"]), [str(settings)])
        (self.home / ".local" / "share" / "cage").unlink()
        self.call("auto_compact_setup", enabled=False)
        return json.loads(settings.read_text(encoding="utf-8"))

    def test_auto_compact_across_the_move_of_the_account_folders(self):
        """What the plugin wrote before the move is still its own after it: a share chosen since is written
        over it, and turning the feature off puts back what the settings held before it was turned on."""
        settings = self.moved_account()
        self.usage()
        (self.home / ".local" / "share" / "cage").unlink()
        self.call("auto_compact_setup", enabled=True, percent=80)
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["autoCompactWindow"], 160_000)
        self.call("auto_compact_setup", enabled=False)
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {})

    def test_a_record_0_2_6_started_at_the_new_name(self):
        """0.2.6, run after the move, took the plugin's 120k for the user's and noted only since when it held."""
        settings = self.moved_account((60, 120_000, {"applied_at": int(time.time())}))
        self.assertEqual(self.settings_after_turning_off(settings), {})

    def test_a_share_chosen_with_0_2_6_after_the_move(self):
        """0.2.6 then wrote 160k and noted the plugin's own 120k as what the key held before."""
        settings = self.moved_account((80, 160_000, {"original": {"had": True, "value": 120_000}, "written": 160_000,
                                                     "applied_at": int(time.time())}))
        self.assertEqual(self.settings_after_turning_off(settings), {})

    def test_a_window_learned_after_0_2_6_wrote_its_own(self):
        """The window 0.2.6 wrote after the move is the plugin's too: when a larger context window is learned,
        the periodic pass brings it in line, and turning the feature off takes it away."""
        settings = self.moved_account((80, 160_000, {"original": {"had": True, "value": 120_000}, "written": 160_000,
                                                     "applied_at": int(time.time())}))
        self.redraw(10_000, change=lambda figures: figures["context_window"].update(context_window_size=1_000_000))
        self.usage()
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["autoCompactWindow"], 800_000)
        self.assertEqual(self.settings_after_turning_off(settings), {})

    def test_a_window_the_user_set_after_the_move(self):
        """A window typed with /autocompact after the move stays the user's, before and after turning the feature off."""
        settings = self.moved_account((60, 300_000, {"overridden_at": int(time.time())}))
        self.assertEqual(self.settings_after_turning_off(settings),
                         {"autoCompactWindow": 300_000, "modelSettings": {HAIKU: {"autoCompactWindow": 300_000}}})

    def test_a_count_below_zero(self):
        """A count below 0 is no reading, and no share is taken of it, on the terminal line or in the report."""
        self.enable()
        self.reply(10_000)
        line = self.redraw(-5_000)
        self.assertNotIn("ctx", line)
        item, sentence, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": 10_000, "window_tokens": None, "used_percent": None})
        self.assertIn("context 10k tokens", sentence)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_transcript_that_is_not_a_file(self):
        self.transcript.unlink()
        os.mkfifo(self.transcript)
        item, line, _ = self.usage()
        self.assertEqual(item["context"], {"used_tokens": None, "window_tokens": None, "used_percent": None})
        self.assertIn("context unknown", line)


if __name__ == "__main__":
    unittest.main()
