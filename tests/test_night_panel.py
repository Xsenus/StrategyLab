"""Exercise the optional panel check with synthetic HTTP responses, without a browser or database."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import MagicMock, patch

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
with patch.dict(sys.modules, {"playwright.sync_api": MagicMock()}):
    check = runpy.run_path(str(CHECKS / "night_panel.py"))["check"]

DAY = dict(day="2020-02-28", id="64e8772b-356c-4be2-5060-cac901ec7c20")
NEXT = dict(day="2020-02-29", id="2e63f09c-3a2b-3fa0-ed8c-610612d605d8")


def completed(night=DAY):
    return dict(id=night["id"], state="completed", spec=dict(mode="research", day=night["day"]),
                progress=100, attempts=1, dataset="a" * 64, variants=6, digest="b" * 64,
                created="2020-02-28T16:59:01Z", updated="2020-02-28T16:59:10Z", error=None)


class NightPanelTests(unittest.TestCase):
    def setUp(self):
        self.page = MagicMock()
        self.page.evaluate.return_value = True
        self.out = StringIO()
        self.enterContext(redirect_stdout(self.out))
        self.state = dict(test=True, queueStopped=False, night=DAY, jobs=[])
        self.posts = []
        self.pre_day = DAY
        self.final_day = DAY
        self.first_reply = self.reply = DAY
        self.status = 200
        self.after = [completed()]
        self.page.request.get.side_effect = self.read
        self.page.expect_response.side_effect = self.listen
        self.page.locator.side_effect = self.element
        self.pending = None

    def read(self, url):
        response = MagicMock(status=200)
        response.json.return_value = deepcopy(self.state)
        return response

    def listen(self, predicate):
        self.predicate = predicate
        self.pending = MagicMock()
        self.pending.__enter__.return_value = self.pending
        return self.pending

    def element(self, selector):
        el = MagicMock()
        if selector == "#submit":
            el.press.side_effect = self.research
            el.click.side_effect = self.explore
        return el

    def explore(self):
        self.state["night"] = self.pre_day

    def research(self, key):
        first = not self.posts
        night = self.first_reply if first else self.reply
        self.posts.append(night["id"])
        self.state.update(night=DAY if first else self.final_day,
                          jobs=[completed()] if first else self.after)
        if self.pending is not None:
            response = MagicMock(url="http://127.0.0.1:5189/api/research", status=200 if first else self.status)
            response.request.method = "POST"
            response.json.return_value = dict(id=night["id"])
            self.assertTrue(self.predicate(response))
            response.request.method = "GET"
            self.assertFalse(self.predicate(response))
            response.request.method = "POST"
            response.url = "http://127.0.0.1:5189/api/jobs"
            self.assertFalse(self.predicate(response))
            self.pending.value = response
            self.pending = None

    def reject(self, expected):
        with self.assertRaises(RuntimeError):
            check(self.page)
        self.assertEqual(self.posts, expected)
        self.assertNotIn("replay passed", self.out.getvalue())

    def test_same_id_and_same_completed_result_pass(self):
        check(self.page)
        self.assertEqual(self.posts, [DAY["id"]] * 2)
        self.assertEqual(self.page.expect_response.call_count, 2)
        self.assertIn("replay passed", self.out.getvalue())

    def test_next_day_before_repeat_stops_before_second_submission(self):
        self.pre_day = self.reply = self.final_day = NEXT
        self.after.append(completed(NEXT))
        self.reject([DAY["id"]])

    def test_rollover_during_submit_cannot_pass_as_a_replay(self):
        self.reply = self.final_day = NEXT
        self.after.append(completed(NEXT))
        self.reject([DAY["id"], NEXT["id"]])

    def test_midnight_after_both_responses_does_not_change_the_job(self):
        self.final_day = NEXT
        check(self.page)
        self.assertEqual(self.posts, [DAY["id"]] * 2)
        self.assertIn("replay passed", self.out.getvalue())

    def test_unavailable_queue_or_non_test_panel_never_submits(self):
        for fields in (dict(queueStopped=True), dict(queueStopped=None), dict(test=False),
                       dict(jobs=[dict(state="running")])):
            with self.subTest(fields=fields), patch.dict(self.state, fields):
                self.reject([])

    def test_rejected_post_cannot_reuse_a_stale_success_message(self):
        self.status = 409
        self.reject([DAY["id"]] * 2)

    def test_mismatched_first_response_stops_immediately(self):
        self.first_reply = NEXT
        self.reject([NEXT["id"]])

    def test_wrong_expected_id_cannot_start_a_run(self):
        self.state["night"] = dict(DAY, id=NEXT["id"])
        self.reject([])

    def test_response_must_match_even_if_the_final_list_looks_right(self):
        self.reply = NEXT
        self.reject([DAY["id"], NEXT["id"]])

    def test_missing_duplicate_or_changed_result_is_not_a_replay(self):
        for jobs in ([], [completed(), completed()], [dict(completed(), attempts=2)],
                     [dict(completed(), digest="c" * 64)], [dict(completed(), state="failed")],
                     [dict(completed(), created="2020-02-28T16:59:02Z")]):
            with self.subTest(jobs=jobs):
                self.posts.clear()
                self.state["jobs"] = []
                self.after = jobs
                self.reject([DAY["id"]] * 2)
