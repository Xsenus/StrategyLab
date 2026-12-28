"""Closed Binance Spot days for a fixed 50-coin paper universe since 2026."""

import argparse
from contextlib import closing
from datetime import UTC, date, datetime
import http.client
import json
from pathlib import Path
import time

from dataset import bounded_bytes, publish, require_id, _release_parents
import fleet_quotes as quotes
from history import default_root
from search_checkpoint import compact
from vision import DataError, replace, sha

START = date(2026, 1, 1)
MS = 86_400_000
EPOCH = (START - date(1970, 1, 1)).days * MS
COUNT = 50
BLOCK = 31
SCHEMA = "allocator-spot-1"
# A declared, finite candidate set. No fiat, synthetic dollars, commodity pegs,
# leveraged products or additional wrapped versions of the same coin.
CANDIDATES = frozenset(
    """
BTC ETH BNB SOL XRP DOGE ADA TRX LINK LTC
BCH AVAX DOT SUI PEPE SHIB XLM NEAR ZEC DASH
AAVE UNI ICP HBAR FIL ETC ATOM ALGO TON ARB
OP POL INJ VET FET GRT IMX APT STX SEI
RUNE TIA WLD JUP BONK FLOKI WIF ENS PENDLE RENDER
TAO ONDO ENA CRV PUMP TRUMP HYPE ASTER WLFI ZEN
CAKE SAND MANA AXS GALA LDO COMP SNX CHZ FTM
THETA IOTA XTZ NEO ZIL QTUM BAT ZRX CFX LPT
QNT MINA RAY DYDX AR MASK XEC EGLD KSM SUSHI
XVS GNO JASMY LUNC APE GMX ZRO PYTH DEXE JTO
""".split()
)


def _count(day):
    if type(day) is not str or date.fromisoformat(day).isoformat() != day:
        raise DataError("PM_MARKET_DAY")
    n = (date.fromisoformat(day) - START).days
    if not BLOCK <= n <= 3660:
        raise DataError("PM_MARKET_WINDOW")
    return n


def _assets(names):
    if (
        not isinstance(names, (list, tuple))
        or len(names) != COUNT
        or any(type(a) is not str or a not in CANDIDATES for a in names)
        or len(set(names)) != COUNT
    ):
        raise DataError("PM_MARKET_ASSETS")
    return sorted(names)


def _clock(client, n):
    clock = quotes._get(client, "/api/v3/time", 1024)
    stamp = clock.get("serverTime") if isinstance(clock, dict) else None
    if (
        type(stamp) is not int
        or stamp // MS != EPOCH // MS + n
        or abs(stamp - time.time() * 1000) > quotes.CLOCK_TOLERANCE_MS
    ):
        raise DataError("PM_MARKET_CLOCK")


def _listed(client):
    data = quotes._get(
        client,
        "/api/v3/exchangeInfo?permissions=SPOT&showPermissionSets=false&symbolStatus=TRADING",
        32 << 20,
    )
    rows = data.get("symbols") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise DataError("PM_MARKET_EXCHANGE")
    names = set()
    for r in rows:
        if type(r) is not dict or type(r.get("baseAsset")) is not str:
            raise DataError("PM_MARKET_EXCHANGE")
        a = r["baseAsset"]
        if r.get("quoteAsset") != "USDT" or a not in CANDIDATES:
            continue
        if (
            r.get("symbol") != a + "USDT"
            or r.get("status") != "TRADING"
            or r.get("isSpotTradingAllowed") is not True
            or a in names
        ):
            raise DataError("PM_MARKET_EXCHANGE")
        names.add(a)
    if len(names) < COUNT:
        raise DataError("PM_MARKET_COVERAGE")
    return sorted(names)


def _fetch(client, asset, start, end):
    rows = []
    for offset in range(start, end, 1000):
        stop = min(end, offset + 1000)
        path = (
            f"/api/v3/klines?symbol={asset}USDT&interval=1d"
            f"&startTime={EPOCH + offset * MS}&endTime={EPOCH + stop * MS - 1}&limit={stop - offset}"
        )
        part = quotes._get(client, path, 1024 * (stop - offset + 1))
        if type(part) is not list:
            raise DataError("PM_MARKET_BARS")
        rows.extend(part)
    return rows


def _validate(rows, first, n):
    parsed = quotes._bars(rows, EPOCH + first * MS, n, MS)
    return [
        dict(
            time_utc=r["time_utc"],
            close=r["close"],
            volume=raw[7],
            tradable=r["tradable"],
        )
        for r, raw in zip(parsed, rows)
    ]


def _rank(candidates):
    # Compare integer units to avoid ambient Decimal precision / float ties.
    def units(value):
        whole, _, fraction = value.partition(".")
        return int(whole + fraction.ljust(12, "0"))

    volumes = {
        a: sum(units(row[7]) for row in rows[:BLOCK]) for a, rows in candidates.items()
    }
    selected = sorted(candidates, key=lambda a: (-volumes[a], a))[:COUNT]
    return _assets(selected)


def _download(client, names, start, end):
    initial = names is None
    result = {}
    for asset in _listed(client) if initial else names:
        rows = _fetch(client, asset, start, end)
        # A contiguous but incomplete prefix of history excludes the symbol
        # at selection only. Later updates require every member and every day.
        if initial and len(rows) < end:
            if rows:
                _validate(rows, end - len(rows), len(rows))
            continue
        parsed = _validate(rows, start, end - start)
        if parsed[-1]["tradable"] != "true":
            if initial:
                continue
            raise DataError("PM_MARKET_INACTIVE")
        result[asset] = rows
    if len(result) < COUNT:
        raise DataError("PM_MARKET_COVERAGE")
    return result


