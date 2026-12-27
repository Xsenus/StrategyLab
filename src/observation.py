"""Daily DEMO controls. One UTC clock, no network, backdated input or candidate approval."""

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

import dataset
from dataset import DLL, require_id
from lab import series
from paper import INITIAL, RULES, account, check_journal_writes, journal_write
from vision import DAY, NUMBER, DataError, encode, sha

FIRST_ALLOWED = date(2026, 1, 1)
OPEN = time(0, 20)
DEADLINE = time(3)
PAIRS = ("BTC", "ETH")
WINDOW = 20
SPEC_FIELDS = {"schema", "mode", "source", "started", "first_report", "deadline_utc",
               "bps", "rules", "initial"}
EVENT_FIELDS = {"status", "recorded", "attempt", "mode", "source", "candle", "timely"}
INPUT_ERRORS = {
    "OBS_INPUT", "OBS_MISSING", "OBS_PROFILE", "OBS_AVAILABILITY", "OBS_SNAPSHOT",
    "OBS_IMPORT", "OBS_BATCH", "OBS_PRICES", "OBS_REVISION", "OBS_SIGNAL", "OBS_EXECUTION",
    "OBS_BALANCE", "OBS_REPLAY", "OBS_PERIOD", "INVALID_ID", "DIGEST_MISMATCH",
}


def clock():
    return datetime.now(UTC)


def ensure(ok, code):
    if not ok:
        raise DataError(code)


def parse_object(raw, code, *, canonical=False):
    def unique(pairs):
        fields = dict(pairs)
        ensure(len(fields) == len(pairs), code)
        return fields

    try:
        data = json.loads(raw, object_pairs_hook=unique)
        if canonical:
            # The archive rebuilds the chain from these exact bytes.
            ensure(raw == encode(data), code)
    except (RecursionError, ValueError, TypeError) as exc:
        raise DataError(code) from exc
    ensure(isinstance(data, dict), code)
    return data


def saved_utc(value):
    # Only the timestamps written by the journal. Do not truncate a seventh
    # fractional digit and turn a late observation into an on-time one.
    ensure(isinstance(value, str), "OBS_CLOCK")
    try:
        when = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataError("OBS_CLOCK") from exc
    ensure(when.tzinfo == UTC and when.isoformat() == value, "OBS_CLOCK")
    return when


def publication_time(value):
    # fromisoformat can normalize +00:60 or drop a subsecond offset at UTC.
    # Check the spelling before conversion, just as for L27 receipts.
    ensure(isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-?[0-9]{2}-?[0-9]{2}[Tt ][0-9]{2}:?[0-9]{2}"
        r"(?::?[0-9]{2}(?:[.,][0-9]{1,6}0*)?)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)", value
    ), "OBS_AVAILABILITY")
    try:
        when = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataError("OBS_AVAILABILITY") from exc
    ensure(when.tzinfo is not None, "OBS_AVAILABILITY")
    return when


def local_bytes(path):
    """Open only a single, ordinary file below a path without redirects."""
    try:
        dataset._release_parents(path)
        info = dataset._release_entry(path)
    except DataError as exc:
        raise DataError("OBS_SNAPSHOT") from exc
    # StrategyLab.Data also rejects sources above 8 MiB. Bound the read even
    # if the file grows, and reject a replacement before consuming its bytes.
    ensure(info.st_size <= 8 * 1024 * 1024, "OBS_SNAPSHOT")

    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=opener) as stream:
        actual = os.fstat(stream.fileno())
        ensure(os.path.samestat(info, actual) and stat.S_ISREG(actual.st_mode)
               and actual.st_nlink == 1 and info.st_size == actual.st_size, "OBS_SNAPSHOT")
        data = stream.read(info.st_size + 1)
    ensure(len(data) == info.st_size, "OBS_SNAPSHOT")
    return data


def verified(path, digest):
    data = local_bytes(path)
    ensure(sha(data) == digest, "DIGEST_MISMATCH")
    return data


