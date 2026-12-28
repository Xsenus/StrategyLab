"""Restore a single accelerated DEMO account and its report at two independent pins."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
if not __package__:
    # -I omits the script directory, including sibling recovery helpers.
    sys.path.insert(1, str(Path(__file__).resolve().parent))

from atomic_directory import publish_new  # noqa: E402
from dataset import PROFILE, require_id, verified  # noqa: E402
from paper import Journal, inputs, read_record  # noqa: E402
from paper_review import html_view, review  # noqa: E402
from vision import DataError, SYMBOLS, encode, sha  # noqa: E402

DATABASE = Path("paper/demo.sqlite3")


def check(ok, code):
    if not ok:
        raise DataError(code)


def member(root, relative):
    path = root / relative
    check(path.is_file() and not path.is_symlink() and path.resolve(strict=True) == path,
          "PAPER_BACKUP_PATH")
    return path


def snapshot(root, destination, version, files):
    """Include just the pinned development release and the two series it requires."""
    if __package__:
        from . import snapshot_copy
    else:
        import snapshot_copy

    def take(relative, checksum):
        data = verified(member(root, relative), checksum)
        files.add(relative)
        if destination is not None:
            out = destination / relative
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
        return data

    folder = Path("versions") / require_id(version)
    release = json.loads(take(folder / "manifest.json", version))
    check(release["profile"] == PROFILE and set(release["series"]) == set(SYMBOLS), "PAPER_SPEC")
    take(folder / "quality.json", release["quality_sha256"])
    for item in release["series"].values():
        pair = Path("snapshots") / require_id(item["id"])
        meta = json.loads(take(pair / "manifest.json", item["manifest_sha256"]))
        for name in ("source", "bars"):
            take(pair / (name + ".csv"), meta[name + "_sha256"])

    # A matching journal covers the chosen account, not every candle in both
    # series. Check the staged source bytes before replay and again on readback.
    snapshot_copy.check_copy(destination or root, version, False, {})


def rebuild(source, root, destination, head, files):
    # A head may precede the current pause, resume or trade. Never use a
    # calendar date to guess which of several events on the day was intended.
    hits = source.execute("""
        SELECT e.stream,e.seq,s.spec FROM paper_event e
        JOIN paper_stream s USING(stream) WHERE e.digest=? LIMIT 2""", (head,)).fetchall()
    check(len(hits) == 1, "PAPER_HEAD")
    stream, end, raw = hits[0]
    check(type(end) is int and end > 0, "PAPER_CHAIN")
    spec = read_record(raw, "PAPER_SPEC")
    check(sha(encode(spec)) == stream, "PAPER_SPEC")
    symbol, version = spec["symbol"], spec["dataset"]
    if symbol in ("SIM-A", "SIM-B"):
        code = "BTC" if symbol == "SIM-A" else "ETH"
        version = None
    else:
        check(symbol in SYMBOLS, "PAPER_SPEC")
        code = symbol[:3]
        snapshot(root, destination, version, files)
    expected, bars = inputs(destination or root, version, code, spec["rule"])
    check(encode(expected) == encode(spec), "PAPER_SPEC")

    # Journal normally opens a writable database. Recreate only this prefix
    # in a fresh schema, even when verifying a copied directory in place.
    # Validate in memory first. On Windows a cursor in the traceback of a
    # failed replay can otherwise keep the staging database open during cleanup.
    with closing(sqlite3.connect(":memory:")) as db:
        journal = Journal(db, expected, bars)
        select = """SELECT stream,seq,payload,digest FROM paper_event
                    WHERE stream=? AND seq<=? ORDER BY seq"""
        with db, closing(source.execute(select, (stream, end))) as events:
            db.executemany("INSERT INTO paper_event VALUES (?,?,?,?)", events)
            db.execute("UPDATE paper_stream SET head=? WHERE stream=?", (head, stream))
        journal.restore()
        check(journal.seq == end and journal.head == head, "PAPER_CHAIN")
        if destination is not None:
            path = destination / DATABASE
            path.parent.mkdir()
            with closing(sqlite3.connect(path)) as output:
                db.backup(output)
        else:
            schema = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
            check(source.execute(schema).fetchall() == db.execute(schema).fetchall(), "PAPER_CONTENTS")
            check(source.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "PAPER_DATABASE")
            check(source.execute("SELECT stream,head FROM paper_stream").fetchall() == [(stream, head)]
                  and source.execute("SELECT count(*) FROM paper_event").fetchone() == (end,),
                  "PAPER_CONTENTS")
        return review(journal)


def verify_files(root, files):
    pending = [root]
    paths = {root / f for f in files}
    parents = {p for path in paths for p in path.parents if p.is_relative_to(root)}
    while pending:
        for path in pending.pop().iterdir():
            check(not path.is_symlink() and path.resolve(strict=True) == path, "PAPER_BACKUP_PATH")
            if path in parents and path.is_dir():
                pending.append(path)
            else:
                check(path in paths and path.is_file(), "PAPER_CONTENTS")
                paths.remove(path)
    check(not paths, "PAPER_CONTENTS")


def replay(root, head, digest, destination=None):
    files = {DATABASE}
    path = member(root, DATABASE)
    # This operation is for a closed SQLite backup. Never ignore an
    # outstanding journal or create sidecar files in the original directory.
    check(not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")),
          "PAPER_BACKUP_BUSY")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        report = rebuild(source, root, destination, head, files)
    body = encode(report)
    check(sha(body) == digest, "PAPER_REPORT_CHANGED")
    page = html_view(body)
    view = sha(page)
    for relative, data in ((Path("paper/reports") / digest / "review.json", body),
                           (Path("paper/views") / view / "review.html", page)):
        files.add(relative)
        if destination is None:
            check(member(root, relative).read_bytes() == data, "PAPER_CONTENTS")
        else:
            out = destination / relative
            out.parent.mkdir(parents=True)
            out.write_bytes(data)
    if destination is None:
        verify_files(root, files)
    return dict(mode="DEMO", playback="accelerated", stream=report["stream"], head=head,
                digest=digest, view=view, days=report["days"], paused=report["paused"],
                last_day=report["last_day"], complete=report["complete"],
                comparison=report["status"], differences=report["differences"])


def execute(root, head, digest, destination=None):
    require_id(head)
    require_id(digest)
    root = root.resolve(strict=True)
    if destination is None:
        return dict(replay(root, head, digest), status="VERIFIED")
    check(not os.path.lexists(destination), "DESTINATION")
    destination = destination.parent.resolve(strict=True) / destination.name
    check(not destination.is_relative_to(root), "DESTINATION")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".restore-") as work:
        stage = Path(work) / "export"
        stage.mkdir()
        result = replay(root, head, digest, stage)
        check(replay(stage, head, digest) == result, "PAPER_CONTENTS")
        publish_new(stage, destination, "DESTINATION")
    return dict(result, status="RESTORED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--backup", type=Path)
    mode.add_argument("--verify-restored", type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--head", required=True)
    parser.add_argument("--digest", required=True)
    args = parser.parse_args()
    if (args.backup is None) != (args.destination is None):
        parser.error("--destination must be used together with --backup")
    try:
        result = execute(args.backup or args.verify_restored, args.head, args.digest, args.destination)
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, TypeError, ArithmeticError, KeyError, RuntimeError):
        print('{"error":"PAPER_BACKUP_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0 if result["comparison"] == "MATCH" else 4
    return 3


if __name__ == "__main__":
    sys.exit(main())
