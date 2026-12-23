"""Synthetic tests for the standalone Windows model boundary. No network or database."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
if sys.platform == "win32":
    sys.path.insert(0, str(SRC))
    import model_windows as model


@unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
class IsolatedModel(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.home)))
        self.profiles = []
        original_delete = model.delete_profile

        def remove(name):
            result = original_delete(name)
            self.profiles.append((name, result))
            return result

        self.enterContext(patch.object(model, "delete_profile", remove))

    def check_clean(self, count):
        self.assertEqual(len(self.profiles), count)
        self.assertEqual(len({name for name, result in self.profiles}), count)
        for name, result in self.profiles:
            self.assertEqual(result, 0)
            self.assertFalse((Path(os.environ["LOCALAPPDATA"]) / "Packages" / name).exists())
        self.assertEqual(list(self.home.glob("sl-model-*")), [])

    def use_fixture(self, script):
        entry = self.home / "model_windows.py"
        shutil.copyfile(model.__file__, entry)
        (self.home / "agents_lab.py").write_text(script, encoding="utf-8")
        self.enterContext(patch.object(model, "__file__", str(entry)))

    def test_normal_model_matches_direct_calls(self):
        import agents_lab
        from indicators import COMBOS
        from research import candidate
        from vision import SYMBOLS

        options = [candidate(s, f, n) for s in SYMBOLS for f in COMBOS for n in range(5, 121)]
        training = [dict(candidate("ETH/USDT", "sma", n), edge=1., stress=2., late=.1,
                         dd=0., holdDD=0., cycles=5) for n in range(10, 66)]
        for reference, isolated, args in (
            (agents_lab.propose, model.propose, (options, training, 733421, 3)),
            (agents_lab.critique, model.critique, (dict(training[0], net=1.), [1.] * 366, 733421)),
        ):
            self.assertEqual(isolated(*args), reference(*args))
        self.check_clean(2)

    def test_only_selected_fields_and_read_only_input(self):
        self.enterContext(patch.dict(os.environ, {"SL_TEST_CANARY": "synthetic"}))
        canary = self.home / "operator.txt"
        canary.write_bytes(b"synthetic")
        self.use_fixture(f"""
from pathlib import Path
import os, sys
def propose(options, training, seed, budget):
    blocked = []
    for path, mode in [(Path({str(canary)!r}), "rb"), (Path(__file__), "r+b")]:
        try:
            with path.open(mode):
                blocked.append(False)
        except PermissionError:
            blocked.append(True)
    try:
        os.write(sys.stdin.fileno(), b"x")
        blocked.append(False)
    except OSError:
        blocked.append(True)
    return [blocked, os.getenv("SL_TEST_CANARY"), options, training]
""")
        item = dict(id="synthetic", family="sma", period=10, symbol="ETH/USDT")
        row = dict(item, edge=1., stress=2., late=.1, dd=0., holdDD=0., cycles=5)
        answer = model.propose([dict(item, prices=[10])], [dict(row, proposal="unused")], 1, 3)
        self.assertEqual(answer, [[True, True, True], None, [item], [row]])
        self.check_clean(1)

    def test_rejects_bad_output_and_times_out(self):
        self.use_fixture("""
import os, sys, time
def propose(options, training, seed, budget):
    if seed == 1:
        sys.stdout.buffer.write(b"x" * 100000)
    elif seed == 2:
        print('{"a":1,"a":2}', end="", flush=True)
        os._exit(0)
    elif seed == 3:
        time.sleep(20)
    else:
        raise RuntimeError()
    return []
""")
        with self.assertRaisesRegex(ValueError, "AUDIT_MODEL_ISOLATION"):
            model._request("propose", ["x" * model.MAX_INPUT])
        self.check_clean(0)
        for seed in range(1, 5):
            with self.subTest(seed=seed), patch.object(model, "WALL_SECONDS", 1 if seed == 3 else 30):
                with self.assertRaisesRegex(ValueError, "AUDIT_MODEL_ISOLATION"):
                    model.propose([], [], seed, 3)
                self.check_clean(seed)

    def test_isolated_model_inside_the_windows_worker_budget(self):
        # Exercise the actual environment allowlist and Windows job without a queue or DB.
        host = SRC.parent / "checks" / "WorkerBudgetProbe"
        subprocess.run(["dotnet", "build", host, "-c", "Release"], check=True,
                       stdout=subprocess.PIPE, timeout=90)
        root = self.home
        src = root / "src"
        src.mkdir()
        for name in ("model_windows.py", "worker_windows.py"):
            shutil.copyfile(SRC / name, src / name)
        (src / "search.py").write_text("""
import model_windows as model
import os
assert "STRATEGYLAB_PASSWORD" not in os.environ
assert model.propose([], [], 1, 3) == [True, True]
print("OK")
""", encoding="ascii")
        (src / "agents_lab.py").write_text("""
import ctypes as c
import os
import numpy

def propose(*args):
    status = c.c_int()
    kernel = c.WinDLL("kernel32", use_last_error=True)
    if not kernel.IsProcessInJob(c.c_void_p(-1), None, c.byref(status)):
        raise OSError()
    return [bool(status.value), "STRATEGYLAB_PASSWORD" not in os.environ]
""", encoding="ascii")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR")
               if k in os.environ}
        env["STRATEGYLAB_PASSWORD"] = "SYNTHETIC"
        result = subprocess.run(
            [shutil.which("dotnet"), host / "bin/Release/net10.0/WorkerBudgetProbe.dll",
             sys.executable, root], cwd=root, input=b"", env=env, capture_output=True, timeout=80)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"OK")

    def test_runtime_prunes_unrelated_trees(self):
        for name in ("test", "tests", "site-packages", "__pycache__", "ensurepip"):
            directory = self.home / name
            directory.mkdir()
            (directory / "unrelated.py").touch()
        allowed = self.home / "library.py"
        allowed.touch()
        (self.home / "notes.txt").touch()
        self.assertEqual(list(model._modules(self.home, {".py"})), [allowed])