def local_profile(folder, symbol, entry, now):
    ensure(isinstance(entry, dict) and "snapshot" in entry and "available_utc" in entry, "OBS_PROFILE")
    day = now.date()
    available = publication_time(entry["available_utc"]).astimezone(UTC)
    ensure(available <= now and available.date() == day, "OBS_AVAILABILITY")
    snapshot = folder / require_id(entry["snapshot"])
    try:
        dataset._check_release(snapshot, {"manifest.json", "source.csv", "bars.csv"})
    except (DataError, FileNotFoundError) as exc:
        raise DataError("OBS_SNAPSHOT") from exc
    manifest = local_bytes(snapshot / "manifest.json")
    meta = parse_object(manifest, "OBS_PROFILE")
    ensure(set(meta) == {"schema", "venue", "symbol", "timeframe", "as_of_utc", "first", "last",
                         "rows", "duplicates", "zero_volume_days", "source_sha256", "bars_sha256", "id"}
           and meta["schema"] == "daily-v1" and meta["venue"] == "BINANCE"
           and meta["symbol"] == symbol + "/USDT" and meta["timeframe"] == "1d"
           and meta["as_of_utc"] == str(day) and meta["first"] == str(day - WINDOW * DAY)
           and meta["last"] == str(day - DAY)
           and type(meta["rows"]) is int and meta["rows"] == WINDOW
           and type(meta["duplicates"]) is int and meta["duplicates"] == 0
           and type(meta["zero_volume_days"]) is int and 0 <= meta["zero_volume_days"] <= WINDOW,
           "OBS_PROFILE")
    source = require_id(meta["source_sha256"])
    require_id(meta["bars_sha256"])
    expected = sha(f"StrategyLab/daily-v1/{day}/{source}".encode())
    ensure(expected == meta["id"] == entry["snapshot"], "OBS_SNAPSHOT")
    return snapshot, meta, available, manifest


def validate_tradability(history, symbol, rows):
    # The journal retains the execution flag only for each observed candle.
    # Gaps and retries make the previous record's index unreliable.
    flags = {row["day_utc"]: row["tradable"] == "true" for row in rows}
    for event in reversed(history):
        if event["candle"] < rows[0]["day_utc"]:
            break
        if event["status"] == "READY":
            ensure(flags.get(event["candle"]) is event["batch"][symbol]["tradable"], "OBS_REVISION")


