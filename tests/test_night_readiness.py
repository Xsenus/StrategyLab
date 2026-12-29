"""Synthetic L28 preflight. No real task, event log, database or credentials."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_history import dataset, response, vision

CHECKS = Path(__file__).resolve().parents[1] / "checks"
sys.path.insert(0, str(CHECKS))
import night_readiness as ready  # noqa: E402

GOOD = dict(workerTemp=True, launcher=True, python=True, runtime=True, timeZone=True,
            registration="ENABLED", eventLog="READABLE")
MARKER = b'{"time":"02:00","zone":"Asia/Novosibirsk"}'


class ReadinessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.source = Path(temp.name) / "source"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.version = dataset.sync(cls.source)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "runs/history"
        for name in ("versions", "snapshots"):
            shutil.copytree(self.source / name, self.data / name)
        (self.data / "latest").write_text(self.version, encoding="ascii")
        release = self.root / ready.RELEASE
        release.mkdir(parents=True)
        for name in ready.BUNDLE:
            shutil.copyfile(CHECKS.parent / ready.RELEASE / name, release / name)
        self.protocol = self.root / "protocol/search-v1.json"
        self.protocol.parent.mkdir()
        shutil.copyfile(CHECKS.parent / "protocol/search-v1.json", self.protocol)
        self.credentials = self.root / "strategylab_dev.dpapi"
        self.credentials.write_bytes(b"must-not-be-read")
        self.marker = self.root / "nightly.local.json"
        self.marker.write_bytes(MARKER)
        self.lock = self.root / "strategylab_dev.queue.local.lock"
        self.enterContext(patch.object(ready, "ROOT", self.root))
        self.host = self.enterContext(patch.object(ready, "environment", return_value=GOOD))
        self.location = self.enterContext(patch.object(ready, "saved_data", return_value=None))

    def invoke(self, status="BLOCKED", *, version=None, **facts):
        def files():
            return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        before = files()
        self.host.return_value = dict(GOOD, **facts)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ready.main(["--dataset", version or self.version])
        self.assertEqual(before, files())
        raw = buf.getvalue()
        self.assertNotIn("must-not-be-read", raw)
        self.assertNotIn(self.root.name, raw)
        self.assertNotIn(version or self.version, raw)
        self.assertNotIn("private", raw)
        result = json.loads(raw)
        self.assertEqual(result["status"], status, result)
        self.assertEqual(code, int(status != "CHECKS_PASSED"))
        self.assertIs(result["accepted"], False)
        return result

    def test_registration_is_independent_of_launch_and_evidence(self):
        report = self.invoke("CHECKS_PASSED")
        self.assertFalse(report["databaseChecked"])
        self.assertEqual(report["queue"], "NEW")
        self.assertFalse(self.lock.exists())
        for field in ready.SYSTEM:
            with self.subTest(field=field):
                self.assertFalse(self.invoke(**{field: False})["launch"][field])
        for log in ("DISABLED", "UNKNOWN"):
            self.assertTrue(all(self.invoke(eventLog=log)["launch"].values()))
        for task in ("UNKNOWN", "MISMATCH"):
            self.assertEqual(self.invoke(registration=task)["marker"], "UNKNOWN")
        for task in ("ABSENT", "DISABLED"):
            self.assertEqual(self.invoke(registration=task)["marker"], "STALE")
        self.marker.unlink()
        self.assertEqual(self.invoke()["marker"], "MISSING")
        for task in ("ABSENT", "DISABLED"):
            self.assertEqual(self.invoke("NOT_SCHEDULED", registration=task)["marker"], "CONSISTENT")
        for raw in (b"{", b'{"time":"03:00","zone":"Asia/Novosibirsk"}',
                    MARKER.replace(b"{", b'{"time":"02:00",')):
            self.marker.write_bytes(raw)
            self.assertEqual(self.invoke()["marker"], "INVALID")

    def test_cannot_start_diagnostic_children_with_bad_terminal_temp(self):
        with (patch.object(ready, "diagnostic_temp", return_value=False),
              patch.object(ready.subprocess, "run", side_effect=AssertionError)):
            report = self.invoke()
            self.assertFalse(report["launch"]["diagnosticTemp"])
            self.assertIsNone(report["launch"]["workerTemp"])
            self.assertEqual(report["host"], "UNAVAILABLE")
            self.assertEqual(report["snapshot"], "PROBE_UNAVAILABLE")
            self.host.assert_not_called()
            self.location.assert_not_called()
            self.assertEqual(ready.queue_inputs(self.root, self.data, self.version), "PROBE_UNAVAILABLE")

    def test_saved_temp_does_not_inherit_a_good_terminal_result(self):
        report = self.invoke(workerTemp=False)
        self.assertTrue(report["launch"]["diagnosticTemp"])
        self.assertFalse(report["launch"]["workerTemp"])
        self.assertEqual(report["snapshot"], "VERIFIED")
        self.marker.unlink()
        self.assertEqual(self.invoke(registration="ABSENT", workerTemp=False)["host"], "CHECKED")
        self.invoke("NOT_SCHEDULED", registration="ABSENT")

    def test_receipt_requires_a_directory_chain_but_never_creates_it(self):
        origin = self.root / "runs" / "night-origin"
        leaf = origin / "strategylab_dev"
        self.assertEqual(self.invoke("CHECKS_PASSED")["originDirectory"], "NEW")
        self.assertFalse(origin.exists())
        origin.write_bytes(b"private")
        self.assertEqual(self.invoke()["originDirectory"], "INVALID")
        origin.unlink()
        origin.mkdir()
        leaf.write_bytes(b"private")
        self.assertEqual(self.invoke()["originDirectory"], "INVALID")
        leaf.unlink()
        leaf.mkdir()
        self.assertEqual(self.invoke("CHECKS_PASSED")["originDirectory"], "PRESENT")

    def test_unreadable_receipt_directory_blocks_an_otherwise_ready_host(self):
        target = self.root / "runs" / "night-origin"
        target.mkdir()
        original = Path.lstat

        def denied(path):
            if path == target:
                raise PermissionError("private")
            return original(path)

        with patch.object(Path, "lstat", denied):
            report = self.invoke("BLOCKED")
            self.assertEqual(report["originDirectory"], "UNKNOWN")
            self.assertEqual(report["registration"], "ENABLED")
            self.assertEqual(report["eventLog"], "READABLE")
            self.assertEqual(report["snapshot"], "VERIFIED")
            self.assertTrue(all(report["launch"].values()))
        self.assertEqual(self.invoke("CHECKS_PASSED")["originDirectory"], "NEW")

    def test_receipt_directory_cannot_be_blocked_or_redirected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runs").touch()
            self.assertEqual(ready.origin_directory(root), "INVALID")
            with patch.object(Path, "lstat", side_effect=PermissionError("private")):
                self.assertEqual(ready.origin_directory(root), "UNKNOWN")
            with patch.object(Path, "lstat") as probe:
                probe.return_value.st_mode = (self.root / "runs").stat().st_mode
                probe.return_value.st_file_attributes = ready.stat.FILE_ATTRIBUTE_REPARSE_POINT
                self.assertEqual(ready.origin_directory(root), "INVALID")
                probe.assert_called_once()

    def test_protocol_must_match_the_worker_before_scheduling(self):
        self.assertTrue(self.invoke("CHECKS_PASSED")["launch"]["protocol"])
        self.protocol.write_bytes(self.protocol.read_bytes() + b"\n")
        self.assertFalse(self.invoke()["launch"]["protocol"])
        self.protocol.unlink()
        self.assertFalse(self.invoke(registration="ABSENT")["launch"]["protocol"])

    def test_stopped_queue_and_unusable_credential_file(self):
        self.lock.write_bytes(b"1")
        self.assertEqual(self.invoke()["queue"], "STOPPED")
        self.lock.write_bytes(b"")
        self.assertEqual(self.invoke("CHECKS_PASSED")["queue"], "OPEN")
        self.credentials.write_bytes(b"")
        self.assertFalse(self.invoke()["launch"]["credentialFile"])
        self.credentials.unlink()
        self.assertFalse(self.invoke()["launch"]["credentialFile"])

    def test_empty_shared_queue_is_unavailable(self):
        other = self.root / "strategylab_test.queue.local.lock"
        other.touch()
        self.lock.hardlink_to(other)
        self.assertEqual(self.invoke()["queue"], "UNKNOWN")
        other.unlink()
        self.assertEqual(self.invoke("CHECKS_PASSED")["queue"], "OPEN")

    def test_snapshot_is_pinned_before_loading_and_resolved_from_checkout(self):
        config = self.root / "history.local.json"
        config.write_bytes(b'{"root":"runs/history"}')
        with patch.dict("os.environ", STRATEGYLAB_DATA="terminal-only"):
            self.assertEqual(self.invoke("CHECKS_PASSED")["snapshot"], "VERIFIED")
        config.write_bytes(b'not valid')
        self.assertEqual(self.invoke()["snapshot"], "UNAVAILABLE")
        self.location.return_value = str(self.data)
        self.assertEqual(self.invoke("CHECKS_PASSED")["snapshot"], "VERIFIED")
        with patch.object(ready, "queue_inputs", side_effect=AssertionError):
            self.assertEqual(self.invoke(version="0" * 64)["snapshot"], "WRONG_VERSION")
        with patch.object(ready, "latest", side_effect=[self.version, "0" * 64]):
            self.assertEqual(self.invoke()["snapshot"], "WRONG_VERSION")
        (self.data / "SYNTHETIC-DEMO.txt").touch()
        self.assertEqual(self.invoke()["snapshot"], "DEMO")
        next((self.data / "snapshots").glob("*/bars.csv")).write_bytes(b"changed")
        self.assertEqual(self.invoke()["snapshot"], "QUEUE_REJECTED")

    def test_queue_success_does_not_skip_python_bar_checks(self):
        # Force the CSV reader to reject validly hashed input after .NET has
        # finished checking the snapshot. Still return one diagnostic.
        self.addCleanup(csv.field_size_limit, csv.field_size_limit(4))
        self.assertEqual(self.invoke()["snapshot"], "UNAVAILABLE")

    def test_manifest_and_archive_demo_flags_survive_removal_of_folder_marker(self):
        release = self.data / "versions" / self.version
        for flag in ("manifest", "archive"):
            manifest = json.loads((release / "manifest.json").read_bytes())
            if flag == "manifest":
                manifest["demo"] = True
            else:
                manifest["series"]["BTC/USDT"]["pages"][-1]["demo"] = True
            body = vision.encode(manifest)
            version = vision.sha(body)
            copy = release.parent / version
            copy.mkdir()
            (copy / "manifest.json").write_bytes(body)
            shutil.copyfile(release / "quality.json", copy / "quality.json")
            (self.data / "latest").write_text(version, encoding="ascii")
            self.assertFalse((self.data / "SYNTHETIC-DEMO.txt").exists())
            with self.subTest(flag=flag):
                self.assertEqual(self.invoke(version=version)["snapshot"], "DEMO")

    def test_release_requires_all_four_files_and_a_working_probe(self):
        for name in ready.BUNDLE:
            path = self.root / ready.RELEASE / name
            original = path.read_bytes()
            with self.subTest(name=name):
                path.unlink()
                with patch.object(ready.subprocess, "run", side_effect=AssertionError):
                    self.assertFalse(self.invoke()["launch"]["release"])
                    path.touch()
                    self.assertEqual(self.invoke()["snapshot"], "PROBE_UNAVAILABLE")
                path.write_bytes(original)
        (self.root / ready.RELEASE / "StrategyLab.Web.runtimeconfig.json").write_bytes(b"{")
        self.assertEqual(self.invoke()["snapshot"], "PROBE_UNAVAILABLE")

    def test_queue_rejects_bad_row_count_even_with_new_pin_and_matching_hashes(self):
        release = self.data / "versions" / self.version
        manifest = json.loads((release / "manifest.json").read_bytes())
        quality = json.loads((release / "quality.json").read_bytes())
        quality["BTC/USDT"]["rows"] -= 1
        report = vision.encode(quality)
        manifest["quality_sha256"] = vision.sha(report)
        body = vision.encode(manifest)
        version = vision.sha(body)
        copy = release.parent / version
        copy.mkdir()
        (copy / "manifest.json").write_bytes(body)
        (copy / "quality.json").write_bytes(report)
        (self.data / "latest").write_text(version, encoding="ascii")
        # Python alone checks the file hash but not this declaration. The
        # actual queue refuses it before the worker gets to see the data.
        self.assertEqual(len(dataset.read_dataset(self.data, version)), 2)
        with patch.object(ready, "read_dataset", side_effect=AssertionError):
            self.assertEqual(self.invoke(version=version)["snapshot"], "QUEUE_REJECTED")
        self.assertFalse(self.lock.exists())

    def test_unavailable_or_ambiguous_probe_cannot_confirm_readiness(self):
        ok = b"NIGHT_INPUTS_OK\n"
        with (patch.dict("os.environ", STRATEGYLAB_PASSWORD="private", STRATEGYLAB_DATA="terminal"),
              patch.object(ready.subprocess, "run") as run):
            for status, out, err in [(0, b"", b""), (0, ok * 2, b""), (0, ok, b"private"),
                                     (1, ok, b""), (3, b"", b"old version")]:
                run.return_value = subprocess.CompletedProcess([], status, out, err)
                self.assertEqual(self.invoke()["snapshot"], "PROBE_UNAVAILABLE")
            run.side_effect = subprocess.TimeoutExpired("private", 45)
            self.assertEqual(self.invoke()["snapshot"], "PROBE_UNAVAILABLE")
            self.assertEqual(run.call_args.args[0][-3:], ["--queue", "check-inputs", self.version])
            env = run.call_args.kwargs["env"]
            self.assertNotIn("STRATEGYLAB_PASSWORD", env)
            self.assertEqual(env["STRATEGYLAB_DATA"], str(self.data))
        with patch.object(ready.shutil, "which", return_value=None):
            self.assertEqual(self.invoke()["snapshot"], "PROBE_UNAVAILABLE")

    def test_missing_host_and_invalid_id_fail_closed(self):
        self.invoke("INVALID_ID", version="short")
        self.host.assert_not_called()
        for error in (OSError("private"), subprocess.TimeoutExpired("private", 45), ValueError("private")):
            self.host.side_effect = error
            report = self.invoke()
            self.assertEqual(report["host"], "UNAVAILABLE")
            self.assertEqual(report["registration"], "UNKNOWN")
            self.assertIsNone(report["launch"]["launcher"])
            self.assertEqual(report["snapshot"], "VERIFIED")

    def test_invalid_facts_never_count_as_success(self):
        encode = vision.encode
        self.assertEqual(ready.parse_host(encode(GOOD)), GOOD)
        old = {key: value for key, value in GOOD.items() if key != "workerTemp"}
        for raw in (b'{}', encode(old), encode(dict(GOOD, workerTemp="true")),
                    encode(dict(GOOD, timeZone=1)), encode(dict(GOOD, launcher="true")),
                    encode(dict(GOOD, eventLog="yes")), encode(dict(GOOD, registration="OTHER")),
                    encode(dict(GOOD, path="private")), b'{"launcher":false,' + encode(GOOD)[1:]):
            with self.assertRaises(ValueError):
                ready.parse_host(raw)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.exe = self.root / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.exe.parent.mkdir(parents=True)
        for file in (self.exe, self.root / "Start-Lab.ps1", self.root / "Set-NightSchedule.ps1"):
            file.write_bytes(b"private")
        self.enterContext(patch.object(ready, "ROOT", self.root))
        self.enterContext(patch.object(sys, "platform", "win32"))
        self.enterContext(patch.dict(ready.os.environ, SystemRoot=str(self.root),
                                      STRATEGYLAB_DATA="private", PSModulePath="private"))
        self.temp = self.enterContext(patch.object(ready, "diagnostic_temp", return_value=True))
        self.enterContext(patch.object(shutil, "which", return_value="pwsh.exe"))
        for name in ("environment", "snapshot", "queue", "marker", "check"):
            self.enterContext(patch.object(ready, name, side_effect=AssertionError))
        self.run = self.enterContext(patch.object(subprocess, "run"))

    def invoke(self, reason, policy=None):
        output = io.StringIO()
        with redirect_stdout(output):
            code = ready.main(["--launcher-only"])
        self.assertEqual(code, int(reason is not None))
        self.assertEqual(json.loads(output.getvalue()), dict(
            status="LAUNCHER_UNAVAILABLE" if reason else "LAUNCHER_OK",
            reason=reason, executionPolicy=policy, databaseChecked=False, accepted=False))

    def test_exactly_one_mode_is_required_before_any_probe(self):
        for args in ([], ["--launcher-only", "--dataset", "a" * 64],
                     ["--dataset", "a" * 64, "--launcher-only"]):
            with self.subTest(args=args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    ready.main(args)
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("--launcher-only", err.getvalue())
                self.assertIn("--dataset", err.getvalue())
        self.temp.assert_not_called()
        self.run.assert_not_called()

    def test_only_stock_check_can_confirm_the_launcher(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, b"STRATEGYLAB_LAUNCHER_OK\r\n", b"")
        self.invoke(None)
        self.run.assert_called_once()
        args, kwargs = self.run.call_args
        self.assertEqual(args[0], ["pwsh.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                                   str(self.root / "Set-NightSchedule.ps1"), "-Action", "CheckLauncher"])
        self.assertNotIn("STRATEGYLAB_DATA", kwargs["env"])
        self.assertEqual(kwargs["cwd"], self.root)
        self.assertGreater(kwargs["timeout"], 0)

    def test_success_without_pwsh_needs_no_policy_query(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, b"STRATEGYLAB_LAUNCHER_OK\r\n", b"")
        with patch.object(shutil, "which", return_value=None):
            self.invoke(None)
        self.run.assert_called_once()
        args, kwargs = self.run.call_args
        self.assertEqual(args[0], [str(self.exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                                   str(self.root / "Set-NightSchedule.ps1"), "-Action", "CheckLauncher"])
        self.assertNotIn("PSMODULEPATH", {k.upper() for k in kwargs["env"]})
        self.assertEqual(ready.os.environ["PSModulePath"], "private")

    def test_without_pwsh_only_the_task_interpreter_is_used(self):
        with patch.object(shutil, "which", return_value=None):
            self.run.side_effect = [subprocess.CompletedProcess([], 1, b"", b"private"),
                                    subprocess.CompletedProcess([], 0, b"RemoteSigned\r\n", b"")]
            self.invoke("CHECK_FAILED", "RemoteSigned")
        self.assertEqual([call.args[0][0] for call in self.run.call_args_list], [str(self.exe)] * 2)
        self.assertEqual(self.run.call_args_list[0].args[0][-2:], ["-Action", "CheckLauncher"])

    def test_failed_probe_can_report_policy_but_never_infer_success(self):
        ack = b"STRATEGYLAB_LAUNCHER_OK\n"
        for code, out, err in ((1, ack, b""), (0, ack, b"private"), (0, b"", ack),
                               (0, ack * 2, b""), (0, b"private", b"")):
            with self.subTest(code=code, out=out):
                self.run.side_effect = [subprocess.CompletedProcess([], code, out, err),
                                        subprocess.CompletedProcess([], 0, b"Restricted\r\n", b"")]
                self.invoke("CHECK_FAILED", "Restricted")
                self.assertNotIn("PSMODULEPATH", {k.upper() for k in self.run.call_args.kwargs["env"]})
                self.assertEqual(ready.os.environ["PSModulePath"], "private")
                self.assertEqual(self.run.call_args.args[0], [str(self.exe), "-NoLogo", "-NoProfile",
                                                             "-NonInteractive", "-Command", "Get-ExecutionPolicy"])

    def test_untrusted_or_unavailable_policy_is_never_printed(self):
        for result in (subprocess.CompletedProcess([], 0, b"private", b""),
                       subprocess.CompletedProcess([], 0, b"Restricted\nprivate", b""),
                       subprocess.CompletedProcess([], 1, b"Restricted", b""),
                       subprocess.CompletedProcess([], 0, b"RemoteSigned", b"private"),
                       subprocess.TimeoutExpired("private", 15), PermissionError("private")):
            self.run.side_effect = [subprocess.CompletedProcess([], 1, b"", b"private"), result]
            self.invoke("CHECK_FAILED")

    def test_missing_host_bad_temp_or_missing_script_do_not_start_children(self):
        self.temp.return_value = False
        self.invoke("DIAGNOSTIC_TEMP")
        self.temp.return_value = True
        self.exe.unlink()
        self.invoke("POWERSHELL_MISSING")
        self.exe.write_bytes(b"private")
        (self.root / "Start-Lab.ps1").unlink()
        self.invoke("SCRIPT_MISSING")
        (self.root / "Start-Lab.ps1").mkdir()
        self.invoke("INVALID_FILE")
        self.run.assert_not_called()

    def test_probe_errors_and_non_windows_are_not_policy_denials(self):
        for exc, reason in ((PermissionError("private"), "ACCESS_DENIED"),
                            (FileNotFoundError("private"), "HOST_UNAVAILABLE"),
                            (subprocess.TimeoutExpired("private", 15), "TIMEOUT")):
            self.run.side_effect = exc
            self.invoke(reason)
        self.run.reset_mock()
        with patch.object(sys, "platform", "linux"):
            self.invoke("WINDOWS_REQUIRED")
        self.run.assert_not_called()


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is unavailable")
class WindowsInputsTests(unittest.TestCase):
    def test_python_probe_requires_windows_cpython_311_and_64_bit_pointers(self):
        # Exercise the real -c invocation with legacy PowerShell argument handling.
        # Import the native packages before simulating another interpreter.
        source = (CHECKS / "night_environment.ps1").read_text(encoding="utf-8")
        probe = source[source.index("function Get-LabNightPython"):source.index("$facts = @{}")]
        probe = probe.replace("Join-Path $root '.venv/Scripts/python.exe'", "$interpreter")
        probe = probe.replace("$reply = & $python", "$test = $stub + $test\n    $reply = & $python")
        script = "param($interpreter)\n$PSNativeCommandArgumentPassing = 'Legacy'\n" + probe
        script += "foreach ($stub in $args) { Get-LabNightPython }\n"
        base = ("import sys,struct,numpy,pandas; sys.platform='win32'; sys.version_info=(3,11); "
                "sys.implementation.name='cpython'; struct.calcsize=lambda fmt:8; ")
        cases = ("", "struct.calcsize=lambda fmt:4; ", "sys.platform='linux'; ",
                 "sys.implementation.name='pypy'; ", "sys.version_info=(3,12); ",
                 "sys.modules['pandas']=None; ")
        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp) / "probe.ps1"
            runner.write_text(script, encoding="ascii")
            proc = subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive",
                                   "-File", str(runner), sys.executable, *(base + case for case in cases)],
                                  cwd=tmp, capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
            self.assertEqual(proc.stdout.splitlines(), [b"True"] + [b"False"] * (len(cases) - 1))

    def test_denied_queries_are_not_missing_tasks_or_empty_logs(self):
        # Replace OS inputs in a temporary copy. Avoid the host's PATH and real scheduler.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = root / "checks"
            checks.mkdir()
            source = (CHECKS / "night_environment.ps1").read_text(encoding="utf-8")
            replacements = [
                ("[Security.Principal.WindowsIdentity]::GetCurrent()",
                 r"@{Name='LAB\operator';User=@{Value='S-1-5-21-123'}}"),
                ("[Environment]::GetEnvironmentVariable('PATH','Machine')", "'machine'"),
                ("[Environment]::GetEnvironmentVariable('PATH','User')", "'user'"),
            ]
            for old, new in replacements:
                self.assertEqual(source.count(old), 1)
                source = source.replace(old, new)
            (checks / "night_environment.ps1").write_text(source, encoding="utf-8")
            shutil.copyfile(CHECKS / "night_contract.ps1", checks / "night_contract.ps1")
            (checks / "night_temp.ps1").write_text(
                "function Test-LabNightTemp { param([switch] $Saved)\n"
                "if (!$Saved) { exit 96 }\nif ($case -eq 'denied') { throw 'private' }\n"
                "return $case -ne 'wrong' }\n", encoding="ascii")
            (root / "Set-NightSchedule.ps1").write_text(
                "param($Action)\nif ($Action -cne 'CheckLauncher') {exit 99}\n"
                "if ($probe -eq 'ok') { 'STRATEGYLAB_LAUNCHER_OK' } else { throw 'unavailable' }",
                encoding="ascii")
            script = r"""
