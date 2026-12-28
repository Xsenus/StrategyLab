"""Synthetic plan archives only. No prices, network, model or scheduler."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import language_lab as lab
import language_receipt as receipt
from search_checkpoint import compact
from test_language_history import FIRST, SECOND, NEXT, frozen, ids
from vision import sha


def snapshot(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in root.rglob("*")
    }


def publish(root, plan, *, complete=True, rows=None):
    base = root / "language"
    day = plan["day"]
    lab.package(base / "plans" / day, "plan.json", plan)
    if complete:
        report = dict(schema="language-study-v1", day=day, dataset=plan["dataset"],
                      planHash=sha(compact(plan)), rows=plan["picks"] if rows is None else rows)
        lab.package(base / "reports" / day, "summary.json", report)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.work / "local history"
        self.copy = self.work / "restored"
        self.directory = self.work / "receipts" / "first"
        self.one = frozen(FIRST)
        self.two = frozen(SECOND, ids(self.one))
        for name in ("run", "offline", "latest", "read_dataset", "locked"):
            self.enterContext(patch.object(lab, name, side_effect=AssertionError(name)))

    def invoke(self, *args, root=None, error=None):
        root = root or self.root
        before = snapshot(self.work if args[0] == "verify" or error else root)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = receipt.main(["--root", str(root), *map(str, args)])
        self.assertEqual(snapshot(self.work if args[0] == "verify" or error else root), before)
        if error:
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertEqual(err.getvalue(), "RECEIPT_FAILED " + error + "\n")
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def save(self, *, pending=False):
        publish(self.root, self.one)
        publish(self.root, self.two, complete=not pending)
        result = self.invoke("save", self.directory)
        self.assertEqual(result["status"], "RECEIPT_SAVED")
        self.assertEqual((result["plans"], result["reports"]), (2, 1 if pending else 2))
        return result["receiptSha256"]

    def test_receipt_is_portable_and_has_no_proposals_or_paths(self):
        pin = self.save()
        self.assertEqual(self.invoke("save", self.directory)["receiptSha256"], pin)
        body = (self.directory / "receipt.json").read_bytes()
        self.assertEqual(sha(body), pin)
        for row in json.loads(body)["entries"]:
            self.assertEqual(set(row), {"day", "planSha256", "reportSha256"})
        publish(self.copy, self.two)
        publish(self.copy, self.one)
        result = self.invoke("verify", self.directory, pin, root=self.copy)
        self.assertEqual(result, dict(status="RECEIPT_VERIFIED", through=SECOND,
                         receiptSha256=pin, verifiedPlans=2, addedPlans=0, completedPending=0))

    def test_lost_last_plan_and_report_otherwise_pass_local_consistency(self):
        pin = self.save()
        publish(self.copy, self.one)
        self.assertEqual(len(lab.reserved_picks(self.copy / "language")), 6)
        self.invoke("verify", self.directory, pin, root=self.copy, error="PLAN_MISSING_OR_REORDERED " + SECOND)

    def test_lost_report_alone_fails(self):
        pin = self.save()
        publish(self.copy, self.one)
        publish(self.copy, self.two, complete=False)
        self.invoke("verify", self.directory, pin, root=self.copy, error="REPORT_MISSING_OR_CHANGED " + SECOND)

    def test_reissued_report_cannot_replace_the_original(self):
        pin = self.save()
        publish(self.copy, self.one)
        publish(self.copy, self.two, rows=[])
        self.invoke("verify", self.directory, pin, root=self.copy, error="REPORT_MISSING_OR_CHANGED " + SECOND)

    def test_reissued_plan_and_matching_report_cannot_replace_the_original(self):
        pin = self.save()
        publish(self.copy, self.one)
        self.two["picks"][0]["why"] = "Изменилось описание для первого правила."
        publish(self.copy, self.two)
        self.invoke("verify", self.directory, pin, root=self.copy, error="PLAN_CHANGED " + SECOND)

    def test_new_plans_and_completion_of_a_pending_report_are_allowed(self):
        pin = self.save(pending=True)
        publish(self.root, self.two)
        publish(self.root, frozen(NEXT, ids(self.one) | ids(self.two)))
        result = self.invoke("verify", self.directory, pin)
        self.assertEqual((result["addedPlans"], result["completedPending"]), (1, 1))
        self.invoke("save", self.directory, error="RECEIPT_CONFLICT")
        self.assertEqual(sha((self.directory / "receipt.json").read_bytes()), pin)

    def test_edited_receipt_with_replaced_sidecar_fails_the_external_pin(self):
        pin = self.save()
        path = self.directory / "receipt.json"
        shortened = json.loads(path.read_bytes())
        shortened["entries"].pop()
        raw = compact(shortened)
        path.write_bytes(raw)
        (self.directory / "sha256").write_text(sha(raw), encoding="ascii")
        self.invoke("verify", self.directory, pin, error="RECEIPT_DIGEST")

    def test_malformed_receipt_rejected_even_with_matching_digests(self):
        self.save()
        path = self.directory / "receipt.json"
        receipt_data = json.loads(path.read_bytes())
        entries = receipt_data["entries"]
        for invalid in ([], entries[::-1], entries[:1] * 2, [dict(entries[0], note="text")]):
            raw = compact(dict(receipt_data, entries=invalid))
            path.write_bytes(raw)
            (self.directory / "sha256").write_text(sha(raw), encoding="ascii")
            self.invoke("verify", self.directory, sha(raw), error="RECEIPT_FORMAT")

    def test_sidecar_is_not_a_substitute_for_checking_the_body(self):
        pin = self.save()
        report = self.root / "language" / "reports" / FIRST / "summary.json"
        report.write_bytes(b"{}")
        self.invoke("verify", self.directory, pin, error="PLAN_HISTORY " + FIRST)
        self.invoke("save", self.work / "other", error="PLAN_HISTORY " + FIRST)

    def test_newer_broken_days_must_not_be_ignored(self):
        pin = self.save()
        publish(self.root, frozen(NEXT))
        self.invoke("verify", self.directory, pin, error="PLAN_HISTORY " + NEXT)

    def test_changing_inventory_does_not_publish_a_receipt(self):
        publish(self.root, self.one)
        initial = receipt.inventory(self.root / "language")
        with patch.object(receipt, "inventory", side_effect=[initial, []]):
            self.invoke("save", self.directory, error="HISTORY_CHANGED")

    def test_sibling_output_does_not_create_intermediate_folders_in_the_archive(self):
        publish(self.root, self.one)
        path = self.root / "unused" / ".." / ".." / "sibling"
        self.invoke("save", path)
        self.assertTrue((self.work / "sibling" / "receipt.json").is_file())
        self.assertFalse((self.root / "unused").exists())

    def test_missing_receipt_or_invalid_pin_never_falls_back_to_new_capture(self):
        pin = self.save()
        self.invoke("verify", self.work / "missing", pin, error="INVALID_INPUT")
        self.invoke("verify", self.directory, "x" * 64, error="INVALID_INPUT")
        self.invoke("verify", self.directory, "b" * 64, error="RECEIPT_DIGEST")

    def test_empty_history_or_output_inside_archive_never_creates_a_directory(self):
        self.invoke("save", self.directory, error="NO_HISTORY")
        publish(self.root, self.one)
        self.invoke("save", self.root / "nested" / "receipt", error="RECEIPT_LOCATION")


if __name__ == "__main__":
    unittest.main()
