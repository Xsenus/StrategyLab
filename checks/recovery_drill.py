"""Offline L47 drill. Rebuild a missing DEMO report and locate a planted discrepancy."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import demo_rehearsal  # noqa: E402
import recover_report  # noqa: E402
import validation_audit  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import require  # noqa: E402
from dataset import ROOT, _release_parents, verified  # noqa: E402
from search import compact  # noqa: E402
from vision import DataError, sha  # noqa: E402


def discrepancy(backup, rebuilt, digest, rejected):
    """Change one fee in a private disposable example, including both dependent hashes."""
    folder = Path("search") / digest
    summary = json.loads(verified(rebuilt / folder / "summary.json", digest))
    row = next(item for item in summary["rows"] if item["id"] == "BTC-sma-20")
    name = row["id"] + ".json"
    detail = json.loads(verified(rebuilt / folder / name, row["hash"]))
    trade = detail["trades"][0]
    require(trade["fee"] > 0 and trade["action"] == "BUY", "DRILL_TRADE")
    expected = dict(scope="day", day=trade["day"], variant=row["id"], field="trade.fee")
    trade["fee"] = 0.0
    body = compact(detail)
    row["hash"] = sha(body)
    altered = compact(summary)
    sample = backup / "search" / sha(altered)
    sample.mkdir()
    (sample / name).write_bytes(body)
    (sample / "summary.json").write_bytes(altered)
    try:
        recover_report.restore(backup, sha(altered), rejected)
    except recover_report.ReplayChanged as error:
        require(error.difference == expected and not os.path.lexists(rejected), "DRILL_DIAGNOSIS")
        return error.difference
    raise DataError("DRILL_MISSED_DISCREPANCY")


def queue_cycle(work):
    """Each command is a new Web process. Its only queue file lives in a new temporary folder."""
    dll = ROOT / "apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll"
    require(dll.is_file(), "DRILL_BUILD")
    folder = work / "queue"
    folder.mkdir()
    env = {name: os.environ[name] for name in ("PATH", "SystemRoot", "WINDIR", "DOTNET_ROOT", "TMP",
           "TEMP", "TMPDIR", "LD_LIBRARY_PATH", "DOTNET_ROOT_X64") if name in os.environ}
    env.update(STRATEGYLAB_DATABASE="strategylab_test", DOTNET_CLI_TELEMETRY_OPTOUT="1")
    transitions = []
    for action, state in (("status", "OPEN"), ("stop", "STOPPED"), ("status", "STOPPED"),
                          ("resume", "OPEN"), ("status", "OPEN")):
        run = subprocess.run(["dotnet", str(dll), "--queue", action], cwd=folder, env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=40)
        require(run.returncode == 0 and run.stdout.strip() == ("strategylab_test " + state).encode(),
                "DRILL_QUEUE")
        lock = folder / "strategylab_test.queue.local.lock"
        require(set(folder.iterdir()) == {lock} and lock.read_bytes() == (b"" if state == "OPEN" else b"\x01"),
                "DRILL_QUEUE")
        transitions.append(dict(action=action, state=state))
    return transitions


def exercise(rehearsal, pin, destination, *, exercise_queue=False):
    # In the portable kit the sibling control ledgers and loose reports
    # are also inventoried. A restore must not add a new member there.
    protected = rehearsal.parent if rehearsal.name.lower() == "data-kit" else rehearsal
    require(".." not in destination.parts and not os.path.lexists(destination)
            and not destination.drive.startswith("\\\\")
            and not destination.resolve().is_relative_to(protected.resolve()), "DRILL_DESTINATION")
    _release_parents(destination)
    record = demo_rehearsal.verify(rehearsal, pin)
    data, digest = rehearsal / "data", record["search"]
    _, mode, version, prefix, folder = recover_report.read_report(data, digest)
    require(record["scope"] == "demo" and mode == "validation"
            and record["validation"]["dataset"] == version, "DRILL_SCOPE")
    with TemporaryDirectory(dir=destination.parent, prefix=".drill-") as temp:
        work = Path(temp).resolve()
        transitions = queue_cycle(work) if exercise_queue else []
        backup, rebuilt = work / "partial", work / "rebuilt"
        # Copy only the pinned input snapshot and summary. The recovery process
        # has no path to the original 36 rule files or bootstrap.json.
        recover_report.copy_release(data, backup, prefix, version)
        recover_report.copy_input(data, backup, folder / "summary.json", digest)
        recovered = recover_report.restore(backup, digest, rebuilt)
        require(recovered["status"] == "RESTORED" and recovered.get("demo") is True and recovered["variants"] == 36
                and recovered["dataset"] == version, "DRILL_REPLAY")
        require(recover_report.verify_restored(rebuilt, digest).get("demo") is True, "DRILL_SCOPE")
        files = demo_rehearsal.inventory(rebuilt)
        require(all(record["files"].get("data/" + key) == value for key, value in files.items()),
                "DRILL_FILES")
        audit = validation_audit.audit(rebuilt, digest)
        require(audit["scope"] == "demo" and audit["decision"] == record["decision"] == "NO_CANDIDATE"
                and audit["disclosureAuthorized"] is False, "DRILL_SCOPE")
        issue = discrepancy(backup, rebuilt, digest, work / "rejected")
        demo_rehearsal.verify(rehearsal, pin)
        publish_new(rebuilt, destination, "DRILL_DESTINATION")
    return dict(status="DEMO_RECOVERY_VERIFIED", scope="demo", accepted=False, databaseChecked=False,
                isolatedQueue=transitions,
                rehearsalSha256=pin, dataset=version, report=digest, files=len(files), variants=36,
                decision=audit["decision"], scenarios=audit["scenarios"], plantedDifference=issue)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--rehearsal", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Separately saved SHA-256 of rehearsal.json")
    cli.add_argument("--destination", type=Path, required=True, help="New local directory for the restored report")
    cli.add_argument("--exercise-queue", action="store_true", help="Also stop and resume a temporary test queue")
    args = cli.parse_args(argv)
    try:
        result = exercise(args.rehearsal.absolute(), args.sha256, args.destination.absolute(),
                          exercise_queue=args.exercise_queue)
    except (OSError, ValueError, TypeError, ArithmeticError, LookupError, RuntimeError,
            AttributeError, StopIteration, sqlite3.Error, subprocess.SubprocessError) as error:
        code = str(error).split()[0] if isinstance(error, DataError) and str(error) else "DRILL_INPUT"
        print(json.dumps(dict(error=code, scope="demo")), file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