def inputs(root, source, first, now, *, history=(), expected_snapshots=None):
    """The report date follows the candle's opening date. Only closed data is admissible."""
    day = now.date()
    ensure(day - WINDOW * DAY >= FIRST_ALLOWED, "OBS_PERIOD")
    batch = {}
    if source == "synthetic":
        n = WINDOW + (day - first).days
        for label, seed in (("SIM-A", 7), ("SIM-B", 73)):
            values = series(seed, n)[-WINDOW:]
            batch[label] = dict(closes=list(map(str, values)), tradable=True, snapshot=None)
        return batch

    ensure(source == "local", "OBS_SOURCE")
    path = root / "inbox" / (str(day - DAY) + ".json")
    try:
        inbox = local_bytes(path)
    except FileNotFoundError as exc:
        raise DataError("OBS_MISSING") from exc
    files = parse_object(inbox, "OBS_PROFILE")
    ensure(set(files) == set(PAIRS), "OBS_PROFILE")
    if expected_snapshots is not None:
        # A review may read only the exact releases in the pinned journal.
        # Check both references before following either one from the inbox.
        ensure(all(isinstance(files[s], dict) and files[s].get("snapshot") == expected_snapshots[s + "/USDT"]
                   for s in PAIRS), "OBS_SNAPSHOT")
    folder = root / "snapshots"
    # Both profiles must pass before reading either CSV or starting the importer.
    profiles = [local_profile(folder, symbol, files[symbol], now) for symbol in PAIRS]
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
           "DOTNET_ROOT", "DOTNET_ROOT_X64", "LD_LIBRARY_PATH") if k in os.environ}
    # The importer can publish a new snapshot. Give it only private copies of
    # the exact bytes checked here, never the operator's input or output paths.
    temporary = Path(gettempdir()).resolve()
    ensure(not any(temporary.is_relative_to(p.resolve()) for p in (path.parent, folder)), "OBS_SNAPSHOT")
    with TemporaryDirectory(dir=temporary) as tmp:
        stage = Path(tmp)
        captured = []
        for snapshot, meta, available, manifest in profiles:
            copy = stage / snapshot.name
            copy.mkdir()
            (copy / "manifest.json").write_bytes(manifest)
            (copy / "source.csv").write_bytes(verified(snapshot / "source.csv", meta["source_sha256"]))
            data = verified(snapshot / "bars.csv", meta["bars_sha256"])
            (copy / "bars.csv").write_bytes(data)
            captured.append((copy, meta, available, data))
        # .NET re-parses both CSV sources and compares each complete snapshot
        # byte-for-byte, including the original manifest formatting.
        for copy, meta, available, data in captured:
            run = subprocess.run(["dotnet", str(DLL), "import", str(copy / "source.csv"),
                                  str(day), str(stage)], env=env, timeout=60, capture_output=True)
            ensure(run.returncode == 0 and json.loads(run.stdout) == meta, "OBS_IMPORT")
            rows = list(csv.DictReader(io.StringIO(data.decode("ascii"))))
            validate_tradability(history, meta["symbol"], rows)
            batch[meta["symbol"]] = dict(closes=[r["close"] for r in rows],
                                         tradable=rows[-1]["tradable"] == "true", snapshot=meta["id"],
                                         available_utc=available.isoformat())
    return batch


def signal(rule, closes):
    if rule != "sma20":
        return int(rule == "hold")
    with localcontext() as ctx:
        ctx.prec = 34
        prices = list(map(Decimal, closes))
        target = int(prices[-1] * WINDOW > sum(prices))
    exact = list(map(Fraction, closes))
    ensure(target == int(exact[-1] > sum(exact) / WINDOW), "OBS_SIGNAL")
    return target


def check_fill(previous, bar, target, next_target, row):
    """Check the engine's recorded decision and balances against its original inputs."""
    ensure(isinstance(row, dict) and set(row) == {
        "day", "signal_day", "target", "next_target", "close", "tradable", "action",
        "cost", "cash", "quantity", "equity", "peak", "drawdown_pct",
    }, "OBS_REPLAY")
    signal_day = str(date.fromisoformat(bar["day_utc"]) - DAY) if target is not None else None
    ensure(row["signal_day"] == signal_day
           and type(row["target"]) is type(target) and row["target"] == target
           and type(row["next_target"]) is int and row["next_target"] == next_target, "OBS_SIGNAL")
    ensure(row["day"] == bar["day_utc"] and row["tradable"] is (bar["tradable"] == "true")
           and isinstance(row["close"], str) and Decimal(row["close"]).is_finite(), "OBS_EXECUTION")
    price = Fraction(bar["close"])
    cash = Fraction(previous["cash"]) if previous else Fraction(str(INITIAL))
    units = Fraction(previous["quantity"]) if previous else Fraction()
    value = cash + units * price
    action, cost = "NONE", Fraction()
    if target is not None and target != int(units > 0):
        if bar["tradable"] == "false":
            action = "BLOCKED"
        elif target:
            action, cost = "BUY", cash / 1001
            units, cash = (cash - cost) / price, Fraction()
        else:
            action, cost = "SELL", units * price / 1000
            cash, units = units * price - cost, Fraction()
    ensure(action == row["action"] and Fraction(row["close"]) == price, "OBS_EXECUTION")
    equity = value - cost
    peak = max(Fraction(previous["peak"]) if previous else Fraction(str(INITIAL)), equity)
    drawdown = 100 * (1 - equity / peak)
    for field, expected in (("cost", cost), ("cash", cash), ("quantity", units),
                            ("equity", equity), ("peak", peak), ("drawdown_pct", drawdown)):
        ensure(isinstance(row[field], str) and Decimal(row[field]).is_finite()
               and abs(Fraction(row[field]) - expected) <= max(Fraction(1), abs(expected)) / 10**25,
               "OBS_BALANCE")


