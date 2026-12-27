"""Cross-check a synthetic pilot against a drained registry, without a live database."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_history import dataset, response, vision
import morning
import observation
import pilot_review
from search import search
from vision import DAY, encode, sha

FIRST = datetime(2026, 11, 1, 3, tzinfo=UTC)
NOW = FIRST + 30 * DAY


class PilotRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name).resolve()
        cls.pilot = cls.root / "controls"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.root)
        with patch.object(observation, "clock", return_value=FIRST - DAY):
            observation.start(cls.pilot, "synthetic")
        with patch.object(observation, "clock", return_value=FIRST):
            observation.observe(cls.pilot)
            cls.head = observation.report(cls.pilot)["head"]
        day = FIRST.date()
        spec = dict(morning.NIGHT, day=str(day))
        digest = search(cls.root, spec, cls.version)
        summary = json.loads((cls.root / "search" / digest / "summary.json").read_bytes())
        cls.result = dict(digest=digest, fingerprint=summary["fingerprint"], variants=6,
                          created_at="2026-10-31T20:00:00Z")
        cls.final = dict(id=morning.night_id(day), spec=spec, state="completed", progress=100,
                         dataset=cls.version, attempts=2, error=None, lease=None,
                         created_at="2026-11-01T02:00:00+07:00", updated_at="2026-10-31T20:00:00Z",
                         fingerprint=cls.result["fingerprint"])

    def setUp(self):
        self.entries = []
        self.jobs = [self.final.copy()]
        self.results = [self.result.copy()]
        self.path = self.root / "current.registry.local.json"
        self.index = self.root / "calendar.json"

    def add(self, i=0, delay=0, **changes):
        day = FIRST.date() + i * DAY
        job = dict(id=morning.night_id(day), spec=dict(morning.NIGHT, day=str(day)),
                   state="completed", dataset=self.version, progress=100, attempts=2, error=None,
                   created=(FIRST + i * DAY - timedelta(hours=8)).isoformat(),
                   updated=(FIRST + i * DAY - timedelta(hours=7)).isoformat(),
                   variants=6, digest=self.result["digest"])
        job.update(changes)
        raw = morning.compact(dict(test=True, jobs=[] if job["state"] == "absent" else [job]))
        path = self.root / (sha(raw) + ".json")
        path.write_bytes(raw)
        note = morning.generate(self.root, path, sha(raw), day, False)
        with patch.object(morning, "utc_clock", return_value=FIRST + i * DAY + timedelta(seconds=delay)):
            stamp = morning.observe_receipt(self.root, note["receipt"])
        self.entries.append(dict(day=str(day), state=path.name, stateSha256=sha(raw),
                                 observation=stamp["sha256"]))

    def export(self):
        return encode(dict(schema=1, jobs=self.jobs, results=self.results))

    def review(self, failure=None, flags=None, *, snapshots=None, control_time=NOW, scope="demo",
               reports=None):
        data = self.export()
        self.path.write_bytes(data)
        book = dict(schema="morning-calendar-v1", firstDay=str(FIRST.date()),
                    scope=scope, observations=self.entries)
        if snapshots is not None:
            book.update(schema="morning-calendar-v2", snapshots=snapshots)
        index = morning.compact(book)
        self.index.write_bytes(index)
        args = ["--pilot", str(self.pilot), "--head", self.head, "--root", str(reports or self.root),
                "--index", str(self.index), "--sha256", sha(index)]
        if flags is None:
            flags = ["--registry", str(self.path), "--registry-sha256", sha(data)]
        stdout, stderr = StringIO(), StringIO()
        with patch.object(morning, "utc_clock", return_value=NOW), \
                patch.object(observation, "clock", return_value=control_time), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = pilot_review.main(args + flags)
        if failure is not None:
            self.assertEqual((code, stdout.getvalue(), stderr.getvalue().strip()), (2, "", failure))
            return
        self.assertEqual((code, stderr.getvalue()), (1, ""))
        return json.loads(stdout.getvalue())

    def test_separate_copies_use_only_their_own_files_and_match_the_combined_review(self):
        self.add()
        flags = self.event_flags([])
        same_root = self.review(flags=flags)
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "reports"
            for name in ("morning", "morning-observations", "search"):
                shutil.copytree(self.root / name, reports / name)
            self.review("PILOT_INPUT", flags, reports=reports)
            split = [*flags, "--registry-root", str(self.root)]
            self.assertEqual(self.review(flags=split, reports=reports), same_root)
            self.assertFalse((reports / "snapshots").exists())
            self.assertFalse((reports / "versions").exists())
            # Neither reader can borrow an intact result from its neighbour.
            summary = Path("search") / self.result["digest"] / "summary.json"
            (reports / summary).unlink()
            self.review("PILOT_INPUT", split, reports=reports)
            (reports / summary).write_bytes((self.root / summary).read_bytes())
            partial = Path(tmp) / "registry"
            for name in ("versions", "snapshots", "search"):
                shutil.copytree(self.root / name, partial / name)
            (partial / summary).unlink()
            self.review("PILOT_INPUT", [*flags, "--registry-root", str(partial)], reports=reports)

    def test_registry_folder_requires_pinned_export_and_cannot_relabel_demo(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            registry = ["--registry", str(self.path), "--registry-sha256", sha(self.export())]
            extra = ["--registry-root", tmp]
            self.review("PILOT_REGISTRY_ARGUMENTS", extra)
            self.review("PILOT_REGISTRY_ARGUMENTS", [*registry[:2], *extra])
            self.review("PILOT_REGISTRY_ROOT", [*registry, "--registry-root", str(storage / "gone")])
            self.review("PILOT_REGISTRY_ROOT", [*registry, "--registry-root", str(self.path)])
            self.review("DIGEST_MISMATCH", [*registry[:-1], "0" * 64, *extra])
            (storage / "SYNTHETIC-DEMO.txt").write_bytes(b"demo")
            self.review("PILOT_REGISTRY_SCOPE", [*registry, *extra], scope="observation")

    def test_exact_terminal_repeat_restart_and_missing_dates(self):
        self.add(delay=1)
        self.add()
        self.add(delay=2, state="running", attempts=1, progress=90, digest=None, variants=0,
                 updated="2026-10-31T19:58:00Z")
        self.add(1, state="absent")
        plain = self.review(flags=[])
        self.assertNotIn("registry", plain)
        self.assertNotIn("registryLink", plain["calendar"][0])
        result = self.review()
        self.assertFalse(result["accepted"])
        self.assertEqual(result["timelyTogether"], 1)
        self.assertEqual(result["registry"], dict(sha256=sha(self.export()), jobs=1, inWindow=1,
                                                 terminalMatches=1))
        first, second = result["calendar"][:2]
        self.assertEqual((first["registryLink"], first["registryAttempts"], first["registryState"]),
                         ("TERMINAL_MATCH", 2, "completed"))
        self.assertEqual(second["registryLink"], "NO_REGISTRY_JOB")
        self.assertNotIn(self.final["id"], json.dumps(result))
        self.assertFalse((self.root / "attempts").exists())

    def test_unobserved_result_cannot_upgrade_a_gap(self):
        for state, link in (("absent", "NO_JOB_OBSERVED"), ("queued", "INTERMEDIATE_ONLY")):
            self.entries.clear()
            # At enqueue both timestamps come from the same INSERT.
            self.add(state=state, progress=0, attempts=0, digest=None, variants=0,
                     updated=self.final["created_at"])
            result = self.review()
            self.assertEqual(result["calendar"][0]["registryLink"], link)
            self.assertEqual((result["registry"]["terminalMatches"], result["timelyTogether"]), (0, 0))

    def test_retry_window_rejects_a_changed_timestamp_before_the_first_claim(self):
        # The old queued example had the *completion* time on a job with no claims.
        self.add(state="queued", progress=0, attempts=0, digest=None, variants=0)
        self.review("CALENDAR_CONFLICT")

    def test_completed_error_on_selected_day_is_dated_even_without_observations(self):
        for observed in (False, True):
            if observed:
                self.add()
            with self.subTest(observed=observed):
                with patch.dict(self.jobs[0], error="INTERRUPTED"):
                    self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")
                # A completed row with error=null is valid but cannot replace a missing observation.
                self.assertEqual(self.review()["registry"]["terminalMatches"], int(observed))

    def test_completed_error_in_previous_copy_is_not_a_current_day_mismatch(self):
        self.add()
        earlier = self.root / "previous-error.registry.local.json"
        with patch.dict(self.jobs[0], error="INTERRUPTED"):
            earlier.write_bytes(self.export())
        self.review("REGISTRY_ERROR", ["--registry", str(self.path), "--registry-sha256", sha(self.export()),
                                       "--previous-registry", str(earlier),
                                       "--previous-sha256", sha(earlier.read_bytes())])

    def test_result_time_is_bound_to_the_night_even_without_observations(self):
        for observed in (False, True):
            if observed:
                self.add()
            for stamp in ("2026-10-31T18:59:59.999999Z", "2026-10-31T19:00:30Z",
                          "2026-10-31T20:00:00.000001Z", "2026-10-31T19:59:59.9999991Z"):
                with self.subTest(observed=observed, stamp=stamp), patch.dict(self.results[0], created_at=stamp):
                    self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")
            for stamp in ("2026-10-31T19:00:30.000001Z", "2026-10-31T19:59:59.999999Z",
                          "2026-11-01T03:00:00.0000000+07:00"):
                with self.subTest(observed=observed, stamp=stamp), patch.dict(self.results[0], created_at=stamp):
                    self.assertEqual(self.review()["timelyTogether"], int(observed))

    def test_retry_window_for_unobserved_and_partly_observed_registry_jobs(self):
        date_error = "PILOT_REGISTRY_MISMATCH 2026-11-01"
        with patch.dict(self.jobs[0], created_at="2026-10-31T19:59:30Z"):
            self.review(date_error)
        with patch.dict(self.jobs[0], created_at="2026-10-31T19:59:29.999999Z"):
            self.assertEqual(self.review()["calendar"][0]["registryLink"], "NO_JOB_OBSERVED")
        # A long total duration cannot explain reissuing a still live lease.
        self.add(state="running", progress=5, attempts=1, digest=None, variants=0,
                 updated="2026-11-01T02:59:29.999999+07:00")
        self.assertEqual(self.review()["calendar"][0]["registryLink"], "INTERMEDIATE_ONLY")
        self.add(delay=1, state="running", progress=90, attempts=1, digest=None, variants=0,
                 updated="2026-10-31T19:59:30Z")
        self.review(date_error)

    def test_publication_requires_an_expiry_per_reissue_after_each_observed_pulse(self):
        # An older snapshot can be read after the terminal receipt. Neither
        # observation order nor a later finish relaxes the publication bound.
        cases = (
            (2, "02:59:00", "19:59:30", "19:59:30.000001"),
            (3, "02:58:40", "19:59:40.000001", "19:59:40.000002"),
        )
        for attempts, pulse, premature, first in cases:
            with self.subTest(attempts=attempts), patch.dict(self.jobs[0], attempts=attempts):
                self.entries.clear()
                self.add(delay=-1, attempts=attempts)
                self.add(state="running", attempts=1, progress=90, digest=None, variants=0,
                         updated=f"2026-11-01T{pulse}+07:00")
                self.add(delay=1, state="running", attempts=1, progress=20, digest=None, variants=0,
                         updated="2026-10-31T19:02:00Z")
                with patch.dict(self.results[0], created_at=f"2026-10-31T{premature}Z"):
                    self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")
                with patch.dict(self.results[0], created_at=f"2026-10-31T{first}Z"):
                    result = self.review()
                    self.assertEqual(result["timelyTogether"], 1)
                    self.assertEqual(result["calendar"][0]["registryLink"], "TERMINAL_MATCH")

    def test_publication_may_coincide_with_last_pulse_but_must_not_precede_it(self):
        self.add(state="running", attempts=2, progress=90, digest=None, variants=0,
                 updated="2026-10-31T19:59:50Z")
        with patch.dict(self.results[0], created_at="2026-10-31T19:59:49.999999Z"):
            self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")
        with patch.dict(self.results[0], created_at="2026-10-31T19:59:50Z"):
            result = self.review()
            self.assertEqual(result["calendar"][0]["registryLink"], "INTERMEDIATE_ONLY")
            self.assertEqual(result["timelyTogether"], 0)

    def test_retry_window_for_interrupted_third_lease_and_cancel_before_first_claim(self):
        day = FIRST.date() + DAY
        job = dict(self.final, id=morning.night_id(day), spec=dict(morning.NIGHT, day=str(day)),
                   state="failed", progress=8, fingerprint=None, error="INTERRUPTED", attempts=3,
                   created_at="2026-11-01T19:00:00Z", updated_at="2026-11-01T20:00:00Z")
        self.jobs.append(job)
        with patch.dict(job, state="cancelled", progress=0, attempts=0, error=None):
            self.assertEqual(self.review()["calendar"][1]["registryState"], "cancelled")
        with patch.dict(job, attempts=2):
            self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
        self.add(1, state="running", progress=8, attempts=3, digest=None, variants=0,
                 updated="2026-11-01T19:59:30Z")
        self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
        with patch.dict(job, updated_at="2026-11-01T20:00:00.000001Z"):
            self.assertEqual(self.review()["calendar"][1]["registryLink"], "INTERMEDIATE_ONLY")

    def test_changed_terminal_even_when_both_separate_checks_pass(self):
        self.add()
        for change in (dict(attempts=1), dict(created_at="2026-10-31T19:00:01Z"),
                       dict(updated_at="2026-10-31T20:00:00.0000001Z"),
                       dict(updated_at="2026-10-31T19:59:59Z"), dict(updated_at="2026-10-31T20:00:00.000001Z"),
                       dict(id=str(uuid.UUID(int=42))),
                       dict(error="DISK_BUSY")):
            with self.subTest(change=change), patch.dict(self.jobs[0], change):
                self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")

    def test_reissued_report_cannot_replace_the_observed_digest(self):
        self.add()
        original = self.root / "search" / self.result["digest"]
        summary = json.loads((original / "summary.json").read_bytes())
        summary["source"] = "Reissued synthetic report"
        body = morning.compact(summary)
        target = original.parent / sha(body)
        target.mkdir()
        (target / "summary.json").write_bytes(body)
        for row in summary["rows"]:
            name = row["id"] + ".json"
            (target / name).write_bytes((original / name).read_bytes())
        self.results[0]["digest"] = target.name
        # Both sets of files are internally consistent. Only matching the
        # original receipt to the registry exposes the substitution.
        self.assertEqual(self.review(flags=[])["timelyTogether"], 1)
        self.review("PILOT_REGISTRY_MISMATCH 2026-11-01")

    def test_grid_job_cannot_claim_an_unobserved_night_id(self):
        self.jobs.append(dict(self.final, id=morning.night_id(FIRST.date() + DAY), state="cancelled",
                              spec=dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1),
                              fingerprint=None))
        self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")

    def test_failed_or_cancelled_job_can_reset_progress_only_after_reissue(self):
        day = FIRST.date() + DAY
        self.add(1, state="running", attempts=1, progress=95, variants=0, digest=None,
                 updated="2026-11-01T19:58:00Z")
        final = dict(self.final, id=morning.night_id(day), spec=dict(morning.NIGHT, day=str(day)),
                     fingerprint=None, created_at="2026-11-01T19:00:00Z")
        self.jobs.append(final)
        for state, error in (("failed", "DISK_BUSY"), ("cancelled", None)):
            with self.subTest(state=state):
                final.update(state=state, error=error, attempts=1, progress=1,
                             updated_at="2026-11-01T19:58:00.000001Z")
                self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
                final.update(progress=95)
                self.assertEqual(self.review()["calendar"][1]["registryLink"], "INTERMEDIATE_ONLY")
                final.update(attempts=2, progress=1, updated_at="2026-11-01T19:58:30Z")
                self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
                final.update(updated_at="2026-11-01T19:58:30.000001Z")
                self.assertEqual(self.review()["calendar"][1]["registryLink"], "INTERMEDIATE_ONLY")

    def test_terminal_failure_and_all_earlier_updates_must_match(self):
        day = FIRST.date() + DAY
        failed = dict(self.final, id=morning.night_id(day), spec=dict(morning.NIGHT, day=str(day)),
                      fingerprint=None, state="failed", progress=77, error="DISK_BUSY",
                      created_at="2026-11-01T19:00:00Z", updated_at="2026-11-01T20:00:00Z")
        self.add(1, state="failed", progress=77, error="DISK_BUSY", variants=0, digest=None)
        self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
        self.jobs.append(failed)
        day_result = self.review()["calendar"][1]
        self.assertEqual((day_result["registryLink"], day_result["morningTimely"]), ("TERMINAL_MATCH", False))
        for change in (dict(progress=75), dict(error="INTERRUPTED"), dict(state="cancelled")):
            with self.subTest(change=change), patch.dict(failed, change):
                self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")
        for change in (dict(attempts=3), dict(updated="2026-11-01T20:00:01Z"), dict(dataset="b" * 64)):
            with self.subTest(change=change):
                self.entries.clear()
                self.add(1, state="running", progress=4, variants=0, digest=None, **change)
                self.review("PILOT_REGISTRY_MISMATCH 2026-11-02")

    def test_hidden_duplicate_and_missing_earlier_job(self):
        self.add()
        earlier = self.root / "before.registry.local.json"
        with patch.dict(self.jobs[0], id=str(uuid.UUID(int=9))):
            earlier.write_bytes(self.export())
        self.review("TRIAL_NIGHT_ID", ["--registry", str(self.path), "--registry-sha256", sha(self.export()),
                                     "--previous-registry", str(earlier), "--previous-sha256", sha(earlier.read_bytes())])
        self.jobs.append(dict(self.final, id=str(uuid.UUID(int=8)), state="cancelled", fingerprint=None))
        self.review("TRIAL_DAY")
        self.jobs[-1]["spec"] = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        earlier.write_bytes(self.export())
        self.jobs.pop()
        self.review("TRIAL_REGISTRY_CHANGED", ["--registry", str(self.path), "--registry-sha256",
                    sha(self.export()), "--previous-registry", str(earlier),
                    "--previous-sha256", sha(earlier.read_bytes())])

    def event_flags(self, entries, earlier=None):
        path = self.root / "current.events.local.json"
        path.write_bytes(encode(entries))
        flags = ["--registry", str(self.path), "--registry-sha256", sha(self.export()),
                 "--events", str(path), "--events-sha256", sha(path.read_bytes())]
        if earlier is not None:
            previous = self.root / "earlier.events.local.json"
            previous.write_bytes(encode(earlier))
            flags += ["--previous-events", str(previous), "--previous-events-sha256",
                      sha(previous.read_bytes())]
        return flags

    def test_snapshot_calendar_with_registry_and_origin(self):
        # Two observations of the same late job must replay just once. The
        # registry can confirm a result without making that result timely.
        self.add(delay=1)
        self.add(delay=2)
        origin = dict(event="one", kind="origin", job=self.final["id"], source="manual",
                      at="2026-11-01T02:05:00+07:00")
        flags = self.event_flags([origin])
        portable = self.review(flags=flags)
        self.assertNotIn("replay", portable["morning"])
        self.assertNotIn("verifiedSnapshot", portable["calendar"][0])
        pins = {str(FIRST.date()): self.version}
        if not hasattr(morning, "load_snapshot"):
            # Installations with only the portable L27 reader must reject v2.
            self.review("CALENDAR_INDEX", flags, snapshots=pins)
            return
        self.review("CALENDAR_SNAPSHOTS", flags, snapshots={})
        with patch.object(morning, "check_execution", wraps=morning.check_execution) as replay:
            result = self.review(flags=flags, snapshots=pins)
        self.assertEqual(replay.call_count, 6)
        self.assertEqual(result["morning"].pop("replay"), dict(days=1, variants=6, versions=1))
        first = result["calendar"][0]
        self.assertEqual(first.pop("verifiedSnapshot"), self.version)
        self.assertEqual((first["morningStatus"], first["registryLink"], first["events"]["source"]),
                         ("LATE", "TERMINAL_MATCH", "manual"))
        self.assertEqual((result["timelyTogether"], result["accepted"]), (0, False))
        self.assertNotEqual(result["morning"].pop("indexSha256"), portable["morning"].pop("indexSha256"))
        self.assertEqual(result, portable)

    def test_event_window_spans_local_midnight_with_a_pause_in_progress(self):
        self.add()
        pause = dict(event="pause", kind="pause", reason="REVIEW", at="2026-10-31T16:59:59.9999999Z")
        resume = dict(event="resume", kind="resume", reason="DONE", at="2026-11-01T00:00:00+07:00")
        idea = dict(event="private-canary", kind="rejected", reason="DUPLICATE",
                    idea=dict(symbol="BTC/USDT", family="rsi", period=20),
                    at="2026-11-01T16:59:59.9999999Z")
        entries = [pause, resume, idea,
                   dict(idea, event="later", kind="withdrawn", at="2026-11-01T17:00:00Z"),
                   dict(pause, event="again", at="2026-11-30T16:59:59.9999999Z"),
                   dict(resume, event="tomorrow", at="2026-11-30T17:00:00Z"),
                   dict(idea, event="outside", at="2026-11-30T18:00:00Z"),
                   dict(event="origin", kind="origin", at="2026-11-30T19:00:00Z",
                        job=self.final["id"], source="manual")]
        result = self.review(flags=self.event_flags(entries, entries[:3]))
        events = result["registry"]["events"]
        self.assertEqual(events["sha256"], sha(encode(entries)))
        self.assertEqual(events["previousSha256"], sha(encode(entries[:3])))
        self.assertEqual(events["sources"], dict(manual=1, scheduled=0, unknown=0))
        self.assertEqual((events["rejected"], events["withdrawn"], events["pauses"], events["resumes"]),
                         (1, 1, 1, 1))
        self.assertTrue(events["pausedAtStart"] and events["pausedAtCutoff"])
        first, second, *_, last = [day["events"] for day in result["calendar"]]
        self.assertEqual(first, dict(source="manual", rejected=1, withdrawn=0, pauses=0, resumes=1))
        self.assertEqual(second, dict(source=None, rejected=0, withdrawn=1, pauses=0, resumes=0))
        self.assertEqual(last["pauses"], 1)
        self.assertEqual(last["resumes"], 0)
        self.assertEqual(result["timelyTogether"], 1)
        for hidden in ("private-canary", "DUPLICATE", self.final["id"], "BTC/USDT"):
            self.assertNotIn(hidden, json.dumps(result))
        self.assertFalse((self.root / "attempts").exists())

    def test_no_declarations_differ_from_declared_empty_and_missing_reports(self):
        plain = self.review()
        self.assertNotIn("events", plain["registry"])
        self.assertNotIn("events", plain["calendar"][0])
        empty = self.review(flags=self.event_flags([]))
        events = empty["registry"]["events"]
        self.assertEqual(events["sources"], dict(manual=0, scheduled=0, unknown=1))
        self.assertEqual(events["rejected"], 0)
        self.assertFalse(events["pausedAtStart"] or events["pausedAtCutoff"])
        self.assertNotIn("previousSha256", events)
        self.assertEqual(empty["calendar"][0]["events"]["source"], "unknown")
        origin = dict(event="one", kind="origin", job=self.final["id"], source="scheduled",
                      at="2026-11-01T02:05:00+07:00")
        result = self.review(flags=self.event_flags([origin], []))
        self.assertEqual(result["registry"]["events"]["sources"]["scheduled"], 1)
        self.assertEqual(result["calendar"][0]["registryLink"], "NO_JOB_OBSERVED")
        self.assertEqual(result["timelyTogether"], 0)
        self.assertFalse(result["accepted"])

    def test_first_local_date_counts_decisions_only_from_registration(self):
        # The first local date starts at 17:00 UTC, before registration here.
        self.pilot = self.root / "late-start"
        with patch.object(observation, "clock", return_value=FIRST - timedelta(hours=4)):
            observation.start(self.pilot, "synthetic")
        with patch.object(observation, "clock", return_value=FIRST):
            observation.observe(self.pilot)
            self.head = observation.report(self.pilot)["head"]
        idea = dict(event="old", kind="rejected", reason="DUPLICATE",
                    idea=dict(symbol="ETH/USDT", family="rsi", period=20),
                    at="2026-10-31T22:59:59.9999999Z")
        entries = [idea, dict(idea, event="now", at="2026-10-31T23:00:00Z")]
        result = self.review(flags=self.event_flags(entries))
        self.assertEqual(result["registry"]["events"]["rejected"], 1)
        self.assertEqual(result["calendar"][0]["events"]["rejected"], 1)

    def test_later_clock_cannot_advance_events_or_registry_cutoff(self):
        event = dict(event="one", kind="origin", job=self.final["id"], source="manual",
                     at="2026-11-01T03:00:00.0000001Z")
        self.review("PILOT_EVENTS_FUTURE", self.event_flags([event]), control_time=FIRST)
        event.update(at=FIRST.isoformat())
        result = self.review(flags=self.event_flags([event]), control_time=FIRST)
        self.assertEqual(result["checkedUtc"], FIRST.isoformat())
        self.assertEqual(result["calendar"][0]["events"]["source"], "manual")
        later = "2026-11-01T03:00:00.000001Z"
        self.jobs[0]["updated_at"] = later
        self.results[0]["created_at"] = later
        self.review("PILOT_REGISTRY_MISMATCH 2026-11-01", control_time=FIRST)
        self.assertEqual(self.review()["calendar"][0]["registryState"], "completed")

    def test_cancelled_grid_outside_calendar_obeys_the_same_inclusive_cutoff(self):
        before = self.review(control_time=FIRST)
        row = dict(self.final, id=str(uuid.UUID(int=42)), state="cancelled", attempts=0,
                   spec=dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1),
                   fingerprint=None, progress=0, updated_at="2026-11-01T10:00:00+07:00")
        self.jobs.append(row)
        at = self.review(control_time=FIRST)
        self.assertEqual((at["registry"]["jobs"], at["registry"]["inWindow"]), (2, 1))
        self.assertNotEqual(before["registry"]["sha256"], at["registry"]["sha256"])
        for field in ("calendar", "controls", "timelyTogether", "accepted"):
            self.assertEqual(before[field], at[field])
        for stamp in ("2026-11-01T03:00:00.000001Z", "2026-11-01T03:00:00.0000001Z"):
            with self.subTest(stamp=stamp), patch.dict(row, updated_at=stamp):
                self.review("PILOT_REGISTRY_CUTOFF", control_time=FIRST)
        row["updated_at"] = "2026-11-01T03:00:00.000001Z"
        self.assertEqual(self.review()["registry"]["jobs"], 2)

    def add_unrelated_grid(self):
        spec = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        digest = search(self.root, spec, self.version)
        summary = json.loads((self.root / "search" / digest / "summary.json").read_bytes())
        key = summary["fingerprint"]
        self.jobs.append(dict(self.final, id=str(uuid.UUID(int=43)), spec=spec,
                              fingerprint=key, updated_at=FIRST.isoformat()))
        self.results.append(dict(digest=digest, fingerprint=key, variants=1, created_at=FIRST.isoformat()))

    def test_completed_error_in_unrelated_grid_keeps_registry_error(self):
        self.add_unrelated_grid()
        with patch.dict(self.jobs[-1], error="INTERRUPTED"):
            self.review("REGISTRY_ERROR")
        self.assertEqual(self.review()["registry"]["inWindow"], 1)

    def test_unrelated_grid_publication_cannot_postdate_the_verified_instant(self):
        self.add_unrelated_grid()
        self.assertEqual(self.review(control_time=FIRST)["registry"]["inWindow"], 1)
        self.results[-1]["created_at"] = "2026-11-01T03:00:00.000001Z"
        self.review("PILOT_REGISTRY_CUTOFF", control_time=FIRST)

    def test_event_versions_and_time_must_be_valid_before_display(self):
        origin = dict(event="one", kind="origin", job=self.final["id"], source="scheduled",
                      at="2026-11-01T02:05:00+07:00")
        future = dict(origin, at="2026-12-01T03:00:00.0000001Z")
        self.review("PILOT_EVENTS_FUTURE", self.event_flags([future]))
        self.review("TRIAL_ORIGIN", self.event_flags([dict(origin, job=str(uuid.UUID(int=42)))]))
        self.review("TRIAL_EVENTS_CHANGED", self.event_flags([], [origin]))
        self.review("TRIAL_EVENTS_CHANGED", self.event_flags([dict(origin, source="manual")], [origin]))
        flags = self.event_flags([origin], [origin])
        self.review("DIGEST_MISMATCH", flags[:-1] + ["f" * 64])
        self.review("DIGEST_MISMATCH", flags[:7] + ["f" * 64])
        self.review("PILOT_REGISTRY_ARGUMENTS", flags[4:])
        self.review("TRIAL_EVENTS_HASH", flags[:6])
        self.review("TRIAL_PREVIOUS_EVENTS_HASH", flags[:-2])
        self.review("TRIAL_PREVIOUS_EVENTS_HASH", flags[:4] + flags[8:])

    def test_registry_requires_independent_pins(self):
        full = ["--registry", str(self.path), "--registry-sha256", sha(self.export())]
        prior = ["--previous-registry", str(self.path), "--previous-sha256", sha(self.export())]
        for flags in (full[:2], full[2:], prior, full + prior[:2], full + prior[2:]):
            with self.subTest(flags=flags):
                self.review("PILOT_REGISTRY_ARGUMENTS", flags)
        self.review("DIGEST_MISMATCH", full[:-1] + ["f" * 64])
        self.review("DIGEST_MISMATCH", full + prior[:-1] + ["f" * 64])
        self.assertEqual(self.review(flags=full + prior)["registry"]["previousSha256"], prior[-1])


if __name__ == "__main__":
    unittest.main()
