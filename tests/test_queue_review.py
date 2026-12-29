"""No real services. Build a real DEMO report, then vary the exported observations."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
import queue_review as check  # noqa: E402
import demo_history  # noqa: E402
from search import search  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

SPEC = dict(mode="explore", symbol="BTC", family="sma", min=10, max=13, step=1)
KEY = str(uuid.UUID(int=1))
BLOCKED = str(uuid.UUID(int=2))


def clock(seconds):
    base = datetime(2026, 12, 27, tzinfo=timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat()


def point(seconds):
    return clock(seconds).replace("+00:00", "Z")


def sample(version, fingerprint, digest):
    job = dict(id=KEY, spec=SPEC, dataset=version, state="completed", progress=100, attempts=2,
               created_at=clock(4), updated_at=clock(60), lease=None, error=None, fingerprint=fingerprint)
    result = dict(fingerprint=fingerprint, variants=4, digest=digest, created_at=clock(59))
    before = dict(database="strategylab_test", role="strategylab_test_app", oid=12345, serverStarted=clock(-900),
                  observed=clock(1), registry=dict(schema=1, jobs=[], results=[]))
    after = dict(before, observed=clock(80), registry=dict(schema=1, jobs=[job], results=[result]))
    events = dict(before=before, after=after)
    for phase, seconds, tick, progress in (
        ("interrupted", 8, 7, 24), ("restarted", 16, 10, 45), ("expired", 45, 10, 45),
        ("recovered", 51, 50, 1), ("blocked", 66, 60, 100), ("resumed", 76, 60, 100)
    ):
        first = phase == "interrupted"
        done = progress == 100
        row = dict(id=KEY, spec=SPEC, dataset=version, created=point(4), updated=point(tick),
                   attempts=1 if seconds < 50 else 2, progress=progress, error=None,
                   state="completed" if done else "running", digest=digest if done else None,
                   variants=4 if done else 0)
        profile = dict(mode="explore", ready=True, demo=True, id=version)
        state = dict(jobs=[row], test=True, queueStopped=phase not in ("recovered", "resumed"),
                     datasets=[profile, dict(mode="validation", ready=False)])
        owner = dict(pid=20 if first else 21, started=point(0 if first else 14))
        events[phase] = dict(owner=owner, state=state, begin=point(seconds), end=point(seconds + .2))
    events["blocked"].update(probe=dict(request=dict(id=BLOCKED, spec=SPEC), response=dict(error="BUSY"),
                                        status=409, lookup=404), followup=deepcopy(events["blocked"]["state"]))
    return events


class QueueReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        (cls.root / demo_history.DEMO).write_bytes(demo_history.LABEL)
        version = demo_history.prepare_profile(cls.root, False)["dataset"]
        digest = search(cls.root, SPEC, version)
        cls.folder = cls.root / "search" / digest
        summary = json.loads((cls.folder / "summary.json").read_bytes())
        cls.sample = sample(version, summary["fingerprint"], digest)

    def setUp(self):
        self.events = deepcopy(self.sample)
        self.archive = self.events["after"]["registry"]

    def reject(self, path, value, code):
        record = deepcopy(self.events)
        *parts, key = path.split(".")
        current = record
        for part in parts:
            current = current[int(part) if part.isdigit() else part]
        current[key] = value
        with self.subTest(path=path, value=value), self.assertRaisesRegex(DataError, "^" + code + "$"):
            check.review(self.root, record)

    def test_expired_attempt_and_new_publication(self):
        result = check.review(self.root, self.events)
        self.assertEqual((result["status"], result["accepted"], result["demo"]), ("DEMO_CONSISTENT", False, True))
        self.assertEqual((result["attempts"], result["newResults"], result["digest"]), (2, 1, self.folder.name))
        self.assertEqual((result["job"], result["blockedId"]), (KEY, BLOCKED))
        # The PID can be reused. The OS start time must change.
        self.events["interrupted"]["owner"]["pid"] = 21
        self.assertEqual(check.review(self.root, self.events), result)

    def test_lease_and_listener_clock(self):
        self.reject("interrupted.state.jobs.0.progress", 1, "QUEUE_INTERRUPT")
        self.reject("interrupted.state.jobs.0.progress", 12, "QUEUE_PROGRESS")
        self.reject("restarted.owner.started", point(0), "QUEUE_RESTART")
        self.reject("expired.owner.pid", 22, "QUEUE_RESTART")
        self.reject("restarted.state.jobs.0.updated", point(15), "QUEUE_RESTART")
        self.reject("expired.state.jobs.0.updated", point(11), "QUEUE_EXPIRY")
        self.reject("expired.begin", point(40), "QUEUE_EXPIRY")
        self.reject("expired.begin", "2026-12-27T00:00:40.0000001Z", "QUEUE_CLOCK")
        self.reject("expired.state.jobs.0.attempts", 2, "QUEUE_JOB")
        self.reject("recovered.state.jobs.0.attempts", 1, "QUEUE_JOB")
        self.reject("recovered.state.jobs.0.updated", point(45.2), "QUEUE_REISSUE")
        self.reject("after.registry.results.0.created_at", clock(49), "QUEUE_REISSUE")
        self.reject("resumed.end", point(81), "QUEUE_CLOCK")
        self.events["expired"]["begin"] = point(40.000001)
        self.assertEqual(check.review(self.root, self.events)["status"], "DEMO_CONSISTENT")

    def test_listener_must_already_exist_at_baseline_and_identifiers_fit_the_sources(self):
        self.reject("interrupted.owner.started", point(1.000001), "QUEUE_RESTART")
        self.reject("interrupted.owner.pid", 2**31, "QUEUE_CLOCK")
        self.events["interrupted"]["owner"].update(started=point(1), pid=2**31 - 1)
        for phase in ("before", "after"):
            self.events[phase]["oid"] = 2**32 - 1
        self.assertEqual(check.review(self.root, self.events)["status"], "DEMO_CONSISTENT")
        for phase in ("before", "after"):
            self.events[phase]["oid"] = 2**32
        with self.assertRaisesRegex(DataError, "QUEUE_DATABASE"):
            check.review(self.root, self.events)

    def test_publication_requires_final_progress_before_the_recovered_read(self):
        # The last pulse is committed before the publication transaction begins.
        row = self.events["recovered"]["state"]["jobs"][0]
        for progress in (1, 24, 88):
            row["progress"] = progress
            with self.subTest(progress=progress):
                self.reject("after.registry.results.0.created_at", clock(50.999999), "QUEUE_REISSUE")
        # A concurrent publication can start inside the read window or on its boundary.
        for when in (51, 51.000001):
            self.archive["results"][0]["created_at"] = clock(when)
            self.assertEqual(check.review(self.root, self.events)["status"], "DEMO_CONSISTENT")
        row["progress"] = 95
        self.archive["results"][0]["created_at"] = clock(50.999999)
        self.assertEqual(check.review(self.root, self.events)["status"], "DEMO_CONSISTENT")
        self.reject("after.registry.results.0.created_at", clock(49.999999), "QUEUE_REISSUE")

    def test_stopped_busy_requires_a_free_slot_and_a_real_new_id(self):
        self.reject("expired.state.queueStopped", False, "QUEUE_GATE")
        self.reject("recovered.state.queueStopped", True, "QUEUE_GATE")
        self.reject("resumed.state.queueStopped", True, "QUEUE_GATE")
        self.reject("blocked.state.jobs.0.state", "running", "QUEUE_IDLE")
        self.reject("blocked.followup.queueStopped", False, "QUEUE_GATE")
        self.reject("blocked.probe.request.id", KEY, "QUEUE_BLOCKED_ID")
        self.reject("blocked.probe.request.spec", dict(SPEC, step=True), "QUEUE_PROBE")
        self.reject("blocked.probe.response.error", "NO_DATA", "QUEUE_PROBE")
        self.reject("blocked.probe.status", 403, "QUEUE_PROBE")
        self.reject("blocked.probe.lookup", 200, "QUEUE_PROBE")
        self.reject("blocked.followup.jobs.0.digest", "f" * 64, "QUEUE_JOB")

    def test_scope_links_and_duplicate_results(self):
        self.reject("after.oid", 44444, "QUEUE_DATABASE")
        self.reject("before.database", "strategylab_dev", "QUEUE_DATABASE")
        self.reject("after.role", "admin", "QUEUE_DATABASE")
        self.reject("interrupted.state.test", 1, "QUEUE_GATE")
        self.reject("restarted.state.datasets.0.demo", False, "QUEUE_DEMO")
        self.reject("expired.state.jobs.0.dataset", "0" * 64, "QUEUE_JOB")
        self.reject("resumed.state.jobs.0.variants", 4.0, "QUEUE_JOB")
        self.reject("after.registry.jobs.0.attempts", 3, "QUEUE_RECOVERY")
        self.reject("after.registry.results", self.archive["results"] * 2, "REGISTRY_DUPLICATE")
        extra = dict(self.archive["jobs"][0], id=BLOCKED)
        self.reject("after.registry.jobs", [extra, *self.archive["jobs"]], "QUEUE_JOBS")
        item = self.folder / "BTC-sma-10.json"
        data = item.read_bytes()
        try:
            item.write_bytes(data + b" ")
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                check.review(self.root, self.events)
        finally:
            item.write_bytes(data)

    def test_cache_hit_does_not_prove_new_publication(self):
        earlier = dict(self.archive["jobs"][0], id=str(uuid.UUID(int=3)), attempts=1,
                       created_at=clock(-9), updated_at=clock(-2))
        self.archive["results"][0]["created_at"] = clock(-3)
        self.archive["jobs"].append(earlier)
        self.events["before"]["registry"].update(jobs=[earlier], results=self.archive["results"])
        with self.assertRaisesRegex(DataError, "QUEUE_PUBLICATION"):
            check.review(self.root, self.events)

    def test_terminal_history_beyond_panel_limit(self):
        rows = []
        for i in range(105):
            job = dict(self.archive["jobs"][0], id=str(uuid.UUID(int=100 + i)), attempts=0,
                       state="cancelled", progress=0, fingerprint=None, created_at=clock(-i - 2), updated_at=clock(-i - 1))
            self.events["before"]["registry"]["jobs"].append(job)
            self.archive["jobs"].append(deepcopy(job))
            rows.append(dict(id=job["id"], spec=SPEC, dataset=job["dataset"], created=point(-i - 2),
                             updated=point(-i - 1), attempts=0, state="cancelled", progress=0,
                             error=None, digest=None, variants=0))
        for phase in check.PHASES[1:-1]:
            self.events[phase]["state"]["jobs"].extend(rows[:99])
        self.events["blocked"]["followup"]["jobs"].extend(rows[:99])
        self.assertEqual(check.review(self.root, self.events)["job"], KEY)
        self.reject("restarted.state.jobs.99.id", rows[-1]["id"], "QUEUE_WINDOW")
        self.reject("after.registry.jobs.105.progress", 1, "TRIAL_REGISTRY_CHANGED")

    def make_receipts(self, home, digest, *, oid=12345, time=81, saved=None):
        ids = dict(dev=12344, test=oid, devLogin=12346, testLogin=12347)
        build = dict(commit="1"*40, assemblySha256="a"*64, **{key: "b"*64 for key in check.registry_evidence.SQL})
        rows = dict(jobs=1, results=1, sha256=digest)
        observations = []
        for db, op in (("strategylab_dev", "check"), ("strategylab_test", "drill")):
            stamp = clock(time + 0.1).replace("+00:00", "Z")
            data = dict(schema="registry-evidence-v1", operation=op, status=check.registry_evidence.STATUS[op],
                        database=db, login=db+"_app", serverVersionNum=170005, oids=ids,
                        startedUtc=stamp, finishedUtc=stamp, build=build, permanent=None, restored=None)
            if op == "drill":
                data.update(permanent=rows if saved is None else dict(rows, sha256=saved), restored=rows)
            directory = home / db
            directory.mkdir(exist_ok=True)
            raw = encode(data)
            (directory / check.registry_evidence.RECEIPT).write_bytes(raw)
            observations.append((directory, sha(raw)))
        return observations

    def test_drill_requires_exact_test_database_archive_time_and_persistent_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            archive = sha(encode(self.archive))
            for patch, code in ((dict(oid=12340), "QUEUE_DRILL_DATABASE"), (dict(time=79), "QUEUE_DRILL_CLOCK"),
                                (dict(saved="0"*64), "QUEUE_DRILL_ROWS")):
                dev, drill = self.make_receipts(home, archive, **patch)
                with self.subTest(patch=patch), self.assertRaisesRegex(DataError, code):
                    check.check_drill(self.events["after"], archive, dev, drill)
            with self.assertRaisesRegex(DataError, "EVIDENCE_ARCHIVE"):
                check.check_drill(self.events["after"], "0"*64, dev, drill)

    def write_observations(self, home):
        lines = []
        for phase in check.PHASES:
            event = deepcopy(self.events[phase])
            if phase in ("before", "after"):
                event["registry"] = json.dumps(event["registry"], sort_keys=False, ensure_ascii=False)
            data = encode(event)
            (home / (phase + ".json")).write_bytes(data)
            lines.append(f"{sha(data)}  {phase}.json\n")
        pins = home / "external.sha256"
        pins.write_bytes("".join(lines).encode())
        return pins

    def diagnose(self, home, pins, expected, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = check.main(["--root", str(self.root), "--evidence", str(home), "--pins", str(pins),
                               "--sha256", sha(pins.read_bytes()), "--diagnose", *args])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue()), expected)

    def test_diagnose_identifies_the_expected_observation_without_echoing_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            pins = self.write_observations(home)
            for phase in check.PHASES:
                with self.subTest(phase=phase):
                    file = home / (phase + ".json")
                    saved = file.read_bytes()
                    file.write_bytes(b"private observation")
                    self.diagnose(home, pins, dict(status="DIGEST_MISMATCH", stage="observation", phase=phase))
                    self.assertEqual(file.read_bytes(), b"private observation")
                    file.write_bytes(saved)
            pins.write_bytes(pins.read_bytes().replace(b"expired.json", b"private-name.json"))
            self.diagnose(home, pins, dict(status="QUEUE_PINS", stage="pins", phase="expired"))

    def test_diagnose_distinguishes_snapshot_registry_and_sequence_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.archive["results"][0]["created_at"] = clock(50.999999)
            pins = self.write_observations(home)
            self.diagnose(home, pins, dict(status="QUEUE_REISSUE", stage="sequence", phase="recovered"))
            self.events["after"]["oid"] = 0
            pins = self.write_observations(home)
            self.diagnose(home, pins, dict(status="QUEUE_DATABASE", stage="registry"))
            path = home / "before.json"
            original = path.read_bytes()
            updated = encode(dict(json.loads(original), registry="private malformed JSON"))
            path.write_bytes(updated)
            pins.write_bytes(pins.read_bytes().replace(sha(original).encode(), sha(updated).encode()))
            self.diagnose(home, pins, dict(status="INVALID_DATA", stage="snapshot", phase="before"))

    def test_pinned_offline_cli_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            pins = self.write_observations(home)

            def review(code, expected, *options):
                run = subprocess.run([sys.executable, "-I", "-B", CHECKS / "queue_review.py",
                                      "--root", self.root, "--evidence", home, "--pins", pins,
                                      "--sha256", sha(pins.read_bytes()), *options], capture_output=True, text=True)
                self.assertEqual((run.returncode, run.stderr), (code, ""), run.stdout)
                self.assertEqual(json.loads(run.stdout)["status"], expected)
                self.assertNotIn(str(home), run.stdout)

                return json.loads(run.stdout)

            original = review(0, "DEMO_CONSISTENT")
            self.assertIsNone(original["drill"])
            self.assertEqual(review(0, "DEMO_CONSISTENT", "--diagnose"), original)
            directory = home / "export"
            receipt = review(0, "DEMO_CONSISTENT", "--export-after", directory)
            raw = (directory / "queue.registry.local.json").read_bytes()
            self.assertEqual(raw, json.dumps(self.archive, sort_keys=False).encode())
            self.assertEqual(sha(raw), receipt["archiveSha256"])
            self.assertEqual(review(1, "QUEUE_EXPORT", "--export-after", directory), dict(status="QUEUE_EXPORT"))
            self.assertEqual(review(1, "QUEUE_EXPORT", "--export-after", directory, "--diagnose"),
                             dict(status="QUEUE_EXPORT", stage="export"))
            self.assertEqual(review(1, "QUEUE_OPTIONS", "--drill", home, "a"*64),
                             dict(status="QUEUE_OPTIONS"))
            self.diagnose(home, pins, dict(status="QUEUE_OPTIONS", stage="options"), "--drill", str(home), "a"*64)
            dev, drill = self.make_receipts(home, receipt["archiveSha256"])
            linked = review(0, "DEMO_CONSISTENT", "--drill", *drill, "--dev", *dev)
            self.assertEqual(linked["drill"]["status"], "ROLLBACK_MATCH")
            self.assertFalse(linked["drill"]["accepted"])
            self.diagnose(home, pins, dict(status="DIGEST_MISMATCH", stage="drill"),
                          "--drill", str(drill[0]), "0"*64, "--dev", str(dev[0]), dev[1])
            with self.assertRaisesRegex(DataError, "DIGEST_MISMATCH"):
                check.load_evidence(home, pins, "0" * 64)
            (home / "expired.json").write_bytes(b"{}")
            self.assertEqual(review(1, "DIGEST_MISMATCH"), dict(status="DIGEST_MISMATCH"))
            self.assertEqual((home / "expired.json").read_bytes(), b"{}")
            pins.write_bytes(b"".join(pins.read_bytes().splitlines(keepends=True)[:-1]))
            review(1, "QUEUE_PINS")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7.5+")
    def test_capture_with_mocked_listener_http_and_psql(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            script = home / "mock.ps1"
            script.write_text(r"""
