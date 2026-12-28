"""No network, native boosters, real prices, database or broker credentials."""

from copy import deepcopy
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import forward as daily
import forward_rules as rules


def candidate(score=1.0):
    return dict(
        train=dict(
            trades=120,
            netPct=20,
            stressPct=8,
            periodsPct=[2, 5, 8],
            drawdownPct=4,
            stressDrawdownPct=7,
            score=score,
        ),
        test=dict(
            trades=8, netPct=3, stressPct=1.1, drawdownPct=3, stressDrawdownPct=4
        ),
        statistics=dict(cashValid=True, pCashAdj=0.01),
    )


class Validation(unittest.TestCase):
    def test_monthly_closed_windows_and_alpha_budget(self):
        self.assertEqual(
            rules.review_window(date(2027, 1, 31)), (rules.CUT, rules.FIRST_END, 1)
        )
        self.assertEqual(
            rules.review_window(date(2027, 2, 1)),
            (date(2027, 1, 1), date(2027, 2, 1), 2),
        )
        self.assertEqual(
            rules.review_window(date(2028, 3, 1)),
            (date(2028, 2, 1), date(2028, 3, 1), 15),
        )
        self.assertLess(sum(rules.admit({}, i)[1] for i in range(1, 10000)), 0.05)
        with self.assertRaisesRegex(ValueError, "FORWARD_EARLY"):
            rules.review_window(date(2026, 12, 27))

    def test_late_reviews_preserve_resolution_and_joint_adjustment(self):
        for k in (1, 13, 14, 44, 120, 240):
            limit, n = rules.budget(k)
            self.assertLessEqual(2 / (n + 1), limit)
        self.assertEqual(rules.budget(1)[1], 4096)
        rng = np.random.default_rng(123)
        data = rng.normal(0.0001, 0.002, (5, 54))
        data[0, :] = 0.0
        n = rules.budget(14)[1]
        baseline = rules.assess(data, np.zeros(54), 23, samples=n, block=4)
        observed = rules.streamed_tests(data, 23, n, 4)
        for result, key in zip(
            observed, ("pCash", "pCashAdj", "cashValid"), strict=True
        ):
            np.testing.assert_array_equal(
                result, [row[key] for row in baseline["rows"]]
            )
        high = rules.budget(45)[1]
        self.assertGreater(
            high * 51, 2_000_000
        )  # exceeds the ordinary 50-series budget
        _, p, valid = rules.streamed_tests(
            np.array([[0.01, 0.02] * 27] * 2), 8, high, 3
        )
        self.assertTrue(valid.all())
        self.assertTrue((p <= rules.budget(45)[0]).all())

    def test_vetoes_and_capacity_use_training_rank(self):
        rows = {f"A{i}": candidate(i) for i in range(9)}
        rows["A0"]["test"]["netPct"] = 900
        rows["A8"]["statistics"]["cashValid"] = False
        rows["A7"]["test"]["stressPct"] = 0
        rows["A6"]["train"]["trades"] = 1
        chosen, limit = rules.admit(rows, 1)
        self.assertEqual(limit, 0.025)
        self.assertEqual(chosen, ["A5", "A4", "A3", "A2", "A1"])
        self.assertEqual(rows["A0"]["blocked"], ["capacity"])
        self.assertEqual(rows["A8"]["blocked"], ["confidence"])
        self.assertEqual(rows["A7"]["blocked"], ["test_stress"])
        self.assertEqual(rows["A6"]["blocked"], ["train_count"])
        self.assertEqual(rules.admit(rows, 2)[0], [])

    def test_time_and_content_prefix_are_bound(self):
        day = rules.START + daily.DAY
        bars = {key: np.ones(48) for key in ("open", "high", "low", "close", "volume")}
        bars["time"] = rules.seconds(rules.START) + np.arange(48) * 3600
        key = rules.fingerprint(bars, day)
        bars["close"][24] = 2
        self.assertEqual(rules.fingerprint(bars, day), key)
        bars["close"][23] = 2
        self.assertNotEqual(rules.fingerprint(bars, day), key)
        with self.assertRaisesRegex(ValueError, "FORWARD_BOUNDARY"):
            rules.check_bars(bars, day)
        with (
            patch.object(rules, "CUT", day),
            patch.object(daily.feed, "load", return_value=bars),
        ):
            market = daily.Market(
                None,
                {"rows": {"A": {"prefix": key}}},
                None,
                day + daily.DAY,
                {"A": "p"},
            )
            with self.assertRaisesRegex(ValueError, "TRAINING_CHANGED"):
                market("A")

    def test_blocked_zero_volume_and_no_signals(self):
        first = rules.CUT
        bars = {
            k: np.full(48, 100.0) for k in ("open", "high", "low", "close", "volume")
        }
        bars["time"] = rules.seconds(first) + np.arange(48) * 3600
        bars["volume"][12] = 0
        gene = dict(side=1, stop=1, take=2, trail=0, hold=1)
        item = dict(winner=gene, seed=3)
        output = dict(
            indices=np.arange(0, 48, 12), mask=np.ones(4, dtype=bool), atr=np.ones(4)
        )
        with patch.object(rules.evolution, "evaluate", return_value=output):
            values, fills, s = rules.simulate_period(
                bars, item, first, first + 2 * daily.DAY
            )
            self.assertEqual(len(fills), 3)
            self.assertEqual(s["exits"]["time"], 3)
            self.assertEqual(values[1], 0)
            self.assertGreater(s["netPct"], s["stressPct"])
            self.assertAlmostEqual(s["netPct"], -s["costsPct"])
            output["mask"][:] = False
            net, fills, s = rules.simulate_period(
                bars, item, first, first + 2 * daily.DAY
            )
            self.assertEqual(s["trades"], 0)
            self.assertEqual(s["costsPct"], 0)
            self.assertEqual(fills, {})
            self.assertTrue(np.all(net == 0))

    def test_monte_carlo_all_candidates_including_no_trade(self):
        plan = dict(rows={a: {"train": candidate()["train"]} for a in ("BTC", "ETH")})
        values = [
            (np.zeros(54), {}, candidate()["test"]),
            (np.linspace(-0.015, 0.016, 54), {}, candidate()["test"]),
        ]
        with patch.object(rules, "simulate_period", side_effect=values):
            r = rules.review(plan, rules.CUT, rules.FIRST_END, 1, lambda _: None)
        self.assertEqual(r["approved"], [])
        self.assertFalse(r["rows"]["BTC"]["statistics"]["cashValid"])
        for row in r["rows"].values():
            mc = row["statistics"]
            self.assertGreaterEqual(mc["pCashAdj"], mc["pCash"])


