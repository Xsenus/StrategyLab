"""Verify the six intraday timeframes of a single pinned, offline experiment."""

import argparse
import json
from pathlib import Path
import sys

from dataset import bounded_bytes, require_id
import intraday as lab
import intraday_market as market
from search_checkpoint import compact
from verify_evolution_matrix import INPUT_ERRORS, MatrixError, shared_candidates, unique_object
from vision import sha


def read_index(path, pin):
    raw = bounded_bytes(path, 4096, "INDEX_SIZE")
    if sha(raw) != require_id(pin):
        raise MatrixError("INDEX_DIGEST")
    rows = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(rows, dict) or set(rows) != set(lab.FRAMES):
        raise MatrixError("INDEX_FRAMES")
    for digest in rows.values():
        require_id(digest)
    if len(set(rows.values())) != len(rows):
        raise MatrixError("DUPLICATE_STUDY")
    return rows


def read_plan(folder, frame, digest):
    try:
        raw = bounded_bytes(folder / "studies" / digest / "report.json", lab.LIMIT, "REPORT_SIZE")
        if sha(raw) != digest:
            raise MatrixError("REPORT_DIGEST", frame)
        saved = json.loads(raw, object_pairs_hook=unique_object)["plan"]
        expected = lab.plan(saved["symbol"], frame, saved["through"], saved["snapshot"],
                            saved["seed"], saved["population"], saved["generations"], saved["islands"])
        plan = compact(expected)
        if compact(saved) != plan:
            raise MatrixError("PLAN_MISMATCH", frame)
        path = folder / "plans" / sha(plan) / "plan.json"
        try:
            stored = bounded_bytes(path, 4096, "PLAN_SIZE")
        except INPUT_ERRORS as err:
            raise MatrixError("PLAN_INVALID", frame) from err
        if stored != plan:
            raise MatrixError("PLAN_MISMATCH", frame)
        return expected
    except MatrixError:
        raise
    except INPUT_ERRORS as err:
        raise MatrixError("STUDY_INVALID", frame) from err


def archive_ids(folder, plan):
    """Check all monthly files first. The replay will also decode and rebuild each one."""
    frame, symbol, snapshot = plan["frame"], plan["symbol"], plan["snapshot"]
    path = folder / "markets" / snapshot
    try:
        raw = bounded_bytes(path / "manifest.json", 32 * 1024, "MANIFEST_SIZE")
        if sha(raw) != snapshot:
            raise MatrixError("MANIFEST_DIGEST", frame)
        meta = json.loads(raw, object_pairs_hook=unique_object)
        if any(meta[field] != value for field, value in (
            ("symbol", symbol), ("start", plan["start"]), ("end", plan["through"])
        )):
            raise MatrixError("MARKET_SCOPE", frame)
        months = market.months(symbol, plan["start"], plan["through"])
        result = {}
        for month, page in zip(months, meta["pages"], strict=True):
            name = market._path(symbol, month).rsplit("/", 1)[1]
            try:
                data, proof = market._read(path, name)
                digest = market._proof(name, proof)
            except INPUT_ERRORS as err:
                raise MatrixError("ARCHIVE_INVALID", frame, month) from err
            if (sha(data) != digest or page["sha256"] != digest or page["proof_sha256"] != sha(proof)):
                raise MatrixError("ARCHIVE_DIGEST", frame, month)
            result[month] = digest
        return result
    except MatrixError:
        raise
    except INPUT_ERRORS as err:
        raise MatrixError("MARKET_INVALID", frame) from err


def preflight(root, rows):
    folder = root / "intraday"
    plans = {f: read_plan(folder, f, rows[f]) for f in lab.FRAMES}
    reference = plans["5m"]
    for frame, plan in plans.items():
        fields = ("symbol", "through", "seed", "population", "generations", "islands")
        if any(plan[field] != reference[field] for field in fields):
            raise MatrixError("SETTINGS_MISMATCH", frame)
        if frame != "1d" and plan["snapshot"] != reference["snapshot"]:
            raise MatrixError("SNAPSHOT_MISMATCH", frame)

    return plans, check_markets(folder, plans)


def check_markets(folder, plans):
    reference = plans["5m"]
    # Daily warm-up requires five additional months. Snapshot digests cannot
    # match, so compare the actual source archives by UTC month, not position.
    short = archive_ids(folder, reference)
    long = archive_ids(folder, plans["1d"])
    for month, digest in short.items():
        if long.get(month) != digest:
            raise MatrixError("MONTH_MISMATCH", month)
    return list(short)


def compare(root, path, pin):
    rows = read_index(path, pin)
    plans, common = preflight(root, rows)
    first = plans["5m"]
    budget = first["islands"] * (1 + first["generations"] * (first["population"] - 1))
    counts = {
        arm: {field: dict(wins=0, ties=0, losses=0) for field in ("netPct", "stressPct")}
        for arm in ("random", "unfiltered", "hold")
    }
    filter_effect = {field: dict(wins=0, ties=0, losses=0) for field in counts["unfiltered"]}
    months = common[-lab.FOLDS:]
    studies = []
    shared = filtered = 0
    for frame, plan in plans.items():
        try:
            report = lab.replay(root, rows[frame])
            if compact(report["plan"]) != compact(plan) or [f["month"] for f in report["folds"]] != months:
                raise MatrixError("REPLAY_SCOPE")
            windows = []
            for fold in report["folds"]:
                selection = fold["selection"]
                shared += shared_candidates(selection, budget)
                mode = selection["winner"][2]
                filtered += int(mode != "all")
                results = fold["results"]
                if mode == "all" and compact(results["genetic"]) != compact(results["unfiltered"]):
                    raise MatrixError("FILTER_CONTROL", fold["month"])
                outcomes = {}
                for arm, fields in counts.items():
                    outcomes[arm] = {}
                    for field, scores in fields.items():
                        a, b = results["genetic"][field], results[arm][field]
                        outcome = "wins" if a > b else "losses" if a < b else "ties"
                        scores[outcome] += 1
                        outcomes[arm][field] = outcome
                if mode != "all":
                    for field, outcome in outcomes["unfiltered"].items():
                        filter_effect[field][outcome] += 1
                windows.append(dict(month=fold["month"], winnerFilter=mode, comparisons=outcomes))
        except MatrixError as err:
            raise MatrixError(*err.args, frame) from err
        except INPUT_ERRORS as err:
            raise MatrixError("REPLAY_FAILED", frame) from err
        studies.append(dict(frame=frame, digest=rows[frame], snapshot=plan["snapshot"], windows=windows))

    total = len(studies) * len(months)
    return dict(
        schema="intraday-matrix-check-v1", status="INTRADAY_MATRIX_VERIFIED", accepted=False,
        indexSha256=pin, symbol=first["symbol"], through=first["through"], seed=first["seed"],
        population=first["population"], generations=first["generations"], islands=first["islands"],
        commonMonths=common, testMonths=months, verifiedStudies=len(studies), pairedWindows=total,
        evaluationsPerArm=budget * total, sharedCandidates=shared, filteredWinners=filtered,
        geneticVs=counts, filteredVsUnfiltered=filter_effect, studies=studies,
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("index", type=Path, help="Local JSON map of six timeframes to report IDs")
    cli.add_argument("sha256", help="Previously recorded SHA-256 of the entire index file")
    args = cli.parse_args(argv)
    try:
        output = compare(args.root, args.index, args.sha256)
    except MatrixError as err:
        print("INTRADAY_MATRIX_FAILED", *err.args, file=sys.stderr)
        return 2
    except INPUT_ERRORS:
        print("INTRADAY_MATRIX_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(output, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
