"""No scheduler, HTTP server or database required."""

import json
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import night_audit as night  # noqa: E402


class AuditTests(unittest.TestCase):
    def setUp(self):
        day = "2026-12-23"
        start = "2026-12-22T19:00:01.0000000Z"
        finish = "2026-12-22T19:01:00Z"
        self.task = dict(
            state="Ready", start=start, result=0,
            events=[dict(id=i, instance="a", time=finish if i == 102 else start)
                    for i in [107, 100, 102]],
        )
        self.job = dict(
            id="15faac6c-2167-feed-8167-10049748cbb9", state="completed",
            spec=dict(mode="research", symbol="ALL", family="combined",
                      min=5, max=120, step=1, day=day),
            dataset="a" * 64, variants=6, created="2026-12-22T19:00:02Z",
            updated="2026-12-22T19:00:55Z", attempts=1,
        )
        self.state = dict(jobs=[self.job], test=False)
        self.files = {}
        self.path = "jobs/" + self.job["id"]
        self.rows = []
        for i in range(6):
            key = f"BTC-sma-and-momentum-{i + 5}"
            data = json.dumps(dict(id=key, prices=["private"])).encode()
            self.files[self.path + "/variants/" + key] = data
            self.rows.append(dict(id=key, hash=sha256(data).hexdigest(),
                                  proposal=dict(arm="baseline" if i < 3 else "researcher")))
        self.publish()

    def publish(self, model=True):
        report = dict(spec=self.job["spec"], dataset=self.job["dataset"],
                      rows=self.rows, research=dict(model=model))
        self.files[self.path] = data = json.dumps(report).encode()
        self.job["digest"] = sha256(data).hexdigest()

    def check(self, expected):
        self.files["state"] = json.dumps(self.state).encode()
        result = night.audit(self.task, self.files.__getitem__)
        self.assertEqual(result["status"], expected, result)
        self.assertNotIn("private", json.dumps(result))
        return result

    def test_timer_and_control_only(self):
        result = self.check("MATCH")
        self.assertEqual(result["planned"], "2026-12-23T02:00:00+07:00")
        self.assertEqual(result["variants"], 6)
        self.rows = self.rows[:3]
        self.job["variants"] = 3
        self.publish(False)
        self.assertEqual(self.check("MATCH")["variants"], 3)

    def test_manual_missing_and_unrelated_events(self):
        self.task["events"][0]["id"] = 110
        self.assertEqual(self.check("TIMER_UNCONFIRMED")["trigger"], "manual")
        self.task["events"][0].update(id=107, instance="b")
        self.check("TIMER_UNCONFIRMED")
        self.task["events"] = []
        self.check("TIMER_UNCONFIRMED")

    def test_stale_job_or_late_completion(self):
        self.job["created"] = "2026-12-22T18:59:59Z"
        self.check("JOB_OUTSIDE_RUN")
        self.job.update(created=self.task["start"], updated="2026-12-22T19:01:01Z")
        self.check("JOB_OUTSIDE_RUN")

    def test_wrong_job_or_state(self):
        self.state["test"] = True
        self.check("TEST_DATABASE")
        self.state["test"] = False
        self.job["state"] = "cancelled"
        self.check("JOB_INCOMPLETE")
        self.job["id"] = "other"
        self.check("JOB_MISMATCH")
        self.state["jobs"].append(self.job)
        self.check("JOB_COUNT")
        self.state["jobs"].clear()
        self.check("JOB_COUNT")

    def test_missing_task_and_failure_skip_http(self):
        def forbidden(path):
            self.fail(path)

        self.assertEqual(night.audit({"error": "TASK_MISSING"}, forbidden)["status"],
                         "TASK_MISSING")
        self.task["result"] = 3
        self.assertEqual(night.audit(self.task, forbidden)["status"], "TASK_FAILED")

    def test_summary_and_variant_digests(self):
        self.files[self.path] += b" "
        self.check("DIGEST_MISMATCH")
        self.publish()
        self.job["dataset"] = "b" * 64
        self.check("REPORT_MISMATCH")
        self.publish()
        self.files[next(iter(self.files))] += b" "
        self.check("DIGEST_MISMATCH")

    def test_bad_rows(self):
        self.rows[0]["id"] = "../private"
        self.publish()
        self.check("VARIANT_ID")
        self.rows[0] = self.rows[1]
        self.publish()
        self.check("VARIANTS")

    @patch("night_audit.HTTPConnection")
    def test_only_local_get_no_redirects(self, connection):
        conn = connection.return_value
        conn.getresponse.return_value.status = 302
        self.assertEqual(night.audit(self.task)["status"], "HTTP_ERROR")
        connection.assert_called_once_with("127.0.0.1", 5188, timeout=5)
        conn.request.assert_called_once_with("GET", "/api/state")
        conn.close.assert_called_once()
