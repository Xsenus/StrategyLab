"""Compare two independently repeated training arms on synthetic snapshots."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import forward
import forward_control as control
import test_forward_attempts as fixtures


class Comparison(unittest.TestCase):
    def setUp(self):
        self.inputs = fixtures.AttemptExport()
        self.addCleanup(self.inputs.doCleanups)
        self.inputs.setUp()
        self.digest = self.inputs.freeze()

    def test_budgets_paired_starts_and_repeated_computation(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = control.main(
                [
                    "--root",
                    str(self.inputs.root),
                    "--plan",
                    self.digest,
                    "--destination",
                    str(self.inputs.out),
                ]
            )
        self.assertEqual(status, 0)
        receipt = json.loads(stdout.getvalue())
        report, pin = forward.read(self.inputs.out)
        self.assertEqual(receipt["sha256"], pin)
        self.assertEqual(report["reproduced"], 50)
        self.assertFalse(report["selection"])
        self.assertEqual(len(receipt["runsNs"]), 2)
        for name in ("evolution", "random"):
            self.assertEqual(report["totals"][name]["trials"], 400)
            for row in report["rows"].values():
                self.assertEqual(row[name]["trials"], 8)
                self.assertEqual(row["sharedStart"], 4)
                self.assertGreaterEqual(row["overlap"], 4)
        self.assertEqual(self.inputs.load.call_count, 100)

    def test_difference_in_second_pass_is_not_published(self):
        original = control.compare_asset

        def changed(*args, reverse):
            result, times = original(*args, reverse=reverse)
            if reverse:
                result["random"]["executable"] += 1
            return result, times

        with patch.object(control, "compare_asset", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "FORWARD_CONTROL_REPEAT"):
                control.compare(self.inputs.root, self.digest)
        self.assertFalse(self.inputs.out.exists())

    def test_unpinned_plan_blocks_before_archive_reads(self):
        with self.assertRaisesRegex(ValueError, "FORWARD_PLAN_HASH"):
            control.compare(self.inputs.root, "1" * 64)
        self.inputs.load.assert_not_called()

    def test_duplicate_or_short_arm_is_rejected(self):
        for group in ([], [{"key": "duplicate"}] * 8):
            with self.assertRaisesRegex(ValueError, "FORWARD_CONTROL_BUDGET"):
                control.metrics(group)