def _read(folder, digest, limit):
    raw = bounded_bytes(
        folder / require_id(digest) / "data.json", limit, "PM_MARKET_SIZE"
    )
    if sha(raw) != digest:
        raise DataError("PM_MARKET_DIGEST")
    data = json.loads(raw)
    if type(data) is not dict or compact(data) != raw:
        raise DataError("PM_MARKET_OBJECT")
    return data


def _write(folder, value):
    raw = compact(value)
    key = sha(raw)
    publish(folder / key, {"data.json": raw})
    return key


def _snapshot(folder, digest):
    meta = _read(folder / "snapshots", digest, 64 << 10)
    n = _count(meta.get("day"))
    names = _assets(meta.get("assets"))
    keys = meta.get("blocks")
    if (
        meta.keys() != {"schema", "day", "assets", "blocks"}
        or meta.get("schema") != SCHEMA
        or type(keys) is not list
        or len(keys) != (n + BLOCK - 1) // BLOCK
        or names != meta["assets"]
    ):
        raise DataError("PM_MARKET_MANIFEST")
    raw = {a: [] for a in names}
    for i, key in enumerate(keys):
        block = _read(folder / "blocks", key, 4 << 20)
        if i == 0:
            if not block.keys() <= CANDIDATES:
                raise DataError("PM_MARKET_ASSETS")
            for rows in block.values():
                _validate(rows, 0, BLOCK)
            if _rank(block) != names:
                raise DataError("PM_MARKET_RANK")
        elif block.keys() != raw.keys():
            raise DataError("PM_MARKET_BLOCK")
        for a in names:
            if type(block[a]) is not list or len(block[a]) != min(BLOCK, n - i * BLOCK):
                raise DataError("PM_MARKET_BLOCK")
            raw[a].extend(block[a])
    bars = {a: _validate(rows, 0, n) for a, rows in raw.items()}
    if any(rows[-1]["tradable"] != "true" for rows in bars.values()):
        raise DataError("PM_MARKET_INACTIVE")
    return meta, bars, raw


def load(root: Path, digest: str) -> dict[str, list[dict]]:
    """Revalidate the roster and all source candles locally, with USDT volume."""
    return _snapshot(root / "allocator" / "market", digest)[1]


def _prior(folder, day):
    index = folder / "days"
    if not index.exists():
        return None
    _release_parents(index / "entry")
    available = sorted(d.name for d in index.iterdir() if d.name[:1].isdigit())
    if not available:
        return None
    _count(available[-1])
    stamp = day if day in available else available[-1]
    if stamp > day:
        raise DataError("PM_MARKET_ORDER")
    digest = bounded_bytes(index / stamp / "sha256", 64, "PM_MARKET_ID").decode("ascii")
    meta, _, raw = _snapshot(folder, digest)
    if meta["day"] != stamp:
        raise DataError("PM_MARKET_INDEX")
    return digest, meta, raw


def sync(root: Path, day: str, assets=None) -> str:
    """Return the immutable market digest as of the start of the UTC day."""
    n = _count(day)
    folder = root / "allocator" / "market"
    names = None if assets is None else _assets(assets)
    prior = _prior(folder, day)
    keys = []
    start = 0
    if prior:
        digest, meta, history = prior
        if names and names != meta["assets"]:
            raise DataError("PM_MARKET_ROSTER")
        if day == meta["day"]:
            return digest
        names = meta["assets"]
        start = _count(meta["day"])
        keys = meta["blocks"][: start // BLOCK]
    retry = folder / "retry"
    try:
        after = int(bounded_bytes(retry, 24, "PM_MARKET_RETRY"))
    except FileNotFoundError:
        after = 0
    if time.time() < after:
        raise quotes.QuoteError(
            "FLEET_RATE_LIMIT", retry_after=after - int(time.time())
        )
    try:
        with closing(http.client.HTTPSConnection(quotes.HOST, timeout=15)) as client:
            _clock(client, n)
            batch = _download(client, names, start, n)
            _clock(client, n)
    except quotes.QuoteError as exc:
        if exc.retry_after:
            _release_parents(retry, create=True)
            replace(retry, str(int(time.time()) + exc.retry_after + 1).encode())
        raise
    if prior:
        for a in names:
            history[a].extend(batch[a])
            _validate(history[a], 0, n)
    else:
        names = _rank(batch)
        history = {a: batch[a] for a in names}
        keys.append(
            _write(folder / "blocks", {a: rows[:BLOCK] for a, rows in batch.items()})
        )
    for i in range(len(keys) * BLOCK, n, BLOCK):
        keys.append(
            _write(folder / "blocks", {a: history[a][i : i + BLOCK] for a in names})
        )
    digest = _write(
        folder / "snapshots", dict(schema=SCHEMA, day=day, assets=names, blocks=keys)
    )
    load(root, digest)
    publish(folder / "days" / day, {"sha256": digest.encode()})
    return digest


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    commands = cli.add_subparsers(dest="action", required=True)
    commands.add_parser("sync")
    commands.add_parser("verify").add_argument("digest")
    args = cli.parse_args()
    root = args.root or default_root()
    digest = (
        sync(root, datetime.now(UTC).date().isoformat())
        if args.action == "sync"
        else args.digest
    )
    bars = load(root, digest)
    grid = next(iter(bars.values()))
    print(
        json.dumps(
            dict(
                digest=digest,
                assets=list(bars),
                days=len(grid),
                first=grid[0]["time_utc"],
                last=grid[-1]["time_utc"],
                blocked=sum(
                    r["tradable"] == "false" for rows in bars.values() for r in rows
                ),
            )
        )
    )


if __name__ == "__main__":
    main()
