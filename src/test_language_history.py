"""A new language study must not forget a previously reserved hypothesis."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import date
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import language_lab as lab
from language_model import menu
from search_checkpoint import compact
from test_language_lab import VERSION, fake
from vision import sha


FIRST, SECOND, NEXT = "2026-01-01", "2026-01-03", "2026-01-05"


def answers(day, used):
    proposals = []
    for _, choices, _ in menu(date.fromisoformat(day).toordinal(), used):
        family = next(iter(choices))
        proposals.append([family, choices[family][0], "Покупатели возвращаются после спада."])
    return fake(proposals, ["lag", "both", "fees"])


def frozen(day, used=()):
    return lab.freeze(day, VERSION, used, answers(day, used))


def ids(plan):
    return {p["id"] for p in plan["picks"]}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.fresh_history()
        self.first = frozen(FIRST)
        self.second = frozen(SECOND, ids(self.first))
        self.read = self.enterContext(patch.object(lab, "read_dataset", return_value={}))
        self.enterContext(patch.object(lab, "evaluate", side_effect=self.summary))

    def fresh_history(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "latest").write_text(VERSION, encoding="ascii")
        self.base = self.root / "language"

    @staticmethod
    def summary(plan, _):
        return dict(schema="language-study-v1", day=plan["day"], dataset=plan["dataset"],
                    planHash=sha(compact(plan)), rows=plan["picks"])

    def save(self, plan):
        lab.package(self.base / "plans" / plan["day"], "plan.json", plan)

    def report(self, plan):
        lab.package(self.base / "reports" / plan["day"], "summary.json", self.summary(plan, {}))

    def reject(self, day=NEXT):
        inference = Mock(side_effect=AssertionError("unexpected model invocation"))
        with self.assertRaisesRegex(ValueError, "PLAN_HISTORY"):
            lab.run(self.root, day, inference=inference)
        inference.assert_not_called()
        self.read.assert_not_called()
        self.assertFalse((self.base / "reports" / day).exists())
        if day == NEXT:
            self.assertFalse((self.base / "plans" / day).exists())

    def test_missing_first_plan_does_not_reset_exclusions(self):
        self.save(self.second)
        self.reject()

    def test_missing_middle_plan_detected_without_any_reports(self):
        self.save(self.first)
        self.save(frozen("2026-01-04", ids(self.first) | ids(self.second)))
        self.reject()

    def test_orphan_report_blocks_new_inference(self):
        self.save(self.first)
        self.report(self.second)
        self.reject()

    def test_previous_report_detects_replaced_plan_with_its_own_digest(self):
        self.report(self.first)
        self.first["picks"][0]["why"] = "Изменилось описание для первого правила."
        self.save(self.first)
        self.reject()

    def test_previous_picks_cannot_repeat_an_excluded_id(self):
        self.save(self.first)
        self.second["picks"][0] = self.first["picks"][0]
        self.save(self.second)
        self.reject()

    def test_invalid_or_duplicate_picks_do_not_reduce_the_budget(self):
        for bad in (self.first["picks"][:-1], self.first["picks"][:2] * 3,
                    [dict(p, id=p["id"] + "-wrong") for p in self.first["picks"]]):
            with self.subTest(count=len(bad)):
                self.fresh_history()
                self.save(dict(self.first, picks=bad))
                self.reject()

    def test_pending_plan_with_missing_predecessor_cannot_be_completed(self):
        self.save(self.second)
        self.reject(SECOND)

    def test_gaps_and_unfinished_plans_keep_all_reservations(self):
        self.save(self.second)
        self.save(self.first)
        self.report(self.first)
        used = ids(self.first) | ids(self.second)
        inference = Mock(return_value=nullcontext(answers(NEXT, used)))
        lab.run(self.root, NEXT, inference=inference)
        inference.assert_called_once()
        plan = lab.checked(self.base / "plans" / NEXT, "plan.json")
        self.assertEqual(plan["excluded"], sorted(used))
        self.assertTrue(ids(plan).isdisjoint(used))

    def test_can_finish_an_earlier_reserved_day_after_a_later_plan(self):
        self.save(self.first)
        self.save(self.second)
        result = lab.run(self.root, FIRST, inference=Mock(side_effect=AssertionError))
        self.assertEqual(result["planHash"], sha(compact(self.first)))

    def test_pending_plan_must_agree_with_later_reservations(self):
        self.save(self.first)
        self.save(frozen(SECOND))
        self.reject(FIRST)

    def audit(self, *args):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        out, err = io.StringIO(), io.StringIO()
        argv = ["language_lab.py", "--root", str(self.root), "--check-history", *args]
        with (
            patch.object(sys, "argv", argv),
            patch.object(lab, "run", side_effect=AssertionError),
            patch.object(lab, "latest", side_effect=AssertionError),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = lab.main()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        self.read.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_read_only_audit_includes_pending_plans_without_latest(self):
        self.save(self.first)
        self.report(self.first)
        self.save(self.second)
        (self.root / "latest").unlink()
        code, out, err = self.audit()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), dict(status="HISTORY_CONSISTENT", plans=2, reservedIds=12))

    def test_audit_distinguishes_empty_from_inconsistent_history(self):
        self.assertEqual(self.audit(), (3, "", "LANGUAGE_FAILED NO_HISTORY\n"))
        self.save(self.second)
        self.assertEqual(self.audit(), (3, "", f"LANGUAGE_FAILED PLAN_HISTORY {SECOND}\n"))

    def test_audit_does_not_accept_a_damaged_prior_report(self):
        self.save(self.first)
        self.report(self.first)
        (self.base / "reports" / FIRST / "sha256").write_text("0" * 64, encoding="ascii")
        self.assertEqual(self.audit(), (3, "", f"LANGUAGE_FAILED PLAN_HISTORY {FIRST}\n"))

    def test_audit_cannot_start_a_numeric_replay(self):
        with self.assertRaises(SystemExit) as exc:
            self.audit("--verify", FIRST)
        self.assertEqual(exc.exception.code, 2)

    def test_standalone_replay_does_not_require_the_entire_archive(self):
        self.save(self.second)
        self.report(self.second)
        result = lab.run(self.root, SECOND, verify_only=True, inference=Mock(side_effect=AssertionError))
        self.assertEqual(result, self.summary(self.second, {}))


if __name__ == "__main__":
    unittest.main()