def validate_batch(source, when, batch, *, seen_snapshots=None):
    labels = {"SIM-A", "SIM-B"} if source == "synthetic" else {s + "/USDT" for s in PAIRS}
    ensure(source in ("local", "synthetic") and isinstance(batch, dict)
           and set(batch) == labels, "OBS_BATCH")
    fields = {"closes", "tradable", "snapshot"}
    if source == "local":
        fields.add("available_utc")
    # A daily-v1 ID binds the UTC report date and the source for one pair.
    # It cannot identify a second successful day, even after a long gap.
    snapshots = set() if seen_snapshots is None else seen_snapshots
    for item in batch.values():
        ensure(isinstance(item, dict) and set(item) == fields
               and type(item["tradable"]) is bool, "OBS_BATCH")
        closes = item["closes"]
        ensure(isinstance(closes, list) and len(closes) == WINDOW
               and all(isinstance(p, str) and NUMBER.fullmatch(p) and Decimal(p) > 0
                       for p in closes), "OBS_PRICES")
        if source == "synthetic":
            ensure(item["snapshot"] is None, "OBS_SNAPSHOT")
        else:
            snapshot = require_id(item["snapshot"])
            ensure(snapshot not in snapshots, "OBS_SNAPSHOT")
            snapshots.add(snapshot)
            available = publication_time(item["available_utc"])
            ensure(available.utcoffset() == UTC.utcoffset(when) and available <= when
                   and available.date() == when.date(), "OBS_AVAILABILITY")
    return {f"{label}:{rule}" for label in labels for rule in ("sma20", "cash", "hold")}


def positions(previous, day, batch):
    result = {}
    for label, item in batch.items():
        bar = dict(day_utc=str(day - DAY), close=item["closes"][-1],
                   tradable="true" if item["tradable"] else "false")
        for rule in RULES:
            key = label + ":" + rule
            old = previous.get(key)
            adjacent = old and old["day"] == str(day - 2 * DAY)
            # Never trade a stale signal or invent a closing price for an absent day.
            target = old["next_target"] if adjacent else None
            next_target = signal(rule, item["closes"])
            # Both inputs contain only scalar values. Keep the originals for
            # verification even if a faulty engine changes a supplied field.
            row = account(old.copy() if old else None, bar.copy(), target, next_target)
            check_fill(old, bar, target, next_target, row)
            result[key] = row
    return result


def calendar_folder(root, *, create=False):
    """Use physical, private directories for both live journals and offline copies."""
    ensure(".." not in root.parts, "OBS_PATH")
    try:
        dataset._release_parents(root, create=create)
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        dataset._release_entry(root, folder=True)
    except FileNotFoundError as exc:
        raise DataError("OBS_NOT_STARTED") from exc
    except DataError as exc:
        raise DataError("OBS_PATH") from exc


def journal_path(root, *, create=False):
    calendar_folder(root, create=create)
    path = root / "calendar.sqlite3"
    # SQLite opens these sibling files automatically during transactions and recovery.
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            dataset._release_entry(root / (path.name + suffix))
        except FileNotFoundError:
            ensure(suffix or create, "OBS_NOT_STARTED")
        except DataError as exc:
            raise DataError("OBS_PATH") from exc
    return path


@contextmanager
def connection(root, create=False, *, read_only=False):
    path = journal_path(root, create=create)
    mode = "ro" if read_only else ("rwc" if create else "rw")
    target = path.absolute().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(target, timeout=150, uri=True)) as db, db:
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        if not read_only:
            check_journal_writes(db, ("pilot", "event"), "OBS_SCHEMA")
        yield db