$ErrorActionPreference = 'Stop'
$env:SystemRoot = $PWD.Path
$oldPath = $env:PATH
$exe = Join-Path $PWD 'System32\WindowsPowerShell\v1.0\powershell.exe'
$action = @{Execute=$exe;WorkingDirectory=$PWD.Path;Arguments=(
    '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' +
    (Join-Path $PWD 'Start-Lab.ps1') + '" -Nightly')}
$owner = @{UserId='LAB\operator';LogonType='Interactive';RunLevel='Limited'}
$trigger = @{CimClass=@{CimClassName='MSFT_TaskDailyTrigger'};Enabled=$true;DaysInterval=1
    StartBoundary='2021-01-01T02:00:00+07:00'}
$settings = @{Enabled=$true;StartWhenAvailable=$true;MultipleInstances='IgnoreNew'
    ExecutionTimeLimit='PT40M';RestartCount=2;RestartInterval='PT15M'
    RunOnlyIfIdle=$false;RunOnlyIfNetworkAvailable=$false}
$task = @{TaskName='StrategyLab-Nightly';TaskPath='\';State='Ready';Actions=@($action)
    Principal=$owner;Triggers=@($trigger);Settings=$settings}
function Get-ScheduledTask {
    param($TaskPath, $ErrorAction)
    if ($case -eq 'denied') {throw 'private'}
    if ($case -ne 'absent') {return $task}
}
function Get-WinEvent {
    param($ListLog, $LogName, $MaxEvents, $ErrorAction)
    if ($ListLog) {return @{IsEnabled=($case -ne 'disabled')}}
    if ($case -eq 'denied') {throw 'private'}
    if ($MaxEvents -ne 1) {throw 'unexpected read'}
    'private event'
}
function Get-TimeZone { @{Id='N. Central Asia Standard Time'} }
function Get-Command {
    param($Name,$CommandType)
    if ($env:PATH -ne 'machine;user') {exit 98}
    throw 'not installed'
}
foreach ($case in 'ready','absent','disabled','denied','future','wrong') {
    $probe = if ($case -eq 'denied') {'error'} else {'ok'}
    $task.State = if ($case -eq 'disabled') {'Disabled'} else {'Ready'}
    $settings.Enabled = $case -ne 'disabled'
    $trigger.StartBoundary = if ($case -eq 'future') {'2999-01-01T02:00:00'} else {'2021-01-01T02:00:00+07:00'}
    if ($case -eq 'wrong') {$action.Execute='other.exe'}
    & ./checks/night_environment.ps1
    if ($env:PATH -ne $oldPath) {exit 97}
}
"""
            runner = root / "simulate.ps1"
            runner.write_text(script, encoding="ascii")
            proc = subprocess.run([shutil.which("pwsh"), "-NoLogo", "-NoProfile", "-NonInteractive",
                                   "-File", str(runner)], cwd=root, capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
            self.assertNotIn(b"private", proc.stdout)
            replies = [ready.parse_host(line) for line in proc.stdout.splitlines()]
            self.assertEqual([x["registration"] for x in replies],
                             ["ENABLED", "ABSENT", "DISABLED", "UNKNOWN", "MISMATCH", "MISMATCH"])
            self.assertEqual([x["eventLog"] for x in replies],
                             ["READABLE", "READABLE", "DISABLED", "UNKNOWN", "READABLE", "READABLE"])
            self.assertEqual([x["launcher"] for x in replies], [True, True, True, False, True, True])
            self.assertEqual([x["workerTemp"] for x in replies], [True, True, True, False, True, False])
            self.assertTrue(all(not x["runtime"] and not x["python"] for x in replies))
            self.assertFalse((root / "nightly.local.json").exists())
