"""Offline DEMO portfolios. Replay a synthetic series or pinned development data."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path

from dataset import read_dataset, require_id
from history import default_root
from lab import series
from portfolio import INITIAL
from vision import DAY, SCORE, START, STOP, DataError, encode, sha

FIRST = (SCORE - START).days
RATE = Decimal("0.001")
RULES = {"cash": ("cash", 0), "hold": ("hold", 0), "sma20": ("sma", 20)}


def inputs(root, version, symbol, rule):
    if rule not in RULES or symbol not in ("BTC", "ETH"):
        raise DataError("PAPER_SPEC")
    if version is None:
        seed, label = (7, "SIM-A") if symbol == "BTC" else (73, "SIM-B")
        prices = series(seed, (STOP - START).days)
        bars = [dict(day_utc=str(START + i * DAY), close=str(p), tradable="true")
                for i, p in enumerate(prices)]
        version = "synthetic-" + sha(encode(bars))
    else:
        label = symbol + "/USDT"
        bars = read_dataset(root, require_id(version))[label]
    spec = dict(schema=1, mode="DEMO", playback="accelerated", dataset=version,
                symbol=label, rule=rule, bps=10, initial=INITIAL,
                first=str(SCORE), last=str(STOP - DAY))
    if rule == "sma20":
        spec["signal_model"] = "decimal-v1"
    return spec, bars


def decisions(bars, rule):
    prices = []
    for i, bar in enumerate(bars):
        if bar["day_utc"] != str(START + i * DAY) or bar["tradable"] not in ("true", "false"):
            raise DataError("PAPER_CALENDAR")
        price = Decimal(bar["close"])
        if not price.is_finite() or price <= 0:
            raise DataError("PAPER_PRICE")
        prices.append(price)
    if len(prices) != (STOP - START).days:
        raise DataError("PAPER_CALENDAR")
    family, n = RULES[rule]
    if family != "sma":
        return [int(family == "hold")] * len(prices)
    with localcontext() as ctx:
        ctx.prec = 34
        return [int(i + 1 >= n and x * n > sum(prices[i + 1 - n:i + 1]))
                for i, x in enumerate(prices)]


def step(previous, bar, target, next_target):
    """The signal of t-1 is consumed exactly once, including on a blocked day."""
    day = date.fromisoformat(bar["day_utc"])
    if previous is not None and previous["day"] != str(day - DAY):
        raise DataError("PAPER_GAP")
    return account(previous, bar, target, next_target, mark=day == STOP - DAY)


def account(previous, bar, target, next_target, *, mark=False):
    """Apply one price to the last known balances. None means no valid prior decision."""
    day = date.fromisoformat(bar["day_utc"])
    with localcontext() as ctx:
        ctx.prec = 34
        price = Decimal(bar["close"])
        cash = Decimal(previous["cash"]) if previous else Decimal(str(INITIAL))
        units = Decimal(previous["quantity"]) if previous else Decimal(0)
        high = Decimal(previous["peak"]) if previous else cash
        action, fee = "NONE", Decimal(0)
        if mark:
            action = "MARK"
        elif target is not None and target != int(units > 0):
            if bar["tradable"] != "true":
                action = "BLOCKED"
            elif target:
                action = "BUY"
                notional = cash / (1 + RATE)
                fee = notional * RATE
                units, cash = notional / price, Decimal(0)
            else:
                action = "SELL"
                notional = units * price
                fee = notional * RATE
                cash, units = notional - fee, Decimal(0)
        equity = cash + units * price
        peak = max(high, equity)
        return dict(day=str(day), signal_day=str(day - DAY) if target is not None else None, target=target,
                    next_target=next_target, close=str(price), tradable=bar["tradable"] == "true",
                    action=action, cost=str(fee), cash=str(cash), quantity=str(units),
                    equity=str(equity), peak=str(peak), drawdown_pct=str(100 * (1 - equity / peak)))


def read_record(raw, code):
    """Preserve the types used by the writer before verifying a stored record."""
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise DataError(code)
        return fields

    def number(token):
        # A changed initial balance must not round back to the original float.
        exact = Decimal(token)
        value = float(token)
        if not exact.is_finite() or Decimal(str(value)) != exact:
            raise DataError(code)
        return value

    try:
        record = json.loads(raw, object_pairs_hook=unique, parse_float=number, parse_constant=number)
    except (ValueError, ArithmeticError, RecursionError) as exc:
        raise DataError(code) from exc
    if not isinstance(record, dict) or any(isinstance(v, (list, dict)) for v in record.values()):
        raise DataError(code)
    return record


def check_journal_writes(db, tables, code):
    """Under the writer lock, exclude triggers and objects shadowing journal tables."""
    # A TEMP trigger can target a persistent table. A BEFORE trigger can
    # silently skip an insert and an AFTER trigger can undo or alter it.
    unexpected = db.execute("""
        SELECT 1 FROM (
            SELECT tbl_name FROM main.sqlite_master WHERE type IN ('trigger', 'view')
            UNION ALL
            SELECT tbl_name FROM temp.sqlite_master WHERE type IN ('trigger', 'table', 'view')
        ) WHERE tbl_name COLLATE NOCASE IN (?, ?) LIMIT 1""", tables).fetchone()
    if unexpected:
        raise DataError(code)


def journal_write(db, sql, parameters, code):
    """Each new event, registration or head update must change exactly one row."""
    before = db.total_changes
    result = db.execute(sql, parameters)
    if result.rowcount != 1 or db.total_changes != before + 1:
        raise DataError(code)


class Journal:
    """One append-only stream per immutable experiment, plus explicit pause events."""

    def __init__(self, db, spec, bars):
        self.db = db
        self.spec = spec
        self.stream = sha(encode(spec))
        self.bars = bars
        self.targets = decisions(bars, spec["rule"])
        self.family, self.window = RULES[spec["rule"]]
        self.first = FIRST
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            check_journal_writes(db, ("paper_stream", "paper_event"), "PAPER_SCHEMA")
            db.execute("""CREATE TABLE IF NOT EXISTS paper_stream (
                stream TEXT PRIMARY KEY, spec TEXT NOT NULL, head TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS paper_event (
                stream TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
                digest TEXT NOT NULL, PRIMARY KEY(stream, seq))""")
            if db.execute("SELECT 1 FROM paper_stream WHERE stream=?", (self.stream,)).fetchone() is None:
                if db.execute("SELECT 1 FROM paper_event WHERE stream=? LIMIT 1", (self.stream,)).fetchone():
                    raise DataError("PAPER_CHAIN")
                journal_write(db, "INSERT INTO paper_stream VALUES (?,?,?)",
                              (self.stream, json.dumps(spec), self.stream), "PAPER_WRITE")
        self.restore()

    def _revision(self):
        # data_version covers commits on other connections. total_changes
        # also catches writes through this connection outside the journal.
        return self.db.execute("PRAGMA data_version").fetchone()[0], self.db.total_changes

    def restore(self):
        # Sample before the SELECT. A concurrent commit can then only force
        # an extra replay, never make an earlier snapshot look current.
        self._checked = None
        revision = self._revision()
        self.seq, self.head, self.paused, self.rows = 0, self.stream, False, []
        # Pin a consistent head. Rollback also calls restore, including after
        # rejection of a TEMP object shadowing one of these tables.
        records = self.db.execute("""
            SELECT s.head,s.spec,e.seq,e.payload,e.digest
            FROM main.paper_stream s LEFT JOIN main.paper_event e USING(stream)
            WHERE s.stream=? ORDER BY e.seq""", (self.stream,))
        expected = None
        for expected, params, seq, payload, digest in records:
            if not self.seq and encode(read_record(params, "PAPER_SPEC")) != encode(self.spec):
                raise DataError("PAPER_SPEC")
            if seq is None:
                break
            event = read_record(payload, "PAPER_REPLAY")
            # Python equality treats True, 1 and 1.0 as interchangeable.
            body = encode(event)
            if seq != self.seq + 1 or sha(self.head.encode() + body) != digest:
                raise DataError("PAPER_CHAIN")
            if "pause" in event and body == encode({"pause": not self.paused}):
                self.paused = not self.paused
            elif not self.paused and self.cursor < len(self.bars) and body == encode(self.next_row()):
                self.rows.append(event)
            else:
                raise DataError("PAPER_REPLAY")
            self.seq, self.head = seq, digest
        if expected != self.head:
            raise DataError("PAPER_CHAIN")
        self._checked = revision

    @property
    def cursor(self):
        return FIRST + len(self.rows)

    def next_row(self):
        i = self.cursor
        previous = self.rows[-1] if self.rows else None
        return step(previous, self.bars[i], self.targets[i - 1], self.targets[i])

    def append(self, event):
        digest = sha(self.head.encode() + encode(event))
        journal_write(self.db, "INSERT INTO paper_event VALUES (?,?,?,?)",
                      (self.stream, self.seq + 1, json.dumps(event), digest), "PAPER_WRITE")
        self.head, self.seq = digest, self.seq + 1

    def apply(self, action, through=None):
        """Recheck the head under a write lock. Commit in bounded, restartable batches."""
        if action not in ("pause", "resume", "replay"):
            raise DataError("PAPER_ACTION")
        if through is None:
            through = STOP - DAY
        if not SCORE <= through < STOP:
            raise DataError("PAPER_DATE")
        limit = (through - START).days + 1
        while True:
            try:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    check_journal_writes(self.db, ("paper_stream", "paper_event"), "PAPER_SCHEMA")
                    head = self.db.execute("SELECT head FROM paper_stream WHERE stream=?",
                                           (self.stream,)).fetchone()
                    if head != (self.head,) or self._checked != self._revision():
                        self.restore()
                    if action != "replay":
                        if self.paused != (action == "pause"):
                            self.append({"pause": not self.paused})
                            self.paused = not self.paused
                    else:
                        if self.paused:
                            raise DataError("PAPER_PAUSED")
                        if self.cursor > limit:
                            raise DataError("PAPER_REWIND")
                        for _ in range(min(32, limit - self.cursor)):
                            event = self.next_row()
                            self.append(event)
                            self.rows.append(event)
                    if head != (self.head,):
                        journal_write(self.db, "UPDATE paper_stream SET head=? WHERE stream=? AND head=?",
                                      (self.head, self.stream, head[0]), "PAPER_WRITE")
                        self._checked = self._revision()
                    if action != "replay" or self.cursor == limit:
                        return
            except Exception:
                # A rolled back batch must not survive in the caller's in-memory state.
                self.restore()
                raise

    def status(self):
        return dict(spec=self.spec, stream=self.stream, head=self.head, paused=self.paused,
                    days=len(self.rows), fills=sum(r["action"] in ("BUY", "SELL") for r in self.rows),
                    last=self.rows[-1] if self.rows else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("replay", "status", "pause", "resume", "review"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--dataset", help="Explicit development snapshot id, otherwise synthetic")
    parser.add_argument("--symbol", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--rule", choices=RULES, default="hold")
    parser.add_argument("--through", type=date.fromisoformat)
    args = parser.parse_args()
    if args.through and args.action != "replay":
        parser.error("--through requires replay")
    try:
        root = args.root or default_root()
        spec, bars = inputs(root, args.dataset, args.symbol, args.rule)
        path = root / "paper"
        path.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path / "demo.sqlite3", timeout=10)) as db:
            journal = Journal(db, spec, bars)
            if args.action == "review":
                from paper_review import save_review

                result = save_review(path, journal)
                print(json.dumps(result, allow_nan=False))
                return 0 if result["status"] == "MATCH" else 4
            if args.action != "status":
                journal.apply(args.action, args.through)
            print(json.dumps(journal.status(), allow_nan=False))
        return 0
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError):
        print('{"error":"PAPER_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
