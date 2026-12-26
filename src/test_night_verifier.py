"""Exercise the publication boundary on artificial market data only."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import night_verifier as audit
from research import NIGHT, TRAIN_END, compare_arms, plan_night
from search import compact, search
from test_night import candles
from vision import DataError, SYMBOLS, sha

SPEC = dict(NIGHT, day="2026-12-22")
VERSION = sha(b"synthetic")


class PublicationTests(unittest.TestCase):
    def test_incorrect_aggregate_stops_real_publication(self):
        def changed(rows):
            result = compare_arms(rows)
            result["baseline"]["meanEdge"] += 10
            return result

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("search.read_dataset", return_value=candles()),
            patch("research.compare_arms", side_effect=changed),
        ):
            with self.assertRaisesRegex(DataError, "PUBLICATION_MISMATCH"):
                search(Path(tmp), SPEC, VERSION)
            self.assertEqual(list(Path(tmp).rglob("*.json")), [])

    def test_synthetic_source_survives_second_interpreter_and_training_window(self):
        from dataset import Series

        series = Series(candles())
        series.demo = True
        self.assertIs(json.loads(audit.freeze(series, SPEC, [], VERSION))["demo"], True)
        with tempfile.TemporaryDirectory() as tmp, patch("search.read_dataset", return_value=series):
            key = search(Path(tmp), SPEC, VERSION)
            report = json.loads((Path(tmp) / "search" / key / "summary.json").read_bytes())
        self.assertTrue(report["source"].startswith("DEMO"))
        self.assertTrue(all(row["proposal"]["source"].startswith("DEMO") for row in report["rows"]))
        self.assertNotIn("Binance", json.dumps(report))

    def test_frozen_calendar_and_training_boundary(self):
        series = candles()
        series[SYMBOLS[1]][-1]["extra"] = "excluded-column"
        request = audit.freeze(series, SPEC, [], VERSION)
        self.assertNotIn(b"excluded-column", request)
        self.assertEqual(set(json.loads(request)), {"series", "spec", "version", "previous"})
        with self.assertRaisesRegex(DataError, "TRAINING_LEAK"):
            plan_night(series, SPEC, [], None, None, dataset=VERSION)
        series[SYMBOLS[0]][TRAIN_END]["day_utc"] = "2021-01-01"
        with self.assertRaisesRegex(DataError, "DATE_LEAK"):
            audit.freeze(series, SPEC, [], VERSION)
        series[SYMBOLS[0]].pop()
        with self.assertRaisesRegex(DataError, "DATE_LEAK"):
            audit.freeze(series, SPEC, [], VERSION)

    def test_first_delayed_signal_cannot_see_its_execution_close(self):
        bars = candles()[SYMBOLS[0]]
        decision = TRAIN_END - 2

        def invalid(rows, family, period):
            targets = [0] * len(rows)
            if len(rows) > TRAIN_END:
                targets[decision] = int(float(rows[TRAIN_END]["close"]) > float(rows[decision]["close"]))
            return targets

        # Only the delayed scenario uses 30 December for the 1 January fill.
        self.assertEqual(invalid(bars, "sma-and-rsi", 12)[decision], 1)
        with patch.object(audit, "strategy", side_effect=invalid):
            with self.assertRaisesRegex(DataError, "AUDIT_SIGNAL_LEAK"):
                audit.causal_targets(bars, "sma-and-rsi", 12)

    def test_future_bar_in_one_interior_signal(self):
        def invalid(bars, family, period):
            targets = [0] * len(bars)
            if len(bars) > TRAIN_END + 51:
                targets[TRAIN_END + 50] = 1
            return targets

        with patch.object(audit, "strategy", side_effect=invalid):
            with self.assertRaisesRegex(DataError, "SIGNAL_LEAK"):
                audit.causal_targets(candles()[SYMBOLS[0]], "sma-and-rsi", 12)

    def test_receipt_requires_exact_report_and_detail_set(self):
        report = {"rows": [{"critic": {"verdict": "REJECT"}}]}
        details = {"one.json": b"{}"}
        body = compact(dict(report, fingerprint="expected"))
        good = SimpleNamespace(returncode=0, stdout=audit.receipt(report, details))
        with (
            patch.dict(os.environ, {"STRATEGYLAB_PASSWORD": "fake", "PYTHONPATH": "fake"}),
            patch.object(subprocess, "run", return_value=good) as run,
        ):
            audit.check_before_publish(b"input", "expected", body, details)
            env = run.call_args.kwargs["env"]
            self.assertNotIn("STRATEGYLAB_PASSWORD", env)
            self.assertNotIn("PYTHONPATH", env)
            self.assertEqual(run.call_args.kwargs["input"], b"input")
            for changed in ({}, {"one.json": b"[]"}, {**details, "extra.json": b"{}"}):
                with self.assertRaisesRegex(DataError, "MISMATCH"):
                    audit.check_before_publish(b"input", "expected", body, changed)
            with self.assertRaisesRegex(DataError, "MISMATCH"):
                audit.check_before_publish(b"input", "expected", body.replace(
                    b"REJECT", b"INVESTIGATE"
                ), details)
            with self.assertRaisesRegex(DataError, "FINGERPRINT"):
                audit.check_before_publish(b"input", "different", body, details)

    def test_timeout_unavailable_and_lookahead_status(self):
        for error in (subprocess.TimeoutExpired("verify", 180), OSError()):
            with patch.object(subprocess, "run", side_effect=error):
                with self.assertRaisesRegex(DataError, "UNAVAILABLE"):
                    audit.check_before_publish(b"{}", "key", b"{}", {})
        for code, expected in ((3, "UNAVAILABLE"), (4, "SIGNAL_LEAK")):
            with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=code)):
                with self.assertRaisesRegex(DataError, expected):
                    audit.check_before_publish(b"{}", "key", b"{}", {})


if __name__ == "__main__":
    unittest.main()
