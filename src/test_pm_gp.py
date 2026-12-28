"""Synthetic checks for causal features and bounded program evolution."""

from copy import deepcopy
import json
import random
import unittest

import numpy as np

import pm_gp as gp


def inputs():
    r = np.random.default_rng(942)
    close = np.exp(r.normal(0, 0.03, (130, 8)).cumsum(axis=0))
    volume = r.exponential(1e6, size=close.shape)
    return close, volume


class Features(unittest.TestCase):
    def test_midrank_ties_and_first_complete_window(self):
        px = np.ones((61, 4))
        px[-1] = [1, 2, 2, 4]
        vol = np.zeros_like(px)
        vol[-5:, 0] = 4
        bank = gp.features(px, vol)
        self.assertEqual(set(bank), set(gp.LEAVES))
        for values in bank.values():
            self.assertEqual(values.shape, px.shape)
            self.assertFalse(values[:60].any())
        for name in ("mom5", "mom20", "mom60", "trend50", "vol10", "vol30"):
            np.testing.assert_array_equal(bank[name][-1], [-1, 0, 0, 1])
        self.assertFalse(bank["draw20"].any())
        for name in ("liquidity20", "flow5"):
            np.testing.assert_array_equal(bank[name][-1], [1, -1 / 3, -1 / 3, -1 / 3])

    def test_overlap_and_asset_order_do_not_change_prior_features(self):
        close, volume = inputs()
        full = gp.features(close, volume)
        prefix = gp.features(close[:78], volume[:78])
        reverse = gp.features(close[:, ::-1], volume[:, ::-1])
        for name, values in full.items():
            np.testing.assert_array_equal(values[:78], prefix[name])
            np.testing.assert_array_equal(values[:, ::-1], reverse[name])
            self.assertTrue((np.abs(values) <= 1).all())

    def test_missing_or_invalid_prices_and_insufficient_history(self):
        px = np.ones((61, 2))
        for x, v in (
            (px, px[1:]),
            (px[0], px[0]),
            (px * 0, px),
            (px, -px),
            (px * np.nan, px),
            (px, px * np.inf),
            ([], []),
        ):
            with self.assertRaises(ValueError):
                gp.features(x, v)
        for x in (px[:60], px[:, :1]):
            self.assertFalse(any(arr.any() for arr in gp.features(x, x).values()))


class Expression(unittest.TestCase):
    def test_branch_switches_at_positive_only_and_leaf_result_is_independent(self):
        x = np.array([[-1.0, 0.0, 1.0]])
        y = np.array([[0.0, -1.0, 1.0]])
        bank = {"mom5": x, "vol10": y}
        tree = ["if", "mom5", ["sub", "mom5", "vol10"], ["neg", "vol10"]]
        np.testing.assert_array_equal(gp.score(bank, tree), [[0, 1, 0]])
        self.assertIn("иначе", gp.describe(tree))
        gp.score(bank, "mom5")[:] = 17
        np.testing.assert_array_equal(x, [[-1, 0, 1]])

    def test_validate_before_processing_even_for_redundant_nodes(self):
        deep = "mom5"
        for _ in range(5):
            deep = ["neg", deep]
        many = "mom5"
        for _ in range(3):
            many = ["if", many, many, many]
        cycle = ["neg"]
        cycle.append(cycle)
        for tree in (
            "unknown",
            ["bad", "mom5"],
            ["sub", "mom5"],
            ["neg", "mom5", "mom5"],
            ["abs", 4],
            {"op": "mom5"},
            ("neg", "mom5"),
            [False],
            [],
            cycle,
            deep,
            many,
        ):
            for action in (
                gp.validate,
                gp.canonical,
                gp.describe,
                lambda t: gp.score({}, t),
            ):
                with self.assertRaises(ValueError):
                    action(tree)

    def test_canonical_form_preserves_meaning_without_mutating_the_input(self):
        expression = ["mul", ["abs", ["neg", "mom5"]], ["min", "vol30", "vol30"]]
        before = deepcopy(expression)
        key = gp.canonical(expression)
        self.assertEqual(key, ["mul", "vol30", ["abs", "mom5"]])
        self.assertEqual(expression, before)
        bank = gp.features(*inputs())
        rng = random.Random(572)
        for theme in gp.THEMES:
            for _ in range(24):
                node = gp.generate(rng, theme)
                self.assertEqual(node, gp.canonical(node))
                self.assertEqual(node, json.loads(json.dumps(node)))
                self.assertTrue(gp.describe(node))
                tree = ["mean", "mom5", node]
                np.testing.assert_array_equal(
                    gp.score(bank, tree), gp.score(bank, gp.canonical(tree))
                )


class Evolution(unittest.TestCase):
    def test_grafting_and_mutation_are_possible_and_leave_parents_untouched(self):
        left = ["mean", "mom5", "mom20"]
        right = ["neg", "vol30"]
        kids = [gp._offspring(random.Random(i), left, right) for i in range(30)]
        self.assertIn(["mean", "mom5", right], kids)
        self.assertTrue(any("trend" in repr(kid) for kid in kids))
        self.assertEqual(left, ["mean", "mom5", "mom20"])
        self.assertEqual(right, ["neg", "vol30"])

    def test_generation_counts_order_and_deterministic_fitness_selection(self):
        bank = gp.features(*inputs())
        calls = []

        def fit(tree):
            calls.append(tree)
            value = gp.score(bank, tree)
            self.assertTrue(np.isfinite(value).all())
            return value.std()

        archive = gp.evolve(fit, 55, [])
        self.assertEqual(calls, archive)
        self.assertEqual(len(archive), 48)
        self.assertEqual(len({repr(t) for t in archive}), 48)
        self.assertFalse(any(gp._cancels(t) for t in archive))
        self.assertEqual(archive, gp.evolve(fit, 55, []))
        other = gp.evolve(lambda t: -fit(t), 55, [])
        self.assertEqual(archive[:16], other[:16])
        self.assertNotEqual(archive[16:], other[16:])

    def test_starters_are_deduplicated_and_exclusions_apply_before_scoring(self):
        first = ["mean", "vol30", "mom20"]
        reverse = ["mean", "mom20", "vol30"]
        queue = [first, reverse, "mom60", ["neg", ["neg", "mom60"]]]
        self.assertEqual(gp.evolve(lambda t: 0, 34, queue)[:2], [reverse, "mom60"])
        history = [*gp.LEAVES, first]
        for seed in range(10):
            before = {repr(gp.canonical(t)) for t in history}

            def check(t):
                self.assertNotIn(repr(t), before)
                return 0

            current = gp.evolve(check, seed, queue, exclude=history)
            self.assertEqual(len(current), 48)
            history.extend(current)

    def test_bad_budget_theme_and_unrankable_fitness_stop_the_search(self):
        for pop, gen in ((1, 3), (16, 0), (16, True), (2.0, 4), (129, 5)):
            with self.assertRaisesRegex(ValueError, "GP_BUDGET"):
                gp.evolve(lambda t: 0, 42, [], pop, gen)
        with self.assertRaisesRegex(ValueError, "GP_THEME"):
            gp.generate(random.Random(3), "other")
        with self.assertRaisesRegex(ValueError, "GP_FITNESS"):
            gp.evolve(lambda t: np.nan, 27, [])
