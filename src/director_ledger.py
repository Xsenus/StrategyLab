"""Reconcile a pinned Director account from all fills, including evicted history."""

import argparse
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
import json
from math import isfinite
from pathlib import Path
import sys

from dataset import require_id
import director
import director_paper as paper
from search_checkpoint import compact
from vision import sha

ASSETS = paper.ASSETS
# Each asset can fill at most once per close. Do not lose an event between reads.
EVENTS = 90
BLOCK = EVENTS // len(ASSETS)
ZERO = D(0)
INITIAL = D(10000)


class Difference(ValueError):
    """Fixed labels only. Do not echo data or paths to the console."""


def check(ok, label):
    if not ok:
        raise Difference(label)


def number(value):
    check(type(value) in (float, int) and isfinite(value), "NUMBER")
    return D(str(value))


def compare(actual, expected, label):
    check(abs(actual - expected) <= D("1e-8") + abs(expected) * D("1e-11"), label)


class Ledger:
    """Use quantities and closes, never the simulator's balances, to carry value."""

    def __init__(self, *, cost_multiplier=1):
        check(type(cost_multiplier) is int and cost_multiplier in (1, 2), "COST")
        self.fee_rate = D("0.001") * cost_multiplier
        self.impact = D("0.0005") * cost_multiplier
        self.cash = self.equity = self.peak = INITIAL
        self.fees = self.slip = self.borrow = self.short = self.drawdown = ZERO
        self.deficit = self.movement = self.gross = ZERO
        self.insolvent = False
        self.fills = self.cycles = 0
        self.units = dict.fromkeys(ASSETS, ZERO)
        self.prices = dict.fromkeys(ASSETS, ZERO)
        self.rounding = dict.fromkeys(ASSETS, ZERO)

    def close(self, bars, fills):
        opening = self.equity
        prices = {a: D(str(bars[a]["close"])) for a in ASSETS}
        check(
            all(
                p.is_finite() and D("1e-12") <= p <= D("1e16") for p in prices.values()
            ),
            "PRICE",
        )
        change = sum(self.units[a] * (prices[a] - self.prices[a]) for a in ASSETS)
        self.movement += change
        loan = self.short * D("0.0002")
        self.cash -= loan
        self.borrow += loan
        cost = slip = ZERO
        seen = set()
        for fill in fills:
            asset = fill["asset"]
            check(
                not self.insolvent
                and asset in prices
                and asset not in seen
                and bars[asset]["tradable"] == "true",
                "FILL",
            )
            seen.add(asset)
            qty = number(fill["quantity"])
            check(qty > 0 and fill["action"] in ("BUY", "SELL"), "SIDE")
            signed = qty if fill["action"] == "BUY" else -qty
            mid = prices[asset]
            trade = mid * (1 + self.impact if signed > 0 else 1 - self.impact)
            fee = trade * qty * self.fee_rate
            loss = abs(trade - mid) * qty
            compare(number(fill["price"]) / trade, D(1), "PRICE")
            compare(number(fill["fee"]), fee, "FEE")
            compare(number(fill["slip"]), loss, "SLIP")
            self.cash -= trade * signed + fee
            old = self.units[asset]
            new = old + signed
            # Converting several partial fills to floats accumulates rounding.
            # Only clear a closing residue within both the unit and quote bounds.
            self.rounding[asset] += qty * D("1e-15")
            if (
                old * signed < 0
                and abs(new) <= self.rounding[asset]
                and abs(new * mid) <= D("1e-8")
            ):
                new = self.rounding[asset] = ZERO
            self.cycles += int(old != 0 and old * new <= 0)
            self.units[asset] = new
            cost += fee
            slip += loss
        self.fees += cost
        self.slip += slip
        self.fills += len(fills)
        self.prices = prices
        values = [self.units[a] * prices[a] for a in ASSETS]
        nav = self.cash + sum(values)
        compare(nav, opening + change - cost - slip - loan, "FLOW")
        if not self.insolvent and nav <= 0:
            self.deficit = -nav
            self.insolvent = True
            self.units = dict.fromkeys(ASSETS, ZERO)
            self.cash = nav = ZERO
            values = []
        self.equity = nav
        self.peak = max(self.peak, nav)
        self.drawdown = max(self.drawdown, (1 - nav / self.peak) * 100)
        self.short = sum((-v for v in values if v < 0), ZERO)
        self.gross = sum(map(abs, values), ZERO)
        return dict(
            opening=float(opening),
            priceMove=float(change),
            fee=float(cost),
            slip=float(slip),
            borrow=float(loan),
            cash=float(self.cash),
            equity=float(nav),
            deficit=float(self.deficit),
            fills=fills,
        )

    def reconcile(self, account):
        for key, expected in {
            "cash": self.cash,
            "equity": self.equity,
            "feePaid": self.fees,
            "slipPaid": self.slip,
            "borrowPaid": self.borrow,
            "peak": self.peak,
            "ddPct": self.drawdown,
            "shortNotional": self.short,
            "gross": self.gross,
            "freeCash": max(ZERO, self.equity - self.gross),
            "deficit": self.deficit,
        }.items():
            compare(number(account[key]), expected, key)
        for asset in ASSETS:
            mid = self.prices[asset] or D(1)
            compare(
                number(account["positions"][asset]) * mid,
                self.units[asset] * mid,
                "POSITION",
            )
        check(
            account["insolvent"] is self.insolvent
            and account["fills"] == self.fills
            and account["cycles"] == self.cycles,
            "COUNTERS",
        )


