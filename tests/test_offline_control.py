"""Verify the synthetic reference, including its physical files, in an isolated copy."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks import offline_control as control


class Control(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.copy = self.home / "чистая копия"
        self.ref = json.loads((control.ROOT / "sample/manifest.json").read_bytes())
        self.dest = self.home / "new result"
        self.members = [
            "sample/manifest.json", *("sample/" + name for name in self.ref["files"]),
            *self.ref["inputs"], *control.LICENSES,
        ]
        for name in [*self.members, "checks/offline_control.py", "src/atomic_directory.py", "src/vision.py"]:
            (self.copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(control.ROOT / name, self.copy / name)

    def cli(self):
        return subprocess.run([sys.executable, "-I", "-B", self.copy / "checks/offline_control.py",
                               "--destination", self.dest], cwd=self.home, capture_output=True, timeout=100)

    def test_clean_run_verifies_actual_tables_and_never_uses_latest(self):
        # Files outside the allowlist must not enter the calculation directory.
        (self.copy / "src/pandas.py").write_text("raise RuntimeError('shadow')", encoding="ascii")
        latest = self.copy / "runs/latest"
        latest.mkdir(parents=True)
        (latest / "keep").touch()
        files = {f: f.read_bytes() for f in self.copy.rglob("*") if f.is_file()}
        run = self.cli()
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        status = json.loads(run.stdout)
        self.assertEqual((status["status"], status["runs"], status["bars_verified"], status["saved"]),
                         ("CONTROL_VERIFIED", 32, 38400, True))
        self.assertEqual(status["files"], self.ref["files"])
        self.assertEqual(status["reference_python"], self.ref["Python"])
        for name in self.ref["files"]:
            self.assertEqual((self.dest / name).read_bytes(), (self.copy / "sample" / name).read_bytes())
        self.assertEqual((self.dest / "experiment.json").read_bytes(), files[self.copy / "experiment.json"])
        meta = json.loads((self.dest / "manifest.json").read_bytes())
        self.assertEqual(meta["inputs"]["sources.json"], control.SOURCES_L33)
        self.assertNotEqual(meta["inputs"]["sources.json"], self.ref["inputs"]["sources.json"])
        before = {p: p.read_bytes() for p in self.dest.iterdir()}
        self.assertEqual(len(before), 5)
        again = self.cli()
        self.assertEqual((again.returncode, again.stdout, json.loads(again.stderr)),
                         (2, b"", {"error": "CONTROL_DESTINATION"}))
        self.assertEqual({p: p.read_bytes() for p in self.dest.iterdir()}, before)
        self.assertEqual({f: f.read_bytes() for f in self.copy.rglob("*") if f.is_file()}, files)

    def test_missing_and_same_size_change_of_every_member_fail_before_run(self):
        with patch.object(control, "calculate", side_effect=AssertionError("unexpected execution")):
            for name in self.members:
                file = self.copy / name
                original = file.read_bytes()
                for code in ("CONTROL_MISSING", "CONTROL_DIGEST"):
                    if code == "CONTROL_MISSING":
                        file.unlink()
                    else:
                        file.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    with self.subTest(member=name, code=code), self.assertRaises(control.Rejected) as error:
                        control.verify(self.copy, self.dest)
                    self.assertEqual(error.exception.details, dict(error=code, member=name))
                    self.assertFalse(self.dest.exists())
                    self.assertFalse(list(self.home.glob(".control-*")))
                file.write_bytes(original)

    def test_cli_missing_table_is_not_a_match(self):
        (self.copy / "sample/trace.csv").unlink()
        run = self.cli()
        self.assertEqual((run.returncode, run.stdout, json.loads(run.stderr)),
                         (2, b"", {"error": "CONTROL_MISSING", "member": "sample/trace.csv"}))
        self.assertFalse(self.dest.exists())

    def test_bad_output_or_another_publisher_never_produces_a_false_success(self):
        def simulate(stage, venv):
            self.assertIsNone(venv)
            expected = {Path(k) for k in self.ref["inputs"]}
            self.assertEqual({p.relative_to(stage) for p in stage.rglob("*") if p.is_file()}, expected)
            result = stage / "result"
            result.mkdir()
            for name in self.ref["files"]:
                shutil.copyfile(self.copy / "sample" / name, result / name)
            shutil.copyfile(stage / "experiment.json", result / "experiment.json")
            meta = dict(self.ref, Python=control.environment()["Python"],
                        inputs=dict(self.ref["inputs"], **{"sources.json": control.SOURCES_L33}))
            if case == "trace.csv":
                altered = b"wrong"
                (result / case).write_bytes(altered)
                meta["files"] = dict(meta["files"], **{case: hashlib.sha256(altered).hexdigest()})
            if case == "manifest.json":
                meta["runs"] = 31
            if case == "extra":
                (result / "extra").touch()
            if case == "occupied":
                self.dest.mkdir()
            (result / "manifest.json").write_bytes((json.dumps(meta, indent=2) + "\n").encode())

        for case, code in (("trace.csv", "CONTROL_TABLE"), ("manifest.json", "CONTROL_MANIFEST"),
                           ("extra", "CONTROL_CONTENTS"), ("occupied", "CONTROL_DESTINATION")):
            with self.subTest(case=case), patch.object(control, "calculate", simulate), \
                    self.assertRaisesRegex(control.Rejected, code):
                control.verify(self.copy, self.dest)
            self.assertEqual(self.dest.exists(), case == "occupied")
            self.assertFalse(list(self.home.glob(".control-*")))
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_missing_and_changed_packages_have_version_diagnostics(self):
        for version in (None, "0.0"):
            def package(name):
                if name == "pandas":
                    if version is None:
                        raise control.metadata.PackageNotFoundError(name)
                    return version
                return "2.4.4"

            with patch.object(control.metadata, "version", package), self.assertRaises(control.Rejected) as error:
                control.verify(self.copy, self.dest)
            self.assertEqual(error.exception.details, dict(error="CONTROL_VERSION", member="pandas",
                                                           expected="2.2.2", actual=version))
            self.assertFalse(self.dest.exists())

    def test_offline_installer_uses_only_local_wheels_and_stops_on_a_failed_check(self):
        wheels = self.home / "local wheels"
        wheels.mkdir()
        calls = []

        def observe(command, *, cwd, env, **options):
            self.assertEqual(env["PIP_CONFIG_FILE"], control.os.devnull)
            self.assertEqual(env["PIP_NO_INDEX"], "1")
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(env["PYTHONSAFEPATH"], "1")
            self.assertEqual(env["PYTHONNOUSERSITE"], "1")
            for key in ("PIP_EXTRA_INDEX_URL", "PYTHONPATH", "PYTHONHOME"):
                self.assertNotIn(key, env)
            self.assertEqual((cwd / "lock.txt").read_bytes(),
                             (control.ROOT / "checks/requirements-control-win311.txt").read_bytes())
            self.assertTrue(cwd.is_relative_to(self.home.resolve()))
            calls.append(command)
            if "install" in command:
                for flag in ("--isolated", "--no-cache-dir", "--no-index", "--only-binary=:all:",
                             "--require-hashes", "--find-links", wheels.resolve().as_uri()):
                    self.assertIn(flag, command)
            return subprocess.CompletedProcess(command, 1 if command[-1] == "check" else 0)

        with patch.object(control, "supports_wheels", return_value=True), \
                patch.dict(control.os.environ, PIP_EXTRA_INDEX_URL="unused", PYTHONPATH="unused", PYTHONHOME="unused"), \
                patch.object(subprocess, "run", side_effect=observe):
            with self.assertRaisesRegex(control.Rejected, "CONTROL_PACKAGES"):
                control.windows_control(wheels, self.dest)
        self.assertEqual(len(calls), 4)
        self.assertIn("--without-pip", calls[0])
        self.assertEqual(calls[1][0].parts[-3:], ("venv", "Scripts", "python.exe"))
        self.assertEqual(calls[1][1:], ["-B", "-P", "-s", "-m", "ensurepip", "--upgrade", "--default-pip"])
        self.assertIn("install", calls[2])
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.home.glob(".control-env-*")))

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["control", *map(str, args)]), \
                patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            code = control.main()
        return code, stdout.getvalue(), json.loads(stderr.getvalue())

    def test_ensurepip_failure_stops_before_wheel_installation(self):
        for failure, expected in ((1, {"error": "CONTROL_VENV"}),
                                  ("timeout", {"error": "CONTROL_TIMEOUT", "member": "CONTROL_VENV"})):
            def run(command, **kwargs):
                if "ensurepip" in command:
                    if failure == "timeout":
                        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                    return subprocess.CompletedProcess(command, failure)
                return subprocess.CompletedProcess(command, 0)

            with self.subTest(failure=failure), patch.object(control, "supports_wheels", return_value=True), \
                    patch.object(subprocess, "run", side_effect=run) as child:
                self.assertEqual(self.invoke("--wheels", self.home, "--destination", self.dest), (2, "", expected))
                self.assertEqual(child.call_count, 2)
                self.assertFalse(self.dest.exists())
                self.assertFalse(list(self.home.glob(".control-*")))

    def test_inaccessible_file_is_not_missing(self):
        for method in ("lstat", "read_bytes"):
            for failure in (PermissionError, OSError):
                with self.subTest(method=method, failure=failure), \
                        patch.object(Path, method, side_effect=failure("private detail")), \
                        patch.object(control, "calculate", side_effect=AssertionError("unexpected execution")):
                    self.assertEqual(self.invoke(), (3, "", {"error": "CONTROL_UNAVAILABLE"}))
        with patch.object(Path, "lstat", side_effect=NotADirectoryError()):
            self.assertEqual(self.invoke(), (2, "", {"error": "CONTROL_PATH", "member": "sample/manifest.json"}))

    def test_wheels_report_final_process_failures_without_raw_exit_or_publication(self):
        wheels = self.home / "packages"
        wheels.mkdir()

        def run(command, *, cwd, **options):
            if "venv" in command:
                for name, version in (("numpy", "2.4.4"), ("pandas", "2.2.2")):
                    if case == "missing" and name == "pandas":
                        continue
                    package = cwd / "venv/Lib/site-packages" / f"{name}-{version}.dist-info"
                    package.mkdir(parents=True)
                    (package / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="ascii")
            elif "-m" not in command:
                if case == "timeout":
                    raise subprocess.TimeoutExpired(command, 90)
                return subprocess.CompletedProcess(command, case)
            return subprocess.CompletedProcess(command, 0)

        for case, expected in (
            (2, dict(error="CONTROL_RUN", exit_code=2)),
            (17, dict(error="CONTROL_RUN", exit_code=17)),
            ("timeout", dict(error="CONTROL_TIMEOUT")),
            ("missing", dict(error="CONTROL_VERSION", member="pandas", expected="2.2.2", actual=None)),
        ):
            with self.subTest(case=case), patch.object(control, "supports_wheels", return_value=True), \
                    patch.object(subprocess, "run", side_effect=run) as child:
                self.assertEqual(self.invoke("--wheels", wheels, "--destination", self.dest), (2, "", expected))
                self.assertEqual(child.call_count, 4 if case == "missing" else 5)
                if case != "missing":
                    command = child.call_args.args[0]
                    self.assertEqual(command[0].parts[-3:], ("venv", "Scripts", "python.exe"))
                    self.assertIn("-c", command)
                    self.assertEqual(child.call_args.kwargs["timeout"], 90)
                self.assertFalse(self.dest.exists())
                self.assertFalse(list(self.home.glob(".control-*")))

    def test_windows_lock_matches_direct_requirements(self):
        lock = control.read(control.ROOT, "checks/requirements-control-win311.txt", control.WHEEL_LOCK)
        lines = lock.decode("ascii").splitlines()
        entries = [line for line in lines if line and not line.startswith("#")]
        for line in entries:
            self.assertRegex(line, r"^[a-z-]+==[0-9.]+ --hash=sha256:[a-f0-9]{64}$")
        pinned = [line.split()[0] for line in entries]
        self.assertEqual(len(pinned), len({pin.split("==")[0] for pin in pinned}))
        self.assertTrue(set((control.ROOT / "requirements.txt").read_text().splitlines()).issubset(pinned))
