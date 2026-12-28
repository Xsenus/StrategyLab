"""Offline regression tests. No registry, live markets, scheduler or model required."""

from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import random

import director as app
import director_ai as ai
import director_lab as lab
import director_paper as paper
from director_rules import spawn

TODAY = "2026-12-28"


def candles(end=TODAY, n=61):
    base = date.fromisoformat(end) - n * timedelta(days=1)
    return {
        a: [
            dict(
                time_utc=(base + timedelta(days=i)).isoformat() + "T00:00:00Z",
                close=str(10000 + i * (j + 1)),
                tradable="true",
            )
            for i in range(n)
        ]
        for j, a in enumerate(lab.ASSETS)
    }


def row(i):
    gene = spawn(random.Random(i), "rotation", lab.ASSETS)
    return dict(key=lab.identity(gene), gene=gene, eligible=True, name="Rotation")


def trained():
    return dict(
        summary=dict(
            active=0,
            profitable=0,
            robust=0,
            trials=72,
            highRisk=0,
            idle=10,
            losses=8,
            fragile=1,
        ),
        windows=[dict(front=[row(1)])],
    )


class PaperTests(unittest.TestCase):
    def test_warmup_lag_and_batch_equivalence(self):
        state = paper.advance(None, candles(), [row(1)], TODAY)
        self.assertEqual(state["account"]["fills"], 0)
        path = candles("2027-01-02", 5)
        fast = paper.advance(state, path, [], "2027-01-02")
        slow = state
        for j in range(5):
            end = (date.fromisoformat(TODAY) + timedelta(days=j + 1)).isoformat()
            slow = paper.advance(slow, {a: [v[j]] for a, v in path.items()}, [], end)
        self.assertEqual(fast, slow)
        self.assertEqual(fast["equal"]["fills"], len(lab.ASSETS))
        self.assertEqual(state["steps"], 0)
        with self.assertRaisesRegex(ValueError, "DIRECTOR_ORDER"):
            paper.advance(state, path, [], TODAY)
        path["BTC"].pop()
        with self.assertRaisesRegex(ValueError, "DIRECTOR_GRID"):
            paper.advance(state, path, [], "2027-01-02")

    def test_only_subsequent_closes_can_promote_a_shadow_and_account_survives(self):
        front = [row(2), row(3)]
        state = paper.advance(None, candles(), front, TODAY)
        old, new = [r["key"] for r in front]
        self.assertNotEqual(old, new)
        state.update(age=10, steps=10, equity=[10000.0] * 10 + [9800.0])
        state["account"]["equity"] = 9800.0
        challenger = state["pool"][new]
        challenger["equity"] = [10000.0] * 9 + [10200.0]
        challenger["account"]["fills"] = 2
        self.assertEqual(paper.pick(state), (old, "hold"))
        challenger["equity"].append(10100.0)
        before = deepcopy(state["account"])
        self.assertEqual(paper.pick(state), (new, "lagging"))
        paper.select(state, *paper.pick(state), TODAY)
        self.assertEqual(state["account"], before)
        self.assertEqual(state["banned"][old], 30)
        self.assertEqual(state["active"], new)
        self.assertEqual(state["pending"], challenger["pending"])
        self.assertEqual(state["age"], 0)

    def test_new_incumbent_can_fall_back_to_a_mature_shadow_at_the_risk_limit(self):
        state = paper.advance(None, candles(), [row(1), row(4)], TODAY)
        backup = row(4)["key"]
        slot = state["pool"][backup]
        slot["equity"] = [10000.0] * 10 + [10100.0]
        slot["account"]["fills"] = 1
        state.update(age=1, equity=[10000.0, 9050.0])
        self.assertEqual(paper.pick(state)[1], "hold")
        state["equity"][-1] = 9000.0
        self.assertEqual(paper.pick(state), (backup, "drawdown"))

    def test_acute_drawdown_means_cash_without_mature_backup(self):
        state = paper.advance(None, candles(), [row(5)], TODAY)
        state.update(age=1, equity=[10000.0, 9000.0])
        paper.select(state, *paper.pick(state), TODAY)
        self.assertEqual(state["reason"], "drawdown")
        self.assertIsNone(state["active"])
        self.assertFalse(any(state["pending"].values()))
        state["account"]["insolvent"] = True
        self.assertEqual(paper.pick(state), (None, "insolvent"))

    def test_no_instant_entry_after_flat_start_and_no_lookahead(self):
        state = paper.advance(None, candles(), [], TODAY)
        later = paper.advance(state, candles("2026-12-29", 1), [row(4)], "2026-12-29")
        self.assertIsNone(later["active"])
        self.assertEqual(later["account"]["fills"], 0)
        self.assertEqual(later["pool"][row(4)["key"]]["account"]["fills"], 0)
        with self.assertRaises(ValueError):
            paper.advance(None, candles("2026-08-02"), [row(4)], "2026-08-02")

    def test_drawdown_limits_and_observed_inactivity(self):
        state = paper.advance(None, candles(), [row(1), row(4)], TODAY)
        alt = state["pool"][row(4)["key"]]
        alt["equity"] = [10000.0] * 10 + [10025.0]
        alt["account"]["fills"] = 2
        state.update(age=20, equity=[10000.0] * 21)
        self.assertEqual(paper.pick(state)[1], "inactive")
        state["banned"][row(4)["key"]] = 30
        self.assertEqual(paper.pick(state)[1], "hold")

    def test_model_cannot_set_sizes_or_select_an_unobserved_issue(self):
        plan = ai.planning(lambda *_: "wide_costs", None, 1)
        self.assertEqual(plan["population"] * plan["generations"], 72)
        self.assertEqual(plan["mode"], "model")
        bad = ai.planning(lambda *_: "malformed", None, 1)
        self.assertEqual(bad["mode"], "fallback")
        critique = ai.review(lambda *_: "highRisk", trained()["summary"], 1)
        self.assertEqual(critique["choice"], "idle")
        self.assertEqual(critique["mode"], "fallback")
        context = dict(review=critique, study=trained())
        self.assertEqual(ai.planning(None, context, 2)["profile"], "wide")

    def test_rare_rejection_cannot_drive_the_whole_next_day(self):
        stats = dict(trained()["summary"], idle=1, losses=16, fragile=7)
        result = ai.review(lambda *_: "idle", stats, 7)
        self.assertEqual(result["choice"], "losses")
        self.assertNotIn("idle", result["options"])

    def test_walk_freezes_selection_before_unseen_closes(self):
        segment = candles("2026-12-01", 334)
        cfg = dict(seed=100, population=12, generations=1, objective="costs")
        baseline = lab.window({"recent": segment}, cfg, 2)
        segment["BTC"][-1]["close"] = "30000"
        changed = lab.window({"recent": segment}, cfg, 2)
        self.assertEqual(baseline["result"], changed["result"])
        self.assertNotEqual(baseline["test"]["equal"], changed["test"]["equal"])

    def test_report_once_replay_without_network_or_ai_and_refuse_changes(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(app.history, "sync", return_value="1" * 64),
            patch.object(app.history, "load", return_value={}),
            patch.object(lab, "study", return_value=trained()),
            patch.object(app, "stamp", return_value=TODAY),
            patch.object(paper, "fetch", return_value=candles()) as fetch,
        ):
            root = Path(tmp)
            report, key = app.run(root, enabled=False)
            self.assertEqual(app.run(root, enabled=False), (report, key))
            self.assertEqual(app.verify(root, TODAY), key)
            fetch.assert_called_once()
            with (
                patch.object(app, "stamp", return_value="2026-12-29"),
                patch.object(paper, "fetch", return_value=candles("2026-12-29", 1)),
            ):
                second, other = app.run(root, enabled=False)
                self.assertEqual(second["previous"], key)
                self.assertEqual(app.verify(root, "2026-12-29"), other)
            day = root / "director" / "reports" / TODAY
            (day / "brief.md").write_bytes(b"broken")
            with self.assertRaisesRegex(ValueError, "DIRECTOR_REPLAY"):
                app.verify(root, TODAY)
            (day / "report.json").write_bytes(b"{}")
            with self.assertRaises(ValueError):
                app.verify(root, "2026-12-29")
