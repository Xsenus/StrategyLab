"""Exercise L32 export on a complete synthetic comparison, independent of the CLI presentation."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from math import fsum
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_history  # noqa: E402
import methods_view as view  # noqa: E402
import dataset  # noqa: E402
from vision import DataError, sha  # noqa: E402


class MethodComparison(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.reports = self.base / "prices", self.base / "reports"
        self.page = self.base / "Идеи.html"

    def test_two_arms_ledger_references_and_daily_contributions(self):
        self.enterContext(patch.object(dataset, "download", side_effect=AssertionError("network")))
        version = demo_history.create(self.root)["development"]["dataset"]
        methods = view.methods
        primary, times = methods.trial(self.root, version, False)
        raw = methods.compact(primary)
        body = methods.compact(dict(methods.compare(primary, primary), dataset=version,
                                    protocol=methods.PLAN_SHA, timings=[times, times]))
        digest = sha(body)
        dataset.publish(self.reports / digest, {"summary.json": body, "primary.json": raw, "repeat.json": raw})
        args = ["--root", str(self.root), "--dataset", version, "--reports", str(self.reports),
                "--sha256", digest, "--html", str(self.page)]
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(view.main(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["sha256"], sha(self.page.read_bytes()))
        self.assertEqual((result["status"], result["experiments"], result["checkedRows"]), ("MATCH", 24, 27816))
        html = self.page.read_text(encoding="utf-8")
        self.assertNotIn("data.binance.vision", html)
        self.assertNotIn(self.base.name, html)
        data = json.loads(html.split('id="data">')[1].split("</script>")[0])
        self.assertIs(data["demo"], True)
        self.assertEqual(data["arms"], methods.compare(primary, primary)["arms"])
        self.assertEqual(len(data["trials"]), 24)
        for origin in data["inputs"].values():
            self.assertEqual(origin["archiveVerification"], {"status": "MATCH", "months": 29, "rows": 861})
            self.assertEqual(origin["candles"][data["firstIndex"]][0], "2020-01-01")
        for trial in data["trials"]:
            idea = primary[trial["arm"]][trial["slot"] - 1]
            self.assertEqual(idea["id"], trial["id"])
            for i, metric in enumerate(("edge", "stress", "late")):
                case = trial["cases"][metric]
                self.assertEqual(case["ruleLedgerSha256"], idea["ledgers"][i])
                ref = primary["benchmarks"][idea["symbol"]][1 if i == 1 else 0]
                self.assertEqual(case["holdLedgerSha256"], ref)
                self.assertAlmostEqual(fsum(case["contribution"]), idea[metric], places=10)
                self.assertEqual(len(case["rows"]), 366)
                for j, row in enumerate(case["rows"]):
                    idx = data["columns"].index("dailyReturn")
                    self.assertEqual(case["excess"][j], (row[idx] - data["holds"][ref][j][idx]) * 10000)
        (self.reports / digest / "repeat.json").write_bytes(b"changed")
        args[-1] = str(self.base / "another.html")
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(view.main(args), 2)
            self.assertIn("DIGEST_MISMATCH", error.getvalue())
        self.assertFalse(Path(args[-1]).exists())

    def test_conflict_not_published_or_written_in_place(self):
        with patch.object(view.audit_methods, "audit", return_value={"status": "BLOCKED"}):
            with self.assertRaisesRegex(DataError, "METHODS_VIEW_BLOCKED"):
                view.export(self.root, "a", self.reports, "b", self.page)
            self.assertFalse(self.page.exists())
        self.page.write_text("original")
        payload = dict(scope="development-only", demo=True, trials=[], audit={"days": 0})
        with patch.object(view, "collect", return_value=payload):
            for folder in (self.reports, self.root):
                folder.mkdir()
                with self.assertRaisesRegex(DataError, "METHODS_HTML_PATH"):
                    view.export(self.root, "a", self.reports, "b", folder / "inside.html")
                self.assertFalse(list(folder.iterdir()))
            with self.assertRaisesRegex(DataError, "METHODS_HTML_EXISTS"):
                view.export(self.root, "a", self.reports, "b", self.page)
        self.assertEqual(self.page.read_text(), "original")

    def test_embedded_data_cannot_close_its_script_element(self):
        label = "</script><img>"
        html = view.render(dict(label=label)).decode()
        self.assertNotIn(label, html)
        self.assertEqual(json.loads(html.split('id="data">')[1].split("</script>")[0]), {"label": label})
