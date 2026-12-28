import json
import unittest
from unittest.mock import patch

import numpy as np

from overfit import diagnose
from vision import DataError


def case(key="BTC-macd-and-breakout-40"):
    return dict(
        id=key,
        train=[2.0] * 365,
        test=[1.0] * 366,
        neighbors=[[0.25] * 366, [1.5] * 366],
        cycles=10,
    )


class OverfitTests(unittest.TestCase):
    def test_pass_boundaries_and_output(self):
        entry = case()
        before = json.dumps(entry)
        result = diagnose([entry], 0)[entry["id"]]
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["trainBps"], 2.0)
        self.assertEqual(result["testBps"], 1.0)
        self.assertEqual(result["dropBps"], 1.0)
        self.assertEqual(result["positiveQuarters"], 4)
        self.assertEqual(result["worstNeighborBps"], 0.25)
        self.assertEqual(result["adjustedP"], 1 / 2000)
        self.assertEqual(result["familySize"], 3)
        self.assertEqual(json.dumps(entry), before)
        json.dumps(result, allow_nan=False)

    def test_each_filter_can_stop_the_candidate(self):
        samples = [
            (dict(train=[0] * 365), "2019"),
            (dict(test=[0] * 366), "2020"),
            (dict(test=[0.99] * 366), "половины"),
            (dict(test=[4] * 182 + [-1] * 184), "кварталах"),
            (dict(neighbors=[[1] * 366, [0] * 366]), "соседнее"),
        ]
        for change, fragment in samples:
            with self.subTest(fragment=fragment):
                entry = dict(case("A"), **change)
                result = diagnose([entry], 91)["A"]
                self.assertEqual(result["verdict"], "RISK")
                self.assertIn(fragment, " ".join(result["reasons"]))

    def test_quarters_include_february_29(self):
        entry = case("A")
        entry["test"] = [0] * 91 + [1] * 91 + [2] * 92 + [3] * 92
        result = diagnose([entry], 74)["A"]
        self.assertEqual(result["quartersBps"], [0, 1, 2, 3])
        self.assertEqual(result["positiveQuarters"], 3)
        self.assertEqual(result["verdict"], "PASS")

    def test_insufficient_priority_and_full_reasons(self):
        entry = dict(case("A"), cycles=9, test=[-1] * 366)
        result = diagnose([entry], 74)["A"]
        self.assertEqual(result["verdict"], "INSUFFICIENT")
        self.assertIn("циклов", result["reasons"][0])
        self.assertIn("удержанием", " ".join(result["reasons"]))
        self.assertEqual(result["adjustedP"], 1.0)

    def test_shared_day_draws_match_direct_resampling_and_keep_neighbors(self):
        # One volatile neighbor of a low-activity control changes the whole family.
        main, control = case("A"), dict(case("B"), cycles=1)
        control["neighbors"][0] = [-30] * 183 + [30] * 183
        main["neighbors"][1] = [3] * 183 + [-1] * 183
        self.assertEqual(diagnose([main], 73)["A"]["verdict"], "PASS")
        batch = [main, control]
        actual = diagnose(batch, 73)
        self.assertEqual(actual, diagnose(batch[::-1], 73))
        self.assertEqual(actual["B"]["verdict"], "INSUFFICIENT")
        self.assertEqual(actual["A"]["familySize"], 6)
        self.assertEqual(actual["A"]["verdict"], "RISK")
        self.assertEqual(len(actual["A"]["reasons"]), 1)
        self.assertIn("поправки", actual["A"]["reasons"][0])

        paths = np.array([v for c in batch for v in (c["test"], *c["neighbors"])])
        centered = paths - paths.mean(axis=1)[:, None]
        # Enumerate individual days, including the two-day final block.
        exceed = 0
        rng = np.random.Generator(np.random.PCG64(73 + 14))
        for starts in rng.integers(366, size=(1999, 27)):
            days = (starts[:, None] + np.arange(14)).ravel()[:366] % 366
            if centered[:, days].mean(axis=1).max() >= 1.0:
                exceed += 1
        self.assertEqual(actual["A"]["adjustedP"], (1 + exceed) / 2000)

    def test_ties_count_and_exact_five_percent_passes(self):
        with patch("overfit.maxima") as draw:
            for ties, verdict in ((99, "PASS"), (100, "RISK")):
                draw.return_value = np.array([1] * ties + [0] * (1999 - ties))
                self.assertEqual(diagnose([case("A")], 1)["A"]["verdict"], verdict)

    def test_reject_before_resampling(self):
        entry = case("A")
        changes = [
            dict(id=""),
            dict(id="../A"),
            dict(id="a" * 97),
            dict(id=5),
            dict(extra=True),
            dict(cycles=True),
            dict(cycles=184),
            dict(cycles=-1),
            dict(cycles=10.0),
            dict(train=[1] * 364),
            dict(test=[1] * 367),
            dict(test=(1,) * 366),
            dict(neighbors=None),
            dict(neighbors=[[1] * 366]),
            dict(neighbors=[[1] * 365, [1] * 366]),
        ]
        changes.extend(
            dict(test=[1] * 365 + [invalid])
            for invalid in (True, float("nan"), float("inf"), 10**400, "1", None)
        )
        with patch("overfit.maxima") as draw:
            for invalid in (None, [], [None], [{}], [entry, entry], [entry] * 161):
                with self.assertRaises(DataError):
                    diagnose(invalid, 0)
            for fields in changes:
                with self.assertRaises(DataError):
                    diagnose([entry, dict(case("B"), **fields)], 5)
            for seed in (-1, 0.0, True, 2**128, "1"):
                with self.assertRaises(DataError):
                    diagnose([entry], seed)
            draw.assert_not_called()
