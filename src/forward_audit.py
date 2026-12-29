"""Replay a pinned prefix of Forward reports offline, starting with an empty account."""

import argparse
import json
from datetime import date
from pathlib import Path
import sys

from dataset import _release_entry, _release_parents, bounded_bytes, require_id
import forward
import forward_rules as rules
from forward_attempts import _training_only
from search_checkpoint import compact
from vision import encode, sha


class Difference(ValueError):
    """Name the first failing release and section without dumping private inputs."""

    def __init__(self, code, day, section=None):
        self.detail = {"status": code, "day": day, "section": section}
        super().__init__(code)


def _section(expected, saved):
    for key in sorted(expected):
        if key not in saved or compact(expected[key]) != compact(saved[key]):
            return key
    return "document"


def _read(path, day):
    try:
        record, digest = forward.read(path)
        if type(record) is not dict or sha(compact(record)) != digest:
            raise ValueError()
        return record, digest
    except (OSError, ValueError, RecursionError) as exc:
        raise Difference("FORWARD_DOCUMENT", day) from exc


def history(root, day, sha256):
    """Authenticate every link before doing any expensive work. Keep just IDs."""
    forward.valid_day(day)
    require_id(sha256)
    folder = root / "forward"
    plan, key = _read(folder / "plan", "plan")
    reports = folder / "reports"
    _release_parents(reports)
    _release_entry(reports, folder=True)
    names = sorted(p.name for p in reports.iterdir() if p.name[:1].isdigit())
    pins = {}
    previous = None
    for name in names:
        if name > day:
            break
        forward.valid_day(name)
        record, digest = _read(reports / name, name)
        for field, value in (
            ("schema", "forward-v1"),
            ("day", name),
            ("plan", key),
            ("previous", previous),
        ):
            if field not in record or record[field] != value:
                raise Difference("FORWARD_CHAIN", name, field)
        pins[name] = previous = digest
    if day not in pins:
        raise Difference("FORWARD_MISSING", day)
    if pins[day] != sha256:
        raise Difference("FORWARD_PIN", day)
    return plan, key, pins


def audit(root, day, sha256, *, refit=False):
    plan, key, pins = history(root, day, sha256)
    rules.validate(plan)
    if refit:
        _training_only(root, plan["rows"])
        training = {a: r["training"] for a, r in plan["rows"].items()}
        rebuilt = rules.fit(root, training)
        if sha(compact(rebuilt)) != key:
            raise Difference("FORWARD_REFIT", "plan", _section(rebuilt, plan))

    prior = previous = None
    reviews = snapshots = 0
    gaps = []
    for name, digest in pins.items():
        record, check = _read(root / "forward" / "reports" / name, name)
        if check != digest:
            raise Difference("FORWARD_CHANGED", name)
        # Never let a missing replay map select Market's online mode.
        inputs = record.get("snapshots")
        if type(inputs) is not dict or not inputs.keys() <= plan["rows"].keys():
            raise Difference("FORWARD_INPUTS", name, "snapshots")
        try:
            # feed.load rebuilds every archive up to the manifest boundary.
            # Check all contracts for this release before opening the first ZIP.
            end = max(date.fromisoformat(name) - forward.DAY, rules.FIRST_END)
            for asset, value in inputs.items():
                folder = root / "forward" / "market" / "snapshots" / require_id(value)
                raw = bounded_bytes(folder / "manifest.json", 2**20, "FORWARD_SIZE")
                meta = json.loads(raw)
                if (
                    sha(raw) != value
                    or type(meta) is not dict
                    or raw != encode(meta)
                    or meta.get("asset") != asset
                    or meta.get("schema") != rules.feed.SCHEMA
                    or meta.get("first") != rules.START.isoformat()
                    or meta.get("until") != end.isoformat()
                ):
                    raise ValueError("FORWARD_SCOPE")
            rebuilt = forward.build(
                root, name, plan, key, prior, previous, replay=inputs
            )
        except (
            OSError,
            RecursionError,
            ArithmeticError,
            RuntimeError,
            ValueError,
            LookupError,
            TypeError,
        ) as exc:
            raise Difference("FORWARD_BUILD", name) from exc
        if sha(compact(rebuilt)) != digest:
            raise Difference("FORWARD_REPLAY", name, _section(rebuilt, record))
        if prior:
            delta = (date.fromisoformat(name) - date.fromisoformat(prior["day"])).days
            if delta > 1:
                gaps.append(
                    {"after": prior["day"], "before": name, "missing": delta - 1}
                )
        reviews += int(
            not prior or rebuilt["review"]["number"] != prior["review"]["number"]
        )
        snapshots += len(inputs)
        prior, previous = rebuilt, digest
    rules.validate(plan)
    return dict(
        status="FORWARD_REFIT_VERIFIED" if refit else "FORWARD_HISTORY_VERIFIED",
        plan=key,
        first=next(iter(pins)),
        day=day,
        sha256=sha256,
        reports=len(pins),
        reviews=reviews,
        snapshots=snapshots,
        gaps=gaps,
        fills=prior["paper"]["count"],
        equity=prior["paper"]["equity"],
        halted=prior["paper"]["halted"],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("day")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--sha256",
        required=True,
        help="Independently retained digest of the last report",
    )
    parser.add_argument(
        "--refit", action="store_true", help="Rebuild the training plan once"
    )
    args = parser.parse_args(argv)
    try:
        result = audit(args.root, args.day, args.sha256, refit=args.refit)
    except Difference as exc:
        print(compact(exc.detail).decode(), file=sys.stderr)
        return 3
    except (
        ArithmeticError,
        OSError,
        RuntimeError,
        ImportError,
        ValueError,
        LookupError,
        TypeError,
    ) as exc:
        print(
            compact(
                dict(status="FORWARD_AUDIT_FAILED", error=type(exc).__name__)
            ).decode(),
            file=sys.stderr,
        )
        return 3
    print(compact(result).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
