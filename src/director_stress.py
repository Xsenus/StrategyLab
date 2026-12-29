"""Replay a Director signal schedule with fixed execution and lookback stresses."""

import argparse
from decimal import localcontext
import json
from pathlib import Path
import sys

import director_lab as lab
import director_ledger as ledger
from director_ledger import ASSETS, check
import director_rules as rules
import fleet_basket as basket
from search_checkpoint import compact
from vision import sha

# Extra closes, fee/slippage multiplier, adjacent lookback on the existing grid.
CASES = {
    "base": (0, 1, 0),
    "doubleCosts": (0, 2, 0),
    "dayLater": (1, 1, 0),
    "both": (1, 2, 0),
    "shorter": (0, 1, -1),
    "longer": (0, 1, 1),
}
TOTALS = ("feePaid", "slipPaid", "borrowPaid", "fills", "cycles", "marginCalls")


def neighbor(gene, shift):
    """Keep the original setting at a grid boundary. Do not wrap around."""
    rules.validate(gene, ASSETS)
    field = 2 if gene[0] == "pairs" else 1
    grid = rules._WINDOWS
    pos = grid.index(gene[field]) + shift
    candidate = list(gene)
    if 0 <= pos < len(grid):
        candidate[field] = grid[pos]
    rules.validate(candidate, ASSETS)
    return candidate


def frames(previous, current, rows, variants):
    """Recover intended orders, including blocked orders that generated no fill."""
    bars = current["bars"]
    offset = len(previous["bars"]["BTC"])
    cache = {}
    check(len(bars["BTC"]) == offset + len(rows), "GRID")
    for j, row in enumerate(rows):
        i = offset + j
        key = row["rule"]
        if key is not None and key not in cache:
            # Only rules already present at the previous issue can trade here.
            slot = previous["pool"][key]
            check(key == lab.identity(slot["gene"]), "RULE")
            candidates = {}
            for shift in (0, -1, 1):
                gene = neighbor(slot["gene"], shift)
                digest = lab.identity(gene)
                if digest != key:
                    variants[digest] = gene
                candidates[shift] = (
                    digest,
                    rules.targets(bars, gene, start=slot["start"]),
                )
            cache[key] = candidates
        signals = {}
        for shift in (0, -1, 1):
            if key is None:
                signals[shift] = dict(rule=None, targets=dict.fromkeys(ASSETS, 0))
            else:
                digest, path = cache[key][shift]
                signals[shift] = dict(
                    rule=digest, targets={a: path[a][i - 1] for a in ASSETS}
                )
        if not j:
            check(signals[0]["targets"] == previous["pending"], "PENDING")
        yield (
            lab.day(bars["BTC"][i - 1]),
            {a: bars[a][i] for a in ASSETS},
            signals,
            row,
        )


def metrics(before, after):
    opening = before["equity"]
    change = 100 * (after["equity"] / opening - 1) if opening else None
    return dict(
        opening=opening,
        equity=after["equity"],
        netPct=change,
        **{k: after[k] - before[k] for k in TOTALS},
    )


def compare(before, accounts):
    values = {k: metrics(before[k], accounts[k]) for k in CASES}
    base = values["base"]["netPct"]
    for row in values.values():
        rate = row["netPct"]
        row["deltaPp"] = rate - base if base is not None and rate is not None else None
    return values


