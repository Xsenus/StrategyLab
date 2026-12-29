"""Offline recovery of the frozen Forward plan from synthetic prices."""

from contextlib import redirect_stdout
from calendar import monthrange
from datetime import date, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import forward
import forward_resume as resume
from forward_resume import feed, rules
from search_checkpoint import compact
from test_forward_evolution import hours, predict
from test_forward_feed import archives, daily
from vision import sha


class Resume(unittest.TestCase):
    def setUp(self):
        sandbox = self.enterContext(TemporaryDirectory())
        self.root = Path(sandbox)
        self.folder = self.root / "forward"
        self.checkpoints = self.folder / "training"
        self.destination = self.folder / "plan"
        self.path = self.root / "pins.json"
        self.enterContext(patch.object(rules, "CUT", date(2024, 5, 1)))
        self.bars = hours(24 * (rules.CUT - rules.START).days)
        self.enterContext(patch.dict(rules.CONFIG, population=4, generations=2))
        self.enterContext(patch.object(rules, "predict", predict))
        self.versions = self.enterContext(
            patch.object(rules, "versions", return_value={"test": 1})
        )
        self.enterContext(
            patch.dict(os.environ, STRATEGYLAB_FORWARD_MIB="8", STRATEGYLAB_RESERVE_MIB="0")
        )
        for name in ("sync", "sync_all"):
            self.enterContext(
                patch.object(feed, name, side_effect=AssertionError("offline only"))
            )
        self.read_archive = feed.load
        self.load = self.enterContext(patch.object(feed, "load", return_value=self.bars))
        self.evolve = self.enterContext(
            patch.object(rules.evolution, "evolve", wraps=rules.evolution.evolve)
        )
        self.pins = {a: self.snapshot(a, rules.CUT) for a in feed.ASSETS}
        self.path.write_bytes(compact(self.pins))

    def snapshot(self, asset, until, extra=0):
        body = compact(dict(
            schema=feed.SCHEMA, asset=asset,
            first=rules.START.isoformat(), until=until.isoformat(), extra=extra,
        ))
        digest = sha(body)
        target = self.folder / "market" / "snapshots" / digest
        target.mkdir(parents=True)
        (target / "manifest.json").write_bytes(body)
        return digest

    def run_batch(self, trials=8, **kwargs):
        return resume.resume(self.root, self.path, max_trials=trials, **kwargs)

    def test_interrupted_plan_is_byte_identical_to_standard_fit(self):
        first = self.run_batch(23)
        self.assertEqual(first["completed"], 2)
        self.assertEqual(first["newTrials"], 16)
        self.assertEqual(first["reason"], "TRIAL_LIMIT")
        self.assertFalse(self.destination.exists())
        with patch.object(rules.evolution, "evolve", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_batch()
        self.assertFalse((self.checkpoints / "BNB").exists())
        second = self.run_batch(8, after=first["checkpoint"])
        self.assertEqual(second["completed"], 3)
        self.assertEqual(second["newTrials"], 8)
        finished = self.run_batch(400, after=first["checkpoint"])
        self.assertEqual(finished["status"], "FORWARD_FROZEN")
        self.assertEqual(finished["completedTrials"], 400)
        self.assertEqual(finished["newTrials"], 376)
        self.assertEqual(self.evolve.call_count, 50)
        with patch.object(feed, "load", side_effect=AssertionError("plan already exists")):
            repeated = self.run_batch(1, after=finished["checkpoint"])
            self.assertEqual(repeated["newTrials"], 0)
            self.assertEqual(repeated["plan"], finished["plan"])
            self.assertEqual(forward.run(self.root, freeze_only=True), finished["plan"])
        normal = compact(rules.fit(self.root, self.pins))
        self.assertEqual(normal, (self.destination / "report.json").read_bytes())
        self.assertEqual(sha(normal), finished["plan"])
        self.assertFalse((self.folder / "reports").exists())

    def test_synthetic_archives_are_verified_again_on_resume(self):
        self.enterContext(patch.object(feed, "CUTOFF", rules.CUT))
        self.enterContext(patch.object(feed, "MONTHS", feed.MONTHS[:4]))
        self.enterContext(patch.object(feed, "_today", return_value=rules.CUT))
        self.load.side_effect = self.read_archive
        for i, period in enumerate(feed.MONTHS, 1):
            count = 24 * monthrange(2024, i)[1]
            files = archives(period, daily(period + "-01", count))
            cache = self.folder / "market" / "cache" / "BTC" / period
            cache.mkdir(parents=True)
            for name, data in files.items():
                (cache / Path(name).name).write_bytes(data)
        raw, _ = feed._collect(self.root, "BTC", rules.CUT.isoformat(), None)
        digest = sha(raw)
        target = self.folder / "market" / "snapshots" / digest
        target.mkdir()
        (target / "manifest.json").write_bytes(raw)
        self.path.write_bytes(compact(dict(self.pins, BTC=digest)))
        self.assertEqual(self.run_batch()["completed"], 1)
        next(cache.glob("*.zip")).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "FORWARD_DIGEST"):
            self.run_batch()
        self.assertEqual(self.evolve.call_count, 1)

    def test_final_publication_can_be_retried_without_refitting(self):
        save = forward.write

        def fail_plan(path, record):
            if path == self.destination:
                raise OSError("simulated interruption")
            return save(path, record)

        with patch.object(forward, "write", side_effect=fail_plan):
            with self.assertRaises(OSError):
                self.run_batch(400)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.evolve.call_count, 50)
        with patch.dict(os.environ, STRATEGYLAB_FORWARD_MIB="0"):
            pending = self.run_batch(1)
        self.assertEqual(pending["completed"], 50)
        self.assertEqual(pending["reason"], "DISK_LIMIT")
        complete = self.run_batch(1, after=pending["checkpoint"])
        self.assertEqual(complete["status"], "FORWARD_FROZEN")
        self.assertEqual(complete["newTrials"], 0)
        self.assertEqual(self.evolve.call_count, 50)

    def test_only_training_manifests_allowed_before_any_archive(self):
        last = feed.ASSETS[-1]
        self.pins[last] = self.snapshot(last, rules.CUT + timedelta(days=1))
        self.path.write_bytes(compact(self.pins))
        with self.assertRaisesRegex(ValueError, "FORWARD_TRAINING_ONLY"):
            self.run_batch()
        self.assertFalse(self.checkpoints.exists())
        self.load.assert_not_called()
        self.path.write_text('{"BTC": "a", "BTC": "b"}')
        with self.assertRaisesRegex(ValueError, "FORWARD_PINS"):
            self.run_batch()
        self.load.assert_not_called()

    def test_input_order_versions_and_history_are_bound(self):
        self.run_batch()
        with patch.object(feed, "ASSETS", feed.ASSETS[::-1]):
            with self.assertRaisesRegex(ValueError, "FORWARD_INPUTS_CHANGED"):
                self.run_batch()
        with patch.object(rules, "versions", return_value={"test": 2}):
            with self.assertRaisesRegex(ValueError, "FORWARD_INPUTS_CHANGED"):
                self.run_batch()
        changed = {**self.bars, "volume": self.bars["volume"] * 2}
        with patch.object(feed, "load", return_value=changed):
            with self.assertRaisesRegex(ValueError, "FORWARD_TRAINING_CHANGED"):
                self.run_batch()
        self.pins["ETH"] = self.snapshot("ETH", rules.CUT, 1)
        self.path.write_bytes(compact(self.pins))
        with self.assertRaisesRegex(ValueError, "FORWARD_INPUTS_CHANGED"):
            self.run_batch()
        self.assertEqual(self.evolve.call_count, 1)

    def test_change_during_fit_cannot_create_a_mixed_checkpoint(self):
        self.versions.side_effect = ({"test": 1}, {"test": 2})
        with self.assertRaisesRegex(ValueError, "FORWARD_CHANGED"):
            self.run_batch()
        self.assertFalse((self.checkpoints / "BTC").exists())

    def test_incomplete_winner_rejected_even_after_repackaging(self):
        self.run_batch()
        path = self.checkpoints / "BTC"
        record, _ = forward.read(path)
        record["row"]["history"][-1]["score"] += 1
        shutil.rmtree(path)
        forward.write(path, record)
        with self.assertRaisesRegex(ValueError, "FORWARD_CHECKPOINT"):
            self.run_batch()
        self.assertEqual(self.evolve.call_count, 1)

    def test_corruption_gap_and_rollback_stop_before_training(self):
        partial = self.run_batch(16)
        shutil.rmtree(self.checkpoints / "ETH")
        with self.assertRaisesRegex(ValueError, "FORWARD_CHECKPOINT_LOST"):
            self.run_batch(after=partial["checkpoint"])
        self.run_batch()
        shutil.rmtree(self.checkpoints / "BTC")
        with self.assertRaisesRegex(ValueError, "FORWARD_CHECKPOINT"):
            self.run_batch()
        (self.checkpoints / "ETH").rename(self.checkpoints / "BTC")
        with self.assertRaisesRegex(ValueError, "FORWARD_CHECKPOINT"):
            self.run_batch()
        (self.checkpoints / "BTC" / "report.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "FORWARD_HASH"):
            self.run_batch()
        self.assertFalse(self.destination.exists())

    def test_trial_time_and_disk_limits_preserve_the_saved_prefix(self):
        for trials in (0, -2, False, 1.5):
            with self.assertRaisesRegex(ValueError, "FORWARD_BUDGET"):
                self.run_batch(trials)
        tiny = self.run_batch(7)
        self.assertEqual(tiny["reason"], "TRIAL_LIMIT")
        self.load.assert_not_called()
        with patch.object(resume, "monotonic", side_effect=[0, 0, 2]):
            self.assertEqual(self.run_batch(seconds=1)["reason"], "TIME_LIMIT")
        self.evolve.assert_not_called()
        with patch.object(resume, "monotonic", side_effect=[0, 0, 0, 2]):
            paused = self.run_batch(16, seconds=1)
        self.assertEqual(paused["reason"], "TIME_LIMIT")
        self.assertEqual(paused["completed"], 1)
        with patch.dict(os.environ, STRATEGYLAB_FORWARD_MIB="0"):
            paused_disk = self.run_batch()
        self.assertEqual(paused_disk["reason"], "DISK_LIMIT")
        self.assertEqual(paused_disk["checkpoint"], paused["checkpoint"])
        with patch.object(resume.storage, "capacity", side_effect=[65536, 65536, 0]):
            full = self.run_batch()
        self.assertEqual(full["reason"], "DISK_LIMIT")
        self.assertEqual(full["newTrials"], 8)
        self.assertEqual(full["completed"], 1)
        recovered = self.run_batch(after=paused["checkpoint"])
        self.assertEqual(recovered["completed"], 2)
        self.assertEqual(self.evolve.call_count, 3)

    def test_common_lock_and_lost_plan(self):
        with forward.locked(self.folder):
            with self.assertRaises(OSError):
                self.run_batch()
        (self.folder / "reports" / "2026-12-28").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "FORWARD_PLAN_MISSING"):
            self.run_batch()
        self.evolve.assert_not_called()

    def test_cli_paused_has_machine_readable_receipt(self):
        stdout = StringIO()
        with redirect_stdout(stdout):
            status = resume.main([
                "--root", str(self.root), "--pins", str(self.path), "--max-trials", "8",
            ])
        self.assertEqual(status, 4)
        receipt = json.loads(stdout.getvalue())
        self.assertIsNone(receipt["plan"])
        self.assertEqual(receipt["checkpoint"], forward.read(self.checkpoints / "BTC")[1])
        self.assertEqual(receipt["status"], "FORWARD_PAUSED")
