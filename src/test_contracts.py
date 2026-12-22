import json
import tempfile
import unittest
from pathlib import Path
from contracts import read_experiment, InvalidExperiment, validate

ROOT = Path(__file__).resolve().parents[1]


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.valid = read_experiment(ROOT / "experiment.json")[0]

    def rejects(self, patch, code):
        with self.assertRaises(InvalidExperiment) as err:
            validate({**self.valid, **patch})
        self.assertEqual(err.exception.code, code)

    def test_unknown_fields(self):
        self.rejects({"script": "anything.py"}, "UNKNOWN_FIELD")
        self.rejects({"series": {**self.valid["series"], "path": "x"}}, "UNKNOWN_FIELD")

    def test_seed_types(self):
        for seed in [-1, 4.5, True, 2**32]:
            self.rejects({"series": {"SIM-A": seed, "SIM-B": 7}}, "INVALID_SEED")
        self.rejects({"series": {"SIM-A": 7, "SIM-B": 7}}, "DUPLICATE_SEED")

    def test_grid(self):
        for arr, code in [
            ([], "EMPTY_GRID"),
            ([10, 10], "DUPLICATE_VARIANT"),
            ([True], "INVALID_WINDOW"),
            ([-1], "INVALID_WINDOW"),
            (list(range(2, 32)), "GRID_LIMIT"),
        ]:
            self.rejects({"lookbacks": {"sma": arr, "momentum": [3]}}, code)

    def test_types_and_calendar(self):
        for k, v, code in [
            ("days", 10001, "INVALID_DURATION"),
            ("schema", True, "EXPECTED_ONE"),
            ("execution_lag_bars", 1.0, "EXPECTED_ONE"),
            ("cost_bps", [10.0, 20], "INVALID_COSTS"),
            ("holdout_fraction", float("nan"), "INVALID_FRACTION"),
            ("start_utc", "20210101", "INVALID_DATE"),
            ("start_utc", "2021-02-29", "INVALID_DATE"),
            ("start_utc", "9999-01-01", "INVALID_DATE"),
        ]:
            self.rejects({k: v}, code)

    def test_incomplete(self):
        for key in self.valid:
            with self.assertRaisesRegex(InvalidExperiment, "MISSING_FIELD"):
                validate({k: v for k, v in self.valid.items() if k != key})

    def test_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "input.json"
            for content, code in [
                ('{"x":1,"x":2}', "DUPLICATE_KEY"),
                ("[", "INVALID_JSON"),
                (" " * 65537, "FILE_LIMIT"),
                ("[]", "OBJECT_REQUIRED"),
            ]:
                p.write_text(content, encoding="utf8")
                with self.assertRaisesRegex(InvalidExperiment, code):
                    read_experiment(p)
            p.write_text(json.dumps(self.valid), encoding="utf8")
            self.assertEqual(read_experiment(p)[0], self.valid)
