"""Restart only the local grid worker. No checkpoint is a published result."""

import json
from math import isfinite

import numpy as np

from portfolio import INITIAL
from search_storage import publication_lock, save_block
from vision import DAY, START, DataError, sha

BLOCK = 8


def verify_account(row, detail, begin, days, *, bars=None, delta=None, windows=(), code="CHECKPOINT_INVALID"):
    """Reconcile a sparse base-case ledger without recomputing the strategy.

    Checkpoints and queue replies must also match the pinned candles and
    daily excess returns. A portable view may have only the published files.
    """
    try:
        _account(row, detail, begin, days, bars, delta, windows)
    except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError) as exc:
        raise DataError(code) from exc


def _account(row, detail, begin, days, bars, delta, windows):
    def require(ok):
        if not ok:
            raise ValueError("Invalid account")

    def check(value, expected):
        require(type(value) in (float, int) and isfinite(value) and value == expected)

    def series(values, expected):
        require(type(values) is list and len(values) == len(expected))
        for value, point in zip(values, expected):
            check(value, point)

    prices, trades, metrics = detail["prices"], detail["trades"], detail["metrics"]
    require(type(prices) is list and len(prices) == days and type(trades) is list and len(trades) < days)
    # The published base case is all-in/all-out at 10 bps. Do not infer the
    # fee rate from the same fields whose consistency is being checked.
    rate = 10 / 10_000
    cash = peak = INITIAL
    units = turnover = worst = 0.0
    hold_units = None
    curve, hold = [], []
    cursor = fills = cycles = invested = 0
    first = (begin - START).days
    if bars is not None:
        require(first > 0 and len(bars) == first + days)
    for i, price in enumerate(prices):
        require(type(price) in (int, float) and isfinite(price) and price > 0)
        day = begin + i * DAY
        last = i == days - 1
        invested += units > 0
        if bars is not None:
            bar = bars[first + i]
            require(bar["day_utc"] == str(day) and price == float(bar["close"]))
            require(bar["tradable"] in ("true", "false"))
            tradable = bar["tradable"] == "true"
            if hold_units is None and tradable and not last:
                hold_units = (INITIAL / (1 + rate)) / price
            hold.append(INITIAL if hold_units is None else hold_units * price)
        if cursor < len(trades) and trades[cursor]["day"] == str(day):
            trade = trades[cursor]
            cursor += 1
            require(not last and trade["signal"] == str(day - DAY))
            check(trade["close"], price)
            action = trade["action"]
            if bars is not None:
                require((action != "BLOCKED") == tradable)
            notional = 0.0
            if action == "BUY":
                require(units == 0 and cash > 0)
                notional = cash / (1 + rate)
                units, cash = notional / price, 0.0
            elif action == "SELL":
                require(units > 0)
                notional = units * price
                cash, units = notional - notional * rate, 0.0
                cycles += 1
            else:
                require(action == "BLOCKED")
            charge = notional * rate
            equity = cash + units * price
            check(trade["quantity"], units)
            check(trade["cash"], cash)
            check(trade["fee"], charge)
            check(trade["equity"], equity)
            turnover += notional / (equity + charge)
            fills += action != "BLOCKED"
        equity = cash + units * price
        peak = max(peak, equity)
        worst = max(worst, 1 - equity / peak)
        curve.append(equity)
    # Unconsumed events include duplicate, reordered and out-of-period dates.
    require(cursor == len(trades))
    balances = np.asarray(curve)
    series(detail["curve"], balances.round(4))
    series(row["spark"], balances[np.linspace(0, days - 1, 45, dtype=int)].round(2))
    for key, expected in (("fills", fills), ("cycles", cycles)):
        require(type(metrics[key]) is int and type(row[key]) is int and metrics[key] == row[key] == expected)
    for key, field, expected in (("net_pct", "net", 100 * (curve[-1] / INITIAL - 1)),
                                 ("max_dd_pct", "dd", 100 * worst),
                                 ("turnover", "turnover", turnover)):
        check(metrics[key], expected)
        check(row[field], expected)
    check(metrics["invested_pct"], 100 * invested / (days - 1))
    if bars is not None:
        benchmark = np.asarray(hold)
        series(detail["hold"], benchmark.round(4))
        check(row["hold"], 100 * (hold[-1] / INITIAL - 1))
        peaks = np.maximum.accumulate(np.r_[INITIAL, benchmark])[1:]
        check(row["holdDD"], 100 * float((1 - benchmark / peaks).max()))
        returns = balances / np.r_[INITIAL, balances[:-1]] - 1
        excess = returns - (benchmark / np.r_[INITIAL, benchmark[:-1]] - 1)
        series(delta, excess)
        check(row["edge"], float(excess.mean() * 10_000))
        edges = [float(excess[(b - begin).days:(c - begin).days].mean() * 10_000) for _, b, c in windows]
        series(row["windows"], edges)
        require(type(row["wins"]) is int and row["wins"] == sum(x > 0 for x in edges))


class Checkpoints:
    def __init__(self, base, fingerprint, choices, days):
        self.base = base
        self.fingerprint = fingerprint
        self.choices = choices
        self.days = days
        self.blocks = {}
        self.pending = []

    def path(self, offset):
        return self.base / f".resume-{self.fingerprint}-{offset:03d}.json"

    def decode(self, raw, start):
        try:
            checksum, data = raw.split(b"\n", 1)
            if checksum != sha(data).encode("ascii"):
                raise ValueError()
            fingerprint, offset, records = json.loads(data)
            grid = self.choices[start:start + BLOCK]
            if (fingerprint, offset, len(records)) != (self.fingerprint, start, len(grid)):
                raise ValueError()
            for (row, body, delta), (symbol, family, period, core) in zip(records, grid):
                key = f"{symbol[:3]}-{family}-{period}"
                if (row["id"], row["symbol"], row["family"], row["period"], row["core"]) != (
                    key, symbol, family, period, core
                ):
                    raise ValueError()
                if (sha(body.encode()) != row["hash"] or json.loads(body)["id"] != key
                        or len(delta) != self.days or not all(isfinite(x) for x in delta)):
                    raise ValueError()
            return records
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            raise DataError("CHECKPOINT_INVALID") from error

    def load(self):
        found = {}
        if not self.base.is_dir():
            return found
        with publication_lock(self.base / ".publish.lock"):
            for start in range(0, len(self.choices), BLOCK):
                path = self.path(start)
                if path.is_symlink():
                    raise DataError("CHECKPOINT_INVALID")
                if not path.exists():
                    continue
                raw = path.read_bytes()
                records = self.decode(raw, start)
                self.blocks[path] = sha(raw)
                found.update(enumerate(records, start))
        return found

    def add(self, index, row, detail, delta):
        # Serialize before the bootstrap pass mutates the classification of rows.
        self.pending.append((row, detail.decode(), delta.tolist()))
        if len(self.pending) < BLOCK and index + 1 < len(self.choices):
            return
        start = index + 1 - len(self.pending)
        data = json.dumps([self.fingerprint, start, self.pending], ensure_ascii=False,
                          separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
        raw = sha(data).encode("ascii") + b"\n" + data
        self.pending.clear()
        self.store(start, raw)

    def store(self, start, raw):
        path = self.path(start)
        if save_block(path, raw):
            self.blocks[path] = sha(raw)
