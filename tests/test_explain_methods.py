"""Synthetic-only tests for L32 daily contributions and snapshot references."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
from io import StringIO
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, fake_zip, response, vision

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

    def test_archive_replay_identifies_execution_and_both_signals_without_network(self):
        with patch.object(explain, "audit", return_value=self.proof), \
                patch.object(vision, "Client", side_effect=AssertionError("network")), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(explain.main(self.args + ["--day", "2020-03-01", "--verify-archives"]), 0)
        result = json.loads(out.getvalue())
        self.assertNotIn("demo", result)
        source = result["source"]
        self.assertEqual(source["archiveVerification"],
                         dict(status="MATCH", months=29, rows=len(self.bars)))
        self.assertIsNone(source["publicationUtc"])
        self.assertIsNone(source["author"])
        first = source["archives"]["2018-08"]
        self.assertEqual((first["firstArchiveLine"], first["firstSourceLine"], first["rows"]),
                         (24, 2, 8))
        row, = result["rows"]
        self.assertEqual(row["archive"], dict(month="2020-03", line=1))
        self.assertEqual(row["rule"]["signalArchive"], dict(month="2020-02", line=28))
        self.assertEqual(row["hold"]["signalArchive"], dict(month="2020-02", line=29))
        for ref, line in ((row["archive"], row["sourceLine"]),
                          (row["rule"]["signalArchive"], row["rule"]["signalLine"]),
                          (row["hold"]["signalArchive"], row["hold"]["signalLine"])):
            archive = source["archives"][ref["month"]]
            self.assertEqual(archive["firstSourceLine"] + ref["line"] - archive["firstArchiveLine"], line)
            self.assertEqual(sha((self.root / archive["file"]).read_bytes()), archive["sha256"])
            self.assertTrue(archive["file"].endswith(archive["member"][:-4] + ".zip"))
            self.assertTrue(archive["url"].endswith(Path(archive["file"]).name))

    def test_portable_demo_keeps_archive_pins_without_provider_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "copy"
            shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("latest"))
            old = root / "versions" / self.version
            release = json.loads((old / "manifest.json").read_bytes())
            release.update(demo=True, usage="StrategyLab synthetic data (DEMO)", terms=None, license=None)
            for item in release["series"].values():
                for page in item["pages"]:
                    page["demo"] = True

            def publish():
                raw = vision.encode(release)
                dataset.publish(root / "versions" / sha(raw), {
                    "manifest.json": raw, "quality.json": (old / "quality.json").read_bytes()})
                return sha(raw)

            version = publish()
            for archives in (False, True):
                with patch.object(explain, "audit", return_value=dict(self.proof, demo=True)):
                    detail = explain.explain(root, version, root, self.digest, "planned", 1,
                                             "late", date(2020, 1, 1), verify_archives=archives)
                self.assertIs(detail["demo"], True)
                self.assertIs(detail["source"]["demo"], True)
                self.assertNotIn(vision.HOST, json.dumps(detail))
                pages = detail["source"]["archives"]
                self.assertEqual(len(pages), 29)
                self.assertTrue(all("url" not in entry for entry in pages.values()))
                self.assertEqual("file" in pages["2020-12"], archives)

            # A BTC explanation must still reject inconsistent ETH attribution.
            release["series"]["ETH/USDT"]["demo"] = False
            with self.assertRaisesRegex(DataError, "^EXPLAIN_SOURCE$"):
                explain.source(root, publish(), self.symbol, self.bars)
            del release["series"]["ETH/USDT"]["demo"]
            release["series"][self.symbol]["pages"][0]["url"] = "invalid"
            with self.assertRaisesRegex(DataError, "^EXPLAIN_ARCHIVE$"):
                explain.source(root, publish(), self.symbol, self.bars, verify_archives=True)

    def test_missing_last_archive_blocks_one_day_without_changing_default_or_repairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "copy"
            shutil.copytree(self.root, root)
            info = explain.source(root, self.version, self.symbol, self.bars)
            self.assertNotIn("archiveVerification", info)
            last = info["archives"]["2020-12"]["sha256"]
            path = next((root / "archives" / last).glob("*.zip"))
            path.unlink()
            args = ["--root", str(root), *self.args[2:], "--day", "2020-01-01"]
            with patch.object(explain, "audit", return_value=self.proof), \
                    patch.object(vision, "Client", side_effect=AssertionError("network")), \
                    redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(explain.main(args + ["--verify-archives"]), 2)
                self.assertEqual((out.getvalue(), err.getvalue().strip()), ("", "EXPLAIN_ARCHIVE_PATH"))
                self.assertEqual(explain.main(args), 0)
            self.assertEqual(json.loads(out.getvalue())["source"], info)
            self.assertFalse(path.exists())

    def test_archive_proof_content_size_and_rehashed_data(self):
        month = next(vision.months())
        name = vision.endpoint(self.symbol, month).rsplit("/", 1)[1]
        saved = json.loads((self.root / "versions" / self.version / "manifest.json").read_bytes())
        page = saved["series"][self.symbol]["pages"][0]
        original = fake_zip(name)
        self.assertEqual(sha(original), page["sha256"])
        adjusted = fake_zip(name, adjust=1)
        for data, digest, member, error in (
                (original, page["sha256"], "other.zip", "EXPLAIN_ARCHIVE_PROOF"),
                (original, "a" * 64, name, "EXPLAIN_ARCHIVE_DIGEST"),
                (b"x" * (vision.LIMIT + 1), page["sha256"], name, "EXPLAIN_ARCHIVE_SIZE"),
                (b"bad zip", sha(b"bad zip"), name, "ZIP_FORMAT"),
                (adjusted, sha(adjusted), name, "EXPLAIN_ARCHIVE_ROWS")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                path = root / "archives" / digest / name
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
                path.with_suffix(".zip.CHECKSUM").write_bytes(f"{digest}  {member}\n".encode())
                lines = [vision.HEADER] + [",".join(b[k] for k in vision.HEADER.split(","))
                                            for b in self.bars]
                with self.assertRaisesRegex(DataError, error):
                    explain.verify_month(root, self.symbol, month, dict(page, sha256=digest), lines)

    def test_only_physical_newlines_can_identify_monthly_rows(self):
        month = next(vision.months())
        url = f"https://{vision.HOST}{vision.endpoint(self.symbol, month)}"
        name = url.rsplit("/", 1)[1]
        info = explain.source(self.root, self.version, self.symbol, self.bars)
        lines = (self.root / info["file"]).read_bytes().decode("ascii").splitlines()
        for separator in ("\n", "\r\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e"):
            with self.subTest(separator=repr(separator)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                body = fake_zip(name, transform=lambda rows: [separator.join(rows)])
                page = dict(sha256=sha(body), url=url)
                dataset.publish(root / "archives" / sha(body), {
                    name: body, name + ".CHECKSUM": f"{sha(body)}  {name}\n".encode()})
                if separator in ("\n", "\r\n", "\r"):
                    entry = explain.verify_month(root, self.symbol, month, page, lines)
                    self.assertEqual((entry["firstArchiveLine"], entry["firstSourceLine"]), (24, 2))
                else:
                    with self.assertRaisesRegex(DataError, "EXPLAIN_ARCHIVE_LINES"):
                        explain.verify_month(root, self.symbol, month, page, lines)

    def test_merged_csv_must_have_physical_lines_too(self):
        info = explain.source(self.root, self.version, self.symbol, self.bars)
        original = (self.root / info["file"]).read_bytes()
        with patch.object(explain, "verified", side_effect=lambda path, digest:
                          original.replace(b"\n", b"\v") if path.name == "source.csv"
                          else dataset.verified(path, digest)):
            with self.assertRaisesRegex(DataError, "EXPLAIN_SOURCE_LINES"):
                explain.source(self.root, self.version, self.symbol, self.bars, verify_archives=True)

    def test_rehashed_month_cannot_explain_unchanged_source_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "copy"
            shutil.copytree(self.root, root)
            data = json.loads((root / "versions" / self.version / "manifest.json").read_bytes())
            page = data["series"][self.symbol]["pages"][-1]
            name = page["url"].rsplit("/", 1)[1]
            body = fake_zip(name, adjust=1)
            page["sha256"] = sha(body)
            dataset.publish(root / "archives" / sha(body), {
                name: body, name + ".CHECKSUM": response(page["url"] + ".CHECKSUM", adjust=1)})
            changed = vision.encode(data)
            dataset.publish(root / "versions" / sha(changed), {"manifest.json": changed})
            with self.assertRaisesRegex(DataError, "EXPLAIN_ARCHIVE_ROWS"):
                explain.source(root, sha(changed), self.symbol, self.bars, verify_archives=True)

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
