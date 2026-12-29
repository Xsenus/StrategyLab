"""Stage a private, self-contained Forward history for offline replay."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import forward
import forward_audit
import forward_feed as feed
import forward_rules as rules
from atomic_directory import publish_new
from bundle_files import DEMO, LABEL, Members, check_contents, marked, require
from dataset import _release_parents, bounded_bytes, require_id
from vision import DataError, encode, sha

INDEX = "forward-copy.local.json"
MAX_INDEX = 64 * 1024 * 1024


def inventory(root, day, pin, stage=None):
    """Derive paths from the pinned chain. Never open paths listed by a supplied index."""
    plan, key, reports = forward_audit.history(root, day, pin)
    require(
        plan["schema"] == "forward-plan-v1" and set(plan["rows"]) == set(feed.ASSETS),
        "FORWARD_COPY_PLAN",
    )
    files = {}
    members = Members(root, stage, files)
    demo = marked(root)
    if demo:
        if stage is None:
            require(
                bounded_bytes(root / DEMO, len(LABEL), "FORWARD_COPY_LABEL") == LABEL,
                "FORWARD_COPY_LABEL",
            )
        (members / DEMO).record(LABEL)
    folder = members / "forward"
    market = folder / "market"
    snapshots = set()

    def take(member, limit, expected=None):
        data = bounded_bytes(root / member.relative, limit, "FORWARD_COPY_SIZE")
        if expected is not None:
            require(sha(data) == require_id(expected), "FORWARD_COPY_HASH")
        return member.record(data)

    def record(member, digest):
        require(take(member / "sha256", 64) == digest.encode(), "FORWARD_COPY_HASH")
        return json.loads(take(member / "report.json", forward.LIMIT, digest))

    def snapshot(asset, digest, until):
        require(asset in feed.ASSETS, "FORWARD_COPY_ASSET")
        require_id(digest)
        identity = (asset, digest, until)
        if identity in snapshots:
            return
        file = market / "snapshots" / digest / "manifest.json"
        meta = json.loads(take(file, 2**20, digest))
        require(
            meta["asset"] == asset
            and meta["until"] == until.isoformat()
            and meta["schema"] == feed.SCHEMA,
            "FORWARD_COPY_MANIFEST",
        )
        for source in meta["sources"]:
            period = source["period"]
            name = feed._path(asset, period).rsplit("/", 1)[1]
            cache = market / "cache" / asset / period
            archive = cache / name
            previous = files.get(archive.relative.as_posix())
            if previous is None:
                take(archive, feed.LIMIT, source["sha256"])
                take(cache / (name + ".CHECKSUM"), 256)
            else:
                require(previous["sha256"] == source["sha256"], "FORWARD_COPY_CONFLICT")
        # Reconstruct each manifest from the exact pages in the finished copy.
        if stage is None:
            bars = feed.load(root, asset, digest)
            rules.check_bars(bars, until)
            require(
                rules.fingerprint(bars, rules.CUT) == plan["rows"][asset]["prefix"],
                "FORWARD_TRAINING_CHANGED",
            )
        snapshots.add(identity)

    record(folder / "plan", key)
    for asset, item in plan["rows"].items():
        snapshot(asset, item["training"], rules.CUT)
    for name, digest in reports.items():
        report = record(folder / "reports" / name, digest)
        until = max(date.fromisoformat(name) - forward.DAY, rules.FIRST_END)
        for asset, value in report["snapshots"].items():
            snapshot(asset, value, until)
    require(marked(root) == demo, "FORWARD_COPY_CHANGED")
    return dict(
        schema="forward-copy-v1",
        demoMarker=demo,
        plan=key,
        day=day,
        sha256=pin,
        reports=len(reports),
        snapshots=len(snapshots),
        files=files,
    )


def verify(root, digest):
    raw = bounded_bytes(root / INDEX, MAX_INDEX, "FORWARD_COPY_SIZE")
    require(sha(raw) == require_id(digest), "FORWARD_COPY_INDEX")
    index = json.loads(raw)
    actual = inventory(root, index["day"], index["sha256"])
    require(encode(actual) == raw, "FORWARD_COPY_CONTENT")
    check_contents(root, actual["files"], INDEX)
    files = actual.pop("files")
    # Replay may take minutes. Earlier inputs can change while a later snapshot
    # is being rebuilt. Only follow paths derived from the verified history.
    for name, info in files.items():
        data = bounded_bytes(root / name, info["bytes"], "FORWARD_COPY_CHANGED")
        require(sha(data) == info["sha256"], "FORWARD_COPY_CHANGED")
    check_contents(root, files, INDEX)
    require(
        bounded_bytes(root / INDEX, MAX_INDEX, "FORWARD_COPY_CHANGED") == raw,
        "FORWARD_COPY_CHANGED",
    )
    return dict(
        status="FORWARD_COPY_VERIFIED",
        manifestSha256=digest,
        files=len(files),
        bytes=sum(r["bytes"] for r in files.values()),
        **actual,
    )


def create(root, day, pin, destination):
    require(
        not os.path.lexists(destination)
        and not destination.resolve().is_relative_to(root.resolve()),
        "FORWARD_COPY_DESTINATION",
    )
    _release_parents(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".pending-forward-") as tmp:
        stage = Path(tmp) / "copy"
        raw = encode(inventory(root, day, pin, stage))
        require(len(raw) <= MAX_INDEX, "FORWARD_COPY_SIZE")
        (stage / INDEX).write_bytes(raw)
        result = verify(stage, sha(raw))
        publish_new(stage, destination, "FORWARD_COPY_DESTINATION")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("create")
    build.add_argument("day")
    build.add_argument("--destination", required=True, type=Path)
    for cmd in (build, commands.add_parser("verify")):
        cmd.add_argument("--root", required=True, type=Path)
        cmd.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "create":
            result = create(args.root, args.day, args.sha256, args.destination)
        else:
            result = verify(args.root, args.sha256)
    except forward_audit.Difference as exc:
        result = exc.detail
    except DataError as exc:
        result = dict(status=str(exc).split()[0])
    except OSError:
        result = dict(status="FORWARD_COPY_STORAGE")
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError, ArithmeticError):
        result = dict(status="FORWARD_COPY_DATA")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "FORWARD_COPY_VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
