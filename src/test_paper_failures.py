"""Recovery cases for the offline paper event stream."""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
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

    def test_trigger_installed_by_a_peer_cannot_fake_a_pause_or_resume(self):
        self.ledger.apply("replay", SCORE)
        with closing(sqlite3.connect(self.path)) as peer:
            for action, event in (("pause", "INSERT ON paper_event"), ("resume", "UPDATE ON paper_stream")):
                before = self.ledger.status()
                peer.execute(f"CREATE TRIGGER skip BEFORE {event} BEGIN SELECT RAISE(IGNORE); END")
                with self.assertRaisesRegex(DataError, "PAPER_SCHEMA"):
                    self.ledger.apply(action)
                self.assertEqual(self.ledger.status(), before)
                with self.assertRaisesRegex(DataError, "PAPER_SCHEMA"):
                    Journal(peer, self.spec, self.bars)
                peer.execute("DROP TRIGGER skip")
                self.assertEqual(Journal(peer, self.spec, self.bars).status(), before)
                self.ledger.apply(action)
                self.assertEqual(Journal(peer, self.spec, self.bars).paused, action == "pause")
        self.assertEqual(self.ledger.seq, 3)

    def test_only_triggers_on_the_journal_tables_block_writes(self):
        self.db.execute("CREATE TABLE notes (value TEXT)")
        self.db.execute("CREATE TRIGGER note BEFORE INSERT ON notes BEGIN SELECT RAISE(IGNORE); END")
        self.ledger.apply("replay", SCORE)
        self.db.execute("""CREATE TEMP TRIGGER damage AFTER INSERT ON main.paper_event
                           BEGIN DELETE FROM paper_event; END""")
        with self.assertRaisesRegex(DataError, "PAPER_SCHEMA"):
            self.ledger.apply("replay", SCORE + DAY)
        self.db.execute("DROP TRIGGER damage")
        self.assertEqual(self.ledger.seq, 1)
        self.ledger.apply("replay", SCORE + DAY)
        self.assertEqual(self.ledger.seq, 2)

    def test_unexpected_head_change_rolls_back_the_whole_batch(self):
        self.ledger.apply("replay", SCORE)
        before = self.ledger.status()
        append = self.ledger.append

        def disturb(event):
            append(event)
            self.db.execute("UPDATE paper_stream SET head='unexpected'")

        with patch.object(self.ledger, "append", disturb), self.assertRaisesRegex(DataError, "PAPER_WRITE"):
            self.ledger.apply("replay", SCORE + 7 * DAY)
        self.assertEqual(self.ledger.status(), before)
        self.assertEqual(Journal(self.db, self.spec, self.bars).status(), before)
        self.ledger.apply("replay", SCORE + 7 * DAY)
        self.assertEqual(self.ledger.seq, 8)

    def test_shadow_table_cannot_change_the_restored_balance(self):
        self.ledger.apply("replay", SCORE + DAY)
        before = self.ledger.status()
        self.db.execute("CREATE TEMP TABLE PAPER_EVENT (value TEXT)")
        with self.assertRaisesRegex(DataError, "PAPER_SCHEMA"):
            self.ledger.apply("pause")
        self.assertEqual(self.ledger.status(), before)
        self.db.execute("DROP TABLE temp.PAPER_EVENT")
        self.ledger.apply("pause")
        self.assertTrue(Journal(self.db, self.spec, self.bars).paused)

    def test_orphan_events_cannot_recreate_the_registration(self):
        self.ledger.apply("replay", SCORE)
        with self.db:
            self.db.execute("DELETE FROM paper_stream")
        with self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
            Journal(self.db, self.spec, self.bars)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM paper_stream").fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM paper_event").fetchone(), (1,))

    def test_external_change_with_same_head_blocks_resume_before_append(self):
        self.ledger.apply("replay", SCORE)
        self.ledger.apply("pause")
        head = self.ledger.head
        with closing(sqlite3.connect(self.path)) as peer:
            with peer:
                peer.execute("UPDATE paper_event SET payload=? WHERE seq=2",
                             ('{"pause":false,"pause":true}',))
            with self.assertRaisesRegex(DataError, "PAPER_REPLAY"):
                self.ledger.apply("resume")
            self.assertEqual(peer.execute("SELECT COUNT(*) FROM paper_event").fetchone(), (2,))
            self.assertEqual(peer.execute("SELECT head FROM paper_stream").fetchone(), (head,))
            with peer:
                peer.execute("UPDATE paper_event SET payload=? WHERE seq=2", ('{"pause":true}',))
            self.ledger.apply("resume")
            self.assertFalse(self.ledger.paused)
            self.assertEqual(self.ledger.seq, 3)

    def test_local_change_with_same_head_blocks_another_batch(self):
        self.ledger.apply("replay", SCORE + DAY)
        with self.db:
            self.db.execute("DELETE FROM paper_event WHERE seq=1")
        with self.assertRaisesRegex(DataError, "PAPER_CHAIN"):
            self.ledger.apply("replay", SCORE + 2 * DAY)
        self.assertEqual(self.db.execute("SELECT seq FROM paper_event").fetchall(), [(2,)])

    def test_commit_on_other_stream_does_not_duplicate_a_batch(self):
        self.ledger.apply("replay", SCORE + DAY)
        with closing(sqlite3.connect(self.path)) as peer:
            other = Journal(peer, *inputs(self.path.parent, None, "ETH", "hold"))
            other.apply("replay", SCORE)
        self.ledger.apply("replay", SCORE + 2 * DAY)
        self.assertEqual(self.ledger.seq, 3)
        self.assertEqual(Journal(self.db, self.spec, self.bars).rows, self.ledger.rows)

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

    @contextmanager
    def invalid_record(self, code):
        try:
            yield
            with self.assertRaisesRegex(DataError, code):
                self.ledger.restore()
        finally:
            self.db.rollback()
            self.ledger.restore()

    def test_strict_spec_on_empty_and_started_streams(self):
        for started in (False, True):
            if started:
                self.ledger.apply("replay", SCORE)
            params = json.dumps(self.spec)
            for raw in (json.dumps(dict(self.spec, schema=True)),
                        json.dumps(dict(self.spec, bps=10.0)),
                        json.dumps(dict(self.spec, initial=10000)),
                        params.replace("10000.0", "10000.0000000000000001"),
                        '{"bps":20,' + params[1:]):
                with self.subTest(started=started, raw=raw), self.invalid_record("PAPER_SPEC"):
                    self.db.execute("UPDATE paper_stream SET spec=?", (raw,))

    def test_replay_checks_types_even_with_matching_event_digest(self):
        row = self.ledger.next_row()
        for change in (dict(target=bool(row["target"])), dict(next_target=float(row["next_target"])),
                       dict(tradable=1), dict(cost=0)):
            with self.subTest(change=change), self.invalid_record("PAPER_REPLAY"):
                self.ledger.append(dict(row, **change))
                self.db.execute("UPDATE paper_stream SET head=?", (self.ledger.head,))

    def test_pause_resume_require_booleans(self):
        for action, number in (("pause", 1), ("resume", 0.0)):
            with self.subTest(action=action), self.invalid_record("PAPER_REPLAY"):
                self.ledger.append({"pause": number})
                self.db.execute("UPDATE paper_stream SET head=?", (self.ledger.head,))
            self.ledger.apply(action)

    def test_repeated_fields_rejected_but_order_and_spacing_do_not_matter(self):
        self.ledger.apply("replay", SCORE)
        self.ledger.apply("pause")
        expected = self.ledger.status()
        row = dict(reversed(list(self.ledger.rows[0].items())))
        raw = json.dumps(row, indent=4)
        self.db.execute("UPDATE paper_event SET payload=? WHERE seq=1", (raw,))
        self.ledger.restore()
        self.assertEqual(self.ledger.status(), expected)
        for seq, payload in ((1, '{"action":"SELL",' + raw[1:]),
                             (2, '{"pause":0,"pause":true}'),
                             (2, '{"pause":true,"pause":true}'),
                             (2, '{"pause":[true]}')):
            with self.subTest(seq=seq), self.invalid_record("PAPER_REPLAY"):
                self.db.execute("UPDATE paper_event SET payload=? WHERE seq=?", (payload, seq))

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