def create_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS pilot (id INTEGER PRIMARY KEY CHECK(id=1), "
               "spec BLOB NOT NULL, head TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS event (seq INTEGER PRIMARY KEY, "
               "payload BLOB NOT NULL, digest TEXT NOT NULL)")


def start(root, source):
    ensure(source in ("local", "synthetic"), "OBS_SOURCE")
    with connection(root, True) as db:
        create_tables(db)
        saved = db.execute("SELECT spec FROM pilot").fetchone()
        if saved:
            spec = parse_object(saved[0], "OBS_SPEC")
            ensure(spec["source"] == source, "OBS_SOURCE_LOCKED")
            restore(db, clock())
            return spec
        ensure(db.execute("SELECT 1 FROM event LIMIT 1").fetchone() is None, "OBS_CHAIN")
        now = clock()
        first = now.date() + DAY
        ensure(first - WINDOW * DAY >= FIRST_ALLOWED, "OBS_PERIOD")
        spec = dict(schema=1, mode="DEMO", source=source, started=now.isoformat(),
                    first_report=str(first), deadline_utc="03:00", bps=10,
                    rules=sorted(RULES), initial=INITIAL)
        raw = encode(spec)
        journal_write(db, "INSERT INTO pilot VALUES(1,?,?)", (raw, sha(raw)), "OBS_WRITE")
        return spec


def restore(db, now, anchor=None):
    records = db.execute("SELECT id,spec,head FROM pilot").fetchmany(2)
    ensure(len(records) == 1 and records[0][0] == 1, "OBS_SPEC")
    _, raw, head = records[0]
    spec = parse_object(raw, "OBS_SPEC", canonical=True)
    ensure(set(spec) == SPEC_FIELDS and spec["source"] in ("local", "synthetic") and spec["mode"] == "DEMO"
           and spec["rules"] == sorted(RULES) and type(spec["bps"]) is int and spec["bps"] == 10
           and spec["deadline_utc"] == "03:00" and spec["initial"] == INITIAL
           and type(spec["schema"]) is int and spec["schema"] == 1, "OBS_SPEC")
    first = date.fromisoformat(spec["first_report"])
    last = saved_utc(spec["started"])
    ensure(now >= last and first == last.date() + DAY and spec["first_report"] == str(first)
           and first - WINDOW * DAY >= FIRST_ALLOWED, "OBS_CLOCK")
    events, balances, digest = [], {}, sha(raw)
    anchor_seen = anchor is None or require_id(anchor) == digest
    completed, attempts, snapshots = set(), {}, set()
    for seq, payload, expected in db.execute("SELECT seq,payload,digest FROM event ORDER BY seq"):
        ensure(isinstance(payload, bytes), "OBS_EVENT")
        digest = sha(digest.encode() + payload)
        ensure(seq == len(events) + 1 and digest == expected, "OBS_CHAIN")
        event = parse_object(payload, "OBS_EVENT", canonical=True)
        status = event.get("status")
        ensure(isinstance(status, str) and (status == "READY" or status in INPUT_ERRORS), "OBS_EVENT")
        fields = EVENT_FIELDS | {"batch", "rows"} if status == "READY" else EVENT_FIELDS
        ensure(set(event) == fields and type(event["attempt"]) is int, "OBS_EVENT")
        when = saved_utc(event["recorded"])
        ensure(last <= when <= now and when.date() >= first, "OBS_CLOCK")
        ensure(when.date() not in completed, "OBS_DUPLICATE")
        attempts[when.date()] = attempts.get(when.date(), 0) + 1
        ensure(when.time() >= OPEN
               and event["mode"] == spec["mode"] == "DEMO" and event["source"] == spec["source"]
               and event["attempt"] == attempts[when.date()] <= 3
               and event["candle"] == str(when.date() - DAY)
               and event["timely"] is (when.time() <= DEADLINE), "OBS_EVENT")
        if event["status"] == "READY":
            keys = validate_batch(spec["source"], when, event.get("batch"), seen_snapshots=snapshots)
            validate_overlap(events, when.date(), event["batch"])
            balances = positions(balances, when.date(), event["batch"])
            ensure(set(balances) == keys and encode(event.get("rows")) == encode(balances),
                   "OBS_REPLAY")
            completed.add(when.date())
        last = when
        events.append(event)
        anchor_seen = anchor_seen or digest == anchor
    ensure(head == digest, "OBS_CHAIN")
    ensure(anchor_seen, "OBS_ANCHOR")
    return spec, events, balances, head


