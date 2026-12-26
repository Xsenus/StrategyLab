"""Restart only the local grid worker. No checkpoint is a published result."""

from decimal import Context, Decimal, localcontext
import json
from math import isfinite

import numpy as np

from indicators import strategy
from portfolio import INITIAL, signals, simulate
from search_storage import publication_lock, save_block
from vision import DAY, START, STOP, DataError, sha

BLOCK = 8
ROW_FIELDS = frozenset(
    "id symbol family period core edge net dd hold holdDD cycles fills turnover sharpe "
    "windows wins hash stress late status reasons spark".split()
)
DETAIL_FIELDS = frozenset("id metrics curve hold trades prices stress late".split())
METRIC_FIELDS = frozenset(
    "gross_pct net_pct liquidated_pct max_dd_pct longest_underwater_days cagr_pct "
    "volatility_pct sharpe fills cycles turnover invested_pct".split()
)
TRADE_FIELDS = frozenset("day signal close action fee cash quantity equity".split())


def compact(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def number(value):
    return type(value) in (float, int) and isfinite(value)


def valid_metrics(metrics):
    if type(metrics) is not dict or metrics.keys() != METRIC_FIELDS:
        return False
    for field, value in metrics.items():
        if field in ("cycles", "fills", "longest_underwater_days"):
            if type(value) is not int or value < 0:
                return False
        elif value is None and field in ("liquidated_pct", "cagr_pct", "sharpe"):
            continue
        elif not number(value):
            return False
    return True


def validate_record(record, choice, days):
    """Only unclassified grid rows are eligible for restart, even in validation mode."""
    if type(record) is not list or len(record) != 3:
        raise ValueError()
    row, body, delta = record
    symbol, family, period, core = choice
    key = f"{symbol[:3]}-{family}-{period}"
    if (type(row) is not dict or row.keys() != ROW_FIELDS
            or row["id"] != key or row["symbol"] != symbol or row["family"] != family
            or type(row["period"]) is not int or row["period"] != period or row["core"] is not core
            or row["status"] != "EXPLORE" or row["reasons"] != []
            or not all(number(row[k]) for k in ("stress", "late"))
            or not (row["sharpe"] is None or number(row["sharpe"]))
            or type(delta) is not list or len(delta) != days or not all(map(number, delta))):
        raise ValueError()
    raw = body.encode()
    detail = json.loads(raw)
    if (sha(raw) != row["hash"] or type(detail) is not dict or detail.keys() != DETAIL_FIELDS
            or compact(detail) != raw or detail["id"] != key
            or not all(valid_metrics(detail[k]) for k in ("metrics", "stress", "late"))
            or row["sharpe"] != detail["metrics"]["sharpe"]
            or type(detail["trades"]) is not list
            or any(type(t) is not dict or t.keys() != TRADE_FIELDS for t in detail["trades"])):
        raise ValueError()


def verify_account(row, detail, begin, days, *, bars=None, delta=None, windows=(),
                   code="CHECKPOINT_INVALID", legacy=False):
    """Reconcile a sparse base-case ledger without recomputing the strategy.

    Checkpoints and queue replies must also match the pinned candles and
    daily excess returns. A portable view may have only the published files.
    """
    try:
        with localcontext(Context(prec=50)):
            if legacy and bars is not None:
                raise ValueError("Archived balances are for portable reports only")
            _account(row, detail, begin, days, bars, delta, windows, legacy)
    except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError) as exc:
        raise DataError(code) from exc


def benchmark_units(price, *, legacy=False):
    """First executable buy for the independent 10 bps hold account."""
    if legacy:
        return INITIAL / 1.001 / price
    with localcontext(Context(prec=50)):
        return float(Decimal(str(INITIAL)) / Decimal("1.001") / Decimal(str(price)))


def _account(row, detail, begin, days, bars, delta, windows, legacy):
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
    amount = float if legacy else Decimal
    rate = amount("0.001")
    cash, units = amount(str(INITIAL)), amount(0)
    peak = INITIAL
    turnover = worst = 0.0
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
                hold_units = benchmark_units(price)
            hold.append(INITIAL if hold_units is None else hold_units * price)
        if cursor < len(trades) and trades[cursor]["day"] == str(day):
            trade = trades[cursor]
            cursor += 1
            require(not last and trade["signal"] == str(day - DAY))
            check(trade["close"], price)
            action = trade["action"]
            if bars is not None:
                require((action != "BLOCKED") == tradable)
            notional = amount(0)
            if action == "BUY":
                require(units == 0 and cash > 0)
                notional = cash / (1 + rate)
                units, cash = notional / amount(str(price)), amount(0)
            elif action == "SELL":
                require(units > 0)
                notional = units * amount(str(price))
                cash, units = notional - notional * rate, amount(0)
                cycles += 1
            else:
                require(action == "BLOCKED")
            charge = float(notional * rate)
            equity = float(cash) + float(units) * price
            check(trade["quantity"], float(units))
            check(trade["cash"], float(cash))
            check(trade["fee"], charge)
            check(trade["equity"], equity)
            turnover += float(notional) / (equity + charge)
            fills += action != "BLOCKED"
        equity = float(cash) + float(units) * price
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


