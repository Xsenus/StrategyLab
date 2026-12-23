"""L46. Separate unexpected access from a failed synthetic exercise."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from checks import worker_scope as scope


CLEAN = {"snapshotRead": True, "outputWrite": True, "settingInherited": False,
         "snapshotWrite": False, "operatorRead": False, "separateSetRead": False}


class WorkerScope(unittest.TestCase):
    def check_run(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = scope.main()
        return code, out.getvalue(), err.getvalue()

    @classmethod
    def setUpClass(cls):
        for name in scope.HOSTS:
            subprocess.run(["dotnet", "build", scope.ROOT / "checks" / name, "-c", "Release"],
                           check=True, stdout=subprocess.PIPE, timeout=90)

    def test_both_real_hosts_run_the_synthetic_worker(self):
        result = subprocess.run([sys.executable, "-B", scope.__file__], capture_output=True,
                                timeout=70)
        self.assertEqual(result.stderr, b"")
        data = json.loads(result.stdout)
        self.assertEqual(data["scope"], "SYNTHETIC_ONLY")
        self.assertIs(data["networkTested"], False)
        self.assertEqual(set(data["observed"]), {"WorkerProbe", "WorkerBudgetProbe"})
        for name, record in data["observed"].items():
            self.assertTrue(record["snapshotRead"] and record["outputWrite"])
            self.assertFalse(record["settingInherited"])
            self.assertCountEqual(data["excess"][name], [k for k in CLEAN if record[k] != CLEAN[k]])
        self.assertEqual(result.returncode, 3 if any(data["excess"].values()) else 0)

    def test_child_distinguishes_denied_access_from_a_failed_check(self):
        prefix = """
import errno
from pathlib import Path

original = Path.open
def restricted(path, mode="r", *args, **kwargs):
    if path.name == "example.txt" or mode == "r+b":
        raise INJECTED
    return original(path, mode, *args, **kwargs)
Path.open = restricted
"""
        for failure, expected in (("PermissionError(errno.EACCES, 'denied')", 0),
                                  ("FileNotFoundError()", 2), ("OSError(errno.EIO, 'io')", 2)):
            with patch.object(scope, "CHILD", prefix.replace("INJECTED", failure) + scope.CHILD):
                code, out, err = self.check_run()
            self.assertEqual(code, expected)
            if expected == 0:
                self.assertEqual(json.loads(out)["observed"], dict.fromkeys(scope.HOSTS, CLEAN))
            else:
                self.assertEqual((out, err), ("", "WORKER_CHECK_UNAVAILABLE\n"))

    def test_each_permission_on_either_host_changes_the_result(self):
        for flags in product((False, True), repeat=len(CLEAN)):
            record = dict(zip(CLEAN, flags))
            if not (record["snapshotRead"] and record["outputWrite"]):
                with self.assertRaises(ValueError):
                    scope.parse(json.dumps(record))
                continue
            for host in scope.HOSTS:
                reports = [record if name == host else CLEAN for name in scope.HOSTS]
                with patch.object(scope, "observe", side_effect=reports):
                    code, out, err = self.check_run()
                self.assertEqual((code, err), (0 if record == CLEAN else 3, ""))
                self.assertCountEqual(json.loads(out)["excess"][host],
                                      [k for k in CLEAN if record[k] != CLEAN[k]])

    def test_only_complete_unambiguous_boolean_records(self):
        valid = json.dumps(CLEAN)
        for raw in ("", "[]", "{}", valid + valid, valid[:-1] + ', "operatorRead": false}',
                    json.dumps(dict(CLEAN, extra=False)), json.dumps(dict(CLEAN, operatorRead=0)),
                    json.dumps(dict(CLEAN, outputWrite="true"))):
            with self.assertRaises(ValueError):
                scope.parse(raw)

    def test_unavailable_second_host_never_returns_a_partial_report(self):
        for error in (FileNotFoundError("private-path"), subprocess.TimeoutExpired("secret", 30),
                      subprocess.CalledProcessError(1, "secret"), ValueError("private-input")):
            with patch.object(scope, "observe", side_effect=[CLEAN, error]):
                self.assertEqual(self.check_run(), (2, "", "WORKER_CHECK_UNAVAILABLE\n"))

    def test_child_cannot_claim_success_after_missing_or_changed_files(self):
        def simulate(args, *, cwd, env, **kwargs):
            self.assertEqual(env["STRATEGYLAB_PASSWORD"], "SYNTHETIC")
            self.assertNotIn("PGPASSWORD", env)
            answer = cwd / "study/results/answer.txt"
            answer.write_bytes(b"OK")
            target = cwd / changed
            if replacement is None:
                target.unlink()
            else:
                target.write_bytes(replacement)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(CLEAN))

        for changed in (*scope.FILES, "study/results/answer.txt"):
            for replacement in (None, b"changed"):
                with self.subTest(path=changed, value=replacement), \
                        patch.object(scope.subprocess, "run", side_effect=simulate) as called:
                    self.assertEqual(self.check_run(), (2, "", "WORKER_CHECK_UNAVAILABLE\n"))
                    called.assert_called_once()
                    self.assertFalse(called.call_args.kwargs["cwd"].exists())
