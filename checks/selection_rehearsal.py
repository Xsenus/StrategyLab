"""L24/L37. Freeze a retrospective DEMO winner, then test it once on a new artificial path."""

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import demo_history  # noqa: E402
import disclosure_mock as mock  # noqa: E402
import validation_audit  # noqa: E402
import dataset  # noqa: E402
import explain_methods  # noqa: E402
import lab_view  # noqa: E402
import search  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL, regular, require  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

METRICS = ("id", "edge", "net", "hold", "dd", "cycles", "turnover")
TESTED = METRICS + ("holdDD", "stress", "late", "wins", "windows", "p", "status", "reasons")


def profile(folder, validation):
    folder.mkdir()
    (folder / DEMO).write_bytes(LABEL)
    return demo_history.prepare_profile(folder, validation, selection_case=True)["dataset"]


def summary(root, digest, version):
    folder = root / "search" / dataset.require_id(digest)
    data = validation_audit.document(folder / "summary.json", digest)
    require(data["dataset"] == version and data["protocol"] == search.PLAN_SHA
            and data["source"] == search.data_credit(True), "DEMO_SOURCE")
    return data["rows"]


def development_specs():
    for symbol, family, period, core in search.grid(search.FIXED):
        if not core or symbol != "BTC/USDT":
            continue
        spec = dict(mode="explore", symbol="BTC", family=family, min=period, max=period, step=1)
        yield f"BTC-{family}-{period}", spec


def ranking(version, rows):
    rows.sort(key=lambda row: (-row["edge"], row["turnover"], row["id"]))
    require(len({row["id"] for row in rows}) == len(rows) == 6 and rows[0]["edge"] > 0,
            "DEMO_SELECTION")
    return dict(schema="demo-selection-v1", scope="demo", protocol=search.PLAN_SHA,
                dataset=version, fixture="triangle-65", nextFixture="reset-29",
                winner=rows[0]["id"], rows=rows)


def score(key, digest, row):
    require(row["id"] == key and row["status"] == "EXPLORE", "DEMO_RULE")
    return dict(search=digest, **{k: row[k] for k in METRICS})


def select(root):
    version = profile(root, False)
    rows = []
    for key, spec in development_specs():
        digest = search.search(root, spec, version)
        row, = summary(root, digest, version)
        rows.append(score(key, digest, row))
    return ranking(version, rows)


def rejection(rows, winner):
    tested, = [row for row in rows if row["id"] == winner]
    require(not any(row["status"] == "REVIEW" for row in rows)
            and tested["status"] == "REJECTED" and tested["cycles"] >= 30 and tested["edge"] < 0
            and search.classify(tested) == ("REJECTED", tested["reasons"]), "DEMO_REJECTION")
    return {k: tested[k] for k in TESTED}


def check_audit(audit, version, digest):
    # The residual belongs to the original independent audit. Viewing a
    # receipt must never run another search or resample the held fixture.
    error = audit["maxAbsoluteError"]
    plan = search.protocol()
    count = plan["universe"]
    samples = {str(block): plan["bootstrap"]["resamples"] for block in plan["bootstrap"]["block_days"]}
    expected = dict(status="VALIDATION_AUDITED", scope="demo", dataset=version, digest=digest,
                    protocol=search.PLAN_SHA, days=validation_audit.DAYS, variants=count,
                    eligible=plan["eligible"], neighbours=count - plan["eligible"], windows=plan["folds"],
                    scenarios=count * len(validation_audit.SCENARIOS), samples=samples,
                    adjusted=count * len(samples), maxAbsoluteError=error, selected=None,
                    decision="NO_CANDIDATE", disclosureAuthorized=False)
    require(type(error) in (float, int) and math.isfinite(error) and error >= 0 and encode(audit) == encode(expected),
            "DEMO_AUDIT")


