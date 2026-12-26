"""Synthetic full-family replay, including faults with consistent new hashes."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
import io
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import validation_audit as audit  # noqa: E402
import sharpe_diagnostic as sharpe  # noqa: E402
import demo_history  # noqa: E402
import dataset  # noqa: E402
import portfolio  # noqa: E402
import search  # noqa: E402
import vision  # noqa: E402


class ValidationAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("network")))
        cls.enterClassContext(patch.object(dataset, "download", side_effect=AssertionError("download")))
        tmp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.root = Path(tmp).resolve() / "demo"
        cls.version = demo_history.create(cls.root)["validation"]["dataset"]
        cls.digest = search.search(cls.root, search.FIXED, cls.version)
        cls.folder = cls.root / "search" / cls.digest
        cls.summary = json.loads((cls.folder / "summary.json").read_bytes())
        (cls.root / "validation/latest").write_text("unavailable", encoding="ascii")

    def changed(self, summary, files=None):
        raw = search.compact(summary)
        digest = vision.sha(raw)
        target = self.folder.with_name(digest)
        self.assertNotEqual(digest, self.digest)
        shutil.copytree(self.folder, target)
        self.addCleanup(shutil.rmtree, target)
        (target / "summary.json").write_bytes(raw)
        for name, body in (files or {}).items():
            (target / name).write_bytes(body)
        return digest

    def test_audit_all_traces_and_draws_without_producer_or_latest(self):
        def state():
            return {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()}

        before = state()
        for name in ("grid", "folds", "decisions", "maxima", "classify", "replay", "search"):
            self.enterContext(patch.object(search, name, side_effect=AssertionError(name)))
        out = io.StringIO()
        with (patch.object(portfolio, "simulate", side_effect=AssertionError("shared portfolio")),
              redirect_stdout(out)):
            self.assertEqual(audit.main(["--root", str(self.root), "--digest", self.digest]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual((result["status"], result["scope"]), ("VALIDATION_AUDITED", "demo"))
        self.assertEqual((result["variants"], result["eligible"], result["neighbours"]), (36, 12, 24))
        self.assertEqual((result["days"], result["windows"], result["scenarios"]), (1095, 6, 108))
        self.assertEqual(result["samples"], {"7": 1999, "14": 1999, "28": 1999})
        self.assertEqual(result["adjusted"], 108)
        self.assertLess(result["maxAbsoluteError"], 1e-13)
        self.assertEqual((result["decision"], result["selected"]), ("NO_CANDIDATE", None))
        self.assertIs(result["disclosureAuthorized"], False)
        self.assertEqual(state(), before)

    def test_secondary_sharpe_uses_verified_returns_and_keeps_the_original_decision(self):
        def snapshot():
            return {p: vision.sha(p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        page = self.root.parent / "diagnostic.html"
        args = ["--root", str(self.root), "--sha256", self.digest, "--html", str(page)]
        out = io.StringIO()
        with redirect_stdout(out), patch.object(search, "search", side_effect=AssertionError("reran search")):
            self.assertEqual(sharpe.main(args), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["audit"], audit.audit(self.root, self.digest))
        self.assertEqual(data["status"], "DIAGNOSTIC_ONLY")
        for key in ("accepted", "disclosureAuthorized", "holdoutRead", "primaryMetricChanged"):
            self.assertIs(data[key], False)
        self.assertEqual(data["scope"], "demo")
        self.assertEqual(data["htmlSha256"], vision.sha(page.read_bytes()))
        self.assertIn("DEMO", page.read_text(encoding="utf-8"))
        rows = {row["id"]: row for row in data["rows"]}
        self.assertEqual(len(rows), 36)
        for row in self.summary["rows"]:
            self.assertAlmostEqual(rows[row["id"]]["moments"]["annualSharpe"], row["sharpe"])
        extreme = rows["BTC-momentum-90"]["cases"]["36"]
        self.assertAlmostEqual(extreme["log10SmallTail"], math.log10(2.916170799166676) - 858, places=8)
        self.assertIn("2,92e-858", page.read_text(encoding="utf-8"))
        args[-1] = str(self.root / "disallowed.html")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(sharpe.main(args), 2)
        self.assertEqual(snapshot(), before)

    def test_all_periods_use_only_a_trailing_prefix_inside_each_fold(self):
        data = audit.inputs(self.root, self.version)
        rules = audit.rules(search.protocol())
        self.assertEqual(set(rules.values()), set(search.grid(search.FIXED)))
        self.assertIn("BTC-sma-38", rules)
        self.assertIn("ETH-momentum-150", rules)
        for key, (symbol, family, period, _) in rules.items():
            prices = [b["close"] for b in data[symbol]]
            expected = audit.signals(prices, family, period)
            self.assertEqual(search.decisions(prices, family, period, True), expected, key)
            for _, first, last in self.summary["windows"]:
                start, stop = (date.fromisoformat(s) - vision.START for s in (first, last))
                cutoff = (start.days + stop.days) // 2
                changed = prices[:cutoff] + ["987654"] * (len(prices) - cutoff)
                actual = search.decisions(changed, family, period, True)
                self.assertEqual(actual[:cutoff], expected[:cutoff], (key, first))

    def test_transferred_snapshot_cannot_lose_its_demo_origin_with_reissued_pins(self):
        # Standalone recovery deliberately omits the root markers and latest pointer.
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        snapshot = self.root / "validation"
        shutil.copytree(snapshot / "snapshots", root / "validation/snapshots")
        old = snapshot / "versions" / self.version
        versions = root / "validation/versions"
        shutil.copytree(old, versions / self.version)
        shutil.copytree(self.folder, root / "search" / self.digest)
        self.assertEqual(audit.audit(root, self.digest)["scope"], "demo")

        original = json.loads((old / "manifest.json").read_bytes())
        unlabelled = deepcopy(original)
        for field in ("demo", "usage", "available_utc"):
            del unlabelled[field]
        for entry in unlabelled["series"].values():
            for page in entry["pages"]:
                del page["demo"]
        for field in ("usage", "available_utc", "series", "page", "numeric_flag"):
            release = deepcopy(unlabelled)
            entry = release["series"]["ETH/USDT"]
            if field in ("usage", "available_utc"):
                release[field] = original[field]
            elif field == "series":
                entry["demo"] = True
            else:
                entry["pages"][-1]["demo"] = True if field == "page" else 0
            raw = vision.encode(release)
            version = vision.sha(raw)
            shutil.copytree(old, versions / version)
            (versions / version / "manifest.json").write_bytes(raw)
            summary = dict(self.summary, dataset=version, source="Binance Vision · CC BY-NC-SA 4.0")
            body = search.compact(summary)
            digest = vision.sha(body)
            folder = root / "search" / digest
            shutil.copytree(self.folder, folder)
            (folder / "summary.json").write_bytes(body)
            with self.subTest(field=field), patch.object(
                    audit, "account", side_effect=AssertionError("calculated inconsistent data")), \
                    self.assertRaisesRegex(vision.DataError, "^AUDIT_SCOPE$"):
                audit.audit(root, digest)

    def test_detect_leak_confined_to_unseen_half_year_with_self_consistent_account(self):
        def leak(prices, family, n):
            result = portfolio.signals(prices, family, n)
            if family == "sma" and n == 15:
                # Leave all training decisions untouched. An ordinary check at
                # the 24-month split alone would not expose this look-ahead.
                for i in range(740, len(prices) - 1):
                    result[i] = int(float(prices[i + 1]) > float(prices[i]))
            return result

        with patch.object(search, "signals", side_effect=leak):
            digest = search.search(self.root, search.FIXED, self.version)
        self.assertNotEqual(digest, self.digest)
        with self.assertRaisesRegex(vision.DataError, "^AUDIT_TRADES$"):
            audit.audit(self.root, digest)

    def test_permuted_columns_and_non_core_winners_in_all_three_samples(self):
        rng = np.random.default_rng(137)
        data = rng.standard_normal((1095, 36)) / 100
        core = [v[-1] for v in audit.rules(search.protocol()).values()]
        config = search.protocol()["bootstrap"]
        for length in config["block_days"]:
            args = length, config["resamples"], config["seed"]
            expected = search.maxima(data, *args)
            direct = audit.direct_maxima(data[:, rng.permutation(36)], *args)
            np.testing.assert_allclose(expected, direct, atol=1e-13, rtol=1e-10)
            self.assertTrue(np.any(direct > search.maxima(data[:, core], *args) + 1e-10))

    def test_exact_ties_and_last_bit_variation_differ_from_a_missing_hit(self):
        config = dict(block_days=[7], resamples=19, seed=14)
        matrix = [np.zeros(11), np.ones(11)]
        values = {"7": [0.] * 18 + [1e-17]}
        rows = [{"p": {"7": 1.}}, {"p": {"7": math.nextafter(.05, 0)}}]
        audit.statistics(rows, matrix, values, config)
        rows[0]["p"]["7"] = .95
        with self.assertRaisesRegex(vision.DataError, "^AUDIT_P$"):
            audit.statistics(rows, matrix, values, config)

    def test_tied_passing_rules_choose_the_first_id_but_do_not_grant_disclosure(self):
        # Both instruments deliberately produce identical eligible returns
        # and turnover. Reverse the published order before the second pass.
        data = dataset.Series()
        data.demo = True
        for symbol in vision.SYMBOLS:
            data[symbol] = [
                dict(day_utc=str(vision.START + i * vision.DAY), close=str(800 + 3 * min(i % 18, 18 - i % 18)),
                     tradable="true", volume="10") for i in range(audit.FIRST + audit.DAYS)
            ]
        with patch.object(search, "read_dataset", return_value=data):
            digest = search.search(self.root, search.FIXED, "a" * 64)
        folder = self.folder.with_name(digest)
        summary = json.loads((folder / "summary.json").read_bytes())
        summary["rows"].reverse()
        self.assertEqual([r["id"] for r in summary["rows"] if r["status"] == "REVIEW"],
                         ["ETH-momentum-20", "BTC-momentum-20"])
        raw = search.compact(summary)
        new = vision.sha(raw)
        folder.rename(self.folder.with_name(new))
        (self.folder.with_name(new) / "summary.json").write_bytes(raw)
        with patch.object(audit, "inputs", return_value=data):
            report = audit.audit(self.root, new)
        self.assertEqual((report["decision"], report["selected"]), ("PENDING_REVIEW", "BTC-momentum-20"))
        self.assertIs(report["disclosureAuthorized"], False)

    def test_reordered_report_keeps_results_but_permuting_draws_is_not_allowed(self):
        summary = deepcopy(self.summary)
        summary["rows"].reverse()
        self.assertEqual(audit.audit(self.root, self.changed(summary))["decision"], "NO_CANDIDATE")
        draws = json.loads((self.folder / "bootstrap.json").read_bytes())
        draws["28"].reverse()
        body = search.compact(draws)
        summary["bootstrap"] = vision.sha(body)
        digest = self.changed(summary, {"bootstrap.json": body})
        with self.assertRaisesRegex(vision.DataError, "^AUDIT_BOOTSTRAP$"):
            audit.audit(self.root, digest)
        with patch.object(sharpe, "sensitivity", side_effect=AssertionError("unverified input")), \
                self.assertRaisesRegex(vision.DataError, "^AUDIT_BOOTSTRAP$"):
            sharpe.diagnostic(self.root, digest)

    def test_rehashed_window_adjusted_tail_or_neighbor_decision_is_rejected(self):
        for error in ("WINDOWS", "P", "DECISION"):
            summary = deepcopy(self.summary)
            row = next(r for r in summary["rows"] if r["id"] == "BTC-sma-15")
            if error == "WINDOWS":
                row["windows"][5] += .01
            elif error == "P":
                p = row["p"]["7"]
                row["p"]["7"] = p + (.0005 if p < 1 else -.0005)
            else:
                row["status"] = "REVIEW"
            with self.subTest(error=error), self.assertRaisesRegex(vision.DataError, f"^AUDIT_{error}$"):
                audit.audit(self.root, self.changed(summary))

    def test_cost_and_delayed_scenarios_cannot_reuse_base_trades(self):
        for metric in ("stress", "late"):
            summary = deepcopy(self.summary)
            row = next(r for r in summary["rows"] if r["id"] == "BTC-momentum-20")
            name = row["id"] + ".json"
            detail = json.loads((self.folder / name).read_bytes())
            self.assertTrue(any(t["action"] == "BLOCKED" for t in detail["trades"]))
            self.assertNotEqual(detail[metric], detail["metrics"])
            detail[metric] = detail["metrics"]
            raw = search.compact(detail)
            row["hash"] = vision.sha(raw)
            digest = self.changed(summary, {name: raw})
            with self.subTest(metric=metric), self.assertRaisesRegex(vision.DataError, f"^AUDIT_{metric.upper()}$"):
                audit.audit(self.root, digest)

    def test_wrong_digest_and_attempt_to_change_calendar_fail_before_loading_bars(self):
        summary = deepcopy(self.summary)
        summary["last"] = "2024-01-01"
        with patch.object(audit, "inputs", side_effect=AssertionError("read bars")):
            for pin, code in (("0" * 64, "AUDIT_INVALID"), ("latest", "INVALID_ID"),
                              (self.changed(summary), "AUDIT_HEADER")):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(audit.main(["--root", str(self.root), "--digest", pin]), 3)
                self.assertEqual(json.loads(err.getvalue()), dict(error=code))
