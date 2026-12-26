"""Small hand calculations for the historical backtest."""

from decimal import Inexact, localcontext
from fractions import Fraction
import unittest

from portfolio import INITIAL, simulate


class PortfolioTests(unittest.TestCase):
    def test_delayed_entry_and_exit_at_exact_costs(self):
        metrics, rows = simulate([100, 150, 165, 330], [1, 0, 1, 1], [True] * 4, 1, 10)
        self.assertEqual([r["action"] for r in rows], ["BUY", "SELL", "MARK"])
        self.assertAlmostEqual(rows[0]["quantity"], INITIAL / 1.001 / 150)
        self.assertAlmostEqual(rows[0]["cost"], INITIAL - INITIAL / 1.001)
        self.assertAlmostEqual(rows[-1]["equity"], INITIAL * 1.1 * 0.999 / 1.001)
        self.assertAlmostEqual(metrics["gross_pct"], 10)
        self.assertEqual(metrics["cycles"], 1)

    def test_warmup_has_no_earnings_and_no_end_rebalance(self):
        metrics, rows = simulate([1, 5, 10, 12, 9], [1, 1, 1, 0, 0], [True] * 5, 2, 20)
        self.assertEqual(rows[0]["held"], 0)
        self.assertEqual(rows[-1]["action"], "MARK")
        self.assertEqual(metrics["fills"], 1)
        self.assertAlmostEqual(metrics["net_pct"], (0.9 / 1.002 - 1) * 100)
        self.assertAlmostEqual(
            metrics["liquidated_pct"], (0.9 * 0.998 / 1.002 - 1) * 100
        )
        self.assertAlmostEqual(metrics["max_dd_pct"], 25)
        self.assertEqual(metrics["invested_pct"], 100)

    def test_zero_volume_prevents_entry_no_backfill(self):
        metrics, rows = simulate(
            [10, 12, 14, 16], [1, 0, 0, 0], [True, False, True, True], 1, 10
        )
        self.assertEqual([r["action"] for r in rows], ["BLOCKED", "NONE", "MARK"])
        self.assertEqual(metrics["fills"], 0)
        self.assertEqual(metrics["net_pct"], 0)
        self.assertIsNone(metrics["sharpe"])

    def test_zero_volume_prevents_exit_or_liquidation(self):
        metrics, rows = simulate(
            [10, 12, 14, 16], [1, 0, 0, 0], [True, True, False, False], 1, 10
        )
        self.assertEqual(rows[1]["action"], "BLOCKED")
        self.assertEqual(rows[-1]["held"], 1)
        self.assertIsNone(metrics["liquidated_pct"])
        self.assertAlmostEqual(rows[-1]["equity"], INITIAL * 16 / 12 / 1.001)

    def test_only_past_signals_can_change_current_holding(self):
        def trace(p, w):
            return simulate(p, w, [True] * 5, 1, 10)[1]

        a = trace([10, 10, 20, 5, 25], [1, 0, 1, 1, 0])
        b = trace([10, 10, 20, 90, 100], [1, 0, 0, 0, 0])
        self.assertEqual(a[:2], b[:2])

    def test_fill_balances_do_not_compound_binary_rounding(self):
        # Even with integer prices, reusing the float from each fill used
        # to cost over a cent by the 29th round trip on this synthetic path.
        prices = [100.0] + [100.0, 200.0] * 30 + [100.0]
        targets = [1, 0] * 30 + [1, 1]
        with localcontext() as ctx:
            ctx.prec = 6
            ctx.traps[Inexact] = True
            metrics, rows = simulate(prices, targets, [True] * len(prices), 1, 10)
        self.assertEqual(metrics["cycles"], 30)
        cash = Fraction(10_000)
        for i in range(30):
            buy, sell = rows[2 * i:2 * i + 2]
            amount = cash * 1000 / 1001
            cash = amount * 2 * 999 / 1000
            self.assertEqual(buy["quantity"], float(amount / 100))
            self.assertEqual(buy["cost"], float(amount / 1000))
            self.assertEqual(sell["cost"], float(amount * 2 / 1000))
            self.assertEqual(sell["cash"], float(cash))
            self.assertLessEqual(abs(Fraction(str(sell["equity"])) - cash), Fraction(1, 100))
        self.assertEqual(rows[-1]["equity"], float(cash))

    def test_drawdown_at_first_fill(self):
        metrics, rows = simulate([1, 1, 1], [1, 1, 1], [True] * 3, 1, 10)
        self.assertAlmostEqual(metrics["max_dd_pct"], 100 * (1 - 1 / 1.001))
        self.assertEqual(rows[0]["drawdown_pct"], metrics["max_dd_pct"])


if __name__ == "__main__":
    unittest.main()