param($Capture, $HomeDir)
if ($PSVersionTable.PSVersion -lt [version]'7.5') { exit 77 }
$ErrorActionPreference = 'Stop'
$env:PGHOSTADDR = $env:PGSERVICE = ''
$global:posts = 0
function Get-NetTCPConnection { @{OwningProcess=114} }
function Get-Process { @{Id=114; ProcessName='dotnet'; StartTime=[datetime]::UtcNow.Date} }
function Start-Sleep { throw 'Unexpected polling' }
function psql {
    if ($args -notcontains 'strategylab_test_app' -or $args -notcontains 'strategylab_test') { throw 'db' }
    $global:LASTEXITCODE = 0
    '{"registry":{}}'
}
function Invoke-WebRequest {
    param($Uri,$Method,$ContentType,$Headers,$Body,$NoProxy,$MaximumRedirection,$SkipHttpErrorCheck,$TimeoutSec)
    if (!$NoProxy -or $MaximumRedirection -ne 0) { throw 'network flags' }
    if ($Uri -ceq 'http://127.0.0.1:5189/api/state') {
        return @{StatusCode=200; Content=$global:source}
    }
    if ($Uri -ceq 'http://127.0.0.1:5189/api/jobs' -and $Method -ceq 'Post') {
        $global:posts++
        $global:sent = ($Body | ConvertFrom-Json).id
        return @{StatusCode=409; Content='{"error":"BUSY"}'}
    }
    if ($global:sent -and $Uri -ceq "http://127.0.0.1:5189/runs/$global:sent") { return @{StatusCode=404} }
    throw 'unexpected request'
}
& $Capture -Directory $HomeDir -Phase before
foreach ($name in 'interrupted','restarted','expired','recovered','resumed') {
    $global:source = Get-Content -LiteralPath (Join-Path $HomeDir "$name.sample") -Raw
    & $Capture -Directory $HomeDir -Phase $name
}
$good = Get-Content -LiteralPath (Join-Path $HomeDir blocked.sample) -Raw
foreach ($unsafe in @('{"test":false}', 'false', '"false"')) {
    $global:source = $good.Replace('"test": true', '"test": ' + $unsafe)
    try { & $Capture -Directory $HomeDir -Phase blocked -ProbeBusy; throw 'Unsafe' }
    catch { if ($_.Exception.Message -notlike 'Expected the test panel*') { throw } }
}
$global:source = $good
& $Capture -Directory $HomeDir -Phase blocked -ProbeBusy
try { & $Capture -Directory $HomeDir -Phase blocked -ProbeBusy; throw 'Overwrite' }
catch { if ($_.Exception.Message -notlike 'Use a new*') { throw } }
if ($global:posts -ne 1) { throw 'Unexpected POST' }
""", encoding="utf-8")
            for phase in check.PHASES[1:-1]:
                (home / (phase + ".sample")).write_bytes(encode(self.events[phase]["state"]))
            run = subprocess.run(["pwsh", "-NoProfile", "-File", script, CHECKS / "queue_capture.ps1", home],
                                 capture_output=True, text=True)
            if run.returncode == 77:
                self.skipTest("PowerShell 7.5+")
            self.assertEqual((run.returncode, run.stderr), (0, ""), run.stdout)
            expected = [f"{sha((home / (p + '.json')).read_bytes())}  {p}.json" for p in check.PHASES[:-1]]
            self.assertCountEqual(run.stdout.splitlines(), expected)
            capture = json.loads((home / "blocked.json").read_bytes())
            self.assertEqual(capture["state"], self.events["blocked"]["state"])
            self.assertEqual(capture["followup"], capture["state"])
            self.assertEqual(capture["owner"]["pid"], 114)
            check.check_probe(capture["probe"], self.archive, self.archive["jobs"][0])


if __name__ == "__main__":
    unittest.main()
