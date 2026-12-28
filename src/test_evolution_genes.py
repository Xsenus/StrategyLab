"""No prices or random global state needed to test tournament selection."""

import json
import unittest
from unittest.mock import Mock, patch

import evolution_genes as genes
from strategy_catalog import FAMILIES


def score(family, period):
    return -abs(period - 50) - FAMILIES.index(family) / 100


class EvolutionGenes(unittest.TestCase):
    def test_budget_and_elitism(self):
        for population, generations in [(4, 2), (8, 3), (64, 32)]:
            calls = []

            def record(family, period):
                calls.append((family, period))
                return score(family, period)

            result = genes.optimize(record, 1234, population, generations)
            count = population + (population - 1) * (generations - 1)
            self.assertEqual(len(calls), count * 2)
            self.assertEqual(result["evaluated"], count)
            self.assertEqual(result["randomEvaluated"], count)
            self.assertEqual(len(result["history"]), generations)
            for key, arm in (
                ("winner", calls[:count]),
                ("randomWinner", calls[count:]),
            ):
                self.assertEqual(len(set(arm)), count)
                self.assertEqual(tuple(result[key]), max(arm, key=lambda p: score(*p)))
            new = []
            previous = None
            for i, step in enumerate(result["history"], 1):
                self.assertEqual(step["generation"], i)
                self.assertEqual(len(step["candidates"]), population)
                if previous:
                    first = step["candidates"][0]
                    self.assertEqual(first["source"], "elite")
                    self.assertEqual(first["candidate"], previous["best"])
                    self.assertGreaterEqual(step["bestScore"], previous["bestScore"])
                for row in step["candidates"]:
                    f, n = row["candidate"]
                    self.assertIn(f, FAMILIES)
                    self.assertIn(n, range(5, 121))
                    self.assertEqual(row["score"], score(f, n))
                    if row["source"] != "elite":
                        new.append((f, n))
                self.assertEqual(step["bestScore"], max(score(*p) for p in new))
                self.assertEqual(step["bestScore"], score(*step["best"]))
                previous = step
            self.assertEqual(new, calls[:count])
            self.assertEqual(result["score"], score(*result["winner"]))
            self.assertEqual(result["randomScore"], score(*result["randomWinner"]))
            self.assertEqual(
                [tuple(r["candidate"]) for r in result["randomCandidates"]],
                calls[count:],
            )

    def test_reproducible_serializable_and_seed_sensitive(self):
        first = genes.optimize(score, 7)
        self.assertEqual(first, json.loads(json.dumps(first, allow_nan=False)))
        self.assertEqual(first, genes.optimize(score, 7))
        self.assertNotEqual(first["history"][0], genes.optimize(score, 8)["history"][0])
        self.assertEqual(first["evaluated"], 22)

    def test_only_evolution_proposals_respond_to_fitness(self):
        def sequence(result, key):
            return [r["candidate"] for r in result[key]]

        high = genes.optimize(lambda f, n: n, 42)
        low = genes.optimize(lambda f, n: -n, 42)
        self.assertEqual(
            sequence(high, "randomCandidates"), sequence(low, "randomCandidates")
        )
        a, b = high["history"], low["history"]
        self.assertEqual(sequence(a[0], "candidates"), sequence(b[0], "candidates"))
        self.assertNotEqual(
            sequence(a[1], "candidates")[1:], sequence(b[1], "candidates")[1:]
        )

    def test_lineage_and_crossover_inherit_parent_genes(self):
        result = genes.optimize(lambda f, n: n, 1234)
        modes = set()
        recombined = False
        history = result["history"]
        for before, after in zip(history, history[1:]):
            population = [r["candidate"] for r in before["candidates"]]
            for row in after["candidates"]:
                if row["source"] != "crossover":
                    continue
                left, right = row["parents"]
                self.assertNotEqual(left, right)
                self.assertIn(left, population)
                self.assertIn(right, population)
                f, n = row["crossed"]
                self.assertEqual(n, right[1])
                self.assertIn(f, FAMILIES)
                parents = left[0].split("-and-") + right[0].split("-and-")
                self.assertTrue(set(f.split("-and-")) <= set(parents))
                recombined |= f not in (left[0], right[0])
                mode = row["mutation"]
                modes.add(mode)
                self.assertEqual(f != row["candidate"][0], mode == "rule")
                self.assertEqual(n != row["candidate"][1], mode == "period")
        self.assertTrue(recombined)
        self.assertEqual(modes, {"period", "rule", None})

    def test_stalled_reproduction_keeps_exact_budget(self):
        with patch.object(genes, "TRIES", 0):
            result = genes.optimize(lambda f, n: 0, 0)
        self.assertEqual(result["evaluated"], 22)
        self.assertEqual(
            result["winner"], result["history"][0]["candidates"][0]["candidate"]
        )
        self.assertEqual(
            result["randomWinner"], result["randomCandidates"][0]["candidate"]
        )
        self.assertEqual(result["history"][1]["candidates"][1]["source"], "immigrant")

    def test_bad_parameters_do_not_evaluate(self):
        callback = Mock()
        for key, values in [
            ("seed", (True, 0.0, -1, 2**128)),
            ("population", (True, 3, 65, 5.0)),
            ("generations", (True, 1, 33, 2.0)),
        ]:
            for value in values:
                with self.assertRaisesRegex(ValueError, "INVALID_EVOLUTION_CONFIG"):
                    genes.optimize(callback, **{"seed": 0, key: value})
        callback.assert_not_called()
        with self.assertRaises(ValueError):
            genes.optimize(1, 0)

    def test_invalid_fitness_stops_the_search(self):
        for value in (
            True,
            None,
            "0",
            float("nan"),
            float("inf"),
            -float("inf"),
            10**500,
        ):
            callback = Mock(return_value=value)
            with self.assertRaisesRegex(ValueError, "INVALID_FITNESS"):
                genes.optimize(callback, 0)
            callback.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "control failed"):
            genes.optimize(
                Mock(side_effect=[0] * 22 + [RuntimeError("control failed")]), 1
            )
