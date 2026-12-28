"""Synthetic tests of the bounded island search. No price data required."""

import json
import unittest
from unittest.mock import Mock, patch

import numpy as np

import intraday_genes as genes
from strategy_catalog import FAMILIES


def sample_metrics(family, n, mode):
    return dict(netPct=n - 50, stressPct=n - 53, ddPct=n / 2, cycles=n % 6)


def flat(*args):
    return dict(netPct=0, stressPct=0, ddPct=0, cycles=4)


class IslandTests(unittest.TestCase):
    def test_replay_and_independent_control(self):
        first = genes.optimize(sample_metrics, 123)
        self.assertEqual(first["evaluated"], 26)
        self.assertEqual(first, genes.optimize(sample_metrics, 123))
        self.assertEqual(first, json.loads(json.dumps(first, allow_nan=False)))

        def controls(result):
            return [row["candidate"] for row in result["randomCandidates"]]

        other = genes.optimize(flat, 123)
        self.assertEqual(controls(first), controls(other))
        self.assertNotEqual(controls(first), controls(genes.optimize(flat, 124)))

        def proposals(result):
            return [
                [r["candidate"] for r in step["candidates"] if r["source"] != "elite"]
                for step in result["history"]
            ]

        self.assertEqual(proposals(first)[0], proposals(other)[0])
        self.assertNotEqual(proposals(first)[1:], proposals(other)[1:])

    def test_budget_and_winners(self):
        for p, g, i in ((4, 2, 2), (5, 3, 2), (8, 6, 3)):
            calls = []

            def evaluate(*args):
                calls.append(args)
                return sample_metrics(*args)

            count = i * (1 + g * (p - 1))
            result = genes.optimize(evaluate, 45, p, g, i)
            self.assertEqual(len(calls), count * 2)
            self.assertEqual(result["evaluated"], count)
            self.assertEqual(result["randomEvaluated"], count)
            self.assertEqual(len(result["history"]), g)
            archive = []
            for index, step in enumerate(result["history"], 1):
                self.assertEqual(step["generation"], index)
                self.assertEqual(len(step["candidates"]), p * i)
                archive.extend(r for r in step["candidates"] if r["source"] != "elite")
                self.assertEqual(step["bestScore"], max(r["score"] for r in archive))
            self.assertEqual(step["best"], result["winner"])
            self.assertEqual(step["paretoSize"], len(result["pareto"]))
            self.assertIn(result["winner"], [r["candidate"] for r in result["pareto"]])
            for arm, rows, winner, score in (
                (calls[:count], archive, "winner", "score"),
                (
                    calls[count:],
                    result["randomCandidates"],
                    "randomWinner",
                    "randomScore",
                ),
            ):
                self.assertEqual(len(set(arm)), count)
                self.assertEqual([tuple(r["candidate"]) for r in rows], arm)
                self.assertIn(tuple(result[winner]), arm)
                self.assertEqual(result[score], max(r["score"] for r in rows))
                self.assertEqual(
                    result[score], genes.utility(sample_metrics(*result[winner]))
                )
                for family, n, mode in arm:
                    self.assertIn(family, FAMILIES)
                    self.assertIn(n, range(5, 121))
                    self.assertIn(mode, genes.FILTERS)

    def test_parentage_ring_and_mutations(self):
        history = genes.optimize(sample_metrics, 345, 8, 6, 3)["history"]
        changed = set()
        genuine = False
        for previous, step in zip(history, history[1:]):
            pools = {
                i: [r for r in previous["candidates"] if r["island"] == i]
                for i in (1, 2, 3)
            }
            leaders = {
                i: max(pool, key=lambda r: r["score"])["candidate"]
                for i, pool in pools.items()
            }
            migrants = {}
            for event in step["migrations"]:
                donor, target = event["fromIsland"], event["toIsland"]
                self.assertEqual(target, donor % 3 + 1)
                self.assertEqual(event["migrant"], leaders[donor])
                migrants[tuple(event["child"])] = leaders[donor]
            self.assertTrue(migrants)
            for row in step["candidates"]:
                i, child = row["island"], row["candidate"]
                if row["source"] == "elite":
                    self.assertEqual(child, leaders[i])
                if row["source"] != "crossover":
                    continue
                left, right = row["parents"]
                self.assertNotEqual(left, right)
                local = [r["candidate"] for r in pools[i]]
                self.assertIn(left, local)
                if tuple(child) in migrants:
                    self.assertEqual(right, migrants[tuple(child)])
                else:
                    self.assertIn(right, local)
                crossed = row["crossed"]
                self.assertIn(crossed[1], (left[1], right[1]))
                self.assertIn(crossed[2], (left[2], right[2]))
                rules = left[0].split("-and-") + right[0].split("-and-")
                self.assertTrue(set(crossed[0].split("-and-")).issubset(rules))
                changes = [
                    key
                    for j, key in enumerate(("rule", "period", "filter"))
                    if crossed[j] != child[j]
                ]
                if row["mutation"] is None:
                    self.assertEqual(changes, [])
                    genuine |= child not in (left, right)
                else:
                    self.assertEqual(changes, [row["mutation"]])
                    changed.update(changes)
        self.assertTrue(genuine)
        self.assertEqual(changed, {"rule", "period", "filter"})

    def test_stagnation_and_reset(self):
        result = genes.optimize(flat, 5, generations=6)
        history = result["history"]
        self.assertEqual(result["winner"], history[0]["candidates"][0]["candidate"])
        self.assertEqual(
            [s["mutationRates"] for s in history],
            [[r, r] for r in (0, 0.25, 0.45, 0.65, 0.85, 0.85)],
        )
        # Only island 1 improves, during the third generation.
        scores = iter([0] * 18 + [1] * 4 + [0] * 46)

        def improvement(*args):
            return dict(flat(), netPct=next(scores))

        history = genes.optimize(improvement, 5, generations=4)["history"]
        self.assertEqual(history[2]["mutationRates"], [0.45, 0.45])
        self.assertEqual(history[3]["mutationRates"], [0.25, 0.65])

    def test_activity_penalty_and_pareto_ranks(self):
        self.assertEqual(
            genes.utility(dict(netPct=6, stressPct=4, ddPct=2, cycles=2)), -6
        )
        records = {}
        for name, net, stress, dd, cycles in (
            ("thin", 10, 1, 3, 0),
            ("robust", 8, 7, 3, 4),
            ("safe", 7, 1, 0, 4),
            ("balanced", 8, 5, 1, 4),
            ("dominated", 6, 0, 3, 9),
            ("inferior", 5, 0, 3, 9),
        ):
            m = dict(netPct=net, stressPct=stress, ddPct=dd, cycles=cycles)
            records[name] = dict(metrics=m, score=genes.utility(m))
        fronts = list(genes._fronts(records, records))
        self.assertEqual(
            fronts,
            [["thin", "robust", "safe", "balanced"], ["dominated"], ["inferior"]],
        )
        ranks = genes._tournament_keys(records, records)
        self.assertGreater(ranks["thin"], ranks["dominated"])
        self.assertGreater(ranks["dominated"], ranks["inferior"])
        self.assertEqual(genes._leader(fronts[0], records), "robust")

    def test_tournament_prefers_extremes_on_same_front(self):
        records = {
            k: dict(metrics=dict(flat(), netPct=k, ddPct=k), score=0) for k in (1, 2, 3)
        }
        ranks = genes._tournament_keys(records, records)
        self.assertEqual(ranks[1], ranks[3])
        self.assertGreater(ranks[1], ranks[2])

    def test_numeric_conversion_and_failure_in_control(self):
        metrics = dict(flat(), cycles=np.int64(3), netPct=np.float32(2), extra=object())
        result = genes.optimize(lambda *args: metrics, 2)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["score"], -4)
        callback = Mock(side_effect=[metrics] * 26 + [RuntimeError("control failed")])
        with self.assertRaisesRegex(RuntimeError, "control failed"):
            genes.optimize(callback, 2)

    def test_exhausted_retries_use_distinct_reserve(self):
        with patch.object(genes, "TRIES", 0):
            result = genes.optimize(flat, 1, 8, 6, 3)
        self.assertEqual(result["evaluated"], 129)
        for step in result["history"][1:]:
            self.assertEqual(step["migrations"], [])
            self.assertEqual(
                sum(r["source"] == "immigrant" for r in step["candidates"]), 21
            )

    def test_bad_inputs(self):
        for field, value in (
            ("seed", True),
            ("seed", -1),
            ("islands", 1),
            ("islands", 4),
            ("generations", 7),
            ("population", 3),
            ("generations", 1),
            ("population", 9),
        ):
            with self.assertRaisesRegex(ValueError, "INVALID_INTRADAY_SEARCH"):
                genes.optimize(flat, **{"seed": 0, field: value})
        for bad in (
            None,
            {},
            dict(flat(), cycles=-1),
            dict(flat(), cycles=True),
            dict(flat(), cycles=1.5),
            dict(flat(), netPct=False),
            dict(flat(), netPct=10**500),
            dict(flat(), ddPct=-0.1),
            dict(flat(), ddPct=101),
            dict(flat(), netPct=float("nan")),
            dict(flat(), stressPct=float("inf")),
        ):
            with self.assertRaisesRegex(ValueError, "INVALID_INTRADAY_METRICS"):
                genes.optimize(lambda *args: bad, 5)


if __name__ == "__main__":
    unittest.main()
