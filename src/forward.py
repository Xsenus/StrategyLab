"""Frozen USD-M candidates, monthly reviews and an isolated paper journal."""

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys

from dataset import _release_parents, bounded_bytes, publish, require_id
from director import stamp, valid_day
from fleet import code_hash
import forward_feed as feed
import forward_rules as rules
from history import default_root
from language_lab import locked
from search_checkpoint import compact
from vision import sha

DAY = timedelta(days=1)
LIMIT = 8 * 1024 * 1024


def read(folder):
    body = bounded_bytes(folder / "report.json", LIMIT, "FORWARD_SIZE")
    pin = require_id(
        bounded_bytes(folder / "sha256", 64, "FORWARD_SIZE").decode("ascii")
    )
    if sha(body) != pin:
        raise ValueError("FORWARD_HASH")
    return json.loads(body), pin


def write(folder, result):
    body = compact(result)
    if len(body) > LIMIT:
        raise ValueError("FORWARD_SIZE")
    digest = sha(body)
    publish(folder, {"report.json": body, "sha256": digest.encode()})
    return result, digest


def freeze(root):
    folder = root / "forward" / "plan"
    if folder.exists():
        plan, pin = read(folder)
        rules.validate(plan)
        return plan, pin
    training = feed.sync_all(root, rules.CUT.isoformat())
    plan = rules.fit(root, training, lambda a: print("FITTED", a, flush=True))
    return write(folder, plan)


def chain(folder, day, plan_key, *, writing):
    last = pin = None
    reports = folder / "reports"
    if reports.exists():
        for other in sorted(
            p.name for p in reports.iterdir() if p.is_dir() and p.name[:1].isdigit()
        ):
            valid_day(other)
            if other > day:
                if writing:
                    raise ValueError("FORWARD_CLOCK")
                break
            if not writing and other == day:
                break
            record, digest = read(reports / other)
            if (
                record["schema"] != "forward-v1"
                or record["day"] != other
                or record["plan"] != plan_key
                or record["previous"] != pin
            ):
                raise ValueError("FORWARD_CHAIN")
            last, pin = record, digest
    return last, pin


class Market:
    """Pin all consulted prefixes. Replaying a day never calls the network."""

    def __init__(self, root, plan, previous, until, replay):
        self.root = root
        self.plan = plan
        self.until = until
        self.replay = replay
        self.previous = previous["observed"] if previous else {}
        self.observed = dict(self.previous)
        self.pins = {}
        self.cache = {}

    def preload(self):
        if self.replay is None:
            self.pins = feed.sync_all(self.root, self.until.isoformat())

    def __call__(self, asset):
        if asset in self.cache:
            return self.cache[asset]
        if self.replay is not None:
            self.pins[asset] = self.replay[asset]
        elif asset not in self.pins:
            self.pins[asset] = feed.sync(self.root, asset, self.until.isoformat())
        bars = feed.load(self.root, asset, self.pins[asset])
        rules.check_bars(bars, self.until)
        item = self.plan["rows"][asset]
        if rules.fingerprint(bars, rules.CUT) != item["prefix"]:
            raise ValueError("FORWARD_TRAINING_CHANGED")
        old = self.previous.get(asset)
        if (
            old
            and rules.fingerprint(bars, date.fromisoformat(old["until"]))
            != old["prefix"]
        ):
            raise ValueError("FORWARD_HISTORY_CHANGED")
        self.observed[asset] = dict(
            until=self.until.isoformat(), prefix=rules.fingerprint(bars, self.until)
        )
        self.cache[asset] = bars
        return bars


