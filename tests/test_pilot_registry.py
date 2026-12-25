"""Cross-check a synthetic pilot against a drained registry, without a live database."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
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

    def review(self, failure=None, flags=None):
        data = self.export()
        self.path.write_bytes(data)
        index = morning.compact(dict(schema="morning-calendar-v1", firstDay=str(FIRST.date()),
                                     scope="demo", observations=self.entries))
        self.index.write_bytes(index)
        args = ["--pilot", str(self.pilot), "--head", self.head, "--root", str(self.root),
                "--index", str(self.index), "--sha256", sha(index)]
        if flags is None:
            flags = ["--registry", str(self.path), "--registry-sha256", sha(data)]
        stdout, stderr = StringIO(), StringIO()
        with patch.object(morning, "utc_clock", return_value=NOW), \
                patch.object(observation, "clock", return_value=NOW), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = pilot_review.main(args + flags)
        if failure is not None:
            self.assertEqual((code, stdout.getvalue(), stderr.getvalue().strip()), (2, "", failure))
            return
        self.assertEqual((code, stderr.getvalue()), (1, ""))
        return json.loads(stdout.getvalue())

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
            self.add(state=state, progress=0, attempts=0, digest=None, variants=0)
            result = self.review()
            self.assertEqual(result["calendar"][0]["registryLink"], link)
            self.assertEqual((result["registry"]["terminalMatches"], result["timelyTogether"]), (0, 0))

    def test_changed_terminal_even_when_both_separate_checks_pass(self):
        self.add()
        for change in (dict(attempts=1), dict(created_at="2026-10-31T19:00:01Z"),
                       dict(updated_at="2026-10-31T20:00:00.0000001Z"),
                       dict(updated_at="2026-10-31T19:59:59Z"), dict(id=str(uuid.UUID(int=42))),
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
        self.jobs.append(dict(self.final, id=str(uuid.UUID(int=8)), state="cancelled", fingerprint=None))
        self.review("TRIAL_DAY")
        self.jobs[-1]["spec"] = dict(mode="explore", symbol="ETH", family="rsi", min=20, max=20, step=1)
        earlier.write_bytes(self.export())
        self.jobs.pop()
        self.review("TRIAL_REGISTRY_CHANGED", ["--registry", str(self.path), "--registry-sha256",
                    sha(self.export()), "--previous-registry", str(earlier),
                    "--previous-sha256", sha(earlier.read_bytes())])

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
