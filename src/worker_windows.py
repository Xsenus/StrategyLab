"""Join the runner's Windows job before importing search and any numeric libraries."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import runpy
import sys


def join_job(name):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    # A virtual environment can start a redirector first. Enroll the interpreter
    # executing this code, not just the process returned by Process.Start.
    handle = kernel.OpenJobObjectW(1, False, name)  # JOB_OBJECT_ASSIGN_PROCESS
    if not handle:
        return False
    try:
        return bool(kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess()))
    finally:
        kernel.CloseHandle(handle)


if __name__ == "__main__":
    try:
        ready = len(sys.argv) >= 3 and sys.argv[2] == "worker" and join_job(sys.argv.pop(1))
    except OSError:
        ready = False
    if not ready:
        sys.exit(84)
    os.environ["STRATEGYLAB_WINDOWS_QUEUE"] = "1"
    try:
        if sys.argv[-1] == "--isolated-research" or "STRATEGYLAB_RESEARCH_PIPE" in os.environ:
            if (sys.argv[-1] != "--isolated-research" or not os.environ.get("STRATEGYLAB_RESEARCH_PIPE")
                    or "STRATEGYLAB_WINDOWS_GRID" in os.environ):
                sys.exit(84)
            sys.argv.pop()
            script = "research_windows.py"
        else:
            script = "grid_windows.py" if "STRATEGYLAB_WINDOWS_GRID" in os.environ else "search.py"
        runpy.run_path(str(Path(__file__).with_name(script)), run_name="__main__")
    except MemoryError:
        sys.exit(85)
