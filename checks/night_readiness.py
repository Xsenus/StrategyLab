"""Read-only checks before L28. Neither start a job nor certify an observation."""

import argparse
import csv
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from night_audit import AuditError, PROTOCOL_SHA, parse
from night_series import manifest_source

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from dataset import latest, read_dataset, require_id  # noqa: E402
from vision import DataError  # noqa: E402

SYSTEM = ("launcher", "timeZone", "runtime", "python", "workerTemp")
TASKS = ("ENABLED", "DISABLED", "ABSENT", "MISMATCH", "UNKNOWN")
LOGS = ("READABLE", "DISABLED", "UNKNOWN")
RELEASE = Path("apps/StrategyLab.Web/bin/Release/net10.0")
BUNDLE = ("StrategyLab.Web.dll", "StrategyLab.Web.runtimeconfig.json",
          "StrategyLab.Web.deps.json", "Npgsql.dll")


def diagnostic_temp():
    # subprocess.run's timeout starts too late to protect process creation.
    # Inspect the diagnostic shell separately from the account's saved values.
    if os.name != "nt":
        return True
    path = os.environ.get("TMP") or os.environ.get("TEMP") or ""
    return (re.match(r"[A-Za-z]:[\\/]", path) is not None
            and len(path.encode("utf-16-le", "surrogatepass")) <= 260 * 2
            and os.path.isdir(path))


def launcher_probe():
    """Run only the stock probe. Never substitute another task interpreter."""
    if sys.platform != "win32":
        return "WINDOWS_REQUIRED", None
    if not diagnostic_temp():
        return "DIAGNOSTIC_TEMP", None
    system = Path(os.environ.get("SystemRoot", ""))
    if not system.is_absolute():
        return "HOST_UNAVAILABLE", None
    exe = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    wrapper = ROOT / "Set-NightSchedule.ps1"

    def run(host, *args):
        # A PowerShell 7 module path can prevent Windows PowerShell from
        # loading its own Get-ExecutionPolicy. Only adjust the child environment.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("STRATEGYLAB_")
               and not (host == str(exe) and k.upper() == "PSMODULEPATH")}
        return subprocess.run(
            [host, "-NoLogo", "-NoProfile", "-NonInteractive", *args],
            cwd=ROOT, timeout=15, stdin=subprocess.DEVNULL, capture_output=True, env=env,
        )

    try:
        for path in (exe, wrapper, ROOT / "Start-Lab.ps1"):
            try:
                if not stat.S_ISREG(path.stat().st_mode):
                    return "INVALID_FILE", None
            except FileNotFoundError:
                return ("POWERSHELL_MISSING" if path == exe else "SCRIPT_MISSING"), None
        # The wrapper verifies the installed Start-Lab supports -CheckLauncher
        # before invoking it via the Windows PowerShell path used by the task.
        shell = shutil.which("pwsh.exe") or str(exe)
        result = run(shell, "-File", str(wrapper), "-Action", "CheckLauncher")
    except PermissionError:
        return "ACCESS_DENIED", None
    except subprocess.TimeoutExpired:
        return "TIMEOUT", None
    except (OSError, subprocess.SubprocessError):
        return "HOST_UNAVAILABLE", None
    if (result.returncode == 0 and not result.stderr
            and result.stdout.splitlines() == [b"STRATEGYLAB_LAUNCHER_OK"]):
        return None, None
    # Observe the effective policy only as context for a failed probe. Never
    # infer a policy denial from localized stderr or change the execution policy.
    try:
        policy = run(str(exe), "-Command", "Get-ExecutionPolicy")
        known = ("Restricted", "AllSigned", "RemoteSigned", "Unrestricted", "Bypass", "Undefined")
        if policy.returncode == 0 and not policy.stderr:
            for name in known:
                if policy.stdout.splitlines() == [name.encode("ascii")]:
                    return "CHECK_FAILED", name
    except (OSError, subprocess.SubprocessError):
        pass
    return "CHECK_FAILED", None


def origin_directory(root):
    # NightOrigin.Record creates these directories only on the first INSERT.
    # Inspect the existing prefix without creating files or following redirects.
    path = root
    for part in ("runs", "night-origin", "strategylab_dev"):
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "NEW"
        except OSError:
            return "UNKNOWN"
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return "INVALID"
    return "PRESENT"


def protocol_matches(root):
    path = root / "protocol/search-v1.json"
    try:
        if not regular(path):
            return False
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest() == PROTOCOL_SHA
    except OSError:
        return False


def environment():
    if os.name != "nt":
        raise OSError("Windows required")
    shell = shutil.which("pwsh.exe") or "powershell.exe"
    child = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
         str(Path(__file__).with_name("night_environment.ps1"))],
        cwd=ROOT, timeout=45, capture_output=True, check=True,
        env={k: v for k, v in os.environ.items() if not k.upper().startswith("STRATEGYLAB_")},
    )
    return parse_host(child.stdout)


def parse_host(raw):
    facts = parse(raw)
    if (not isinstance(facts, dict) or set(facts) != {*SYSTEM, "registration", "eventLog"}
            or any(type(facts[k]) is not bool for k in SYSTEM)
            or facts["registration"] not in TASKS or facts["eventLog"] not in LOGS):
        raise ValueError("Invalid host response")
    return facts


def saved_data():
    # Ignore an override in just the current terminal. Do not list unrelated values.
    import winreg
    for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(hive, key) as env:
                value, kind = winreg.QueryValueEx(env, "STRATEGYLAB_DATA")
        except FileNotFoundError:
            continue
        if kind != winreg.REG_SZ or not value:
            raise ValueError("Ambiguous persisted path")
        return value
    return None


def release_present(root):
    return all(regular(root / RELEASE / name) for name in BUNDLE)


