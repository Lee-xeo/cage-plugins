"""Which of a session's two readings Session Meter reports, over many orders of events.

A session's context use is on record in two places: the snapshot its status
line last wrote, and the replies and compactions in its transcript. Here a
small model of a session, which knows the true order of everything that
happens to it, is taken through sequences of events, and after each event what
the server reports is compared with what the model says it should.

The sequences are a list of named ones, each a case worth stating with the
answer written out, and a few thousand generated ones, at intervals from
milliseconds to more than the allowance a session is given to redraw its line.
Two things are checked of the generated ones besides the model's answer, and
neither depends on the model: turning the line on or off never brings an
earlier reading back, and nor does time going by.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
import unittest


PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

import collector  # noqa: E402
import server  # noqa: E402

SESSION = "7c1d2f0a-93b5-4e68-8a41-5d0e6b9c3f12"
MODEL = "claude-haiku-5-5"
WINDOW = 200_000
FIRST, STEP = 10_000, 7_000  # the context of a session's first reply, and what each further reply adds
LAG = server.SNAPSHOT_LAG * 1000
MINUTES = 60_000
EVENTS = ("reply", "begin", "finish", "compact", "zero", "redraw", "on", "off")
GAPS = (3, 40, 300, 700, 1_100, 4_000, LAG + 2_000)  # milliseconds
RUNS = 1_500  # generated sequences per way of keeping time
# Where a generated sequence starts from. Most start with a snapshot taken, since that is where the two can differ.
OPENINGS = (
    [],
    [("on", 700)],
    [("on", 700), ("reply", 4_000), ("redraw", 300)],
    [("reply", 700), ("on", 4_000), ("redraw", 300)],
    [("on", 700), ("begin", 4_000), ("redraw", 300), ("finish", 4_000)],
    [("on", 700), ("reply", 4_000), ("redraw", 300), ("off", 4_000)],
    [("reply", 700), ("on", 4_000), ("zero", 700), ("redraw", 300)],
    [("on", 700), ("reply", 4_000), ("redraw", 300), ("begin", 4_000), ("redraw", 300)],
)

# (what the case is, [(event, milliseconds since the one before)], what is reported at the end)
ORDERS = [
    ("reopened and not spoken to since, then the line is turned off",
     [("reply", 0), ("on", 5 * MINUTES), ("zero", 1_000), ("redraw", 300), ("off", 2_000)], ("status_line", 0)),
    ("the same within one second",
     [("reply", 0), ("on", 100), ("zero", 100), ("redraw", 100), ("off", 100)], ("status_line", 0)),
    ("the line is turned off, then one more reply",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("off", 2_000), ("reply", 5_000)], ("transcript", FIRST + STEP)),
    ("the same within one second",
     [("on", 0), ("reply", 100), ("redraw", 100), ("off", 100), ("reply", 100)], ("transcript", FIRST + STEP)),
    ("reopened, the line turned off, then a reply",
     [("reply", 0), ("on", 5 * MINUTES), ("zero", 1_000), ("redraw", 300), ("off", 2_000), ("reply", 5_000)],
     ("transcript", FIRST + STEP)),
    ("compacted with the line on, then the line is turned off",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("compact", 55 * MINUTES), ("redraw", 300), ("off", 1_000)],
     ("status_line", 0)),
    ("compacted after the line was turned off",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("off", 2_000), ("compact", 55 * MINUTES)], ("transcript", 0)),
    ("a reply while the line was off, and the line turned on again right after it",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("off", 1_000), ("reply", 1_000), ("on", 3)],
     ("transcript", FIRST + STEP)),
    ("the same, once the session has redrawn the line",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("off", 1_000), ("reply", 1_000), ("on", 3), ("redraw", 4_000)],
     ("status_line", FIRST + STEP)),
    ("a reply whose redraw is still to come",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("reply", 5_000)], ("status_line", FIRST)),
    ("the same ten seconds later: the redraw is still allowed for",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("reply", 5_000), ("wait", 10_000)], ("status_line", FIRST)),
    ("the same twenty seconds later: the session is not redrawing",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("reply", 5_000), ("wait", 20_000)], ("transcript", FIRST + STEP)),
    ("a reply just written with the line off: no allowance",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("off", 5_000), ("reply", 5_000)], ("transcript", FIRST + STEP)),
    ("a reply the status line knew of before its row was written",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("begin", 5_000), ("redraw", 300), ("finish", 9_000)],
     ("status_line", FIRST + STEP)),
    ("a short reply after a long one, whose rows were written after the status line showed it",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("begin", 5_000), ("redraw", 300), ("finish", 9_000), ("reply", 20_000)],
     ("status_line", FIRST + STEP)),
    ("a line that is on, in a session that has stopped redrawing it",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("reply", 5_000), ("reply", 6_000), ("reply", 6_000), ("reply", 6_000)],
     ("transcript", FIRST + 4 * STEP)),
    ("the same, through a reply, a compaction and another reply",
     [("on", 0), ("redraw", 300), ("reply", 1_000), ("compact", 20_000), ("reply", 20_000)], ("transcript", FIRST + STEP)),
    ("compacted twice with a reply in between, the second time with the line off: the snapshot's 0 is the first one's",
     [("on", 0), ("reply", 1_000), ("compact", 60_000), ("redraw", 300), ("off", 1_000), ("reply", 60_000), ("compact", 60_000)],
     ("transcript", 0)),
    ("a long reply that began before the line was turned off and ended after",
     [("on", 0), ("reply", 1_000), ("redraw", 300), ("begin", 5_000), ("off", 100), ("finish", 30_000)],
     ("transcript", FIRST + STEP)),
]


class Session:
    """One session, with time in whole milliseconds so that the order of any two events is exact.

    placed: its snapshots note how long the transcript was, as they do from 0.2.5.
    timed: its transcript rows carry a time, as Claude Code's do: that of the moment the status
    line had the reply's figure, which for a reply that takes a while is before its row is written.
    """

    def __init__(self, folder, placed=True, timed=True, start=0):
        self.folder, self.placed, self.timed = Path(folder), placed, timed
        self.transcript = self.folder / "projects" / "-work" / (SESSION + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.touch()
        self.now = 1_800_000_000_000 + start
        self.figure = 0         # what the session's status line reports at the moment
        self.unwritten = None   # a reply that has begun and whose row is still to come: (tokens, when it began)
        self.rows = []          # (time written, tokens, time on the row) of every reading in the transcript
        self.snap = None        # the snapshot, and (time taken, tokens) of it for the model
        self.taken = None
        self.line_since = None  # when the line was turned on; None while it is off
        self.next = FIRST

    # --- what happens to the session ---

    def write(self, row, tokens, timed_at):
        if self.timed:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(timed_at // 1000)) + ".%03dZ" % (timed_at % 1000)
            row = {**row, "timestamp": stamp}
        with open(self.transcript, "a", encoding="utf-8") as file:
            file.write(json.dumps({"sessionId": SESSION, "isSidechain": False, **row}) + "\n")
        os.utime(self.transcript, ns=(self.now * 1_000_000, self.now * 1_000_000))
        self.rows.append((self.now, tokens, timed_at))

    def write_reply(self, tokens, timed_at):
        self.write({"type": "assistant", "effort": "high",
                    "message": {"role": "assistant", "model": MODEL, "content": [{"type": "text", "text": "Done."}],
                                "usage": {"input_tokens": 12, "cache_read_input_tokens": tokens - 12, "output_tokens": 40}}},
                   tokens, timed_at)

    def happen(self, event):
        if event == "begin":      # a reply starts: the status line has its figure before the row is written
            self.figure, self.unwritten = self.next, (self.next, self.now)
            self.next += STEP
        elif event == "finish" and self.unwritten:
            self.write_reply(*self.unwritten)
            self.unwritten = None
        elif event == "reply":    # a reply so short that its row is there before any redraw
            if self.unwritten:
                self.write_reply(*self.unwritten)
                self.now += 1
            self.figure, self.unwritten = self.next, None
            self.next += STEP
            self.write_reply(self.figure, self.now)
        elif event == "compact" and not self.unwritten:
            self.write({"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}, 0, self.now)
            self.figure = 0
        elif event == "zero" and not self.unwritten:  # reopened: the status line reports 0, the transcript gains nothing
            self.figure = 0
        elif event == "redraw" and self.line_since is not None:
            figures = {"session_id": SESSION, "transcript_path": str(self.transcript), "model": {"id": MODEL},
                       "context_window": {"total_input_tokens": self.figure, "context_window_size": WINDOW,
                                          "used_percentage": self.figure * 100 / WINDOW}}
            self.snap = collector.snapshot(figures, self.now // 1000)
            self.snap["file_time"] = self.now / 1000
            if not self.placed:
                del self.snap["transcript_size"], self.snap["transcript_tail"]
            self.taken = (self.now, self.figure)
        elif event == "on" and self.line_since is None:
            self.line_since = self.now
        elif event == "off":
            self.line_since = None

    # --- what should be reported, and what is ---

    def expected(self, now):
        if not self.rows:
            return ("status_line", self.taken[1]) if self.taken else None
        latest = self.rows[-1][1]
        if not self.taken:
            return "transcript", latest
        taken, shown = self.taken
        if self.placed:   # the order in which things were written, whatever times they carry
            later = [row for row in self.rows if row[0] > taken]
        elif self.timed:  # a snapshot from before 0.2.5: by the times, and from the snapshot's second on a row is the later
            later = [row for row in self.rows if row[2] // 1000 >= taken // 1000]
        else:             # and with no times on the rows, by when the transcript was last written
            later = self.rows if self.rows[-1][0] // 1000 >= taken // 1000 else []
        lacking = [row for row in later if row[1] != shown]  # what was written since, and is not what the snapshot shows
        if not lacking:
            return "status_line", shown
        redrawing = self.line_since is not None and taken > self.line_since and self.timed
        if redrawing and all(now * 1000 - row[2] <= LAG for row in lacking):
            return "status_line", shown
        return "transcript", latest

    def reported(self, now):
        line_since = None if self.line_since is None else self.line_since / 1000
        item = server.describe_session(SESSION, str(self.folder), {"cwd": "/work", "status": "idle"}, self.snap, line_since, now)
        context = item["context"]
        return (None if context["used_tokens"] is None else (item["source"], context["used_tokens"])), context


class ReadingOrderTests(unittest.TestCase):
    def check(self, session, now, expected, where):
        reported, context = session.reported(now)
        self.assertEqual(reported, expected, where)
        if expected and expected[0] == "status_line":
            self.assertEqual(context["used_percent"], expected[1] * 100 / WINDOW, where)
        elif expected:
            self.assertIsNone(context["used_percent"], where)
        if expected and session.snap:
            self.assertEqual(context["window_tokens"], WINDOW, where)

    def test_the_named_orders(self):
        for name, steps, outcome in ORDERS:
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                session = Session(folder, start=100)
                for event, gap in steps:
                    session.now += gap
                    session.happen(event)
                self.assertEqual(session.expected(session.now // 1000), outcome, "the model disagrees with the list")
                self.check(session, session.now // 1000, outcome, name)

    def run_sequences(self, placed, timed, seed):
        chooser = random.Random(seed)
        for run in range(RUNS):
            steps = chooser.choice(OPENINGS) + [(chooser.choice(EVENTS), chooser.choice(GAPS))
                                                for _ in range(chooser.randrange(2, 11))]
            with tempfile.TemporaryDirectory() as folder:
                session = Session(folder, placed, timed, start=chooser.randrange(1000))
                for count, (event, gap) in enumerate(steps, 1):
                    where = "seed %r, run %d, after %r" % (seed, run, steps[:count])
                    session.now += gap
                    before = session.reported(session.now // 1000)[0]
                    session.happen(event)
                    # The server keeps whole seconds; ask at once, and again when the allowance has run out.
                    at_once, later = session.now // 1000, session.now // 1000 + server.SNAPSHOT_LAG + 2
                    for now in (at_once, later):
                        self.check(session, now, session.expected(now), where)
                    if event in ("on", "off"):  # which writes nothing, so the later reading is still the later one
                        self.assertFalse(self.went_back(before, session.reported(at_once)[0]), where)
                    self.assertFalse(self.went_back(session.reported(at_once)[0], session.reported(later)[0]), where)

    @staticmethod
    def went_back(before, after):
        """Whether the report left the transcript's latest reading for a snapshot that says something else.

        With nothing new written in between, the transcript was reported
        because its reading was the later one, and it still is.
        """
        return bool(before and after and before[0] == "transcript" and after[0] == "status_line" and after[1] != before[1])

    def test_snapshots_that_note_the_length_of_the_transcript(self):
        self.run_sequences(placed=True, timed=True, seed="placed")

    def test_snapshots_from_before_0_2_5(self):
        self.run_sequences(placed=False, timed=True, seed="whole seconds")

    def test_rows_that_carry_no_time(self):
        self.run_sequences(placed=True, timed=False, seed="untimed")
        self.run_sequences(placed=False, timed=False, seed="untimed, whole seconds")


class WrittenAfterTests(unittest.TestCase):
    """A row of the transcript against a snapshot taken in second 100, when the transcript held 400 of its 900 bytes."""

    def later(self, at, end, seen=400, size=900, written_at=200.0):
        snap = {"captured_at": 100}
        if seen is not None:
            snap["transcript_size"] = seen
        return server.written_after({"at": at, "end": end}, snap, {"size": size, "written_at": written_at, "measured": {}})

    def test_the_place_decides_whatever_the_times_say(self):
        for at in (None, 3.0, 99.999, 100.0, 100.999, 101.0, 5_000.0):
            self.assertTrue(self.later(at, end=401), at)
            self.assertTrue(self.later(at, end=900), at)
            self.assertFalse(self.later(at, end=400), "the row ends where the transcript did then")
            self.assertFalse(self.later(at, end=120), at)

    def test_without_a_place_the_times_decide(self):
        for seen in (None, -1, "400", True, 901):  # no note, or none that can be one: the transcript is shorter than that
            self.assertTrue(self.later(101.0, end=300, seen=seen), seen)
            self.assertTrue(self.later(100.0, end=300, seen=seen), "within the snapshot's second")
            self.assertFalse(self.later(99.999, end=800, seen=seen), seen)

    def test_without_a_place_or_a_time_the_transcripts_own(self):
        self.assertTrue(self.later(None, end=800, seen=None, written_at=100.0))
        self.assertFalse(self.later(None, end=800, seen=None, written_at=99.9))

    def test_an_allowance_needs_the_lack_to_be_known_recent(self):
        """The line is on and the session has drawn it; the one reading the snapshot lacks is two seconds old."""
        snap = {"captured_at": 100, "transcript_size": 400, "file_time": 150.0}
        reading = {"tokens": 45_000, "at": 198.0, "end": 900, "model": MODEL, "effort": None}
        info = {"readings": [reading], "whole": True, "size": 900, "written_at": 198.0, "measured": {}}
        self.assertFalse(server.outdated(snap, 10_000, info, 120.0, 200))
        self.assertTrue(server.outdated(snap, 10_000, {**info, "whole": False}, 120.0, 200),
                        "the scan did not reach back to the snapshot: an older reading may be lacking too")
        self.assertTrue(server.outdated(snap, 10_000, {**info, "readings": [{**reading, "at": None}]}, 120.0, 200),
                        "the row does not say how old it is")
        self.assertTrue(server.outdated(snap, 10_000, info, None, 200), "the line is off")
        self.assertTrue(server.outdated(snap, 10_000, info, 150.0, 200), "the snapshot is no newer than the settings")
        self.assertFalse(server.outdated(snap, 45_000, info, None, 200), "the snapshot has that count")
        self.assertFalse(server.outdated({**snap, "transcript_size": 900}, 10_000, info, None, 200), "written before the snapshot")

    def test_a_number_a_file_cannot_have_meant(self):
        for value in (float("nan"), float("inf"), float("-inf"), 10 ** 400, True, "12", None):
            self.assertIsNone(collector.number(value), repr(value)[:20])
        for value in (0, 12, 0.5, -3, 1_800_000_000_000):
            self.assertEqual(collector.number(value), value)

    def test_a_count_is_not_below_zero(self):
        for value in (-1, -0.5, float("nan"), None, "3", True):
            self.assertIsNone(collector.count(value), repr(value))
        for value in (0, 0.5, 12, 1_000_000):
            self.assertEqual(collector.count(value), value)

    def test_how_long_a_transcript_is(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            self.assertEqual(collector.transcript_mark(str(path)), (0, 0), "not written yet")
            path.write_bytes(b"x" * 37)
            size, tail = collector.transcript_mark(str(path))
            self.assertEqual(size, 37)
            path.write_bytes(b"y" * 37)
            self.assertNotEqual(collector.transcript_mark(str(path)), (size, tail), "the same length of something else")
            path.write_bytes(b"y" * 1_000 + b"x" * 37)
            self.assertEqual(collector.transcript_mark(str(path)), (1_037, collector.transcript_mark(str(path))[1]))
            self.assertEqual(collector.transcript_mark(folder), (None, None), "a folder")
            if hasattr(os, "mkfifo"):
                os.mkfifo(Path(folder) / "pipe")
                found = []
                worker = threading.Thread(target=lambda: found.append(collector.transcript_mark(str(Path(folder) / "pipe"))), daemon=True)
                worker.start()
                worker.join(5)
                self.assertEqual(found, [(None, None)], "a pipe, which to open would be to wait for ever")
        for value in (None, "", 12, "a\0b"):
            self.assertEqual(collector.transcript_mark(value), (None, None), repr(value))

    def test_a_transcript_that_is_not_the_one_the_snapshot_measured(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(b"a" * 400)
            size, tail = collector.transcript_mark(str(path))
            snap = {"captured_at": 100, "transcript_size": size, "transcript_tail": tail}
            path.write_bytes(b"a" * 400 + b"b" * 500)
            info = {"path": str(path), "size": 900, "written_at": 50.0, "measured": {}}
            self.assertEqual(server.measured(snap, info), 400)
            self.assertTrue(server.written_after({"at": 3.0, "end": 900}, snap, info), "it has only grown: by place")
            path.write_bytes(b"c" * 900)
            info = {"path": str(path), "size": 900, "written_at": 50.0, "measured": {}}
            self.assertIsNone(server.measured(snap, info))
            self.assertFalse(server.written_after({"at": 3.0, "end": 900}, snap, info), "replaced: by the times, and this one is earlier")
            self.assertTrue(server.written_after({"at": 100.2, "end": 300}, snap, info))
            self.assertIsNone(server.measured(snap, {**info, "size": 399, "measured": {}}), "shorter than it was")
            self.assertEqual(server.measured({"transcript_size": 400}, {**info, "measured": {}}), 400, "no check value: the length alone")


class TailTests(unittest.TestCase):
    """What scan_tail and transcript_info take from the end of a transcript."""

    @staticmethod
    def reply(tokens, second, **more):
        return {"type": "assistant", "timestamp": "2026-12-01T00:00:%02d.000Z" % second,
                "message": {"model": MODEL, "usage": {"input_tokens": tokens}}, **more}

    @staticmethod
    def boundary(second, **more):
        return {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-01T00:00:%02d.000Z" % second, **more}

    def scan(self, rows, span=1 << 20):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
            return server.scan_tail(str(path), path.stat().st_size, span)[0]

    def test_what_counts_as_a_reading(self):
        rows = [
            self.reply(1_000, 1),
            self.reply(9_000, 2, isSidechain=True),            # a subagent's reply
            self.boundary(3, isSidechain=True),                # and its compaction
            {**self.boundary(4), "type": "user"},              # the subtype on a row that is not the system's
            {**self.reply(8_000, 5), "message": {"model": "<synthetic>", "usage": {"input_tokens": 8_000}}},
            self.reply(7_000, 5, isUnmetered=True),            # one Claude Code leaves out of its own figure
            {"type": "user", "timestamp": "2026-12-01T00:00:06.000Z",
             "message": {"content": 'it said "assistant" and "usage" and "compact_boundary"'}},
            self.reply(2_000, 7),
            self.boundary(8),
        ]
        self.assertEqual([(reading["tokens"], reading["model"]) for reading in self.scan(rows)],
                         [(0, None), (2_000, MODEL), (1_000, MODEL)])

    def test_a_tail_that_starts_in_the_middle_of_a_row(self):
        rows = [self.reply(1_000, 1), self.reply(2_000, 2), self.reply(3_000, 40)]
        lines = [json.dumps(row).encode() for row in rows]
        span = len(lines[2]) + 1 + len(lines[1]) + 1 + 10  # the last two rows, and ten bytes of the first
        readings = self.scan(rows, span)
        self.assertEqual([(reading["tokens"], reading["end"]) for reading in readings],
                         [(3_000, len(lines[0]) + 1 + len(lines[1]) + 1 + len(lines[2])), (2_000, len(lines[0]) + 1 + len(lines[1]))])

        # Even where the part of the first row that is in view reads as a row by itself.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(b"not a row " + lines[0] + b"\n" + lines[1] + b"\n")
            readings, whole = server.scan_tail(str(path), path.stat().st_size, len(lines[0]) + 1 + len(lines[1]) + 1)
        self.assertEqual([reading["tokens"] for reading in readings], [2_000])
        self.assertFalse(whole, "the scan ran out of tail before it had gone back far enough")

    def test_a_row_timed_ahead_of_the_file_it_is_in(self):
        """No row is newer than its file, so one timed an hour ahead does not stay recent for an hour."""
        snap = {"captured_at": 100, "transcript_size": 0, "file_time": 150.0}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(json.dumps({**self.reply(30_000, 0), "timestamp": "1970-01-01T01:03:20.000Z"}).encode() + b"\n")
            os.utime(path, (200, 200))
            info = server.transcript_info(str(path))
        self.assertEqual(info["readings"][0]["at"], 200)
        self.assertFalse(server.outdated(snap, 10_000, info, 120.0, 200 + server.SNAPSHOT_LAG))
        self.assertTrue(server.outdated(snap, 10_000, info, 120.0, 201 + server.SNAPSHOT_LAG))

    def test_how_far_back_is_counted_from_no_later_than_the_file(self):
        """The scan stops at two counts more than SNAPSHOT_LAG seconds older than the newest reading. Those
        are to be that old whenever outdated asks, so the newest is taken as no later than the file that
        holds it, also where its row is timed ahead of the file or carries no time at all."""
        written = datetime(2026, 12, 1, 0, 0, 25, tzinfo=timezone.utc).timestamp()
        older = [self.reply(1_000, 1), self.reply(2_000, 15), self.reply(3_000, 20)]
        ahead = {**self.reply(4_000, 0), "timestamp": "2026-12-01T01:00:00.000Z"}
        untimed = {key: value for key, value in self.reply(4_000, 0).items() if key != "timestamp"}
        for newest, at in ((ahead, written), (untimed, None)):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "transcript.jsonl"
                path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in older + [newest]))
                os.utime(path, (written, written))
                readings, whole = server.scan_tail(str(path), path.stat().st_size, 1 << 20)
                info = server.transcript_info(str(path))
            # Only the first reply is more than SNAPSHOT_LAG seconds before the file was written.
            self.assertEqual([reading["tokens"] for reading in readings], [4_000, 3_000, 2_000, 1_000], at)
            self.assertEqual(readings[0]["at"], at)
            self.assertTrue(whole)
            self.assertEqual(info["readings"], readings)

    def test_the_context_a_reply_was_given(self):
        counts = {"input_tokens": 10, "cache_read_input_tokens": 80_000, "cache_creation_input_tokens": 9_990, "output_tokens": 5}
        request = {"type": "message", "input_tokens": 2_000, "cache_read_input_tokens": 30_000,
                   "cache_creation_input_tokens": 0, "output_tokens": 7}
        for requests, tokens in (
            (None, 90_000), ([], 90_000), ("no list", 90_000),
            ([request], 32_000),
            ([request, {**request, "input_tokens": 1_000}], 31_000),                      # the last one
            ([request, {"type": "advisor_message"}, {"type": "compaction"}], 32_000),      # of those made for the reply itself
            ([{**request, "type": "fallback_message"}], 32_000),
            ([request, {**request, "type": "something else"}], 90_000),
            ([request, {**request, "output_tokens": None}], 90_000),                      # not a full set of counts
            ([request, {**request, "input_tokens": 0, "cache_read_input_tokens": 0}], 90_000),
            ([request, "not a request"], 90_000),
        ):
            usage = dict(counts) if requests is None else {**counts, "iterations": requests}
            self.assertEqual(server.context_tokens(usage), tokens, requests)
        self.assertEqual(server.context_tokens({"iterations": [request]}), 0)
        self.assertEqual(server.context_tokens({"input_tokens": "12", "cache_read_input_tokens": float("nan")}), 0)

    def test_the_time_a_row_carries(self):
        self.assertEqual(server.row_time({"timestamp": "1970-01-01T00:01:40.250Z"}), 100.25)
        self.assertEqual(server.row_time({"timestamp": "1970-01-01T00:01:40+00:00"}), 100.0)
        for row in ({}, {"timestamp": 12}, {"timestamp": None}, {"timestamp": "yesterday"}, {"timestamp": "0001-01-01T00:00:00"}):
            self.assertIsNone(server.row_time(row), row)

        class Refusing:  # what a system that cannot place a date says
            @staticmethod
            def fromisoformat(text):
                raise OverflowError("mktime argument out of range")

        original, server.datetime = server.datetime, Refusing
        try:
            self.assertIsNone(server.row_time({"timestamp": "1970-01-01T00:01:40"}))
        finally:
            server.datetime = original

    def test_the_latest_reply_lies_further_back_than_the_first_look(self):
        filler = {"type": "user", "message": {"content": "x" * 4_096}}
        rows = [self.reply(1_000, 1)] + [filler] * (server.TAIL_BYTES[0] // 4_096 + 8) + [self.boundary(50)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
            self.assertGreater(path.stat().st_size, server.TAIL_BYTES[0])
            info = server.transcript_info(str(path))
        self.assertEqual((info["tokens"], info["model"]), (0, MODEL))

    def test_where_a_row_ends(self):
        rows = [{"type": "assistant", "timestamp": "2026-12-01T00:00:0%d.000Z" % second,
                 "message": {"model": MODEL, "usage": {"input_tokens": 1_000 * second}}} for second in (1, 2)]
        lines = [json.dumps(row).encode() for row in rows]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_bytes(b"\n".join(lines) + b"\n")
            readings, whole = server.scan_tail(str(path), path.stat().st_size, 1 << 20)
        self.assertEqual([(reading["tokens"], reading["end"]) for reading in readings],
                         [(2_000, len(lines[0]) + 1 + len(lines[1])), (1_000, len(lines[0]))])
        self.assertTrue(whole, "it reached the start of the transcript")


class RecordNameTests(unittest.TestCase):
    """The auto-compact records of settings files, under the name each file goes by now: Cage 0.2.5 moved
    the account folders and left the old name as a link."""

    def test_records_under_former_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "new").mkdir()
            (root / "old").symlink_to("new")
            (root / "older").symlink_to("old")
            name = str(root / "new" / "settings.json")
            files = {  # in the order they were made
                str(root / "older" / "settings.json"): {"top": {"original": {"had": False}, "written": 100_000, "applied_at": 1}},
                # written after a first move, by a version that knew nothing of the record before it
                str(root / "old" / "settings.json"): {"top": {"original": {"had": True, "value": 100_000}, "written": 120_000,
                                                              "applied_at": 2}, "models": "not a part"},
                name: {"top": {"applied_at": 3}, "models": {MODEL: {"overridden_at": 3}}},  # a first look at the new name
                "relative/settings.json": {"top": {}},
                "/a\0b/settings.json": {"top": {}},
                str(root / "elsewhere" / "settings.json"): "not a record",
            }
            placed, renamed = server.records_in_place(files)
            self.assertTrue(renamed)
            self.assertEqual(list(placed), [name, "relative/settings.json", "/a\0b/settings.json"])
            self.assertEqual(placed[name], {"top": {"original": {"had": False}, "written": 120_000, "applied_at": 2},
                                            "models": {MODEL: {"overridden_at": 3}}})
            self.assertEqual(server.records_in_place(placed), (placed, False), "renamed once, then left as they are")


if __name__ == "__main__":
    unittest.main()
