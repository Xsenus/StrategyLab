"""No scheduler, HTTP server or database required."""

import json
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import night_audit as night  # noqa: E402


INSTANCE = "c3a3684d-adf7-46e7-9c52-6b221fea4ec5"
OTHER = "7fb8f899-aef6-4169-bd7a-808d4b8dd917"


class AuditTests(unittest.TestCase):
    def setUp(self):
        day = "2026-12-23"
        start = "2026-12-22T19:00:01.0000000Z"
        finish = "2026-12-22T19:01:00Z"
        self.task = dict(
            state="Ready", start=start, result=0,
            events=[dict(id=i, instance=INSTANCE, time=finish if i == 102 else start)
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
        for n, event in zip((10, 12, 13), self.task["events"]):
            event["record"] = n
        self.process = dict(record=11, time=start, pid=812, launcher=True, activity=INSTANCE)
        self.task["processes"] = [self.process]
        self.receipt = dict(id=self.job["id"], dataset=self.job["dataset"],
                            created=self.job["created"], pid=812, started=start)
        self.files = {}
        self.path = "jobs/" + self.job["id"]
        self.rows = []
        for i in range(6):
            key = f"BTC-sma-and-momentum-{i + 5}"
            data = json.dumps(dict(id=key, prices=["private"])).encode()
            self.files[self.path + "/variants/" + key] = data
            self.rows.append(dict(id=key, hash=sha256(data).hexdigest(),
                                  symbol="BTC/USDT", family="sma-and-momentum", period=i + 5, core=True,
                                  proposal=dict(id=key, day=day, arm="baseline" if i < 3 else "researcher")))
        self.publish()

    def publish(self, model=True):
        protocol = Path(__file__).resolve().parents[1] / "protocol/search-v1.json"
        report = dict(spec=self.job["spec"], dataset=self.job["dataset"],
                      protocol=sha256(protocol.read_bytes()).hexdigest(),
                      rows=self.rows, research=dict(model=model, budget=3, paidCalls=0))
        self.files[self.path] = data = json.dumps(report).encode()
        self.job["digest"] = sha256(data).hexdigest()

    def check(self, expected):
        self.files["state"] = json.dumps(self.state).encode()
        result = night.audit(self.task, self.files.__getitem__, lambda key: self.receipt)
        self.assertEqual(result["status"], expected, result)
        self.assertNotIn("private", json.dumps(result))
        return result

    def test_timer_and_control_only(self):
        result = self.check("MATCH")
        self.assertEqual(result["planned"], "2026-12-23T02:00:00+07:00")
        self.assertEqual(result["instance"], INSTANCE)
        self.assertEqual(result["launched"], "2026-12-23T02:00:01+07:00")
        self.assertEqual(result["jobCreated"], "2026-12-23T02:00:02+07:00")
        self.assertEqual(result["jobUpdated"], "2026-12-23T02:00:55+07:00")
        self.assertEqual(result["finished"], "2026-12-23T02:01:00+07:00")
        self.assertEqual(result["variants"], 6)
        self.rows = self.rows[:3]
        self.job["variants"] = 3
        self.publish(False)
        self.assertEqual(self.check("MATCH")["variants"], 3)

    def test_windows_ticks_survive_timezone_conversion(self):
        self.task["start"] = "2026-12-22T19:00:01.1234567Z"
        self.task["events"][1]["time"] = "2026-12-23T02:00:01.12345670+07:00"
        self.task["events"][2]["time"] = "2026-12-22T19:01:00.0000001Z"
        result = self.check("MATCH")
        self.assertEqual(result["planned"], "2026-12-23T02:00:00+07:00")
        self.assertEqual(result["started"], "2026-12-23T02:00:01.1234567+07:00")
        self.assertEqual(result["launched"], result["started"])
        self.assertEqual(result["finished"], "2026-12-23T02:01:00.0000001+07:00")

    def test_one_tick_changes_event_order_and_run_membership(self):
        timer, launch, finish = self.task["events"]
        for item, field, clock, error in (
                (timer, "time", "01.0000001", "TIMER_UNCONFIRMED"),
                (launch, "time", "02.0000001", "JOB_OUTSIDE_RUN"),
                (self.process, "time", "02.0000001", "ORIGIN_UNCONFIRMED"),
                (self.receipt, "started", "02.0000001", "ORIGIN_UNCONFIRMED"),
                (self.receipt, "created", "02.0000001", "NIGHT_REGISTRY_MISMATCH"),
                (self.job, "updated", "55.0000001", "NIGHT_REGISTRY_MISMATCH")):
            with self.subTest(field=field, error=error), patch.dict(
                    item, {field: f"2026-12-22T19:00:{clock}Z"}):
                self.check(error)
        finish["time"] = "2026-12-22T19:41:01Z"
        self.check("MATCH")
        finish["time"] = "2026-12-22T19:41:01.0000001Z"
        self.check("TIMER_UNCONFIRMED")

    def test_timer_and_launch_tolerances_use_the_tick_of_the_actual_start(self):
        timer, launch, _ = self.task["events"]
        self.task["start"] = "2026-12-22T19:00:01.0000001Z"
        timer["time"] = "2026-12-22T18:59:31.0000001Z"
        self.check("MATCH")
        with patch.dict(timer, time="2026-12-22T18:59:31Z"):
            self.check("TIMER_UNCONFIRMED")
        self.job["created"] = self.receipt["created"] = "2026-12-22T19:00:04Z"
        self.process["time"] = launch["time"] = "2026-12-22T19:00:03.0000001Z"
        self.receipt["started"] = self.process["time"]
        self.check("MATCH")
        launch["time"] = "2026-12-22T19:00:03.0000002Z"
        self.check("TIMER_UNCONFIRMED")

    def test_origin_tolerance_includes_two_seconds_exactly(self):
        self.receipt["started"] = "2026-12-22T18:59:59.0000000Z"
        self.check("MATCH")
        self.process["time"] = "2026-12-22T19:00:01.0000001Z"
        self.check("ORIGIN_UNCONFIRMED")

    def test_invalid_offsets_and_unrepresentable_times_cannot_match(self):
        for clock in ("20:00:01+00:60", "19:00:01+00:00:00.1",
                      "19:00:01.00000001Z", "19:00:01.12345678Z"):
            with self.subTest(clock=clock), patch.dict(self.task, start="2026-12-22T" + clock):
                self.check("INVALID_DATA")

    def test_error_field_cannot_report_success(self):
        for value in ("MATCH", "private", None):
            self.assertEqual(night.audit({"error": value})["status"], "INVALID_DATA")

    def test_rehashed_summary_needs_pinned_protocol_and_budget(self):
        raw = self.files[self.path]
        for field, value, code in (("protocol", "a" * 64, "PROTOCOL_MISMATCH"),
                                   ("protocol", None, "PROTOCOL_MISMATCH"),
                                   ("budget", 3.0, "RESEARCH_BUDGET"),
                                   ("budget", 4, "RESEARCH_BUDGET"),
                                   ("paidCalls", 1, "RESEARCH_BUDGET"),
                                   ("paidCalls", False, "RESEARCH_BUDGET")):
            with self.subTest(field=field, value=value):
                summary = json.loads(raw)
                target = summary if field == "protocol" else summary["research"]
                if value is None:
                    del target[field]
                else:
                    target[field] = value
                self.files[self.path] = changed = json.dumps(summary).encode()
                self.job["digest"] = sha256(changed).hexdigest()
                self.check(code)

    def test_proposal_must_identify_the_same_variant_and_day(self):
        for field, value in (("id", self.rows[1]["id"]), ("day", "2020-02-28")):
            with self.subTest(field=field), patch.dict(self.rows[0]["proposal"], {field: value}):
                self.publish()
                self.check("PROPOSAL_MISMATCH")

    def test_night_pool_and_rule_fields_are_checked_independently_of_digests(self):
        self.assertEqual(len(night.RULES), 4872)
        self.assertEqual(night.RULES["ETH-atr-and-breakout-120"], ("ETH/USDT", "atr-and-breakout", 120))
        for key in ("BTC-sma-and-momentum-4", "BTC-sma-and-momentum-121", "BTC-sma-and-sma-20",
                    "BTC-momentum-and-sma-5", "BTC-sma-and-unknown-10"):
            with self.subTest(key=key), patch.dict(self.rows[0], id=key):
                self.publish()
                self.check("VARIANT_ID")
        for field, value in (("core", False), ("core", 1), ("period", 5.0), ("period", 121),
                             ("symbol", "ETH/USDT"), ("family", "sma-and-rsi")):
            with self.subTest(field=field, value=value), patch.dict(self.rows[0], {field: value}):
                self.publish()
                self.check("RULE_MISMATCH")

    def test_ambiguous_documents_are_rejected_before_acceptance(self):
        data = json.dumps(self.state).encode().replace(b'"test": false', b'"test": true, "test": false')
        self.files["state"] = data
        result = night.audit(self.task, self.files.__getitem__, lambda key: self.receipt)
        self.assertEqual(result["status"], "INVALID_DATA")
        self.job["spec"]["step"] = True
        self.publish()
        self.check("JOB_MISMATCH")

    def test_no_float_counts_or_events(self):
        self.job["variants"] = 6.0
        self.check("VARIANTS")
        self.job["variants"] = 6
        self.task["events"][0]["id"] = 107.0
        self.check("TIMER_UNCONFIRMED")

    def test_receipt_must_be_single_valued(self):
        data = json.dumps(self.receipt).replace('"pid": 812', '"pid": 813, "pid": 812')
        self.files["state"] = json.dumps(self.state).encode()
        with patch.object(Path, "read_bytes", return_value=data.encode()):
            result = night.audit(self.task, self.files.__getitem__)
        self.assertEqual(result["status"], "ORIGIN_UNCONFIRMED")

    def test_manual_missing_and_unrelated_events(self):
        self.task["events"][0]["id"] = 110
        self.assertEqual(self.check("TIMER_UNCONFIRMED")["trigger"], "manual")
        self.task["events"][0].update(id=107, instance=OTHER)
        self.check("TIMER_UNCONFIRMED")
        self.task["events"] = []
        self.check("TIMER_UNCONFIRMED")

    def test_schedule_must_cover_the_observed_night_not_only_the_next_one(self):
        self.assertEqual(self.check("MATCH")["scheduleCheck"], "LEGACY_WINDOW")
        self.task["historyFrom"] = "2026-12-22T17:00:00Z"
        self.check("SCHEDULE_WINDOW")
        for first in ("2026-12-22T19:00:00Z", "2020-02-29T02:00:00+07:00"):
            self.task["startBoundary"] = first
            self.assertEqual(self.check("MATCH")["scheduleCheck"], "BOUNDARY_AND_STARTS")
        for change in (dict(startBoundary="2026-12-23T19:00:00Z"),
                       dict(startBoundary="2026-12-21T19:00:00.0000001Z"),
                       dict(startBoundary="2020-02-29T02:00:00Z"),
                       dict(historyFrom="2026-12-23T00:00:00.0000001+07:00")):
            with self.subTest(change=change), patch.dict(self.task, change):
                self.check("SCHEDULE_WINDOW")
        self.task.pop("historyFrom")
        self.check("SCHEDULE_WINDOW")

    def test_schedule_window_covers_every_record_at_windows_precision(self):
        self.task.update(startBoundary="2026-12-23T02:00:00+07:00",
                         historyFrom="2026-12-22T17:00:00Z",
                         start="2026-12-22T19:00:01.0000001Z")
        for record, time in ((1, "2026-12-23T00:00:00+07:00"),
                             (20, "2026-12-22T19:41:01.0000001Z")):
            extra = dict(id=102, record=record, instance=OTHER, time=time)
            with self.subTest(time=time), patch.dict(self.task, events=[extra, *self.task["events"]]):
                self.assertEqual(self.check("MATCH")["scheduleCheck"], "BOUNDARY_AND_STARTS")
        for record, time in ((1, "2026-12-22T16:59:59.9999999Z"),
                             (20, "2026-12-23T02:41:01.0000002+07:00")):
            for field, extra in (("events", dict(id=102, instance=OTHER)),
                                 ("processes", dict(self.process, activity=OTHER, pid=813))):
                extra.update(record=record, time=time)
                with self.subTest(time=time, field=field), patch.dict(
                        self.task, {field: [extra, *self.task[field]]}):
                    self.check("SCHEDULE_WINDOW")

    def test_process_at_query_end_is_in_range_but_too_late_to_launch(self):
        self.task.update(startBoundary="2026-12-23T02:00:00+07:00",
                         historyFrom="2026-12-22T17:00:00Z")
        # This is the only process between the timer and completion records.
        # It also has to agree with the launch and the INSERT, not just the query.
        self.process["time"] = "2026-12-23T02:41:01+07:00"
        self.check("ORIGIN_UNCONFIRMED")
        self.process["time"] = "2026-12-22T19:41:01.0000001Z"
        self.check("SCHEDULE_WINDOW")

    def test_manual_launch_cannot_hide_behind_an_alternate_guid_spelling(self):
        manual = dict(id=110, record=9, instance=OTHER, time=self.task["start"])
        self.task["events"].append(manual)
        self.check("MATCH")
        for value in (INSTANCE, INSTANCE.upper(), "{" + INSTANCE + "}", INSTANCE.replace("-", ""),
                      "00000000-0000-0000-0000-000000000000", None, "invalid"):
            with self.subTest(value=value), patch.dict(manual, instance=value):
                self.check("TIMER_UNCONFIRMED")
        manual.update(id=129)
        self.check("TIMER_UNCONFIRMED")

    def test_process_can_lack_activity_when_the_record_interval_is_unique(self):
        self.process.pop("activity")
        self.check("MATCH")
        self.process["activity"] = None
        self.check("MATCH")
        self.task["processes"].append(dict(self.process, record=12))
        self.task["events"][1]["record"] = 13
        self.task["events"][2]["record"] = 14
        self.check("ORIGIN_UNCONFIRMED")

    def test_event_log_record_numbers_are_unique_across_both_lists(self):
        extra = dict(id=102, record=9, instance=OTHER, time=self.task["start"])
        self.task["events"].append(extra)
        self.check("MATCH")
        with patch.dict(extra, record=2**63 - 1):
            self.check("MATCH")
        for record in (0, -1, True, 8.0, 9, 2**63):
            with self.subTest(record=record), patch.dict(
                    self.task, events=[dict(extra, record=record), *self.task["events"]]):
                self.check("ORIGIN_UNCONFIRMED")
        with patch.dict(self.task, processes=[dict(self.process, record=9), self.process]):
            self.check("ORIGIN_UNCONFIRMED")

    def test_process_id_must_fit_the_signed_night_origin_argument(self):
        for pid in (1, 2**31 - 1):
            self.process["pid"] = self.receipt["pid"] = pid
            self.assertEqual(self.check("MATCH")["launcherPid"], pid)
        for pid in (2**31, 2**32 - 1, 0, -1, True, 812.0):
            with self.subTest(pid=pid):
                self.process["pid"] = self.receipt["pid"] = pid
                self.check("ORIGIN_UNCONFIRMED")

    def test_earlier_invocation_cannot_hide_behind_last_run_and_one_job(self):
        # Midnight in Novosibirsk is on the previous calendar date in UTC.
        earlier = [dict(id=i, record=r, time=f"2026-12-22T17:00:0{r - 5}Z", instance=OTHER)
                   for i, r in ((110, 5), (100, 7), (102, 8))]
        process = dict(self.process, record=6, time="2026-12-22T17:00:01Z", pid=813, activity=OTHER)
        for events, processes in ((earlier, [process]), (earlier, []), ([], [process])):
            with self.subTest(events=len(events), processes=len(processes)), patch.dict(
                    self.task, events=self.task["events"] + events,
                    processes=self.task["processes"] + processes):
                self.check("MULTIPLE_STARTS")
        # A previous day's invocation in a larger export is independent.
        for record in (*earlier, process):
            record["time"] = "2026-12-22T16:59:59.9999999Z"
        self.task["events"].extend(earlier)
        self.task["processes"].append(process)
        self.check("MATCH")

    def test_in_window_manual_submission_and_console_replay_are_not_timer_work(self):
        # Identical ID, spec, digest and timestamps. Only a fresh console INSERT
        # can supply the receipt for the process created by Windows.
        original = self.receipt
        self.receipt = None
        self.check("ORIGIN_UNCONFIRMED")
        for change in (dict(pid=813), dict(pid=True), dict(pid=812.0), dict(id="other"),
                       dict(dataset="b" * 64), dict(created=self.task["start"]),
                       dict(started="2026-12-22T18:59:57Z"), dict(started=self.job["updated"]),
                       dict(started="bad"), dict(created=None)):
            self.receipt = dict(original, **change)
            self.check("ORIGIN_UNCONFIRMED")
        self.receipt = original
        self.assertEqual(self.check("MATCH")["launcherPid"], 812)

    def test_launcher_must_belong_to_only_this_instance(self):
        for change in (dict(pid=813), dict(pid=812.0), dict(launcher=False),
                       dict(activity=OTHER), dict(record=9), dict(record=13),
                       dict(time="2026-12-22T19:00:04Z")):
            self.task["processes"] = [dict(self.process, **change)]
            self.check("ORIGIN_UNCONFIRMED")
        for entries in ([], [self.process, self.process]):
            self.task["processes"] = entries
            self.check("ORIGIN_UNCONFIRMED")
        self.task["processes"] = [self.process]
        self.task["events"].append(dict(id=110, record=11, instance=OTHER, time=self.task["start"]))
        self.check("ORIGIN_UNCONFIRMED")

    def test_completion_cannot_precede_trigger_or_launch(self):
        events = self.task["events"]
        events[0]["time"] = "2026-12-22T19:00:02Z"
        events[1]["time"] = "2026-12-22T19:00:03Z"
        events[2]["time"] = "2026-12-22T19:00:01.5Z"
        self.job.update(created=self.task["start"], updated=events[2]["time"])
        self.check("TIMER_UNCONFIRMED")
        events[2]["time"] = "2026-12-22T19:01:00Z"
        events[0]["time"] = "2026-12-22T19:00:02.5Z"
        events[1]["time"] = "2026-12-22T19:00:02Z"
        self.check("TIMER_UNCONFIRMED")

    def test_duplicate_or_ambiguous_events(self):
        events = self.task["events"]
        for event in list(events):
            events.append(dict(event))
            self.check("TIMER_UNCONFIRMED")
            events.pop()
        events.reverse()  # Get-WinEvent normally returns newest first.
        self.check("MATCH")
        events[0]["record"] = 9
        self.check("TIMER_UNCONFIRMED")

    def test_attempts_required_for_completed_jobs(self):
        for n in (0, -1, 4, None, False, True, 1.0, "1"):
            self.job["attempts"] = n
            self.check("INVALID_DATA")
        self.job["attempts"] = 3
        self.check("RETRY_WINDOW")
        self.job["updated"] = "2026-12-22T19:01:05Z"
        self.task["events"][-1]["time"] = "2026-12-22T19:01:10Z"
        self.check("MATCH")

    def test_completion_must_agree_with_progress_and_error_when_reported(self):
        self.check("MATCH")  # Legacy evidence omitted both fields.
        self.job.update(progress=100, error=None)
        self.check("MATCH")
        for field, bad in (("progress", 1), ("progress", None), ("progress", 100.0),
                           ("progress", "100"), ("error", "INTERRUPTED"), ("error", ""),
                           ("error", False), ("error", "private")):
            with self.subTest(field=field, bad=bad), patch.dict(self.job, {field: bad}):
                self.check("JOB_INCOMPLETE")

    def test_renewed_lease_requires_a_full_expiry_per_retry(self):
        self.task["events"][-1]["time"] = "2026-12-22T19:02:00Z"
        # PostgreSQL uses microseconds and the recovery predicate is strict.
        for attempts, clock, status in (
            (1, "19:00:02", "MATCH"),
            (2, "19:00:31.999999", "RETRY_WINDOW"),
            (2, "19:00:32", "RETRY_WINDOW"),
            (2, "19:00:32.000001", "MATCH"),
            (3, "19:01:02", "RETRY_WINDOW"),
            (3, "19:01:02.000001", "RETRY_WINDOW"),
            (3, "19:01:02.000002", "MATCH"),
        ):
            with self.subTest(attempts=attempts, clock=clock):
                self.job.update(attempts=attempts, updated=f"2026-12-22T{clock}Z")
                self.check(status)

    def test_matching_invalid_snapshot_still_rejected(self):
        for value in (None, "", "z" * 64, "f" * 63, "a" * 65, "A" * 64, True, 10):
            self.job["dataset"] = value
            self.publish()
            self.check("INVALID_DATA")

    def test_previous_day_delay_has_no_confirmed_planned_time(self):
        self.task["start"] = "2026-12-23T00:30:01+07:00"
        for event in self.task["events"]:
            event["time"] = ("2026-12-23T00:31:00+07:00" if event["id"] == 102
                             else self.task["start"])
        self.job.update(created=self.task["start"], updated="2026-12-23T00:30:40+07:00")
        result = self.check("DELAYED_OR_UNKNOWN")
        self.assertIsNone(result["planned"])
        self.assertEqual(result["trigger"], "timer")

    def test_actual_launch_cannot_follow_job_creation(self):
        self.task["events"][1]["time"] = "2026-12-22T19:00:02.5Z"
        self.check("JOB_OUTSIDE_RUN")

    def test_stale_job_or_late_completion(self):
        self.job["created"] = "2026-12-22T18:59:59Z"
        self.check("JOB_OUTSIDE_RUN")
        self.job.update(created=self.task["start"], updated="2026-12-22T19:01:01Z")
        self.check("JOB_OUTSIDE_RUN")

    def test_successful_exit_and_reused_digest_are_not_new_work(self):
        self.job.update(created="2026-12-22T18:50:00Z", updated="2026-12-22T18:55:00Z")
        result = self.check("JOB_OUTSIDE_RUN")
        self.assertEqual(result["digest"], self.job["digest"])
        self.assertLess(result["jobUpdated"], result["launched"])
        self.job.update(state="cancelled")
        self.check("JOB_INCOMPLETE")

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
