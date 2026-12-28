"""Launch the offline proposal or critique model in a fresh Windows AppContainer.

Each request gets a read-only runtime, an explicit standard-handle list,
no network capabilities, a child-process restriction and a separate profile.
The trusted coordinator still needs its own OS-level access restrictions.
"""

import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager, ExitStack
import json
import msvcrt
import _winapi as win
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

P, D, Size = c.c_void_p, w.DWORD, c.c_size_t
ref = c.byref
kernel = c.WinDLL("kernel32", use_last_error=True)
advapi = c.WinDLL("advapi32", use_last_error=True)
userenv = c.WinDLL("userenv", use_last_error=True)


def api(lib, name, result, *args):
    func = getattr(lib, name)
    func.argtypes = args
    func.restype = result
    return func


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


class Attributes(c.Structure):
    _fields_ = [("length", D), ("descriptor", P), ("inherit", w.BOOL)]


class Capabilities(c.Structure):
    _fields_ = [("sid", P), ("permissions", P), ("count", D), ("reserved", D)]


class Startup(c.Structure):
    _fields_ = [("cb", D), ("reserved", P), ("desktop", P), ("title", P),
                ("position_and_size", D * 7), ("flags", D), ("show", w.WORD),
                ("reserved_size", w.WORD), ("reserved2", P), ("stdin", P),
                ("stdout", P), ("stderr", P), ("attributes", P)]


class Process(c.Structure):
    _fields_ = [("process", P), ("thread", P), ("pid", D), ("tid", D)]


close = api(kernel, "CloseHandle", w.BOOL, P)
free = api(kernel, "LocalFree", P, P)
create_profile = api(userenv, "CreateAppContainerProfile", c.c_long,
                     w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, P, D, P)