class Journal(unittest.TestCase):
    def test_fills_only_after_activation_and_before_expiry(self):
        d = date(2027, 1, 18)
        a = d + daily.DAY
        b = a + daily.DAY
        plan = {"rows": {"BTC": {"key": "x"}}}
        initial = daily.settle(plan, None, d, None)
        initial["schedule"] = [
            {"from": a.isoformat(), "expires": b.isoformat(), "assets": ["BTC"]}
        ]
        events = {rules.seconds(t): dict(net=0.05) for t in (d, a, b)}
        with patch.object(rules, "simulate_period", return_value=(None, events, None)):
            account = daily.settle(plan, initial, b + daily.DAY, lambda _: None)
            self.assertEqual(account["equity"], 10100)
            self.assertEqual(account["count"], 1)
            self.assertEqual(account["fills"][0]["time"], rules.seconds(a))
            self.assertEqual(account["fills"][0]["pnl"], 100)
            replay = daily.settle(plan, account, b + daily.DAY, None)
            self.assertEqual(replay["fills"], [])
            self.assertEqual(account["equity"], replay["equity"])
            self.assertEqual(initial["count"], 0)

    def test_simultaneous_sleeves_and_persistent_drawdown_stop(self):
        d = date(2027, 2, 3)
        plan = {"rows": {a: {"key": a} for a in "AB"}}
        initial = daily.settle(plan, None, d, None)
        initial["schedule"] = [
            {"from": d.isoformat(), "expires": "2027-03-03", "assets": ["A", "B"]}
        ]
        events = {rules.seconds(d) + i * 43200: dict(net=-0.25) for i in range(2)}
        with patch.object(rules, "simulate_period", return_value=(None, events, None)):
            account = daily.settle(plan, initial, d + daily.DAY, lambda _: None)
        self.assertEqual(account["equity"], 9000)
        self.assertEqual(account["count"], 2)
        self.assertTrue(account["halted"])
        self.assertEqual(
            daily.settle(plan, account, d + 2 * daily.DAY, None)["count"], 2
        )

    def test_daily_review_before_trading_and_replay_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = dict(config=rules.CONFIG, versions={}, rows={})
            review = dict(number=1, approved=[])
            with (
                patch.object(daily.feed, "sync_all", return_value={}) as sync,
                patch.object(rules, "fit", return_value=plan),
                patch.object(rules, "validate"),
                patch.object(
                    rules, "review", side_effect=lambda *args: deepcopy(review)
                ) as check,
                patch.object(daily, "stamp", return_value="2026-12-28") as clock,
            ):
                pin = daily.run(root)
                self.assertEqual(sync.call_args_list[0].args[1], "2026-12-01")
                self.assertEqual(sync.call_args_list[1].args[1], "2026-12-28")
                self.assertEqual(daily.run(root), pin)
                sync.side_effect = AssertionError("no network")
                self.assertEqual(daily.verify(root, clock.return_value, True), pin)
                clock.return_value = "2026-12-29"
                second = daily.run(root)
                self.assertEqual(daily.verify(root, clock.return_value), second)
                self.assertEqual(check.call_count, 2)
                p = root / "forward" / "reports"
                today, _ = daily.read(p / clock.return_value)
                self.assertEqual(today["previous"], pin)
                self.assertEqual(today["review"]["effective"], "2026-12-29")
                self.assertEqual(today["review"]["expires"], "2027-02-03")
                self.assertEqual(today["paper"]["count"], 0)
                (p / "2026-12-28" / "report.json").write_bytes(b"{}")
                with self.assertRaisesRegex(ValueError, "FORWARD_HASH"):
                    daily.run(root)

    def test_snapshot_replay_rejects_revisions(self):
        day = rules.START + daily.DAY
        bars = {k: np.ones(48) for k in ("open", "high", "low", "close", "volume")}
        bars["time"] = rules.seconds(rules.START) + np.arange(48) * 3600
        prefix = rules.fingerprint(bars, day)
        old = {"observed": {"A": dict(until=day.isoformat(), prefix="bad")}}
        with (
            patch.object(rules, "CUT", day),
            patch.object(daily.feed, "load", return_value=bars),
        ):
            market = daily.Market(
                None,
                {"rows": {"A": {"prefix": prefix}}},
                old,
                day + daily.DAY,
                {"A": "p"},
            )
            with self.assertRaisesRegex(ValueError, "HISTORY_CHANGED"):
                market("A")
