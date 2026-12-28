"""Synthetic genetic and chronological checks, isolated from all market data."""

import json
from random import Random
from unittest import TestCase

import fleet_rules as lab


def bars(prices):
    return [dict(close=str(p), tradable="true") for p in prices]


def gene(
    family="trend",
    entry="break",
    n=8,
    leave="momentum",
    m=40,
    gate="strict",
    size=5000,
    stop=0,
    limit=48,
    extra="none",
    escape="none",
):
    return family, entry, n, leave, m, gate, size, stop, limit, extra, escape


class RuleEvolution(TestCase):
    def test_seeded_search_and_json_round_trip(self):
        self.assertEqual(lab.FAMILIES, ("short", "rebound", "trend"))
        self.assertEqual(lab.WARMUP, 48)

        def lineage():
            rng = Random(806)
            result = []
            for family in lab.FAMILIES:
                left = lab.spawn(rng, family)
                right = lab.spawn(rng, family)
                for _ in range(70):
                    self.assertIsInstance(left, tuple)
                    self.assertEqual(left[0], family)
                    copy = json.loads(json.dumps(left))
                    lab.validate(copy)
                    self.assertEqual(lab.describe(left), lab.describe(copy))
                    self.assertEqual(
                        set(lab.describe(left)), {"entry", "exit", "risk", "family"}
                    )
                    self.assertEqual(lab.describe(left)["family"], lab.LABELS[family])
                    result.append(left)
                    left, right = right, lab.child(rng, left, right)
            return result

        self.assertEqual(lineage(), lineage())

    def test_structural_mutations_and_subtree_inheritance(self):
        rng = Random(47)
        a = gene()
        b = gene(entry="mean", n=20, leave="break", m=5, extra="impulse", escape="step")
        variants = {lab.child(rng, a, a) for _ in range(500)}
        self.assertNotIn(a, variants)
        for slot in range(1, len(a)):
            self.assertTrue(any(c[slot] != a[slot] for c in variants))
        # A child's inherited clauses can differ from both parents.
        crosses = [lab.child(rng, a, b) for _ in range(120)]
        self.assertTrue(
            any(
                c[1:3] == a[1:3] and c[3:5] == b[3:5] and c[9:] == (a[9], b[10])
                for c in crosses
            )
        )
        self.assertTrue(
            any(
                c[1:3] == b[1:3] and c[3:5] == a[3:5] and c[9:] == (b[9], a[10])
                for c in crosses
            )
        )

    def test_invalid_and_cross_family_trees_rejected(self):
        for sample in (
            None,
            42,
            {},
            [],
            [[]] + list(gene()[1:]),
            gene()[:-1],
            gene() + ("unsupported",),
            gene(entry="price > avg"),
            gene(family="rebound", entry="break"),
            gene(family="rebound", entry="turn", size=7500),
            gene(leave="recover"),
            gene(n=8.0),
            gene(m=41),
            gene(stop=False),
            gene(extra="step"),
            gene(size=-10000),
            gene(limit=True),
            gene(gate="unknown"),
        ):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                lab.validate(sample)
        with self.assertRaises(ValueError):
            lab.spawn(Random(47), "other")
        with self.assertRaises(ValueError):
            lab.child(Random(47), gene(), gene("short"))


