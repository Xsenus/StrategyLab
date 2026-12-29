"""Preserve a pinned League history and replay every season and paired comparison."""

import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from atomic_directory import publish_new
from bundle_files import DEMO, LABEL, Members, check_contents, marked, regular, require
from dataset import _release_parents, bounded_bytes, require_id
import forward
import league
import league_benchmark as benchmark
import league_feed as feed
from search_checkpoint import compact
from vision import DataError, encode, sha

INDEX = "league-copy.local.json"
MAX_INDEX = 64 << 20


def _archive(market, asset, period, kind, expected):
    name = feed._url(asset, period, kind).rsplit("/", 1)[1]
    folder = market / "cache" / asset / period / kind
    target = folder / name
    previous = target.files.get(target.relative.as_posix())
    require_id(expected)
    if previous is not None:
        require(previous["sha256"] == expected, "LEAGUE_COPY_CONFLICT")
        return
    source = market.root / folder.relative
    # Match league_feed._archive, but materialize shared prices under league/.
    # Never depend on a second installation's Forward cache.
    if kind == "klines" and folder.stage is not None and not source.exists():
        source = market.root / "forward" / "market" / "cache" / asset / period
    raw = bounded_bytes(source / name, feed.price.LIMIT, "LEAGUE_COPY_SIZE")
    proof = bounded_bytes(source / (name + ".CHECKSUM"), 256, "LEAGUE_COPY_SIZE")
    require(sha(raw) == expected == feed._proof(name, proof), "LEAGUE_COPY_ARCHIVE")
    target.record(raw)
    (folder / (name + ".CHECKSUM")).record(proof)


def _snapshot(market, asset, digest, end):
    member = market / "snapshots" / require_id(digest) / "manifest.json"
    raw = bounded_bytes(member.root / member.relative, 1 << 20, "LEAGUE_COPY_SIZE")
    require(sha(raw) == digest, "LEAGUE_COPY_HASH")
    meta = json.loads(member.record(raw))
    require(
        meta["asset"] == asset
        and meta["schema"] == feed.SCHEMA
        and meta["until"] == end,
        "LEAGUE_COPY_MANIFEST",
    )
    for source in meta["sources"]:
        period = source["month"]
        _archive(market, asset, period, "klines", source["klines"])
        _archive(market, asset, period, "fundingRate", source["funding"])
        for day, pin in source["repairs"].items():
            _archive(market, asset, day, "klines", pin)


class MissingRecord(FileNotFoundError):
    """Expose the validated release name without printing a private path."""

    def __init__(self, relative):
        super().__init__("LEAGUE_COPY_MISSING")
        self.section = relative.parent.name
        self.day = relative.name


def _record(folder):
    path = folder.root / folder.relative
    try:
        raw = bounded_bytes(path / "report.json", forward.LIMIT, "LEAGUE_COPY_SIZE")
        receipt = bounded_bytes(path / "sha256", 64, "LEAGUE_COPY_SIZE")
    except FileNotFoundError as exc:
        raise MissingRecord(folder.relative) from exc
    digest = sha(raw)
    require(receipt == digest.encode(), "LEAGUE_COPY_HASH")
    (folder / "sha256").record(receipt)
    return json.loads((folder / "report.json").record(raw)), digest


def inventory(root, day, pin, stage=None):
    """Derive all filenames from the selected local chain, never from an index."""
    league.valid_day(day)
    require_id(pin)
    files = {}
    members = Members(root, stage, files)
    demo = marked(root)
    if demo:
        if stage is None:
            require(
                bounded_bytes(root / DEMO, len(LABEL), "LEAGUE_COPY_LABEL") == LABEL,
                "LEAGUE_COPY_LABEL",
            )
        (members / DEMO).record(LABEL)
    folder = members / "league"
    reports = root / "league" / "reports"
    _release_parents(reports)
    regular(reports, folder=True)
    names = sorted(
        p.name for p in reports.iterdir() if p.name[:1].isdigit() and p.name <= day
    )
    require(day in names, "LEAGUE_COPY_DAY")
    history = {}
    previous = prior = None
    seasons = []
    snapshots = []
    for name in names:
        end = league.cycle(name).isoformat()
        report, digest = _record(folder / "reports" / name)
        require(
            report["day"] == name
            and report["previous"] == previous
            and report["schema"] == "league-v1"
            and report["until"] == end,
            "LEAGUE_COPY_CHAIN",
        )
        if prior is not None and prior["until"] == end:
            require(
                compact(report) == compact(dict(prior, day=name, previous=previous)),
                "LEAGUE_COPY_ALIAS",
            )
        else:
            require(report["decided"] == name, "LEAGUE_COPY_SEASON")
            slate, key = _record(folder / "slates" / end)
            require(
                key == report["slate"]
                and slate["until"] == end
                and slate["predecessor"] == (prior["slate"] if prior else None)
                and set(slate["snapshots"]) == set(feed.ASSETS),
                "LEAGUE_COPY_SLATE",
            )
            comparison, _ = _record(folder / "comparisons" / name)
            require(
                comparison["day"] == name
                and comparison["report"] == digest
                and comparison["slate"] == key,
                "LEAGUE_COPY_COMPARISON",
            )
            for asset, snap in slate["snapshots"].items():
                snapshots.append((asset, snap, end))
            seasons.append(name)
        history[name] = digest
        prior, previous = report, digest
    require(previous == pin, "LEAGUE_COPY_PIN")
    # Reject incomplete history or a wrong final pin before opening any ZIP.
    for asset, snap, end in snapshots:
        _snapshot(folder / "market", asset, snap, end)
    require(marked(root) == demo, "LEAGUE_COPY_CHANGED")
    return dict(
        schema="league-copy-v1",
        day=day,
        sha256=pin,
        demoMarker=demo,
        reports=history,
        seasons=seasons,
        files=files,
    )


