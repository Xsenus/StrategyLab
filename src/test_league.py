"""Tournament integration tests use synthetic hourly contracts."""

from contextlib import nullcontext
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
import league
import league_recover
import league_play as play
import league_formula as formula


def market():
    t = np.arange(
        play.stamp(date(2026, 5, 1)), play.stamp(date(2027, 2, 1)), 3600, dtype=np.int64
    )
    x = 100 + np.sin(np.arange(len(t)) / 19)
    return dict(
        time=t,
        open=x,
        close=x + 0.02,
        low=x - 0.05,
        high=x + 0.06,
        volume=np.ones(len(t)),
        funding=np.zeros(len(t)),
        funding_event=np.zeros(len(t), dtype=bool),
        funding_gap=np.zeros(len(t), dtype=bool),
    )


class Accounting(unittest.TestCase):
    def test_activity_is_a_constraint_and_a_separate_capped_objective(self):
        bars = play.until(market(), date(2026, 7, 1))
        arena = play.Arena(bars, formula.propose(None, 77)["formulas"])
        rule = dict(formula=0, direction=1, level=0.1, stop=2, take=2, trail=0, hold=4)
        target = arena.score(rule)["target"]
        for n, reward in [(0, 0), (target, 0.5), (2 * target, 1), (3 * target, 1)]:
            arena.scores[0].fill(0.0)
            arena.scores[0][:n] = 0.2
            metrics = arena.score(rule)
            self.assertLess(metrics["stressDrawdownPct"], 20)
            self.assertEqual(metrics["objectives"][-1], reward)
            self.assertEqual(metrics["violation"] == 0, n >= target)

    def test_intratrade_risk_respects_barriers_and_time_of_funding(self):
        bars = market()
        for k in ("open", "close", "low", "high"):
            bars[k][:] = 100
        gene = dict(stop=4, take=3, trail=0, hold=4)
        ids = np.array([0, 12, 24, 36, 48])
        for side in (1, -1):
            bars["open"][:] = bars["high"][:] = bars["low"][:] = 100
            bad, good = ("low", "high") if side == 1 else ("high", "low")
            bars[bad][[1, 13, 25, 37, 49]] = 100 - side * np.array([2, 12, 3, 3, 2])
            bars[good][[25, 37]] = 100 + side * 5
            bars["open"][37] = 100 + side * 4
            bars["funding_event"][49] = True
            bars["funding"][49] = side * 0.001
            net, _, _, _, low, stress = play.trade(
                bars, ids, np.ones(5), side, gene, with_risk=True
            )
            fall = np.array([0.02, 0.04, 0.03, 0, 0.02])
            paid = np.array([0, 0, 0, 0, 0.001])
            fees = (2 - side * fall) * 0.0015
            np.testing.assert_allclose(low, -0.25 * (fall + fees + paid))
            np.testing.assert_allclose(stress, -0.25 * (fall + 2 * fees + paid))
            self.assertGreater(play.curve(net, low)[1], play.curve(net, net)[1])

    def test_interruption_after_freeze_rechecks_training_without_network(self):
        bars = play.until(market(), date(2026, 12, 1))
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(league.feed, "ASSETS", ("AAA",)),
            patch.object(league.feed, "load", return_value=bars),
            patch.object(league.feed, "sync_all", return_value={"AAA": "a"}) as sync,
            patch.object(league, "stamp", return_value="2026-12-28"),
            patch.object(league, "advisor", side_effect=lambda *_: nullcontext(None)),
            patch.object(play, "POPULATION", 8),
            patch.object(play, "GENERATIONS", 2),
        ):
            root = Path(tmp)
            with patch.object(play, "bout", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    league.run(root)
            sync.side_effect = AssertionError("network")
            with patch.object(play, "train", return_value={}):
                with self.assertRaisesRegex(ValueError, "REFIT"):
                    league.run(root)
            self.assertEqual(league.run(root), league.verify(root, "2026-12-28"))

    def test_funding_at_entry_ignored_exit_included_missing_always_paid(self):
        bars = market()
        for k in ("open", "close", "low", "high"):
            bars[k][:] = 100
        ids = np.array([0, 12, 24])
        bars["funding_event"][[0, 11, 12, 28]] = True
        bars["funding"][[0, 11, 12, 28]] = [0.01, 0.002, -0.008, -0.003]
        bars["funding_gap"][15] = True
        for side in (1, -1):
            gene = dict(stop=2, take=2, trail=0, hold=12)
            net, stress, paid, fees = play.trade(bars, ids, np.ones(3), side, gene)
            np.testing.assert_allclose(
                paid, np.array([-side * 0.002, -0.001, side * 0.003]) * 0.25
            )
            np.testing.assert_allclose(fees, 0.00075)
            np.testing.assert_allclose(net, paid - fees)
            np.testing.assert_allclose(stress, net - fees)
            gene["hold"] = 4
            np.testing.assert_allclose(
                play.trade(bars, ids, np.ones(3), side, gene)[2], [0, -0.00025, 0]
            )

    def test_closed_prefix_is_independent_of_validation(self):
        bars = market()
        cutoff = date(2026, 9, 1)
        ideas = formula.propose(None, 77)["formulas"]
        data = play.until(bars, cutoff)
        before = play.prefix(data)
        with patch.object(play, "POPULATION", 8), patch.object(play, "GENERATIONS", 2):
            a = play.train(data, ideas, 122)
            for k in ("open", "close", "low", "high"):
                bars[k][len(data["time"]) :] *= 3
            self.assertEqual(play.train(play.until(bars, cutoff), ideas, 122), a)
            self.assertEqual(a["trials"], 16)
            self.assertEqual(before, play.prefix(play.until(bars, cutoff)))
            self.assertEqual(play.bout(bars, cutoff, a, a)["reason"], "repeat")

    def test_champion_retains_ties_and_illiquid_challenger_cannot_replace(self):
        new, old = dict(key="a"), dict(key="b")
        for value, violation, reason in [
            (2, 0, "replace"),
            (1, 0, "defend"),
            (12, 0.5, "defend"),
        ]:
            with patch.object(
                play,
                "test_entry",
                side_effect=[
                    dict(violation=violation, score=value),
                    dict(violation=0, score=1),
                ],
            ):
                r = play.bout(None, None, new, old)
                self.assertEqual(r["reason"], reason)
                self.assertEqual(r["champion"], new if reason == "replace" else old)

    def test_calendar_uses_only_closed_months(self):
        self.assertEqual(league.cycle("2027-01-03"), date(2026, 12, 1))
        self.assertEqual(league.cycle("2027-01-04"), date(2027, 1, 1))
        self.assertEqual(league.bounds(date(2027, 1, 1), None), date(2026, 10, 1))
        with self.assertRaisesRegex(ValueError, "OVERLAP"):
            league.bounds(date(2027, 1, 1), {"until": "2027-01-01"})

    def test_two_month_replay_stale_prefix_and_daily_idempotence(self):
        bars = market()
        months = {"a": date(2026, 12, 1), "b": date(2027, 1, 1)}

        def load(root, asset, key):
            return play.until(bars, months[key])

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(league.feed, "ASSETS", ("AAA", "BBB")),
            patch.object(league.feed, "load", side_effect=load),
            patch.object(
                league.feed, "sync_all", return_value={"AAA": "a", "BBB": "a"}
            ) as sync,
            patch.object(league, "stamp", return_value="2026-12-28") as clock,
            patch.object(league, "advisor", side_effect=lambda *_: nullcontext(None)),
            patch.object(play, "POPULATION", 8),
            patch.object(play, "GENERATIONS", 2),
        ):
            root = Path(tmp)
            first = league.run(root)
            self.assertEqual(first, league.run(root))
            clock.return_value = "2026-12-29"
            nextpin = league.run(root)
            self.assertEqual(league.verify(root, clock.return_value), nextpin)
            self.assertEqual(sync.call_count, 1)
            clock.return_value = "2027-01-04"
            sync.return_value = {"AAA": "b", "BBB": "b"}
            bars["open"][4] += 0.01
            with self.assertRaisesRegex(ValueError, "REVISION"):
                league.run(root)
            bars["open"][4] -= 0.01
            second = league.run(root)
            sync.side_effect = AssertionError("network")
            self.assertEqual(league.verify(root, clock.return_value), second)
            r, _ = league.read(root / "league" / "reports" / clock.return_value)
            self.assertEqual(r["round"], 2)
            self.assertEqual(r["previous"], nextpin)
            self.assertEqual(sorted(v["rank"] for v in r["rows"].values()), [1, 2])
            # The original season never published its comparison. Recover via
            # a later alias without changing the current tournament or clock.
            key = league_recover.recover(root, "2026-12-29")
            self.assertEqual(key, league_recover.recover(root, "2026-12-28"))
            saved, digest = league.read(root / "league" / "comparisons" / "2026-12-28")
            self.assertEqual((saved["report"], digest), (first, key))
            self.assertEqual(league.run(root), second)
            bars["volume"][10] = 3
            with self.assertRaisesRegex(ValueError, "REVISION"):
                league.verify(root, clock.return_value)
