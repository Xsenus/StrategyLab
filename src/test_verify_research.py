"""Synthetic controls and intentional mutations for the independent verifier."""

import unittest

from portfolio import simulate
from verify_research import verify


class VerificationTests(unittest.TestCase):
    def setUp(self):
        # At 25% cost, the first successful purchase at 100 takes 80 units.
        # A blocked exit marks at 12,000. Selling at 100 leaves 6,000.
        self.args = (
            [8, 100, 100, 150, 100, 110, 99, 150],
            [1, 1, 0, 0, 1, 0, 1, 0],
            [True, False, True, False, True, False, True, True],
            1,
            2500,
        )
        self.metrics, self.rows = simulate(*self.args)

    def test_hand_replay_and_mark(self):
        self.assertEqual(self.metrics["net_pct"], -40)
        self.assertEqual(self.metrics["max_dd_pct"], 50)
        self.assertEqual(self.metrics["turnover"], 1.8)
        self.assertEqual(self.rows[1]["quantity"], 80)
        self.assertEqual(self.rows[2]["equity"], 12000)
        self.assertEqual(self.rows[3]["cash"], 6000)
        self.assertIsNone(verify(*self.args, self.metrics, self.rows))

    def test_warmup_carry_and_no_forced_sale(self):
        for fee in (0, 10, 20):
            for signals in ([0] * 7, [1] * 7, [0, 0, 1, 0, 0, 1, 0]):
                args = [
                    [99, 73, 18, 42, 35, 75, 3],
                    signals,
                    [True] * 6 + [False],
                    3,
                    fee,
                ]
                with self.subTest(fee=fee, signals=signals):
                    self.assertIsNone(verify(*args, *simulate(*args)))

    def test_altered_rows_even_with_intact_summary(self):
        for offset, field, value, code in (
            (0, "signal", 0, "TIMING"),
            (0, "action", "BUY", "ACTION"),
            (1, "held", 1, "TIMING"),
            (1, "quantity", 79.9999, "QUANTITY"),
            (1, "cost", 0, "COST"),
            (2, "action", "SELL", "ACTION"),
            (2, "notional", 10, "NOTIONAL"),
            (2, "equity", 11999, "EQUITY"),
            (3, "cash", 8000, "CASH"),
            (3, "cost", float("nan"), "COST"),
            (4, "drawdown_pct", float("inf"), "DRAWDOWN_PCT"),
            (5, "action", "BUY", "ACTION"),
            (6, "action", "BUY", "ACTION"),
        ):
            with self.subTest(field=field, offset=offset):
                rows = self.rows.copy()
                rows[offset] = dict(rows[offset], **{field: value})
                with self.assertRaisesRegex(ValueError, f"^AUDIT_{code}_{offset + 1}$"):
                    verify(*self.args, self.metrics, rows)

    def test_altered_aggregate_or_nonfinite_diagnostic(self):
        for field, value in (
            ("net_pct", -39.9),
            ("max_dd_pct", 0),
            ("turnover", 2),
            ("cycles", 2),
            ("fills", 1),
            ("sharpe", float("inf")),
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "AUDIT_"),
            ):
                verify(*self.args, dict(self.metrics, **{field: value}), self.rows)

    def test_bad_inputs_and_missing_row(self):
        with self.assertRaisesRegex(ValueError, "AUDIT_CALENDAR"):
            verify(*self.args, self.metrics, self.rows[1:])
        for key, value in [(0, float("nan")), (1, 2), (2, None)]:
            args = list(self.args)
            args[key] = [value] + args[key][1:]
            with self.assertRaisesRegex(ValueError, "AUDIT_INPUT"):
                verify(*args, self.metrics, self.rows)
        del self.rows[2]["equity"]
        with self.assertRaisesRegex(ValueError, "AUDIT_EQUITY_3"):
            verify(*self.args, self.metrics, self.rows)

    def test_long_frequent_trading(self):
        args = (
            [100 + (k * 13) % 73 + k / 900 for k in range(496)],
            [k % 2 for k in range(496)],
            [k % 19 != 0 for k in range(496)],
            130,
            10,
        )
        self.assertIsNone(verify(*args, *simulate(*args)))


if __name__ == "__main__":
    unittest.main()
