"""Preserve three pinned nights for a private, offline L28 review."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import night_series as series  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, Members, check_contents, recheck, require  # noqa: E402
from dataset import _release_parents, bounded_bytes, require_id  # noqa: E402
from night_audit import RULES, AuditError, parse  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

INDEX = "nights.local.json"
JOURNAL = "journal.local.json"
MIB = 1024 * 1024


def collect(root, journal, digest, stage=None):
    """Only follow hashes, known rule identifiers and fixed names, never index paths."""
    files = {}
    members = Members(root, stage, files)

    def pinned(path, member, key, limit=MIB):
        require_id(key)
        data = bounded_bytes(path, limit, "NIGHT_FILE_SIZE")
        require(sha(data) == key, "NIGHT_FILE_HASH")
        return parse(member.record(data))

    book = pinned(journal, members / JOURNAL, digest)
    require(
        book["scope"] in series.SCOPES and isinstance(book["nights"], list) and len(book["nights"]) == 3,
        "NIGHT_JOURNAL",
    )
    series.check_scope(root, book["scope"])
    if book["scope"] == "demo":
        # Normalize the marker. Do not copy unrelated free text from the source.
        if stage is None:
            require(bounded_bytes(root / DEMO, len(LABEL), "NIGHT_LABEL") == LABEL, "NIGHT_LABEL")
        (members / DEMO).record(LABEL)
    for item in book["nights"]:
        key = require_id(item["evidence"])
        evidence = members / "reports" / "night-evidence" / key / "night.json"
        job = pinned(root / evidence.relative, evidence, key, 4 * MIB)["job"]
        pin = require_id(job["digest"])
        report = members / "search" / pin
        summary = report / "summary.json"
        rows = pinned(root / summary.relative, summary, pin, 8 * MIB)["rows"]
        require(isinstance(rows, list) and len(rows) in (3, 6), "NIGHT_VARIANTS")
        for row in rows:
            require(row["id"] in RULES, "NIGHT_RULE")
            detail = report / (row["id"] + ".json")
            pinned(root / detail.relative, detail, row["hash"], 16 * MIB)
        if book["scope"] == "observation":
            version = require_id(job["dataset"])
            manifest = members / "versions" / version / "manifest.json"
            pinned(root / manifest.relative, manifest, version, 4 * MIB)
    return dict(schema="night-bundle-v1", journal=digest, scope=book["scope"], files=files)


def verify(root, digest):
    raw = bounded_bytes(root / INDEX, MIB, "NIGHT_INDEX_SIZE")
    require(sha(raw) == require_id(digest), "NIGHT_INDEX_HASH")
    index = collect(root, root / JOURNAL, parse(raw)["journal"])
    require(encode(index) == raw, "NIGHT_INDEX")
    check_contents(root, index["files"], INDEX)
    review = series.review(root, root / JOURNAL, index["journal"])
    require(review["sourceCheck"] != "UNCONFIRMED", "NIGHT_SOURCE")
    recheck(root, index["files"], INDEX, raw, "NIGHT_BUNDLE_CHANGED")
    return dict(
        status="NIGHT_BUNDLE_VERIFIED",
        manifestSha256=digest,
        files=len(index["files"]),
        scope=index["scope"],
        review=review,
        accepted=False,
    )


def create(root, journal, digest, destination):
    require(
        not os.path.lexists(destination) and not destination.resolve().is_relative_to(root.resolve()),
        "NIGHT_DESTINATION",
    )
    _release_parents(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pending-nights-") as tmp:
        stage = Path(tmp) / "copy"
        raw = encode(collect(root, journal, digest, stage))
        (stage / INDEX).write_bytes(raw)
        result = verify(stage, sha(raw))
        publish_new(stage, destination, "NIGHT_DESTINATION")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("create")
    build.add_argument("--journal", required=True, type=Path)
    build.add_argument("--destination", required=True, type=Path)
    for cmd in (build, commands.add_parser("verify")):
        cmd.add_argument("--root", required=True, type=Path)
        cmd.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "create":
            result = create(args.root, args.journal, args.sha256, args.destination)
        else:
            result = verify(args.root, args.sha256)
    except (AuditError, DataError) as exc:
        result = dict(status=str(exc).split()[0], accepted=False)
    except OSError:
        result = dict(status="NIGHT_STORAGE", accepted=False)
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
        result = dict(status="NIGHT_DATA", accepted=False)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "NIGHT_BUNDLE_VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
