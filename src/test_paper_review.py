import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from paper import FIRST, Journal, inputs
from paper_review import html_view, review, save_review
from vision import DAY, SCORE, DataError, sha


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spec, self.bars = inputs(self.root, None, "ETH", "sma20")

    def journal(self, name):
        db = self.enterContext(closing(sqlite3.connect(self.root / name)))
        return Journal(db, self.spec, self.bars)

    def test_continuous_and_reopened_midway_identical(self):
        control = self.journal("control")
        control.apply("replay")
        part = self.journal("partial")
        part.apply("replay", SCORE + 364 * DAY)
        prefix = review(part)
        self.assertEqual(prefix["status"], "MATCH")
        self.assertFalse(prefix["complete"])
        self.assertEqual((prefix["last_day"], prefix["days"], prefix["planned_days"]),
                         ("2019-12-31", 365, 731))
        part.db.close()
        resumed = self.journal("partial")
        resumed.apply("replay")
        self.assertEqual(control.status(), resumed.status())
        self.assertEqual(control.rows, resumed.rows)
        summary = save_review(self.root, resumed)
        self.assertEqual(summary, save_review(self.root, control))
        raw = (self.root / "reports" / summary["digest"] / "review.json").read_bytes()
        self.assertEqual(sha(raw), summary["digest"])
        rows = json.loads(raw)["rows"]
        self.assertEqual(rows[:365], prefix["rows"])
        self.assertEqual(summary["days"], 731)
        self.assertTrue(summary["complete"])
        self.assertEqual(summary["last_day"], summary["spec"]["last"])
        self.assertEqual(summary["differences"], 0)
        self.assertTrue(all(r["lag_days"] == 1 for r in rows))
        self.assertEqual(summary["spec"]["playback"], "accelerated")

    def test_first_discrepancy_and_timing(self):
        journal = self.journal("sample")
        with self.assertRaisesRegex(DataError, "PAPER_EMPTY"):
            review(journal)
        journal.apply("replay", SCORE + DAY)
        journal.rows[0]["cost"] = "500"
        journal.rows[1].update(equity="500", signal_day=str(SCORE - DAY))
        report = review(journal)
        self.assertEqual(report["status"], "DIVERGED")
        self.assertFalse(report["complete"])
        self.assertEqual(report["last_day"], "2019-01-02")
        self.assertEqual(report["first_error"], str(SCORE))
        self.assertEqual(report["differences"], 2)
        self.assertEqual(report["rows"][0]["mismatches"], ["cost"])
        self.assertEqual(report["rows"][1]["mismatches"], ["calendar", "equity"])
        self.assertEqual(report["rows"][1]["lag_days"], 2)

    def test_zero_volume_is_visible_in_both_engines(self):
        self.spec["rule"] = "hold"
        self.bars[FIRST]["tradable"] = "false"
        ledger = self.journal("blocked")
        ledger.apply("replay", SCORE + DAY)
        report = review(ledger)
        self.assertEqual(report["blocked"], 1)
        self.assertEqual(report["fills"], 1)
        self.assertEqual(report["status"], "MATCH")
        self.assertEqual(report["rows"][0]["expected_action"], "BLOCKED")

    def test_strict_decimal_signal_and_independent_check_of_next_day(self):
        for i, level in enumerate(("0.30", "1000000.000000000000")):
            for bar in self.bars:
                bar["close"] = level
            self.bars[FIRST + 1]["close"] = ("0.300000000001" if i == 0
                                             else "1000000.000000000001")
            journal = self.journal(f"decimal-{i}")
            journal.apply("replay", SCORE + 3 * DAY)
            self.assertEqual([x["action"] for x in journal.rows],
                             ["NONE", "NONE", "BUY", "SELL"])
            self.assertEqual(review(journal)["status"], "MATCH")
            journal.rows[1]["next_target"] = 0
            self.assertEqual(review(journal)["rows"][1]["mismatches"], ["next_target"])

    def test_self_contained_view_keeps_embedded_data_inert(self):
        body = {"label": "</script><script>unexpected()</script>"}
        page = html_view(json.dumps(body).encode()).decode()
        self.assertNotIn(body["label"], page)
        embedded = page.split('id="report">', 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(embedded), body)
        self.assertNotIn("PAPER_SCRIPT", page)
        self.assertNotIn("PAPER_STYLE", page)