def attempt(root, frozen, name):
    # This flag exercises the fictional fixture only. No human decision is recorded.
    with mock.reservation(root / "gate.sqlite3", frozen, name, owner_confirmed=True) as denial:
        if denial:
            return dict(status=denial)
        choice = validation_audit.document(root / "selection.json", frozen.snapshot)
        require(choice["winner"] == frozen.candidate and choice["protocol"] == frozen.protocol
                and choice["nextFixture"] == "reset-29", "DEMO_FREEZE")
        # Even the warm-up of the second fixture is generated after the durable reservation.
        version = profile(root / "validation", True)
        digest = search.search(root, search.FIXED, version)
        audit = validation_audit.audit(root, digest)
        check_audit(audit, version, digest)
        tested = rejection(summary(root, digest, version), frozen.candidate)
    return dict(status="COMPLETED", audit=audit, tested=tested)


def journal(path, frozen, pin=None):
    require(not any(".sqlite" in p.name.lower() and p.name != "gate.sqlite3"
                    for p in path.parent.iterdir()), "DEMO_JOURNAL")
    digest = sha(regular(path).read_bytes())
    require(pin is None or pin == digest, "DEMO_JOURNAL")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                and db.execute("PRAGMA index_list(receipt)").fetchall() == [(0, "one_reservation", 1, "c", 1)]
                and set(db.execute("SELECT type,name FROM sqlite_master WHERE sql IS NOT NULL")) == {
                    ("table", "frozen"), ("table", "receipt"), ("index", "one_reservation")},
                "DEMO_JOURNAL")
        require(db.execute("SELECT * FROM frozen").fetchall() == [
            (mock.WINDOW, frozen.candidate, frozen.protocol, frozen.snapshot)], "DEMO_FREEZE")
        records = db.execute("SELECT seq,window,attempt,event,created_utc FROM receipt ORDER BY seq").fetchall()
    require([row[:4] for row in records] == [
        (1, mock.WINDOW, "first", "POSSIBLY_DISCLOSED"),
        (2, mock.WINDOW, "first", "COMPLETED"),
        (3, mock.WINDOW, "retry", "ALREADY_CONSUMED")], "DEMO_JOURNAL")
    events = [dict(seq=seq, attempt=name, event=event, createdUtc=created.replace(" ", "T") + "Z")
              for seq, _, name, event, created in records]
    require(sha(regular(path).read_bytes()) == digest, "DEMO_JOURNAL")
    return dict(window=mock.WINDOW, candidate=frozen.candidate, protocol=frozen.protocol,
                snapshot=frozen.snapshot, journalSha256=digest, events=events)


def report(development, gate, audit, tested):
    return dict(schema="selection-rehearsal-v1", scope="demo", status="DEMO_REJECTED",
                accepted=False, holdoutRead=False, disclosureAuthorized=False,
                selectionSha256=gate["snapshot"], development=development, audit=audit,
                tested=tested, gate=gate)


def rehearse(root):
    require(search.protocol()["holdout_enabled"] is False, "DEMO_PROTOCOL")
    development = select(root)
    raw = encode(development)
    frozen = mock.Freeze(development["winner"], search.PLAN_SHA, sha(raw))
    with (root / "selection.json").open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    path = root / "gate.sqlite3"
    mock.prepare(path, frozen)
    first = attempt(root, frozen, "first")
    require(first["status"] == "COMPLETED", "DEMO_DENIED")
    retry = attempt(root, frozen, "retry")
    require(retry == {"status": "ALREADY_CONSUMED"}, "DEMO_RETRY")
    gate = dict(journal(path, frozen), first=first["status"], retry=retry["status"])
    require(dataset.verified(root / "selection.json", frozen.snapshot) == raw, "DEMO_FREEZE")
    result = report(development, gate, first["audit"], first["tested"])
    body = encode(result)
    (root / "rehearsal.json").write_bytes(body)
    return dict(result, sha256=sha(body))


def create(destination):
    require(".." not in destination.parts and not destination.drive.startswith("\\\\")
            and not os.path.lexists(destination), "DEMO_DESTINATION")
    require(dataset.DLL.is_file(), "DEMO_BUILD")
    dataset._release_parents(destination, create=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".selection-") as temp:
        root = Path(temp).resolve() / "demo"
        result = rehearse(root)
        publish_new(root, destination, "DEMO_DESTINATION")
    return result


