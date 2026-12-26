"""Offline report transfers using generated candles, without a registry server."""

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

sys.path.insert(0, str(dataset.ROOT / "checks"))
import demo_history  # noqa: E402
import recover_report as recovery  # noqa: E402
import registry_backup as registry  # noqa: E402
from research import NIGHT  # noqa: E402
from search import FIXED, compact, search  # noqa: E402

SMALL = dict(FIXED, mode="explore", symbol="BTC", family="sma", max=20)


class TransferScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.backup = cls.base / "original"
        cls.enterClassContext(patch.object(registry, "database", side_effect=AssertionError("database")))
        cls.enterClassContext(patch.object(vision.Client, "get", side_effect=AssertionError("network")))
        versions = demo_history.create(cls.backup)
        cls.version = versions["development"]["dataset"]
        cls.grid = search(cls.backup, SMALL, cls.version)
        cls.validation = search(cls.backup, FIXED, versions["validation"]["dataset"])
        cls.night = search(cls.backup, dict(NIGHT, day="2026-12-22"), cls.version)

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.base)))
        self.copy = self.temp / "copy"
        self.target = self.temp / "destination"

    def test_recovered_and_moved_demo_remain_labelled_without_directory_markers(self):
        for key in (self.grid, self.validation):
            out = self.temp / key
            result = recovery.restore(self.backup, key, out)
            self.assertEqual(result["status"], "RESTORED")
            self.assertIs(result["demo"], True)
            self.assertFalse(list(out.rglob(dataset.DEMO_MARKER)))
            self.assertFalse(list(out.rglob("latest")))
            moved = out.rename(self.temp / ("moved-" + key))
            self.assertEqual(recovery.verify_restored(moved, key), dict(result, status="VERIFIED"))

    def test_optional_operator_marker_does_not_rewrite_unmarked_history(self):
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(self.copy)
        key = search(self.copy, SMALL, version)
        (self.copy / dataset.DEMO_MARKER).write_text("operator note", encoding="ascii")
        result = recovery.restore(self.copy, key, self.target)
        self.assertEqual(result, dict(status="RESTORED", digest=key, dataset=version,
                                      mode="explore", variants=1))
        self.assertEqual(recovery.verify_restored(self.target, key), dict(result, status="VERIFIED"))

    def repin(self, key, edit=None):
        for name in ("versions", "snapshots"):
            shutil.copytree(self.backup / name, self.copy / name)
        folder = self.backup / "search" / key
        summary = json.loads((folder / "summary.json").read_bytes())
        if edit is not None:
            edit(summary)
        raw = compact(summary)
        digest = vision.sha(raw)
        out = self.copy / "search" / digest
        shutil.copytree(folder, out)
        (out / "summary.json").write_bytes(raw)
        return summary, digest

    def test_original_night_needs_no_latest_pointer_or_extra_marker(self):
        _, key = self.repin(self.night)
        self.assertEqual(key, self.night)
        self.assertIs(recovery.verify_restored(self.copy, key)["demo"], True)

    def test_ambiguous_sources_cannot_hide_behind_the_last_label(self):
        _, key = self.repin(self.grid)
        folder = self.copy / "search" / key
        body = (folder / "summary.json").read_bytes()
        raw = b'{"source":"Binance Vision",' + body[1:]
        changed = vision.sha(raw)
        (folder.rename(folder.with_name(changed)) / "summary.json").write_bytes(raw)
        with self.assertRaisesRegex(recovery.MemberError, "^RESTORE_CONTENTS$") as exc:
            recovery.verify_restored(self.copy, changed)
        self.assertEqual(exc.exception.member, f"search/{changed}/summary.json")

    def reject(self, summary, digest, member, code="RESTORE_SCOPE"):
        with patch.object(recovery, "search", side_effect=AssertionError("unexpected replay")):
            for call in (lambda: recovery.verify_restored(self.copy, digest),
                         lambda: recovery.restore(self.copy, digest, self.target)):
                with self.assertRaisesRegex(recovery.MemberError, "^" + code + "$") as exc:
                    call()
                self.assertEqual(exc.exception.member, member)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.temp.glob(".restore-*")))
        stamp = "2026-12-22T01:00:00+00:00"
        spec = summary["spec"]
        job = dict(id=registry.night_id(spec.get("day", "2026-12-22")), spec=spec, dataset=summary["dataset"],
                   state="completed", progress=100, attempts=1, lease=None, error=None,
                   created_at=stamp, updated_at=stamp, fingerprint=summary["fingerprint"])
        result = dict(digest=digest, fingerprint=job["fingerprint"], created_at=stamp, variants=len(summary["rows"]))
        data = vision.encode(dict(schema=1, jobs=[job], results=[result]))
        expected = "REGISTRY_SCOPE" if code == "RESTORE_SCOPE" else code
        with self.assertRaisesRegex(vision.DataError, "^" + expected + "$") as exc:
            registry.verify_registry(self.copy, data, locate=True)
        location = dict(archive="current", file=member, job=1)
        if expected == "REGISTRY_SCOPE":
            location["result"] = 1
        self.assertEqual(exc.exception.registry_location, location)

    def test_rehashed_grid_cannot_credit_a_provider_for_generated_bars(self):
        summary, key = self.repin(self.grid, lambda s: s.update(source="Binance Vision · CC BY-NC-SA 4.0"))
        self.reject(summary, key, f"search/{key}/summary.json")

    def test_rehashed_night_cannot_relabel_one_proposal(self):
        summary, key = self.repin(self.night, lambda s: s["rows"][-1]["proposal"].update(
            source="StrategyLab · indicators.py · Binance Vision (2019)"))
        self.reject(summary, key, f"search/{key}/summary.json")

    def test_reissued_manifest_cannot_drop_a_demo_label_on_the_other_pair(self):
        def change(summary):
            folder = self.copy / "versions" / self.version
            release = json.loads((folder / "manifest.json").read_bytes())
            del release["series"]["ETH/USDT"]["pages"][-1]["demo"]
            raw = vision.encode(release)
            summary["dataset"] = vision.sha(raw)
            (folder.rename(folder.with_name(summary["dataset"])) / "manifest.json").write_bytes(raw)

        summary, key = self.repin(self.grid, change)
        self.reject(summary, key, f"versions/{summary['dataset']}/manifest.json", "SNAPSHOT_SCOPE")