derive_sid = api(userenv, "DeriveAppContainerSidFromAppContainerName", c.c_long, w.LPCWSTR, P)
delete_profile = api(userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
sid_text = api(advapi, "ConvertSidToStringSidW", w.BOOL, P, P)
to_descriptor = api(advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                    w.BOOL, w.LPCWSTR, D, P, P)
make_dir = api(kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR, P)
init = api(kernel, "InitializeProcThreadAttributeList", w.BOOL, P, D, D, P)
update = api(kernel, "UpdateProcThreadAttribute", w.BOOL, P, D, Size, P, Size, P, P)
destroy = api(kernel, "DeleteProcThreadAttributeList", None, P)
create = api(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, P, P, w.BOOL, D,
             P, w.LPCWSTR, P, P)
wait = api(kernel, "WaitForSingleObject", D, P, D)
exit_code = api(kernel, "GetExitCodeProcess", w.BOOL, P, P)
stop = api(kernel, "TerminateProcess", w.BOOL, P, D)


def user_sid():
    token = P()
    check(api(advapi, "OpenProcessToken", w.BOOL, P, D, P)(-1, 8, ref(token)))
    try:
        user = c.create_string_buffer(1024)
        size = D()
        check(api(advapi, "GetTokenInformation", w.BOOL, P, D, P, D, P)(
            token, 1, user, c.sizeof(user), ref(size)))
        name = w.LPWSTR()
        check(sid_text(P.from_buffer(user), ref(name)))
        try:
            return name.value
        finally:
            free(name)
    finally:
        close(token)


@contextmanager
def container(folder, hosted=None):
    name = hosted or ("StrategyLab." + uuid.uuid4().hex)
    sid = P()
    if hosted:
        hr = derive_sid(name, ref(sid))
    else:
        hr = create_profile(name, name, "Temporary StrategyLab proposal", None, 0, ref(sid))
    if hr != 0:
        raise OSError(hr)
    with ExitStack() as stack:
        def cleanup():
            result = delete_profile(name)
            if result != 0:
                raise OSError(result, name)

        if not hosted:
            stack.callback(cleanup)
        stack.callback(api(advapi, "FreeSid", P, P), sid)
        text = w.LPWSTR()
        check(sid_text(sid, ref(text)))
        stack.callback(free, text)
        descriptor = P()
        check(to_descriptor(f"D:P(A;OICI;FA;;;{user_sid()})(A;OICI;FRFX;;;{text.value})", 1, ref(descriptor), None))
        stack.callback(free, descriptor)
        security = Attributes(c.sizeof(Attributes), descriptor, False)
        check(make_dir(str(folder), ref(security)))
        yield sid


peek = api(kernel, "PeekNamedPipe", w.BOOL, P, P, D, P, P, P)
WALL_SECONDS = 30


def _receive(process, reader, feed=None, seconds=15 * 60):
    # Keep one local writer until the parent process exits. Peek before reading
    # so that stalled or excessive output cannot block the timeout or fill a file.
    handle = msvcrt.get_osfhandle(reader.fileno())
    deadline = time.monotonic() + (WALL_SECONDS if feed is None else seconds)
    reply = bytearray()
    delay = 10
    while True:
        state = wait(process, delay)
        if state not in (0, 258):  # WAIT_OBJECT_0 or WAIT_TIMEOUT
            raise c.WinError(c.get_last_error())
        if time.monotonic() >= deadline:
            raise TimeoutError()
        available = D()
        check(peek(handle, None, 0, None, ref(available), None))
        if available.value:
            if feed is None:
                if len(reply) + available.value > MAX_REPLY:
                    raise ValueError("AUDIT_MODEL_REPLY")
                reply.extend(os.read(reader.fileno(), available.value))
            else:
                feed(os.read(reader.fileno(), available.value))
        # Drain queued blocks promptly. Return to a bounded wait when idle.
        delay = 0 if available.value else 10
        if time.monotonic() >= deadline:
            raise TimeoutError()
        if state == 0:
            code = D()
            check(exit_code(process, ref(code)))
            if code.value != 0:
                raise ValueError("AUDIT_MODEL_EXIT")
            return bytes(reply)


def launch(folder, sid, source, *, feed=None, seconds=15 * 60, completion=None):
    with ExitStack() as stack:
        r, wfd = os.pipe()
        reader = stack.enter_context(os.fdopen(r, "rb", buffering=0))
        answer = stack.enter_context(os.fdopen(wfd, "wb", buffering=0))
        error = stack.enter_context(open(os.devnull, "wb"))
        return _launch(folder, sid, source, answer, error, reader, feed, seconds, completion)


def _launch(folder, sid, source, answer, error, reader, feed=None, seconds=15 * 60, completion=None):
    handles = (P * 3)(*(msvcrt.get_osfhandle(f.fileno()) for f in (source, answer, error)))
    capabilities = Capabilities(sid, None, 0, 0)
    size = Size()
    no_children = D(1)  # PROCESS_CREATION_CHILD_PROCESS_RESTRICTED
    attributes = ((0x20009, capabilities), (0x20002, handles), (0x2000E, no_children))
    init(None, len(attributes), 0, ref(size))
    buf = c.create_string_buffer(size.value)
    info = Startup(cb=c.sizeof(Startup), flags=0x100, stdin=handles[0], stdout=handles[1],
                   stderr=handles[2], attributes=c.addressof(buf))
    process = Process()
    if completion is None:
        exe = str(folder / "python.exe")
        args = ["-I", "-S", "-B", "-X", "utf8", "entry.py"]
    else:
        # Only the separate language experiment supplies this fixed CLI.
        exe = str(folder / "llama-completion.exe")
        args = completion
    command = c.create_unicode_buffer(subprocess.list2cmdline([exe, *args]))
    envpaths = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP", "WINDIR") if k in os.environ}
    envpaths["LOCALAPPDATA"] = str(folder)
    envpaths["OPENBLAS_NUM_THREADS"] = "1"
    env = c.create_unicode_buffer("".join(f"{k}={envpaths[k]}\0" for k in sorted(envpaths, key=str.upper)))
    with ExitStack() as stack:
        check(init(buf, len(attributes), 0, ref(size)))
        stack.callback(destroy, buf)
        # Security capabilities, inherited handles and child process policy.
        for key, value in attributes:
            check(update(buf, 0, key, ref(value), c.sizeof(value), None, None))
        for h in handles:
            os.set_handle_inheritable(h, True)
            stack.callback(os.set_handle_inheritable, h, False)
        # DETACHED_PROCESS | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        check(create(exe, command, None, None, True, 0x00080408, env, str(folder),
                     ref(info), ref(process)))
        close(process.thread)
        stack.callback(close, process.process)
        try:
            if feed is None:
                return _receive(process.process, reader)
            return _receive(process.process, reader, feed, seconds)
        finally:
            if wait(process.process, 0) == 258:
                check(stop(process.process, 2))
                if wait(process.process, 5000) != 0:
                    raise TimeoutError()


def _direct(path):
    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("AUDIT_MODEL_SOURCE")
    return path


def _modules(root, suffixes):
    # Exclude package trees before descent. Never copy a junction or symlink
    # target into the container, even when it points to an ordinary file.
    def fail(error):
        raise error

    for here, directories, files in os.walk(_direct(root), onerror=fail):
        directories[:] = [name for name in directories if name.lower() not in {
            "__pycache__", "tests", "test", "idlelib", "ensurepip", "site-packages",
        }]
        for name in directories:
            _direct(Path(here, name))
        for name in files:
            path = Path(here, name)
            if path.suffix.lower() in suffixes:
                yield _direct(path)


