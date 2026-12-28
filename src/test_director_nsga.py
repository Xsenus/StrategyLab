"""Offline checks for constrained ranking, crowding and evolution."""

from collections import Counter
import json
from random import Random
import unittest
from unittest.mock import patch

import director_nsga as nsga

ASSETS = ("TRX", "ETH", "ADA", "XRP", "BTC", "LTC", "BNB")


def metrics(net=2, dd=1, stability=1, cycles=2):
    return dict(
        netPct=net,
        ddPct=dd,
        stability=stability,
        cycles=cycles,
        fills=cycles * 2,
        stressPct=net - 1,
    )


class Ranking(unittest.TestCase):
    def test_three_objectives_and_activity_constraint(self):
        pool = {
            1: metrics(7, 5, 1),
            2: metrics(6, 4, 1),
            3: metrics(6, 5, 2),
            4: metrics(6, 5, 1),
            5: metrics(0, 10, -1),
            6: metrics(90, 0, 100, cycles=1),
            7: metrics(0, 0, 100, cycles=0),
            8: metrics(6, 4, 1, cycles=5),
        }
        pool[8]["stressPct"] = 123
        self.assertEqual(
            [set(ids) for ids in nsga._fronts(pool)],
            [{1, 2, 3, 8}, {4}, {5}, {6}, {7}],
        )
        selected, priority, front = nsga._select(pool, 5, Random(12))
        self.assertEqual(set(selected), {1, 2, 3, 4, 8})
        self.assertEqual(set(front), {1, 2, 3, 8})
        self.assertEqual(nsga._tournament([4, 2], priority, Random(8)), 2)

    def test_crowding_is_normalized_and_extremes_survive(self):
        pool = {x: metrics(x * 1000, x, 0) for x in [0, 1, 2, 5, 10]}
        distances = nsga._crowding(pool, list(pool))
        self.assertAlmostEqual(distances[1], 0.4)
        self.assertAlmostEqual(distances[5], 1.6)
        selected, priority, front = nsga._select(pool, 3, Random(1))
        self.assertEqual(set(front), {0, 5, 10})
        self.assertEqual(front, selected)
        self.assertEqual(nsga._tournament([1, 5], priority, Random(12)), 5)
        tied = dict.fromkeys(range(12), metrics())
        self.assertEqual(set(nsga._crowding(tied, list(tied)).values()), {0.0})


class Evolution(unittest.TestCase):
    def test_budget_lineage_determinism_and_json(self):
        seen = set()

        def evaluate(gene):
            self.assertNotIn(tuple(gene), seen)
            seen.add(tuple(gene))
            return metrics(len(seen) % 5, len(seen) % 10, len(seen) % 3)

        result = nsga.search(ASSETS, evaluate, 42, 15, 5)
        self.assertEqual(len(seen), 75)
        seen.clear()
        self.assertEqual(result, nsga.search(ASSETS[::-1], evaluate, 42, 15, 5))
        self.assertEqual(result, json.loads(json.dumps(result, allow_nan=False)))
        rows = result["trials"]
        self.assertEqual(len(rows), 75)
        self.assertEqual(
            Counter(r["gene"][0] for r in rows[:15]),
            dict.fromkeys(nsga.rules.FAMILIES, 5),
        )
        self.assertTrue(any(row["parents"] for row in rows))
        for i, row in enumerate(rows):
            self.assertEqual(row["id"], i + 1)
            self.assertEqual(row["generation"], i // 15 + 1)
            self.assertIn(len(row["parents"]), (0, 2))
            self.assertEqual(len(set(row["parents"])), len(row["parents"]))
            for p in row["parents"]:
                parent = rows[p - 1]
                self.assertLess(parent["generation"], row["generation"])
                self.assertEqual(parent["gene"][0], row["gene"][0])
        self.assertEqual(len(set(result["survivors"])), 15)
        pool = {i: rows[i - 1]["metrics"] for i in result["survivors"]}
        self.assertEqual(set(result["front"]), set(next(nsga._fronts(pool))))

    def test_elites_persist_when_all_children_are_dominated(self):
        rewards = iter(range(36, 0, -1))
        result = nsga.search(ASSETS, lambda _: metrics(next(rewards)), 22, 12, 3)
        self.assertEqual(result["survivors"], list(range(1, 13)))
        self.assertEqual(result["front"], [1])

    def test_empty_front_if_nothing_qualified(self):
        result = nsga.search(ASSETS, lambda _: metrics(cycles=1), 0, 12, 1)
        self.assertEqual(result["front"], [])
        self.assertEqual(len(result["survivors"]), 12)
        self.assertTrue(all(not row["parents"] for row in result["trials"]))

    def test_invalid_parameters_and_metrics(self):
        def reject(gene):
            self.fail("evaluation started")

        for seed, n, k in [
            (-1, 12, 1),
            (True, 12, 1),
            (0, 9, 1),
            (0, 13, 1),
            (0, 63, 1),
            (0, 60, 0),
            (0, 60, 9),
            (0, 12, True),
        ]:
            with self.assertRaisesRegex(ValueError, "NSGA_INPUT"):
                nsga.search(ASSETS, reject, seed, n, k)
        for change in [
            dict(ddPct=-1),
            dict(ddPct=101),
            dict(stability=float("inf")),
            dict(stressPct=float("nan")),
            dict(netPct=True),
            dict(fills=1),
            dict(cycles=False),
        ]:
            with self.assertRaisesRegex(ValueError, "NSGA_METRICS"):
                nsga.search(ASSETS, lambda _: metrics() | change, 1, 12, 1)

    def test_duplicate_space_fails_before_duplicate_evaluation(self):
        genes = {f: nsga.rules.spawn(Random(2), f, ASSETS) for f in nsga.rules.FAMILIES}
        with (
            patch.object(nsga.rules, "spawn", side_effect=lambda _, f, a: genes[f]),
            self.assertRaisesRegex(ValueError, "NSGA_UNIQUE"),
        ):
            counter = []
            nsga.search(ASSETS, lambda g: counter.append(g) or metrics(), 1, 12, 1)
        self.assertEqual(len(counter), len(genes))
