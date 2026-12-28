"""Synthetic controls for joint cash, signed positions and training allocation."""

import json
import random
import unittest
from copy import deepcopy

import fleet_basket as b


def series(changes):
    prices = [10.0]
    for change in changes:
        prices.append(prices[-1] * (1 + change / 100))
    return prices


def one(account, price, goal, *, live=True, mark=False, fee=0, slip=0):
    return b.step(
        account,
        {"X": price},
        {"X": live},
        {"X": goal},
        minutes=1440,
        fee=fee,
        slip=slip,
        mark_only=mark,
    )


class Allocation(unittest.TestCase):
    def setUp(self):
        self.prices = dict(
            A=series([1, 2, -1, -2] * 4),
            B=series([-1, -2, 1, 2] * 4),
            C=series([2, -1, -2, 1] * 4),
            D=[1.0] * 17,
        )

    def test_signed_group_cap_and_uninvested_remainder(self):
        prices = self.prices
        result = b.allocate(prices, dict(A=3, B=1, C=1, D=100))
        self.assertEqual(result["groups"], [["A", "B"], ["C"], ["D"]])
        self.assertAlmostEqual(result["correlations"]["A"]["B"], -1)
        self.assertAlmostEqual(result["correlations"]["C"]["B"], 0)
        self.assertEqual(result["weightsBps"], dict(A=4000, B=2000, C=4000, D=0))
        self.assertEqual(result["cashBps"], 0)
        self.assertEqual(
            b.allocate(prices, dict(A=-2, B=1, C=0, D=99))["cashBps"], 6000
        )
        self.assertEqual(b.allocate(prices, dict.fromkeys(prices, 0))["cashBps"], 10000)

    def test_connected_clusters_and_deterministic_rounding(self):
        # A and C are uncorrelated enough to evade pairwise-only caps.
        a = [1, -1, -1, 1]
        x = [1, 1, -1, -1]
        cols = dict(
            A=series(a),
            B=series([0.8 * i + 0.6 * j for i, j in zip(a, x)]),
            C=series([0.28 * i + 0.96 * j for i, j in zip(a, x)]),
        )
        m = dict(A=1, B=2, C=4)
        result = b.allocate(cols, m)
        self.assertLess(result["correlations"]["A"]["C"], 0.75)
        self.assertEqual(result["groups"], [["A", "B", "C"]])
        self.assertEqual(result["weightsBps"], dict(A=857, B=1714, C=3429))
        self.assertEqual(result, b.allocate(dict(reversed(list(cols.items()))), m))

    def test_alignment_and_malformed_data_rejected(self):
        scores = dict.fromkeys(self.prices, 1)
        for bad in (
            [10.0, 10.0],
            [1.0] * 16,
            [True] * 17,
            [float("nan")] * 17,
            [0.0] * 17,
        ):
            with self.assertRaises(ValueError):
                b.allocate(dict(self.prices, A=bad), scores)
        for bad in [None, False, float("inf"), float("nan"), 10**500]:
            with self.assertRaises(ValueError):
                b.allocate(self.prices, dict(scores, A=bad))
        with self.assertRaises(ValueError):
            b.allocate(self.prices, {"A": 1})
        with self.assertRaises(ValueError):
            b.initial(["A"] * 2)
        with self.assertRaises(ValueError):
            b.initial([str(i) for i in range(13)])


