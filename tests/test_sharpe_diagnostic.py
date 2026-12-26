"""Numerical examples for the secondary daily Sharpe sensitivity."""
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import sharpe_diagnostic as diag  # noqa: E402


class SharpeDiagnostic(unittest.TestCase):
    def test_population_moments_and_sample_standard_deviation(self):
        # Mean = 1/4, sample SD = 1/2, population variance = 3/16.
        stats = diag.moments([0, 0, 0, 1])
        self.assertAlmostEqual(stats["dailySharpe"], .5)
        self.assertAlmostEqual(stats["annualSharpe"], .5 * math.sqrt(365))
        self.assertAlmostEqual(stats["skewness"], 2 / math.sqrt(3))
        self.assertAlmostEqual(stats["kurtosis"], 7 / 3)
        self.assertAlmostEqual(stats["excessKurtosis"], -2 / 3)
        case = diag.compare(stats, 4, 0)
        self.assertAlmostEqual(case["z"], .5 * math.sqrt(3 / (1 - 1 / math.sqrt(3) + 1 / 12)))
        self.assertGreater(case["probability"], .5)
        self.assertAlmostEqual(case["probability"] + case["upperTail"], 1)
        self.assertEqual(diag.compare(stats, 4, .5)["probability"], .5)
        self.assertEqual(diag.compare(diag.moments([0, 0, 0, -1]), 4, 0)["probability"], case["upperTail"])

    def test_two_sided_log_probabilities_survive_roundoff_and_underflow(self):
        # Normal tails at z = 30, 40, 60 to 14 significant digits.
        stats = dict(dailySharpe=0, skewness=0, kurtosis=3)
        for z, logarithm in ((30, -197.30920926166), (40, -349.43700645935), (60, -783.90742916411)):
            for sign in (-1, 1):
                case = diag.compare(stats, 5, -sign * z / 2)
                self.assertEqual(case["smallTail"], "probability" if sign < 0 else "upperTail")
                self.assertAlmostEqual(case["log10SmallTail"], logarithm, places=9)
                self.assertEqual(diag.probability(case).startswith("1 − "), sign > 0)
                self.assertIn(f"e{math.floor(logarithm)}", diag.probability(case))

    def test_scenarios_use_daily_units_without_reestimating_on_the_core(self):
        self.assertEqual(diag.threshold(None, 1), 0)
        self.assertIsNone(diag.threshold(None, 12))
        self.assertAlmostEqual(diag.threshold(.4022009130456167, 12), .6695886602922599)
        self.assertAlmostEqual(diag.threshold(.4022009130456167, 36), .8637393080494109)
        values = {str(k): [.001, -.002, k / 10000] * 365 for k in range(36)}
        result = diag.sensitivity(values)
        self.assertEqual(diag.sensitivity(dict(reversed(values.items()))), result)
        self.assertEqual(result["defined"], 36)
        for row in result["rows"]:
            self.assertEqual(row["status"], "OK")
            z = [case["z"] for case in row["cases"].values()]
            self.assertGreater(z[0], z[1])
            self.assertGreater(z[1], z[2])

    def test_missing_dispersion_never_shrinks_the_family(self):
        values = {str(k): [-.02, .01, .02] * 365 for k in range(36)}
        self.assertIsNone(diag.sensitivity(values)["trialStdDev"])
        values["0"] = [0.] * 1095
        values["1"] = [-.01, .01, .03] * 365
        result = diag.sensitivity(values)
        self.assertEqual(result["defined"], 35)
        self.assertEqual(result["dailyBenchmarks"], {"1": 0, "12": None, "36": None})
        self.assertEqual(result["rows"][0]["status"], "CONSTANT")
        self.assertTrue(all(case is None for case in result["rows"][0]["cases"].values()))
        for row in result["rows"][1:]:
            self.assertEqual(row["status"], "BASELINE_ONLY")
            self.assertIsNotNone(row["cases"]["1"])
            self.assertIsNone(row["cases"]["12"])
            self.assertIsNone(row["cases"]["36"])

    def test_invalid_input_and_incomplete_grid(self):
        for values in ([], [1] * 3, [0, 0, 0, True], [0, 0, 0, -1.01], [0, math.nan, 0, 1], [0, 0, 0, math.inf]):
            with self.subTest(values=values), self.assertRaisesRegex(diag.DataError, "SHARPE_INPUT"):
                diag.moments(values)
        for k, length in ((35, 1095), (36, 1094)):
            with self.assertRaisesRegex(diag.DataError, "SHARPE_GRID"):
                diag.sensitivity({str(i): [0] * length for i in range(k)})
        impossible = dict(dailySharpe=1, skewness=1, kurtosis=1)
        self.assertIsNone(diag.compare(impossible, 10, 0))
