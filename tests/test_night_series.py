"""Synthetic Windows events and reports, including the 2020 leap day."""

import contextlib
from copy import deepcopy
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import test_night_audit as fixtures
import night_audit as night
import night_series as series
from vision import DataError, encode, sha


def scheduled_job(index):
    fixture = fixtures.AuditTests()
    fixture.setUp()
    day = (date(2020, 2, 28) + timedelta(days=index)).isoformat()
    key = night.daily_id(day)
    instance = str(uuid.UUID(int=index + 1))

    def at(clock):
        return f"{day}T{clock}+07:00"

    start = at("02:00:01")
    fixture.task.update(start=start)
    for event in fixture.task["events"]:
        event.update(instance=instance, time=at("02:01:00") if event["id"] == 102 else start)
    fixture.process.update(activity=instance, time=start)
    fixture.job.update(id=key, created=at("02:00:02"), updated=at("02:00:55"),
                       attempts=2 if index == 2 else 1)
    fixture.job["spec"]["day"] = day
    fixture.receipt.update(id=key, created=fixture.job["created"], started=start)
    fixture.path = "jobs/" + key
    fixture.files.clear()
    return fixture


def example(root, index, *, history=None, change=None):
    fixture = scheduled_job(index)
    day = fixture.job["spec"]["day"]

    def rule(n):
        return f"BTC-sma-and-momentum-{n + 5}"

    for i, row in enumerate(fixture.rows):
        row["id"] = rule(index * 6 + i)
        row["period"] = index * 6 + i + 5
        row["proposal"].update(id=row["id"], day=day)
        body = encode(dict(id=row["id"], prices=["private"]))
        row["hash"] = sha(body)
        fixture.files[fixture.path + "/variants/" + row["id"]] = body
    fixture.publish()
    summary = night.parse(fixture.files[fixture.path])
    summary["research"]["previous"] = ([rule(n) for n in range(index * 6)]
                                       if history is None else history)
    release = dict(profile=series.PROFILE, created_utc=day + "T00:00:00Z",
                   series={symbol: dict(pages=[{}]) for symbol in series.SYMBOLS})
    if change is not None:
        change(release, summary)
    manifest = encode(release)
    version = sha(manifest)
    folder = root / "versions" / version
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_bytes(manifest)
    summary["dataset"] = fixture.job["dataset"] = fixture.receipt["dataset"] = version
    fixture.files[fixture.path] = encode(summary)
    fixture.job["digest"] = sha(fixture.files[fixture.path])
    fixture.files["state"] = encode(dict(fixture.state, note="private"))
    folder = root / "search" / fixture.job["digest"]
    folder.mkdir(parents=True)
    for name, body in fixture.files.items():
        if name != "state":
            base = "summary" if name == fixture.path else name.split("/")[-1]
            (folder / (base + ".json")).write_bytes(body)
    return fixture


def save(root, fixture, scope="demo"):
    return series.capture(root, scope, fixture.task, fixture.files.__getitem__,
                          lambda _: fixture.receipt)


class NightSeriesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.examples = [example(self.root, i) for i in range(3)]
        self.items = []
        for fixture, case in zip(self.examples, ("normal", "offline", "restart")):
            saved = save(self.root, fixture)
            item = {key: saved[key] for key in ("day", "instance", "evidence")}
            item["case"] = case
            self.items.append(item)
        self.items[1].update({"from": "2020-02-28T18:59:00Z", "until": "2020-02-28T19:02:00Z"})
        self.items[2].update({"from": "2020-03-01T02:00:10+07:00", "until": "2020-03-01T02:00:40+07:00"})
        self.book = dict(schema=1, scope="demo", nights=self.items)
        self.journal = self.root / "notes.json"

    def path(self, i):
        return series.directory(self.root, self.items[i]["evidence"]) / "night.json"

    def review(self):
        raw = encode(self.book)
        self.journal.write_bytes(raw)
        return series.review(self.root, self.journal, sha(raw))

    def observe(self):
        self.book["scope"] = "observation"
        for item, fixture in zip(self.items, self.examples):
            saved = save(self.root, fixture, "observation")
            self.assertEqual(saved["sourceCheck"], "MANIFEST_CHECKED")
            item["evidence"] = saved["evidence"]

    def test_calendar_replay_offline_idempotent_and_no_prices(self):
        saved = save(self.root, self.examples[0])
        self.assertEqual(saved["evidence"], self.items[0]["evidence"])
        self.assertNotIn(b"private", self.path(0).read_bytes())
        with patch.object(night, "task_info", side_effect=AssertionError), \
                patch.object(night, "HTTPConnection", side_effect=AssertionError):
            result = self.review()
            self.assertEqual(result["status"], "DEMO_CONSISTENT")
            self.assertEqual(result["sourceCheck"], "DEMO_SCOPE")
            self.assertIs(result["accepted"], False)
            self.assertEqual([r["attempts"] for r in result["nights"]], [1, 1, 2])
            self.assertNotIn("private", json.dumps(result))
            out = io.StringIO()
            args = ["review", "--root", str(self.root), "--journal", str(self.journal),
                    "--sha256", result["journal"]]
            with contextlib.redirect_stdout(out):
                self.assertEqual(series.main(args), 0)
            self.assertEqual(json.loads(out.getvalue()), result)
            self.journal.write_bytes(b"{}")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(series.main(args), 1)

    def test_cannot_promote_demo_or_automatically_approve_observations(self):
        self.book["scope"] = "observation"
        with self.assertRaisesRegex(night.AuditError, "SCOPE_MISMATCH"):
            self.review()
        self.observe()
        result = self.review()
        self.assertEqual((result["status"], result["accepted"]), ("REVIEW_REQUIRED", False))
        self.assertEqual(result["sourceCheck"], "MANIFEST_CHECKED")

    def test_observation_needs_pinned_manifest_but_reports_only_replay_stays_unconfirmed(self):
        self.observe()
        fixture = self.examples[1]
        path = self.root / "versions" / fixture.job["dataset"] / "manifest.json"
        path.unlink()
        (self.root / "latest").write_text(self.examples[0].job["dataset"], encoding="ascii")
        with self.assertRaisesRegex(night.AuditError, "MANIFEST_MISSING"):
            save(self.root, fixture, "observation")
        result = self.review()
        self.assertEqual((result["status"], result["accepted"]), ("REVIEW_REQUIRED", False))
        self.assertEqual(result["sourceCheck"], "UNCONFIRMED")
        self.assertEqual([item["sourceCheck"] for item in result["nights"]],
                         ["MANIFEST_CHECKED", "UNCONFIRMED", "MANIFEST_CHECKED"])
        path.write_bytes(b"{}")
        for action in (self.review, lambda: save(self.root, fixture, "observation")):
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                action()

    def test_manifest_and_report_labels_block_relabelled_observations_without_marker(self):
        self.observe()
        for label, change in (
                ("manifest", lambda m, s: m.update(demo=True)),
                ("archive", lambda m, s: m["series"]["ETH/USDT"]["pages"][0].update(demo=True)),
                ("usage", lambda m, s: m.update(usage="StrategyLab synthetic data (DEMO)")),
                ("availability", lambda m, s: m.update(
                    available_utc="Artificial daily candles for offline exercises only")),
                ("report", lambda m, s: s.update(source="DEMO · synthetic")),
                ("proposal", lambda m, s: s["rows"][-1]["proposal"].update(source="DEMO · indicators.py")),
                ("report suffix", lambda m, s: s.update(source="history (demo)")),
                ("proposal suffix", lambda m, s: s["rows"][-1]["proposal"].update(
                    source="indicators.py (DEMO)"))):
            with self.subTest(label=label):
                fixture = example(self.root, 1, change=change)
                if label.startswith(("report", "proposal")):
                    (self.root / "versions" / fixture.job["dataset"] / "manifest.json").unlink()
                before = set((self.root / "reports/night-evidence").iterdir())
                with self.assertRaisesRegex(night.AuditError, "SCOPE_MISMATCH"):
                    save(self.root, fixture, "observation")
                self.assertEqual(set((self.root / "reports/night-evidence").iterdir()), before)
                # Simulate an old record obtained before the stricter checks.
                saved = save(self.root, fixture)
                source = series.directory(self.root, saved["evidence"]) / "night.json"
                raw = encode(dict(night.parse(source.read_bytes()), scope="observation"))
                with patch.dict(self.items[1], evidence=sha(raw)):
                    self.path(1).parent.mkdir()
                    self.path(1).write_bytes(raw)
                    with self.assertRaisesRegex(night.AuditError, "SCOPE_MISMATCH"):
                        self.review()

    def test_wrong_profile_or_ambiguous_demo_flag_cannot_certify_observation(self):
        for change in (dict(profile="validation"), dict(demo=0), dict(series={})):
            fixture = example(self.root, 1, change=lambda release, _: release.update(change))
            with self.subTest(change=change), self.assertRaisesRegex(night.AuditError, "INVALID_MANIFEST"):
                save(self.root, fixture, "observation")

    def test_missing_duplicate_reordered_and_relabelled(self):
        a, b, c = self.items
        for items, code in (([a, b], "NIGHT_COUNT"), ([a, b, c, c], "NIGHT_COUNT"),
                            ([a, c, b], "DAY_SEQUENCE"), ([a, a, c], "CASE_COUNT"),
                            ([a, dict(b, day=c["day"]), c], "DAY_SEQUENCE"),
                            ([a, dict(b, instance=a["instance"]), c], "INSTANCE_MISMATCH"),
                            ([a, dict(b, evidence=a["evidence"]), c], "INSTANCE_MISMATCH")):
            self.book["nights"] = items
            with self.subTest(code=code), self.assertRaisesRegex(night.AuditError, code):
                self.review()

    def test_reused_instance_on_distinct_days(self):
        second = self.examples[1]
        instance = self.items[0]["instance"]
        for event in second.task["events"]:
            event["instance"] = instance
        second.process["activity"] = instance
        self.items[1].update(instance=instance, evidence=save(self.root, second)["evidence"])
        with self.assertRaisesRegex(night.AuditError, "REUSED_INSTANCE"):
            self.review()

    def test_marked_synthetic_root_cannot_be_used_as_an_observation(self):
        self.observe()
        (self.root / "SYNTHETIC-DEMO.txt").write_text("demo", encoding="ascii")
        with self.subTest(action="review"), self.assertRaisesRegex(night.AuditError, "SCOPE_MISMATCH"):
            self.review()
        with self.subTest(action="capture"), self.assertRaisesRegex(night.AuditError, "SCOPE_MISMATCH"):
            series.capture(self.root, "observation", self.examples[0].task, lambda _: self.fail("read"))
        self.assertEqual(save(self.root, self.examples[0])["scope"], "demo")

    def test_unknown_idea_cannot_seed_first_night_history(self):
        fixture = example(self.root, 0, history=["BTC-sma-and-momentum-999"])
        with self.assertRaisesRegex(night.AuditError, "INVALID_HISTORY"):
            save(self.root, fixture)

    def test_published_ideas_must_carry_forward_without_reselection(self):
        for history, error in (([], "HISTORY_GAP"), (["BTC-sma-and-momentum-11"], "REPEATED_IDEA")):
            fixture = example(self.root, 1, history=history)
            with self.subTest(error=error), self.assertRaisesRegex(night.AuditError, error):
                self.items[1]["evidence"] = save(self.root, fixture)["evidence"]
                self.review()

    def test_renewed_lease_blocks_short_job_before_capture_and_during_replay(self):
        sample = self.examples[2]
        sample.job["updated"] = "2020-02-29T19:00:32Z"
        sample.files["state"] = encode(sample.state)
        evidence = self.path(2)
        original = night.parse(evidence.read_bytes())
        original["job"]["updated"] = sample.job["updated"]
        raw = encode(original)
        self.items[2].update(evidence=sha(raw), until="2020-03-01T02:00:20+07:00")
        replay = self.path(2)
        with self.assertRaisesRegex(night.AuditError, "RETRY_WINDOW"):
            save(self.root, sample)
        self.assertFalse(replay.exists())
        # Reissue the offline record with its new checksum and a valid incident window.
        replay.parent.mkdir()
        replay.write_bytes(raw)
        with self.assertRaisesRegex(night.AuditError, "RETRY_WINDOW"):
            self.review()

    def test_completion_evidence_is_retained_and_rechecked_alongside_legacy_nights(self):
        fixture = self.examples[0]
        fixture.job.update(progress=100, error=None)
        fixture.files["state"] = encode(fixture.state)
        self.items[0]["evidence"] = save(self.root, fixture)["evidence"]
        record = night.parse(self.path(0).read_bytes())
        self.assertEqual(record["job"]["progress"], 100)
        self.assertIsNone(record["job"]["error"])
        self.assertEqual(self.review()["status"], "DEMO_CONSISTENT")
        for change in (dict(progress=1), dict(error="INTERRUPTED")):
            with self.subTest(change=change), patch.dict(fixture.job, change), patch.dict(record["job"], change):
                fixture.files["state"] = encode(fixture.state)
                before = set(self.path(0).parent.parent.iterdir())
                with self.assertRaisesRegex(night.AuditError, "JOB_INCOMPLETE"):
                    save(self.root, fixture)
                self.assertEqual(set(self.path(0).parent.parent.iterdir()), before)
                raw = encode(record)
                with patch.dict(self.items[0], evidence=sha(raw)):
                    self.path(0).parent.mkdir()
                    self.path(0).write_bytes(raw)
                    with self.assertRaisesRegex(night.AuditError, "JOB_INCOMPLETE"):
                        self.review()

    def test_incident_edges_are_compared_at_windows_precision(self):
        offline, restart = self.items[1:]
        offline["from"] = "2020-02-28T19:00:02.0000001Z"
        with self.assertRaisesRegex(night.AuditError, "OUTAGE_WINDOW"):
            self.review()
        offline["from"] = "2020-02-28T19:00:02Z"
        # Both endpoints lie strictly inside the run, one tick apart.
        restart["from"] = "2020-02-29T19:00:02.0000001Z"
        restart["until"] = "2020-03-01T02:00:02.0000002+07:00"
        self.assertEqual(self.review()["status"], "DEMO_CONSISTENT")
        restart["until"] = restart["from"]
        with self.assertRaisesRegex(night.AuditError, "RESTART_WINDOW"):
            self.review()

    def test_normal_night_must_not_overlap_the_offline_incident(self):
        normal, offline, _ = self.items
        # Full coverage or even one tick shared with the normal job.
        for start in ("2020-02-27T18:00:00Z", "2020-02-27T19:00:54.9999999Z"):
            with self.subTest(start=start), patch.dict(offline, {"from": start}), \
                    self.assertRaisesRegex(night.AuditError, "OUTAGE_CONFLICT"):
                self.review()
        with patch.dict(offline, {"from": "2020-02-27T19:00:55Z"}):
            self.assertEqual(self.review()["status"], "DEMO_CONSISTENT")
        # Swap the two cases to cover an outage extending into the next night.
        normal.update({"case": "offline", "from": "2020-02-27T19:00:00Z",
                       "until": "2020-02-28T19:00:02.0000001Z"})
        offline["case"] = "normal"
        del offline["from"], offline["until"]
        with self.assertRaisesRegex(night.AuditError, "OUTAGE_CONFLICT"):
            self.review()

    def test_archived_registration_and_earlier_starts_are_rechecked(self):
        fixture = self.examples[1]
        fixture.task.update(startBoundary="2020-02-29T02:00:00+07:00",
                            historyFrom="2020-02-28T17:00:00Z")
        result = save(self.root, fixture)
        self.assertEqual(result["scheduleCheck"], "BOUNDARY_AND_STARTS")
        self.items[1]["evidence"] = result["evidence"]
        rows = self.review()["nights"]
        self.assertEqual([r["scheduleCheck"] for r in rows],
                         ["LEGACY_WINDOW", "BOUNDARY_AND_STARTS", "LEGACY_WINDOW"])
        original = night.parse(self.path(1).read_bytes())
        earlier = dict(id=100, record=5, time="2020-02-28T18:01:00Z", instance=str(uuid.UUID(int=81)))
        for change, error in ((dict(startBoundary="2020-03-01T02:00:00+07:00"), "SCHEDULE_WINDOW"),
                              (dict(events=[earlier, *fixture.task["events"]]), "MULTIPLE_STARTS")):
            with self.subTest(error=error), patch.dict(fixture.task, change):
                with self.assertRaisesRegex(night.AuditError, error):
                    save(self.root, fixture)
                raw = encode(dict(original, task=fixture.task))
                with patch.dict(self.items[1], evidence=sha(raw)):
                    self.path(1).parent.mkdir()
                    self.path(1).write_bytes(raw)
                    with self.assertRaisesRegex(night.AuditError, error):
                        self.review()

    def test_capture_and_replay_reject_inconsistent_scheduler_history(self):
        fixture = self.examples[2]
        fixture.task.update(startBoundary="2020-03-01T02:00:00+07:00",
                            historyFrom="2020-02-29T17:00:00Z")
        self.items[2]["evidence"] = save(self.root, fixture)["evidence"]
        self.assertEqual(self.review()["status"], "DEMO_CONSISTENT")
        original = night.parse(self.path(2).read_bytes())
        instance = self.items[2]["instance"]
        events = fixture.task["events"]
        manual = dict(id=110, record=9, instance="{" + instance + "}", time=fixture.task["start"])
        early = dict(fixture.process, record=8, time="2020-02-29T16:59:59.9999999Z")
        # An unrelated instance outside the matched interval must still have
        # distinct RecordIds in the same Windows log.
        duplicate = [dict(id=i, record=7, instance=str(uuid.UUID(int=81)), time=fixture.task["start"])
                     for i in (107, 102)]
        for task, receipt, error in (
                (dict(events=[manual, *events]), {}, "TIMER_UNCONFIRMED"),
                (dict(events=[*duplicate, *events]), {}, "ORIGIN_UNCONFIRMED"),
                (dict(processes=[fixture.process, early]), {}, "SCHEDULE_WINDOW"),
                (dict(processes=[dict(fixture.process, pid=2**31)]), dict(pid=2**31), "ORIGIN_UNCONFIRMED")):
            with self.subTest(error=error), patch.dict(fixture.task, task), patch.dict(fixture.receipt, receipt):
                folder = self.path(2).parent.parent
                before = set(folder.iterdir())
                with self.assertRaisesRegex(night.AuditError, error):
                    save(self.root, fixture)
                self.assertEqual(set(folder.iterdir()), before)
                # Recompute both hashes so replay must check the records themselves.
                raw = encode(dict(original, task=fixture.task, origin=fixture.receipt))
                with patch.dict(self.items[2], evidence=sha(raw)):
                    self.path(2).parent.mkdir()
                    self.path(2).write_bytes(raw)
                    with self.assertRaisesRegex(night.AuditError, error):
                        self.review()
        self.assertEqual(self.review()["status"], "DEMO_CONSISTENT")

    def test_incident_windows_and_unexplained_retries(self):
        for i, change, error in ((1, {"from": "2020-02-28T19:00:03Z"}, "OUTAGE_WINDOW"),
                                 (1, {"until": "2020-02-28T19:00:54Z"}, "OUTAGE_WINDOW"),
                                 (2, {"until": "2020-02-29T19:01:00Z"}, "RESTART_WINDOW"),
                                 (2, {"from": "2020-02-29T19:00:41Z"}, "RESTART_WINDOW"),
                                 (2, {"from": "2020-03-01T02:00:11"}, "TIME_ZONE")):
            with self.subTest(error=error), patch.dict(self.items[i], change), \
                    self.assertRaisesRegex(night.AuditError, error):
                self.review()
        for i, attempts, code in ((0, 2, "UNEXPLAINED_RETRY"), (1, 3, "UNEXPLAINED_RETRY"),
                                  (2, 1, "RESTART_ATTEMPTS"), (2, 3, "RESTART_ATTEMPTS")):
            fixture = self.examples[i]
            # Keep even a third attempt physically possible so the case
            # classification is what rejects it, not the expiry check.
            day = fixture.job["spec"]["day"]
            with patch.dict(fixture.task["events"][-1], time=f"{day}T02:01:10+07:00"), \
                    patch.dict(fixture.job, attempts=attempts, updated=f"{day}T02:01:05+07:00"):
                fixture.files["state"] = encode(fixture.state)
                item = save(self.root, fixture)
            with patch.dict(self.items[i], evidence=item["evidence"]), \
                    self.assertRaisesRegex(night.AuditError, code):
                self.review()

    def test_mutated_evidence_changed_process_and_corrupt_local_variant(self):
        page = self.path(0)
        raw = page.read_bytes()
        page.write_bytes(raw + b" ")
        with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
            self.review()
        page.write_bytes(raw)
        record = night.parse(raw)
        record["origin"]["pid"] += 1
        changed = encode(record)
        with patch.dict(self.items[0], evidence=sha(changed)):
            self.path(0).parent.mkdir()
            self.path(0).write_bytes(changed)
            with self.assertRaisesRegex(night.AuditError, "ORIGIN_UNCONFIRMED"):
                self.review()
        file = next((self.root / "search").glob("*/BTC-*.json"))
        file.write_bytes(b"{}")
        with self.assertRaisesRegex(night.AuditError, "DIGEST_MISMATCH"):
            self.review()
        file.unlink()
        with self.assertRaisesRegex(night.AuditError, "FILE_MISSING"):
            self.review()

    def test_capture_does_not_publish_failed_or_inconsistent_checks(self):
        fresh = self.root / "other"
        with self.assertRaisesRegex(night.AuditError, "TASK_MISSING"):
            series.capture(fresh, "demo", {"error": "TASK_MISSING"}, lambda _: self.fail())
        fixture = self.examples[0]
        with self.assertRaisesRegex(night.AuditError, "FILE_MISSING"):
            save(fresh, fixture)
        fixture.state["jobs"].append(deepcopy(fixture.job))
        fixture.files["state"] = encode(fixture.state)
        with self.assertRaisesRegex(night.AuditError, "JOB_COUNT"):
            save(fresh, fixture)
        self.assertFalse(fresh.exists())