def validate_overlap(events, day, batch):
    last = next((e for e in reversed(events) if e["status"] == "READY"), None)
    if last:
        shift = (day - datetime.fromisoformat(last["recorded"]).date()).days
        if shift < WINDOW:
            for label, item in batch.items():
                old = last["batch"][label]["closes"][shift:]
                ensure(list(map(Decimal, old)) == list(map(Decimal, item["closes"][:-shift])),
                       "OBS_REVISION")


def observe(root):
    return observe_checked(root)[0]


def observe_checked(root, *, anchor=None, expected_source=None):
    """Validate the binding and append (or return today's result) under the same lock."""
    with connection(root) as db:
        now = clock()
        spec, events, balances, head = restore(db, now, anchor)
        ensure(expected_source is None or spec["source"] == expected_source, "OBS_SOURCE_LOCKED")
        day = now.date()
        first = date.fromisoformat(spec["first_report"])
        ensure(day >= first and now.time() >= OPEN, "OBS_TOO_EARLY")
        today = [e for e in events if e["recorded"][:10] == str(day)]
        if today and (today[-1]["status"] == "READY" or len(today) >= 3):
            return today[-1], head, False
        try:
            batch = inputs(root, spec["source"], first, now, history=events)
            snapshots = {item["snapshot"] for event in events if event["status"] == "READY"
                         for item in event["batch"].values()}
            keys = validate_batch(spec["source"], now, batch, seen_snapshots=snapshots)
            validate_overlap(events, day, batch)
            rows = positions(balances, day, batch)
            ensure(set(rows) == keys, "OBS_REPLAY")
            event = dict(status="READY", batch=batch, rows=rows)
        except DataError as error:
            code = str(error).partition(" ")[0]
            event = dict(status=code if code in INPUT_ERRORS else "OBS_INPUT")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ArithmeticError):
            event = dict(status="OBS_INPUT")
        end = clock()
        ensure(end >= now and end.date() == day, "OBS_CLOCK")
        event.update(recorded=end.isoformat(), attempt=len(today) + 1, mode="DEMO",
                     source=spec["source"], candle=str(day - DAY), timely=end.time() <= DEADLINE)
        raw = encode(event)
        digest = sha(head.encode() + raw)
        journal_write(db, "INSERT INTO event VALUES(?,?,?)", (len(events) + 1, raw, digest), "OBS_WRITE")
        journal_write(db, "UPDATE pilot SET head=? WHERE id=1 AND head=?", (digest, head), "OBS_WRITE")
        return event, digest, True


def add_cost(a, b):
    # Account rows carry up to 34 significant digits. Allow for different
    # decimal scales and one carry when adding non-negative costs.
    with localcontext() as ctx:
        scale = min(a.as_tuple().exponent, b.as_tuple().exponent)
        ctx.prec = max(a.adjusted(), b.adjusted()) - scale + 2
        return a + b


