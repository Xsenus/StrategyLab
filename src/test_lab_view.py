"""Offline search export, including integrity checks before publication."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lab_view import read_series, render, verify_curve
from search import FIXED, compact, search
from vision import DAY, START, STOP, DataError, sha


class LabView(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        candles = {"BTC/USDT": [
            dict(day_utc=str(START + i * DAY), close=str(100 + i % 9), tradable="true")
            for i in range((STOP - START).days)
        ]}
        spec = dict(FIXED, mode="explore", symbol="BTC", family="sma", max=20)
        with patch("search.read_dataset", return_value=candles):
            self.key = search(self.root, spec, "a" * 64)
        self.folder = self.root / "search" / self.key
        self.summary = (self.folder / "summary.json").read_bytes()
        self.report = json.loads(self.summary)
        self.detail = (self.folder / "BTC-sma-20.json").read_bytes()

    def modified(self, report, detail=None):
        data = self.detail if detail is None else compact(detail)
        report["rows"][0]["hash"] = sha(data)
        summary = compact(report)
        key = sha(summary)
        folder = self.folder.parent / key
        folder.mkdir()
        (folder / "summary.json").write_bytes(summary)
        (folder / "BTC-sma-20.json").write_bytes(data)
        return key

    def test_exact_json_and_deterministic_html_only_selected_inputs(self):
        (self.folder.parent / ("f" * 64)).mkdir()
        with patch("search.read_dataset", side_effect=AssertionError):
            result = render(self.root, [self.key], True)
            self.assertEqual(render(self.root, [self.key], True), result)
        self.assertEqual(result["variants"], 1)
        page = Path(result["html"]).read_text(encoding="utf-8")
        data = json.loads(page.split('id="data">')[1].split("</script>")[0])
        self.assertTrue(data["demo"])
        self.assertEqual(data["series"][0]["summary"].encode(), self.summary)
        self.assertEqual(data["series"][0]["variants"]["BTC-sma-20"].encode(), self.detail)
        self.assertNotIn("compareSelected", page)
        self.assertNotIn(str(self.root), page)

    def test_reproduction_link_requires_a_validation_series(self):
        with self.assertRaisesRegex(DataError, "VIEW_VALIDATION"):
            render(self.root, [self.key], producer_commit="0" * 40)

    def test_scope_survives_report_only_copy_and_prevents_mixed_export(self):
        self.assertFalse(render(self.root, [self.key])["demo"])
        demo = self.modified(dict(self.report, source="DEMO · StrategyLab"))
        self.assertTrue(render(self.root, [demo])["demo"])
        with self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
            render(self.root, [self.key, demo], True)
        (self.root / "SYNTHETIC-DEMO.txt").touch()
        self.assertTrue(render(self.root, [self.key])["demo"])

    def test_missing_morning_job_cannot_relabel_unrelated_reports(self):
        state = self.root / "state.json"
        demo = self.modified(dict(self.report, source="DEMO · StrategyLab"))
        for test, accepted, rejected in ((True, demo, self.key), (False, self.key, demo)):
            state.write_bytes(compact(dict(test=test, jobs=[])))
            morning = ("2026-12-23", state, sha(state.read_bytes()))
            with self.subTest(test=test):
                with self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
                    render(self.root, [rejected], morning=morning)
                self.assertIs(render(self.root, [accepted], morning=morning)["demo"], test)
                self.assertIs(render(self.root, [], morning=morning)["demo"], test)

    def test_output_never_writes_inside_or_over_inputs(self):
        target = self.root.parent / (self.root.name + ".html")
        self.addCleanup(target.unlink, missing_ok=True)
        with self.assertRaisesRegex(DataError, "VIEW_HTML_PATH"):
            render(self.root, [self.key], output=self.root / "report.html")
        with self.assertRaisesRegex(DataError, "VIEW_HTML_PATH"):
            render(self.root, [self.key], output=target.with_suffix(".json"))
        result = render(self.root, [self.key], output=target)
        self.assertEqual(result["html"], str(target))
        self.assertEqual(result["sha256"], sha(target.read_bytes()))
        self.assertFalse((self.root / "views").exists())
        with self.assertRaisesRegex(DataError, "VIEW_HTML_EXISTS"):
            render(self.root, [self.key], output=target)
        with self.assertRaisesRegex(DataError, "VIEW_SCOPE"):
            render(self.root, [self.key], True, decision=("research", "a" * 64, "b" * 64))

    def test_require_exact_series_ids_and_nonempty_selection(self):
        for ids in ([], [self.key] * 2, ["../summary"], ["a" * 63], [self.key.upper()]):
            with self.subTest(ids=ids), self.assertRaises(DataError):
                render(self.root, ids)
        self.assertFalse((self.root / "views").exists())

    def test_changed_summary_or_detail_fails_without_partial_release(self):
        for name in ("summary.json", "BTC-sma-20.json"):
            file = self.folder / name
            prev = file.read_bytes()
            file.write_bytes(prev + b" ")
            with self.assertRaisesRegex(DataError, "VIEW_DIGEST"):
                render(self.root, [self.key])
            file.write_bytes(prev)
        self.assertFalse((self.root / "views").exists())

    def test_reject_out_of_period_or_mismatched_trades_even_with_new_digest(self):
        report = dict(self.report, last="2024-01-01")
        with self.assertRaisesRegex(DataError, "VIEW_PERIOD"):
            read_series(self.root, self.modified(report))
        item = json.loads(self.detail)
        item["trades"][-1]["day"] = "2024-01-01"
        with self.assertRaisesRegex(DataError, "VIEW_PERIOD"):
            read_series(self.root, self.modified(self.report, item))

    def test_reject_changed_variant_path_and_result(self):
        row = self.report["rows"][0]
        for field, value in (("id", "../BTC-sma-20"), ("net", row["net"] + 1), ("fills", -1)):
            with self.subTest(field=field), self.assertRaises(DataError):
                read_series(self.root, self.modified(dict(self.report, rows=[{**row, field: value}])))

    def test_reject_rehashed_cash_units_costs_and_intermediate_balances(self):
        for field in ("cash", "quantity", "fee", "sell_fee", "curve", "turnover", "cash_bool"):
            report, detail = json.loads(self.summary), json.loads(self.detail)
            if field == "curve":
                detail["curve"][2] -= 0.01
            elif field == "sell_fee":
                detail["trades"][1]["fee"] = 0.0
            elif field == "turnover":
                report["rows"][0]["turnover"] = detail["metrics"]["turnover"] = 0.0
            elif field == "cash_bool":
                detail["trades"][0]["cash"] = False
            else:
                detail["trades"][0][field] = 999 if field == "cash" else 0
            with self.subTest(field=field), self.assertRaises(DataError):
                render(self.root, [self.key, self.modified(report, detail)], True)
        self.assertFalse((self.root / "views").exists())

    def test_embedded_text_cannot_terminate_script(self):
        marker = "</script><p>unexpected markup</p>"
        key = self.modified(dict(self.report, source=marker))
        page = Path(render(self.root, [self.key, key])["html"]).read_text(encoding="utf-8")
        self.assertNotIn(marker, page)
        data = json.loads(page.split('id="data">')[1].split("</script>")[0])
        self.assertEqual(json.loads(data["series"][1]["summary"])["source"], marker)

    def test_reject_inconsistent_curves_and_fill_totals_with_new_digests(self):
        for field in ("hold", "holdDD", "net", "dd", "fills", "metric_type", "trade_price"):
            report, detail = json.loads(self.summary), json.loads(self.detail)
            row = report["rows"][0]
            if field == "hold":
                row["hold"] += 80
            elif field == "holdDD":
                row["holdDD"] = 75
            elif field == "net":
                detail["curve"][-1] /= 2
            elif field == "dd":
                detail["curve"][1] = 0.0001
            elif field == "fills":
                detail["metrics"]["fills"] += 7
            elif field == "metric_type":
                detail["metrics"]["fills"] = float(row["fills"])
            else:
                detail["trades"][0]["close"] += 1
            with self.subTest(field=field), self.assertRaises(DataError):
                render(self.root, [self.modified(report, detail)], True)
        self.assertFalse((self.root / "views").exists())

    def test_drawdown_includes_initial_balance_and_rounding_of_peak_and_trough(self):
        verify_curve([90, 100], 100, 0, 10)
        with self.assertRaisesRegex(DataError, "VIEW_DRAWDOWN"):
            verify_curve([90, 100], 100, 0, 0)
        for sign in (-1, 1):
            high, low = 120 + sign * .0000499, 80 - sign * .0000499
            verify_curve([120, 80], 100, low - 100, 100 * (1 - low / high))
        with self.assertRaisesRegex(DataError, "VIEW_RETURN"):
            verify_curve([100, 100], 100, .000051, 0)
        with self.assertRaisesRegex(DataError, "VIEW_CURVE"):
            verify_curve([100.00001], 100, 0, 0)
