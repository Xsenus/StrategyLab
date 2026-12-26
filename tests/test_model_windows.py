"""Synthetic tests for the standalone Windows model boundary. No network or database."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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
import os, subprocess, sys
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
    try:
        subprocess.run([sys.executable, "-V"], capture_output=True, timeout=5,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        blocked.append(False)
    except OSError as exc:
        blocked.append(exc.winerror)
    return [blocked, os.getenv("SL_TEST_CANARY"), options, training]
""")
        item = dict(id="synthetic", family="sma", period=10, symbol="ETH/USDT")
        row = dict(item, edge=1., stress=2., late=.1, dd=0., holdDD=0., cycles=5)
        answer = model.propose([dict(item, prices=[10])], [dict(row, proposal="unused")], 1, 3)
        self.assertEqual(answer, [[True, True, True, 367], None, [item], [row]])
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
                with self.assertRaisesRegex(ValueError, "AUDIT_MODEL_ISOLATION") as captured:
                    model.propose([], [], seed, 3)
                cause = captured.exception.__cause__
                if seed == 3:
                    self.assertIsInstance(cause, TimeoutError)
                else:
                    self.assertEqual(str(cause), {1: "AUDIT_MODEL_REPLY", 2: "", 4: "AUDIT_MODEL_EXIT"}[seed])
                self.check_clean(seed)

    def test_queue_requires_the_host_before_creating_a_profile(self):
        with patch.dict(os.environ, {"STRATEGYLAB_WINDOWS_QUEUE": "1"}), \
                patch.object(model, "create_profile", side_effect=AssertionError("Unmanaged profile")):
            for name in (None, "", "wrong", "StrategyLab.Model." + "a" * 31):
                with self.subTest(name=name):
                    if name is None:
                        os.environ.pop("STRATEGYLAB_MODEL_PIPE", None)
                    else:
                        os.environ["STRATEGYLAB_MODEL_PIPE"] = name
                    with self.assertRaisesRegex(ValueError, "AUDIT_MODEL_ISOLATION") as raised:
                        model.propose([], [], 1, 3)
                    self.assertEqual(str(raised.exception.__cause__), "AUDIT_MODEL_PIPE")
            self.check_clean(0)

    def test_exit_does_not_override_output_deadline(self):
        with open(os.devnull, "rb") as reader, patch.object(model, "wait", return_value=0), \
                patch.object(model, "peek", return_value=True), patch.object(model, "exit_code", return_value=True):
            for feed, limit in ((None, model.WALL_SECONDS), (lambda data: None, 900)):
                for clock in ([0, limit], [0, limit - 1, limit + 1]):
                    with self.subTest(limit=limit, clock=clock), patch.object(time, "monotonic", side_effect=clock):
                        with self.assertRaises(TimeoutError):
                            model._receive(None, reader, feed)
                with patch.object(time, "monotonic", return_value=0):
                    self.assertEqual(model._receive(None, reader, feed), b"")

    def test_timeout_keeps_operation_and_buffer_until_terminal_status(self):
        import threading
        import time
        import _winapi as win

        class Pending:
            event = 42

            def cancel(self):
                log.append("cancel")
                if outcome == "race":
                    raise OSError("Cancellation raced with completion")

            def GetOverlappedResult(self, wait):
                log.append(("collect", wait))
                collecting.set()
                if not complete.wait(3):
                    log.append("caller blocked")
                if outcome == "disconnect":
                    raise BrokenPipeError()
                if outcome == "incomplete" and len(log) == 2:
                    return 0, 996
                return (0, win.ERROR_OPERATION_ABORTED) if outcome == "abort" else (1, 0)

        class Fake:
            def __getattr__(self, key):
                return getattr(win, key)

            def CreateFile(self, *args):
                return 99

            def ReadFile(self, handle, data, overlapped):
                return op, win.ERROR_IO_PENDING

            WriteFile = ReadFile

            def WaitForSingleObject(self, event, millis):
                return win.WAIT_TIMEOUT

            def CloseHandle(self, handle):
                log.append(("close", handle))
                closed.set()

        for data in (1, b"\x02"):
            for outcome in ("abort", "race", "late", "disconnect", "incomplete"):
                with self.subTest(data=data, outcome=outcome), patch.object(model, "win", Fake()):
                    collecting, complete, closed = (threading.Event() for _ in range(3))
                    log, op = [], Pending()
                    deadline = time.monotonic() + 1
                    try:
                        with self.assertRaisesRegex(TimeoutError, "phase"):
                            with model._connect("StrategyLab.Model." + "a" * 32, deadline) as pipe:
                                model._transfer(pipe, data, deadline, "phase")
                        self.assertTrue(collecting.wait(1))
                        self.assertFalse(closed.is_set())
                        self.assertEqual(pipe.pending, (op, data))
                    finally:
                        complete.set()
                        self.assertTrue(closed.wait(2))
                    count = 2 if outcome == "incomplete" else 1
                    self.assertEqual(log, ["cancel"] + [("collect", True)] * count + [("close", 99)])
                    self.assertIsNone(pipe.pending)

    def test_silent_offer_partial_offer_and_missing_cleanup_ack(self):
        import _winapi as win
        import threading
        from concurrent.futures import ThreadPoolExecutor
        import uuid

        # Match the owner, which expands short TMP aliases in the offer.
        root = self.home.resolve(strict=True) / "sl-model-offer"
        root.mkdir()
        profile = "StrategyLab." + uuid.uuid4().hex
        line = json.dumps([profile, str(root)]).encode() + b"\n"

        class Client:
            def __getattr__(self, key):
                return getattr(win, key)

            def ReadFile(self, *args, **kwargs):
                operation, error = win.ReadFile(*args, **kwargs)

                class Observed:
                    def __getattr__(self, key):
                        return getattr(operation, key)

                    def cancel(self):
                        log.append("cancel")
                        operation.cancel()

                    def GetOverlappedResult(self, wait):
                        result = operation.GetOverlappedResult(wait)
                        if wait:
                            log.append(result[1])
                        return result

                return Observed(), error

            def CloseHandle(self, handle):
                win.CloseHandle(handle)
                log.append("closed")
                closed.set()

        self.enterContext(patch.object(model, "win", Client()))

        def attempt():
            with model._workspace() as pair:
                self.assertEqual(pair, (root, profile))
                return "accepted"

        def receive(pipe, size):
            op, _ = win.ReadFile(pipe, size, overlapped=True)
            self.assertEqual(win.WaitForSingleObject(op.event, 2000), win.WAIT_OBJECT_0)
            self.assertEqual(op.GetOverlappedResult(False), (size, 0))
            return op.getbuffer()

        def send(pipe, data):
            op, _ = win.WriteFile(pipe, data, overlapped=True)
            self.assertEqual(win.WaitForSingleObject(op.event, 2000), win.WAIT_OBJECT_0)
            self.assertEqual(op.GetOverlappedResult(False), (len(data), 0))

        for mode in ("silent", "partial", "ack", "ok"):
            log, closed = [], threading.Event()
            name = "StrategyLab.Model." + uuid.uuid4().hex
            with self.subTest(mode=mode), patch.dict(os.environ, {"STRATEGYLAB_MODEL_PIPE": name}), \
                    patch.object(model, "OFFER_SECONDS", .5), patch.object(model, "ACK_SECONDS", .5), \
                    ThreadPoolExecutor(max_workers=1) as pool:
                flags = win.PIPE_ACCESS_DUPLEX | win.FILE_FLAG_OVERLAPPED | win.FILE_FLAG_FIRST_PIPE_INSTANCE
                # Byte mode, PIPE_REJECT_REMOTE_CLIENTS. No real profile or service.
                pipe = win.CreateNamedPipe("\\\\.\\pipe\\" + name, flags, 8, 1, 4096, 4096, 0, 0)
                try:
                    connected = win.ConnectNamedPipe(pipe, overlapped=True)
                    future = pool.submit(attempt)
                    self.assertEqual(win.WaitForSingleObject(connected.event, 2000), win.WAIT_OBJECT_0)
                    self.assertEqual(connected.GetOverlappedResult(False), (0, 0))
                    self.assertEqual(receive(pipe, 1), b"\x01")
                    if mode != "silent":
                        send(pipe, line[:5])
                    if mode in ("ack", "ok"):
                        send(pipe, line[5:])
                        self.assertEqual(receive(pipe, 1), b"\x02")
                    if mode == "ok":
                        send(pipe, b"\x01")
                        self.assertEqual(future.result(timeout=2), "accepted")
                    else:
                        phase = "AUDIT_MODEL_ACK" if mode == "ack" else "AUDIT_MODEL_OFFER"
                        with self.assertRaisesRegex(TimeoutError, phase):
                            future.result(timeout=2)
                        self.assertTrue(future.done())
                    self.assertTrue(closed.wait(2))
                    expected = [] if mode == "ok" else ["cancel", win.ERROR_OPERATION_ABORTED]
                    self.assertEqual(log, expected + ["closed"])
                finally:
                    win.CloseHandle(pipe)
        # A missing ACK rejects the result. It says nothing about host cleanup.
        self.assertTrue(root.is_dir())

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
import ctypes as c
from contextlib import contextmanager
import json
import msvcrt
import os
from pathlib import Path
import sys
import time
import model_windows as model