def validation_targets(prices, family, period, windows, signal_fn):
    # Each pass sees two preceding years and the new half-year. No learned
    # state or parameter choice is carried from a later fold into an earlier one.
    result = [0] * len(prices)
    for train, begin, end in windows:
        a, b, c = [(t - START).days for t in (train, begin, end)]
        if len(prices) < c:
            raise DataError("INSUFFICIENT")
        part = signal_fn(prices[a:c], family, period)
        if part[: b - a] != signal_fn(prices[a:b], family, period):
            raise DataError("LOOKAHEAD")
        start = b - 2 if begin == STOP else b
        result[start:c] = part[start - a :]
    return result


def replay(prices, weights, tradable, first, fee):
    metrics, ledger = simulate(prices, weights, tradable, first, fee)
    equity = np.array([r["equity"] for r in ledger])
    returns = equity / np.r_[INITIAL, equity[:-1]] - 1
    return metrics, ledger, equity, returns


def verify_scenarios(choice, row, detail, bars, days, windows, benchmarks, *, code="CHECKPOINT_INVALID"):
    """A checksum alone cannot validate the rule, its cost or the delayed signal."""
    def require(ok):
        if not ok:
            raise DataError(code)

    # Use the pinned calendar and the requested rule, never the worker's
    # operation dates or rounded chart. A delayed signal can even change
    # which orders are blocked on non-tradable days.
    symbol, family, period, _ = choice
    closes = [bar["close"] for bar in bars]
    prices = list(map(float, closes))
    tradable = [bar["tradable"] == "true" for bar in bars]
    first = len(bars) - days
    weights = (validation_targets(closes, family, period, windows, signals) if windows
               else strategy(bars, family, period))
    if symbol not in benchmarks:
        benchmarks[symbol] = {
            fee: replay(prices, [1] * len(bars), tradable, first, fee)[3] for fee in (10, 20)
        }

    metrics, ledger, _, _ = replay(prices, weights, tradable, first, 10)
    require(compact(metrics) == compact(detail["metrics"]))
    expected = [(bars[i]["day_utc"], event["action"]) for i, event in enumerate(ledger, first)
                if event["action"] in ("BUY", "SELL", "BLOCKED")]
    require(expected == [(trade["day"], trade["action"]) for trade in detail["trades"]])

    for key, targets, fee in (("stress", weights, 20), ("late", [0] + weights[:-1], 10)):
        metrics, _, _, returns = replay(prices, targets, tradable, first, fee)
        require(compact(metrics) == compact(detail[key]))
        excess = returns - benchmarks[symbol][fee]
        require(row[key] == float(excess.mean() * 10_000))


class Checkpoints:
    def __init__(self, base, fingerprint, choices, days, *, record_error="CHECKPOINT_INVALID"):
        self.record_error = record_error
        self.base = base
        self.fingerprint = fingerprint
        self.choices = choices
        self.days = days
        self.blocks = {}
        self.pending = []

    def path(self, offset):
        return self.base / f".resume-{self.fingerprint}-{offset:03d}.json"

    def check_record(self, index, record):
        try:
            if type(index) is not int or not 0 <= index < len(self.choices):
                raise ValueError()
            validate_record(record, self.choices[index], self.days)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError) as error:
            raise DataError(self.record_error) from error

    def decode(self, raw, start):
        try:
            checksum, data = raw.split(b"\n", 1)
            if checksum != sha(data).encode("ascii"):
                raise ValueError()
            fields = json.loads(data)
            fingerprint, offset, records = fields
            grid = self.choices[start:start + BLOCK]
            if (type(fields) is not list or compact(fields) != data or fingerprint != self.fingerprint
                    or type(offset) is not int or offset != start or type(records) is not list
                    or not grid or len(records) != len(grid)):
                raise ValueError()
        except (ValueError, TypeError, ArithmeticError, RecursionError) as error:
            raise DataError("CHECKPOINT_INVALID") from error
        for index, record in enumerate(records, start):
            self.check_record(index, record)
        return records

    def load(self):
        from search_storage import disk_errors

        found = {}
        with disk_errors():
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
        data = compact([self.fingerprint, start, self.pending])
        raw = sha(data).encode("ascii") + b"\n" + data
        self.pending.clear()
        self.store(start, raw)

    def store(self, start, raw):
        path = self.path(start)
        if save_block(path, raw):
            self.blocks[path] = sha(raw)
