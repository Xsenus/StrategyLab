"""Monthly research league. It has no execution or portfolio admission capability."""

import argparse
from datetime import date, datetime, timedelta, UTC
from pathlib import Path
import sys
from dataset import _release_parents
from director import stamp, valid_day
from director_ai import advisor
from fleet import code_hash
from forward import read, write
from history import default_root
from language_lab import locked
import league_feed as feed
import league_formula as formula
import league_nsga as nsga
import league_play as play
from search_checkpoint import compact
from vision import sha

MODULES = (
    "league",
    "league_feed",
    "league_formula",
    "league_nsga",
    "league_play",
    "forward_exits",
    "forward_feed",
    "language_model",
    "director_ai",
)


def versions():
    return {k: code_hash(k) for k in MODULES}


def cycle(day):
    # Leave three complete UTC days for the public monthly archives.
    latest = (date.fromisoformat(valid_day(day)) - timedelta(days=3)).replace(day=1)
    if latest < feed.CUT:
        raise ValueError("LEAGUE_EARLY")
    return latest


def bounds(end, previous):
    n = end.year * 12 + end.month - 1 - (1 if previous else 3)
    first = date(n // 12, n % 12 + 1, 1)
    if previous and first < date.fromisoformat(previous["until"]):
        raise ValueError("LEAGUE_OVERLAP")
    return first


def last(folder, day, writing=False):
    reports = folder / "reports"
    prev = pin = None
    if reports.exists():
        for other in sorted(
            p.name for p in reports.iterdir() if p.is_dir() and p.name[:1].isdigit()
        ):
            valid_day(other)
            if other > day and writing:
                raise ValueError("LEAGUE_CLOCK")
            if other > day or (other == day and not writing):
                break
            r, key = read(reports / other)
            if (
                r["day"] != other
                or r["previous"] != pin
                or r["schema"] != "league-v1"
                or r["until"] != cycle(other).isoformat()
            ):
                raise ValueError("LEAGUE_CHAIN")
            prev, pin = r, key
    return prev, pin


def freeze(folder, end, previous, pins, ideas, seed, load, replay):
    first = bounds(end, previous)
    chosen = {}
    for offset, asset in enumerate(feed.ASSETS):
        bars = load(asset)
        training = play.until(bars, first)
        chosen[asset] = play.train(training, ideas["formulas"], seed + offset)
    selection = dict(
        first=first.isoformat(),
        until=end.isoformat(),
        seed=seed,
        ideas=ideas,
        candidates=chosen,
        predecessor=previous["slate"] if previous else None,
        snapshots=pins,
        code=versions(),
    )
    # Only the training arrays enter evolution. Seal the complete slate before
    # calling test_entry for any contract.
    if not replay:
        write(folder / "slates" / end.isoformat(), selection)
    return selection


def contest(root, day, previous, pin, enabled, replay=None):
    end = cycle(day)
    if previous and previous["until"] == end.isoformat():
        return dict(previous, day=day, previous=pin)
    folder = root / "league"
    seed = end.toordinal()
    saved = folder / "slates" / end.isoformat()
    cache = {}

    def load(asset):
        if asset not in cache:
            bars = feed.load(root, asset, pins[asset])
            if int(bars["time"][-1]) + 3600 != play.stamp(end):
                raise ValueError("LEAGUE_BOUNDARY")
            if previous:
                old = play.until(bars, date.fromisoformat(previous["until"]))
                if play.prefix(old) != previous["rows"][asset]["prefix"]:
                    raise ValueError("LEAGUE_REVISION")
            cache[asset] = bars
        return cache[asset]

    if replay is not None or saved.exists():
        selection, key = read(saved)
        if selection["predecessor"] != (previous["slate"] if previous else None):
            raise ValueError("LEAGUE_PREDECESSOR")
        if selection["code"] != versions() or selection["until"] != end.isoformat():
            raise ValueError("LEAGUE_VERSION")
        pins = selection["snapshots"]
        # A run interrupted just after freeze must meet the same checks as
        # an explicit replay. Never resume with an unreproducible slate.
        ideas = formula.propose(None, seed, replay=selection["ideas"])
        again = freeze(folder, end, previous, pins, ideas, seed, load, True)
        if sha(compact(again)) != key:
            raise ValueError("LEAGUE_REFIT")
    else:
        pins = feed.sync_all(root, end.isoformat())
        with advisor(root / "language-assets", enabled) as complete:
            ideas = formula.propose(complete, seed)
        selection = freeze(folder, end, previous, pins, ideas, seed, load, False)
        key = sha(compact(selection))
    first = bounds(end, previous)
    if selection["first"] != first.isoformat():
        raise ValueError("LEAGUE_SPLIT")
    rows = {}
    for asset in feed.ASSETS:
        bars = load(asset)
        old = previous["rows"][asset] if previous else None
        challenger = selection["candidates"][asset]
        fight = play.bout(bars, first, challenger, old["champion"] if old else None)
        retained = fight["reason"] in ("defend", "repeat")
        rows[asset] = dict(
            **fight,
            prefix=play.prefix(bars),
            first=datetime.fromtimestamp(int(bars["time"][0]), UTC).date().isoformat(),
            bars=len(bars["time"]),
            events=int(bars["funding_event"].sum()),
            gaps=int(bars["funding_gap"].sum()),
            previousRank=old["rank"] if old else None,
            tenure=old["tenure"] + 1 if retained else 1,
        )
    names = sorted(rows)
    order = nsga.rank([rows[a]["result"] for a in names])
    for place, i in enumerate(order, 1):
        rows[names[i]]["rank"] = place
    return dict(
        schema="league-v1",
        day=day,
        previous=pin,
        first=selection["first"],
        until=end.isoformat(),
        decided=day,
        round=previous["round"] + 1 if previous else 1,
        slate=key,
        ideas=selection["ideas"],
        rows=rows,
        trials=sum(x["challenger"]["trials"] for x in rows.values()),
        code=selection["code"],
    )


def run(root, enabled=True):
    folder = root / "league"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        day = stamp()
        previous, pin = last(folder, day, True)
        if previous and previous["day"] == day:
            return pin
        before = versions()
        result = contest(root, day, previous, pin, enabled)
        if before != versions() or day != stamp():
            raise ValueError("LEAGUE_CHANGED")
        return write(folder / "reports" / day, result)[1]


def verify(root, day):
    folder = root / "league"
    prev, pin = last(folder, valid_day(day))
    r, key = read(folder / "reports" / day)
    # The daily publication can be a reference to an earlier tournament.
    if r["decided"] != day:
        if not prev or r["decided"] >= day or prev["decided"] != r["decided"]:
            raise ValueError("LEAGUE_DAY")
        verify(root, r["decided"])
    rebuilt = contest(root, day, prev, pin, False, replay=r)
    if sha(compact(rebuilt)) != key:
        raise ValueError("LEAGUE_REPLAY")
    return key


def main():
    cli = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    cli.add_argument("--root", type=Path)
    modes = cli.add_subparsers(dest="cmd", required=True)
    modes.add_parser("run").add_argument("--no-model", action="store_true")
    modes.add_parser("verify").add_argument("day")
    args = cli.parse_args()
    root = args.root or default_root()
    try:
        if args.cmd == "verify":
            print("LEAGUE_VERIFIED", verify(root, args.day))
        else:
            print("LEAGUE_OK", run(root, not args.no_model))
        return 0
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        OSError,
        ImportError,
    ) as exc:
        print("LEAGUE_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