def execution_summary(calendar, by_date):
    """Match only actual simulated fills to closes in the same verified event."""
    orders, errors = [], []
    compared = blocked = 0
    maximum = None
    for day in calendar:
        for event in by_date.get(day["day"], []):
            if event["status"] != "READY":
                errors.append(dict(day=day["day"], attempt=event["attempt"], status=event["status"]))
                continue
            for key, row in sorted(event["rows"].items()):
                action = row["action"]
                if action == "NONE":
                    continue
                symbol = key.split(":")[0]
                expected = event["batch"][symbol]["closes"][-1]
                simulated = difference = None
                if action == "BLOCKED":
                    blocked += 1
                else:
                    ensure(action in ("BUY", "SELL"), "OBS_EXECUTION")
                    simulated = row["close"]
                    delta = Decimal(simulated) - Decimal(expected)
                    maximum = max(maximum or Decimal(0), abs(delta))
                    difference = str(delta) if delta else "0"
                    compared += 1
                orders.append(dict(day=day["day"], candle=event["candle"], control=key,
                                   signal_day=row["signal_day"], action=action, expected_close=expected,
                                   simulated_close=simulated, difference=difference))
    return dict(compared=compared, blocked=blocked, orders=orders, errors=errors,
                max_abs_difference=None if maximum is None else str(maximum))


