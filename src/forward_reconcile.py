"""Reconcile a Forward paper journal from its recorded prices, without market data."""

import argparse
from calendar import monthrange
from contextlib import contextmanager
from datetime import date, timedelta
from math import isclose, isfinite
from pathlib import Path
import re
import sys

import forward
from dataset import require_id
from history import default_root
from search_checkpoint import compact
from vision import sha

DAY = timedelta(days=1)


class JournalError(ValueError):
    """Localize a failed input without printing its contents or a private path."""


@contextmanager
def _source(label):
    try:
        yield
    except (OSError, ArithmeticError, LookupError, TypeError, ValueError,
            AttributeError, RecursionError) as exc:
        code = str(exc)
        if not re.fullmatch(r"[A-Z][A-Z_0-9]{1,63}", code):
            code = type(exc).__name__
        raise JournalError(f"{code}@{label}") from exc


def _number(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError("FORWARD_NUMBER")
    return value


def _read(folder):
    record, digest = forward.read(folder)
    # Reject ambiguous JSON (e.g. repeated fields), even with a matching sidecar.
    if sha(compact(record)) != digest:
        raise ValueError("FORWARD_ENCODING")
    return record, digest


def _window(today):
    """First partial December, then complete UTC months with one day of lag."""
    if today < date(2026, 12, 28):
        raise ValueError("FORWARD_EARLY")
    end = (today - DAY).replace(day=1)
    if end < date(2027, 2, 1):
        return "2026-12-01", "2026-12-28", 1, "2027-02-03"
    start = (end - DAY).replace(day=1)
    number = (start.year - 2027) * 12 + start.month + 1
    expiry = end + (monthrange(end.year, end.month)[1] + 2) * DAY
    return str(start), str(end), number, str(expiry)


class Shadow:
    """Carry only reconstructed balances and mandates into the next release."""

    def __init__(self, plan):
        self.rules = plan["rows"]
        self.equity = self.peak = plan["config"]["equity"]
        self.capacity = plan["config"]["maxAssets"]
        self.floor = 1 - plan["config"]["circuitDD"] / 100
        self.worst = 0.0
        self.count = 0
        self.halted = False
        self.schedule = []
        self.review_number = self.review_hash = self.cursor = None
        self.days = []
        self.issues = []
        self.gaps = []

    def issue(self, field, **context):
        self.issues.append(dict(report=str(self.today), field=field, **context))

    def check(self, field, expected, actual, **context):
        if not isclose(_number(actual), _number(expected), abs_tol=1e-10, rel_tol=1e-12):
            self.issue(field, expected=expected, actual=actual, **context)

    def review(self, review):
        first, end, number, expiry = _window(self.today)
        digest = sha(compact(review))
        if self.review_number == number:
            if digest != self.review_hash:
                self.issue("review.changed")
            return
        self.review_number, self.review_hash = number, digest
        active = str(self.today + DAY)
        expected = dict(first=first, until=end, number=number, decided=str(self.today),
                        effective=active, expires=expiry)
        for key, value in expected.items():
            if compact(review[key]) != compact(value):
                self.issue("review." + key)
        # Eligibility comes from the recorded verdicts. Reconstruct priority
        # from training scores, never from the out-of-sample performance.
        candidates = review["rows"]
        if candidates.keys() != self.rules.keys():
            raise ValueError("FORWARD_UNIVERSE")
        approved = []
        for asset, rule in self.rules.items():
            row = candidates[asset]
            if any(compact(row[k]) != compact(rule[k]) for k in ("winner", "key", "train")):
                self.issue("review.rule", asset=asset)
            if not isinstance(row["blocked"], list):
                raise ValueError("FORWARD_VERDICT")
            if not row["blocked"]:
                approved.append(asset)
        approved.sort(key=lambda a: (-_number(self.rules[a]["train"]["score"]), a))
        if len(approved) > self.capacity or approved != review["approved"]:
            self.issue("review.approved")
        self.schedule.append({
            "from": active, "expires": expiry,
            "assets": [] if self.halted else approved[:self.capacity],
        })

    def trade(self, fill, capital, row):
        asset = fill["asset"]
        rule = self.rules[asset]
        gene = rule["winner"]
        ctx = dict(day=row["day"], time=fill["time"], asset=asset)
        if fill["rule"] != rule["key"]:
            self.issue("rule", **ctx)
        reason, bars = fill["reason"], fill["bars"]
        if type(bars) is not int or not 1 <= bars <= 12:
            raise ValueError("FORWARD_DURATION")
        lag = bars - gene["hold"]
        if (
            reason not in ("time", "take", "stop", "trail")
            or (lag > 0 and reason != "time")
            or (lag < 0 and reason == "time")
            or (reason == "trail" and (not gene["trail"] or bars == 1))
        ):
            self.issue("exitTiming", **ctx)
        entry, exit_price = _number(fill["entry"]), _number(fill["exit"])
        if min(entry, exit_price) <= 0:
            raise ValueError("FORWARD_PRICE")
        movement = gene["side"] * (exit_price - entry)
        if (reason == "stop" and movement > 0) or (reason == "take" and movement < 0):
            self.issue("exitPrice", **ctx)
        ratio = exit_price / entry
        # Independent accounting in units of the assigned capital. Both
        # directions pay costs on entry and exit and each started 8 h block.
        turnover = 0.25 * (1 + ratio)
        reserve = 0.25 * 0.0003 * ((bars + 7) // 8)
        costs = 0.0015 * turnover + reserve
        net = max(-1.0, 0.25 * gene["side"] * (ratio - 1) - costs)
        pnl = capital * net
        for field, value in dict(capital=capital, costs=costs, net=net, pnl=pnl).items():
            self.check(field, value, fill[field], **ctx)
        row["fees"] += capital * turnover * 0.001
        row["slippage"] += capital * turnover * 0.0005
        row["reserve"] += capital * reserve
        row["extraHours"] += max(0, lag)
        row["fills"] += 1
        self.count += 1
        self.equity += pnl

    def settle(self, day, events, recorded):
        assets = next((r["assets"] for r in reversed(self.schedule)
                       if r["from"] <= str(day) < r["expires"]), [])
        lag = (self.today - day).days
        row = dict(day=str(day), report=str(self.today), lagDays=lag, lateDays=lag - 2,
                   assets=assets, fills=0, fees=0.0, slippage=0.0, reserve=0.0, extraHours=0)
        for hour in (0, 12):
            slot = forward.rules.seconds(day) + hour * 3600
            trades = events.pop(slot, {})
            selected = [] if self.halted else assets
            for asset in sorted(trades.keys() - set(selected)):
                self.issue("haltedFill" if self.halted else "mandate",
                           day=str(day), time=slot, asset=asset)
            if [a for a in trades if a in selected] != [a for a in selected if a in trades]:
                self.issue("fillOrder", day=str(day), time=slot)
            capital = self.equity / self.capacity
            for asset in selected:
                if asset in trades:
                    self.trade(trades[asset], capital, row)
            self.equity = max(self.equity, 0.0)
            self.peak = max(self.peak, self.equity)
            drawdown = (1 - self.equity / self.peak) * 100
            self.worst = max(self.worst, drawdown)
            self.halted |= self.equity <= self.floor * self.peak
        if recorded is None:
            self.issue("missingDay", day=str(day))
        else:
            self.check("daily.equity", self.equity, recorded, day=str(day))
        row.update(costs=row["fees"] + row["slippage"] + row["reserve"],
                   equity=self.equity, recordedEquity=recorded,
                   delta=None if recorded is None else recorded - self.equity,
                   drawdownPct=drawdown, maxDrawdownPct=self.worst, halted=self.halted)
        self.days.append(row)

    def index_fills(self, fills):
        events = {}
        last = None
        for fill in fills:
            slot, asset = fill["time"], fill["asset"]
            if type(slot) is not int or not isinstance(asset, str):
                raise ValueError("FORWARD_SLOT")
            if last is not None and slot < last:
                self.issue("fillOrder", time=slot, asset=asset)
            last = slot
            trades = events.setdefault(slot, {})
            if asset in trades:
                self.issue("duplicateFill", time=slot, asset=asset)
            else:
                trades[asset] = fill
        return events

    def accept(self, report):
        self.today = date.fromisoformat(report["day"])
        paper = report["paper"]
        until = self.today - DAY
        if type(paper["daily"]) is not list or type(paper["fills"]) is not list:
            raise ValueError("FORWARD_LEDGER")
        if paper["until"] != str(until):
            self.issue("until")
        if self.cursor is None:
            self.cursor = until
        skipped = (until - self.cursor).days - 1
        # A valid report must fit even its minimal daily balances in LIMIT.
        if (skipped + 1) * len(b'{"day":"0000-00-00","equity":0}') > forward.LIMIT:
            raise ValueError("FORWARD_CALENDAR")
        if skipped > 0:
            self.gaps.append(dict(first=str(self.cursor + 2 * DAY),
                                  last=str(until), days=skipped))

        events = self.index_fills(paper["fills"])
        balances = {r["day"]: _number(r["equity"]) for r in paper["daily"]}
        if len(balances) != len(paper["daily"]) or list(balances) != sorted(balances):
            self.issue("daily.order")
        while self.cursor < until:
            self.settle(self.cursor, events, balances.pop(str(self.cursor), None))
            self.cursor += DAY
        for slot in events:
            self.issue("time", time=slot)
        for day in balances:
            self.issue("unexpectedDay", day=day)

        # At the cursor, earlier mandates have no further effect. A new
        # verdict cannot affect the days just settled, even after a gap.
        while len(self.schedule) > 1 and self.schedule[1]["from"] <= str(until):
            self.schedule.pop(0)
        self.review(report["review"])
        for key, value in dict(count=self.count, halted=self.halted, schedule=self.schedule).items():
            if compact(paper[key]) != compact(value):
                self.issue(key)
        for key, value in dict(equity=self.equity, peak=self.peak, drawdownPct=self.worst).items():
            self.check(key, value, paper[key])


def _plan(folder):
    plan, plan_key = _read(folder / "plan")
    if (
        plan["schema"] != "forward-plan-v1"
        or compact(plan["config"]) != compact(forward.rules.CONFIG)
        or set(plan["rows"]) != set(forward.feed.ASSETS)
    ):
        raise ValueError("FORWARD_PLAN")
    for asset, item in plan["rows"].items():
        gene = item["winner"]
        if (
            item["key"] != sha(compact([asset, gene]))
            or type(gene["side"]) is not int or gene["side"] not in (-1, 1)
            or type(gene["hold"]) is not int or not 1 <= gene["hold"] <= 12
        ):
            raise ValueError("FORWARD_RULE")
    return plan, plan_key


def reconcile(root, day, sha256=None):
    """Check the full journal prefix ending on exactly day, inclusive."""
    with _source("day"):
        forward.valid_day(day)
    folder = root / "forward"
    with _source("plan"):
        plan, plan_key = _plan(folder)
    account = Shadow(plan)
    reports = folder / "reports"
    with _source("reports"):
        names = sorted(forward.valid_day(p.name) for p in reports.iterdir()
                       if p.is_dir() and p.name[:1].isdigit() and p.name <= day)
        if not names or names[-1] != day:
            raise ValueError("FORWARD_MISSING")
    previous = None
    for name in names:
        with _source(name):
            report, digest = _read(reports / name)
            if (
                report["schema"] != "forward-v1"
                or report["day"] != name
                or report["plan"] != plan_key
                or report["previous"] != previous
                or compact(report["config"]) != compact(plan["config"])
                or compact(report["versions"]) != compact(plan["versions"])
            ):
                raise ValueError("FORWARD_CHAIN")
            if name == day and sha256 is not None and digest != require_id(sha256):
                raise ValueError("FORWARD_PIN")
            account.accept(report)
            previous = digest
    return dict(
        schema="forward-reconcile-v1",
        status="FORWARD_MISMATCH" if account.issues else "FORWARD_RECONCILED",
        plan=plan_key, first=names[0], through=day, sha256=previous,
        pinned=sha256 is not None, reports=len(names), gaps=account.gaps,
        days=account.days, issues=account.issues, fills=account.count,
        equity=account.equity, maxDrawdownPct=account.worst, halted=account.halted,
        costs=sum(row["costs"] for row in account.days),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("day")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        result = reconcile(args.root or default_root(), args.day, args.sha256)
        output = compact(result).decode()
        if args.html:
            from forward_reconcile_view import render
            page = render(result)
            with args.html.open("x", encoding="utf-8") as file:
                file.write(page)
        print(output)
        return 1 if result["issues"] else 0
    except (OSError, ArithmeticError, LookupError, TypeError, ValueError,
            AttributeError, RecursionError) as exc:
        code = str(exc) if isinstance(exc, JournalError) else type(exc).__name__
        print("FORWARD_RECONCILE_FAILED", code, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
