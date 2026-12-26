"""Rehearse six accelerated controls after a pinned DEMO refusal. No calendar credit."""

import argparse
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import demo_rehearsal as demo  # noqa: E402
import recover_paper as recovery  # noqa: E402
import dataset  # noqa: E402
import decision_journal as journal  # noqa: E402
import paper  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, check_contents, require  # noqa: E402
from dataset import require_id, verified  # noqa: E402
from paper_review import review  # noqa: E402
from vision import DAY, SCORE, STOP, SYMBOLS, DataError, encode, sha  # noqa: E402

MANIFEST = "controls.json"
CUT = date(2019, 12, 31)
ACCOUNTS = [(symbol[:3], rule) for symbol in SYMBOLS for rule in ("cash", "hold", "sma20")]


def pins(report, *, complete):
    last = STOP - DAY if complete else CUT
    require(report["status"] == "MATCH" and report["differences"] == 0
            and report["first_error"] is None and report["paused"] is False
            and report["complete"] is complete and report["last_day"] == str(last)
            and report["days"] == len(report["rows"]) == (last - SCORE).days + 1,
            "CONTROLS_COMPARISON")
    return dict(head=report["head"], digest=sha(encode(report)), days=report["days"], last_day=str(last))


def account_name(symbol, rule):
    return Path("accounts") / f"{symbol}-{rule}"


def restart(work, output, version, symbol, rule):
    """Close the first journal, rebuild only its pinned prefix, continue that copy."""
    first = work / "initial"
    restored = work / f"{symbol}-{rule}"
    with closing(sqlite3.connect(first / recovery.DATABASE)) as db:
        stream = paper.Journal(db, *paper.inputs(first, version, symbol, rule))
        stream.apply("replay", CUT)
        checkpoint = pins(review(stream), complete=False)
    result = recovery.execute(first, checkpoint["head"], checkpoint["digest"], restored)
    require(result["status"] == "RESTORED" and result["comparison"] == "MATCH"
            and result["complete"] is False, "CONTROLS_RESTORE")
    with closing(sqlite3.connect(restored / recovery.DATABASE)) as db:
        stream = paper.Journal(db, *paper.inputs(restored, version, symbol, rule))
        require(stream.head == checkpoint["head"], "CONTROLS_RESTORE")
        stream.apply("replay")
        final = pins(review(stream), complete=True)
    # The standard single-account export contains just the final report and view.
    result = recovery.execute(restored, final["head"], final["digest"], output / account_name(symbol, rule))
    require(result["status"] == "RESTORED" and result["comparison"] == "MATCH"
            and result["complete"] is True, "CONTROLS_RESTORE")
    return checkpoint


def continuous(root, version, symbol, rule, checkpoint):
    """Rebuild reference pins without pausing, closing or restoring the reference account."""
    relative = account_name(symbol, rule)
    folder = root / relative
    spec, bars = paper.inputs(folder, version, symbol, rule)
    require(spec["mode"] == "DEMO" and spec["playback"] == "accelerated"
            and spec["bps"] == 10 and spec["initial"] == 10000, "CONTROLS_SPEC")
    with closing(sqlite3.connect(":memory:")) as db:
        stream = paper.Journal(db, spec, bars)
        stream.apply("replay", CUT)
        require(encode(pins(review(stream), complete=False)) == encode(checkpoint), "CONTROLS_CHECKPOINT")
        stream.apply("replay")
        report = review(stream)
        final = pins(report, complete=True)
    # Both the complete event chain and every daily field of the persisted
    # report must match the uninterrupted reference, including the final MARK.
    saved = recovery.execute(folder, final["head"], final["digest"])
    require(saved["status"] == "VERIFIED" and saved["comparison"] == "MATCH"
            and saved["complete"] is True and saved["differences"] == 0, "CONTROLS_COMPARISON")
    return dict(symbol=spec["symbol"], rule=rule, bps=spec["bps"], initial=spec["initial"],
                stream=saved["stream"], checkpoint=checkpoint, **final,
                comparison=saved["comparison"], complete=saved["complete"], differences=saved["differences"],
                report=(relative / "paper/reports" / final["digest"] / "review.json").as_posix(),
                html=(relative / "paper/views" / saved["view"] / "review.html").as_posix(),
                **{key: report[key] for key in ("blocked", "fills", "costs", "max_drawdown_pct")})


def refusal(root, pin, files):
    """Tie the portable refusal and development files to the original rehearsal inventory."""
    source = journal.metadata(root / demo.MANIFEST, require_id(pin))
    backup = root / "backup"
    saved = journal.verify_backup(backup, source["packet"], "demo", source["receipt"])
    require(type(source["schema"]) is int and source["schema"] == 1
            and source["scope"] == "demo" and source["decision"] == saved["decision"] == "NO_CANDIDATE"
            and source["disclosureAuthorized"] is False and source["holdoutRead"] is False
            and source["backup"] == saved["status"] and source["restored"] == "VERIFIED"
            and source["development"]["status"] == source["validation"]["status"] == "MATCH"
            and source["validation"]["dataset"] == saved["dataset"] and source["search"] == saved["search"]
            and source["protocol"] == saved["protocol"] and source["checkedRules"] == saved["checked_rules"]
            and source["validation"]["replay"] == saved["lean"]
            and source["validation"]["comparison"] == saved["comparison"], "CONTROLS_DECISION")
    require((root / DEMO).read_bytes() == (backup / DEMO).read_bytes() == LABEL, "DEMO_SCOPE")
    names = {Path(DEMO), *journal.report_paths(saved)}
    check_contents(backup, names, "decision.json")
    for item in [*names, Path("decision.json")]:
        key = (Path("backup") / item).as_posix()
        require(files[key] == source["files"][key], "CONTROLS_SOURCE")
    version = require_id(source["development"]["dataset"])
    return source, version


