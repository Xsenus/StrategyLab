"""Offline search export, including integrity checks before publication."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lab_view import read_series, render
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
        self.assertNotIn(str(self.root), page)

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

    def test_embedded_text_cannot_terminate_script(self):
        marker = "</script><p>unexpected markup</p>"
        key = self.modified(dict(self.report, source=marker))
        page = Path(render(self.root, [self.key, key])["html"]).read_text(encoding="utf-8")
        self.assertNotIn(marker, page)
        data = json.loads(page.split('id="data">')[1].split("</script>")[0])
        self.assertEqual(json.loads(data["series"][1]["summary"])["source"], marker)
