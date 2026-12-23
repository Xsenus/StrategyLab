"""Source identity, provenance and boundaries for nightly proposals."""

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from idea_catalog import DEFINITIONS, catalog, passport
from indicators import COMBOS, SINGLE
from research import TEST, candidate
from vision import DataError, SYMBOLS, encode, sha


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = catalog("a" * 64, TEST)
        self.catalog_id = sha(encode(self.catalog))
        self.day = "2026-12-22"
        self.idea = candidate(SYMBOLS[0], COMBOS[0], 20)

    def test_sources_link_to_the_local_implementation(self):
        self.assertEqual(set(SINGLE), set(self.catalog["sources"]))
        for entry in self.catalog["sources"].values():
            for field in ("rule", "mechanism", "limitation"):
                self.assertTrue(entry[field].strip())
            for module in entry["modules"]:
                body = Path(__file__).with_name(module + ".py").read_bytes()
                self.assertEqual(self.catalog["implementation"][module], sha(body))
        scope = self.catalog["scope"]
        self.assertEqual(scope["trainingThrough"], "2019-12-31")
        self.assertEqual(scope["diagnosticFrom"], "2020-01-01")
        self.assertEqual(scope["diagnosticThrough"], "2020-12-31")

    def test_all_ideas_have_unique_semantic_keys(self):
        keys = set()
        for symbol in SYMBOLS:
            for family in COMBOS:
                for n in range(5, 121):
                    idea = candidate(symbol, family, n)
                    item = passport(idea, self.day, self.catalog_id)
                    self.assertLessEqual(set(item["components"]), set(DEFINITIONS))
                    self.assertEqual(item["falsifier"]["minCycles"], 10)
                    self.assertEqual(item["falsifier"]["stressBps"], 20)
                    keys.add(item["semanticKey"])
        self.assertEqual(len(keys), 4872)

    def test_method_day_and_dataset_do_not_rename_the_idea(self):
        first = passport(self.idea, self.day, self.catalog_id)
        changed = sha(encode(catalog("b" * 64, TEST)))
        again = passport(dict(self.idea, id="alias", arm="baseline"), "2026-12-23", changed)
        self.assertEqual(first["semanticKey"], again["semanticKey"])
        self.assertNotEqual(first["catalogSha256"], again["catalogSha256"])
        self.assertNotEqual(first["proposedOn"], again["proposedOn"])

    def test_invalid_boundaries_and_inputs(self):
        with patch.dict(DEFINITIONS, {"extra": ()}), self.assertRaises(DataError):
            catalog("a" * 64, TEST)
        with self.assertRaises(DataError):
            catalog("a" * 64, date(2021, 1, 1))
        with self.assertRaises(DataError):
            catalog("latest", TEST)
        for override in (
            dict(family="sma-and-rsi; run"), dict(period=True), dict(period=121),
            dict(symbol="ALT"), dict(family="sma-and-sma"),
        ):
            with self.subTest(override=override), self.assertRaises(DataError):
                passport(dict(self.idea, **override), self.day, self.catalog_id)
        with self.assertRaises(DataError):
            passport(self.idea, "20261222", self.catalog_id)
        with self.assertRaises(DataError):
            passport(self.idea, self.day, "invalid")


if __name__ == "__main__":
    unittest.main()
