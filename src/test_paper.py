import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import paper
from vision import DAY, SCORE, START, STOP, DataError


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spec, self.bars = paper.inputs(self.root, None, "BTC", "sma20")

    def connect(self, name="demo"):
        return self.enterContext(closing(sqlite3.connect(self.root / f"{name}.sqlite3")))

    def test_controlled_trade_and_lag(self):
        bar = dict(day_utc=str(SCORE), close="150", tradable="true")
        buy = paper.step(None, bar, 1, 0)
        sell = paper.step(buy, dict(bar, day_utc=str(SCORE + DAY), close="165"), 0, 1)
        self.assertEqual((buy["action"], sell["action"]), ("BUY", "SELL"))
        self.assertEqual(buy["signal_day"], "2018-12-31")
        self.assertAlmostEqual(float(buy["cost"]), 10000 - 10000 / 1.001)
        self.assertAlmostEqual(float(buy["quantity"]), 10000 / 1.001 / 150)
        self.assertEqual(float(sell["quantity"]), 0)
        self.assertAlmostEqual(float(sell["cash"]), 10000 * 1.1 * 0.999 / 1.001)

    def test_restore_and_check_saved_contract(self):
        db = self.connect()
        ledger = paper.Journal(db, self.spec, self.bars)
        ledger.apply("replay", SCORE + 80 * DAY)
        self.assertEqual(ledger.status()["days"], 81)
        self.assertGreater(ledger.status()["fills"], 1)
        self.assertEqual(json.loads(db.execute("SELECT spec FROM paper_stream").fetchone()[0]),
                         self.spec)
        db.close()
        other = paper.Journal(self.connect(), self.spec, self.bars)
        self.assertEqual(other.status(), ledger.status())
        self.assertEqual(other.rows, ledger.rows)
        self.assertEqual(other.spec["mode"], "DEMO")
        self.assertEqual(other.spec["playback"], "accelerated")

    def test_independent_streams(self):
        db = self.connect()
        for symbol in ("BTC", "ETH"):
            for rule in ("cash", "hold"):
                spec, bars = paper.inputs(self.root, None, symbol, rule)
                ledger = paper.Journal(db, spec, bars)
                self.assertEqual(ledger.rows, [])
                ledger.apply("replay", SCORE + DAY)
                self.assertEqual(ledger.status()["fills"], int(rule == "hold"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_stream").fetchone()[0], 4)

    def test_pinned_development_only(self):
        with patch("paper.read_dataset", return_value={"ETH/USDT": self.bars}) as read:
            with self.assertRaisesRegex(DataError, "INVALID_ID"):
                paper.inputs(self.root, "../validation", "ETH", "hold")
            spec, bars = paper.inputs(self.root, "a" * 64, "ETH", "hold")
        read.assert_called_once_with(self.root, "a" * 64)
        self.assertEqual(spec["dataset"], "a" * 64)
        self.assertEqual(bars[0]["day_utc"], str(START))
        with self.assertRaisesRegex(DataError, "PAPER_DATE"):
            paper.Journal(self.connect(), spec, bars).apply("replay", STOP)

    def test_terminal_mark_and_zero_volume(self):
        spec = dict(self.spec, rule="hold")
        self.bars[paper.FIRST]["tradable"] = "false"
        ledger = paper.Journal(self.connect(), spec, self.bars)
        ledger.apply("replay")
        self.assertEqual(ledger.rows[0]["action"], "BLOCKED")
        self.assertEqual(ledger.rows[1]["action"], "BUY")
        self.assertEqual(ledger.rows[1]["signal_day"], str(SCORE))
        self.assertEqual(ledger.rows[-1]["action"], "MARK")
        self.assertEqual(ledger.status()["fills"], 1)
        self.assertEqual(ledger.status()["days"], 731)