assert "STRATEGYLAB_PASSWORD" not in os.environ
assert "STRATEGYLAB_MODEL_PIPE" in os.environ
mode = sys.stdin.read()
original = model._workspace

@contextmanager
def observe():
    with original() as (root, profile):
        assert profile and root.parent == Path.cwd().resolve(strict=True)
        with open("allocated.jsonl", "a", encoding="utf-8") as file:
            print(json.dumps([str(root), profile]), file=file)
        if mode == "early":
            os._exit(0)
        yield root, profile

def wait_for_model(process, reader):
    handle = msvcrt.get_osfhandle(reader.fileno())
    available = model.D()
    while not available.value:
        model.check(model.peek(handle, None, 0, None, c.byref(available), None))
        if model.wait(process, 10) != 258:
            raise RuntimeError("model exited")
    if os.read(reader.fileno(), available.value) != b"ready":
        raise RuntimeError("not running")
    if mode == "host-exit":
        Path("host-exit.ready").touch()
    print("model-ready", flush=True)
    time.sleep(40)
    raise RuntimeError("expected termination")

model._workspace = observe
if mode in ("interrupt", "host-exit"):
    model._receive = wait_for_model
for i in range(2):
    assert model.propose([], [], 1, 4 if mode in ("interrupt", "host-exit") else 3) == [True, True]