class Scenarios:
    def __init__(self):
        self.accounts = {name: basket.initial(ASSETS) for name in CASES}
        self.books = {
            name: ledger.Ledger(cost_multiplier=cost)
            for name, (_, cost, _) in CASES.items()
        }
        self.initial = self.snapshot()
        self.delay = (None, dict(rule=None, targets=dict.fromkeys(ASSETS, 0)))
        self.months = []
        self.rows = []
        self.variants = {}

    def snapshot(self):
        # The opening balances and cumulative counters are scalars.
        return {
            k: {f: v[f] for f in (*TOTALS, "equity")} for k, v in self.accounts.items()
        }

    def close(self, signal_day, bars, signals, row):
        day = row["day"]
        month = day[:7]
        if not self.months or self.months[-1]["month"] != month:
            self.opening = self.snapshot()
            self.months.append(dict(month=month, first=day, days=0))
        values = {}
        for name, (lag, cost, shift) in CASES.items():
            src, signal = self.delay if lag else (signal_day, signals[shift])
            account = self.accounts[name]
            events = basket.step(
                account,
                {a: float(bars[a]["close"]) for a in ASSETS},
                {a: bars[a]["tradable"] == "true" for a in ASSETS},
                signal["targets"],
                minutes=1440,
                fee=10 * cost,
                slip=5 * cost,
            )
            book = self.books[name]
            book.close(bars, events)
            book.reconcile(account)
            if name == "base":
                expected = [dict(**f, day=day, rule=signal["rule"]) for f in events]
                check(expected == row["fills"], "BASE_FILLS")
                ledger.compare(ledger.number(row["equity"]), book.equity, "BASE_EQUITY")
            values[name] = dict(
                signalDay=src, **signal, equity=account["equity"], fills=len(events)
            )
        # Keep the delay line across both month and issue boundaries.
        self.delay = signal_day, signals[0]
        self.rows.append(dict(day=day, cases=values))
        window = self.months[-1]
        window["days"] += 1
        window.update(last=day, cases=compare(self.opening, self.accounts))

    def result(self, daily):
        values = compare(self.initial, self.accounts)
        for name, account in self.accounts.items():
            if not self.rows:
                values[name].update(netPct=None, deltaPp=None)
            values[name].update(
                ddPct=account["ddPct"],
                insolvent=account["insolvent"],
                deficit=account["deficit"],
                differentTargets=sum(
                    d["cases"][name]["targets"] != d["cases"]["base"]["targets"]
                    for d in self.rows
                ),
            )
        return dict(
            steps=len(self.rows),
            cases=values,
            months=self.months,
            borrowBpsDay=2,
            scenarioCount=len(CASES),
            variantCount=len(self.variants),
            parameters={
                name: dict(
                    extraDays=lag,
                    feeBps=10 * cost,
                    slipBps=5 * cost,
                    lookbackShift=shift,
                )
                for name, (lag, cost, shift) in CASES.items()
            },
            variants=self.variants,
            dailySha256=sha(compact(self.rows)),
            **({"days": self.rows} if daily else {}),
        )


def run(root, day, head, *, daily=False):
    with localcontext() as ctx:
        ctx.prec = 50
        scenarios = Scenarios()
        account = ledger.Ledger()
        state = None
        for index, report in enumerate(ledger.issues(root, day, head), 1):
            previous, rows = state, []
            state = ledger.advance(previous, report, account, rows)
            if previous is not None:
                for args in frames(previous, state, rows, scenarios.variants):
                    scenarios.close(*args)
            check(
                compact(scenarios.accounts["base"]) == compact(state["account"]),
                "BASE_ACCOUNT",
            )
        return dict(
            schema="director-stress-v1",
            day=day,
            head=head,
            reports=index,
            accepted=False,
            status="REPLAYED" if scenarios.rows else "WARMUP_ONLY",
            **scenarios.result(daily),
        )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("day", help="UTC issue date, YYYY-MM-DD")
    cli.add_argument("head", help="Separately saved SHA-256 of report.json")
    cli.add_argument(
        "--daily",
        action="store_true",
        help="Include the signal date, weights and result of each close",
    )
    args = cli.parse_args(argv)
    try:
        result = run(args.root, args.day, args.head, daily=args.daily)
        print(
            json.dumps(result, sort_keys=True, allow_nan=False, separators=(",", ":"))
        )
        return 0
    except ledger.Difference as exc:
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
    print("DIRECTOR_STRESS_FAILED", reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