def evidence(root, pin, checkpoints, files):
    source, version = refusal(root, pin, files)
    require({p.name for p in (root / "accounts").iterdir()} == {f"{s}-{r}" for s, r in ACCOUNTS},
            "CONTROLS_CONTENTS")
    accounts = []
    for (symbol, rule), checkpoint in zip(ACCOUNTS, checkpoints, strict=True):
        relative = account_name(symbol, rule)
        folder = root / relative
        members = set()
        recovery.snapshot(folder, None, version, members)
        for name in members:
            require(files[(relative / name).as_posix()] == source["files"][(Path("data") / name).as_posix()],
                    "CONTROLS_SOURCE")
        require(dataset.read_dataset(folder, version).demo is True, "DEMO_SCOPE")
        accounts.append(continuous(root, version, symbol, rule, checkpoint))
    return dict(schema=1, rehearsalSha256=pin, packet=source["packet"], receipt=source["receipt"],
                decision=source["decision"], dataset=version, mode="DEMO", playback="accelerated",
                accepted=False, calendarDays=0, disclosureAuthorized=False, holdoutRead=False,
                bps=10, initial=10000.0, accounts=accounts, files=files)


def verify(root, digest):
    """Verify the standalone copy. Only temporary in-memory reference accounts are written."""
    require_id(digest)
    require(".." not in root.parts, "CONTROLS_CONTENTS")
    dataset._release_parents(root)
    dataset._release_entry(root, folder=True)
    root = root.resolve(strict=True)
    require({p.name for p in root.iterdir()} == {MANIFEST, demo.MANIFEST, DEMO, "backup", "accounts"},
            "CONTROLS_CONTENTS")
    dataset._release_entry(root / MANIFEST)
    dataset._release_entry(root / demo.MANIFEST)
    info = journal.metadata(root / MANIFEST, digest)
    # demo.inventory excludes rehearsal.json. The refusal check pins it separately.
    require(isinstance(info["files"], dict) and MANIFEST not in info["files"]
            and isinstance(info["accounts"], list) and len(info["accounts"]) == len(ACCOUNTS),
            "CONTROLS_INDEX")
    expected = info["files"] | {MANIFEST: digest}
    require(demo.inventory(root, expected) == expected, "CONTROLS_CONTENTS")
    actual = evidence(root, info["rehearsalSha256"], [a["checkpoint"] for a in info["accounts"]], info["files"])
    require(sha(encode(actual)) == digest, "CONTROLS_INDEX")
    return actual


def create(source, pin, destination):
    require_id(pin)
    require(not os.path.lexists(destination) and ".." not in destination.parts
            and not destination.resolve().is_relative_to(source.resolve()), "CONTROLS_DESTINATION")
    original = demo.verify(source, pin)
    require(original["decision"] == "NO_CANDIDATE" and original["scope"] == "demo"
            and original["disclosureAuthorized"] is False, "CONTROLS_DECISION")
    dataset._release_parents(destination, create=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".controls-") as tmp:
        work = Path(tmp).resolve()
        root = work / "export"
        (root / "accounts").mkdir(parents=True)
        (root / DEMO).write_bytes(LABEL)
        (root / demo.MANIFEST).write_bytes(verified(source / demo.MANIFEST, pin))
        data = source / "data"
        journal.transfer(data, root / "backup", original["packet"], "demo", original["receipt"], restore=False)
        version = original["development"]["dataset"]
        (work / "initial/paper").mkdir(parents=True)
        recovery.snapshot(data.resolve(), work / "initial", version, set())
        checkpoints = [restart(work, root, version, s, r) for s, r in ACCOUNTS]
        result = evidence(root, pin, checkpoints, demo.inventory(root))
        body = encode(result)
        (root / MANIFEST).write_bytes(body)
        digest = sha(body)
        verify(root, digest)
        publish_new(root, destination, "CONTROLS_DESTINATION")
    return result, digest


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--rehearsal", type=Path, help="Verified DEMO rehearsal")
    action.add_argument("--verify", type=Path, help="Standalone controls directory")
    cli.add_argument("--sha256", required=True, help="SHA-256 of the input manifest")
    cli.add_argument("--destination", type=Path, help="New directory outside the rehearsal")
    args = cli.parse_args(argv)
    if (args.rehearsal is None) != (args.destination is None):
        cli.error("--rehearsal requires --destination and vice versa")
    try:
        if args.verify is not None:
            result, digest = verify(args.verify, args.sha256), args.sha256
            status = "DEMO_CONTROLS_VERIFIED"
        else:
            result, digest = create(args.rehearsal, args.sha256, args.destination)
            status = "DEMO_CONTROLS_REHEARSED"
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError, RuntimeError,
            sqlite3.Error) as error:
        code = str(error).split()[0] if isinstance(error, DataError) and str(error) else "CONTROLS_INVALID"
        print(json.dumps(dict(error=code, mode="DEMO")), file=sys.stderr)
        return 3
    print(json.dumps(dict(status=status, manifestSha256=digest,
                          **{k: v for k, v in result.items() if k != "files"})))
    return 0


if __name__ == "__main__":
    sys.exit(main())
