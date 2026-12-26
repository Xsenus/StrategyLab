"""Real local replay on synthetic monthly members only."""

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

import explain_validation as trace
import lab_view
import search


class ExplainValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.data = cls.root / "validation"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.data, validation=True)
        cls.digest = search.search(cls.root, search.FIXED, cls.version)
        cls.folder = cls.root / "search" / cls.digest
        cls.commit = subprocess.check_output(["git", "-C", dataset.ROOT, "rev-parse", "HEAD"], text=True).strip()
        cls.summary = json.loads((cls.folder / "summary.json").read_bytes())
        cls.params = [cls.root, cls.version, cls.digest, cls.commit]
        cls.rule = "BTC-sma-20"
        (cls.data / "latest").write_text("wrong", encoding="ascii")
        with patch.object(vision.Client, "get", side_effect=AssertionError("network")):
            cls.checked = trace.verify(*cls.params)

    def test_verified_validation_card_command_is_opt_in_and_requires_matching_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "Отчёт.html"
            for revision in ("HEAD", "0" * 40):
                with self.assertRaisesRegex(vision.DataError, "TRACE_COMMIT"):
                    lab_view.render(self.root, [self.digest], output=target, producer_commit=revision)
                self.assertFalse(target.exists())
            plain = lab_view.render(self.root, [self.digest])
            ordinary = Path(plain["html"]).read_text(encoding="utf-8")
            self.assertNotIn("src/validation_view.py", ordinary)
            self.assertEqual(ordinary.count(lab_view.comparison_link()), 1)
            result = lab_view.render(self.root, [self.digest], output=target, producer_commit=self.commit)
            body = target.read_text(encoding="utf-8")
            self.assertEqual(vision.sha(target.read_bytes()), result["sha256"])
            self.assertIn("src/validation_view.py", body)
            self.assertEqual(body.count(lab_view.comparison_link()), 1)
            self.assertIn('r.id, "' + self.commit + '");', body)
            self.assertNotIn(str(self.root), body)
            self.assertNotEqual(result["sha256"], plain["sha256"])

    @unittest.skipUnless(shutil.which("node"), "Node.js required for the offline comparison fixture")
    def test_compare_selected_rule_binds_series_and_retains_manual_selection(self):
        plain = lab_view.render(self.root, [self.digest])
        subprocess.run(["node", str(Path(__file__).with_name("lab_rule_link.cjs")), plain["html"]],
                       check=True, timeout=15)

    def test_calendar_all_scenarios_and_reduction(self):
        for key in (self.rule, "ETH-momentum-60", "BTC-sma-100"):
            saved = next(r for r in self.summary["rows"] if r["id"] == key)
            for metric, cost, lag in (("edge", 10, 1), ("stress", 20, 1), ("late", 10, 2)):
                with self.subTest(key=key, metric=metric):
                    report = trace.explain(self.checked, key, metric)
                    self.assertEqual(len(report["rows"]), 1095)
                    self.assertEqual((report["feeBps"], report["lagDays"]), (cost, lag))
                    self.assertEqual(report["valueBps"], saved[metric])
                    self.assertAlmostEqual(math.fsum(r["contributionBps"] for r in report["rows"]), saved[metric])
                    self.assertEqual(report["rows"][-1]["day"], "2023-12-31")
                    self.assertEqual(report["rows"][-1]["rule"]["action"], "MARK")
                    self.assertEqual(report["source"]["archiveVerification"], dict(status="MATCH", months=65, rows=1956))
                    self.assertIsNone(report["source"]["publicationUtc"])
                    self.assertIsNone(report["source"]["author"])
                    self.assertEqual(report["producer"]["revision"], self.commit)
                    self.assertEqual(len(report["producer"]["files"]), 10)
                    self.assertEqual(len(report["folds"]), 6)
                    for length, values in report["adjusted"].items():
                        self.assertEqual(values["p"], (1 + values["atLeast"]) / 2000)
                        self.assertEqual(values["p"], saved["p"][length])
                    if not report["producer"]["shallow"]:
                        self.assertTrue(report["producer"]["files"]["src/search.py"]["lastChange"]["author"])
                    for r in report["rows"]:
                        cmp = r["rule"]["comparison"]
                        self.assertEqual(int(Decimal(cmp["left"]) > Decimal(cmp["right"])), r["rule"]["signal"])
                        for side, delay in (("rule", lag), ("hold", 1)):
                            entry = r[side]
                            self.assertEqual(entry["signalLine"], r["sourceLine"] - delay)
                            self.assertAlmostEqual(entry["cost"], entry["notional"] * cost / 10000)
                            self.assertEqual(entry["signalArchive"]["month"], entry["signalDay"][:7])
                            self.assertEqual(entry["signalArchive"]["line"], int(entry["signalDay"][-2:]))

    def test_filtered_cli_checks_both_instruments_and_preserves_input(self):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()}
        out, err = StringIO(), StringIO()
        with patch.object(vision.Client, "get", side_effect=AssertionError), redirect_stdout(out), redirect_stderr(err):
            code = trace.main(["--root", str(self.root), "--dataset", self.version, "--sha256", self.digest,
                               "--commit", self.commit, "--rule", self.rule, "--metric", "late", "--day", "2021-01-01"])
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = json.loads(out.getvalue())
        self.assertNotIn("demo", result)
        self.assertTrue(all(vision.HOST in page["url"] for page in result["source"]["archives"].values()))
        self.assertEqual(result["checked"], dict(archives=130, rows=3912, variants=36, files=38))
        row, = result["rows"]
        self.assertEqual(row["rule"]["signalDay"], "2020-12-30")
        self.assertEqual(row["hold"]["signalDay"], "2020-12-31")
        self.assertEqual(row["archive"], dict(month="2021-01", line=1))
        self.assertEqual(row["rule"]["signalArchive"], dict(month="2020-12", line=30))
        self.assertEqual(row["rule"]["equityBefore"], 10000)
        self.assertEqual(row["rule"]["comparison"]["first"], "2020-12-11")
        self.assertEqual(row["rule"]["assumedSignalAvailableUtc"], "2020-12-31T00:00:00Z")
        self.assertEqual(row["assumedAvailableUtc"], "2021-01-02T00:00:00Z")
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()})

    def test_validation_checks_both_original_marker_locations_before_replay(self):
        for folder in (self.root, self.data):
            marker = folder / dataset.DEMO_MARKER
            marker.touch()
            try:
                with self.subTest(folder=folder.name), self.assertRaisesRegex(vision.DataError, "^EXPLAIN_SOURCE$"):
                    trace.verify(*self.params)
            finally:
                marker.unlink()

    def test_transferred_validation_demo_has_local_archive_references_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "validation"
            shutil.copytree(self.data, data, ignore=shutil.ignore_patterns("latest"))
            old = data / "versions" / self.version
            release = json.loads((old / "manifest.json").read_bytes())
            release.update(demo=True, usage="StrategyLab synthetic data (DEMO)", terms=None, license=None)
            for item in release["series"].values():
                for page in item["pages"]:
                    page["demo"] = True
            raw = vision.encode(release)
            version = vision.sha(raw)
            dataset.publish(data / "versions" / version, {
                "manifest.json": raw, "quality.json": (old / "quality.json").read_bytes()})
            digest = search.search(root, search.FIXED, version)
            verified = trace.verify(root, version, digest, self.commit)
            detail = trace.explain(verified, self.rule, "late", vision.STOP)
            self.assertIs(detail["demo"], True)
            self.assertIs(detail["source"]["demo"], True)
            self.assertEqual(detail["source"]["author"], "StrategyLab · DEMO")
            self.assertEqual(detail["checked"]["archives"], 130)
            self.assertNotIn(vision.HOST, json.dumps(detail))
            for info in verified.sources.values():
                for page in info["archives"].values():
                    self.assertNotIn("url", page)
                    self.assertEqual(vision.sha((data / page["file"]).read_bytes()), page["sha256"])

    def test_no_read_for_dates_outside_validation_or_unknown_rule(self):
        for args in (["--day", "2020-12-31"], ["--day", "2024-01-01"], ["--rule", "../../missing"]):
            out, err = StringIO(), StringIO()
            with patch.object(trace, "verify", side_effect=AssertionError), redirect_stdout(out), redirect_stderr(err):
                code = trace.main(["--root", str(self.root), "--dataset", self.version, "--sha256", self.digest,
                                   "--commit", self.commit, "--rule", self.rule, "--metric", "edge", *args])
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertNotIn(str(self.root), err.getvalue())

    def test_warmup_and_other_pair_archive_are_mandatory(self):
        pair = self.checked.sources["ETH/USDT"]
        for month in ("2018-08", "2023-12"):
            path = self.data / pair["archives"][month]["file"]
            before = path.read_bytes()
            try:
                path.write_bytes(before + b"x")
                with self.assertRaisesRegex(vision.DataError, "EXPLAIN_ARCHIVE_DIGEST"):
                    trace.verify(*self.params)
            finally:
                path.write_bytes(before)

    def test_mismatch_and_unrelated_variant_never_emit_a_value(self):
        with self.assertRaisesRegex(vision.DataError, "TRACE_COMMIT"):
            trace.verify(*self.params[:-1], "--help")
        with self.assertRaisesRegex(vision.DataError, "TRACE_DATASET"):
            trace.verify(self.root, "0" * 64, self.digest, self.commit)
        path = self.folder / "ETH-momentum-60.json"
        raw = path.read_bytes()
        try:
            path.write_bytes(raw + b" ")
            with self.assertRaisesRegex(vision.DataError, "DIGEST_MISMATCH"):
                trace.verify(*self.params)
        finally:
            path.write_bytes(raw)

    def test_rehashed_report_with_wrong_revision_or_changed_neighbor(self):
        for cause in ("TRACE_PRODUCER", "TRACE_REPLAY"):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                shutil.copytree(self.data, root / "validation")
                data = json.loads((self.folder / "summary.json").read_bytes())
                if cause == "TRACE_PRODUCER":
                    data["fingerprint"] = "0" * 64
                else:
                    other = next(r for r in data["rows"] if not r["core"] and r["symbol"] == "ETH/USDT")
                    other["late"] += 0.1
                raw = search.compact(data)
                digest = vision.sha(raw)
                folder = root / "search" / digest
                shutil.copytree(self.folder, folder)
                (folder / "summary.json").write_bytes(raw)
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = trace.main(["--root", str(root), "--dataset", self.version, "--sha256", digest,
                                       "--commit", self.commit, "--rule", self.rule, "--metric", "edge",
                                       "--day", "2021-01-01"])
                self.assertEqual((code, out.getvalue(), err.getvalue().strip()), (2, "", cause))

    def test_strict_signal_and_timestamps(self):
        bars = [dict(day_utc="2020-12-30", close="1000000000000000.000000000001"),
                dict(day_utc="2020-12-31", close="1000000000000000.000000000002")]
        trace.operands(bars, 1, "sma", 2, 1)
        trace.operands(bars, 1, "momentum", 1, 1)
        with self.assertRaisesRegex(vision.DataError, "TRACE_SIGNAL"):
            trace.operands(bars, 1, "momentum", 1, 0)
        with self.assertRaisesRegex(vision.DataError, "TRACE_TIME"):
            trace.utc("2021-01-01")
