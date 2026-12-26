"""Read-only replay of one pinned L32 comparison on the development snapshot."""

import argparse
import json
from pathlib import Path
import sys

import compare_methods as methods
from contracts import unique_object
from dataset import _marked, require_id, verified
from research import calibration_ideas, candidate_pool
from search import compact
from vision import DataError, SYMBOLS


def require(condition, code):
    if not condition:
        raise DataError(code)


def artifact(directory, name, digest):
    path = directory / name
    require(path.resolve() == path, "METHODS_PATH")
    return verified(path, require_id(digest))


def pinned_manifest(root, version, *, validation=False, code="METHODS_SOURCE"):
    """A transferred release may lack markers, but its origin must agree across both pairs."""
    raw = verified(root / "versions" / require_id(version) / "manifest.json", version)
    try:
        manifest = json.loads(raw, object_pairs_hook=unique_object)
    except ValueError as error:
        raise DataError(code) from error
    require(isinstance(manifest, dict) and isinstance(manifest.get("series"), dict)
            and set(manifest["series"]) == set(SYMBOLS), code)
    demo = manifest.get("demo", False)
    usage = manifest.get("usage")
    require(type(demo) is bool and (usage is None or isinstance(usage, str)), code)
    label = (usage or "").strip().upper()
    if (label.startswith("DEMO") or "(DEMO)" in label
            or manifest.get("available_utc") == "Artificial daily candles for offline exercises only"):
        require(demo, code)
    for folder in ((root, root.parent) if validation else (root,)):
        require(not _marked(folder) or demo, code)
    for item in manifest["series"].values():
        require(isinstance(item, dict) and item.get("demo", demo) is demo, code)
        pages = item.get("pages", [])
        require(isinstance(pages, list) and all(
            isinstance(page, dict) and page.get("demo", False) is demo for page in pages
        ), code)
    return manifest


def check_timings(timings):
    # Durations depend on machine load. Their shape is verifiable, their
    # original values are only bound by the caller's pinned summary digest.
    def duration(value):
        return type(value) is int and value >= 0

    require(isinstance(timings, list) and len(timings) == 2, "METHODS_TIMINGS")
    for run in timings:
        require(isinstance(run, dict) and set(run) == {"benchmarkNs", "checksNs", "selectionNs"}
                and duration(run["benchmarkNs"]), "METHODS_TIMINGS")
        for field in ("checksNs", "selectionNs"):
            group = run[field]
            require(isinstance(group, dict) and set(group) == set(methods.ARMS)
                    and all(duration(t) for t in group.values()), "METHODS_TIMINGS")


def check_budget(saved):
    """Two identical runs can share a scheduling error. Check the pinned plan separately."""
    plan = methods.protocol()
    seeds, size = plan["seeds"], plan["slotsPerArmPerSeed"]
    schedule = [seed for seed in seeds for _ in range(size)]
    cases = len(plan["checks"])
    pool = {idea["id"]: idea for idea in candidate_pool()}

    def check_seeds(rows, expected):
        require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
                and compact([row.get("seed") for row in rows]) == compact(expected), "METHODS_SEEDS")

    def check_ledgers(digests, count):
        # Different scenarios may legitimately coincide, e.g. with zero trades.
        require(isinstance(digests, list) and len(digests) == count, "METHODS_SCENARIOS")
        for digest in digests:
            require_id(digest)

    benchmarks = saved["benchmarks"]
    require(isinstance(benchmarks, dict) and set(benchmarks) == set(SYMBOLS), "METHODS_SCENARIOS")
    for digests in benchmarks.values():
        check_ledgers(digests, 2)
    for arm in methods.ARMS:
        check_seeds(saved[arm], schedule)
        for row in saved[arm]:
            idea = pool.get(row["id"])
            require(idea is not None and type(row["period"]) is int
                    and all(row[k] == v for k, v in idea.items()), "METHODS_RULE")
            check_ledgers(row["ledgers"], cases)
            require_id(row["targets"])

    training = saved["training"]
    check_seeds(training, seeds)
    prior = set()
    for i, (batch, grid) in enumerate(zip(training, plan["planned"], strict=True)):
        start = i * size
        planned = [r["id"] for r in saved["planned"][start:start + size]]
        require(planned == grid, "METHODS_GRID")
        excluded = {idea["id"] for idea in calibration_ideas(batch["seed"])}
        require(type(batch["rows"]) is int and batch["rows"] == len(excluded)
                and excluded.isdisjoint(planned), "METHODS_CALIBRATION")
        require_id(batch["digest"])
        reserved = batch["reserved"]
        picks = {r["id"] for r in saved["researcher"][start:start + size]}
        require(isinstance(reserved, list) and len(reserved) == size
                and all(isinstance(key, str) and key in pool for key in reserved), "METHODS_SELECTION")
        selected = picks.union(reserved)
        require(len(selected) == size * 2 and (prior | excluded).isdisjoint(selected), "METHODS_SELECTION")
        prior.update(picks)
    return dict(seeds=seeds, slotsPerArmPerSeed=size, checksPerArmPerSeed=size * cases,
                calibrationRows=sum(b["rows"] for b in training),
                reserved=sum(len(b["reserved"]) for b in training),
                benchmarkChecks=sum(map(len, benchmarks.values())))


