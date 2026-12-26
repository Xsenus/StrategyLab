"""A simulated morning must not modify a portable kit or claim a real night."""
from contextlib import chdir
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import morning_rehearsal as drill  # noqa: E402
from test_night import candles  # noqa: E402
from vision import DataError, sha  # noqa: E402


class MorningRehearsal(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.kit = root / "Перенос" / "data-kit"
        self.kit.mkdir(parents=True)
        self.html = root / "Утро.html"
        self.pin = sha(b"rehearsal")
        self.version = sha(b"development")
        self.record = dict(scope="demo", development=dict(dataset=self.version),
                           holdoutRead=False, disclosureAuthorized=False)

    def test_scope_destination_and_worker_are_checked_before_running(self):
        with patch.object(drill, "copy_release") as copy, patch.object(
                drill.demo_rehearsal, "verify", return_value=self.record) as verify:
            self.html.write_bytes(b"preserve")
            for bad in (self.html, self.kit.parent / "extra.html", self.kit / "input.html",
                        self.html.with_suffix(".txt"), self.html.parent / ".." / "other.html"):
                with self.subTest(path=bad), self.assertRaisesRegex(DataError, "MORNING_DESTINATION"):
                    drill.exercise(self.kit, self.pin, bad)
            self.assertEqual(self.html.read_bytes(), b"preserve")
            with patch.dict(os.environ, STRATEGYLAB_MODEL_PIPE="fixture"), self.assertRaisesRegex(
                    DataError, "MORNING_ISOLATION"):
                drill.exercise(self.kit, self.pin, self.html)
            verify.assert_not_called()
            self.html.unlink()
            for key, value in (("scope", "research"), ("holdoutRead", True), ("disclosureAuthorized", True)):
                verify.return_value = dict(self.record, **{key: value})
                with self.assertRaisesRegex(DataError, "MORNING_SCOPE"):
                    drill.exercise(self.kit, self.pin, self.html)
            copy.assert_not_called()
        self.assertFalse(self.html.exists())

    def test_changed_input_never_publishes_a_report(self):
        with patch.object(drill.demo_rehearsal, "verify", side_effect=[self.record, DataError("DIGEST_MISMATCH")]), \
                patch.object(drill, "copy_release", return_value=True), \
                patch.object(drill, "calculate", return_value=(b"discard", {})), \
                self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            drill.exercise(self.kit, self.pin, self.html)
        self.assertEqual(list(self.html.parent.iterdir()), [self.kit.parent])

    def test_current_directory_protects_the_entire_portable_kit(self):
        import recovery_drill

        with chdir(self.kit), patch.object(drill.demo_rehearsal, "verify", side_effect=AssertionError) as verify:
            for source in (Path("."), self.kit):
                for exercise, name, code in (
                    (drill.exercise, "night.html", "MORNING_DESTINATION"),
                    (recovery_drill.exercise, "restore", "DRILL_DESTINATION"),
                ):
                    with self.subTest(source=source, file=name), self.assertRaisesRegex(DataError, code):
                        exercise(source, self.pin, self.kit.parent / name)
            verify.assert_not_called()
        self.assertEqual(list(self.kit.parent.iterdir()), [self.kit])

    def test_embedded_protocol_matches_replayed_job_and_is_marked_as_simulated(self):
        series = candles()
        with patch.object(drill.demo_rehearsal, "verify", return_value=self.record) as verify, \
                patch.object(drill, "copy_release", return_value=True) as copy, \
                patch("search.read_dataset", return_value=series), \
                patch.object(drill.morning, "read_dataset", return_value=series) as snapshot:
            result = drill.exercise(self.kit, self.pin, self.html)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(copy.call_args.args[0], self.kit / "data")
        self.assertEqual(copy.call_args.args[2:], (Path(), self.version))
        self.assertEqual(snapshot.call_args.args[1], self.version)
        raw = self.html.read_bytes()
        self.assertIn(drill.NOTICE.encode(), raw)
        self.assertNotIn(str(self.html.parent).encode(), raw)
        self.assertEqual(result["htmlSha256"], sha(raw))
        self.assertEqual(result["rehearsalSha256"], self.pin)
        self.assertTrue(result["simulatedState"] and result["demo"])
        self.assertFalse(result["accepted"] or result["holdoutRead"])
        self.assertEqual((result["paidCalls"], result["calendarDays"]), (0, 0))
        data = json.loads(raw.split(b'id="data">')[1].split(b"</script>")[0])
        self.assertEqual(len(data["series"]), 1)
        self.assertEqual(result["series"], sha(data["series"][0]["summary"].encode()))
        self.assertEqual(result["receipt"], sha(data["morning"]["receipt"].encode()))
        receipt = json.loads(data["morning"]["receipt"])
        self.assertEqual(receipt["job"]["digest"], result["series"])
        self.assertEqual(len(receipt["ideas"]), 6)
        self.assertEqual(receipt["stateSha256"], result["stateSha256"])
        self.assertEqual(list(self.kit.iterdir()), [])
