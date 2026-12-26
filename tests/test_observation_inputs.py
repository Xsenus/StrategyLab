"""Black-box daily-v1 ingestion. The prices and timestamps are artificial."""

from datetime import UTC, datetime, timedelta
import json
import os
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

    def prepare(self, day, blank=None, *, volumes=None):
        items = {}
        for pair in obs.PAIRS:
            lines = [HEADER]
            for i in range(obs.WINDOW, 0, -1):
                price = 100 + (day - self.first.date()).days + obs.WINDOW - i
                volume = (volumes or {}).get((pair, day - i * DAY), 0 if i == 1 and pair == blank else 1)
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

    def test_past_fills_and_blocks_must_still_agree_with_both_snapshots(self):
        day = self.first.date()
        self.prepare(day)
        self.assertEqual(obs.observe(self.root)["status"], "READY")
        self.time.return_value += DAY
        self.prepare(day + DAY, "ETH")
        prior = obs.observe(self.root)
        self.assertEqual(prior["rows"]["ETH/USDT:hold"]["action"], "BLOCKED")
        self.assertEqual(prior["rows"]["BTC/USDT:hold"]["action"], "BUY")
        accounts = obs.report(self.root)["controls_to_date"]

        # The next snapshot first contradicts the block, then the purchase.
        self.time.return_value += DAY
        for changes in ({}, {("ETH", day): 0, ("BTC", day): 0}):
            self.prepare(day + 2 * DAY, volumes=changes)
            failed = obs.observe(self.root)
            self.assertEqual(failed["status"], "OBS_REVISION")
            self.assertNotIn("rows", failed)
            self.assertEqual(obs.report(self.root)["controls_to_date"], accounts)
        # A positive volume changing to another positive value preserves tradability.
        self.prepare(day + 2 * DAY, volumes={("ETH", day): 0, ("BTC", day): 7})
        corrected = obs.observe(self.root)
        self.assertEqual((corrected["status"], corrected["attempt"]), ("READY", 3))
        self.assertEqual(obs.observe(self.root), corrected)
        self.assertEqual(obs.report(self.root, day + DAY)["attempts"], [prior])
        report = obs.report(self.root, first_30=True)
        self.assertEqual(report["recovered_first_30"], [str(day + 2 * DAY)])
        self.assertEqual(report["calendar"][-1]["errors"], ["OBS_REVISION"] * 2)
        for label in ("BTC", "ETH"):
            self.assertEqual(report["controls_first_30"][label + "/USDT:hold"]["fills"], 1)

    def test_tradability_uses_candle_dates_across_gaps_and_at_window_boundary(self):
        day = self.first.date()
        candle = day - DAY
        for offset in (0, 5):
            self.time.return_value = self.first + offset * DAY
            self.prepare(day + offset * DAY, volumes={("ETH", candle): 0})
            self.assertEqual(obs.observe(self.root)["status"], "READY")
        self.time.return_value = self.first + 10 * DAY
        self.assertEqual(obs.observe(self.root)["status"], "OBS_MISSING")
        # Earliest row still covers the first recorded day, well before the last success.
        self.time.return_value = self.first + (obs.WINDOW - 1) * DAY
        self.prepare(self.time.return_value.date())
        self.assertEqual(obs.observe(self.root)["status"], "OBS_REVISION")
        # Now that day is outside the window. An unobserved day has no recorded trade.
        self.time.return_value += DAY
        self.prepare(self.time.return_value.date(), volumes={("ETH", day): 0})
        self.assertEqual(obs.observe(self.root)["status"], "READY")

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

    def test_second_symbol_blocks_all_prices_and_failed_attempt_is_recoverable(self):
        day = self.first.date()
        items, path = self.prepare(day)
        path_eth = self.root / "snapshots" / items["ETH"]["snapshot"] / "manifest.json"
        original = path_eth.read_bytes()
        manifest = json.loads(original)
        with patch.object(obs, "verified", side_effect=AssertionError("prices")), \
                patch.object(obs.subprocess, "run", side_effect=AssertionError("import")):
            items["ETH"]["available_utc"] = str(day) + "T00:20:00.000001Z"
            path.write_text(json.dumps(items), encoding="ascii")
            self.assertEqual(obs.observe(self.root)["status"], "OBS_AVAILABILITY")
            items["ETH"]["available_utc"] = str(day) + "T07:20:00.0000000+07:00"
            path.write_text(json.dumps(items), encoding="ascii")
            path_eth.write_text(json.dumps(dict(manifest, first="2026-01-01")), encoding="ascii")
            self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")
        self.assertEqual(obs.report(self.root)["controls_to_date"], {})
        path_eth.write_bytes(original)
        recovered = obs.observe(self.root)
        self.assertEqual((recovered["status"], recovered["attempt"], len(recovered["rows"])),
                         ("READY", 3, 6))
        self.assertEqual(recovered["batch"]["ETH/USDT"]["available_utc"], self.first.isoformat())
        report = obs.report(self.root, first_30=True)
        self.assertEqual(report["recovered_first_30"], [str(day)])
        self.assertEqual(report["calendar"][0]["errors"], ["OBS_AVAILABILITY", "OBS_PROFILE"])

    def test_either_manifest_must_pass_before_first_import(self):
        day = self.first.date()
        items, _ = self.prepare(day)
        for symbol in obs.PAIRS:
            path = self.root / "snapshots" / items[symbol]["snapshot"] / "manifest.json"
            original = path.read_bytes()
            manifest = json.loads(original)
            for change in (dict(zero_volume_days=False), dict(zero_volume_days=0.0),
                           dict(zero_volume_days=-1), dict(zero_volume_days=21), dict(timeframe="1h"),
                           dict(duplicates=1), dict(rows=19), dict(id="a" * 64),
                           dict(source_sha256="b" * 64), dict(bars_sha256="invalid")):
                with self.subTest(symbol=symbol, change=change), \
                        patch.object(obs, "verified", side_effect=AssertionError("prices")), \
                        patch.object(obs.subprocess, "run", side_effect=AssertionError("import")):
                    path.write_text(json.dumps(dict(manifest, **change)), encoding="ascii")
                    with self.assertRaises(obs.DataError):
                        obs.inputs(self.root, "local", day, self.first)
            path.write_bytes(original)

    def test_offset_must_not_move_publication_across_cutoff(self):
        day = self.first.date()
        items, path = self.prepare(day)
        for bad in ("00:20:00-00:00:00.5", "01:20:00+00:60", "00:20:00.0000001Z"):
            with self.subTest(bad=bad):
                items["ETH"]["available_utc"] = f"{day}T{bad}"
                path.write_text(json.dumps(items), encoding="ascii")
                self.assertEqual(obs.observe(self.root)["status"], "OBS_AVAILABILITY")
        info = obs.report(self.root, first_30=True)
        self.assertEqual((info["error_attempts_first_30"], info["controls_first_30"]), (3, {}))

    def test_wrong_period_denied_before_reading_prices(self):
        day = self.first.date()
        items, _ = self.prepare(day)
        path = self.root / "snapshots" / items["BTC"]["snapshot"] / "manifest.json"
        doc = json.loads(path.read_bytes())
        doc["first"] = "2024-01-01"
        path.write_text(json.dumps(doc), encoding="ascii")
        with patch.object(obs, "verified", side_effect=AssertionError("prices")):
            self.assertEqual(obs.observe(self.root)["status"], "OBS_PROFILE")

    def reject_path_before_prices(self):
        with patch.object(obs, "verified", side_effect=AssertionError("prices")), \
                patch.object(obs.subprocess, "run", side_effect=AssertionError("import")), \
                self.assertRaisesRegex(obs.DataError, "^OBS_SNAPSHOT$"):
            obs.inputs(self.root, "local", self.first.date(), self.first)

    def test_links_to_ordinary_inbox_or_snapshot_files_are_rejected_before_prices(self):
        items, inbox = self.prepare(self.first.date())
        folder = self.root / "snapshots" / items["ETH"]["snapshot"]
        alias = self.root / "alias"
        for path in (inbox, *folder.iterdir()):
            with self.subTest(path=path.name):
                alias.hardlink_to(path)
                self.reject_path_before_prices()
                alias.unlink()
        (folder / "extra").touch()
        self.reject_path_before_prices()

    def test_redirected_file_or_directory_cannot_supply_checked_snapshots(self):
        items, inbox = self.prepare(self.first.date())
        folder = self.root / "snapshots" / items["ETH"]["snapshot"]
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())) / "original"
        for path in (inbox, inbox.parent, folder.parent, folder, *folder.iterdir()):
            with self.subTest(path=path.name):
                path.rename(outside)
                try:
                    path.symlink_to(outside, target_is_directory=outside.is_dir())
                except (NotImplementedError, OSError):
                    outside.rename(path)
                    self.skipTest("Creating symbolic links requires a platform privilege")
                try:
                    self.reject_path_before_prices()
                finally:
                    path.unlink()
                    outside.rename(path)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_junction_cannot_supply_inbox(self):
        _, inbox = self.prepare(self.first.date())
        actual = inbox.parent.rename(self.root / "original")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(inbox.parent), str(actual)],
                       check=True, capture_output=True, timeout=10)
        self.reject_path_before_prices()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Unix named pipe")
    def test_named_pipe_is_never_opened(self):
        inbox = self.root / "inbox" / (str(self.first.date() - DAY) + ".json")
        os.mkfifo(inbox)
        with patch("builtins.open", side_effect=AssertionError("pipe")), \
                patch("io.open", side_effect=AssertionError("pipe")):
            self.reject_path_before_prices()

    def test_oversized_inbox_is_rejected_before_open(self):
        inbox = self.root / "inbox" / (str(self.first.date() - DAY) + ".json")
        with inbox.open("wb") as stream:
            stream.truncate(8 * 1024 * 1024 + 1)
        with patch("builtins.open", side_effect=AssertionError("oversized")):
            self.reject_path_before_prices()

    def test_temporary_directory_cannot_be_inside_the_inputs(self):
        items, inbox = self.prepare(self.first.date())
        folder = self.root / "snapshots"
        for location in (inbox.parent, folder, folder / items["ETH"]["snapshot"]):
            with self.subTest(location=location), patch.object(obs, "gettempdir", return_value=str(location)):
                self.reject_path_before_prices()

    def test_same_size_file_replaced_after_path_check_consumes_one_failed_attempt(self):
        _, inbox = self.prepare(self.first.date())
        second = self.root / "second"
        second.write_bytes(inbox.read_bytes())
        original_open = os.open

        def replace_before_open(name, flags, *args, **kwargs):
            if Path(name) == inbox:
                second.replace(inbox)
            return original_open(name, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=replace_before_open):
            rejected = obs.observe(self.root)
        self.assertEqual((rejected["status"], rejected["attempt"]), ("OBS_SNAPSHOT", 1))
        self.assertNotIn("rows", rejected)
        ready = obs.observe(self.root)
        self.assertEqual((ready["status"], ready["attempt"]), ("READY", 2))
        self.assertEqual(obs.observe(self.root), ready)

    def test_second_snapshot_digests_block_first_import_and_manifest_bytes_still_matter(self):
        items, _ = self.prepare(self.first.date())
        folder = self.root / "snapshots" / items["ETH"]["snapshot"]
        with patch.object(obs.subprocess, "run", side_effect=AssertionError("import")):
            for name in ("source.csv", "bars.csv"):
                path = folder / name
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                self.assertEqual(obs.observe(self.root)["status"], "DIGEST_MISMATCH")
                path.write_bytes(original)
        path = folder / "manifest.json"
        changed = path.read_bytes() + b" "
        path.write_bytes(changed)
        self.assertEqual(obs.observe(self.root)["status"], "OBS_IMPORT")
        self.assertEqual(path.read_bytes(), changed)
        self.assertEqual(obs.report(self.root)["controls_to_date"], {})

    def test_import_replays_captured_bytes_without_publishing_to_input_tree(self):
        items, _ = self.prepare(self.first.date())
        folder = self.root / "snapshots"
        source = folder / items["BTC"]["snapshot"] / "source.csv"
        second = folder / items["ETH"]["snapshot"] / "bars.csv"
        # A later edition of the source is valid but would publish a different ID.
        changed = source.read_bytes()[:-1] + b"2"
        run = subprocess.run
        copies = []

        def publish_new_input(command, **kwargs):
            if not copies:
                source.write_bytes(changed)
                second.write_bytes(b"damaged")
            copies.append((Path(command[3]), Path(command[5])))
            return run(command, **kwargs)

        with patch.object(obs.subprocess, "run", side_effect=publish_new_input):
            ready = obs.observe(self.root)
        self.assertEqual(ready["status"], "READY")
        for pair in obs.PAIRS:
            self.assertEqual(ready["batch"][pair + "/USDT"]["snapshot"], items[pair]["snapshot"])
        self.assertEqual(len(copies), 2)
        for path, output in copies:
            self.assertFalse(path.is_relative_to(self.root.resolve()))
            self.assertFalse(output.exists())
        self.assertEqual({p.name for p in folder.iterdir()}, {v["snapshot"] for v in items.values()})
        self.assertEqual(source.read_bytes(), changed)
        self.assertEqual(second.read_bytes(), b"damaged")
        self.assertEqual(obs.observe(self.root), ready)
