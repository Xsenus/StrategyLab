"""Cross-check screening against actual execution, including compounding."""

from decimal import localcontext
import unittest
from unittest.mock import patch

import evolution as lab


class ScreeningScore(unittest.TestCase):
    def assert_reconciles(self, prices, targets, tradable):
        metrics = lab.audited(prices, tradable, targets, lab.WARMUP, lab.FEE)
        expected = lab.fitness(metrics["net_pct"], metrics["max_dd_pct"], metrics["cycles"])
        with localcontext() as ctx:
            ctx.prec = 6
            actual = lab.training_score(prices, tradable, targets)
        self.assertEqual(actual, expected)

    def test_many_profitable_cycles_do_not_accumulate_binary_rounding(self):
        # Exaggerate growth to expose small fill errors in the final score.
        prices = [100.0] * lab.WARMUP + [100.0, 120.0] * 85 + [120.0]
        targets = [0] * (lab.WARMUP - 1) + [1, 0] * 85 + [0, 0]
        self.assert_reconciles(prices, targets, [True] * len(prices))

    def test_blocked_exit_and_open_position_at_last_mark(self):
        prices = [100.0] * lab.WARMUP + [98.3, 73.1, 94.7, 86.9, 97.4]
        targets = [0] * (lab.WARMUP - 1) + [1, 0, 0, 1, 0, 0]
        tradable = [True] * len(prices)
        tradable[lab.WARMUP + 1] = False
        self.assert_reconciles(prices, targets, tradable)

    def test_wrong_score_still_stops_selection(self):
        bars = [dict(close="100", tradable="true")] * (lab.WARMUP + 3)
        with (
            patch.object(lab, "strategy", return_value=[0] * len(bars)),
            patch.object(lab, "training_score", return_value=1.0),
            self.assertRaisesRegex(ArithmeticError, "EVOLUTION_SCORE_MISMATCH"),
        ):
            lab.select(bars, 1, seed=7, population=4, generations=2)


if __name__ == "__main__":
    unittest.main()
