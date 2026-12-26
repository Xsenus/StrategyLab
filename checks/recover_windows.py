"""Replay a Windows queue report using the original profile checks, offline."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from dataset import ROOT, require_id
from search import calculation_key, compact, research_sources
from vision import DataError

HOST = ROOT / "apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll"
# Frozen source inventory of the Windows research queue at 9355bf9. Changing
# the fingerprinted producer itself would break recovery of those reports.
QUEUE_SOURCES = ("model_windows", "worker_windows", "grid_exchange", "grid_windows",
                 "research_exchange", "research_windows", "research_entry")


def queued(summary):
    """Select the original execution mode before running any model code."""
    spec, study = summary["spec"], summary["research"]
    version = require_id(summary["dataset"])
    expected = require_id(summary["fingerprint"])
    enabled, previous = study["model"], study["previous"]
    if type(enabled) is not bool or type(previous) is not list:
        raise DataError("RESTORE_CONTENTS")
    sources = research_sources(enabled, False)
    try:
        if calculation_key(spec, version, previous, sources) == expected:
            return False
        if calculation_key(spec, version, previous, [*sources, *QUEUE_SOURCES]) == expected:
            return True
    except FileNotFoundError as exc:
        raise DataError("REPLAY_ENVIRONMENT_CHANGED") from exc
    raise DataError("REPLAY_ENVIRONMENT_CHANGED")


def dotnet():
    # An operator may run recovery from the backup directory. Never resolve
    # executables from the implicit current directory on Windows.
    for directory in os.get_exec_path():
        path = Path(directory) / "dotnet.exe"
        if path.is_absolute() and path.is_file():
            return path
    raise DataError("REPLAY_HOST_REQUIRED")


def stage_code(folder, enabled):
    from grid_windows import MODULES, RESEARCH_MODULES
    from model_windows import _direct

    # Only trusted local sources. In particular, never import from the backup
    # or uninstall an available model to reproduce a controls-only report.
    modules = set(MODULES + RESEARCH_MODULES + QUEUE_SOURCES)
    # Only the trusted receiver publishes reports. dataset.publish imports
    # this helper lazily, after both isolated calculations have succeeded.
    modules.add("atomic_directory")
    if enabled:
        modules.add("agents_lab")
    src = _direct(ROOT / "src")
    target = folder / "src"
    target.mkdir()
    for module in sorted(modules):
        name = module + ".py"
        shutil.copyfile(_direct(src / name), target / name)
    (folder / "protocol").mkdir()
    plan = _direct(_direct(ROOT / "protocol") / "search-v1.json")
    shutil.copyfile(plan, folder / "protocol" / plan.name)


def replay(stage, summary):
    if sys.platform != "win32" or not HOST.is_file():
        raise DataError("REPLAY_HOST_REQUIRED")
    executable = dotnet()
    study = summary["research"]
    job = compact(dict(spec=summary["spec"], dataset=summary["dataset"], previous=study["previous"]))
    if len(job) > 512 * 1024:
        raise DataError("RESTORE_CONTENTS")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP",
           "STRATEGYLAB_SEARCH_MIB", "STRATEGYLAB_RESERVE_MIB") if k in os.environ}
    env["STRATEGYLAB_PYTHON"] = sys.executable
    try:
        with tempfile.TemporaryDirectory(prefix="sl-replay-") as home:
            stage_code(Path(home), study["model"])
            result = subprocess.run(
                [executable, HOST, "--recover-research", stage], cwd=home, env=env,
                input=job, capture_output=True, timeout=960, check=False,
            )
    except (OSError, ValueError, ImportError, subprocess.TimeoutExpired) as exc:
        raise DataError("REPLAY_ISOLATION_FAILED") from exc
    reply = re.fullmatch(rb"([0-9a-f]{64})\r\n", result.stdout)
    if result.returncode or result.stderr or not reply:
        raise DataError("REPLAY_ISOLATION_FAILED")
    return reply[1].decode("ascii")