class Execution(unittest.TestCase):
    def test_attribution_of_short_profit_and_borrow(self):
        account = b.initial(["X"])
        opened = one(account, 100, -5000)
        self.assertEqual(
            opened,
            [dict(asset="X", action="SELL", price=100, quantity=50, fee=0, slip=0)],
        )
        self.assertEqual(account["cash"], 15000)
        self.assertEqual(account["freeCash"], 5000)
        self.assertEqual(account["positions"]["X"], -50)
        self.assertFalse(one(account, 90, -5000))
        self.assertAlmostEqual(account["borrowPaid"], 1)
        self.assertAlmostEqual(account["equity"], 10499)
        closed = one(account, 80, 0)
        self.assertEqual(closed[0]["action"], "BUY")
        self.assertAlmostEqual(account["borrowPaid"], 1.9)
        self.assertAlmostEqual(account["equity"], 10998.1)
        self.assertEqual((account["cycles"], account["fills"]), (1, 2))

    def test_partial_and_reversal_costs_conserve_capital(self):
        account = b.initial(["X"])
        for j, weight in enumerate([5000, 7500, -3000, -5000, 2000, 0]):
            old = account["equity"] - account["shortNotional"] * 0.0002
            (event,) = one(account, 10.0, weight, fee=10, slip=5)
            self.assertAlmostEqual(
                account["equity"], old - event["fee"] - event["slip"]
            )
            self.assertAlmostEqual(
                account["positions"]["X"] * 10 / account["equity"], weight / 10000
            )
            self.assertEqual(account["fills"], j + 1)
            self.assertAlmostEqual(
                event["fee"], event["quantity"] * event["price"] * 0.001
            )
            self.assertAlmostEqual(event["slip"], event["quantity"] * 10 * 0.0005)
        self.assertEqual(account["cycles"], 3)
        self.assertAlmostEqual(
            account["equity"],
            b.INITIAL
            - account["feePaid"]
            - account["slipPaid"]
            - account["borrowPaid"],
        )

    def test_current_goal_after_blocked_trade_and_mark_only(self):
        account = b.initial(["X"])
        one(account, 50, 5000)
        self.assertFalse(one(account, 40, -5000, live=False))
        self.assertFalse(one(account, 38, 5000))
        self.assertEqual(account["positions"]["X"], 100)
        self.assertFalse(one(account, 45, 0, mark=True))
        self.assertEqual(account["equity"], 9500)
        self.assertEqual(account["ddPct"], 12.0)
        self.assertEqual(account["fills"], 1)

    def test_simultaneous_rebalance_and_blocked_reserve(self):
        a = b.initial(["B", "A"])
        p = {"B": 50.0, "A": 100.0}
        ok = dict.fromkeys(p, True)
        b.step(a, p, ok, dict(A=10000, B=0), minutes=60)
        frozen = b.step(a, p, dict(A=False, B=True), dict(A=0, B=-10000), minutes=60)
        self.assertEqual(frozen, [])
        self.assertEqual(a["positions"]["B"], 0.0)
        self.assertEqual(a["freeCash"], 0.0)
        orders = b.step(a, p, ok, dict(A=0, B=-10000), minutes=60)
        self.assertEqual([r["asset"] for r in orders], ["A", "B"])
        self.assertEqual(a["positions"]["A"], 0.0)
        self.assertAlmostEqual(a["equity"], abs(a["positions"]["B"]) * 50.0)
        self.assertAlmostEqual(a["freeCash"], 0.0)

    def test_margin_reset_and_insolvency_on_gap(self):
        a = b.initial(["X"])
        one(a, 100, -10000)
        (event,) = one(a, 110, -10000)
        self.assertEqual(event["action"], "BUY")
        self.assertEqual(a["marginCalls"], 1)
        self.assertAlmostEqual(a["gross"] / a["equity"], 0.9)
        self.assertFalse(one(a, 400, -10000, live=False))
        self.assertTrue(a["insolvent"])
        self.assertGreater(a["deficit"], 0)
        self.assertEqual(a["ddPct"], 100.0)
        self.assertEqual(a["equity"], 0.0)
        saved = deepcopy(a)
        self.assertFalse(one(a, 1, 10000))
        self.assertEqual(a, saved)
        for prices in ([100, 100, 201, 1], [100, 100, 201]):
            m = b.screen(
                prices, [True] * len(prices), [-10000] * len(prices), 1, minutes=60
            )
            self.assertEqual(m["netPct"], -100)
            self.assertEqual(m["ddPct"], 100)

    def test_invalid_before_mutation(self):
        a = b.initial(["A", "B"])
        snapshot = deepcopy(a)
        ok = dict(A=True, B=True)
        p = dict(A=11, B=13)
        targets = dict(A=5000, B=-5000)
        for prices, tradable, orders in (
            (p, ok, dict(A=5000, B=-5001)),
            (p, ok, dict(A=True, B=0)),
            (p, ok, {"A": 0}),
            (p, dict(ok, B=1), targets),
            (dict(p, B=float("nan")), ok, targets),
        ):
            with self.assertRaises(ValueError):
                b.step(a, prices, tradable, orders, minutes=30)
            self.assertEqual(a, snapshot)
        for field, bad in [("minutes", 0), ("fee", -1), ("slip", 10000)]:
            with self.assertRaises(ValueError):
                b.step(a, p, ok, targets, **{**dict(minutes=30), field: bad})
            self.assertEqual(a, snapshot)

    def test_screener_marks_previous_decision_only(self):
        prices = [100, 200, 220, 240]
        live = [True] * 4
        costs = dict(minutes=5, fee=0, slip=0)
        m = b.screen(prices, live, [5000, 0, -10000, 10000], 1, **costs)
        self.assertAlmostEqual(m["netPct"], 5.0)
        self.assertEqual(m["fills"], 2)
        self.assertEqual(
            m, b.screen(prices, live, [5000, 0, 10000, -10000], 1, **costs)
        )

    def test_fast_path_matches_json_replay_on_tiny_prices(self):
        rng = random.Random(875)
        for n in [50, 601]:
            prices = [5e-12 * (1 + rng.random() * 0.1) for _ in range(n)]
            goals = [
                rng.choice([-10000, -6000, 0, 0, 0, 5000, 10000]) for _ in range(n)
            ]
            tradable = [rng.random() > 0.07 for _ in range(n)]
            for costs in (dict(minutes=15), dict(minutes=1440, fee=20, slip=25)):
                account = b.initial(["X"])
                for i in range(7, n):
                    if i == 26:
                        account = json.loads(json.dumps(account, allow_nan=False))
                    b.step(
                        account,
                        {"X": prices[i]},
                        {"X": tradable[i]},
                        {"X": goals[i - 1]},
                        mark_only=i == n - 1,
                        **costs,
                    )
                summary = b.screen(prices, tradable, goals, 7, **costs)
                self.assertEqual(
                    summary,
                    dict(
                        netPct=100 * (account["equity"] / b.INITIAL - 1),
                        ddPct=account["ddPct"],
                        cycles=account["cycles"],
                        fills=account["fills"],
                    ),
                )

    def test_joint_cash_and_units_across_interleaved_orders(self):
        rng = random.Random(882)
        assets = list("ABCDEF")
        a = b.initial(assets)
        z = b.initial(assets[::-1])
        for i in range(200):
            prices = {k: rng.uniform(5, 6) for k in assets}
            orders = {k: rng.choice([-1600, 0, 1600]) for k in assets}
            live = {k: i % 21 != 0 or k != "A" for k in assets}
            cash = a["cash"] - a["shortNotional"] * 2 / 10000 / 24
            old_units = a["positions"].copy()
            trades = b.step(a, prices, live, orders, minutes=60)
            same = b.step(
                z, dict(reversed(list(prices.items()))), live, orders, minutes=60
            )
            self.assertEqual(same, trades)
            self.assertEqual(z, a)
            for row in trades:
                d = row["quantity"] * (1 if row["action"] == "BUY" else -1)
                cash -= d * row["price"] + row["fee"]
                old_units[row["asset"]] += d
            self.assertAlmostEqual(cash, a["cash"])
            self.assertAlmostEqual(
                cash + sum(prices[k] * old_units[k] for k in assets), a["equity"]
            )
            if all(live.values()):
                self.assertLessEqual(a["gross"], a["equity"] + 1e-8)
