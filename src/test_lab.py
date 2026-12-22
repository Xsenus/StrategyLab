"""SMA sequence, readiness and reset adapted from QuantConnect/Lean tests.
Copyright 2014 QuantConnect Corporation. Apache-2.0. See licenses/LEAN.txt.
Changes: ported the fixture to unittest, removed C# framework dependencies.
Other tests cover the offline harness.
"""

import json
import tempfile
from pathlib import Path
import unittest
from lab import SMA, compare, stats, signals, run, ROOT, series
from contracts import validate


class LabTests(unittest.TestCase):
    def test_lean_vector(self):
        x = [1, 10, 100, 1000, 10000, 1234, 56789]
        ind = SMA(4)
        for i, p in enumerate(x, 1):
            values = x[max(0, i - 4) : i]
            self.assertEqual(ind.update(p), (sum(values) / len(values), i >= 4))

    def test_ready_reset(self):
        ind = SMA(3)
        self.assertEqual([ind.update(1)[1] for _ in range(3)], [False, False, True])
        ind.reset()
        self.assertEqual(ind.update(2), (2, False))

    def test_delayed_execution_and_fee(self):
        r = compare([100, 150, 165, 330], [1, 0, 1, 0], 10)
        self.assertEqual(r[:2], [(0.0, 0.0, 0)] * 2)
        self.assertAlmostEqual(r[2][0], 0.099)
        self.assertAlmostEqual(r[3][0], -0.001)

    def test_cash(self):
        self.assertEqual(stats(compare([5, 4, 1], [0, 0, 0], 20)), [0, 0, 0])

    def test_future_does_not_rewrite_past(self):
        p = series(7, 360)
        for family in ("sma", "momentum"):
            w = signals(p, family, 20)
            q = p[:240] + [100000.0] * 120
            self.assertEqual(w[:240], signals(q, family, 20)[:240])
            self.assertEqual(
                compare(p, w, 10)[:240], compare(q, signals(q, family, 20), 10)[:240]
            )

    def test_bad_price(self):
        for p in [0, -1, float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                compare([1, p, 3], [1, 1, 0], 10)

    def test_limits(self):
        c = json.loads((ROOT / "experiment.json").read_text())
        for k, v in [
            ("run_mode", "LIVE"),
            ("score_after_bars", 120),
            ("execution_lag_bars", 0),
        ]:
            with self.assertRaises(ValueError):
                validate({**c, k: v})

    def test_more_fees(self):
        p = series(17, 120)
        w = signals(p, "momentum", 7)
        self.assertGreater(stats(compare(p, w, 10))[0], stats(compare(p, w, 20))[0])

    def test_repeat(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            a = run(Path(d))
            b = run(Path(d))
            self.assertEqual(a, b)
            self.assertEqual(
                a["files"],
                json.loads((ROOT / "sample/manifest.json").read_text())["files"],
            )

    def test_drawdown_from_initial_capital(self):
        self.assertEqual(stats([(-0.5, 1, 1), (1.0, 0, 1)]), [0, 50, 1])


if __name__ == "__main__":
    unittest.main()