def settle(plan, old, until, load):
    """Process completed slots exactly once under the decision effective at entry."""
    initial = rules.CONFIG["equity"]
    if not old:
        return dict(
            equity=initial,
            peak=initial,
            drawdownPct=0.0,
            halted=False,
            count=0,
            until=until.isoformat(),
            schedule=[],
            fills=[],
            daily=[],
        )
    first = date.fromisoformat(old["until"])
    if first > until:
        raise ValueError("FORWARD_CURSOR")
    equity, peak, worst, halted = (
        old[k] for k in ("equity", "peak", "drawdownPct", "halted")
    )
    schedule = old["schedule"]

    def active(day):
        return next(
            (
                row["assets"]
                for row in reversed(schedule)
                if row["from"] <= day.isoformat() < row["expires"]
            ),
            [],
        )

    days = [first + DAY * i for i in range((until - first).days)]
    needed = sorted({a for d in days for a in active(d)})
    execution = {}
    if not halted:
        for a in needed:
            _, execution[a], _ = rules.simulate_period(
                load(a), plan["rows"][a], first, until
            )
    ledger = []
    daily = []
    for day in days:
        for hour in (0, 12):
            if halted:
                break
            slot = rules.seconds(day) + hour * 3600
            start = equity
            # Unused sleeves stay in cash. Each sleeve risks its own capital.
            capital = start / rules.CONFIG["maxAssets"]
            for asset in active(day):
                fill = execution[asset].get(slot)
                if fill is None:
                    continue
                pnl = capital * fill["net"]
                equity += pnl
                ledger.append(
                    dict(
                        asset=asset,
                        time=slot,
                        rule=plan["rows"][asset]["key"],
                        pnl=pnl,
                        capital=capital,
                        **fill,
                    )
                )
            equity = max(0.0, equity)
            peak = max(peak, equity)
            worst = max(worst, (1 - equity / peak) * 100)
            halted = equity <= peak * (1 - rules.CONFIG["circuitDD"] / 100)
        daily.append(dict(day=day.isoformat(), equity=equity))
    # Keep only the last effective decision plus pending changes.
    prior = [r for r in schedule if r["from"] <= until.isoformat()]
    upcoming = [r for r in schedule if r["from"] > until.isoformat()]
    return dict(
        equity=equity,
        peak=peak,
        drawdownPct=worst,
        halted=halted,
        count=old["count"] + len(ledger),
        until=until.isoformat(),
        schedule=prior[-1:] + upcoming,
        fills=ledger,
        daily=daily,
    )


def build(root, day, plan, plan_key, previous, pin, replay=None):
    today = date.fromisoformat(day)
    # One extra day for publication of daily archives. No partial UTC days.
    until = today - DAY
    begin, end, number = rules.review_window(max(until, rules.FIRST_END))
    if today < rules.FIRST_END:
        raise ValueError("FORWARD_EARLY")
    data = Market(root, plan, previous, max(end, until), replay)
    renew = not previous or previous["review"]["number"] != number
    if renew:
        data.preload()
    paper = settle(plan, previous["paper"] if previous else None, until, data)
    if renew:
        review = rules.review(plan, begin, end, number, data)
        effective = (today + DAY).isoformat()
        # Never keep an old mandate trading through a missed monthly review.
        next_month = max(end, date(2027, 1, 1))
        expires = ((next_month + 31 * DAY).replace(day=1) + 2 * DAY).isoformat()
        review.update(decided=day, effective=effective, expires=expires)
        paper["schedule"].append(
            {
                "from": effective,
                "expires": expires,
                "assets": [] if paper["halted"] else review["approved"],
            }
        )
    else:
        review = previous["review"]
    return dict(
        schema="forward-v1",
        day=day,
        previous=pin,
        plan=plan_key,
        versions=plan["versions"],
        code=code_hash("forward"),
        config=plan["config"],
        review=review,
        paper=paper,
        snapshots=data.pins,
        observed=data.observed,
    )


def run(root, freeze_only=False):
    folder = root / "forward"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        plan, plan_key = freeze(root)
        if freeze_only:
            return plan_key
        day = stamp()
        previous, pin = chain(folder, day, plan_key, writing=True)
        if previous and previous["day"] == day:
            return pin
        before = code_hash("forward")
        result = build(root, day, plan, plan_key, previous, pin)
        rules.validate(plan)
        if stamp() != day or result["code"] != before:
            raise ValueError("FORWARD_BOUNDARY")
        return write(folder / "reports" / day, result)[1]


def verify(root, day, refit=False):
    folder = root / "forward"
    plan, plan_key = read(folder / "plan")
    rules.validate(plan)
    if refit:
        training = {a: r["training"] for a, r in plan["rows"].items()}
        if sha(compact(rules.fit(root, training))) != plan_key:
            raise ValueError("FORWARD_REFIT")
    previous, pin = chain(folder, valid_day(day), plan_key, writing=False)
    report, digest = read(folder / "reports" / day)
    replay = build(root, day, plan, plan_key, previous, pin, report["snapshots"])
    if sha(compact(replay)) != digest:
        raise ValueError("FORWARD_REPLAY")
    return digest


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--root", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("freeze")
    commands.add_parser("run")
    proof = commands.add_parser("verify")
    proof.add_argument("day")
    proof.add_argument("--refit", action="store_true")
    args = parser.parse_args()
    root = args.root or default_root()
    try:
        if args.command == "verify":
            print("FORWARD_VERIFIED", verify(root, args.day, args.refit))
        else:
            print("FORWARD_OK", run(root, args.command == "freeze"))
    except (
        ArithmeticError,
        OSError,
        RuntimeError,
        ImportError,
        ValueError,
        LookupError,
        TypeError,
    ) as exc:
        print("FORWARD_FAILED", type(exc).__name__, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
