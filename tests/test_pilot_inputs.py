"""Reimport only artificial local releases under a patched L48 clock."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_observation_inputs as fixtures
import observation as obs
import pilot_review
from vision import DAY, encode, sha


class PilotInputs(unittest.TestCase):
    def setUp(self):
        sample = fixtures.CalendarInputTests()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        self.sample = sample
        self.first = sample.first.date()
        self.root = sample.root
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.copy = self.base / "Снимки L48"
        self.page = self.base / "Сверка.html"
        self.index = self.base / "calendar.json"
        self.index.write_bytes(encode(dict(schema="morning-calendar-v1", scope="demo",
                                          firstDay=str(self.first), observations=[])))

    def args(self, journal=None):
        self.sample.time.return_value = self.sample.first + 31 * DAY
        folder = self.root if journal is None else journal
        return ["--pilot", str(folder), "--head", obs.report(folder)["head"],
                "--root", str(self.root), "--index", str(self.index), "--sha256", sha(self.index.read_bytes())]

    def cli(self, args, *, error=None, html=None):
        if html:
            args = [*args, "--html", str(html)]
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            code = pilot_review.main(args)
        if error:
            self.assertEqual((code, stdout.getvalue(), stderr.getvalue().strip()), (2, "", error))
            if html:
                self.assertFalse(html.exists())
            return
        self.assertEqual((code, stderr.getvalue()), (1, ""))  # No morning evidence in this fixture.
        return json.loads(stdout.getvalue())

    def test_separate_copy_recovered_late_gap_and_day_31(self):
        self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
        for i in (0, 1, 2, 29, 30):
            self.sample.time.return_value = self.sample.first + i * DAY
            if i == 2:
                self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
                continue
            if i == 1:
                self.sample.time.return_value += timedelta(hours=3)
            _, inbox = self.sample.prepare(self.first + i * DAY, blank="ETH" if i == 1 else None)
            self.assertEqual(obs.observe(self.root)["status"], "READY")
        inbox.write_bytes(b"invalid day 31")  # Never use this to fill a missed date.
        self.copy.mkdir()
        for name in ("inbox", "snapshots"):
            (self.root / name).rename(self.copy / name)
        args = self.args()
        plain = self.cli(args, html=self.base / "plain.html")
        self.assertIn("Исходные снимки повторно не проверялись",
                      (self.base / "plain.html").read_text(encoding="utf-8"))

        def inventory():
            return {p: (p.stat().st_mtime_ns, sha(p.read_bytes())) for folder in (self.root, self.copy)
                    for p in folder.rglob("*") if p.is_file()}

        original = inventory()
        with patch.object(obs, "connection", wraps=obs.connection) as read, \
                patch.object(obs.subprocess, "run", wraps=obs.subprocess.run) as launch:
            review = self.cli([*args, "--control-root", str(self.copy)], html=self.page)
        self.assertEqual((read.call_count, launch.call_count), (1, 6))
        self.assertEqual(inventory(), original)
        self.assertEqual(review["controls"].pop("replay"), dict(days=3, snapshots=6, rows=120))
        self.assertEqual(review["controls"]["recovered"], [str(self.first)])
        self.assertFalse(review["calendar"][1]["controlTimely"])
        self.assertNotIn("closes", json.dumps(review))
        body = self.page.read_text(encoding="utf-8")
        self.assertEqual(body.count("Оба снимка сверены с журналом."), 3)
        self.assertIn("Повторный импорт L48 · дат 3, снимков 6", body)
        self.assertNotIn(str(self.copy), body)
        for i, day in enumerate(review["calendar"]):
            if i not in (0, 1, 29):
                self.assertNotIn("verifiedControlSnapshots", day)
                continue
            files = json.loads((self.copy / "inbox" / (str(self.first + (i - 1) * DAY) + ".json")).read_bytes())
            self.assertEqual(day.pop("verifiedControlSnapshots"), {
                symbol + "/USDT": dict(snapshot=value["snapshot"], availableUtc=day["day"] + "T00:10:00+00:00")
                for symbol, value in files.items()
            })
        self.assertEqual(review, plain)

    def test_explicit_input_root_never_falls_back_or_accepts_html_output(self):
        self.sample.prepare(self.first)
        self.assertEqual(obs.observe(self.root)["status"], "READY")
        self.copy.mkdir()
        args = [*self.args(), "--control-root", str(self.copy)]
        with patch.object(obs.subprocess, "run", side_effect=AssertionError("unexpected import")):
            self.cli(args, error=f"OBS_MISSING@{self.first}", html=self.page)
        for name in ("inbox", "snapshots"):
            (self.root / name).rename(self.copy / name)
        self.cli(args, error="PILOT_HTML_PATH", html=self.copy / "report.html")

    def test_inbox_ids_publication_clock_and_corruption(self):
        items, inbox = self.sample.prepare(self.first)
        self.assertEqual(obs.observe(self.root)["status"], "READY")
        args = [*self.args(), "--control-root", str(self.root)]
        eth = items["ETH"]
        snapshot = eth["snapshot"]
        with patch.object(obs, "local_profile", side_effect=AssertionError("unpinned release")):
            inbox.write_bytes(encode(dict(items, ETH=dict(eth, snapshot="f" * 64))))
            self.cli(args, error=f"OBS_SNAPSHOT@{self.first}", html=self.page)
        for stamp, error in (("00:20:00.000001Z", "OBS_AVAILABILITY"), ("00:11:00Z", "PILOT_CONTROL_MISMATCH")):
            eth["available_utc"] = f"{self.first}T{stamp}"
            inbox.write_bytes(encode(items))
            self.cli(args, error=f"{error}@{self.first}", html=self.page)
        eth["available_utc"] = f"{self.first}T07:10:00+07:00"
        inbox.write_bytes(encode(items))
        self.assertEqual(self.cli(args)["controls"]["replay"]["days"], 1)
        (self.root / "snapshots" / snapshot / "bars.csv").write_bytes(b"changed")
        with patch.object(obs.subprocess, "run", side_effect=AssertionError("unexpected import")):
            self.cli(args, error=f"DIGEST_MISMATCH@{self.first}", html=self.page)

    def test_internally_consistent_but_wrong_warmup_or_execution_flag(self):
        self.sample.prepare(self.first)
        source = obs.inputs(self.root, "local", self.first, self.sample.first)
        for field in ("warmup", "tradable"):
            with self.subTest(field=field):
                journal = self.base / field
                self.sample.time.return_value = self.sample.first - DAY
                obs.start(journal, "local")
                self.sample.time.return_value = self.sample.first
                changed = json.loads(encode(source))
                if field == "warmup":
                    changed["BTC/USDT"]["closes"][0] = "99"
                else:
                    changed["BTC/USDT"]["tradable"] = False
                with patch.object(obs, "inputs", return_value=changed):
                    self.assertEqual(obs.observe(journal)["status"], "READY")
                args = self.args(journal)
                self.assertEqual(self.cli(args)["controls"]["timelyDays"], 1)
                self.cli([*args, "--control-root", str(self.root)],
                         error=f"PILOT_CONTROL_MISMATCH@{self.first}", html=self.page)
