"""Synthetic Pareto fixtures, no market data or learned models."""

import itertools
import json
import random
import unittest

from league_nsga import evolve, rank


def row(*goals, v=0):
    return dict(objectives=list(goals), violation=v)


class Ranking(unittest.TestCase):
    def test_boundary_points_and_normalized_crowding(self):
        rows = [row(i, (10 - i) * 1000, 2) for i in (0, 1, 4, 5, 10)]
        self.assertEqual(rank(rows), [0, 4, 3, 1, 2])
        self.assertEqual(rank([]), [])
        self.assertEqual(rank([row(1, 1)] * 8), list(range(8)))
        self.assertEqual(
            rank([row(0, 0), row(1e308, -1e308), row(-1e308, 1e308)]), [1, 2, 0]
        )

    def test_feasibility_first_then_distinct_fronts(self):
        rows = [
            row(99, 99, v=0.1),
            row(-3, -3),
            row(5, 5),
            row(2, 4),
            row(900, 900, v=0.2),
            row(4, 2),
        ]
        self.assertEqual(rank(rows), [2, 3, 5, 1, 0, 4])

    def test_nondominated_sort_agrees_with_independent_peeling(self):
        rng = random.Random(73)
        pairs = [(rng.randrange(8), rng.randrange(8)) for _ in range(60)]
        rows = [row(*pair) for pair in pairs]
        ordering = rank(rows)
        self.assertCountEqual(ordering, range(len(pairs)))
        remaining = set(ordering)
        while remaining:
            front = set()
            for i in remaining:
                x, y = pairs[i]
                if not any(
                    pairs[j] != (x, y) and pairs[j][0] >= x and pairs[j][1] >= y
                    for j in remaining
                ):
                    front.add(i)
            self.assertSetEqual(set(ordering[: len(front)]), front)
            ordering = ordering[len(front) :]
            remaining -= front

    def test_refuse_bad_or_incomparable_metrics(self):
        for item in (
            row(),
            row(True),
            row(float("nan")),
            row(float("inf")),
            row(2, v=-1),
            row(0, v=float("nan")),
            row("1"),
            row(1, 2),
            {},
            None,
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                rank([row(1), item])


class Evolution(unittest.TestCase):
    def test_elitism_preserves_extrema_and_global_archive_after_truncation(self):
        ids = []

        def score(gene):
            i = gene["x"]
            ids.append(i)
            return row(i, -i)

        result = evolve({"x": tuple(range(17))}, score, 21, population=4, generations=9)
        self.assertCountEqual(ids, range(17))
        self.assertEqual(result["trials"], 17)
        self.assertEqual([r["trials"] for r in result["history"]], [4, 8, 12, 16, 17])
        self.assertEqual(
            [r["frontSize"] for r in result["history"]], [4, 8, 12, 16, 17]
        )
        self.assertEqual(len(result["population"]), 4)
        self.assertEqual(len(result["front"]), 17)
        self.assertEqual({p["gene"]["x"] for p in result["population"][:2]}, {0, 16})
        self.assertTrue(all(h["feasible"] == 4 for h in result["history"]))

    def test_unhashable_choices_and_one_remaining_combination(self):
        expr = {"field": "vol", "periods": [5, 7]}
        called = []

        def score(g):
            called.append(g["expression"]["field"])
            g["expression"]["field"] = "mutated"
            return dict(**row(1), count=5)

        r = evolve({"expression": (expr, expr), "a": (1,)}, score, 1)
        self.assertEqual(called, ["vol"])
        self.assertEqual(expr["field"], "vol")
        self.assertEqual(len(r["population"]), 1)
        self.assertEqual(r["front"][0]["metrics"]["count"], 5)
        self.assertEqual(r["trials"], 1)
        self.assertEqual(len(r["history"]), 1)

    def test_mixed_radix_exhaustion_and_feasible_archive(self):
        seen = []

        def score(g):
            x, y = g["x"], g["y"]
            seen.append((x, y))
            return row(x, y, v=max(0, x + y - 4))

        space = {"x": (0, 1, 2, 3, 3), "y": (0, 1, 2, 3)}
        out = evolve(space, score, 77, population=3, generations=12)
        self.assertCountEqual(seen, itertools.product(range(4), repeat=2))
        self.assertCountEqual(
            [tuple(p["metrics"]["objectives"]) for p in out["front"]],
            [(1, 3), (2, 2), (3, 1)],
        )
        self.assertTrue(all(x["metrics"]["violation"] == 0 for x in out["population"]))

    def test_all_infeasible_keeps_minimum_violation_visible(self):
        out = evolve({"x": (1, 2, 3, 4)}, lambda g: row(g["x"], v=g["x"]), 13)
        self.assertEqual([p["gene"]["x"] for p in out["front"]], [1])
        self.assertEqual(out["history"][0]["feasible"], 0)

    def test_deterministic_budget_and_stable_names(self):
        space = {k: tuple(range(7)) for k in "edcba"}

        def grade(g):
            return row(sum(g.values()), -sum((i - 3) ** 2 for i in g.values()))

        state = random.getstate()
        one = evolve(space, grade, 200)
        two = evolve(dict(reversed(list(space.items()))), grade, 200)
        self.assertEqual(state, random.getstate())
        self.assertEqual(one, two)
        self.assertEqual(one["trials"], 160)
        self.assertEqual(len(one["history"]), 5)
        self.assertEqual(len(one["population"]), 32)
        self.assertEqual(json.loads(json.dumps(one, allow_nan=False)), one)
        self.assertNotEqual(one, evolve(space, grade, 201))

    def test_bad_config_and_dimension_change(self):
        for space in ({}, {"x": ()}, {"x": "abc"}, {"x": (float("nan"),)}, {1: (1,)}):
            with self.subTest(space=space), self.assertRaises(ValueError):
                evolve(space, lambda _: row(1), 1)
        for kwargs in ({"population": 0}, {"generations": False}):
            with self.assertRaises(ValueError):
                evolve({"x": (1,)}, lambda _: row(1), 2, **kwargs)
        with self.assertRaisesRegex(ValueError, "NSGA_DIMENSION"):
            evolve({"x": (0, 1)}, lambda g: row(*range(1 + g["x"])), 2, population=1)
