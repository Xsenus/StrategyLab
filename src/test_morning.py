"""Only synthetic inputs. The operator export and job times below are fixtures."""

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import morning as m
from test_night import candles
from search import compact, search
from vision import DataError, sha


class MorningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.day = date(2026, 12, 22)
        version = sha(b"synthetic")
        spec = dict(m.NIGHT, day=str(cls.day))
        with patch("search.read_dataset", return_value=candles()):
            key = search(cls.root, spec, version)
        cls.job = dict(
            id=m.night_id(cls.day), spec=spec, state="completed", attempts=1, progress=100,
            dataset=version, digest=key, variants=6, error=None,
            created="2026-12-21T19:00:00Z", updated="2026-12-21T19:02:00Z",
        )
        cls.folder = cls.root / "search" / key
        cls.state = cls.root / "state.json"

    def note(self, jobs):
        raw = compact(dict(test=True, jobs=jobs, unrelated="private-canary"))
        self.state.write_bytes(raw)
        result = m.generate(self.root, self.state, sha(raw), self.day, False)
        path = Path(result["report"])
        receipt = (path.parent / "receipt.json").read_bytes()
        self.assertNotIn(b"private-canary", receipt)
        self.assertEqual(sha(receipt), path.parent.name)
        note = json.loads(receipt)
        self.assertEqual(sha(path.read_bytes()), note["reportSha256"])
        return note, path.read_text(encoding="utf-8")

    def test_observe_verified_receipt_before_at_and_after_deadline(self):
        self.note([self.job])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        deadline = m.datetime.fromisoformat("2026-12-22T03:00:00+00:00")
        observed = []
        for delta in (-1, 0, 1):
            now = deadline + m.timedelta(microseconds=delta)
            with patch("morning.utc_clock", return_value=now):
                result = m.observe_receipt(self.root, run["receipt"])
            self.assertEqual(result["observedByDeadline"], delta <= 0)
            self.assertEqual(result["observedUtc"], now.isoformat())
            self.assertEqual(result["deadlineUtc"], deadline.isoformat())
            self.assertTrue(result["demo"])
            self.assertEqual(result["status"], "COMPLETE")
            observed.append(result)
        self.assertEqual(len({o["path"] for o in observed}), 3)
        for item in observed:
            raw = Path(item["path"]).read_bytes()
            self.assertEqual(sha(raw), item["sha256"])
            self.assertEqual(json.loads(raw)["receipt"], run["receipt"])
        self.assertEqual(run, m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False))

    def test_observation_preserves_absence_and_refuses_damage_or_clock_skew(self):
        self.note([])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        self.assertEqual(m.observe_receipt(self.root, run["receipt"])["status"], "absent")
        path = Path(run["report"])
        original = path.read_bytes()
        try:
            path.write_bytes(original + b"!")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                m.observe_receipt(self.root, run["receipt"])
        finally:
            path.write_bytes(original)
        self.note([self.job])
        run = m.generate(self.root, self.state, sha(self.state.read_bytes()), self.day, False)
        with patch("morning.utc_clock", return_value=m.datetime.fromisoformat(self.job["created"])):
            with self.assertRaisesRegex(DataError, "MORNING_CLOCK"):
                m.observe_receipt(self.root, run["receipt"])

    def test_exact_fees_links_and_stable_repeat(self):
        note, body = self.note([self.job])
        self.assertEqual((note, body), self.note([self.job]))
        self.assertTrue(note["demo"])
        self.assertEqual(note["status"], "COMPLETE")
        self.assertEqual(len(note["ideas"]), 6)
        for idea in note["ideas"]:
            name = idea["id"] + ".json"
            raw = (self.folder / name).read_bytes()
            self.assertIn(f"../../search/{self.job['digest']}/{name}", body)
            self.assertEqual(idea["digest"], sha(raw))
            fees = sum(m.Decimal(str(t["fee"])) for t in json.loads(raw)["trades"])
            self.assertEqual(m.Decimal(idea["simulatedFees"]), fees)
        self.assertEqual(note["paidCalls"], 0)

    def test_incomplete_costs_are_unknown(self):
        for status in ("failed", "cancelled", "queued", "running", "absent"):
            job = dict(self.job, state=status, digest=None, variants=0, progress=38)
            if status == "failed":
                job["error"] = "DISK_BUSY"
            note, body = self.note([] if status == "absent" else [job])
            self.assertEqual(note["status"], status)
            self.assertEqual(note["ideas"], [])
            self.assertIsNone(note["paidCalls"])
            self.assertNotIn("summary.json", body)
            if status == "failed":
                self.assertIn("DISK_BUSY", body)

    def test_fail_closed_job_and_state_binding(self):
        for change in (
            dict(id="other"), dict(dataset="b" * 64), dict(variants=True),
            dict(spec=dict(self.job["spec"], day="2026-12-23")),
            dict(created="2026-12-20T19:00:00Z"), dict(attempts=0),
        ):
            with self.subTest(change=change), self.assertRaises(DataError):
                self.note([dict(self.job, **change)])
        with self.assertRaisesRegex(DataError, "DUPLICATE_JOB"):
            self.note([self.job, self.job])
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            m.generate(self.root, self.state, "0" * 64, self.day, True)

    def test_corrupted_detail_blocks_before_export(self):
        summary = json.loads((self.folder / "summary.json").read_bytes())
        path = self.folder / (summary["rows"][0]["id"] + ".json")
        original = path.read_bytes()
        try:
            path.write_bytes(original + b" ")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                self.note([self.job])
        finally:
            path.write_bytes(original)

    def test_model_absent_and_forged_arm_totals(self):
        report = json.loads((self.folder / "summary.json").read_bytes())
        group = [r for r in report["rows"] if r["proposal"]["arm"] == "baseline"]
        report["rows"] = group
        report["research"]["model"] = False
        report["research"]["arms"]["researcher"] = dict(
            count=0, meanEdge=None, investigate=0, positive=0,
        )
        for offset in (0, 10):
            report["research"]["arms"]["baseline"]["meanEdge"] += offset
            raw = compact(report)
            key = sha(raw)
            folder = self.folder.parent / key
            folder.mkdir()
            (folder / "summary.json").write_bytes(raw)
            for row in group:
                name = row["id"] + ".json"
                (folder / name).write_bytes((self.folder / name).read_bytes())
            job = dict(self.job, variants=3, digest=key)
            if offset:
                with self.assertRaisesRegex(DataError, "MORNING_MEAN"):
                    self.note([job])
            else:
                note, body = self.note([job])
                self.assertEqual(note["status"], "CONTROL_ONLY")
                self.assertIn("3 из 6", body)

    def test_untrusted_reasons_are_plain_text(self):
        safe = m.safe_text("[open](file://example)\n<script>")
        self.assertNotIn("[open](", safe)
        self.assertNotIn("<script>", safe)
        self.assertNotIn("\n", safe)


if __name__ == "__main__":
    unittest.main()
