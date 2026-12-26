"""The operator's calendar is independent of market data and the machine clock."""

from contextlib import redirect_stderr, redirect_stdout
import csv
from datetime import date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
import fold_calendar as calendar_check  # noqa: E402
import search  # noqa: E402

DAY = timedelta(days=1)


class FoldCalendar(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "dates.csv"

    def run_cli(self, *args, error=None):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = calendar_check.main(["--csv", str(self.path), *args])
        if error:
            self.assertEqual((code, out.getvalue()), (3, ""))
            self.assertEqual(json.loads(err.getvalue()), {"error": error})
        else:
            self.assertEqual((code, err.getvalue()), (0, ""))
            return json.loads(out.getvalue())

    def test_full_export_exact_utc_days_and_leap_day(self):
        with patch.object(search, "read_dataset", side_effect=AssertionError("prices")), \
                patch.object(search, "sync", side_effect=AssertionError("sync")), \
                patch("vision.Client.get", side_effect=AssertionError("network")):
            report = self.run_cli()
        self.assertEqual(report["timezone"], "UTC")
        self.assertEqual(report["protocolSha256"], search.PLAN_SHA)
        self.assertEqual((report["trainDays"], report["evaluationDays"]), (4383, 1095))
        with self.path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            self.assertEqual(reader.fieldnames, ["fold", "role", "day_utc"])
            rows = [(int(r["fold"]), r["role"], date.fromisoformat(r["day_utc"])) for r in reader]
        self.assertEqual(len(rows), 5478)
        self.assertEqual([r["fold"] for r in report["folds"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([n for n, _, day in rows if day == date(2020, 2, 29)], [1, 2, 3])
        evaluations = [day for _, role, day in rows if role == "evaluation"]
        self.assertEqual(evaluations, [date(2021, 1, 1) + DAY * i for i in range(1095)])
        self.assertEqual(max(day for _, _, day in rows), date(2023, 12, 31))
        for row in report["folds"]:
            number = row["fold"]
            first = date(2021 + (number - 1) // 2, 1 if number % 2 else 7, 1)
            start = first.replace(year=first.year - 2)
            end = first + DAY * (181 if number % 2 else 184)
            for role, begin, stop in (("train", start, first), ("evaluation", first, end)):
                actual = [day for n, name, day in rows if n == number and name == role]
                self.assertEqual(actual, [begin + DAY * i for i in range((stop - begin).days)])
                self.assertEqual(row[role], dict(first=str(begin), last=str(stop - DAY), days=len(actual)))

    def test_one_fold_from_an_empty_working_directory(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHECKS / "fold_calendar.py"), "--fold", "4",
             "--csv", self.path.name], cwd=self.root, capture_output=True, check=True, timeout=30)
        report = json.loads(result.stdout)
        self.assertEqual([row["fold"] for row in report["folds"]], [4])
        self.assertEqual((report["trainDays"], report["evaluationDays"]), (730, 184))
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 915)
        self.assertEqual(lines[1], "4,train,2020-07-01")
        self.assertEqual(lines[-1], "4,evaluation,2022-12-31")

    def test_reject_incomplete_overlapping_gapped_or_malformed_unselected_fold(self):
        windows = search.folds()
        start, first, end = windows[-1]
        invalid = [(start - DAY, first, end), (start, first - DAY, end),
                   (start, first + DAY, end), (start, first, end - DAY), (start, first, end + DAY),
                   windows[-2], None, (start, first), (start, str(first), end),
                   (start, datetime(2023, 7, 1), end)]
        for last in invalid:
            with self.subTest(last=last), patch.object(search, "folds", return_value=windows[:-1] + [last]):
                self.run_cli("--fold", "1", error="FOLD_BOUNDARY")
                self.assertFalse(self.path.exists())
        for wrong in (None, windows[1:], windows + [windows[-1]]):
            with patch.object(search, "folds", return_value=wrong):
                self.run_cli(error="FOLD_COUNT")
                self.assertFalse(self.path.exists())

    def test_protocol_digest_and_typed_calendar_fields_are_required(self):
        plan = search.protocol()
        changed = self.root / "other.json"
        changed.write_bytes(search.PLAN.read_bytes() + b" ")
        with patch.object(search, "PLAN", changed):
            self.run_cli(error="PROTOCOL_CHANGED")
        for change in (dict(folds=6.0), dict(test_months=True), dict(train_months=23),
                       dict(holdout_enabled=True), dict(holdout_enabled=0),
                       dict(first_test="2020-12-31"), dict(exclusive_end="2024-01-02")):
            with self.subTest(change=change), patch.object(search, "protocol", return_value=dict(plan, **change)):
                self.run_cli(error="FOLD_PROTOCOL")
        self.assertFalse(self.path.exists())

    def test_no_overwrite_or_silent_destination_failure(self):
        self.path.write_bytes(b"previous")
        self.run_cli(error="FOLD_EXISTS")
        self.assertEqual(self.path.read_bytes(), b"previous")
        self.path = self.root / "missing" / "dates.csv"
        self.run_cli(error="FOLD_WRITE")
        self.assertFalse(self.path.exists())