def issues(root, day, head):
    # Keep only pins between passes. Re-check each digest when consuming the file.
    chain = []
    code = director.code()
    while True:
        report, key = director.read(root, day)
        check(key == require_id(head), "HEAD" if not chain else "CHAIN")
        check(report["code"] == code, "VERSION")
        chain.append((day, head))
        previous = report["previousDay"]
        if previous is None:
            check(report["previous"] is None, "CHAIN")
            break
        check(director.valid_day(previous) < day, "CHAIN")
        day, head = previous, report["previous"]
    for day, expected in reversed(chain):
        report, key = director.read(root, day)
        check(key == expected, "CHANGED")
        yield report


def advance(state, report, ledger, rows):
    batch, day = report["batch"], report["day"]
    front = report["study"]["windows"][-1]["front"]
    n = len(batch["BTC"])
    check(sorted(batch) == ASSETS and all(len(b) == n for b in batch.values()), "GRID")
    end = date.fromisoformat(day)
    if state is None:
        # The first issue sets targets only. Its 61 warm-up days are not trades.
        state = paper.advance(None, batch, front, day)
        ledger.reconcile(state["account"])
    else:
        start = date.fromisoformat(state["last"]) + timedelta(days=1)
        check(1 <= n <= paper.quotes.MAX_BATCH and (end - start).days == n, "GRID")
        for i in range(0, n, BLOCK):
            stop = min(n, i + BLOCK)
            part = {a: batch[a][i:stop] for a in ASSETS}
            until = (start + timedelta(days=stop)).isoformat()
            # Do not introduce the day's newly discovered candidates at earlier closes.
            rule = state["active"]
            first = state["steps"]
            state = paper.advance(state, part, front if stop == n else [], until)
            count = state["account"]["fills"] - ledger.fills
            check(
                0 <= count <= min(len(state["events"]), (stop - i) * len(ASSETS)),
                "TAIL",
            )
            trades = state["events"][-count:] if count else []
            decisions = {d["step"]: d for d in state["decisions"] if d["step"] > first}
            offset = 0
            for j in range(stop - i):
                bars = {a: part[a][j] for a in ASSETS}
                current = paper.day(bars["BTC"])
                step = first + j + 1
                pos = offset
                while offset < count and trades[offset]["day"] == current:
                    check(trades[offset]["rule"] == rule, "RULE")
                    offset += 1
                amounts = ledger.close(bars, trades[pos:offset])
                compare(number(state["equity"][step]), ledger.equity, "EQUITY")
                decision = decisions.get(step)
                rows.append(
                    dict(
                        day=current, step=step, rule=rule, decision=decision, **amounts
                    )
                )
                if decision:
                    check(
                        decision["day"] == current and decision["old"] == rule, "RULE"
                    )
                    rule = decision["new"]
            check(offset == count and rule == state["active"], "TAIL")
            ledger.reconcile(state["account"])
    check(compact(state) == compact(report["paper"]), "REPLAY")
    return state


def audit(root, day, head, *, daily=False):
    require_id(head)
    director.valid_day(day)
    with localcontext() as ctx:
        ctx.prec = 50
        ledger, rows, state = Ledger(), [], None
        for index, report in enumerate(issues(root, day, head), 1):
            state = advance(state, report, ledger, rows)
        compare(
            INITIAL
            + ledger.movement
            - ledger.borrow
            - ledger.fees
            - ledger.slip
            + ledger.deficit,
            ledger.equity,
            "TOTAL",
        )
        result = dict(
            schema="director-ledger-v1",
            day=day,
            head=head,
            reports=index,
            steps=len(rows),
            fills=ledger.fills,
            retained=len(state["events"]),
            recovered=ledger.fills - len(state["events"]),
            cycles=ledger.cycles,
            initial=float(INITIAL),
            priceMove=float(ledger.movement),
            feePaid=float(ledger.fees),
            slipPaid=float(ledger.slip),
            borrowPaid=float(ledger.borrow),
            deficit=float(ledger.deficit),
            cash=float(ledger.cash),
            equity=float(ledger.equity),
            insolvent=ledger.insolvent,
            dailySha256=sha(compact(rows)),
            accepted=False,
        )
        if daily:
            result["days"] = rows
        return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("day", help="UTC issue date, YYYY-MM-DD")
    cli.add_argument("head", help="Separately saved SHA-256 of report.json")
    cli.add_argument(
        "--daily", action="store_true", help="Include every close and fill"
    )
    args = cli.parse_args(argv)
    try:
        result = audit(args.root, args.day, args.head, daily=args.daily)
        print(
            json.dumps(result, sort_keys=True, allow_nan=False, separators=(",", ":"))
        )
        return 0
    except Difference as exc:
        reason = str(exc)
    except FileNotFoundError:
        reason = "MISSING"
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        ArithmeticError,
        RuntimeError,
        AttributeError,
    ):
        reason = "INVALID_INPUT"
    print("DIRECTOR_LEDGER_FAILED", reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
