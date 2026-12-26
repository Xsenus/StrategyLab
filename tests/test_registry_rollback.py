"""Run the real queue worker against an in-memory transaction, without PostgreSQL."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/StrategyLab.Web"

# A tiny successful calculation. The runner still checks both artifact hashes and the spec.
WORKER = """
from hashlib import sha256
import json
from pathlib import Path
import sys

Path("started").touch()
request = json.load(sys.stdin)
for name in Path("inputs.txt").read_text(encoding="utf-8").splitlines():
    path = Path(name)
    if not path.read_bytes():
        raise ValueError()
    if sys.platform == "win32":
        try:
            with path.open("r+b"):
                raise ValueError("input is writable")
        except PermissionError:
            pass
        moved = path.with_suffix(".moved")
        try:
            path.rename(moved)
        except PermissionError:
            pass
        else:
            moved.rename(path)
            raise ValueError("input can be renamed")
        copy = path.with_suffix(".copy")
        copy.write_bytes(path.read_bytes())
        try:
            copy.replace(path)
        except PermissionError:
            copy.unlink()
        else:
            raise ValueError("input can be replaced")
spec = request["spec"]
keys = ["ETH-momentum-10"]
if spec["mode"] == "validation":
    keys = [f"{symbol}-{family}-{(n * pct + 50) // 100}"
            for symbol in ("BTC", "ETH")
            for family, periods in (("sma", [20, 50, 100]), ("momentum", [20, 60, 120]))
            for n in periods for pct in (75, 100, 125)]
files = {key: json.dumps(dict(id=key)).encode() for key in keys}
rows = [dict(id=key, hash=sha256(content).hexdigest()) for key, content in files.items()]
report = dict(spec=spec, dataset=request["dataset"], fingerprint="a" * 64, rows=rows,
              protocol="cc9cbb6783ede25ab3c12ed5a5a7ddab02c7d7ecd827031946ddad57ac753a49")
if spec["mode"] == "validation":
    files["bootstrap"] = json.dumps({str(k): [0.] * 1999 for k in (7, 14, 28)}).encode()
    report["bootstrap"] = sha256(files["bootstrap"]).hexdigest()
summary = json.dumps(report).encode()
digest = sha256(summary).hexdigest()
dest = Path(sys.argv[-1]) / "search" / digest
dest.mkdir(parents=True, exist_ok=True)
for key, content in files.items():
    (dest / (key + ".json")).write_bytes(content)