def replay(root, history):
    # contest() reproduces the slate, prior champion and decision. On alias days
    # it only carries the previous report forward. No network or new proposals.
    folder = root / "league"
    prior = previous = None
    for day, pin in history.items():
        report, digest = league.read(folder / "reports" / day)
        require(pin == digest, "LEAGUE_COPY_CHANGED")
        rebuilt = league.contest(root, day, prior, previous, False, replay=report)
        require(sha(compact(rebuilt)) == pin, "LEAGUE_COPY_REPLAY")
        if report["decided"] == day:
            saved, _ = league.read(folder / "comparisons" / day)
            expected = benchmark.compute(root, day, report, pin)
            require(
                benchmark.stable(saved) == benchmark.stable(expected),
                "LEAGUE_COPY_BENCHMARK",
            )
        prior, previous = report, pin


def verify(root, digest):
    raw = bounded_bytes(root / INDEX, MAX_INDEX, "LEAGUE_COPY_SIZE")
    require(sha(raw) == require_id(digest), "LEAGUE_COPY_INDEX")
    index = json.loads(raw)
    actual = inventory(root, index["day"], index["sha256"])
    require(encode(actual) == raw, "LEAGUE_COPY_CONTENT")
    files = actual["files"]
    check_contents(root, files, INDEX)
    replay(root, actual["reports"])
    # Catch changes made to an earlier season while a later season ran.
    check_contents(root, files, INDEX)
    for name, info in files.items():
        data = bounded_bytes(root / name, info["bytes"], "LEAGUE_COPY_CHANGED")
        require(sha(data) == info["sha256"], "LEAGUE_COPY_CHANGED")
    require(
        bounded_bytes(root / INDEX, MAX_INDEX, "LEAGUE_COPY_SIZE") == raw,
        "LEAGUE_COPY_CHANGED",
    )
    return dict(
        status="LEAGUE_COPY_VERIFIED",
        day=actual["day"],
        sha256=actual["sha256"],
        manifestSha256=digest,
        demoMarker=actual["demoMarker"],
        accepted=False,
        reports=len(actual["reports"]),
        seasons=actual["seasons"],
        files=len(files),
        archives=sum(key.endswith(".zip") for key in files),
        bytes=sum(v["bytes"] for v in files.values()),
    )


def create(root, day, pin, destination):
    require(
        not os.path.lexists(destination)
        and not destination.resolve().is_relative_to(root.resolve()),
        "LEAGUE_COPY_DESTINATION",
    )
    _release_parents(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".pending-league-") as tmp:
        stage = Path(tmp) / "copy"
        raw = encode(inventory(root, day, pin, stage))
        require(len(raw) <= MAX_INDEX, "LEAGUE_COPY_SIZE")
        (stage / INDEX).write_bytes(raw)
        result = verify(stage, sha(raw))
        publish_new(stage, destination, "LEAGUE_COPY_DESTINATION")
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
    except MissingRecord as exc:
        result = dict(
            status="LEAGUE_COPY_MISSING",
            section=exc.section,
            day=exc.day,
            accepted=False,
        )
    except DataError as exc:
        result = dict(status=str(exc).split()[0], accepted=False)
    except OSError:
        result = dict(status="LEAGUE_COPY_STORAGE", accepted=False)
    except (
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        RuntimeError,
        ArithmeticError,
        ImportError,
    ):
        result = dict(status="LEAGUE_COPY_DATA", accepted=False)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "LEAGUE_COPY_VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
