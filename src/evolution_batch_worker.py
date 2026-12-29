"""Evaluate a pinned study for the time-limited offline batch. No publication."""

import json
from pathlib import Path
import sys

import evolution as lab
from search_checkpoint import compact


def main():
    if len(sys.argv) != 2:
        return 2
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096:
        return 2
    try:
        saved = json.loads(raw)
        plan = lab.plan(
            saved["symbol"], saved["frame"], saved["snapshot"],
            saved["seed"], saved["population"], saved["generations"],
        )
        if compact(plan) != raw:
            return 2
        data = compact(lab.evaluate(Path(sys.argv[1]), plan))
        if len(data) > lab.LIMIT:
            return 2
        sys.stdout.buffer.write(data)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, RecursionError):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