def report(root, detail=None, anchor=None, *, first_30=False, execution_audit=False, include_checked=False,
           daily_shadow=False, include_batches=False):
    first_30 = first_30 or execution_audit or daily_shadow or include_batches
    ensure(detail is None or not first_30, "OBS_DATE")
    with connection(root, read_only=True) as db:
        now = clock()
        # Verify the full chain, even for a report limited to the first month.
        spec, events, balances, head = restore(db, now, anchor)
    proof = {} if anchor is None else dict(verified_anchor=anchor)
    if include_checked:
        # The pilot uses this instant for the other calendar as well. Keep
        # the time of this read outside the reproducible first-month hash.
        proof["checked_utc"] = now.isoformat()
    first = date.fromisoformat(spec["first_report"])
    days, totals, by_date = [], {}, {}
    for event in events:
        by_date.setdefault(event["recorded"][:10], []).append(event)
    if detail is not None:
        ensure(first <= detail <= now.date(), "OBS_DATE")
        return dict(spec=spec, head=head, day=str(detail), attempts=by_date.get(str(detail), []), **proof)
    elapsed = (now.date() - first).days
    due = max(0, elapsed + int(now.time() >= OPEN))
    if first_30:
        due = min(due, 30)
    for index in range(due):
        day = str(first + index * DAY)
        attempts = by_date.get(day, [])
        row = dict(day=day, attempts=len(attempts), timely=False, status="MISSING_RUN",
                   errors=[e["status"] for e in attempts if e["status"] != "READY"])
        days.append(row)
        if (index == elapsed and now.time() <= DEADLINE and len(attempts) < 3
                and (not attempts or attempts[-1]["status"] != "READY")):
            row["status"] = "PENDING"
            if attempts:
                row["recorded"] = attempts[-1]["recorded"]
            continue
        if not attempts:
            continue
        last = attempts[-1]
        row.update(status=last["status"], recorded=last["recorded"])
        if last["status"] != "READY":
            continue
        row.update(timely=last["timely"], candle=last["candle"],
                   snapshots={k: v["snapshot"] for k, v in last["batch"].items()})
        row["delay_seconds"] = max(0, (datetime.fromisoformat(last["recorded"]) -
                                       datetime.combine(first + index * DAY, DEADLINE, UTC)).total_seconds())
        for key, entry in last["rows"].items():
            total = totals.setdefault(key, dict(fills=0, blocked=0, changes=0, costs=Decimal(0),
                                                 costs_days_1_15=Decimal(0), costs_days_16_30=Decimal(0)))
            total["fills"] += int(entry["action"] in ("BUY", "SELL"))
            total["blocked"] += int(entry["action"] == "BLOCKED")
            total["changes"] += int(entry["target"] is not None and entry["next_target"] != entry["target"])
            cost = Decimal(entry["cost"])
            total["costs"] = add_cost(total["costs"], cost)
            if index < 30:
                half = "costs_days_1_15" if index < 15 else "costs_days_16_30"
                total[half] = add_cost(total[half], cost)
            if first_30:
                total["last"] = entry
                total["long_signals"] = total.get("long_signals", 0) + entry["next_target"]
                total["max_drawdown_pct"] = max(total.get("max_drawdown_pct", "0"),
                                                entry["drawdown_pct"], key=Decimal)
    for key, total in totals.items():
        for field in ("costs", "costs_days_1_15", "costs_days_16_30"):
            total[field] = str(total[field])
        if not first_30:
            total["last"] = balances[key]
    pilot = days[:30]
    timely = sum(day["timely"] for day in pilot)
    gaps = [day["day"] for day in pilot if day["status"] not in ("READY", "PENDING")]
    late = [day["day"] for day in pilot if day["status"] == "READY" and not day["timely"]]
    # At exactly 03:00 a timely 29th success is still possible.
    if len(pilot) < 30 or (timely >= 28 and pilot[-1]["status"] == "PENDING"):
        status = "IN_PROGRESS"
    elif timely < 29:
        status = "TIMING_FAILED"
    elif spec["source"] == "synthetic":
        status = "DEMO_ONLY"
    else:
        status = "REVIEW_REQUIRED"
    stats = dict(status=status, accepted=False, due_days=len(pilot),
                 timely_first_30=timely, missing_first_30=gaps, late_first_30=late)
    if not first_30:
        return dict(spec=spec, head=head, **stats, controls_to_date=totals, calendar=days, **proof)
    window = dict(
        spec=spec, **stats, last_report_date=str(first + 29 * DAY), calendar=pilot,
        controls_first_30=totals, ready_first_30=timely + len(late),
        error_attempts_first_30=sum(len(day["errors"]) for day in pilot),
        recovered_first_30=[day["day"] for day in pilot if day["errors"] and day["status"] == "READY"],
    )
    # The full journal head can advance independently of this report.
    result = dict(window, window_sha256=sha(encode(window)), head=head, **proof)
    if include_batches:
        # Private input for pilot_review, from this same read snapshot. The
        # CLI never publishes the raw prices or includes them in the window.
        result["recorded_batches"] = {day["day"]: by_date[day["day"]][-1]["batch"]
                                      for day in pilot if day["status"] == "READY"}
    if daily_shadow:
        from observation_shadow import compare
        result["daily_shadow"] = compare(events, first)
    if execution_audit:
        # Keep the existing report and its hash intact. Both views use one
        # SQLite read snapshot, including during a concurrent append.
        return dict(schema="observation-executions-v1", report=result,
                    execution=execution_summary(pilot, by_date))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("start")
    setup.add_argument("--source", choices=("synthetic", "local"), required=True)
    actions.add_parser("observe")
    review = actions.add_parser("report")
    scope = review.add_mutually_exclusive_group()
    scope.add_argument("--day", type=date.fromisoformat)
    scope.add_argument("--first-30", action="store_true", help="Limit metrics to the original 30 report dates")
    scope.add_argument("--daily-shadow", action="store_true",
                       help="Rebuild the first 30 days independently with exact balances")
    scope.add_argument("--execution-audit", action="store_true",
                       help="Compare simulated fills on the first 30 dates")
    review.add_argument("--anchor", help="Require a separately retained previous head in the verified chain")
    args = parser.parse_args()
    try:
        if args.action == "start":
            result = start(args.root, args.source)
        elif args.action == "observe":
            result = observe(args.root)
        else:
            result = report(args.root, args.day, args.anchor, first_30=args.first_30,
                            execution_audit=args.execution_audit, daily_shadow=args.daily_shadow)
        print(json.dumps(result, allow_nan=False))
        if args.action == "observe" and result["status"] != "READY":
            return 4
        return 0
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ArithmeticError):
        print('{"error":"OBS_INVALID"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
