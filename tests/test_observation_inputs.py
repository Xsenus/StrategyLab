"""Black-box daily-v1 ingestion. The prices and timestamps are artificial."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import observation as obs  # noqa: E402
from vision import DAY, HEADER  # noqa: E402


class CalendarInputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.time = self.enterContext(patch.object(obs, "clock"))
        self.first = datetime(2026, 9, 15, 0, 20, tzinfo=UTC)
        self.time.return_value = self.first - DAY
        obs.start(self.root, "local")
        self.time.return_value = self.first
        (self.root / "inbox").mkdir()

    def prepare(self, day, blank=None):
        items = {}
        for pair in obs.PAIRS:
            lines = [HEADER]
            for i in range(obs.WINDOW, 0, -1):
                price = 100 + (day - self.first.date()).days + obs.WINDOW - i
                volume = 0 if i == 1 and pair == blank else 1
                lines.append(f"BINANCE,{pair}/USDT,{day - i * DAY},{price},{price},{price},{price},{volume}")
            source = self.root / (pair + ".csv")
            source.write_text("\n".join(lines), encoding="ascii")
            output = subprocess.check_output(["dotnet", str(obs.DLL), "import",
                                              str(source), str(day), str(self.root / "snapshots")])
            items[pair] = dict(snapshot=json.loads(output)["id"],
                               available_utc=str(day) + "T00:10:00Z")
        path = self.root / "inbox" / (str(day - DAY) + ".json")
        path.write_text(json.dumps(items), encoding="ascii")
        return items, path

    def test_strict_day_both_symbols_one_commit_recover_missing(self):
        self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
        day = self.first.date()
        self.prepare(day)
        first = obs.observe(self.root)
        self.assertEqual((first["status"], first["attempt"]), ("READY", 2))
        self.assertEqual(len(first["rows"]), 6)
        self.time.return_value += DAY
        self.prepare(day + DAY, "ETH")
        second = obs.observe(self.root)
        self.assertEqual(second["rows"]["ETH/USDT:sma20"]["action"], "BLOCKED")
        self.assertEqual(second["rows"]["BTC/USDT:sma20"]["action"], "BUY")
        self.assertEqual(second["rows"]["BTC/USDT:sma20"]["signal_day"], str(day - DAY))
        self.assertEqual(obs.report(self.root, day)["attempts"][-1], first)

    def test_early_publication_wrong_snapshot_and_corruption(self):
        day = self.first.date()
        items, path = self.prepare(day)
        items["BTC"]["available_utc"] = str(day) + "T00:30:00Z"
        path.write_text(json.dumps(items), encoding="ascii")
        self.assertEqual(obs.observe(self.root)["status"], "OBS_AVAILABILITY")
        self.time.return_value += timedelta(minutes=20)
        items["BTC"], items["ETH"] = items["ETH"], items["BTC"]
        path.write_text(json.dumps(items), encoding="ascii")
        self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")
        items["BTC"], items["ETH"] = items["ETH"], items["BTC"]
        path.write_text(json.dumps(items), encoding="ascii")
        target = self.root / "snapshots" / items["BTC"]["snapshot"] / "source.csv"
        target.write_bytes(b"damaged")
        self.assertEqual(obs.observe(self.root)["status"], "DIGEST_MISMATCH")
        self.assertEqual(obs.report(self.root)["controls_to_date"], {})

    def test_reject_ambiguous_inbox_and_inexact_publication_before_prices(self):
        day = self.first.date()
        items, path = self.prepare(day)
        raw = path.read_text(encoding="ascii")
        with patch.object(obs, "verified", side_effect=AssertionError("prices")):
            path.write_text(raw.replace('"snapshot":', '"snapshot": null, "snapshot":', 1), encoding="ascii")
            self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")
            items["BTC"]["available_utc"] = str(day) + "T00:20:00.0000001Z"
            path.write_text(json.dumps(items), encoding="ascii")
            self.assertEqual(obs.observe(self.root)["status"], "OBS_AVAILABILITY")
        items["BTC"]["available_utc"] = str(day) + "T00:20:00.0000000Z"
        path.write_text(json.dumps(items), encoding="ascii")
        self.assertEqual(obs.observe(self.root)["status"], "READY")
        self.assertEqual(obs.report(self.root)["calendar"][0]["attempts"], 3)

    def test_manifest_counts_must_be_integers_before_import(self):
        items, _ = self.prepare(self.first.date())
        path = self.root / "snapshots" / items["BTC"]["snapshot"] / "manifest.json"
        manifest = json.loads(path.read_bytes())
        with patch.object(obs, "verified", side_effect=AssertionError("prices")):
            for change in (dict(duplicates=False), dict(duplicates=0.0), dict(rows=20.0)):
                path.write_text(json.dumps(dict(manifest, **change)), encoding="ascii")
                self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")
        self.assertEqual(obs.report(self.root)["calendar"][0]["errors"], ["OBS_PROFILE"] * 3)

    def test_wrong_period_denied_before_reading_prices(self):
        day = self.first.date()
        items, _ = self.prepare(day)
        path = self.root / "snapshots" / items["BTC"]["snapshot"] / "manifest.json"
        doc = json.loads(path.read_bytes())
        doc["first"] = "2024-01-01"
        path.write_text(json.dumps(doc), encoding="ascii")
        with patch.object(obs, "verified", side_effect=AssertionError("prices")):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")