def costs(timings, slots):
    result = {}
    for name, run in zip(("primary", "repeat"), timings, strict=True):
        arms = {arm: dict(selectionNs=run["selectionNs"][arm], checksNs=run["checksNs"][arm],
                          checksNsPerSlot=run["checksNs"][arm] / slots) for arm in methods.ARMS}
        result[name] = dict(benchmarkNs=run["benchmarkNs"], arms=arms)
    return result


def verify(root, version, reports, digest):
    directory = reports.resolve() / require_id(digest)
    raw = artifact(directory, "summary.json", digest)
    summary = json.loads(raw)
    # The producer always writes canonical JSON. This also rejects duplicate
    # keys at any depth, including repeated identical values.
    require(isinstance(summary, dict) and compact(summary) == raw, "METHODS_SUMMARY")
    require(summary["dataset"] == require_id(version) and summary["protocol"] == methods.PLAN_SHA,
            "METHODS_SOURCE")
    require(summary["status"] == "REPRODUCED", "METHODS_BLOCKED")
    check_timings(summary["timings"])
    primary = artifact(directory, "primary.json", summary["primarySha256"])
    repeat = artifact(directory, "repeat.json", summary["repeatSha256"])
    require(primary == repeat, "METHODS_DIVERGENCE")
    saved = json.loads(primary)
    require(isinstance(saved, dict) and saved["environment"] == methods.environment(),
            "METHODS_ENVIRONMENT")
    budget = check_budget(saved)
    # The original comparison pins the release but has no scope flag of its own.
    manifest = pinned_manifest(root, version)

    # Read the pinned dataset again, select from training data and replay
    # all diagnostics. The report never supplies the replay's proposals.
    fresh, _ = methods.trial(root, version, reverse=True)
    require(compact(fresh) == primary, "METHODS_REPLAY")
    result = methods.compare(saved, fresh)
    expected = dict(**result, dataset=version, protocol=methods.PLAN_SHA, timings=summary["timings"])
    require(compact(expected) == raw, "METHODS_SUMMARY")
    signals = [{(r["symbol"], r["targets"]) for r in saved[arm]} for arm in methods.ARMS]
    receipt = dict(status="VERIFIED", summarySha256=digest, dataset=version,
                   evidenceSha256=result["primarySha256"], arms=result["arms"], overlap=result["overlap"],
                   signalOverlap=len(set.intersection(*signals)), budget=budget,
                   costs=costs(summary["timings"], len(saved["planned"])))
    if manifest.get("demo") is True:
        receipt["demo"] = True
    return receipt


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", required=True, type=Path)
    cli.add_argument("--dataset", required=True, help="Pinned development dataset SHA-256")
    cli.add_argument("--reports", required=True, type=Path, help="Parent of the saved report directory")
    cli.add_argument("--sha256", required=True, help="Independently retained summary SHA-256")
    args = cli.parse_args(argv)
    try:
        result = verify(args.root, args.dataset, args.reports, args.sha256)
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError, ImportError,
            AttributeError, IndexError):
        print("METHODS_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
