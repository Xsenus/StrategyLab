"""End-to-end exercises on synthetic data with no external models or downloads."""

from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest
import numpy as np

import team
import team_grid as grid
import team_roles as roles
import team_study as study


def history():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    data = []
    for i in range(grid.WARM + 288 * 2):
        timestamp = (
            (first + timedelta(minutes=i * 5)).isoformat().replace("+00:00", "Z")
        )
        data.append(
            dict(
                time_utc=timestamp,
                close=str(1000 + i * 0.005),
                mark=1000 + i * 0.006,
                funding=0.0001 if i % 96 == 0 else 0.0,
            )
        )
    return data


def fake():
    n = grid.FIRST + 150
    path = np.full(n, 0.001)
    series = dict(
        net=path,
        fee=path,
        slip=path,
        funding=path,
        adverse=path,
        intrabar=np.zeros((n, grid.HORIZON + 1)),
        liquidated=np.zeros(n, dtype=bool),
        active=np.ones(n, dtype=bool),
    )
    mock = SimpleNamespace(
        factors=np.full((5, 4, n), -0.9),
        basis=np.ones(n),
        cut=n - 90,
        prob={leg: {k: np.ones(n) for k in grid.MODEL} for leg in grid.LEGS},
        payoffs={
            leg: [{k: v.copy() for k, v in series.items()} for _ in range(2)]
            for leg in grid.LEGS
        },
        prices=np.arange(n + 1) + 100,
        calendar=list(range(n)),
        last="final",
        n=n,
        bars=12,
        metrics=lambda: {},
    )
    return mock


class Grid(unittest.TestCase):
    def test_only_fully_closed_bars_including_previous_utc_day(self):
        data = history()
        ids, x, f, b = grid.features(data, data)
        self.assertEqual(ids[0], grid.WARM)
        self.assertEqual(len(ids), 11)
        self.assertAlmostEqual(x[1, 16], x[0, 16])
        self.assertNotEqual(x[1, 0], x[0, 0])
        for row in data[ids[2] :]:
            row.update(close="100000", mark=70000.0, funding=0.01)
        ids2, x2, f2, b2 = grid.features(data, data)
        np.testing.assert_array_equal(ids, ids2)
        np.testing.assert_array_equal(x[:3], x2[:3])
        np.testing.assert_array_equal(f[:, :, :3], f2[:, :, :3])
        np.testing.assert_array_equal(b[:3], b2[:3])
        self.assertNotEqual(b[3], b2[3])
        data[-1]["time_utc"] = data[-2]["time_utc"]
        with self.assertRaisesRegex(ValueError, "TEAM_GRID"):
            grid.features(data, data)

    def test_deterministic_grids_deduplicate_and_exclude(self):
        first = grid.generate(2, "trend")
        self.assertEqual(len({r.key for r in first}), 3072)
        previous = {r.key for r in first[:500]}
        other = grid.generate(2, "trend", previous)
        self.assertFalse(previous.intersection(r.key for r in other))
        self.assertEqual(other, grid.generate(2, "trend", previous))
        self.assertEqual({r.leg for r in other}, set(grid.LEGS))
        self.assertEqual({r.model for r in other}, set(grid.MODEL))

    def test_parallel_and_serial_match_and_no_last_label_enters_fit(self):
        m = fake()
        rules = grid.generate(7, "trend", budget=384)
        reference = grid.search(m, rules, "stable", 5, 1)
        self.assertGreater(reference[0]["passed"], 0)
        for normal, stress in m.payoffs.values():
            for scenario in (normal, stress):
                scenario["net"][m.cut - 1 :] = -1.0
                scenario["liquidated"][m.cut - 1 :] = True
        self.assertEqual(reference, grid.search(m, rules, "stable", 5, 3))

    def test_intrabar_limits_and_stress_can_veto_positive_returns(self):
        m = fake()
        r = grid.Rule("short", "trend", (1, 2, 1, 2, 0), 0.20, "mean", 0.3)

        def accepted():
            return grid.evaluate([r], m, slice(grid.FIRST, m.cut - 1), "risk", 5)[0][0]

        self.assertTrue(accepted())
        m.payoffs["short"][1]["adverse"][grid.FIRST] = 0.08
        self.assertFalse(accepted())
        m.payoffs["short"][1]["adverse"][grid.FIRST] = 0.001
        m.payoffs["short"][0]["liquidated"][grid.FIRST] = True
        self.assertFalse(accepted())
        m.payoffs["short"][0]["liquidated"][:] = False
        m.prob["short"]["mean"][:] = 0.1
        self.assertFalse(accepted())

    def test_fully_lost_equity_does_not_resurrect(self):
        ret, dd = grid.curve(np.array([0.01, -1, 0.10]), np.array([0.0, 1.0, 0.0]))
        self.assertEqual(ret, -100)
        self.assertEqual(dd, 100)


