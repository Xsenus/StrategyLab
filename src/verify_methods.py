"""Read-only replay of one pinned L32 comparison on the development snapshot."""

import argparse
import json
from pathlib import Path
import sys

import compare_methods as methods
from dataset import require_id, verified
from search import compact
from vision import DataError


def require(condition, code):
    if not condition:
        raise DataError(code)


def artifact(directory, name, digest):
    path = directory / name
    require(path.resolve() == path, "METHODS_PATH")
    return verified(path, require_id(digest))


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

    # Read the pinned dataset again, select from training data and replay
    # all diagnostics. The report never supplies the replay's proposals.
    fresh, _ = methods.trial(root, version, reverse=True)
    require(compact(fresh) == primary, "METHODS_REPLAY")
    result = methods.compare(saved, fresh)
    expected = dict(**result, dataset=version, protocol=methods.PLAN_SHA, timings=summary["timings"])
    require(compact(expected) == raw, "METHODS_SUMMARY")
    return dict(status="VERIFIED", summarySha256=digest, dataset=version,
                evidenceSha256=result["primarySha256"], arms=result["arms"], overlap=result["overlap"])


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
