"""Offline integration with the actual Release build and invented price series."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import lean_replay as lean  # noqa: E402
from vision import DAY, START, STOP, SYMBOLS, DataError, sha  # noqa: E402


def sample():
    return dict(
        dataset="a" * 64, mode="fixture", symbol="BTC/USDT",
        bars=[dict(day=str(START + i * DAY), close=str(p), volume="1")
              for i, p in enumerate((100, 150, 165, 330))],
        rules=[dict(family="fixture", period=0, bps=10)],
    )


def artificial(stop=STOP):
    return {s: [dict(day_utc=str(START + i * DAY), close=str(100 + (i * n) % 23),
                     volume="0" if i == 130 else "1", tradable="false" if i == 130 else "true")
                for i in range((stop - START).days)] for n, s in enumerate(SYMBOLS, 1)}


class LeanTests(unittest.TestCase):
    def test_exact_snapshot_both_pairs_no_latest(self):
        with (tempfile.TemporaryDirectory() as work,
              patch.object(lean, "read_dataset", return_value=artificial()) as read):
            root, version = Path(work), "b" * 64
            digest = lean.replay(root, version)
            read.assert_called_once_with(root, version, validation=False)
            folder = root / "reports" / "lean" / digest
            manifest = (folder / "manifest.json").read_bytes()
            self.assertEqual(sha(manifest), digest)
            self.assertEqual(json.loads(manifest)["dataset"], version)
            for name in ("BTC.json", "ETH.json"):
                raw = (folder / name).read_bytes()
                self.assertEqual(sha(raw), json.loads(manifest)["files"][name])
                data = json.loads(raw)
                self.assertEqual(data["engine"], "QuantConnect")
                self.assertEqual(len(data["scenarios"]), 16)
                for case in data["scenarios"]:
                    self.assertEqual(len(case["rows"]), 731)
                    self.assertEqual(case["rows"][-1]["day"], "2020-12-31")
                    self.assertEqual(case["rows"][-1]["action"], "MARK")
            self.assertFalse((root / "latest").exists())

    def test_forbidden_date_bad_volume_and_unknown_input(self):
        cases = [dict(sample(), url="other"), dict(sample(), mode="live")]
        bad_day = sample()
        bad_day["bars"][-1]["day"] = "2024-01-01"
        bad_volume = sample()
        bad_volume["bars"][1]["volume"] = "-1"
        for request in [*cases, bad_day, bad_volume]:
            with self.assertRaisesRegex(DataError, "LEAN_INPUT"):
                lean.invoke(request)

    def test_no_path_or_implicit_snapshot(self):
        with patch.object(lean, "read_dataset", side_effect=AssertionError):
            for version in (None, "latest", "../history", "a" * 63):
                with self.assertRaisesRegex(DataError, "INVALID_ID"):
                    lean.replay(Path("."), version)
