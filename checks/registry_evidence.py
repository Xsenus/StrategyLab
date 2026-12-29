"""Capture one PostgreSQL 17 observation, or compare independently pinned receipts offline."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry_backup as backup  # noqa: E402
from bundle_files import regular, require  # noqa: E402
from dataset import ROOT, _release_parents, publish, require_id, verified  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

DEV, TEST = "strategylab_dev", "strategylab_test"
WINDOWS_HELPER = Path(__file__).with_suffix(".ps1").resolve()
RECEIPT = "registry-evidence.local.json"
STATUS = {"before": "BASELINE_READ", "check": "REGISTRY_OK", "drill": "ROLLED_BACK"}
SQL = {"accessSha256": "registry-access.sql", "structureSha256": "registry-schema.sql",
       "migrationSha256": "schema.sql"}
# Do not forward arbitrary driver or process diagnostics.
CODES = {b"REGISTRY_" + code for code in (
    b"IDENTITY", b"ROLE", b"ISOLATION", b"SCHEMA_ACCESS", b"JOB_ACCESS", b"RESULT_ACCESS",
    b"ROW_VISIBILITY", b"DRILL_ACCESS", b"TABLES", b"COLUMNS", b"CONSTRAINTS", b"UNIQUENESS", b"DPAPI",
)}


def validate(raw, database, operations):
    """Accept only the bounded fields produced by the standalone host."""
    code = "EVIDENCE_FORMAT"
    item = json.loads(raw, object_pairs_hook=backup.unique_fields)
    require(isinstance(item, dict) and set(item) == {
        "schema", "operation", "status", "database", "login", "serverVersionNum", "oids",
        "startedUtc", "finishedUtc", "build", "permanent", "restored",
    } and item["schema"] == "registry-evidence-v1", code)
    op = item["operation"]
    require(database in (DEV, TEST) and item["database"] == database and item["login"] == database + "_app"
            and op in operations and (database == TEST or op == "check")
            and item["status"] == STATUS[op], "EVIDENCE_OPERATION")
    require(type(item["serverVersionNum"]) is int and 170000 <= item["serverVersionNum"] < 180000, code)
    ids = item["oids"]
    require(isinstance(ids, dict) and set(ids) == {"dev", "test", "devLogin", "testLogin"}
            and all(type(n) is int and 0 < n < 2**32 for n in ids.values())
            and ids["dev"] != ids["test"] and ids["devLogin"] != ids["testLogin"], code)
    for field in ("startedUtc", "finishedUtc"):
        value = item[field]
        require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value), code)
        datetime.fromisoformat(value)
    require(item["startedUtc"] <= item["finishedUtc"], "EVIDENCE_CLOCK")
    build = item["build"]
    require(isinstance(build, dict) and set(build) == {"commit", "assemblySha256", *SQL}
            and (build["commit"] is None or re.fullmatch("[0-9a-f]{40}", build["commit"])), code)
    for name in ("assemblySha256", *SQL):
        require_id(build[name])
    for name, present in (("permanent", database == TEST), ("restored", op == "drill")):
        group = item[name]
        if not present:
            require(group is None, code)
            continue
        minimum = 1 if name == "restored" else 0
        require(isinstance(group, dict) and set(group) == {"jobs", "results", "sha256"}
                and all(type(group[k]) is int and minimum <= group[k] < 2**31 for k in ("jobs", "results")), code)
        require_id(group["sha256"])
    if op == "drill":
        # Every archived result must be linked to at least one job, each job has at most one result.
        require(item["restored"]["results"] <= item["restored"]["jobs"], "EVIDENCE_ARCHIVE")
    return item


def observe(operation, output, *, root=None, archive=None, digest=None, windows_dpapi=None):
    if windows_dpapi is None:
        database = os.environ.get("STRATEGYLAB_DATABASE")
    else:
        database = {"dev": DEV, "test": TEST}.get(windows_dpapi)
    require(operation in STATUS and (database == TEST or (database == DEV and operation == "check"))
            and (windows_dpapi or os.environ.get("STRATEGYLAB_PASSWORD")), "EVIDENCE_CONFIGURATION")
    require(".." not in output.parts and not output.drive.startswith("\\") and ":" not in output.name
            and not output.is_reserved() and not os.path.lexists(output), "EVIDENCE_DESTINATION")
    _release_parents(output)
    data = b""
    if operation == "drill":
        require(root is not None and archive is not None and digest is not None, "EVIDENCE_ARCHIVE")
        require(not output.resolve().is_relative_to(root.resolve()), "EVIDENCE_DESTINATION")
        data = verified(regular(archive), require_id(digest))
        # Exactly the strict L45 verifier, before a connection can be opened.
        info = backup.verify(root, data)
    else:
        require(root is archive is digest is None, "EVIDENCE_ARCHIVE")

    web = ROOT / "apps/StrategyLab.Web"
    expected = {key: sha(regular(web / file).read_bytes()) for key, file in SQL.items()}
    expected["assemblySha256"] = sha(regular(backup.DLL).read_bytes())
    env = {key: os.environ[key] for key in (
        "PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR", "DOTNET_ROOT", "DOTNET_ROOT_X64",
        "LD_LIBRARY_PATH",
    ) if key in os.environ}
    if windows_dpapi is None:
        env.update(STRATEGYLAB_DATABASE=database, STRATEGYLAB_PASSWORD=os.environ["STRATEGYLAB_PASSWORD"])
        command = ["dotnet", str(backup.DLL), "--registry-evidence", operation]
    else:
        env.update({k: os.environ[k] for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "PATHEXT",
                                              "ProgramFiles", "SystemDrive") if k in os.environ})
        env["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(WINDOWS_HELPER),
                   "-Database", database, "-Operation", operation]
    try:
        result = subprocess.run(command, input=data, capture_output=True, timeout=90, env=env)
    finally:
        env.pop("STRATEGYLAB_PASSWORD", None)
    if result.returncode or result.stderr:
        reason = result.stderr.strip()
        raise DataError(reason.decode("ascii") if reason in CODES else "EVIDENCE_PROBE")
    item = validate(result.stdout, database, (operation,))
    require(all(item["build"][key] == value for key, value in expected.items()), "EVIDENCE_BUILD")
    if operation == "drill":
        require(all(info[k] == v for k, v in item["restored"].items()), "EVIDENCE_ARCHIVE")
    body = encode(item)
    publish(output, {RECEIPT: body})
    return dict(status=item["status"], database=database, serverVersionNum=item["serverVersionNum"],
                finishedUtc=item["finishedUtc"], sha256=sha(body))


def _same_environment(left, right):
    require(left["build"] == right["build"], "EVIDENCE_BUILD")
    require(left["oids"] == right["oids"] and left["serverVersionNum"] == right["serverVersionNum"],
            "EVIDENCE_INSTANCE")


def _compare_rows(earlier, later):
    require(earlier["finishedUtc"] <= later["startedUtc"], "EVIDENCE_CLOCK")
    rows = earlier["permanent"]
    require(rows == later["permanent"], "EVIDENCE_ROWS_CHANGED")
    return "ROWS_MATCH" if rows["jobs"] and rows["results"] else "INCOMPLETE_BASELINE"


def review(dev, dev_digest, test, test_digest, *, before=None, before_digest=None, archive_digest=None,
           after=None, after_digest=None):
    """No password, DLL or archive body required. The caller supplies independent pins."""
    def load(folder, pin, database, operations):
        path = folder / RECEIPT
        _release_parents(path)
        raw = verified(regular(path), require_id(pin))
        return validate(raw, database, operations)

    require((before is None) == (before_digest is None), "EVIDENCE_BASELINE")
    require((after is None) == (after_digest is None), "EVIDENCE_AFTER")
    left = load(dev, dev_digest, DEV, ("check",))
    right = load(test, test_digest, TEST, ("check", "drill"))
    _same_environment(left, right)
    restored = right["restored"]
    require(archive_digest == (restored["sha256"] if restored else None), "EVIDENCE_ARCHIVE")
    comparison = "NO_BASELINE"
    if before is not None:
        prior = load(before, before_digest, TEST, ("before",))
        require(prior["oids"] == right["oids"], "EVIDENCE_INSTANCE")
        comparison = _compare_rows(prior, right)
    result = dict(status="REGISTRY_EVIDENCE_CHECKED", accepted=False, migrationExecutionVerified=False,
                  devSha256=dev_digest, testSha256=test_digest, beforeSha256=before_digest,
                  devCheckedUtc=left["finishedUtc"], testCheckedUtc=right["finishedUtc"],
                  testOid=right["oids"]["test"], testStartedUtc=right["startedUtc"],
                  serverVersionNum=right["serverVersionNum"], build=right["build"],
                  permanent=right["permanent"], comparison=comparison,
                  drill="ROLLED_BACK" if restored else "NOT_RUN", restored=restored)
    if after is not None:
        # The drill reads permanent rows before restoring into temporary tables.
        require(restored is not None, "EVIDENCE_AFTER")
        post = load(after, after_digest, TEST, ("check",))
        _same_environment(right, post)
        result.update(afterSha256=after_digest, afterStartedUtc=post["startedUtc"],
                      afterCheckedUtc=post["finishedUtc"], afterComparison=_compare_rows(right, post))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="operation", required=True)
    for op, description in (
        ("before", "Record permanent test rows before a migration, skipping the current structure check"),
        ("check", "Check one login, permissions and structure on the selected database"),
        ("drill", "Check the test login and verify temporary recovery with rollback"),
    ):
        cmd = actions.add_parser(op, allow_abbrev=False, help=description)
        cmd.add_argument("--output", type=Path, required=True, help="New receipt directory")
        cmd.add_argument("--windows-dpapi", choices=("dev", "test") if op == "check" else ("test",),
                         help="Use one local operator DPAPI file instead of environment credentials")
        if op == "drill":
            cmd.add_argument("--root", type=Path, required=True)
            cmd.add_argument("--file", type=Path, required=True)
            cmd.add_argument("--sha256", required=True)
    verify = actions.add_parser("review", allow_abbrev=False, help="Verify pinned receipts offline")
    for name in ("dev", "test", "before"):
        verify.add_argument("--" + name, type=Path, required=name != "before")
        verify.add_argument("--" + name + "-sha256", required=name != "before")
    verify.add_argument("--after", type=Path, help="Test check receipt collected after the drill rolled back")
    verify.add_argument("--after-sha256", help="Independent pin required with --after")
    verify.add_argument("--archive-sha256", help="Required for a drill receipt")
    args = parser.parse_args(argv)
    try:
        if args.operation == "review":
            result = review(args.dev, args.dev_sha256, args.test, args.test_sha256, before=args.before,
                            before_digest=args.before_sha256, archive_digest=args.archive_sha256,
                            after=args.after, after_digest=args.after_sha256)
        elif args.operation == "drill":
            result = observe("drill", args.output, root=args.root, archive=args.file, digest=args.sha256,
                             windows_dpapi=args.windows_dpapi)
        else:
            result = observe(args.operation, args.output, windows_dpapi=args.windows_dpapi)
    except backup.INPUT_ERRORS as exc:
        code = str(exc).split()[0] if isinstance(exc, DataError) else "EVIDENCE_INPUT"
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
