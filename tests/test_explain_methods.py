"""Synthetic-only tests for L32 daily contributions and snapshot references."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
from io import StringIO
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

import compare_methods as methods
import explain_methods as explain
from vision import DataError, sha


class ExplainMethodsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.root)
        cls.symbol = vision.SYMBOLS[0]
        cls.bars = dataset.read_dataset(cls.root, cls.version)[cls.symbol]
        hold = [methods.run_case(cls.bars, [1] * len(cls.bars), fee) for fee in (10, 20)]
        cls.benchmarks = [sha(methods.compact(h[1])) for h in hold]
        proposal = methods.candidate(cls.symbol, "sma-and-momentum", 12)
        cls.idea = methods.evaluate(dict(**proposal, seed=32101), cls.bars, hold)
        saved = methods.compact(dict(planned=[cls.idea], protocol=methods.PLAN_SHA,
                                    benchmarks={cls.symbol: cls.benchmarks}))
        cls.proof = dict(status="MATCH", evidenceSha256=sha(saved), engineSha256="a" * 64,
                         verifierSha256="b" * 64)
        cls.digest = sha(b"test summary")
        dataset.publish(cls.root / cls.digest, {"primary.json": saved})
        cls.args = ["--root", str(cls.root), "--dataset", cls.version, "--reports", str(cls.root),
                    "--sha256", cls.digest, "--arm", "planned", "--slot", "1", "--metric", "late"]

    def value(self, metric, day=None):
        return explain.explain_value(self.bars, self.idea, self.benchmarks, metric, day)

    def test_daily_components_reconstruct_each_saved_value(self):
        for metric, bps, lag, benchmark in [("edge", 10, 1, 0), ("stress", 20, 1, 1), ("late", 10, 2, 0)]:
            with self.subTest(metric=metric):
                result = self.value(metric)
                self.assertEqual(len(result["rows"]), 366)
                self.assertEqual(result["holdLedgerSha256"], self.benchmarks[benchmark])
                self.assertEqual((result["feeBps"], result["lagDays"]), (bps, lag))
                self.assertEqual(result["valueBps"], self.idea[metric])
                previous = dict(rule=10000, hold=10000)
                for row in result["rows"]:
                    for k in ("rule", "hold"):
                        entry = row[k]
                        self.assertEqual(entry["equityBefore"], previous[k])
                        self.assertAlmostEqual(entry["cost"], entry["notional"] * bps / 10000)
                        previous[k] = entry["equity"]
                    delta = row["rule"]["dailyReturn"] - row["hold"]["dailyReturn"]
                    self.assertEqual(row["contributionBps"], delta * 10000 / 366)
                self.assertAlmostEqual(math.fsum(r["contributionBps"] for r in result["rows"]),
                                       self.idea[metric], places=11)
                for k in ("rule", "hold"):
                    self.assertEqual(result["rows"][-1][k]["action"], "MARK")

    def test_single_date_keeps_the_yearly_denominator_and_previous_equity(self):
        full = self.value("late")
        for day, index in [(date(2020, 1, 1), 0), (date(2020, 2, 29), 59), (date(2020, 12, 31), 365)]:
            result = self.value("late", day)
            self.assertEqual(result["days"], 366)
            self.assertEqual(result["rows"], [full["rows"][index]])
            self.assertEqual(result["valueBps"], full["valueBps"])
        self.assertEqual(full["rows"][0]["rule"]["signalDay"], "2019-12-30")
        self.assertEqual(full["rows"][0]["hold"]["signalDay"], "2019-12-31")

    def test_cli_links_audited_evidence_to_the_exact_source_lines(self):
        with patch.object(explain, "audit", return_value=self.proof) as gate, \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(explain.main(self.args + ["--day", "2020-02-29"]), 0)
        gate.assert_called_once_with(self.root, self.version, self.root, self.digest)
        result = json.loads(out.getvalue())
        source = result["source"]
        self.assertIsNone(source["publicationUtc"])
        self.assertIsNone(source["author"])
        self.assertEqual(len(source["archives"]), 29)
        raw = (self.root / source["file"]).read_bytes()
        self.assertEqual(sha(raw), source["sourceSha256"])
        lines = raw.decode().splitlines()
        row, = result["rows"]
        self.assertEqual(lines[row["sourceLine"] - 1].split(",")[2], "2020-02-29")
        for name, day in (("rule", "2020-02-27"), ("hold", "2020-02-28")):
            signal = lines[row[name]["signalLine"] - 1].split(",")
            self.assertEqual((signal[2], signal[6]), (day, row[name]["signalClose"]))

    def test_wrong_ledger_or_aggregate_rejected_even_for_one_day(self):
        altered = deepcopy(self.idea)
        altered["late"] += 0.00001
        with self.assertRaisesRegex(DataError, "EXPLAIN_VALUE"):
            explain.explain_value(self.bars, altered, self.benchmarks, "late", date(2020, 1, 1))
        altered["ledgers"][2] = self.idea["ledgers"][0]
        with self.assertRaisesRegex(DataError, "EXPLAIN_LEDGER"):
            explain.explain_value(self.bars, altered, self.benchmarks, "late", None)
        with self.assertRaisesRegex(DataError, "EXPLAIN_LEDGER"):
            explain.explain_value(self.bars, self.idea, self.benchmarks[::-1], "stress", None)

    def test_wrong_source_line_or_shifted_archive_refused(self):
        changed = deepcopy(self.bars)
        changed[-1]["close"] = "999"
        with self.assertRaisesRegex(DataError, "EXPLAIN_SOURCE"):
            explain.source(self.root, self.version, self.symbol, changed)
        manifest = json.loads((self.root / "versions" / self.version / "manifest.json").read_bytes())
        manifest["series"][self.symbol]["pages"][-1]["last"] = "2021-01-01"
        raw = vision.encode(manifest)
        dataset.publish(self.root / "versions" / sha(raw), {"manifest.json": raw})
        with self.assertRaisesRegex(DataError, "EXPLAIN_ARCHIVE"):
            explain.source(self.root, sha(raw), self.symbol, self.bars)

    def test_blocked_audit_produces_no_partial_result(self):
        with patch.object(explain, "audit", return_value={"status": "BLOCKED"}), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as error:
            self.assertEqual(explain.main(self.args), 2)
        self.assertEqual((out.getvalue(), error.getvalue().strip()), ("", "EXPLAIN_BLOCKED"))

    def test_invalid_queries_rejected_before_data_access(self):
        with patch.object(explain, "audit") as gate:
            for args in (["--slot", "0"], ["--slot", "13"], ["--day", "2019-12-31"],
                         ["--day", "2021-01-01"]):
                with self.subTest(args=args), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                    self.assertEqual(explain.main(self.args + args), 2)
                    self.assertEqual(out.getvalue(), "")
        gate.assert_not_called()