def check_profile(root, version, validation):
    """Verify saved inputs, including every original DEMO archive, without generating bars."""
    regular(root, folder=True)
    require(regular(root / DEMO).read_bytes() == LABEL
            and regular(root / "latest").read_bytes() == (version + "\n").encode(), "DEMO_SOURCE")
    folder = root / "versions" / dataset.require_id(version)
    dataset._check_release(folder, {"manifest.json", "quality.json"})
    release = validation_audit.document(folder / "manifest.json", version)
    require(release["demo"] is True, "DEMO_SOURCE")
    for entry in release["series"].values():
        snapshot = root / "snapshots" / dataset.require_id(entry["id"])
        dataset._check_release(snapshot, {"manifest.json", "bars.csv", "source.csv"})
    bars = dataset.read_dataset(root, version, validation=validation)
    for symbol, candles in bars.items():
        info = explain_methods.source(root, version, symbol, candles, validation=validation, verify_archives=True)
        require(info["demo"] is True, "DEMO_SOURCE")
    return bars


def check_series(root, digest, version, spec, bars):
    folder = root / "search" / dataset.require_id(digest)
    names = {f"{s[:3]}-{family}-{n}.json" for s, family, n, _ in search.grid(spec)}
    if spec == search.FIXED:
        names.add("bootstrap.json")
    dataset._check_release(folder, names | {"summary.json"})
    # This reader verifies the stored trades, balances and bootstrap counts.
    series = lab_view.read_series(root, digest)
    data = json.loads(series["summary"])
    require(data["dataset"] == version and data["source"] == search.data_credit(True)
            and encode(data["spec"]) == encode(spec), "DEMO_SERIES")
    for row in data["rows"]:
        detail = json.loads(series["variants"][row["id"]])
        expected = [float(bar["close"]) for bar in bars[row["symbol"]][-data["days"]:]]
        require(detail["prices"] == expected, "DEMO_SERIES")
    return data["rows"]


def verify(root, sha256):
    """Verify saved evidence only. Never generate a profile, run a strategy or reserve a window."""
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith("\\\\"), "DEMO_ROOT")
    dataset._release_parents(root)
    regular(root, folder=True)
    root = root.resolve(strict=True)
    saved = validation_audit.document(root / "rehearsal.json", dataset.require_id(sha256))
    pin = dataset.require_id(saved["selectionSha256"])
    choice = validation_audit.document(root / "selection.json", pin)
    require(search.protocol()["holdout_enabled"] is False and encode(choice) == encode(saved["development"])
            and sha(encode(choice)) == pin, "DEMO_FREEZE")
    frozen = mock.Freeze(choice["winner"], search.PLAN_SHA, pin)
    gate = journal(root / "gate.sqlite3", frozen, dataset.require_id(saved["gate"]["journalSha256"]))
    gate.update(first="COMPLETED", retry="ALREADY_CONSUMED")
    require(encode(gate) == encode(saved["gate"]), "DEMO_JOURNAL")
    audit = saved["audit"]
    ids = {row["id"]: dataset.require_id(row["search"]) for row in choice["rows"]}
    digest = dataset.require_id(audit["digest"])
    # No trial in this closed exercise may be omitted from the visible history.
    series = regular(root / "search", folder=True)
    require({p.name for p in series.iterdir() if p.name != ".publish.lock"} == {*ids.values(), digest},
            "DEMO_SERIES")
    version = dataset.require_id(choice["dataset"])
    bars = check_profile(root, version, False)
    rows = []
    for key, spec in development_specs():
        row, = check_series(root, ids[key], version, spec, bars)
        rows.append(score(key, ids[key], row))
    development = ranking(version, rows)
    require(encode(development) == encode(choice), "DEMO_FREEZE")
    version = dataset.require_id(audit["dataset"])
    check_audit(audit, version, digest)
    bars = check_profile(root / "validation", version, True)
    rows = check_series(root, digest, version, search.FIXED, bars)
    result = report(development, gate, audit, rejection(rows, frozen.candidate))
    require(sha(encode(result)) == sha256, "DEMO_RECEIPT")
    return dict(result, sha256=sha256)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--destination", type=Path, required=True, help="New private directory")
    args = cli.parse_args(argv)
    try:
        result = create(args.destination)
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, ArithmeticError,
            AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        code = str(exc).split()[0] if isinstance(exc, DataError) and str(exc) else "DEMO_INVALID"
        print(json.dumps(dict(error=code, scope="demo")), file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
