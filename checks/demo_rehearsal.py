"""Run or verify the offline synthetic LEAN, search and refusal rehearsal."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import compare_lean  # noqa: E402
import dataset  # noqa: E402
import decision_journal as journal  # noqa: E402
import demo_history  # noqa: E402
import history  # noqa: E402
import lean_replay  # noqa: E402
import review_packet  # noqa: E402
import search  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, require  # noqa: E402
from contracts import unique_object  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from vision import DAY, SCORE, START, STOP, SYMBOLS, VALIDATION_END, DataError, encode, sha  # noqa: E402

MANIFEST = "rehearsal.json"


def protected_tree(rehearsal):
    """Keep sibling reports and controls intact even when run from inside data-kit."""
    root = rehearsal.absolute()
    return root.parent if root.name.lower() == "data-kit" else root


def inventory(root, expected=None):
    """Hash regular files only. Never use paths supplied by a manifest."""
    files = {}
    pending = [root]
    while pending:
        folder = pending.pop()
        dataset._release_entry(folder, folder=True)
        entries = list(folder.iterdir())
        require(entries, "DEMO_CONTENTS")
        for path in entries:
            if stat.S_ISDIR(path.lstat().st_mode):
                pending.append(path)
                continue
            dataset._release_entry(path)
            if path == root / MANIFEST:
                continue
            name = path.relative_to(root).as_posix()
            require(expected is None or name in expected, "DEMO_CONTENTS")
            # A finished rehearsal has closed rollback-mode databases. Do not
            # open an active journal or let a verifier create SQLite sidecars.
            require(not path.name.startswith("decisions.sqlite3-"), "DEMO_JOURNAL")
            with path.open("rb") as stream:
                if path.name == "decisions.sqlite3":
                    require(stream.read(20)[18:] == b"\x01\x01", "DEMO_JOURNAL")
                    stream.seek(0)
                files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return files


def profile(data, comparison, *, validation):
    """Reconstruct the evidence from the exact reports and input profiles."""
    reports = data / "reports"
    check = journal.metadata(reports / "comparison" / require_id(comparison) / "comparison.json", comparison)
    mode = "validation" if validation else "development"
    begin, end = (STOP, VALIDATION_END) if validation else (SCORE, STOP)
    source = data / "validation" if validation else data
    version, replay = require_id(check["dataset"]), require_id(check["replay"])
    require(dataset.read_dataset(source, version, validation=validation).demo is True
            and dataset.latest(source) == version, "DEMO_SCOPE")
    folder = reports / "lean" / replay
    engine = journal.metadata(folder / "manifest.json", replay)
    require(engine["dataset"] == version and engine["mode"] == mode
            and engine["engine"] == "LEAN portfolio", "DEMO_ENGINE")
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        verified(folder / name, engine["files"][name])
    days = (end - begin).days
    cases = [dict(symbol=symbol, rule=rule, bars=days, issues=[])
             for symbol in SYMBOLS for rule in lean_replay.rules_for(symbol, validation)]
    expected = dict(status="MATCH", scenarios=len(cases), bars=days * len(cases), differences=0)
    require(check["mode"] == mode and check["first_error"] is None
            and check["tolerance_usdt"] == float(compare_lean.TOLERANCE)
            and encode(check["cases"]) == encode(cases)
            and encode({k: check[k] for k in expected}) == encode(expected), "DEMO_COMPARISON")
    return dict(dataset=version, first=str(START), last=str(end - DAY), rowsPerSymbol=(end - START).days,
                replay=replay, comparison=comparison, **expected)


def evidence(root, files, development, report, packet, receipt):
    data, backup, restored = root / "data", root / "backup", root / "restored"
    for folder in (root, data, data / "validation", backup, restored):
        require((folder / DEMO).read_bytes() == LABEL, "DEMO_SCOPE")
    pins = (require_id(packet), "demo", require_id(receipt))
    saved = journal.verify(data, *pins)
    copy = journal.verify_backup(backup, *pins)
    recovered = journal.verify(restored, *pins)
    require(saved == recovered == dict(copy, status="VERIFIED"), "DEMO_RESTORE")
    development = profile(data, development, validation=False)
    validation = profile(data, saved["comparison"], validation=True)
    folder = data / "reports" / require_id(report)
    history_meta = journal.metadata(folder / "manifest.json", report)
    require(history_meta["demo"] is True and history_meta["dataset"] == development["dataset"]
            and history_meta["scored_rows"] == development["bars"]
            and history_meta["scenarios"] == development["scenarios"], "DEMO_REPORT")
    for name in ("report.md", "results.csv", "trades.csv", "trace.csv"):
        verified(folder / name, history_meta["files"][name])
    development.update(report=report, fills=history_meta["fills"])
    folder = data / "search" / saved["search"]
    summary = journal.metadata(folder / "summary.json", saved["search"])
    require(summary["source"].startswith("DEMO"), "DEMO_SCOPE")
    verified(folder / "bootstrap.json", summary["bootstrap"])
    # journal.verify has already checked every row ID against the frozen grid.
    for row in summary["rows"]:
        verified(folder / (row["id"] + ".json"), row["hash"])
    return dict(schema=1, scope="demo", protocol=saved["protocol"], development=development,
                validation=validation, search=saved["search"], packet=packet, receipt=receipt,
                decision=saved["decision"], checkedRules=saved["checked_rules"],
                disclosureAuthorized=saved["disclosure_authorized"],
                holdoutRead=saved["holdout_read_by_this_decision"],
                backup=copy["status"], restored=recovered["status"], files=files)


def verify(root, digest):
    """Verify a transferred tree without executing .NET or publishing reports."""
    require_id(digest)
    require(".." not in root.parts, "DEMO_CONTENTS")
    dataset._release_parents(root)
    dataset._release_entry(root, folder=True)
    root = root.resolve(strict=True)
    dataset._release_entry(root / MANIFEST)
    raw = verified(root / MANIFEST, digest)
    info = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(info["files"], dict), "DEMO_INDEX")
    files = inventory(root, info["files"])
    require(files == info["files"], "DEMO_CONTENTS")
    dev = info["development"]
    actual = evidence(root, files, dev["comparison"], dev["report"], info["packet"], info["receipt"])
    require(encode(actual) == raw, "DEMO_INDEX")
    return actual


def rehearse(root):
    require(search.protocol()["holdout_enabled"] is False, "DEMO_PROTOCOL")
    data = root / "data"
    generated = demo_history.create(data)
    development = generated["development"]["dataset"]
    validation = generated["validation"]["dataset"]
    report = Path(history.backtest(data, development)["report"]).parent.name
    digest = search.search(data, search.FIXED, validation)

    def compare(version, *, validation):
        replay = lean_replay.replay(data, version, validation=validation)
        result = compare_lean.compare(data, replay)
        require(result["status"] == "MATCH", "DEMO_COMPARISON")
        return result["digest"]

    development_check = compare(development, validation=False)
    validation_check = compare(validation, validation=True)
    review = review_packet.prepare(data, digest, validation_check)
    require(review["status"] == "NO_CANDIDATE" and review["disclosure_authorized"] is False, "DEMO_REVIEW")
    packet = review["packet"]
    receipt = journal.record(data, packet, "demo")["receipt"]
    journal.transfer(data, root / "backup", packet, "demo", receipt, restore=False)
    journal.transfer(root / "backup", root / "restored", packet, "demo", receipt, restore=True)
    return evidence(root, inventory(root), development_check, report, packet, receipt)


def create(destination):
    require(not os.path.lexists(destination) and ".." not in destination.parts, "DEMO_DESTINATION")
    require(dataset.DLL.is_file() and lean_replay.DLL.is_file(), "DEMO_BUILD")
    dataset._release_parents(destination, create=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".rehearsal-") as temp:
        root = Path(temp).resolve() / "demo"
        root.mkdir()
        (root / DEMO).write_bytes(LABEL)
        raw = encode(rehearse(root))
        (root / MANIFEST).write_bytes(raw)
        digest = sha(raw)
        result = verify(root, digest)
        publish_new(root, destination, "DEMO_DESTINATION")
    return result, digest


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--destination", type=Path, help="New private DEMO directory")
    action.add_argument("--verify", type=Path, help="Existing rehearsal directory")
    cli.add_argument("--sha256", help="Independently saved SHA-256 of rehearsal.json")
    args = cli.parse_args(argv)
    if (args.verify is None) != (args.sha256 is None):
        cli.error("--verify requires --sha256 and vice versa")
    try:
        if args.verify is not None:
            result, digest = verify(args.verify, args.sha256), args.sha256
            status = "DEMO_VERIFIED"
        else:
            result, digest = create(args.destination)
            status = "DEMO_REHEARSED"
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError, RuntimeError,
            sqlite3.Error, subprocess.SubprocessError) as error:
        code = str(error).split()[0] if isinstance(error, DataError) and str(error) else "DEMO_INVALID"
        print(json.dumps(dict(error=code, scope="demo")), file=sys.stderr)
        return 3
    print(json.dumps(dict(status=status, manifestSha256=digest,
                          **{k: v for k, v in result.items() if k != "files"})))
    return 0


if __name__ == "__main__":
    sys.exit(main())