def runtime(folder, *, include_model=True):
    import numpy
    base = Path(sys.base_prefix)
    if sys.version_info[:2] != (3, 11) or c.sizeof(P) != 8:
        raise ValueError("AUDIT_MODEL_PLATFORM")
    for name in ("python.exe", "python3.dll", "python311.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copyfile(_direct(base / name), folder / name)
    (folder / "python311._pth").write_text("python311.zip\nDLLs\n.\n", encoding="ascii")
    with zipfile.ZipFile(folder / "python311.zip", "x") as archive:
        for path in _modules(base / "Lib", {".py"}):
            archive.write(path, path.relative_to(base / "Lib").as_posix())
    (folder / "DLLs").mkdir()
    for path in _direct(base / "DLLs").iterdir():
        if path.suffix.lower() in (".dll", ".pyd"):
            shutil.copyfile(_direct(path), folder / "DLLs" / path.name)
    packages = Path(numpy.__file__).resolve().parents[1]
    for name in ("numpy", "numpy.libs"):
        for path in _modules(packages / name, {".py", ".pyd", ".dll"}):
            dest = folder / path.relative_to(packages)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    if not include_model:
        return
    model = Path(__file__).with_name("agents_lab.py")
    if not _direct(model).is_file():
        raise ValueError("AUDIT_MODEL_SOURCE")
    shutil.copyfile(model, folder / "agents_lab.py")
    shutil.copyfile(_direct(Path(__file__)), folder / "entry.py")


MAX_INPUT = 1024 * 1024
MAX_REPLY = 64 * 1024
IDEA = ("id", "symbol", "family", "period")
TRAINING = IDEA + ("edge", "stress", "late", "dd", "holdDD", "cycles")


def _fields(row, names):
    return {key: row[key] for key in names}


def propose(pool, training, seed, budget):
    return _request("propose", [[_fields(row, IDEA) for row in pool],
                                [_fields(row, TRAINING) for row in training], seed, budget])


def critique(row, daily, seed):
    return _request("critique", [_fields(row, TRAINING + ("net",)), daily, seed])


def _encode(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _unique(items):
    values = dict(items)
    if len(values) != len(items):
        raise ValueError()
    return values


OFFER_SECONDS = 10
ACK_SECONDS = 15


def _remaining(deadline, phase):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError(phase)
    return seconds


# CPython 3.11 exposes ERROR_IO_PENDING but not ERROR_IO_INCOMPLETE.
IO_INCOMPLETE = 996


class _ControlPipe:
    """Keep the Windows handle, operation and buffer alive through cancellation."""

    def __init__(self, handle):
        self.handle = handle
        self.pending = None
        self.retired = threading.Event()

    def release(self):
        self.retired.wait()
        if self.pending is not None:
            op, data = self.pending
            try:
                op.cancel()
            except OSError:
                # The operation may have finished during cancellation. Still
                # collect its terminal status before releasing either object.
                pass
            while True:
                try:
                    _, status = op.GetOverlappedResult(True)
                except OSError as exc:
                    if getattr(exc, "winerror", None) != IO_INCOMPLETE:
                        break
                else:
                    if status != IO_INCOMPLETE:
                        break
            self.pending = None
        win.CloseHandle(self.handle)


@contextmanager
def _connect(name, deadline):
    if not re.fullmatch(r"StrategyLab\.Model\.[a-f0-9]{32}", name):
        raise ValueError("AUDIT_MODEL_PIPE")
    while True:
        try:
            handle = win.CreateFile(r"\\.\pipe" + "\\" + name, win.GENERIC_READ | win.GENERIC_WRITE,
                                    0, 0, win.OPEN_EXISTING, win.FILE_FLAG_OVERLAPPED, 0)
            break
        except OSError as exc:
            # The previous call may still be closing its connection.
            if exc.winerror != win.ERROR_PIPE_BUSY:
                raise
            time.sleep(min(.025, _remaining(deadline, "AUDIT_MODEL_OFFER")))
    # Start the owner before issuing any I/O. It cannot be abandoned by
    # interpreter shutdown and never passes a late result back to the caller.
    try:
        pipe = _ControlPipe(handle)
        owner = threading.Thread(target=pipe.release, daemon=False)
        owner.start()
    except BaseException:
        win.CloseHandle(handle)
        raise
    try:
        yield pipe
    finally:
        pipe.retired.set()


def _transfer(pipe, data, deadline, phase):
    # One monotonic deadline covers the signal and every fragment of its reply.
    _remaining(deadline, phase)
    reading = isinstance(data, int)
    call = win.ReadFile if reading else win.WriteFile
    op, error = call(pipe.handle, data, overlapped=True)
    if error == win.ERROR_IO_PENDING:
        pipe.pending = (op, data)
        millis = max(1, int(1000 * _remaining(deadline, phase)))
        if win.WaitForSingleObject(op.event, millis) != win.WAIT_OBJECT_0:
            raise TimeoutError(phase)
    size, error = op.GetOverlappedResult(False)
    if error != IO_INCOMPLETE:
        pipe.pending = None
    _remaining(deadline, phase)
    if error or not size or (not reading and size != len(data)):
        raise OSError(phase)
    if reading:
        return op.getbuffer()


def _offer(pipe, deadline):
    phase = "AUDIT_MODEL_OFFER"
    _transfer(pipe, b"\x01", deadline, phase)
    line = bytearray()
    while len(line) < 4096:
        line.extend(_transfer(pipe, 4096 - len(line), deadline, phase))
        if b"\n" in line:
            if line.find(b"\n") != len(line) - 1:
                raise ValueError(phase)
            return json.loads(line)
    raise ValueError(phase)


@contextmanager
def _workspace(channel="STRATEGYLAB_MODEL_PIPE"):
    name = os.environ.get(channel)
    if name is None:
        # Standalone probes only. A queue job must always have a host.
        if channel != "STRATEGYLAB_MODEL_PIPE" or "STRATEGYLAB_WINDOWS_QUEUE" in os.environ:
            raise ValueError("AUDIT_MODEL_PIPE")
        with tempfile.TemporaryDirectory(prefix="sl-model-") as tmp:
            root = Path(tmp).resolve()
            yield root, None
        return

    deadline = time.monotonic() + OFFER_SECONDS
    with _connect(name, deadline) as pipe:
        profile, path = _offer(pipe, deadline)
        if not re.fullmatch(r"StrategyLab\.[a-f0-9]{32}", profile):
            raise ValueError("AUDIT_MODEL_PROFILE")
        root = _direct(Path(path))
        if (not root.is_absolute() or root.parent != Path(tempfile.gettempdir()).resolve()
                or not root.name.startswith("sl-model-") or not root.is_dir() or any(root.iterdir())):
            raise ValueError("AUDIT_MODEL_DIRECTORY")
        yield root, profile
        deadline = time.monotonic() + ACK_SECONDS
        phase = "AUDIT_MODEL_ACK"
        _transfer(pipe, b"\x02", deadline, phase)
        if _transfer(pipe, 1, deadline, phase) != b"\x01":
            raise ValueError(phase)


def _request(operation, arguments):
    try:
        body = _encode([operation, arguments])
        if len(body) > MAX_INPUT:
            raise ValueError()
        with _workspace() as (tmp, hosted), ExitStack() as stack:
            folder = tmp / "runtime"
            sid = stack.enter_context(container(folder, hosted))
            runtime(folder)
            request = folder.parent / "request.json"
            request.write_bytes(body)
            with request.open("rb") as source:
                raw = launch(folder, sid, source)
            if not raw or len(raw) > MAX_REPLY:
                raise ValueError()
            result = json.loads(raw, object_pairs_hook=_unique)
            if _encode(result) != raw:
                raise ValueError()
            return result
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError) as exc:
        raise ValueError("AUDIT_MODEL_ISOLATION") from exc


def _verify_container():
    child_policy = D()
    check(api(kernel, "GetProcessMitigationPolicy", w.BOOL, P, D, P, Size)(
        -1, 13, ref(child_policy), c.sizeof(child_policy)))
    if not child_policy.value & 1:
        raise ValueError("AUDIT_MODEL_CHILD_POLICY")
    token = P()
    check(api(advapi, "OpenProcessToken", w.BOOL, P, D, P)(-1, 8, ref(token)))
    try:
        info = api(advapi, "GetTokenInformation", w.BOOL, P, D, P, D, P)
        # TokenIsAppContainer; TokenCapabilities starts with the group count.
        for kind, expected in ((29, 1), (30, 0)):
            data = c.create_string_buffer(1024)
            size = D()
            check(info(token, kind, data, c.sizeof(data), ref(size)))
            if size.value < 4 or D.from_buffer(data).value != expected:
                raise ValueError("AUDIT_MODEL_TOKEN")
    finally:
        close(token)


def _entry():
    _verify_container()
    import agents_lab

    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        return 2
    op, arguments = json.loads(data)
    if op == "propose":
        result = agents_lab.propose(*arguments)
    elif op == "critique":
        result = agents_lab.critique(*arguments)
    else:
        return 2
    reply = _encode(result)
    if len(reply) > MAX_REPLY:
        return 2
    sys.stdout.buffer.write(reply)
    return 0


if __name__ == "__main__":
    sys.exit(_entry())