def queue_inputs(root, data, expected):
    # This is the diagnostic shell's .NET host. The task's saved PATH is
    # checked independently by night_environment.ps1.
    if not diagnostic_temp():
        return "PROBE_UNAVAILABLE"
    dotnet = shutil.which("dotnet")
    if not dotnet or not release_present(root):
        return "PROBE_UNAVAILABLE"
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR"}}
    env.update(STRATEGYLAB_DATA=str(data), DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_NOLOGO="1")
    try:
        child = subprocess.run(
            [dotnet, str(root / RELEASE / "StrategyLab.Web.dll"), "--queue", "check-inputs", expected],
            cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
        )
    except (OSError, subprocess.SubprocessError):
        return "PROBE_UNAVAILABLE"
    if child.returncode == 0 and not child.stderr and child.stdout.splitlines() == [b"NIGHT_INPUTS_OK"]:
        return "OK"
    if child.returncode == 3 and not child.stdout and child.stderr.splitlines() == [b"NIGHT_INPUTS_REJECTED"]:
        return "QUEUE_REJECTED"
    return "PROBE_UNAVAILABLE"


def snapshot(root, expected):
    try:
        # Match Start-Lab's working directory and configuration precedence.
        configured = saved_data()
        config = root / "history.local.json"
        if configured is None:
            try:
                raw = config.read_bytes()
            except FileNotFoundError:
                configured = "runs/history"
            else:
                configured = parse(raw)["root"]
        if not isinstance(configured, str) or not configured.strip():
            return "CONFIG"
        path = Path(configured)
        if path.drive.startswith("\\\\") or (path.drive and not path.is_absolute()):
            return "CONFIG"
        data = root / path
        if latest(data) != expected:
            return "WRONG_VERSION"
        check = queue_inputs(root, data, expected)
        if check != "OK":
            return check
        series = read_dataset(data, expected)
        source = "DEMO" if series.demo else manifest_source(data, expected)
        if latest(data) != expected:
            return "WRONG_VERSION"
        if source == "UNCONFIRMED":
            return "UNAVAILABLE"
        if source == "DEMO":
            return "DEMO"
        try:
            (data / "SYNTHETIC-DEMO.txt").lstat()
        except FileNotFoundError:
            return "VERIFIED"
        return "DEMO"
    except (AuditError, OSError, ImportError, ValueError, ArithmeticError, KeyError, TypeError,
            RecursionError, AttributeError, csv.Error, DataError):
        return "UNAVAILABLE"


def regular(path):
    try:
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
    except OSError:
        return False


def queue(root):
    # QueueGate.IsStopped opens or creates a file. Inspect its size instead.
    try:
        info = (root / "strategylab_dev.queue.local.lock").lstat()
    except FileNotFoundError:
        return "NEW"
    except OSError:
        return "UNKNOWN"
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return "UNKNOWN"
    return "STOPPED" if info.st_size else "OPEN"


def marker(root, task):
    if task in ("UNKNOWN", "MISMATCH"):
        return "UNKNOWN"
    try:
        path = root / "nightly.local.json"
        if not stat.S_ISREG(path.lstat().st_mode):
            return "INVALID"
        raw = path.read_bytes()
    except FileNotFoundError:
        return "MISSING" if task == "ENABLED" else "CONSISTENT"
    except OSError:
        return "UNKNOWN"
    if task != "ENABLED":
        return "STALE"
    try:
        if parse(raw) == {"time": "02:00", "zone": "Asia/Novosibirsk"}:
            return "CONSISTENT"
    except (ValueError, RecursionError):
        pass
    return "INVALID"


def check(expected):
    root = ROOT
    require_id(expected)
    diagnostic = diagnostic_temp()
    try:
        if not diagnostic:
            raise OSError("Unusable diagnostic temp directory")
        facts = environment()
        host = "CHECKED"
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        host = "UNAVAILABLE"
        facts = dict.fromkeys(SYSTEM, None)
        facts.update(registration="UNKNOWN", eventLog="UNKNOWN")
    task = facts["registration"]
    launch = {key: facts[key] for key in SYSTEM}
    launch["diagnosticTemp"] = diagnostic
    launch["release"] = release_present(root)
    launch["protocol"] = protocol_matches(root)
    launch["credentialFile"] = regular(root / "strategylab_dev.dpapi")
    data = snapshot(root, expected) if diagnostic else "PROBE_UNAVAILABLE"
    gate = queue(root)
    sync = marker(root, task)
    local = all(launch.values()) and data == "VERIFIED" and gate in ("NEW", "OPEN")
    origin = origin_directory(root)
    evidence = facts["eventLog"] == "READABLE" and origin in ("PRESENT", "NEW")
    if not local or not evidence or sync != "CONSISTENT":
        status = "BLOCKED"
    elif task != "ENABLED":
        status = "NOT_SCHEDULED"
    else:
        status = "CHECKS_PASSED"
    return dict(status=status, host=host, launch=launch, snapshot=data, queue=gate, registration=task,
                marker=sync, eventLog=facts["eventLog"], originDirectory=origin,
                databaseChecked=False, accepted=False)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dataset", help="Independently pinned development version (SHA-256)")
    mode.add_argument("--launcher-only", action="store_true", help="Check the Windows launcher without a dataset")
    args = cli.parse_args(argv)
    if args.launcher_only:
        reason, policy = launcher_probe()
        report = dict(status="LAUNCHER_UNAVAILABLE" if reason else "LAUNCHER_OK",
                      reason=reason, executionPolicy=policy, databaseChecked=False, accepted=False)
        print(json.dumps(report, sort_keys=True))
        return int(reason is not None)
    try:
        report = check(args.dataset)
    except DataError:
        report = dict(status="INVALID_ID", accepted=False)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "CHECKS_PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