(dest / "summary.json").write_bytes(summary)
print(digest)
"""


class RegistryRollback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.work / "Probe.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
  </PropertyGroup>
  <ItemGroup>
    <EmbeddedResource Include="search-v1.json" LogicalName="search-v1.json" />
  </ItemGroup>
</Project>""", encoding="ascii")
        shutil.copyfile(ROOT / "protocol/search-v1.json", cls.work / "search-v1.json")
        shutil.copyfile(WEB.parent / "StrategyLab.Data/SnapshotFiles.cs", cls.work / "SnapshotFiles.cs")
        for name in ("Contracts", "ModelProfiles", "Nightly", "NightOrigin", "QueueGate", "Registry", "WorkerBudget",
                     "WorkerError", "WorkerPipe", "WorkerProcess", "StudyApi", "StudyFreeze", "ReviewEvidence",
                     "DisclosureDenials"):
            shutil.copyfile(WEB / f"{name}.cs", cls.work / f"{name}.cs")
        # Instrument the temporary copy only. Keep the actual process, pipes,
        # file sharing, cancellation tokens and SQL calls in the path under test.
        gate = cls.work / "QueueGate.cs"
        source = gate.read_text(encoding="utf-8")
        retry = "await Task.Delay("
        assert source.count(retry) == 1
        gate.write_text(source.replace(retry, "Probe.GateBlocked.TrySetResult(); " + retry), encoding="utf-8")
        runner = (WEB / "Runner.cs").read_text(encoding="utf-8")
        runner = runner.replace("CancellationTokenSource.CreateLinkedTokenSource(stop)",
                                "CaptureDeadline.CreateLinkedTokenSource(stop)")
        history = "previous = await db.Previous("
        assert runner.count(history) == 1
        runner = runner.replace(history, "Probe.HistoryRequested = true; " + history)
        acquire = "var acquired = await AcquireInputs("
        assert runner.count(acquire) == 1
        runner = runner.replace(acquire, "Probe.InputsRequested = true; " + acquire)
        opening = "return await Inputs("
        assert runner.count(opening) == 1
        runner = runner.replace(opening, "Probe.OpenedSnapshot = true; " + opening)
        cleanup = "_ = ReleaseLateInputs(opening);"
        assert runner.count(cleanup) == 1
        runner = runner.replace(cleanup, "Probe.Cleanup = ReleaseLateInputs(opening);")
        registry = cls.work / "Registry.cs"
        sql = registry.read_text(encoding="utf-8")
        read = "reader.ReadAsync(cancellation)"
        assert sql.count(read) == 1
        registry.write_text(sql.replace(read, "Probe.ReadHistory(reader, cancellation)"), encoding="utf-8")
        observer = "_ = ObserveLateRead(reading);"
        assert runner.count(observer) == 1
        runner = runner.replace(observer, "Probe.LateReport = ObserveLateRead(reading);")
        # Mark the return to the caller, independent of the final lease check.
        # Entering the last file read is too early: periodic renewals still run.
        verified = "}, Pulse, token);"
        assert runner.count(verified) == 1
        runner = runner.replace(verified, verified + " Probe.ReportVerified = verified != null;")
        runner = runner.replace("Process.Start(start)", "Probe.Start(start)")
        runner = runner.replace("WorkerPipe.Send(worker,", "Probe.Send(worker,")
        runner = runner.replace("worker.Kill(entireProcessTree: true)", "Probe.Kill(worker)")
        # Trigger each collision only after the real parser rejected the reply.
        boundary = "            finally\n            {\n                await StopWorker(worker);"
        assert runner.count(boundary) == 1
        runner = runner.replace(boundary, """
            catch (WorkerOutput.InvalidReply) { Probe.Rejected(); throw; }
            finally
            {
                try { await StopWorker(worker); Probe.AfterStop(); }
                catch (Exception e) { Probe.Primary = e; throw; }""")
        runner = runner.replace("worker.WaitForExitAsync(grace.Token)", "Probe.Exit(worker, grace.Token)")
        (cls.work / "Runner.cs").write_text(runner, encoding="utf-8")
        contracts = (cls.work / "Contracts.cs").read_text(encoding="utf-8")
        artifact = 'return Checked(Path.Combine(Root, "search", digest, name + ".json"), expected);'
        assert contracts.count(artifact) == 1
        contracts = contracts.replace(artifact, "Probe.ReportRead(name); " + artifact)
        contracts = contracts.replace("ready = true;", "await Probe.Snapshot(cancellation); ready = true;")
        contracts = contracts.replace("foreach (var file in inputs) file.Dispose();",
                                      "foreach (var file in inputs) file.Dispose(); Probe.Closed.TrySetResult();")
        (cls.work / "Contracts.cs").write_text(contracts, encoding="utf-8")
        shutil.copyfile(Path(__file__).with_name("registry_rollback.cs"), cls.work / "Program.cs")
        (cls.work / "src").mkdir()
        shutil.copyfile(ROOT / "src/worker_windows.py", cls.work / "src/worker_windows.py")
        (cls.work / "src/search.py").write_text(WORKER, encoding="ascii")
        shutil.copyfile(ROOT / "src/model_windows.py", cls.work / "src/model_windows.py")
        # Simulate the computation only. The real server must still receive
        # and verify the profile cleanup handshake before the SQL transition.
        (cls.work / "src/grid_windows.py").write_text(
            "import model_windows as model\nwith model._workspace():\n    pass\n" + WORKER,
            encoding="ascii")
        if not dataset.DLL.is_file():
            subprocess.run(["dotnet", "build", ROOT / "apps/StrategyLab.Data", "-c", "Release"],
                           check=True, stdout=subprocess.PIPE, timeout=90)
        cls.data = cls.work / "synthetic"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.dev = dataset.sync(cls.data)
            cls.validation = dataset.sync(cls.data / "validation", validation=True)
        # A newer selection must not change which files are protected.
        for root in (cls.data, cls.data / "validation"):
            (root / "latest").write_text("0" * 64, encoding="ascii")
        build = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo"], cwd=cls.work,
                               capture_output=True, text=True, timeout=90)
        if build.returncode:
            raise AssertionError(build.stdout + build.stderr)

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows process launch")
    def test_bad_windows_temp_fails_before_launch_and_releases_inputs(self):
        target = self.work
        while len(str(target)) < 320:
            target /= "t" * 70
        target.mkdir(parents=True)
        for temp in (target, self.work / "missing-temp"):
            with self.subTest(length=len(str(temp))):
                # Apply the path to the host only. Changing the parent test
                # environment could stall process creation in Python itself.
                self.check_attempt("snapshot", "none", "failed WORKER_UNAVAILABLE 0 0",
                                   env=dict(os.environ, TMP=str(temp)))
        self.assertEqual(list(target.iterdir()), [])
        self.check_attempt("snapshot", "none", "completed - 1 1")

    def files(self, mode):
        root = self.data / "validation" if mode == "validation" else self.data
        return sorted(root.glob("versions/*/*")) + sorted(root.glob("snapshots/*/*"))

    def check_attempt(self, stage, cause, expected, mode="explore", *, env=None):
        version = self.validation if mode == "validation" else self.dev
        inputs = self.files(mode)
        (self.work / "inputs.txt").write_text("\n".join(map(str, inputs)), encoding="utf-8")
        started = self.work / "started"
        started.unlink(missing_ok=True)
        run = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll", sys.executable, stage, cause,
                              version, mode],
                             cwd=self.work, capture_output=True, text=True, timeout=25, env=env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), expected)
        if stage not in ("lease", "exit", "report"):
            self.assertEqual(started.exists(), stage == "collision" or cause in ("response", "count-conflict")
                             or not expected.startswith("failed "))

    def test_worker_must_send_one_final_digest_and_no_other_output(self):
        # The synthetic worker writes valid artifacts and, on Windows, releases
        # its profile before sending these responses through the real OS pipe.
        target = self.work / "src" / ("grid_windows.py" if sys.platform == "win32" else "search.py")
        original = target.read_bytes()
        cases = (
            ('print("0"*64)\nprint(digest)', "failed AUDIT_FAILED 0 0"),
            ('print(digest)\nprint(digest)', "failed AUDIT_FAILED 0 0"),
            ('print(digest)\nprint(12)', "failed AUDIT_FAILED 0 0"),
            ('print("not-a-progress-record")\nprint(digest)', "failed AUDIT_FAILED 0 0"),
            ('print(digest, end="")', "failed AUDIT_FAILED 0 0"),
            ('print(95)', "failed AUDIT_FAILED 0 0"),
            ('print("x"*66, end="", flush=True)\nimport time\ntime.sleep(60)', "failed AUDIT_FAILED 0 0"),
            ('print("x"*1000000, file=sys.stderr)\nprint("DISK_LIMIT", file=sys.stderr)\nsys.exit(3)',
             "failed DISK_LIMIT 0 0"),
            ('print("DISK_LIMIT", file=sys.stderr)\nprint(" "*12288, file=sys.stderr)\nsys.exit(3)',
             "failed DISK_LIMIT 0 0"),
            ('print("DISK_LIMIT", file=sys.stderr)\nprint("\\n"*8192+"warning", file=sys.stderr)\nsys.exit(3)',
             "failed CALCULATION 0 0"),
            ('print(3)\nprint(3)\nprint(95)\nprint(digest)', "completed - 1 1"),
        )
        self.assertEqual(original.count(b"print(digest)"), 1)
        try:
            for lines, expected in cases:
                with self.subTest(lines=lines):
                    target.write_bytes(original.replace(b"print(digest)", lines.encode("ascii")))
                    self.check_attempt("snapshot", "response", expected)
        finally:
            target.write_bytes(original)

    def test_invalid_reply_with_another_failure_never_commits(self):
        target = self.work / "src" / ("grid_windows.py" if sys.platform == "win32" else "search.py")
        original = target.read_bytes()
        self.assertEqual(original.count(b"print(digest)"), 1)
        try:
            target.write_bytes(original.replace(b"print(digest)", b"print(digest)\nprint(digest)"))
            for cause, expected in (
                ("deadline", "failed TIME_LIMIT 0 0"),
                ("lost", "running - 0 0"),
                ("stop-win32", "failed WORKER_UNAVAILABLE 0 0"),
                ("stop-io", "failed ARTIFACT 0 0"),
            ):
                with self.subTest(cause=cause):
                    self.check_attempt("collision", cause, expected)
        finally:
            target.write_bytes(original)

    def test_long_snapshot_renews_until_ready(self):
        self.check_attempt("lease", "renew", "completed True True")

    def test_lease_loss_cancels_read_and_releases_late_success(self):
        for cause in ("lost", "late"):
            with self.subTest(cause=cause):
                self.check_attempt("lease", cause, "running False False")

    def test_report_reads_keep_the_lease_until_publication(self):
        for phase in ("summary", "variant", "bootstrap"):
            with self.subTest(phase=phase):
                self.check_attempt("report", "renew-" + phase, "completed 1", "validation")

    def test_lost_report_lease_discards_late_reads_and_errors(self):
        for cause in ("lost-summary", "lost-variant", "lost-bootstrap", "error-variant", "handoff"):
            with self.subTest(cause=cause):
                self.check_attempt("report", cause, "running 0", "validation")

    def test_cancel_during_report_read_distinguishes_deadline_from_shutdown(self):
        self.check_attempt("report", "cancel-variant", "cancelled 0", "validation")
        self.check_attempt("report", "deadline", "failed 0", "validation")
        self.check_attempt("report", "stop", "running 0", "validation")

    def test_history_lease_loss_cancels_the_query_and_releases_late_results(self):
        for cause in ("history-lost", "history-late", "history-read", "history-snapshot"):
            with self.subTest(cause=cause):
                state = "cancelled" if cause == "history-lost" else "running"
                self.check_attempt("lease", cause, state + " False False")

    def test_lease_checked_before_launch_and_before_send(self):
        self.check_attempt("lease", "start", "running False False")
        self.check_attempt("lease", "send", "running True False")

    def test_shutdown_keeps_files_until_exit_or_independent_timeout(self):
        for cause in ("delayed", "timeout"):
            with self.subTest(cause=cause):
                self.check_attempt("exit", cause, "running True False")

    def test_failed_kill_waits_for_parent_and_preserves_original_error(self):
        for cause in ("kill-error", "kill-error-and-wait"):
            with self.subTest(cause=cause):
                self.check_attempt("exit", cause, "running True False")

    def test_worker_reads_both_pinned_profiles_and_releases_all_files(self):
        for mode in ("explore", "validation"):
            with self.subTest(mode=mode):
                inputs = self.files(mode)
                self.assertEqual(len(inputs), 8)
                original = {path: path.read_bytes() for path in inputs}
                self.check_attempt("snapshot", "none", "completed - 1 1", mode)
                self.assertEqual({path: path.read_bytes() for path in inputs}, original)

    def test_damaged_and_missing_inputs_stop_before_launch(self):
        for path in self.files("explore"):
            with self.subTest(path=path):
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b"bad")
                    self.check_attempt("snapshot", "none", "failed DATA_CHANGED 0 0")
                    path.unlink()
                    self.check_attempt("snapshot", "none", "failed DATA_CHANGED 0 0")
                finally:
                    path.write_bytes(original)

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing")
    def test_existing_writer_stops_launch_until_release(self):
        self.check_attempt("snapshot", "busy", "failed ARTIFACT 0 0")
        self.check_attempt("snapshot", "none", "completed - 1 1")

    def test_link_to_identical_bytes_is_not_a_pinned_file(self):
        path = self.files("explore")[-1]
        original = path.read_bytes()
        other = self.work / "other.txt"
        other.write_bytes(original)
        path.unlink()
        try:
            try:
                path.symlink_to(other)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Creating symlinks requires a Windows privilege")
                raise
            self.check_attempt("snapshot", "none", "failed DATA_CHANGED 0 0")
        finally:
            path.unlink(missing_ok=True)
            path.write_bytes(original)

    def test_deadline_during_insert(self):
        self.check_attempt("insert", "deadline", "rollback failed TIME_LIMIT 0")

    def test_shutdown_during_insert(self):
        self.check_attempt("insert", "shutdown", "rollback running - 0")

    def test_deadline_during_state_update(self):
        self.check_attempt("update", "deadline", "rollback failed TIME_LIMIT 0")

    def test_shutdown_during_state_update(self):
        self.check_attempt("update", "shutdown", "rollback running - 0")

    def test_cancel_after_final_update_before_commit(self):
        self.check_attempt("before-commit", "deadline", "rollback failed TIME_LIMIT 0")
        self.check_attempt("before-commit", "shutdown", "rollback running - 0")

    def test_cancellation_after_commit_started_waits_for_confirmation(self):
        for cause in ("deadline", "shutdown"):
            with self.subTest(cause=cause):
                self.check_attempt("commit", cause, "commit completed - 1")

    def test_invalid_files_cannot_complete_a_run_with_a_valid_digest(self):
        target = self.work / "src" / ("grid_windows.py" if sys.platform == "win32" else "search.py")
        original = target.read_bytes()
        final = b"summary = json.dumps(report).encode()"
        self.assertEqual(original.count(final), 1)
        cases = [
            ("explore", 'report["protocol"] = "0"*64'),
            ("explore", 'report["fingerprint"] = "z"*64'),
            ("explore", 'report["spec"]["extra"] = True'),
            ("explore", 'report["spec"]["day"] = None'),
            ("validation", 'report["spec"]["day"] = None'),
            ("explore", 'report["rows"] = []'),
            ("explore", 'report["bootstrap"] = sha256(b"{}").hexdigest(); files["bootstrap"] = b"{}"'),
            ("explore", 'files["BTC-momentum-10"] = files[keys[0]]; rows[0]["id"] = "BTC-momentum-10"'),
            ("explore", 'files[keys[0]] = b\'{"id":"other"}\'; rows[0]["hash"] = sha256(files[keys[0]]).hexdigest()'),
            ("explore", 'files[keys[0]] = b\'{"id":"other","id":"ETH-momentum-10"}\'; '
                        'rows[0]["hash"] = sha256(files[keys[0]]).hexdigest()'),
            ("explore", 'summary = b\'{"rows":[],\' + json.dumps(report).encode()[1:]'),
            ("validation", 'rows.pop()'),
            ("validation", 'rows[-1] = rows[0]'),
            ("validation", 'del report["bootstrap"]'),
        ]
        try:
            for mode, change in cases:
                with self.subTest(mode=mode, change=change):
                    edit = change.encode("ascii")
                    if not change.startswith("summary ="):
                        edit += b"\n" + final
                    target.write_bytes(original.replace(final, edit))
                    self.check_attempt("snapshot", "response", "failed ARTIFACT 0 0", mode)
        finally:
            target.write_bytes(original)

    def test_invalid_bootstrap_cannot_complete_after_rehashing(self):
        target = self.work / "src" / ("grid_windows.py" if sys.platform == "win32" else "search.py")
        original = target.read_bytes()
        marker = b'    report["bootstrap"] = sha256(files["bootstrap"]).hexdigest()'
        self.assertEqual(original.count(marker), 1)
        for replacement in [
            b'files["bootstrap"] = b"{"',
            b'files["bootstrap"] = b"[]"',
            b'files["bootstrap"] = b\'{"7":[],\' + files["bootstrap"][1:]',
            b'files["bootstrap"] = files["bootstrap"].replace(b\'"28"\', b\'"29"\')',
            b'files["bootstrap"] = files["bootstrap"].replace(b"0.0, ", b"", 1)',
            b'files["bootstrap"] = files["bootstrap"].replace(b"0.0", b"1e999", 1)',
        ]:
            with self.subTest(replacement=replacement):
                try:
                    target.write_bytes(original.replace(marker, b"    " + replacement + b"\n" + marker))
                    self.check_attempt("snapshot", "response", "failed ARTIFACT 0 0", "validation")
                finally:
                    target.write_bytes(original)

    def test_invalid_stored_spec_is_rejected_before_starting_the_worker(self):
        for cause in ("extra-field", "numeric-string", "invalid-grid"):
            with self.subTest(cause=cause):
                self.check_attempt("snapshot", cause, "failed ARTIFACT 0 0")

    def test_invalid_research_day_stops_before_history_even_with_matching_id(self):
        for day in ("2026-02-29", "20260210", "2026-04-31"):
            with self.subTest(day=day):
                self.check_attempt("snapshot", "research-day:" + day, "failed ARTIFACT 0 0")

    def test_null_day_cannot_reach_inputs_in_either_grid_mode(self):
        for mode in ("explore", "validation"):
            with self.subTest(mode=mode):
                self.check_attempt("snapshot", "null-day", "failed ARTIFACT 0 0", mode)

    def test_conflicting_registered_variant_count_rolls_back(self):
        self.check_attempt("snapshot", "count-conflict", "failed ARTIFACT 1 0")

    def test_late_checkout_releases_once_without_dispatching_a_write(self):
        run = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll", sys.executable,
                              "checkout", "none", self.dev, "explore"],
                             cwd=self.work, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [
            f"{phase} {timing} released" for phase in ("pulse", "fail")
            for timing in ("pending", "race", "dispatched")
        ])

    def test_shared_queue_blocks_enqueue_and_claim_before_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "synthetic.queue.local.lock"
            lock.touch()
            (Path(tmp) / "other.queue.local.lock").hardlink_to(lock)
            run = subprocess.run(["dotnet", self.work / "bin/Release/net10.0/Probe.dll", sys.executable,
                                  "shared-queue", "none", self.dev, "explore"],
                                 cwd=tmp, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), "opens=0 commands=0")
            self.assertEqual(lock.read_bytes(), b"")

    def test_service_shutdown_while_waiting_for_gate_never_opens_connection(self):
        run = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll", sys.executable,
                              "service-stop", "gate", self.dev, "explore"],
                             cwd=self.work, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "opens=0 commands=0 dispatch=0")

    def test_service_shutdown_during_claim_settles_without_dispatch(self):
        for phase in ("pending", "recover", "claim", "claim-ready", "claim-commit"):
            with self.subTest(phase=phase):
                run = subprocess.run(["dotnet", "bin/Release/net10.0/Probe.dll", sys.executable,
                                      "service-stop", phase, self.dev, "explore"],
                                     cwd=self.work, capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                commits = int(phase == "claim-commit")
                rollbacks = int(phase not in ("pending", "claim-commit"))
                self.assertEqual(run.stdout.strip(), f"commits={commits} rollbacks={rollbacks} dispatch=0")

    def test_normal_publication(self):
        self.check_attempt("update", "none", "commit completed - 1")
