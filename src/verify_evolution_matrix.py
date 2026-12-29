"""Verify every pinned result of a development matrix before comparing the two searches."""

import argparse
import json
from pathlib import Path
import sys

from dataset import bounded_bytes, require_id
import evolution as lab
from search_checkpoint import compact
from vision import sha


INDEX_LIMIT = 128 * 1024
CELLS = tuple((symbol, frame) for symbol in lab.SYMBOLS for frame in lab.FRAMES)
INPUT_ERRORS = (OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError)


class MatrixError(ValueError):
    """Only fixed reasons and validated market/interval pairs reach the console."""


def unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise MatrixError("DUPLICATE_FIELD")
    return result


def read_index(path, pin):
    raw = bounded_bytes(path, INDEX_LIMIT, "MATRIX_SIZE")
    if sha(raw) != require_id(pin):
        raise MatrixError("INDEX_DIGEST")
    # Windows PowerShell may redirect native stdout as UTF-16 with a BOM.
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    lines = raw.decode(encoding).splitlines()
    if len(lines) != len(CELLS):
        raise MatrixError("INDEX_COUNT")
    rows = {}
    seen = set()
    for line in lines:
        row = json.loads(line, object_pairs_hook=unique_object)
        if not isinstance(row, dict) or set(row) != {"symbol", "frame", "digest", "summary"}:
            raise MatrixError("INDEX_FIELDS")
        cell = row["symbol"], row["frame"]
        if cell not in CELLS:
            raise MatrixError("UNKNOWN_CELL")
        digest = require_id(row["digest"])
        if cell in rows or digest in seen:
            raise MatrixError("DUPLICATE_ENTRY", *cell)
        rows[cell] = row
        seen.add(digest)
    return rows


def preflight(root, rows):
    # Reject a mixed group or a missing final report before the first costly
    # replay. These headers are not used to compute performance statistics.
    settings = None
    snapshots = {}
    for cell in CELLS:
        symbol, frame = cell
        row = rows[cell]
        digest = row["digest"]
        path = root / "evolution" / "studies" / digest / "report.json"
        try:
            raw = bounded_bytes(path, lab.LIMIT, "REPORT_SIZE")
            if sha(raw) != digest:
                raise ValueError("REPORT_DIGEST")
            report = json.loads(raw)
            plan = report["plan"]
            current = (plan["seed"], plan["population"], plan["generations"])
            snapshot = require_id(plan["snapshot"])
            expected = lab.plan(symbol, frame, snapshot, *current)
            plan_bytes = compact(expected)
            if compact(plan) != plan_bytes:
                raise MatrixError("PLAN_MISMATCH", *cell)
            # replay() checks the separate plan again. Catch an incomplete
            # transfer here, before recalculating any earlier study.
            plan_path = root / "evolution" / "plans" / sha(plan_bytes) / "plan.json"
            try:
                stored = bounded_bytes(plan_path, 4096, "PLAN_SIZE")
            except INPUT_ERRORS as err:
                raise MatrixError("PLAN_INVALID", *cell) from err
            if stored != plan_bytes:
                raise MatrixError("PLAN_INVALID", *cell)
            if compact(row["summary"]) != compact(report["summary"]):
                raise MatrixError("SUMMARY_MISMATCH", *cell)
        except MatrixError:
            raise
        except INPUT_ERRORS as err:
            raise MatrixError("REPORT_INVALID", *cell) from err
        if settings is not None and current != settings:
            raise MatrixError("SETTINGS_MISMATCH", *cell)
        settings = current
        if snapshots.setdefault(symbol, snapshot) != snapshot:
            raise MatrixError("SNAPSHOT_MISMATCH", *cell)
    return settings, snapshots


def shared_candidates(selection, budget):
    # The elite reappears in later generations without another evaluation.
    genetic = [
        tuple(item["candidate"])
        for generation in selection["history"]
        for item in generation["candidates"]
        if item["source"] != "elite"
    ]
    control = [tuple(item["candidate"]) for item in selection["randomCandidates"]]
    if not (
        len(genetic) == len(set(genetic)) == selection["evaluated"] == budget
        and len(control) == len(set(control)) == selection["randomEvaluated"] == budget
    ):
        raise MatrixError("UNEQUAL_BUDGET")
    return len(set(genetic).intersection(control))


def compare(root, path, pin):
    rows = read_index(path, pin)
    settings, snapshots = preflight(root, rows)
    result, _ = replay_matrix(root, rows, pin, settings, snapshots)
    return result


def replay_matrix(root, rows, pin, settings, snapshots):
    """Replay a preflighted matrix. Keep paired outcomes for cross-seed checks."""
    seed, population, generations = settings
    quarters_by_cell = {}
    budget = 1 + (population - 1) * generations
    counts = {field: dict(wins=0, ties=0, losses=0) for field in ("netPct", "stressPct")}
    shared = identical = 0
    verified = []
    for cell in CELLS:
        digest = rows[cell]["digest"]
        try:
            report = lab.replay(root, digest)
            folds = report["folds"]
            if len(folds) != 4:
                raise ValueError("QUARTERS")
            for quarter, fold in enumerate(folds, 1):
                picks = fold["selection"]
                pair = dict(genetic=tuple(picks["winner"]), random=tuple(picks["randomWinner"]))
                quarters_by_cell[(*cell, quarter)] = pair
                shared += shared_candidates(picks, budget)
                identical += int(picks["winner"] == picks["randomWinner"])
                result = fold["result"]
                for field, scores in counts.items():
                    a, b = result["genetic"][field], result["random"][field]
                    outcome = "wins" if a > b else "losses" if a < b else "ties"
                    scores[outcome] += 1
                    pair[field] = outcome
        except MatrixError as err:
            raise MatrixError(*err.args, *cell) from err
        except INPUT_ERRORS as err:
            raise MatrixError("REPLAY_FAILED", *cell) from err
        verified.append(dict(symbol=cell[0], frame=cell[1], digest=digest))
    quarters = 4 * len(verified)
    return dict(
        schema="evolution-matrix-check-v1", status="MATRIX_VERIFIED", accepted=False,
        indexSha256=pin, seed=seed, population=population, generations=generations,
        snapshots=snapshots, verifiedStudies=len(verified), pairedQuarters=quarters,
        evaluationsPerArm=budget * quarters, sharedCandidates=shared,
        sameWinner=identical, geneticVsRandom=counts, studies=verified,
    ), quarters_by_cell


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True, help="Local development history")
    cli.add_argument("index", type=Path, help="Complete JSON lines from evolution.py matrix")
    cli.add_argument("sha256", help="Independently recorded SHA-256 of the index")
    args = cli.parse_args(argv)
    try:
        result = compare(args.root, args.index, args.sha256)
    except MatrixError as err:
        print("MATRIX_FAILED", *err.args, file=sys.stderr)
        return 2
    except INPUT_ERRORS:
        print("MATRIX_FAILED INVALID_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
