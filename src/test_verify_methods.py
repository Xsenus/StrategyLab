"""Adversarial fixtures for the read-only L32 verifier. Synthetic inputs only."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import compare_methods as cm
from test_night import candles
import verify_methods as vm
from vision import DataError, sha


class SavedComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = cm.compact(dict(demo=True, series={
            symbol: dict(pages=[dict(demo=True)] * 29) for symbol in cm.SYMBOLS
        }))
        cls.version = sha(cls.manifest)
        plan = cm.protocol()
        cls.small = dict(plan, seeds=plan["seeds"][:2], planned=plan["planned"][:2])
        cls.series = candles()
        with patch.object(cm, "protocol", return_value=cls.small), \
                patch.object(cm, "read_dataset", return_value=cls.series):
            cls.first, timing = cm.trial(Path("synthetic"), cls.version, False)
            cls.summary = dict(**cm.compare(cls.first, cls.first), dataset=cls.version,
                               protocol=cm.PLAN_SHA, timings=[timing, timing])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        release = self.root / "versions" / self.version
        release.mkdir(parents=True)
        (release / "manifest.json").write_bytes(self.manifest)
        self.enterContext(patch.object(cm, "protocol", return_value=self.small))
        self.read = self.enterContext(patch.object(cm, "read_dataset", return_value=self.series))
        self.enterContext(patch.object(cm, "publish", side_effect=AssertionError("not read-only")))

    def save(self, first=None, repeat=None, summary=None, transform=None):
        a = cm.compact(self.first if first is None else first)
        b = a if repeat is None else cm.compact(repeat)
        note = dict(self.summary if summary is None else summary, primarySha256=sha(a), repeatSha256=sha(b))
        raw = cm.compact(note)
        if transform:
            raw = transform(raw)
        folder = self.root / sha(raw)
        folder.mkdir(exist_ok=True)
        for name, body in (("primary", a), ("repeat", b), ("summary", raw)):
            (folder / (name + ".json")).write_bytes(body)
        return folder.name

    def check(self, key):
        return vm.verify(self.root, self.version, self.root, key)

    def test_cli_recomputes_from_development_data_without_writes_or_repairs(self):
        key = self.save()
        folder = self.root / key
        args = ["--root", str(self.root), "--dataset", self.version, "--reports", str(self.root),
                "--sha256", key]

        def inventory():
            return {p.name: (p.stat().st_mtime_ns, sha(p.read_bytes())) for p in folder.iterdir()}

        before = inventory()
        with redirect_stdout(StringIO()) as out, patch.object(cm, "trial", wraps=cm.trial) as trial:
            self.assertEqual(vm.main(args), 0)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["status"], "VERIFIED")
        self.assertIs(receipt["demo"], True)
        self.assertEqual(receipt["budget"], dict(
            seeds=self.small["seeds"], slotsPerArmPerSeed=3, checksPerArmPerSeed=9,
            calibrationRows=112, reserved=6, benchmarkChecks=4,
        ))
        self.read.assert_called_once_with(self.root, self.version, validation=False)
        trial.assert_called_once_with(self.root, self.version, reverse=True)
        self.assertEqual(inventory(), before)
        (folder / "repeat.json").unlink()
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as out:
            self.assertEqual(vm.main(args), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((folder / "repeat.json").exists())
        self.read.assert_called_once()

    def test_demo_flag_requires_the_original_manifest_even_when_replay_is_cached(self):
        key = self.save()
        (self.root / "versions" / self.version / "manifest.json").write_bytes(b"{}")
        with patch.object(cm, "trial", return_value=(self.first, {})):
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                self.check(key)

    def test_reissued_pins_cannot_hide_conflicting_demo_labels(self):
        legacy = dict(series={symbol: dict(pages=[{} for _ in range(29)]) for symbol in cm.SYMBOLS})
        for field in ("usage", "available_utc", "series", "page", "numeric", "missing", "duplicate", "marker"):
            release = json.loads(self.manifest) if field == "missing" else deepcopy(legacy)
            entry = release["series"]["ETH/USDT"]
            if field == "usage":
                release[field] = "StrategyLab synthetic data (DEMO)"
            elif field == "available_utc":
                release[field] = "Artificial daily candles for offline exercises only"
            elif field == "series":
                entry["demo"] = True
            elif field == "missing":
                del entry["pages"][-1]["demo"]
            elif field == "marker":
                (self.root / "SYNTHETIC-DEMO.txt").touch()
            elif field in ("page", "numeric"):
                entry["pages"][-1]["demo"] = True if field == "page" else 0
            raw = cm.compact(release)
            if field == "duplicate":
                raw = b'{"demo":true,"demo":false,' + raw[1:]
            version = sha(raw)
            folder = self.root / "versions" / version
            folder.mkdir()
            (folder / "manifest.json").write_bytes(raw)
            first = dict(self.first, dataset=version)
            key = self.save(first=first, summary=dict(self.summary, dataset=version))
            with self.subTest(field=field), patch.object(cm, "trial", return_value=(first, {})) as replay:
                with self.assertRaisesRegex(DataError, "^METHODS_SOURCE$"):
                    vm.verify(self.root, version, self.root, key)
                replay.assert_not_called()

    def test_equal_totals_cannot_hide_work_shifted_to_another_seed_or_slot(self):
        for arm in cm.ARMS:
            shifted = deepcopy(self.first)
            shifted[arm][2]["seed"] = self.small["seeds"][1]
            with self.subTest(arm=arm), self.assertRaisesRegex(DataError, "METHODS_SEEDS"):
                self.check(self.save(first=shifted))
            shifted = deepcopy(self.first)
            rows = shifted[arm]
            rows[1]["ledgers"].append(rows[0]["ledgers"].pop())
            with self.subTest(arm=arm), self.assertRaisesRegex(DataError, "METHODS_SCENARIOS"):
                self.check(self.save(first=shifted))
        shifted = deepcopy(self.first)
        shifted["training"].reverse()
        with self.assertRaisesRegex(DataError, "METHODS_SEEDS"):
            self.check(self.save(first=shifted))
        shifted = deepcopy(self.first)
        shifted["benchmarks"][cm.SYMBOLS[0]].pop()
        with self.assertRaisesRegex(DataError, "METHODS_SCENARIOS"):
            self.check(self.save(first=shifted))
        self.read.assert_not_called()

    def test_grid_reservations_and_calibration_are_bound_to_each_round(self):
        def reject(code, change):
            altered = deepcopy(self.first)
            change(altered)
            with self.assertRaisesRegex(DataError, "METHODS_" + code):
                self.check(self.save(first=altered))

        def swap_grid(a):
            rows = a["planned"]
            rows[0], rows[1] = rows[1], rows[0]

        reject("GRID", swap_grid)
        reject("RULE", lambda a: a["planned"][0].update(period=12.0))
        reject("CALIBRATION", lambda a: a["training"][0].update(rows=56.0))
        reject("SEEDS", lambda a: a["researcher"][0].update(seed=float(self.small["seeds"][0])))
        reject("SELECTION", lambda a: a["training"][0]["reserved"].pop())
        reject("SELECTION", lambda a: a["training"][0].update(reserved=["unknown"] * 3))
        for round_index in (0, 1):
            # A selected rule is unavailable to both its own and subsequent reserves.
            altered = deepcopy(self.first)
            altered["training"][round_index]["reserved"][0] = altered["researcher"][0]["id"]
            with self.assertRaisesRegex(DataError, "METHODS_SELECTION"):
                self.check(self.save(first=altered))
        self.read.assert_not_called()

    def test_overlap_counts_unique_signals_per_pair_and_costs_use_all_slots_per_pass(self):
        first = deepcopy(self.first)
        for arm in cm.ARMS:
            for row in first[arm]:
                row["targets"] = sha(b"identical")
                row["ledgers"] = [sha(b"flat")] * 3
                row.update(executable=False, blocked=0, buys=0)
        summary = dict(self.summary, **cm.compare(first, first))
        summary["timings"] = [
            dict(benchmarkNs=35, selectionNs=dict(researcher=50, planned=1),
                 checksNs=dict(researcher=n, planned=n * 2)) for n in (39, 60)
        ]
        with patch.object(cm, "trial", return_value=(first, {})):
            receipt = self.check(self.save(first=first, summary=summary))
        self.assertEqual(receipt["signalOverlap"], 2)
        self.assertEqual(receipt["arms"]["researcher"]["repeatedSignals"], 4)
        self.assertEqual(receipt["costs"]["primary"]["benchmarkNs"], 35)
        self.assertEqual(receipt["costs"]["primary"]["arms"]["researcher"],
                         dict(selectionNs=50, checksNs=39, checksNsPerSlot=6.5))
        self.assertEqual(receipt["costs"]["repeat"]["arms"]["planned"]["checksNsPerSlot"], 20)

    def test_rehashed_identical_edits_in_both_runs_do_not_verify(self):
        forged = deepcopy(self.first)
        forged["researcher"][0]["net"] += 1
        self.assertEqual(cm.compare(forged, forged)["status"], "REPRODUCED")
        with self.assertRaisesRegex(DataError, "METHODS_REPLAY"):
            self.check(self.save(first=forged))
        with self.assertRaisesRegex(DataError, "METHODS_DIVERGENCE"):
            self.check(self.save(repeat=forged))

    def test_rehashed_wrong_summary_and_timing_types(self):
        for changed in (dict(paidCalls=False), dict(overlap=99)):
            with self.subTest(change=changed), self.assertRaisesRegex(DataError, "METHODS_SUMMARY"):
                # The valid replay is shared for these summary-only mutations.
                with patch.object(cm, "trial", return_value=(self.first, {})):
                    self.check(self.save(summary=dict(self.summary, **changed)))
        for bad in (-1, 0.0, False, "0"):
            note = deepcopy(self.summary)
            note["timings"][0]["checksNs"]["planned"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(DataError, "METHODS_TIMINGS"):
                self.check(self.save(summary=note))
        self.read.assert_not_called()

    def test_wrong_version_environment_or_ambiguous_receipt_stops_before_replay(self):
        key = self.save()
        with self.assertRaisesRegex(DataError, "METHODS_SOURCE"):
            vm.verify(self.root, "1" * 64, self.root, key)
        with self.assertRaisesRegex(DataError, "METHODS_BLOCKED"):
            self.check(self.save(summary=dict(self.summary, status="BLOCKED")))
        other = dict(self.first, environment={})
        with self.assertRaisesRegex(DataError, "METHODS_ENVIRONMENT"):
            self.check(self.save(first=other))
        with self.assertRaisesRegex(DataError, "METHODS_SUMMARY"):
            self.check(self.save(transform=lambda b: b.replace(b'"paidCalls":0', b'"paidCalls":0,"paidCalls":0')))
        for name in ("summary", "primary", "repeat"):
            (self.root / self.save() / (name + ".json")).write_bytes(b"{}")
            with self.subTest(file=name), self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                self.check(key)
        self.read.assert_not_called()
