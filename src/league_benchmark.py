"""Publish one auditable equal-budget comparison per frozen league season."""

import argparse
from pathlib import Path
import sys

import league
import league_comparison
from dataset import _release_parents
from director import stamp, valid_day
from fleet import code_hash
from forward import read, write
from history import default_root
from language_lab import locked
from search_checkpoint import compact


def stable(record):
    # CPU time is observed on each run, never part of the replication claim.
    clocks = {"cpuMs", "cpuMsPerCheck", "replayCpuMs"}
    arms = {
        name: {k: v for k, v in arm.items() if k not in clocks}
        for name, arm in record["arms"].items()
    }
    return compact(dict(record, arms=arms))


def compute(root, day, report, pin):
    sources = ("league_comparison", "league_benchmark")
    code = {name: code_hash(name) for name in sources}
    if report["code"] != league.versions():
        raise ValueError("BENCH_VERSION")
    result = league_comparison.compare(root, day)
    if (
        result["day"] != day
        or result["report"] != pin
        or result["slate"] != report["slate"]
        or code != {name: code_hash(name) for name in sources}
        or report["code"] != league.versions()
    ):
        raise ValueError("BENCH_ORIGIN")
    for arm in ("ai", "grid"):
        metrics = result["arms"][arm]
        if metrics["ideas"] != 8 or metrics["checks"] != 8 * len(report["rows"]):
            raise ValueError("BENCH_BUDGET")
    return dict(result, schema="league-comparison-v1", code=code)


def publish(root, day, *, verify=False, expected=None):
    folder = root / "league"
    _release_parents(folder / "writer.lock")
    with locked(folder):
        daily, digest = read(folder / "reports" / valid_day(day))
        if daily["day"] != day or (expected is not None and expected != digest):
            raise ValueError("BENCH_DAY")
        decided = valid_day(daily["decided"])
        report, pin = read(folder / "reports" / decided)
        if (
            decided > day
            or decided != report["day"]
            or decided != report["decided"]
            or daily != dict(report, day=day, previous=daily["previous"])
        ):
            raise ValueError("BENCH_SEASON")
        path = folder / "comparisons" / decided
        if verify or path.exists():
            saved, key = read(path)
            if (
                saved["schema"] != "league-comparison-v1"
                or saved["report"] != pin
                or saved["day"] != decided
                or saved["slate"] != daily["slate"]
            ):
                raise ValueError("BENCH_BINDING")
            if verify:
                _, previous = league.last(folder, day)
                if previous != daily["previous"] or stable(saved) != stable(
                    compute(root, decided, report, pin)
                ):
                    raise ValueError("BENCH_REPLAY")
            return key
        return write(path, compute(root, decided, report, pin))[1]


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--root", type=Path)
    modes = parser.add_subparsers(dest="cmd", required=True)
    modes.add_parser("run").add_argument("--no-model", action="store_true")
    modes.add_parser("verify").add_argument("day")
    args = parser.parse_args()
    root = args.root or default_root()
    try:
        if args.cmd == "verify":
            print("COMPARISON_VERIFIED", publish(root, args.day, verify=True))
        else:
            pin = league.run(root, not args.no_model)
            print("LEAGUE_OK", pin, flush=True)
            print("COMPARISON_OK", publish(root, stamp(), expected=pin))
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        OSError,
        ImportError,
    ) as exc:
        print("COMPARISON_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
