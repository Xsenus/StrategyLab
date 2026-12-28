"""Synthetic checks of risk controls, evolution and equal-budget comparison."""

import json
from random import Random
import unittest

import capital_genes as genes
import intraday_genes as base


def idle(*_):
    return dict(netPct=0, stressPct=0, ddPct=0, cycles=0, fills=0)


def measures(family, period, mode, size, stop, vol):
    cycles = (len(family) + len(mode) + period) % 6
    return dict(
        netPct=size / 1000,
        stressPct=(size - vol) / 1000,
        ddPct=stop / 100,
        cycles=cycles,
        fills=1 + 2 * cycles,
    )


class Sizing(unittest.TestCase):
    def test_full_weight_matches_signal_and_does_not_initialize_before_start(self):
        prices = [100, 50, 100, 90, 82, 73, 71, 62]
        live = [True] * len(prices)
        signals = bytes([1, 1, 0, 1, 1, 1, 0, 1])
        self.assertEqual(
            genes.size_targets(prices, live, signals, 10000, 0, 0),
            [10000 * b for b in signals],
        )
        self.assertEqual(
            genes.size_targets(prices, live, signals, 7500, 1000, 0, start=4),
            [0, 0, 0, 0, 7500, 0, 0, 7500],
        )
        self.assertEqual(
            genes.size_targets(prices, live, signals, 5000, 500, 0, start=8), [0] * 8
        )

    def test_trailing_stop_at_peak_boundary_requires_low_signal_to_rearm(self):
        prices = [90.1, 110.1, 108.3, 107.898, 110, 120, 122, 122, 105, 139]
        live = [True] * len(prices)
        live[5] = False
        signals = bytes([1, 1, 1, 1, 1, 0, 1, 0, 1, 1])
        self.assertEqual(
            genes.size_targets(prices, live, signals, 2500, 200, 0),
            [2500] * 3 + [0] * 5 + [2500] * 2,
        )

    def test_volatility_warms_on_past_only_and_never_resizes_an_open_episode(self):
        prices = [100 * 1.01**i for i in range(21)] + [220] * 23
        live = [True] * len(prices)
        signals = bytearray([1]) * len(prices)
        signals[-2] = 0
        target = genes.size_targets(prices, live, signals, 7500, 0, 50)
        self.assertEqual(target, [0] * 20 + [3750] * 22 + [0, 7500])
        self.assertEqual(
            genes.size_targets(prices, live, signals, 7500, 0, 50, start=20), target
        )
        # Starting during the shock uses the history, not the previous decision.
        later = genes.size_targets(prices, live, signals, 7500, 0, 50, start=21)
        self.assertLess(later[21], 3750)
        self.assertEqual(later[21], later[-3])
        for n in range(len(prices) + 1):
            self.assertEqual(
                genes.size_targets(prices[:n], live[:n], signals[:n], 7500, 0, 50),
                target[:n],
            )

    def test_gap_side_effects_and_fresh_volatility_window(self):
        prices = [100] * 43
        live = [True] * 43
        live[21] = False
        signals = bytes([1]) * len(prices)
        self.assertEqual(
            genes.size_targets(prices, live, signals, 5000, 0, 150),
            [0] * 20 + [5000] + [0] * 21 + [5000],
        )
        self.assertEqual(
            genes.size_targets(prices, live, signals, 5000, 0, 0),
            [5000] * 21 + [0] + [5000] * 21,
        )

    def test_bad_configuration_and_nonbinary_input(self):
        for risk in [
            (0, 0, 0),
            (2500, True, 0),
            (2500, 0, 1),
            (2500.0, 0, 0),
            (7500, 150, 0),
        ]:
            with self.subTest(risk=risk), self.assertRaises(ValueError):
                genes.size_targets([1], [True], bytes([1]), *risk)
        for args in [
            ([1], [1], [1]),
            ([1], [True], [2]),
            ([1], [True], []),
            ([0], [True], [1]),
            ([float("nan")], [True], [1]),
            ([float("inf")], [False], [1]),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                genes.size_targets(*args, 2500, 0, 0)
        for start in [-1, True, 2]:
            with self.assertRaises(ValueError):
                genes.size_targets([1], [True], [1], 2500, 0, 0, start=start)


class CapitalSearch(unittest.TestCase):
    def test_extra_penalty_only_for_zero_fills(self):
        self.assertEqual(genes.utility(idle()), -170)
        self.assertEqual(genes.utility(dict(idle(), fills=1)), -20)
        loss = dict(netPct=-100, stressPct=-100, ddPct=100, cycles=1, fills=2)
        self.assertEqual(genes.utility(loss), -165)

        def mostly_idle(*candidate):
            return loss if candidate[3] == 2500 else idle()

        result = genes.optimize(mostly_idle, 7321)
        for arm in ("candidates", "randomCandidates"):
            records = result[arm]
            self.assertTrue(any(r["metrics"]["fills"] == 0 for r in records))
            for r in records:
                self.assertEqual(
                    r["inactivityPenalty"], 0 if r["metrics"]["fills"] else 150
                )
                self.assertEqual(r["score"], genes.utility(r["metrics"]))
        self.assertTrue(all(r["metrics"]["fills"] == 2 for r in result["pareto"]))
        self.assertEqual(result["score"], -165)
        self.assertEqual(result["randomScore"], -165)

    def test_equal_budget_reproducibility_and_replay(self):
        for p, g, k in [(4, 2, 2), (5, 3, 2), (8, 6, 3)]:
            calls = []

            def score(*candidate):
                calls.append(candidate)
                return measures(*candidate)

            run = genes.optimize(score, 314, p, g, k)
            expected = k * (1 + g * (p - 1))
            self.assertEqual(len(calls), 2 * expected)
            self.assertEqual(run["evaluated"], expected)
            self.assertEqual(run["randomEvaluated"], expected)
            self.assertEqual(run, genes.optimize(measures, 314, p, g, k))
            self.assertEqual(run, json.loads(json.dumps(run, allow_nan=False)))
            for offset, arm in [(0, "candidates"), (expected, "randomCandidates")]:
                keys = [tuple(r["candidate"]) for r in run[arm]]
                self.assertEqual(keys, calls[offset : offset + expected])
                self.assertEqual(len(set(keys)), expected)
            fallback = genes.optimize(idle, 314, p, g, k)
            self.assertEqual(
                [r["candidate"] for r in run["randomCandidates"]],
                [r["candidate"] for r in fallback["randomCandidates"]],
            )
            self.assertEqual(fallback["score"], -170)
            self.assertEqual(fallback["randomScore"], -170)
            self.assertEqual(
                fallback["history"][-1]["mutationRates"],
                [base.RATES[min(g - 2, 3)]] * k,
            )

    def test_risk_genes_recombine_and_mutate_one_at_a_time(self):
        parents = (genes._decode(0), genes._decode(genes.SPACE - 1))
        self.assertEqual(parents[0][3:], (2500, 0, 0))
        self.assertEqual(parents[1][3:], (10000, 1000, 150))
        self.assertEqual(genes.SPACE, 2171520)
        rng = Random(300)
        loci = set()
        mixes = set()
        for _ in range(300):
            crossed = genes._cross(rng, *parents)
            mixes.add(crossed[3:])
            mutated, name = genes._mutate(rng, crossed, 1.0)
            self.assertEqual(
                sum(a != b for a, b in zip(mutated, crossed, strict=True)), 1
            )
            self.assertTrue(
                all(
                    v in grid
                    for v, grid in zip(mutated[3:], genes.RISK_GRID, strict=True)
                )
            )
            loci.add(name)
        self.assertEqual(loci, {"rule", "period", "filter", *genes.RISK_NAMES})
        self.assertEqual(len(mixes), 8)

    def test_history_tracks_migrants_and_risk_genes(self):
        result = genes.optimize(measures, 52, generations=5)
        previous = []
        total = 0
        for generation in result["history"]:
            keys = [r["candidate"] for r in generation["candidates"]]
            for event in generation["migrations"]:
                self.assertIn(event["migrant"], previous)
                self.assertIn(event["child"], keys)
                self.assertNotEqual(event["fromIsland"], event["toIsland"])
                total += 1
            for candidate in generation["candidates"]:
                self.assertEqual(len(candidate["candidate"]), 6)
                self.assertIn("inactivityPenalty", candidate)
                if candidate["source"] == "crossover":
                    left, right = candidate["parents"]
                    self.assertIn(left, previous)
                    self.assertIn(right, previous)
                    for i in (3, 4, 5):
                        self.assertIn(candidate["crossed"][i], (left[i], right[i]))
            previous = keys
        self.assertGreater(total, 0)

    def test_inconsistent_metrics_and_invalid_budgets_fail_closed(self):
        for invalid in (
            {"fills": True},
            {"fills": 1.5},
            {"fills": -1},
            {"fills": 0, "ddPct": 2},
            {"cycles": 1, "fills": 1},
            {"stressPct": float("nan")},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                genes.optimize(lambda *_: dict(idle(), **invalid), 11)
        for args in [(True,), (-1,), (2**128,), (1, 9), (1, 4, 7), (1, 4, 2, 1)]:
            with self.assertRaises(ValueError):
                genes.optimize(idle, *args)
