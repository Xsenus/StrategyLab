"""Synthetic recovery of Windows queue reports, including model-free exports."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_queued_model import NIGHT, QueueFixture, ROOT, dataset, response, vision
from search import calculation_key, compact, research_sources

sys.path.insert(0, str(ROOT / "checks"))
import recover_report as recovery  # noqa: E402
import recover_windows as isolated  # noqa: E402

SPEC = dict(NIGHT, day="2026-02-05")
PREVIOUS = ["BTC-sma-and-momentum-25"]


def report(version, enabled, queue=True):
    names = research_sources(enabled, False)
    if queue:
        names.extend(isolated.QUEUE_SOURCES)
    fingerprint = calculation_key(SPEC, version, PREVIOUS, names)
    return dict(dataset=version, protocol=recovery.PLAN_SHA, spec=SPEC, fingerprint=fingerprint,
                research=dict(model=enabled, previous=PREVIOUS))


def save(root, summary):
    data = compact(summary)
    digest = vision.sha(data)
    folder = root / "search" / digest
    folder.mkdir(parents=True)
    (folder / "summary.json").write_bytes(data)
    return digest


class RecoveryMode(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_select_by_exact_local_fingerprint_before_running_code(self):
        version = vision.sha(b"demo")
        for enabled in (False, True):
            for queued in (False, True):
                summary = report(version, enabled, queued)
                self.assertIs(isolated.queued(summary), queued)
                summary["research"]["model"] = not enabled
                with self.assertRaisesRegex(vision.DataError, "REPLAY_ENVIRONMENT_CHANGED"):
                    isolated.queued(summary)
        summary = report(version, False)
        summary["research"]["model"] = 0
        with self.assertRaisesRegex(vision.DataError, "RESTORE_CONTENTS"):
            isolated.queued(summary)
        with patch("search.np.__version__", "changed"):
            other = report(version, True)
        with self.assertRaisesRegex(vision.DataError, "REPLAY_ENVIRONMENT_CHANGED"):
            isolated.queued(other)

    def test_unavailable_host_wrong_code_and_wrong_digest_never_publish_or_fall_back(self):
        backup = self.home / "backup"
        with patch.object(vision.Client, "get", side_effect=response):
            version = dataset.sync(backup)
        summary = report(version, True)
        digest = save(backup, summary)
        destination = self.home / "restored"

        def inconsistent(stage, job):
            return save(stage, dict(job, rows=[]))

        with patch.object(recovery, "search", side_effect=AssertionError("direct model invocation")):
            with patch.object(isolated, "HOST", self.home / "absent"), \
                    self.assertRaisesRegex(vision.DataError, "REPLAY_HOST_REQUIRED"):
                recovery.restore(backup, digest, destination)
            with patch.object(isolated, "replay", side_effect=inconsistent), \
                    self.assertRaisesRegex(vision.DataError, "REPLAY_RESULT_CHANGED"):
                recovery.restore(backup, digest, destination)
            with patch("search.np.__version__", "changed"), \
                    patch.object(isolated, "replay", side_effect=AssertionError("unrecognized report")), \
                    self.assertRaisesRegex(vision.DataError, "REPLAY_ENVIRONMENT_CHANGED"):
                recovery.restore(backup, digest, destination)
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.home.glob(".restore-*")))

    def test_host_receives_no_credentials_or_report_and_rejects_noncanonical_output(self):
        manifest = report(vision.sha(b"demo"), True)
        env = dict(STRATEGYLAB_PASSWORD="TEST", STRATEGYLAB_DATABASE="unused", STRATEGYLAB_MODEL_PIPE="bad",
                   STRATEGYLAB_PYTHON="not-the-python-running-this-check", PYTHONPATH="untrusted")
        with patch.dict(os.environ, env), patch.object(sys, "platform", "win32"), \
                patch.object(isolated, "HOST", Path(__file__)), patch.object(isolated, "dotnet", return_value="dotnet"), \
                patch.object(isolated, "stage_code"), patch.object(subprocess, "run") as run:
            valid = b"a" * 64 + b"\r\n"
            run.return_value = subprocess.CompletedProcess([], 0, valid, b"")
            self.assertEqual(isolated.replay(self.home, manifest), "a" * 64)
            options = run.call_args.kwargs
            self.assertEqual(options["env"]["STRATEGYLAB_PYTHON"], sys.executable)
            self.assertFalse((set(env) - {"STRATEGYLAB_PYTHON"}) & options["env"].keys())
            self.assertEqual(json.loads(options["input"]),
                             dict(dataset=manifest["dataset"], spec=SPEC, previous=PREVIOUS))
            self.assertFalse(Path(options["cwd"]).exists())
            for code, output, error in ((3, valid, b""), (0, valid * 2, b""), (0, valid, b"warning"),
                                        (0, valid[:-2], b""), (0, b"\xff" * 64 + b"\r\n", b""), (0, b"", b"")):
                run.return_value = subprocess.CompletedProcess([], code, output, error)
                with self.assertRaisesRegex(vision.DataError, "REPLAY_ISOLATION_FAILED"):
                    isolated.replay(self.home, manifest)
            run.side_effect = subprocess.TimeoutExpired("host", 960)
            with self.assertRaisesRegex(vision.DataError, "REPLAY_ISOLATION_FAILED"):
                isolated.replay(self.home, manifest)


@unittest.skipUnless(sys.platform == "win32", "Requires Windows AppContainer")
class QueueRecovery(QueueFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        subprocess.run(["dotnet", "build", ROOT / "apps/StrategyLab.Web", "-c", "Release"],
                       check=True, stdout=subprocess.PIPE, timeout=90)

    def run_recovery(self, enabled):
        if not enabled:
            (self.home / "src/agents_lab.py").unlink()
        job = dict(spec=SPEC, dataset=self.version, previous=PREVIOUS)
        origin = self.run_host("research" if enabled else "research-controls", compact(job), timeout=330)
        self.assertEqual(origin.returncode, 0, origin.stderr)
        digest = origin.stdout.decode().splitlines()[-1]
        folder = Path("search") / digest
        expected = {p.name: p.read_bytes() for p in (self.data / folder).iterdir()}
        self.assertEqual(len(expected), 7 if enabled else 4)
        backup = self.home / "backup with spaces"
        for name in ("snapshots", "versions"):
            shutil.copytree(self.data / name, backup / name)
        (backup / folder).mkdir(parents=True)
        (backup / folder / "summary.json").write_bytes(expected["summary.json"])
        (backup / "latest").write_text("wrong", encoding="ascii")
        (backup / "agents_lab.py").write_text("raise AssertionError()", encoding="ascii")
        destination = self.home / "restored"
        with patch.object(recovery, "search", side_effect=AssertionError("direct model invocation")), \
                patch.object(vision.Client, "get", side_effect=AssertionError("network")):
            result = recovery.restore(backup, digest, destination)
        self.assertEqual((result["status"], result["digest"]), ("RESTORED", digest))
        self.assertEqual({p.name: p.read_bytes() for p in (destination / folder).iterdir()}, expected)
        self.assertEqual([p.name for p in (backup / folder).iterdir()], ["summary.json"])
        self.assertFalse(list(self.home.glob(".restore-*")))
        moved = destination.rename(self.home / "moved")
        self.assertEqual(recovery.verify_restored(moved, digest), dict(result, status="VERIFIED"))

    def test_missing_model_at_origin_with_installed_model_at_recovery(self):
        self.run_recovery(False)
        self.assertTrue((ROOT / "src/agents_lab.py").is_file())

    def test_model_and_exclusions_rebuild_every_byte(self):
        self.run_recovery(True)

    def test_recovery_checks_calendar_before_opening_the_snapshot(self):
        stage = self.home / ".restore-empty"
        stage.mkdir()
        args = [isolated.dotnet(), isolated.HOST, "--recover-research", stage]
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP") if k in os.environ}
        # A real leap day reaches the missing snapshot (3). Bad requests stop earlier (2).
        for change, expected in (({"day": "2020-02-29"}, 3), ({"day": "2026-02-29"}, 2),
                                 ({"day": "20260210"}, 2), ({"day": "2026-04-31"}, 2),
                                 ({"day": None}, 2), ({"step": "1"}, 2), ({"extra": True}, 2),
                                 ({"family": "all"}, 2)):
            with self.subTest(change=change):
                job = dict(spec=dict(SPEC, **change), dataset=self.version, previous=[])
                result = subprocess.run(args, cwd=self.home, env=env, input=compact(job),
                                        capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (expected, b"", b""))

    def test_request_limit_counts_bytes_and_rejects_before_end_of_input(self):
        # A valid request reaches the missing snapshot (3). Oversized input
        # must stop earlier (2), even when it would fit as decoded characters.
        stage = self.home / ".restore-empty"
        stage.mkdir()
        args = [isolated.dotnet(), isolated.HOST, "--recover-research", stage]
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP") if k in os.environ}
        limit = 512 * 1024
        job = dict(spec=SPEC, dataset=self.version, previous=["\u00e9" * 16])
        payload = json.dumps(job, ensure_ascii=False).encode("utf-8")
        for size in (limit - 1, limit, limit + 1, limit + 16):
            with self.subTest(size=size):
                data = payload.ljust(size, b" ")
                self.assertLessEqual(len(data.decode("utf-8")), limit)
                result = subprocess.run(args, cwd=self.home, env=env, input=data, capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (3 if size <= limit else 2, b"", b""))
        with subprocess.Popen(args, cwd=self.home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            try:
                process.stdin.write(b" " * (limit + 1))
                process.stdin.flush()
                self.assertEqual(process.wait(timeout=10), 2)
                self.assertEqual((process.stdout.read(), process.stderr.read()), (b"", b""))
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(list(stage.iterdir()), [])

    def test_zero_exit_with_digest_without_profile_handshakes_is_rejected(self):
        (self.home / "src/research_windows.py").write_text(
            'import sys\nsys.stdin.read()\nprint("0"*64)\n', encoding="ascii")
        stage = self.home / ".restore-test"
        for name in ("snapshots", "versions"):
            shutil.copytree(self.data / name, stage / name)
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP") if k in os.environ}
        env["STRATEGYLAB_PYTHON"] = sys.executable
        result = subprocess.run([isolated.dotnet(), isolated.HOST, "--recover-research", stage],
                                cwd=self.home, env=env, input=compact(dict(spec=SPEC, dataset=self.version,
                                                                         previous=PREVIOUS)),
                                capture_output=True, timeout=45)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (3, b"", b""))
        self.assertFalse((stage / "search").exists())
