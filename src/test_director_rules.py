"""Synthetic cross-asset tests. No data, account or network access."""

from datetime import date, timedelta
import json
from random import Random
from unittest import TestCase

import director_rules as rules


NAMES = ("BTC", "ETH", "BNB", "XRP", "LTC", "ADA", "TRX")
STRENGTH = ["strength", 5, 3, 1, 100, 4000]
ROTATION = ["rotation", 5, 3, 2, 0, 5, 2500]
PAIR = ["pairs", "BTC/ETH", 5, 15, 2, 3, 3000]


def history(n=120, names=NAMES):
    stamps = [
        (date(2020, 1, 1) + timedelta(days=i)).isoformat() + "T00:00:00Z"
        for i in range(n)
    ]
    return {
        a: [dict(time_utc=s, tradable="true", close="100") for s in stamps]
        for a in names
    }


def market():
    d = history()
    rng = Random(503)
    for rows in d.values():
        price = 10000
        for row in rows:
            price += rng.randint(-50, 50)
            row["close"] = str(price)
    return d


class Evolution(TestCase):
    def test_reproducible_and_json_safe(self):
        def draw(names):
            rng = Random(234)
            result = []
            for family in rules.FAMILIES:
                x, y = [rules.spawn(rng, family, names) for _ in range(2)]
                for _ in range(40):
                    z = rules.child(rng, x, y, names)
                    self.assertIs(type(z), list)
                    self.assertEqual(z[0], family)
                    self.assertNotIn(z, (x, y))
                    self.assertTrue(all(type(field) in (str, int) for field in z))
                    rules.validate(z, names)
                    self.assertEqual(json.loads(json.dumps(z)), z)
                    self.assertEqual(rules.describe(z), rules.describe(tuple(z)))
                    result.append(z)
                    x, y = y, z
            return result

        for names in (NAMES, ("BTC", "ETH")):
            self.assertEqual(draw(names), draw(names[::-1]))

    def test_malformed_and_incompatible_genes(self):
        for value in [
            None,
            [],
            ["unknown"],
            STRENGTH[:-1],
            [*STRENGTH, 1],
            ["pairs", "ETH/BTC", *PAIR[2:]],
            ["pairs", "BTC/BTC", *PAIR[2:]],
            ["pairs", "BTC/NEAR", *PAIR[2:]],
            [*ROTATION[:3], True, *ROTATION[4:]],
            [*PAIR[:-1], 3000.0],
            [*STRENGTH[:-1], 5000],
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                rules.validate(value, NAMES)
        for names in [None, "BTC", ["BTC"], ["BTC", "BTC"], ["BTC", 1], ["A/", "B"]]:
            with self.assertRaises(ValueError):
                rules.spawn(Random(4), "rotation", names)
        with self.assertRaises(ValueError):
            rules.child(Random(12), STRENGTH, ROTATION, NAMES)
        with self.assertRaises(ValueError):
            rules.validate(["strength", 5, 3, 2, 100, 4000], ["BTC", "ETH"])


class Targets(TestCase):
    def test_strength_rebalances_on_schedule_without_direction_bias(self):
        d = history()
        for name, price in (("BTC", "120"), ("ETH", "90"), ("TRX", "101")):
            d[name][60]["close"] = price
        d["TRX"][61]["close"] = "170"
        d["ETH"][63]["close"] = "180"
        d["BTC"][63]["close"] = "80"
        paths = rules.targets(d, STRENGTH, start=0)
        self.assertEqual(paths["BTC"][59:64], [0, 4000, 4000, 4000, -4000])
        self.assertEqual(paths["ETH"][59:64], [0, -4000, -4000, -4000, 4000])
        self.assertEqual(paths["TRX"][61], 0)
        d["ETH"][61]["tradable"] = "false"
        halted = rules.targets(d, STRENGTH, start=60)
        self.assertTrue(all(v[61:63] == [0, 0] for v in halted.values()))
        d["BTC"][60]["close"] = d["ETH"][60]["close"] = "100"
        tied = rules.targets(d, STRENGTH, start=60)
        self.assertTrue(all(v[60] == 0 for v in tied.values()))

    def test_rotation_screens_negative_momentum_and_price_below_average(self):
        d = history()
        d["BTC"][60]["close"] = "150"
        d["ETH"][60]["close"] = "120"
        d["ETH"][59]["close"] = "250"
        d["TRX"][60]["close"] = "80"
        d["LTC"][61]["close"] = "180"
        d["LTC"][63]["close"] = "170"
        d["TRX"][63]["close"] = "130"
        out = rules.targets(d, ROTATION, start=0)
        self.assertEqual(out["BTC"][60:64], [2500, 2500, 2500, 0])
        self.assertEqual(out["ETH"][60], 0)
        self.assertEqual(out["TRX"][60:64], [0, 0, 0, 2500])
        self.assertEqual(out["LTC"][60:64], [0, 0, 0, 2500])
        self.assertEqual(sum(v[60] for v in out.values()), 2500)
        d["BTC"][61]["tradable"] = "false"
        self.assertEqual(rules.targets(d, ROTATION, start=0)["BTC"][61], 0)
        delayed = rules.targets(d, ROTATION, start=61)
        self.assertEqual(delayed["LTC"][60:62], [0, 2500])

    def test_pairs_signal_uses_previous_distribution_and_exits_on_reversion(self):
        for price, expected in (("110", -3000), ("90", 3000)):
            d = history()
            for i, j in enumerate(["99", "101", "100", "101", "99", price], 55):
                d["BTC"][i]["close"] = j
            paths = rules.targets(d, PAIR, start=60)
            self.assertEqual(paths["BTC"][59:62], [0, expected, 0])
            self.assertEqual(paths["ETH"][59:62], [0, -expected, 0])
            self.assertEqual(paths["BNB"], [0] * 120)
            d["BTC"][58]["tradable"] = "false"
            self.assertEqual(rules.targets(d, PAIR, start=60)["BTC"][60], 0)

    def test_pair_timeout_and_unavailable_or_constant_reference(self):
        d = history()
        d["BTC"][58]["close"] = "99"
        for i in range(60, 65):
            d["BTC"][i]["close"] = str(120 + 10 * (i - 60))
        paths = rules.targets(d, PAIR, start=60)
        self.assertEqual(paths["BTC"][60:64], [-3000, -3000, -3000, 0])
        d["ETH"][61]["tradable"] = "false"
        paths = rules.targets(d, PAIR, start=60)
        self.assertEqual(paths["BTC"][61], 0)
        self.assertEqual(paths["ETH"][61], 0)
        d["BTC"][58]["close"] = "100"
        self.assertEqual(rules.targets(d, PAIR, start=60)["BTC"][60], 0)

    def test_budget_order_and_causality(self):
        rng = Random(124)
        d = market()
        reversed_assets = dict(reversed(list(d.items())))
        for family in rules.FAMILIES:
            for _ in range(10):
                gene = rules.spawn(rng, family, NAMES)
                result = rules.targets(d, gene, start=68)
                self.assertEqual(result, rules.targets(reversed_assets, gene, start=68))
                for t in (70, 91, 119):
                    prefix = {a: bars[:t] for a, bars in d.items()}
                    self.assertEqual(
                        rules.targets(prefix, gene, start=68),
                        {a: v[:t] for a, v in result.items()},
                    )
                for i in range(120):
                    weights = [v[i] for v in result.values()]
                    self.assertTrue(
                        all(type(x) is int and abs(x) <= 4000 for x in weights)
                    )
                    self.assertLessEqual(
                        sum(map(abs, weights)), 10000 if i >= 68 else 0
                    )
                    if family == "rotation":
                        self.assertGreaterEqual(min(weights), 0)
                    else:
                        self.assertEqual(sum(weights), 0)

    def test_invalid_or_incomplete_daily_grid(self):
        d = history()
        for start in (-1, True, 121, 0.0):
            with self.assertRaises(ValueError):
                rules.targets(d, STRENGTH, start=start)
        for name, field, value in [
            ("BTC", "close", "NaN"),
            ("BTC", "close", False),
            ("BTC", "close", "0"),
            ("ETH", "close", "inf"),
            ("BTC", "tradable", False),
            ("BTC", "time_utc", "2020-02-01T00:00:00Z"),
            ("ADA", "time_utc", "2020-02-01T00:00:00Z"),
        ]:
            d = history()
            d[name][5][field] = value
            with self.assertRaises(ValueError):
                rules.targets(d, PAIR, start=60)
        d = history()
        d["ETH"].pop()
        with self.assertRaises(ValueError):
            rules.targets(d, ROTATION, start=60)