class RuleTargets(TestCase):
    def test_signs_regimes_and_full_warmup(self):
        for sign, family, mode in [(1, "trend", "up"), (-1, "short", "down")]:
            series = lab.Features(bars(20000 + sign * i * 100 for i in range(65)))
            self.assertEqual(series.states[:48], ["unknown"] * 48)
            self.assertEqual(series.states[48:], [mode] * 17)
            self.assertEqual(
                series.targets(gene(family)), [0] * 48 + [sign * 5000] * 17
            )
            for other in ("trend", "short"):
                if other != family:
                    self.assertFalse(any(series.targets(gene(other))))
        flat = lab.Features(bars([1000] * 80))
        self.assertFalse(any(flat.targets(gene())))
        self.assertEqual(flat.states[-1], "range")

    def test_rebound_requires_decline_and_first_positive_close(self):
        down = bars(20000 - i * 100 for i in range(61))
        series = lab.Features(down + bars([14110]))
        self.assertEqual(series.states[-1], "down")
        for atom in ("turn", "discount", "bounce"):
            self.assertEqual(series.targets(gene("rebound", atom)), [0] * 61 + [5000])
        up = lab.Features(bars(10000 + i * 100 for i in range(61)))
        self.assertFalse(any(up.targets(gene("rebound", "bounce"))))

    def test_trailing_stops_hit_exactly_for_both_signs(self):
        for sign, family, start in [(1, "trend", 10000), (-1, "short", 22000)]:
            path = [start + 100 * i * sign for i in range(61)]
            self.assertEqual(path[-1], 16000)
            series = lab.Features(bars(path + [16000 - 159 * sign, 16000 - 160 * sign]))
            self.assertEqual(
                series.targets(gene(family, stop=100))[-2:], [sign * 5000, 0]
            )
            self.assertEqual(series.targets(gene(family))[-2:], [sign * 5000] * 2)

    def test_entry_confirmation_and_alternative_exit(self):
        rising = [10000 + 100 * i for i in range(61)]
        series = lab.Features(bars(rising + [16150, 16100, 16050]))
        for extra in ("accelerate", "impulse"):
            self.assertEqual(
                series.targets(gene(extra=extra, escape="step"))[-4:], [0, 5000, 0, 0]
            )
            self.assertEqual(
                series.targets(gene(extra=extra, escape="double"))[-4:],
                [0, 5000, 5000, 0],
            )
        self.assertEqual(series.targets(gene())[-4:], [5000] * 4)

    def test_filter_controls_holding_not_initial_qualification(self):
        series = lab.Features(
            bars(
                [10000 + i * 100 for i in range(49)]
                + [14800 - i * 100 for i in range(1, 9)]
            )
        )
        self.assertEqual(series.states[-1], "range")
        self.assertEqual(series.targets(gene())[-1], 0)
        self.assertEqual(series.targets(gene(gate="through_range"))[-1], 5000)
        self.assertEqual(series.targets(gene(gate="through_range"), start=56)[-1], 0)

    def test_age_resets_on_start_and_gap(self):
        data = bars(10000 + i * 100 for i in range(125))
        data[61]["tradable"] = "false"
        series = lab.Features(data)
        key = gene(limit=4)
        self.assertEqual(series.targets(key)[48:53], [5000] * 4 + [0])
        self.assertEqual(
            series.targets(key, start=52)[:57], [0] * 52 + [5000] * 4 + [0]
        )
        self.assertEqual(series.targets(gene())[60:111], [5000] + [0] * 49 + [5000])
        self.assertEqual(series.targets(key, start=len(data)), [0] * len(data))
        for invalid in (-1, True, 126, 4.0):
            with self.assertRaises(ValueError):
                series.targets(key, start=invalid)

    def test_spike_exit_and_cache_prefix_stability(self):
        data = bars(
            [10000 + i * 10 for i in range(61)]
            + [11000]
            + [11000 - i * 10 for i in range(62)]
        )
        data[77]["tradable"] = "false"
        full = lab.Features(data)
        self.assertEqual(full.states[61], "volatile")
        self.assertEqual(full.targets(gene())[60:62], [5000, 0])
        rng = Random(618)
        keys = [lab.spawn(rng, fam) for fam in lab.FAMILIES for _ in range(9)]
        vectors = [full.targets(key) for key in keys]
        for cut in (0, 1, 47, 48, 49, 55, 60, 61, 62, 77, 78, len(data)):
            prefix = lab.Features(data[:cut])
            for key, original in zip(keys, vectors, strict=True):
                self.assertEqual(prefix.targets(list(key)), original[:cut])
        self.assertEqual([full.targets(key) for key in keys], vectors)
