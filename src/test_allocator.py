"""Offline end-to-end tests on synthetic markets. Never touch a real journal."""

from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import allocator as app
import pm_book as book
import pm_research as research

DAY = "2026-12-28"


def candles(n=260):
    first = date.fromisoformat(DAY) - timedelta(days=260)
    rng = np.random.default_rng(901)
    closes = np.exp(rng.normal(0.001, 0.02, (n, 50)).cumsum(axis=0)) * 100
    return {
        f"X{i:02}": [
            dict(
                time_utc=(first + timedelta(days=j)).isoformat() + "T00:00:00Z",
                close=str(closes[j, i]),
                volume=str(10000 + i * 100 + j % 5),
                tradable="true",
            )
            for j in range(n)
        ]
        for i in range(50)
    }


def draft(*_):
    return json.dumps(
        [
            ["mean", "mom5", "trend20"],
            ["min", "vol30", "draw20"],
            ["sub", "flow5", "trend50"],
        ]
    )


class Portfolio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.market = candles()
        cls.tape = book.Tape(cls.market, DAY)

    def test_daily_not_weekly_prior_closes_with_actual_fees(self):
        tape = deepcopy(self.tape)
        tape.relative[:] = 1
        tape.relative[201, 0] = 3
        signals = np.zeros_like(tape.close)
        signals[200, 0] = 0.5
        signals[201, 1] = 0.5
        signals[202, 0] = 0.5
        summary, path = book.simulate(tape, signals, 201, 204)
        self.assertAlmostEqual(path[0], 1 / (1 + 0.5 * book.COST) - 1)
        self.assertTrue((path < 0).all())
        self.assertEqual(summary["fills"], 5)
        self.assertAlmostEqual(summary["netPct"], -summary["costs"] / 100)
        tape.live[201, 0] = False
        failed, series = book.simulate(tape, signals, 201, 203)
        self.assertEqual(failed["blocked"], 1)
        self.assertEqual(series[0], 0)
        self.assertEqual(failed["fills"], 1)

    def test_post_cost_caps_and_no_phantom_rebalancing(self):
        tape = deepcopy(self.tape)
        tape.relative[:] = 1
        targets = np.zeros_like(tape.close)
        targets[:, :5] = 0.10
        summary, _ = book.simulate(tape, targets, 100, 190)
        self.assertEqual(summary["fills"], 5)
        amounts, cash, *_ = book.settle(
            np.zeros(50), book.BASE, tape.live[0], targets[0]
        )
        self.assertAlmostEqual(amounts[0] / (cash + amounts.sum()), 0.10)

    def test_turnover_ranks_and_price_gate_are_causal(self):
        data = deepcopy(self.market)
        for row in data["X00"][-89:]:
            row.update(volume="9999999", close="5000")
        next_tape = book.Tape(data, DAY)
        scores = np.ones_like(self.tape.close)
        self.assertTrue(
            np.array_equal(
                self.tape.signals(scores)[:171], next_tape.signals(scores)[:171]
            )
        )
        self.assertFalse(self.tape.liquid[-1, 0])
        self.assertTrue(next_tape.liquid[-1, 0])
        data["X00"].pop()
        with self.assertRaises(ValueError):
            book.Tape(data, DAY)

    def test_fills_on_next_close_and_no_fabricated_trades_on_missed_days(self):
        state = dict(**book.fresh(), pending={"X01": 0.10}, last=self.tape.dates[-4])
        advanced = book.accrue(self.tape, state)
        self.assertEqual(advanced["fills"], 1)
        self.assertEqual(advanced["steps"], 3)
        self.assertEqual(advanced["events"][0]["day"], self.tape.dates[-3])
        self.assertAlmostEqual(advanced["cash"], 9000 / (1 + 0.10 * book.COST))
        self.assertAlmostEqual(
            advanced["holdings"]["X01"],
            1000
            / (1 + 0.10 * book.COST)
            * self.tape.close[-1, 1]
            / self.tape.close[-3, 1],
        )
        self.assertEqual(state["fills"], 0)
        with self.assertRaises(ValueError):
            book.accrue(self.tape, dict(state, pending={"X01": 1.1}))

    def test_drawdown_closes_next_day_and_freezes_target(self):
        tape = deepcopy(self.tape)
        tape.relative[-2, 0] = 0.5
        tape.relative[-1, 0] = 1
        state = {
            **book.fresh(),
            "holdings": {"X00": 2500.0},
            "cash": 7500.0,
            "pending": {},
            "last": tape.dates[-3],
        }
        tape.live[-2, 0] = False
        result = book.accrue(tape, state)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["blocked"], 1)
        self.assertEqual(result["holdings"], {})
        self.assertAlmostEqual(result["cash"], 8750 - 1250 * book.COST)

    def test_correlation_diversification_gates_and_caps(self):
        rng = np.random.default_rng(4)
        paths = {k: rng.normal(size=90) for k in "abcd"}
        paths["b"] = -paths["a"]
        rows = [dict(key=k, passed=k != "c", research=True) for k in paths]
        targets = {k: np.array([[0.8, 0.2] + [0.0] * 48]) for k in paths}

        def play(policy, shadow=False):
            return book.allocate(
                self.tape,
                rows,
                paths,
                targets,
                dict(ceiling=0.5),
                policy,
                book.fresh(),
                shadow=shadow,
            )

        self.assertEqual(play("cash")["pending"], {})
        control = play("broad")
        self.assertEqual(control["budget"], 0.5)
        self.assertEqual(control["refused"], ["b"])
        self.assertEqual(list(control["weights"]), ["a", "d"])
        self.assertIn("c", play("balanced", True)["weights"])
        self.assertAlmostEqual(max(control["pending"].values()), 0.10)
        self.assertAlmostEqual(
            sum(control["weights"].values()), sum(control["pending"].values())
        )

    def test_memory_drops_losers_keeps_parents_and_expires(self):
        rows = [
            dict(tree=["mean", "mom5", "trend20"], fit=-1),
            dict(tree=["sub", "mom20", "vol30"], fit=3),
        ]
        prior = dict(memory=research.remember(None, DAY, rows))
        plan = research.plan(prior, 31, draft)
        self.assertEqual(plan["used"], 2)
        self.assertEqual(plan["excluded"], 1)
        self.assertIn(rows[1]["tree"], plan["starters"])
        self.assertNotIn(rows[0]["tree"], plan["starters"])
        for i in range(7):
            prior = dict(memory=research.remember(prior, str(i), []))
        self.assertEqual(research.recall(prior), ([], {}, []))

    def test_model_and_algorithmic_starters_cannot_cancel(self):
        zero = ["sub", "mom5", "mom5"]
        valid = ["sub", "mom20", "mom5"]
        request = research.plan(
            None,
            date(2027, 1, 18).toordinal(),
            lambda *_: json.dumps([zero, valid, zero]),
        )
        self.assertEqual(request["used"], 1)
        self.assertTrue(all(research.gp.viable(t) for t in request["starters"]))
        selected = research.gp.evolve(lambda _: 0, 72, [zero, valid])
        self.assertEqual(selected[0], valid)
        self.assertEqual(len(selected), 48)
        self.assertNotIn(zero, selected)

    def test_malformed_output_cannot_become_an_order(self):
        for complete in (None, lambda *_: "malformed", lambda *_: '["x","y","z"]'):
            selection = research.plan(None, 31, complete)
            self.assertEqual(selection["mode"], "fallback")
            manager = research.decide(
                complete,
                self.tape.regime(),
                dict(passed=0, profitable=0),
                [],
                book.fresh(),
                31,
            )
            self.assertEqual(manager["policy"], "cash")

    def test_train_has_no_access_to_last_90_days(self):
        plan = research.plan(None, 56, None)
        other = deepcopy(self.tape)
        other.close[-90:] = 999
        other.relative[-90:] = 0.1
        other.volume[-90:] = 0
        self.assertEqual(
            research.search(other, None, plan), research.search(self.tape, None, plan)
        )