class Workflow(unittest.TestCase):
    def test_all_roles_replay_and_monitor_training_memory_only(self):
        decisions = iter(["basis", "risk", "double", "strict", "both"])
        agents = roles.Council(None, 72, lambda *_: next(decisions))
        plan = agents.strategy()
        ok = dict(
            eligible=True,
            leg="short",
            train=dict(netPct=5.0, stressPct=4.0, stressDrawdownPct=2.0, trades=34),
        )
        leaders = {a: [ok] for a in ("BTC", "ETH")}
        self.assertEqual(agents.manage(leaders), dict(BTC=0.5, ETH=0.5))
        repeated = roles.Council(None, 72, None, replay=agents.log)
        self.assertEqual(plan, repeated.strategy())
        self.assertEqual(repeated.manage(leaders), dict(BTC=0.5, ETH=0.5))
        self.assertEqual(agents.log, repeated.log)
        self.assertEqual(len(agents.log), 5)
        past = agents.remember("2026-12-28", plan, {"BTC": dict(tested=32, passed=2)})
        self.assertEqual(past["topics"]["basis"]["passed"], 2)
        fallback = roles.Council({"memory": past}, 73, lambda *_: "garbage")
        fallback.strategy()
        self.assertEqual(fallback.manage(leaders), {})
        self.assertTrue(all(item["mode"] == "fallback" for item in fallback.log))

    def test_disallowed_selection_cannot_spend(self):
        agents = roles.Council(None, 74, lambda *_: "both")
        agents.strategy()
        self.assertEqual(agents.manage({"BTC": [dict(eligible=False)], "ETH": []}), {})
        self.assertEqual(agents.log[-1]["options"], ["cash"])

    def test_two_days_cash_and_portfolio_chain_replay(self):
        market = fake()
        for normal, stress in market.payoffs.values():
            for side in [normal, stress]:
                side["net"][-90:] = np.linspace(0.0001, 0.001, 90)

        def serve(prompt, grammar, seed):
            return "both" if '"both"' in grammar else "unknown"

        from contextlib import nullcontext

        other = fake()
        # Each asset loses 4% in a different five-minute slot. The other
        # asset gains 1% then, so equal weights lose 1.5% at each trough.
        for one, second in zip(market.payoffs.values(), other.payoffs.values()):
            one[0]["intrabar"][market.cut, [12, 36]] = [-0.04, 0.01]
            second[0]["intrabar"][other.cut, [12, 36]] = [0.01, -0.04]
        real_generate = grid.generate
        start = ["2026-12-28"]
        pins = {a: ["a", "b"] for a in ("BTC", "ETH")}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(team, "stamp", side_effect=lambda: start[0]),
            patch.object(study, "snapshots", return_value=pins),
            patch.object(study.spot_market, "load", return_value=[]),
            patch.object(study.futures, "load", return_value=[]),
            patch.object(study, "Market", side_effect=[market, other] * 4),
            patch.object(team.ai, "advisor", side_effect=lambda *_: nullcontext(serve)),
            patch.object(
                grid,
                "generate",
                side_effect=lambda seed, theme, banned: real_generate(
                    seed, theme, banned, 96
                ),
            ),
        ):
            root = Path(tmp)
            first, pin = team.run(root, 3)
            self.assertEqual(team.run(root, 1)[1], pin)
            self.assertEqual(
                first["study"]["decision"]["weights"], dict(BTC=0.5, ETH=0.5)
            )
            self.assertAlmostEqual(first["study"]["decision"]["drawdownPct"], 1.5)
            self.assertEqual(team.verify(root, start[0], 1), pin)
            start[0] = "2026-12-29"
            second, key = team.run(root, 2)
            self.assertEqual(second["previous"], pin)
            self.assertEqual(second["memory"]["days"], 2)
            self.assertEqual(second["memory"]["trials"], 384)
            self.assertEqual(team.verify(root, start[0], 1), key)
            (root / "team" / "reports" / first["day"] / "report.json").write_bytes(
                b"{}"
            )
            with self.assertRaisesRegex(ValueError, "TEAM_HASH"):
                team.run(root, 3)
