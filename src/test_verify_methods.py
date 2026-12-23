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
        cls.version = sha(b"synthetic-methods")
        plan = cm.protocol()
        cls.small = dict(plan, seeds=plan["seeds"][:1], planned=plan["planned"][:1])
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
        self.assertEqual(json.loads(out.getvalue())["status"], "VERIFIED")
        self.read.assert_called_once_with(self.root, self.version, validation=False)
        trial.assert_called_once_with(self.root, self.version, reverse=True)
        self.assertEqual(inventory(), before)
        (folder / "repeat.json").unlink()
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as out:
            self.assertEqual(vm.main(args), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((folder / "repeat.json").exists())
        self.read.assert_called_once()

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
