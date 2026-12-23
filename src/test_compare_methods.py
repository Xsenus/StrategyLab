"""Synthetic L32 checks, with no scheduler, database or downloads."""

import copy
import unittest
from pathlib import Path
from unittest.mock import patch

import compare_methods as cm
from test_night import candles
from vision import DataError, SYMBOLS


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = cm.protocol()
        cls.small = dict(cls.plan, seeds=cls.plan["seeds"][:1], planned=cls.plan["planned"][:1])
        cls.series = candles()
        cls.history = {s: rows[:cm.TRAIN_END] for s, rows in cls.series.items()}

    def test_pinned_protocol_and_budget(self):
        grid = sum(self.plan["planned"], [])
        self.assertEqual(len(set(grid)), 12)
        self.assertEqual(len(self.plan["seeds"]), 4)
        self.assertEqual(self.plan["paidCalls"], 0)
        with patch.object(Path, "read_bytes", return_value=b"{}"):
            with self.assertRaisesRegex(DataError, "PROTOCOL_CHANGED"):
                cm.protocol()
        with patch.object(cm, "BUDGET", 4), self.assertRaisesRegex(DataError, "BUDGET"):
            cm.protocol()

    def test_repeat_and_diagnostic_boundary(self):
        with (
            patch.object(cm, "protocol", return_value=self.small),
            patch.object(cm, "read_dataset", side_effect=[self.series, self.series, candles(True)]) as read,
            patch.object(cm, "nominate", wraps=cm.nominate) as choose,
        ):
            a, _ = cm.trial(Path("synthetic"), "a" * 64, False)
            b, _ = cm.trial(Path("synthetic"), "a" * 64, True)
            shocked, _ = cm.trial(Path("synthetic"), "b" * 64, False)
            self.assertEqual(read.call_count, 3)
            for call in read.call_args_list:
                self.assertEqual(call.kwargs, {"validation": False})
            for call in choose.call_args_list:
                self.assertEqual(call.args[0], self.history)
            self.assertEqual(a["training"], shocked["training"])
            self.assertNotEqual(a["benchmarks"], shocked["benchmarks"])
            result = cm.compare(a, b)
            self.assertEqual(result["status"], "REPRODUCED")
            self.assertEqual(result["primarySha256"], result["repeatSha256"])
            self.assertEqual([r["id"] for r in a["planned"]], self.small["planned"][0])
            reserved = a["training"][0]["reserved"]
            self.assertTrue(all(r["id"] not in reserved for r in a["researcher"]))
            for arm in cm.ARMS:
                self.assertEqual([r["id"] for r in a[arm]], [r["id"] for r in shocked[arm]])
                self.assertEqual(result["arms"][arm]["reproducible"], 3)
                self.assertEqual(result["arms"][arm]["checks"], 9)
            changed = copy.deepcopy(b)
            changed["researcher"][0]["critic"]["reasons"].append("different")
            tamper = cm.compare(a, changed)
            self.assertEqual(tamper["status"], "BLOCKED")
            self.assertEqual(tamper["arms"]["researcher"]["reproducibleShare"], 2 / 3)
            b["planned"].pop()
            with self.assertRaisesRegex(DataError, "UNBALANCED"):
                cm.compare(a, b)

    def test_fail_closed_selection(self):
        with self.assertRaisesRegex(DataError, "TRAINING_WINDOW"):
            cm.nominate(self.series, self.small)
        with patch.object(cm, "calibration", return_value=[]):
            with patch.object(cm, "select_candidates", return_value=([], False)):
                with self.assertRaisesRegex(DataError, "MODEL_UNAVAILABLE"):
                    cm.nominate(self.history, self.small)
            with patch.object(cm, "select_candidates", return_value=([], True)):
                with self.assertRaisesRegex(DataError, "UNBALANCED"):
                    cm.nominate(self.history, self.small)

    def test_no_fill_and_blocked_are_distinct(self):
        bars = self.series[SYMBOLS[0]]
        idea = dict(**cm.candidate(SYMBOLS[0], "sma-and-momentum", 12), seed=1)
        ones = [1] * len(bars)
        benchmarks = [cm.run_case(bars, ones, bps) for bps in (10, 20)]
        with patch.object(cm, "strategy", return_value=[0] * len(bars)):
            empty = cm.evaluate(idea, bars, benchmarks)
        self.assertFalse(empty["executable"])
        self.assertEqual((empty["buys"], empty["blocked"]), (0, 0))
        changed = copy.deepcopy(bars)
        changed[cm.TRAIN_END]["tradable"] = "false"
        with patch.object(cm, "strategy", return_value=ones):
            blocked = cm.evaluate(idea, changed, benchmarks)
            normal = cm.evaluate(idea, bars, benchmarks)
            with patch.object(cm, "review", return_value={"verdict": "INSUFFICIENT"}):
                with self.assertRaisesRegex(DataError, "CRITIC_UNAVAILABLE"):
                    cm.evaluate(idea, bars, benchmarks)
        self.assertEqual((blocked["buys"], blocked["blocked"]), (1, 1))
        self.assertFalse(blocked["executable"])
        self.assertTrue(normal["executable"])

    def test_semantic_duplicates_retain_slots_without_inflating_unique_count(self):
        first = dict(
            id="original", symbol=SYMBOLS[0], family="sma-and-rsi", period=20,
            executable=True, targets="same", blocked=0, buys=1, critic={"verdict": "REJECT"},
        )
        rows = [
            first, dict(first, id="renamed", family="rsi-and-sma"),
            dict(first, period=21), dict(first, symbol=SYMBOLS[1]),
        ]
        counts = cm.summarize(rows, rows, 4)
        self.assertEqual(counts["duplicates"], 1)
        self.assertEqual(counts["repeatedSignals"], 2)
        self.assertEqual(counts["uniqueExecutable"], 3)
        self.assertEqual(counts["slots"], 4)
        self.assertEqual(counts["verdicts"], {"REJECT": 4})


if __name__ == "__main__":
    unittest.main()
