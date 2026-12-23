"""Recovery cases for the offline paper event stream."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from paper import FIRST, Journal, inputs
from vision import DAY, SCORE, DataError


class FailureTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "demo.sqlite3"
        self.spec, self.bars = inputs(root, None, "BTC", "sma20")
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.ledger = Journal(self.db, self.spec, self.bars)

    def test_calendar_rejects_missing_duplicate_and_shift_before_any_fill(self):
        i = FIRST + 2
        for bars in (self.bars[:i] + self.bars[i + 1:],
                     self.bars[:i] + [self.bars[i - 1]] + self.bars[i + 1:],
                     self.bars[:-1],
                     self.bars[:i] + [dict(self.bars[i], day_utc="2019-01-03T03:00:00Z")]
                     + self.bars[i + 1:]):
            with self.assertRaisesRegex(DataError, "PAPER_CALENDAR"):
                Journal(self.db, self.spec, bars)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM paper_event").fetchone()[0], 0)

    def test_same_day_is_a_noop_clock_rollback_never_rewinds(self):
        self.ledger.apply("replay", SCORE + DAY)
        before = self.ledger.status()
        self.ledger.apply("replay", SCORE + DAY)
        with self.assertRaisesRegex(DataError, "PAPER_REWIND"):
            self.ledger.apply("replay", SCORE)
        self.assertEqual(before, self.ledger.status())

    def test_peer_pause_stops_stale_worker_and_survives_reopen(self):
        with closing(sqlite3.connect(self.path)) as db:
            peer = Journal(db, self.spec, self.bars)
            self.ledger.apply("replay", SCORE)
            peer.apply("pause")
            peer.apply("pause")
            self.assertEqual(peer.seq, 2)
        with self.assertRaisesRegex(DataError, "PAPER_PAUSED"):
            self.ledger.apply("replay", SCORE + DAY)
        self.assertEqual(self.ledger.seq, 2)
        self.ledger.apply("resume")
        self.ledger.apply("resume")
        self.ledger.apply("replay", SCORE + DAY)
        self.assertEqual(self.ledger.seq, 4)
        self.assertFalse(self.ledger.paused)

    def test_interrupted_batch_rolls_back_even_after_insert(self):
        append = self.ledger.append

        def fail(event):
            append(event)
            if self.ledger.seq == 35:
                raise sqlite3.OperationalError("disk full")

        with patch.object(self.ledger, "append", fail), self.assertRaises(sqlite3.OperationalError):
            self.ledger.apply("replay", SCORE + 99 * DAY)
        self.assertEqual(len(self.ledger.rows), 32)
        new = Journal(self.db, self.spec, self.bars)
        self.assertEqual(new.status(), self.ledger.status())
        new.apply("replay", SCORE + 99 * DAY)
        self.assertEqual(new.seq, 100)
        self.assertEqual(len({r["day"] for r in new.rows}), 100)

    def test_concurrent_replay_only_one_event_per_day(self):
        ready = Barrier(2)

        def replay(_):
            with closing(sqlite3.connect(self.path)) as db:
                ledger = Journal(db, self.spec, self.bars)
                ready.wait(timeout=10)
                ledger.apply("replay", SCORE + 99 * DAY)
                return ledger.status()

        with ThreadPoolExecutor(2) as pool:
            one, two = pool.map(replay, [1, 2])
        self.assertEqual(one, two)
        self.assertEqual(one["days"], 100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM paper_event").fetchone()[0], 100)

    def test_altered_event_or_snapshot_and_truncated_tail(self):
        self.ledger.apply("replay", SCORE + DAY)
        bars = self.bars.copy()
        bars[FIRST] = dict(bars[FIRST], close="500")
        with self.assertRaisesRegex(DataError, "PAPER_REPLAY"):
            Journal(self.db, self.spec, bars)
        for sql in ("UPDATE paper_event SET payload='{}' WHERE seq=1",
                    "DELETE FROM paper_event WHERE seq=1",
                    "DELETE FROM paper_event WHERE seq=2"):
            self.db.execute(sql)
            with self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
                self.ledger.restore()
            self.db.rollback()
