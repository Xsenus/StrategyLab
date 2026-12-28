"""Offline checks for a pinned, balanced language/control study."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import compare_language as pairs
from dataset import Series
import language_lab as lab
from search_checkpoint import compact
from test_language_lab import DAY, VERSION, inference
from test_night import candles
from vision import DataError, sha


def snapshot(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, sha(p.read_bytes()) if p.is_file() else None)
        for p in root.rglob("*")
    }


def replace(path, value):
    body = compact(value)
    path.write_bytes(body)
    path.with_name("sha256").write_text(sha(body), encoding="ascii")
    return sha(body)


class PairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.series = candles()
        for bars in cls.series.values():
            for i, bar in enumerate(bars):
                bar["volume"] = str(7 + i % 29)
        cls.source = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.source / "latest").write_text(VERSION, encoding="ascii")
        with patch.object(lab, "read_dataset", return_value=cls.series):
            study = lab.run(cls.source, DAY, inference=inference)
        cls.plan_id = study["planHash"]
        cls.report_id = sha(compact(study))
        (cls.source / "latest").unlink()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "local history"
        shutil.copytree(self.source, self.root)
        self.plan = self.root / "language" / "plans" / DAY / "plan.json"
        self.report = self.root / "language" / "reports" / DAY / "summary.json"
        self.read = self.enterContext(patch.object(pairs, "read_dataset", return_value=self.series))
        for name in ("latest", "offline", "package", "locked"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))

    def invoke(self, *, day=DAY, plan=None, report=None, success=False):
        before = snapshot(self.root)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pairs.main(["--root", str(self.root), day, plan or self.plan_id, report or self.report_id])
        self.assertEqual(before, snapshot(self.root))
        if success:
            self.assertEqual((code, err.getvalue()), (0, ""))
            return json.loads(out.getvalue())
        self.assertEqual((code, out.getvalue(), err.getvalue()), (2, "", "LANGUAGE_COMPARISON_FAILED\n"))

    def test_equal_budgets_and_verified_pairs_without_latest(self):
        with patch.object(lab, "simulate", wraps=lab.simulate) as simulate:
            result = self.invoke(success=True)
        self.read.assert_called_once_with(self.root, VERSION, validation=False)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "REPRODUCED")
        self.assertEqual(result["controlType"], "reserved-random")
        self.assertEqual(result["verifiedRows"], 6)
        self.assertEqual(result["paidCalls"], 0)
        self.assertEqual(result["studyCasesPerArm"], 21)
        self.assertEqual(result["executionChecksPerArm"], 3)
        # Exclude shared buy-and-hold paths from the per-arm study budget.
        self.assertEqual(sum(call.args[1] is not None for call in simulate.call_args_list), 42)
        rows = json.loads(self.report.read_bytes())["rows"]
        self.assertEqual(len(result["pairs"]), 3)
        for i, pair in enumerate(result["pairs"]):
            for j, arm in enumerate(("language", "control")):
                row = rows[2 * i + j]
                self.assertEqual((pair["symbol"], pair["challenge"], pair[arm]["id"]),
                                 (row["symbol"], row["challenge"], row["id"]))
                self.assertNotIn("why", pair[arm])
        for arm, info in result["arms"].items():
            self.assertEqual((info["slots"], info["duplicateIds"]), (3, 0))
            count = sum(p[arm]["executable"] for p in result["pairs"])
            self.assertEqual(info["executableShare"], count / 3)

    def test_changed_prompt_or_code_fails_even_with_new_local_digests(self):
        original = json.loads(self.plan.read_bytes())
        for field in ("promptHashes", "code"):
            study = json.loads(self.report.read_bytes())
            study["planHash"] = replace(self.plan, dict(original, **{field: []}))
            digest = replace(self.report, study)
            self.invoke()
            self.invoke(plan=study["planHash"], report=digest)
        self.read.assert_not_called()

    def test_reordered_or_missing_control_is_not_a_pair(self):
        plan = json.loads(self.plan.read_bytes())
        report = json.loads(self.report.read_bytes())
        rows = plan["picks"]
        for edits in (rows[:-1], [rows[1], rows[0], *rows[2:]], [rows[0], rows[0], *rows[2:]]):
            report["planHash"] = replace(self.plan, dict(plan, picks=edits))
            self.invoke(plan=report["planHash"], report=replace(self.report, report))
        self.read.assert_not_called()

    def test_changed_conclusion_cannot_produce_a_partial_comparison(self):
        report = json.loads(self.report.read_bytes())
        row = report["rows"][-1]
        row["review"] = not row["review"]
        digest = replace(self.report, report)
        self.invoke()
        self.read.assert_not_called()
        self.invoke(report=digest)
        self.read.assert_called_once_with(self.root, VERSION, validation=False)

    def test_rejects_bad_date_identity_and_sidecars_before_calculation(self):
        self.invoke(day="../data")
        self.invoke(day=DAY.replace("-", ""))
        self.invoke(day="2020-02-29")
        self.invoke(report="x" * 64)
        self.invoke(plan="a" * 64)
        for path in (self.plan, self.report):
            sidecar = path.with_name("sha256")
            body = sidecar.read_bytes()
            sidecar.write_bytes(body + b"\n")
            self.invoke()
            sidecar.write_bytes(body)
        self.report.unlink()
        self.invoke()
        self.read.assert_not_called()

    def test_rejects_demo_and_missing_snapshot_without_fallback(self):
        demo = Series(self.series)
        demo.demo = True
        self.read.return_value = demo
        self.invoke()
        self.read.side_effect = DataError("MISSING")
        self.invoke()
        self.assertEqual(self.read.call_count, 2)

    def test_excluded_history_must_be_whole_and_unique(self):
        ids = sorted(p["id"] for p in json.loads(self.plan.read_bytes())["picks"])
        pairs.validate_history(ids)
        for bad in (ids[:-1], ids[::-1], ids * 2, ids[:-1] + ["unknown"]):
            with self.assertRaises(DataError):
                pairs.validate_history(bad)


class ExecutionTests(unittest.TestCase):
    def measure(self, *, buy=True, blocked=False, mark=0):
        bars = candles()["BTC/USDT"]
        signals = [0] * len(bars)
        if buy:
            signals[lab.SPLIT - 1:lab.SPLIT + 1] = [1, 1]
        signals[-2] = mark
        if blocked:
            bars[lab.SPLIT]["tradable"] = "false"
        with patch.object(lab, "strategy", return_value=signals):
            metrics, _ = lab.simulate(bars, "ema", 10, lab.SPLIT)
        row = dict(id="BTC-ema-10", family="ema", period=10, review=False,
                   net=metrics["net_pct"], dd=metrics["max_dd_pct"], cycles=metrics["cycles"])
        with patch.object(pairs, "strategy", return_value=signals):
            return pairs.execution(row, bars)

    def test_blocked_fill_disqualifies_even_with_a_later_buy(self):
        result = self.measure(blocked=True)
        self.assertEqual((result["buys"], result["blocked"], result["executable"]), (1, 1, False))
        self.assertFalse(self.measure(buy=False)["executable"])
        self.assertTrue(self.measure()["executable"])

    def test_last_mark_does_not_change_signals(self):
        self.assertEqual(self.measure(mark=0), self.measure(mark=1))

    def test_matching_signals_count_only_on_the_same_instrument(self):
        item = self.measure()
        group = [
            dict(symbol="BTC/USDT", language=item),
            dict(symbol="BTC/USDT", language=dict(item, id="BTC-ema-20")),
            dict(symbol="ETH/USDT", language=dict(item, id="ETH-ema-10")),
        ]
        info = pairs.summarize(group, "language")
        self.assertEqual((info["duplicateIds"], info["repeatedSignals"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
