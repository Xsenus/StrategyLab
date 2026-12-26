"""Protocol controls with generated series only. No external data or final period."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from search import FIXED, classify, decisions, grid, replay, search
from vision import DAY, SCORE, START, STOP, SYMBOLS, VALIDATION_END, DataError, sha


def invented_series(prices):
    return {s: [dict(day_utc=str(START + i * DAY), close=str(x), tradable="true")
                for i, x in enumerate(prices)] for s in SYMBOLS}


class DecisionControls(unittest.TestCase):
    def setUp(self):
        self.row = dict(core=True, cycles=35, wins=5, edge=1.5, stress=1.1,
                        dd=5, holdDD=6, p={"14": .05, "7": .08, "28": .11})

    def test_bad_values_cannot_pass_even_as_neighbors(self):
        self.assertEqual(classify(self.row)[0], "REVIEW")
        for change in (
            dict(edge=float("nan")), dict(stress=float("inf")), dict(dd=False),
            dict(holdDD=101), dict(dd=-.1), dict(wins=True), dict(wins=7),
            dict(cycles=-1), dict(cycles=30.5), dict(core=1), dict(p={}),
            dict(p={"14": -1}), dict(p={"14": 0}), dict(p={"14": 1.01}),
            dict(p={"14": None}), dict(p={"14": .02, "7": float("nan")}),
            dict(windows=[1] * 6), dict(windows=[1] * 5 + [float("nan")]),
        ):
            with self.subTest(change=change):
                self.assertEqual(classify(dict(self.row, **change))[0], "INVALID")
        self.assertEqual(classify(dict(self.row, edge=None, core=False))[0], "INVALID")

    def test_only_attainable_counts_and_bootstrap_probabilities(self):
        for count in range(1, 2001):
            value = count / 2000
            with self.subTest(count=count):
                self.assertEqual(classify(dict(self.row, p={"14": value}))[0],
                                 "REVIEW" if count <= 100 else "REJECTED")
        for change in (dict(cycles=548), dict(cycles=547, fills=1095),
                       dict(fills=69), dict(fills=72), dict(fills=70.0), dict(fills=True),
                       dict(p={"14": .00051}), dict(p={"14": .04, "28": .01201})):
            with self.subTest(change=change):
                self.assertEqual(classify(dict(self.row, **change))[0], "INVALID")
        for fills in (70, 71, 1094):
            self.assertEqual(classify(dict(self.row, cycles=fills // 2, fills=fills))[0], "REVIEW")

    def test_short_history_and_null_control(self):
        self.assertEqual(classify(dict(self.row, windows=[1] * 5))[0], "INSUFFICIENT")
        self.assertEqual(classify(dict(self.row, edge=0, stress=0))[0], "REJECTED")
        with self.assertRaisesRegex(DataError, "INSUFFICIENT"):
            decisions([100] * ((VALIDATION_END - START).days - 1), "sma", 20, True)

    def test_invalid_decision_never_publishes(self):
        prices = [100] * (VALIDATION_END - START).days
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("search.read_dataset", return_value=invented_series(prices)),
            patch("search.classify", return_value=("INVALID", ["test"])),
            self.assertRaisesRegex(DataError, "AUDIT_INVALID_DECISION"),
        ):
            try:
                search(Path(tmp), FIXED, sha(b"invalid"))
            finally:
                self.assertEqual(list(Path(tmp).rglob("summary.json")), [])

    def test_development_winner_on_independent_artificial_path(self):
        # A triangular rise/fall rewards selection by retrospective development edge.
        prices = [100 + min(t % 65, 64 - t % 65) for t in range((STOP - START).days)]
        first = (SCORE - START).days

        def run(targets):
            return replay(prices, targets, [True] * len(prices), first, 10)[3]

        hold = run([1] * len(prices))
        scores = {}
        for symbol, family, n, core in grid(FIXED):
            if core and symbol == SYMBOLS[0]:
                net = run(decisions(prices, family, n, False))
                scores[f"BTC-{family}-{n}"] = float((net - hold).mean())
        winner = max(scores, key=scores.get)
        self.assertGreater(scores[winner], 0)

        # The independent fixture has abrupt monthly resets. Do not select again.
        fresh = [100 + t % 29 for t in range((VALIDATION_END - START).days)]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "search.read_dataset", return_value=invented_series(fresh)
        ) as read:
            root = Path(tmp)
            version = sha(b"artificial-validation")
            key = search(root, FIXED, version)
            read.assert_called_once_with(root / "validation", version, validation=True)
            data = (root / "search" / key / "summary.json").read_bytes()
            self.assertEqual(sha(data), key)
            rows = json.loads(data)["rows"]
            self.assertEqual(len(rows), 36)
            tested = next(row for row in rows if row["id"] == winner)
            self.assertLess(tested["edge"], 0)
            self.assertGreaterEqual(tested["cycles"], 30)
            self.assertEqual(tested["status"], "REJECTED")
            self.assertNotIn("REVIEW", {row["status"] for row in rows})


if __name__ == "__main__":
    unittest.main()
