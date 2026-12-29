"""Exercise the actual manual producer and replay with synthetic development candles."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import catalog_search as catalog
from dataset import Series
import language_lab
from search_checkpoint import compact
from test_night import candles
import verify_catalog as replay
from vision import DataError, sha


VERSION = "a" * 64


def snapshot(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in root.rglob("*")
    }


class ManualReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.series = candles()
        for bars in cls.series.values():
            for i, bar in enumerate(bars):
                bar["volume"] = str(7 + i % 29)
        cls.source = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.source / "latest").write_text(VERSION, encoding="ascii")
        out = io.StringIO()
        with (
            patch.object(catalog, "default_root", return_value=cls.source),
            patch.object(catalog, "read_dataset", return_value=cls.series),
            patch.object(sys, "argv", ["catalog_search.py", "--symbol", "ALL",
                                       "--rules", "ema", "volume-and-obv", "--periods", "20", "10"]),
            redirect_stdout(out),
        ):
            catalog.main()
        path = Path(json.loads(out.getvalue())["report"])
        cls.plan_id = path.parent.parent.name
        cls.report_id = sha(path.read_bytes())
        (cls.source / "latest").unlink()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history"
        shutil.copytree(self.source, self.root)
        self.folder = self.root / "catalog" / self.plan_id
        self.plan = self.folder / "input" / "plan.json"
        self.report = self.folder / "output" / "summary.json"
        self.read = self.enterContext(patch.object(replay, "read_dataset", return_value=self.series))
        for target in ("catalog_search.latest", "language_lab.run_agent", "language_lab.offline",
                       "catalog_search.package", "language_lab.publish"):
            self.enterContext(patch(target, side_effect=AssertionError(target)))

    def invoke(self, *, plan=None, report=None, success=False):
        before = snapshot(self.root)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = replay.main(["--root", str(self.root),
                                self.plan_id if plan is None else plan,
                                self.report_id if report is None else report])
        self.assertEqual(snapshot(self.root), before)
        if success:
            self.assertEqual((code, err.getvalue()), (0, ""))
            return json.loads(out.getvalue())
        self.assertEqual((code, out.getvalue(), err.getvalue()), (2, "", "CATALOG_REPLAY_FAILED\n"))

    def test_exact_replay_without_latest_or_model(self):
        result = self.invoke(success=True)
        self.read.assert_called_once_with(self.root, VERSION, validation=False)
        self.assertEqual(result, dict(
            status="CATALOG_REPRODUCED", accepted=False, variants=8,
            day=json.loads(self.plan.read_bytes())["day"],
            planSha256=self.plan_id, reportSha256=self.report_id,
        ))

    def test_untrusted_or_missing_inputs_do_not_create_packages(self):
        for invalid in ("", "../outside", "A" * 64, "0" * 63, "0" * 64):
            self.invoke(plan=invalid)
            self.invoke(report=invalid)
        self.report.unlink()
        self.invoke()
        self.read.assert_not_called()

    def test_both_sidecars_must_match(self):
        for path in (self.plan, self.report):
            sidecar = path.with_name("sha256")
            saved = sidecar.read_bytes()
            sidecar.write_bytes(b"0" * 64)
            self.invoke()
            sidecar.write_bytes(saved + b"\n")
            self.invoke()
            sidecar.write_bytes(saved)
        self.read.assert_not_called()

    def replace_report(self, report):
        body = compact(report)
        self.report.write_bytes(body)
        self.report.with_name("sha256").write_bytes(sha(body).encode())
        return sha(body)

    def test_changed_review_fails_even_with_rewritten_checksums(self):
        report = json.loads(self.report.read_bytes())
        row = report["rows"][0]
        row["review"] = not row["review"]
        digest = self.replace_report(report)
        self.invoke()
        self.read.assert_not_called()
        self.invoke(report=digest)
        self.read.assert_called_once_with(self.root, VERSION, validation=False)

    def test_wrong_report_identity_rejected_before_computation(self):
        original = json.loads(self.report.read_bytes())
        for field in ("planHash", "schema", "day", "dataset"):
            self.invoke(report=self.replace_report(dict(original, **{field: "b" * 64})))
        self.read.assert_not_called()

    def test_plan_must_be_a_canonical_ordered_manual_batch(self):
        raw = self.plan.read_bytes()
        for mutate in (
            lambda p: p.update(seed=0),
            lambda p: p.update(day="2026-02-30"),
            lambda p: p.update(model="local"),
            lambda p: p["code"].update(search="0" * 64),
            lambda p: p["picks"].pop(),
            lambda p: p["picks"].append(p["picks"][0]),
            lambda p: p["picks"].reverse(),
            lambda p: p["picks"][0].update(period=True),
            lambda p: p["picks"][0].update(neighbors=[5, 6]),
        ):
            plan = json.loads(raw)
            mutate(plan)
            with self.assertRaises(ValueError):
                replay.validate_plan(compact(plan))
        with self.assertRaises(ValueError):
            replay.validate_plan(raw + b"\n")

    def test_no_fallback_to_a_newer_release(self):
        (self.root / "latest").write_text("f" * 64, encoding="ascii")
        self.read.side_effect = DataError("MISSING_SNAPSHOT")
        self.invoke()
        self.read.assert_called_once_with(self.root, VERSION, validation=False)

    def test_demo_cannot_be_substituted(self):
        demo = Series(self.series)
        demo.demo = True
        self.read.return_value = demo
        self.invoke()
        self.read.assert_called_once_with(self.root, VERSION, validation=False)

    def test_oversized_summary_is_rejected_before_decoding(self):
        body = b" " * (language_lab.size_limit("summary.json", manual=True) + 1)
        self.report.write_bytes(body)
        self.report.with_name("sha256").write_bytes(sha(body).encode())
        with self.assertRaisesRegex(DataError, "CATALOG_SIZE"):
            replay.verify(self.root, self.plan_id, sha(body))
        self.read.assert_not_called()

    def test_pinned_summary_uses_the_producers_manual_limit(self):
        report = {"rows": [{"text": "x" * 1600}] * 160}
        raw = compact(report)
        self.assertGreater(len(raw), language_lab.size_limit("summary.json"))
        self.report.write_bytes(raw)
        digest = sha(raw)
        self.report.with_name("sha256").write_bytes(digest.encode())
        self.assertEqual(replay.pinned(self.report.parent, "summary.json", digest), raw)


if __name__ == "__main__":
    unittest.main()