print("OK")
""", encoding="ascii")
        (src / "agents_lab.py").write_text("""
import ctypes as c
import os, sys, time
import numpy

def propose(options, training, seed, budget):
    status = c.c_int()
    kernel = c.WinDLL("kernel32", use_last_error=True)
    if not kernel.IsProcessInJob(c.c_void_p(-1), None, c.byref(status)):
        raise OSError()
    if budget == 4:
        sys.stdout.buffer.write(b"ready")
        sys.stdout.buffer.flush()
        time.sleep(40)
    return [bool(status.value), "STRATEGYLAB_PASSWORD" not in os.environ and
            "STRATEGYLAB_MODEL_PIPE" not in os.environ]
""", encoding="ascii")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(STRATEGYLAB_PASSWORD="SYNTHETIC", TEMP=str(root), TMP=str(root))
        sentinel = root / "sl-model-unrelated"
        sentinel.mkdir()
        (sentinel / "unchanged").touch()
        records = root / "allocated.jsonl"
        for mode, output, count in (("normal", b"OK", 2), ("early", b"", 1), ("interrupt", b"stopped", 1)):
            with self.subTest(mode=mode):
                records.unlink(missing_ok=True)
                option = "stop-model" if mode == "interrupt" else "model"
                result = subprocess.run(
                    [shutil.which("dotnet"), host / "bin/Release/net10.0/WorkerBudgetProbe.dll",
                     sys.executable, root, "4096", option], cwd=root, input=mode.encode(), env=env,
                    capture_output=True, timeout=80)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), output)
                pairs = [json.loads(line) for line in records.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(pairs), count)
                self.assertEqual(len({name for path, name in pairs}), count)
                for path, name in pairs:
                    self.assertFalse(Path(path).exists())
                    self.assertFalse((Path(os.environ["LOCALAPPDATA"]) / "Packages" / name).exists())
                self.assertTrue((sentinel / "unchanged").is_file())

        # Kill only our test host. The budget should terminate the active
        # model. No host finally can release this profile or delete its files.
        records.unlink()
        ready = root / "host-exit.ready"
        args = [shutil.which("dotnet"), host / "bin/Release/net10.0/WorkerBudgetProbe.dll",
                sys.executable, root, "4096", "model"]
        with subprocess.Popen(args, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as server:
            try:
                server.stdin.write(b"host-exit")
                server.stdin.close()
                deadline = time.monotonic() + 30
                while not ready.exists() and server.poll() is None and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue(ready.exists())
                self.assertIsNone(server.poll())
                path, profile = json.loads(records.read_text(encoding="utf-8"))
                work = Path(path)
                package = Path(os.environ["LOCALAPPDATA"]) / "Packages" / profile
                self.assertTrue((work / "runtime/python.exe").is_file())
                self.assertEqual(len(list(self.home.glob("sl-owner-*.lease"))), 1)
                self.assertTrue(package.is_dir())
            finally:
                if server.poll() is None:
                    server.kill()
                server.wait(timeout=10)
        deadline = time.monotonic() + 18
        # The owner closes and removes its marker only after removing the
        # workspace and package. Do not race that final step in temp cleanup.
        while (work.exists() or package.exists() or any(self.home.glob("sl-owner-*.lease"))):
            if time.monotonic() >= deadline:
                break
            time.sleep(.05)
        self.assertFalse(work.exists())
        self.assertFalse(package.exists())
        self.assertFalse(list(self.home.glob("sl-owner-*.lease")))
        self.assertTrue((sentinel / "unchanged").is_file())

    def test_runtime_prunes_unrelated_trees(self):
        for name in ("test", "tests", "site-packages", "__pycache__", "ensurepip"):
            directory = self.home / name
            directory.mkdir()
            (directory / "unrelated.py").touch()
        allowed = self.home / "library.py"
        allowed.touch()
        (self.home / "notes.txt").touch()
        self.assertEqual(list(model._modules(self.home, {".py"})), [allowed])
