"""Exercise offline DEMO preparation with the real .NET daily importer."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_history as demo  # noqa: E402
import dataset  # noqa: E402
import decision_journal  # noqa: E402
from explain_methods import source  # noqa: E402
import portfolio  # noqa: E402
import vision  # noqa: E402


class DemoHistory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.enterClassContext(patch.object(dataset, "download", side_effect=AssertionError("download")))
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = cls.base / "данные" / "demo history"
        out = io.StringIO()
        with redirect_stdout(out):
            code = demo.main(["--destination", str(cls.root)])
        if code:
            raise AssertionError("DEMO generation failed")
        cls.result = json.loads(out.getvalue())

    def test_pinned_profiles_markers_and_each_local_archive(self):
        self.assertEqual((self.result["status"], self.result["scope"]), ("DEMO_READY", "demo"))
        previous = {}
        for validation, name, root, last, days, months in (
            (False, "development", self.root, "2020-12-31", 861, 29),
            (True, "validation", self.root / "validation", "2023-12-31", 1956, 65),
        ):
            self.assertEqual((root / demo.DEMO).read_bytes(), demo.LABEL)
            self.assertTrue(decision_journal.check_scope(root, "demo"))
            with self.assertRaisesRegex(vision.DataError, "^DECISION_SCOPE$"):
                decision_journal.check_scope(root, "research")
            self.assertFalse((root / "cache").exists())
            version = dataset.latest(root)
            self.assertEqual(self.result[name], dict(dataset=version, first="2018-08-24",
                                                     last=last, rowsPerSymbol=days))
            folder = root / "versions" / version
            manifest = json.loads(dataset.verified(folder / "manifest.json", version))
            self.assertIs(manifest["demo"], True)
            self.assertIn("DEMO", manifest["usage"])
            self.assertIsNone(manifest["terms"])
            self.assertIsNone(manifest["license"])
            quality = json.loads(dataset.verified(folder / "quality.json", manifest["quality_sha256"]))
            series = dataset.read_dataset(root, version, validation=validation)
            self.assertIs(series.demo, True)
            for symbol in vision.SYMBOLS:
                bars = series[symbol]
                self.assertEqual((len(bars), bars[-1]["day_utc"]), (days, last))
                self.assertGreater(quality[symbol]["zero_volume_days"], 0)
                pages = manifest["series"][symbol]["pages"]
                self.assertTrue(all(page["demo"] is True for page in pages))
                proof = source(root, version, symbol, bars, verify_archives=True, validation=validation)
                self.assertIs(proof["demo"], True)
                self.assertEqual(proof["archiveVerification"], dict(status="MATCH", months=months, rows=days))
                if validation:
                    self.assertEqual(previous[symbol], bars[:861])
                else:
                    previous[symbol] = bars

    def test_history_search_and_portable_view_preserve_demo_attribution(self):
        import history
        import lab_view
        import search

        version = self.result["development"]["dataset"]
        result = history.backtest(self.root, version)
        self.assertIs(result["demo"], True)
        report = Path(result["report"])
        text = report.read_text(encoding="utf-8")
        self.assertIn("DEMO", text.splitlines()[0])
        self.assertNotIn("Binance", text)
        meta = json.loads(report.with_name("manifest.json").read_bytes())
        self.assertIs(meta["demo"], True)
        self.assertIsNone(meta["terms"])
        self.assertNotIn("Binance", meta["data_credit"])
        spec = dict(search.FIXED, mode="explore", symbol="BTC", family="sma", max=20)
        digest = search.search(self.root, spec, version)
        summary = json.loads((self.root / "search" / digest / "summary.json").read_bytes())
        self.assertTrue(summary["source"].startswith("DEMO"))
        self.assertTrue(lab_view.render(self.root, [digest])["demo"])

    def test_each_pair_trades_and_hits_nontradable_days(self):
        for validation, root, begin, expected in (
            (False, self.root, vision.SCORE, [(17, 8), (18, 9)]),
            (True, self.root / "validation", vision.STOP, [(24, 11), (26, 13)]),
        ):
            series = dataset.read_dataset(root, dataset.latest(root), validation=validation)
            first = (begin - vision.START).days
            for symbol, counts in zip(vision.SYMBOLS, expected, strict=True):
                bars = series[symbol]
                prices = [bar["close"] for bar in bars]
                trade = [bar["tradable"] == "true" for bar in bars]
                targets = portfolio.signals(prices, "momentum", 20)
                metrics, ledger = portfolio.simulate(list(map(float, prices)), targets, trade, first, 10)
                blocked = [i for i, row in enumerate(ledger, first) if row["action"] == "BLOCKED"]
                self.assertTrue(all(not trade[i] for i in blocked))
                self.assertEqual((metrics["fills"], len(blocked)), counts)
                self.assertTrue({"BUY", "SELL"} <= {row["action"] for row in ledger})

    def test_no_live_sync_or_unmarked_input_injection(self):
        for validation, root in ((False, self.root), (True, self.root / "validation")):
            for refresh in (False, True):
                with self.assertRaisesRegex(vision.DataError, "^DEMO_SCOPE$"):
                    dataset.sync(root, refresh, validation=validation)
        with self.assertRaisesRegex(vision.DataError, "^DEMO_SCOPE$"):
            dataset.sync(self.base / "unmarked", demo_inputs={})
        for first in (date(2024, 1, 1), date(2025, 1, 1)):
            with self.assertRaisesRegex(vision.DataError, "^OUTSIDE_DEVELOPMENT$"):
                demo.archive("BTC/USDT", first, True)

    def test_standalone_release_without_latest_blocks_both_live_profiles_before_writes(self):
        import shutil

        for validation in (False, True):
            target = self.base / f"standalone-{validation}"
            prefix = Path("validation") if validation else Path()
            shutil.copytree(self.root / prefix / "versions", target / prefix / "versions")
            before = list(target.rglob("*"))
            for mode in (False, True):
                path = target / "validation" if mode else target
                with self.assertRaisesRegex(vision.DataError, "^DEMO_SCOPE$"):
                    dataset.sync(path, validation=mode)
            self.assertEqual(list(target.rglob("*")), before)

    def test_missing_marker_and_invalid_manifest_flag_fail_closed(self):
        root = self.base / "without-marker"
        original = self.root / "versions" / dataset.latest(self.root)
        manifest = json.loads((original / "manifest.json").read_bytes())
        for flag, error in ((True, "DEMO_SCOPE"), (1, "UNSUPPORTED_DATASET"), (None, "UNSUPPORTED_DATASET")):
            body = vision.encode(dict(manifest, demo=flag))
            version = vision.sha(body)
            dataset.publish(root / "versions" / version, {
                "manifest.json": body, "quality.json": (original / "quality.json").read_bytes(),
            })
            (root / "latest").write_text(version, encoding="ascii")
            with self.assertRaisesRegex(vision.DataError, "^" + error + "$"):
                dataset.sync(root)
            if flag is not True:
                with self.assertRaisesRegex(vision.DataError, "^UNSUPPORTED_DATASET$"):
                    dataset.read_dataset(root, version)

    def test_existing_destination_and_concurrent_writer_are_preserved(self):
        empty = self.base / "empty"
        empty.mkdir()
        for existing in (empty, self.root, self.root / "latest"):
            with self.assertRaisesRegex(vision.DataError, "^DEMO_DESTINATION$"):
                demo.create(existing)
        self.assertEqual(list(empty.iterdir()), [])
        destination = self.base / "race"
        publish = demo.publish_new

        def race(stage, target, code):
            target.mkdir()
            publish(stage, target, code)

        with (patch.object(demo, "publish_new", race),
              self.assertRaisesRegex(vision.DataError, "^DEMO_DESTINATION$")):
            demo.create(destination)
        self.assertEqual(list(destination.iterdir()), [])

    def test_bad_checksum_cannot_reach_import_or_publication(self):
        original = demo.archive

        def corrupt(symbol, first, validation, *, review_case):
            replies = original(symbol, first, validation, review_case=review_case)
            replies[vision.endpoint(symbol, first, validation)] += b"altered"
            return replies

        destination = self.base / "invalid-archive"
        with (patch.object(demo, "archive", corrupt),
              patch.object(dataset, "import_pair", side_effect=AssertionError("import")),
              self.assertRaisesRegex(vision.DataError, "CHECKSUM_MISMATCH")):
            demo.create(destination)
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.base.glob(".pending-demo-*")))

    def test_both_markers_precede_generation_and_failure_publishes_nothing(self):
        def fail(root, validation, *, review_case):
            self.assertFalse(review_case)
            stage = root.parent if validation else root
            for folder in (stage, stage / "validation"):
                self.assertEqual((folder / demo.DEMO).read_bytes(), demo.LABEL)
            if validation:
                raise OSError("private filename")

        output = io.StringIO()
        destination = self.base / "failed"
        with patch.object(demo, "prepare_profile", fail), redirect_stderr(output):
            self.assertEqual(demo.main(["--destination", str(destination)]), 3)
        self.assertEqual(json.loads(output.getvalue()), dict(status="DEMO_FAILED", error="DEMO_PREPARATION"))
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.base.glob(".pending-demo-*")))