class Journal(unittest.TestCase):
    def test_restart_day_two_full_replay_and_damage(self):
        tomorrow = "2026-12-29"
        day = [DAY]
        series = {DAY: candles(), tomorrow: candles(261)}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(app, "stamp", side_effect=lambda: day[0]),
            patch.object(app.market, "sync", side_effect=lambda root, d, assets: d),
            patch.object(app.market, "load", side_effect=lambda root, d: series[d]),
        ):
            root = Path(tmp)
            first, key = app.run(root, False)
            self.assertEqual(len(first["rows"]), 48)
            self.assertEqual(first["paper"]["fills"], 0)
            self.assertEqual(first["summary"]["samples"], 2000)
            self.assertEqual(key, app.run(root, False)[1])
            day[0] = tomorrow
            item = series[tomorrow]["X03"][101]
            old = item["close"]
            item["close"] = "55"
            with self.assertRaisesRegex(ValueError, "PM_HISTORY_CHANGED"):
                app.run(root, False)
            item["close"] = old
            second, receipt = app.run(root, False)
            self.assertEqual(second["previous"], key)
            self.assertEqual(second["memory"]["attempts"], 96)
            self.assertEqual(second["paper"]["steps"], 1)
            self.assertEqual(second["shadow"]["fills"], len(first["shadow"]["pending"]))
            past = {research.key(t) for t in first["memory"]["sessions"][0]["failures"]}
            self.assertFalse(past.intersection(row["key"] for row in second["rows"]))
            self.assertEqual(app.verify(root, tomorrow), receipt)
            with self.assertRaisesRegex(ValueError, "PM_CHAIN"):
                app.chain(root / "allocator", [tomorrow])
            (root / "allocator" / "reports" / DAY / "report.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "PM_DIGEST"):
                app.verify(root, tomorrow)
