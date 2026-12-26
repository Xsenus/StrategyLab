"""Check the standalone validation trace against a synthetic, fully replayed series."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from math import fsum
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_history  # noqa: E402
import dataset  # noqa: E402
import search  # noqa: E402
import validation_view as view  # noqa: E402
import vision  # noqa: E402


def payload(html):
    return json.loads(html.split('id="data">', 1)[1].split("</script>", 1)[0])


class ValidationView(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.base = Path(base).resolve()
        cls.root = cls.base / "Данные проверки"
        cls.enterClassContext(patch.object(vision.Client, "get", side_effect=AssertionError("network")))
        cls.version = demo_history.create(cls.root)["validation"]["dataset"]
        cls.digest = search.search(cls.root, search.FIXED, cls.version)
        cls.folder = cls.root / "search" / cls.digest
        cls.commit = subprocess.check_output(["git", "-C", dataset.ROOT, "rev-parse", "HEAD"], text=True).strip()
        cls.rule = "BTC-momentum-20"
        cls.flags = ["--root", str(cls.root), "--dataset", cls.version, "--sha256", cls.digest,
                     "--commit", cls.commit, "--rule", cls.rule]
        (cls.root / "validation" / "latest").write_text("do not consult", encoding="ascii")

    def cli(self, path, error="", flags=None):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = view.main([*(flags or self.flags), "--output", str(path)])
        self.assertEqual((code, err.getvalue().strip()), (2 if error else 0, error))
        if error:
            self.assertEqual(out.getvalue(), "")
            self.assertFalse(path.exists())
            return
        return json.loads(out.getvalue())

    def test_single_verification_three_accounts_and_physical_references(self):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()}
        path = self.base / "Проверка правила.html"
        with patch.object(view.trace, "verify", wraps=view.trace.verify) as replay:
            result = self.cli(path)
        replay.assert_called_once_with(self.root, self.version, self.digest, self.commit)
        self.assertEqual(result["status"], "VALIDATION_TRACE_VERIFIED")
        self.assertIs(result["accepted"], False)
        self.assertIs(result["demo"], True)
        self.assertEqual(result["sha256"], vision.sha(path.read_bytes()))
        self.assertEqual(result["summarySha256"], self.digest)
        self.assertEqual((result["days"], result["scenarios"]), (1095, 3))
        html = path.read_text(encoding="utf-8")
        self.assertNotIn(vision.HOST, html)
        self.assertNotIn(self.base.name, html)
        self.assertIn("default-src 'none'", html)
        data = payload(html)
        self.assertIs(data["demo"], True)
        self.assertEqual(data["scope"], "validation-2021-2023")
        self.assertEqual(data["dataset"], self.version)
        self.assertEqual(data["credit"], search.data_credit(True))
        self.assertEqual(data["producer"]["revision"], self.commit)
        self.assertEqual(data["source"]["author"], "StrategyLab · DEMO")
        self.assertIsNone(data["source"]["publicationUtc"])
        self.assertEqual(data["checked"], dict(archives=130, rows=3912, variants=36, files=38))
        report = json.loads((self.folder / "summary.json").read_bytes())
        saved = next(r for r in report["rows"] if r["id"] == self.rule)
        self.assertEqual(data["rule"], saved)
        self.assertEqual([r["edgeBps"] for r in data["folds"]], saved["windows"])
        self.assertEqual(data["adjustedMetric"], "edge")
        self.assertEqual({k: v["p"] for k, v in data["adjusted"].items()}, saved["p"])
        first = data["cases"]["late"]["rows"][0]
        self.assertEqual(first["rule"]["signalDay"], "2020-12-30")
        self.assertEqual(first["hold"]["signalDay"], "2020-12-31")
        self.assertEqual(first["rule"]["signalArchive"], {"month": "2020-12", "line": 30})
        self.assertEqual(first["archive"], {"month": "2021-01", "line": 1})
        self.assertEqual(first["rule"]["comparison"]["first"], "2020-12-10")
        for key, fee, lag in (("edge", 10, 1), ("stress", 20, 1), ("late", 10, 2)):
            c = data["cases"][key]
            self.assertEqual((c["metric"], c["feeBps"], c["lagDays"], c["holdLagDays"]), (key, fee, lag, 1))
            self.assertEqual(c["valueBps"], saved[key])
            self.assertEqual(len(c["rows"]), 1095)
            self.assertAlmostEqual(fsum(r["contributionBps"] for r in c["rows"]), saved[key], places=10)
            self.assertEqual(c["rows"][-1]["day"], "2023-12-31")
            self.assertEqual(c["rows"][-1]["rule"]["action"], "MARK")
            for i, row in enumerate(c["rows"]):
                self.assertEqual(row["day"], str(vision.STOP + i * vision.DAY))
                self.assertEqual(row["excessBps"], (row["rule"]["dailyReturn"] - row["hold"]["dailyReturn"]) * 10000)
                for side, offset in (("rule", lag), ("hold", 1)):
                    account = row[side]
                    self.assertEqual(account["signalLine"], row["sourceLine"] - offset)
                    self.assertAlmostEqual(account["cost"], account["notional"] * fee / 10000)
        self.assertIn("BLOCKED", {row["rule"]["action"] for row in data["cases"]["edge"]["rows"]})
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()})

    def test_invalid_inputs_never_publish(self):
        target = self.base / "absent.html"
        with patch.object(view.trace, "verify", side_effect=AssertionError("unexpected read")):
            self.cli(target, "TRACE_RULE", self.flags[:-1] + ["../unrelated"])
        self.cli(target, "TRACE_COMMIT", self.flags + ["--commit", "HEAD"])
        self.cli(target, "TRACE_DATASET", self.flags + ["--dataset", "0" * 64])
        other = self.folder / "ETH-sma-20.json"
        original = other.read_bytes()
        try:
            other.write_bytes(original + b" ")
            self.cli(target, "DIGEST_MISMATCH")
        finally:
            other.write_bytes(original)

    def test_no_overwrite_or_writes_into_inputs(self):
        existing = self.base / "keep.html"
        existing.write_bytes(b"keep")
        with patch.object(view, "collect", return_value={}):
            self.cli(self.root / "inside.html", "VALIDATION_HTML_PATH")
            with self.assertRaisesRegex(vision.DataError, "VALIDATION_HTML_EXISTS"):
                view.export(self.root, self.version, self.digest, self.commit, self.rule, existing)
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_incomplete_last_scenario_suppresses_entire_page(self):
        explain = view.trace.explain

        def truncate(verified, rule, metric):
            detail = explain(verified, rule, metric)
            if metric == "late":
                detail["rows"].pop()
            return detail

        with patch.object(view.trace, "explain", side_effect=truncate) as run:
            self.cli(self.base / "partial.html", "TRACE_CASE")
        self.assertEqual([call.args[-1] for call in run.call_args_list], ["edge", "stress", "late"])

    def test_untrusted_author_cannot_close_script(self):
        value = {"author": "</script><img src=hidden>"}
        html = view.render(value).decode()
        self.assertNotIn(value["author"], html)
        self.assertEqual(payload(html), value)


if __name__ == "__main__":
    unittest.main()
