"""Synthetic tests for changes of target weight on a single spot market."""

from copy import deepcopy
from random import Random
import unittest

from capital_execution import INITIAL, simulate, verify


class CapitalExecution(unittest.TestCase):
    def test_round_trip_fills_at_adverse_prices_and_pays_on_executed_notional(self):
        prices = [70, 100, 150, 8]
        flags = [True] * 4
        targets = [10_000, 0, 10_000, 10_000]
        metrics, rows = simulate(prices, flags, targets, 1, 100, 200, audit=True)
        buy, sell, mark = rows
        units = INITIAL / (102 * 1.01)
        final = units * 147 * 0.99
        self.assertEqual([x["action"] for x in rows], ["BUY", "SELL", "MARK"])
        self.assertEqual(buy["fillPrice"], 102)
        self.assertAlmostEqual(buy["quantity"], units)
        self.assertEqual(buy["cash"], 0)
        self.assertEqual(sell["quantity"], 0)
        self.assertEqual(sell["fillPrice"], 147)
        self.assertAlmostEqual(sell["cash"], final)
        self.assertEqual(mark["equity"], sell["cash"])
        self.assertEqual(metrics["fills"], 2)
        self.assertEqual(metrics["cycles"], 1)
        self.assertAlmostEqual(metrics["netPct"], 100 * (final / INITIAL - 1))
        self.assertAlmostEqual(metrics["feePaid"], units * (102 + 147) * 0.01)
        self.assertAlmostEqual(metrics["slipPaid"], units * (2 + 3))
        self.assertAlmostEqual(metrics["turnoverPct"], 100 * (1 / 1.01 + 0.98))
        self.assertAlmostEqual(metrics["exposurePct"], 50)
        self.assertAlmostEqual(metrics["ddPct"], 100 * (1 - units * 100 / INITIAL))

    def test_fractional_target_is_exact_after_costs_and_drift_can_reverse_side(self):
        prices = [8, 10, 20, 40, 10, 5, 20, 30]
        targets = [5000, 5000, 6000, 5000, 10000, 2500, 0, 0]
        metrics, rows = simulate(prices, [True] * 8, targets, 1, audit=True)
        self.assertEqual(
            [r["action"] for r in rows],
            ["BUY", "NONE", "SELL", "BUY", "BUY", "SELL", "MARK"],
        )
        # 50% at 10 drifts to 80% at 40. A new 60% target requires a sale.
        self.assertEqual(rows[0]["quantity"], rows[1]["quantity"])
        self.assertEqual(rows[0]["cash"], rows[1]["cash"])
        for i in (0, 2, 3, 4, 5):
            row = rows[i]
            self.assertAlmostEqual(
                row["quantity"] * row["price"] / row["equity"], targets[i] / 10000
            )
        self.assertEqual(metrics["fills"], 5)
        self.assertEqual(metrics["cycles"], 0)
        self.assertEqual(rows[-1]["quantity"], rows[-2]["quantity"])
        self.assertGreater(rows[-1]["quantity"], 0)

    def test_unchanged_target_does_not_rebalance_and_exposure_uses_marked_value(self):
        metrics, rows = simulate(
            [1, 1, 3, 1], [True] * 4, [5000] * 4, 1, 0, 0, audit=True
        )
        self.assertEqual(metrics["fills"], 1)
        self.assertEqual(metrics["exposurePct"], 62.5)
        self.assertEqual(metrics["ddPct"], 50)
        self.assertEqual(metrics["netPct"], 0)
        self.assertEqual(rows[1]["equity"], 20000)

    def test_new_goal_matching_drift_creates_no_phantom_order(self):
        metrics, rows = simulate(
            [1, 1, 3, 1, 3], [True] * 5, [5000, 7500, 7500, 0, 0], 1, 0, 0, audit=True
        )
        self.assertEqual(metrics["fills"], 1)
        self.assertEqual(rows[1]["action"], "NONE")
        self.assertEqual(rows[2]["action"], "NONE")
        self.assertEqual(metrics["turnoverPct"], 50)

    def test_drift_near_numerical_boundary_agrees_with_audit(self):
        for price in (1.4999999999999871, 1.5, 1.50000000000001):
            args = ([1, 1, price, 2], [True] * 4, [5000, 6000, 0, 0], 1)
            self.assertEqual(simulate(*args)[0], simulate(*args, audit=True)[0])

    def test_blocked_changes_never_backfill_obsolete_targets(self):
        prices = [10, 10, 20, 25, 20, 10, 7, 12, 25]
        flags = [True, False, True, False, True, False, True, True, True]
        target = [10000, 0, 5000, 2500, 0, 2500, 0, 10000, 10000]
        metrics, rows = simulate(prices, flags, target, 1, 0, 0, audit=True)
        self.assertEqual(
            [r["action"] for r in rows],
            ["BLOCKED", "NONE", "BLOCKED", "BUY", "BLOCKED", "NONE", "SELL", "MARK"],
        )
        self.assertEqual(metrics["blocked"], 3)
        self.assertEqual(metrics["fills"], 2)
        self.assertEqual(metrics["cycles"], 1)
        self.assertEqual(rows[3]["quantity"], 125)
        self.assertEqual(rows[4]["quantity"], 125)
        self.assertEqual(rows[-1]["equity"], 9000)

    def test_first_signal_is_lagged_last_bar_only_marks(self):
        p = [999, 10, 5, 20, 30]
        m, rows = simulate(p, [True] * 5, [10000, 0, 10000, 0, 0], 3, 0, 0, audit=True)
        self.assertEqual([r["action"] for r in rows], ["BUY", "MARK"])
        self.assertEqual(m["fills"], 1)
        self.assertEqual(m["cycles"], 0)
        self.assertEqual(m["netPct"], 50)
        self.assertEqual(m["exposurePct"], 100)
        flat, _ = simulate(p, [True] * 5, [10000, 10000, 0, 10000, 0], 3)
        self.assertTrue(all(x == 0 for x in flat.values()))

    def test_slippage_only_round_trip_and_no_double_charging(self):
        prices = [120] * 4
        gates = [True] * 4
        targets = [10000, 0, 0, 0]
        gross, _ = simulate(prices, gates, targets, 1, 0, 0)
        costly, _ = simulate(prices, gates, targets, 1, 0, 25)
        self.assertEqual(gross["netPct"], 0)
        self.assertAlmostEqual(costly["netPct"], 100 * (0.9975 / 1.0025 - 1))
        self.assertEqual(costly["feePaid"], 0)
        self.assertAlmostEqual(costly["slipPaid"], -costly["netPct"] * INITIAL / 100)

    def test_audit_matches_screening_and_detects_modified_ledger_and_metrics(self):
        rng = Random(9021)
        prices = [rng.uniform(0.0001, 0.0002) for _ in range(1200)]
        targets = [rng.choice([0, 1, 2500, 5000, 9999, 10000]) for _ in prices]
        flags = [rng.random() > 0.04 for _ in prices]
        args = (prices, flags, targets, 130, 20, 15)
        screen, empty = simulate(*args)
        audited, rows = simulate(*args, audit=True)
        self.assertEqual(empty, [])
        self.assertEqual(screen, audited)
        self.assertEqual(len(rows), 1070)
        self.assertTrue(all(r["cash"] >= 0 and r["quantity"] >= 0 for r in rows))
        index = next(i for i, row in enumerate(rows) if row["action"] == "SELL")
        for k in (
            "equity",
            "fillPrice",
            "quantity",
            "cash",
            "notional",
            "feePaid",
            "slipPaid",
            "targetBps",
            "ddPct",
            "price",
        ):
            with self.subTest(field=k), self.assertRaises(ValueError):
                edited = deepcopy(rows)
                edited[index][k] += 1
                verify(*args, audited, edited)
        for key in audited:
            with self.subTest(metric=key), self.assertRaises(ValueError):
                verify(*args, {**audited, key: audited[key] + 1}, rows)
        with self.assertRaises(ValueError):
            verify(*args, audited, rows[:-1])

    def test_invalid_inputs_never_generate_trades(self):
        for name, invalid in {
            "prices": [
                [1, 0, 1],
                [float("nan"), 2, 3],
                [1, float("inf"), 1],
                [True, 1, 1],
            ],
            "tradable": [[1, True, True], [True]],
            "targets": [[-1, 0, 0], [0, 10001, 0], [5000.0, 0, 0], [True, 0, 0], [0]],
            "first": [True, 0, 2, 1.0],
            "fee": [-1, 10000, 0.5, False],
            "slip": [-1, 10000, 0.5, False],
        }.items():
            for val in invalid:
                with self.subTest(name=name, val=val), self.assertRaises(ValueError):
                    args = dict(
                        prices=[1] * 3, tradable=[True] * 3, targets=[0] * 3, first=1
                    )
                    args[name] = val
                    simulate(**args)
