"""Recover a comparison after rollover without generating today's tournament."""

import argparse
import sys
from pathlib import Path

import league
from history import default_root
from league_benchmark import publish


def recover(root, day):
    # Recheck the historical entry before publishing anything, even if the
    # requested date is an alias for the original day of the season.
    digest = league.verify(root, day)
    return publish(root, day, expected=digest)


def main():
    cli = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    cli.add_argument("--root", type=Path)
    cli.add_argument("day", type=league.valid_day)
    args = cli.parse_args()
    try:
        key = recover(args.root or default_root(), args.day)
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        OSError,
        ImportError,
    ) as exc:
        print("RECOVERY_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    print("COMPARISON_OK", key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
