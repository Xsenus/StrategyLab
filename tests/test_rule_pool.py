"""Compare offline L28 identifiers against the research engine in the full suite."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "checks")]
from indicators import COMBOS  # noqa: E402
from night_audit import RULES  # noqa: E402
from research import candidate  # noqa: E402
from vision import SYMBOLS  # noqa: E402


class RulePoolTests(unittest.TestCase):
    def test_all_nightly_identifiers_match_engine(self):
        expected = {
            candidate(symbol, family, period)["id"]: (symbol, family, period)
            for symbol in SYMBOLS for family in COMBOS for period in range(5, 121)
        }
        self.assertEqual(RULES, expected)
