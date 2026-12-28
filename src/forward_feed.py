"""Closed hourly linear USDT contract bars for StrategyLab's forward study."""

import argparse
import calendar
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, UTC, timedelta
import http.client
import json
from pathlib import Path
import ssl
import time

import numpy as np

from dataset import bounded_bytes, publish, require_id
from intraday_market import _csv, _proof
from history import default_root
from vision import DataError, HOST, NUMBER, TERMS, encode, sha

ASSETS = tuple(
    """
BTC ETH BNB SOL XRP DOGE ADA TRX LINK LTC
BCH AVAX DOT SUI 1000PEPE 1000SHIB XLM NEAR ZEC DASH
AAVE UNI ICP HBAR FIL ETC ATOM ALGO ARB OP
INJ VET GRT IMX APT STX SEI RUNE TIA WLD
1000BONK 1000FLOKI ENS PENDLE CRV ZEN CAKE SAND MANA AXS
""".split()
)
MONTHS = tuple(
    f"{y}-{m:02}" for y in range(2024, 2027) for m in range(1, 13) if y < 2026 or m < 12
)
FIRST = date(2024, 1, 1)
CUTOFF = date(2026, 12, 1)
LIMIT = 256 * 1024
SCHEMA = "forward-um-1h-v1"
HEADER = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
)
FIELDS = ("open", "high", "low", "close", "volume")


def _today():
    return datetime.now(UTC).date()


def _path(asset, period):
    if type(asset) is not str or asset not in ASSETS or type(period) is not str:
        raise DataError("FORWARD_SCOPE")
    kind = "monthly"
    if period not in MONTHS:
        try:
            day = date.fromisoformat(period)
        except ValueError as exc:
            raise DataError("FORWARD_DATE") from exc
        if day.isoformat() != period or not FIRST <= day < _today():
            raise DataError("FORWARD_DATE")
        kind = "daily"
    pair = asset + "USDT"
    return f"/data/futures/um/{kind}/klines/{pair}/1h/{pair}-1h-{period}.zip"


def _get(client, path, limit):
    for attempt in range(4):
        try:
            client.request("GET", path, headers={"User-Agent": "StrategyLab/1"})
            with client.getresponse() as response:
                if response.status == 200:
                    raw = response.read(limit + 1)
                    if len(raw) > limit:
                        raise DataError("FORWARD_SIZE")
                    return raw
                if response.status not in (408, 500, 502, 503, 504):
                    raise DataError(f"HTTP_{response.status} {path}")
        except ssl.SSLCertVerificationError as exc:
            raise DataError("FORWARD_CERT") from exc
        except (OSError, http.client.HTTPException):
            pass
        client.close()
        if attempt < 3:
            time.sleep(2**attempt)
    raise DataError(f"FORWARD_DOWNLOAD {path}")


def _archive(root, asset, period, client):
    path = _path(asset, period)
    name = path.rsplit("/", 1)[1]
    folder = root / "forward" / "market" / "cache" / asset / period
    cached = folder.exists()
    if cached:
        proof = bounded_bytes(folder / (name + ".CHECKSUM"), 256, "FORWARD_PROOF")
        raw = bounded_bytes(folder / name, LIMIT, "FORWARD_SIZE")
    elif client is None:
        raise DataError("FORWARD_CACHE")
    else:
        proof = _get(client, path + ".CHECKSUM", 256)
        raw = _get(client, path, LIMIT)
    digest = _proof(name, proof)
    if sha(raw) != digest:
        raise DataError("FORWARD_DIGEST")
    text = _csv(name, raw)
    if not cached:
        # A valid checksum alone does not imply a complete UTC day.
        # Monthly gaps can still be repaired by _month using verified days.
        _page(text, period)
        publish(folder, {name: raw, name + ".CHECKSUM": proof})
    return text, digest


def _until(until):
    if type(until) is not str:
        raise DataError("FORWARD_UNTIL")
    try:
        end = date.fromisoformat(until)
    except ValueError as exc:
        raise DataError("FORWARD_UNTIL") from exc
    if until != end.isoformat() or not CUTOFF <= end <= _today():
        raise DataError("FORWARD_UNTIL")
    return end


def _hour(day):
    return (day - date(1970, 1, 1)).days * 24


def _page(text, period):
    daily = len(period) == 10
    first = date.fromisoformat(period if daily else period + "-01")
    origin = _hour(first)
    n = 24 if daily else calendar.monthrange(first.year, first.month)[1] * 24
    rows = [None] * n
    lines = text.splitlines()
    if not lines or lines[0] != HEADER:
        raise DataError("FORWARD_HEADER")
    prev = -1
    for line in lines[1:]:
        f = line.split(",")
        if len(f) != 12 or len(f[0]) != 13 or not f[0].isdigit():
            raise DataError("FORWARD_ROW")
        stamp = int(f[0])
        hour, ms = divmod(stamp, 3600000)
        i = hour - origin
        if ms or not prev < i < n or f[6] != str(stamp + 3599999):
            raise DataError("FORWARD_TIME")
        if (
            not 0 < len(f[8]) <= 16
            or not f[8].isdigit()
            or not all(NUMBER.fullmatch(f[j]) for j in (1, 2, 3, 4, 5, 7, 9, 10, 11))
        ):
            raise DataError("FORWARD_NUMBER")
        op, high, low, close, volume = map(float, f[1:6])
        if not 0 < low <= min(op, close) <= max(op, close) <= high:
            raise DataError("FORWARD_OHLC")
        if (volume == 0) != (int(f[8]) == 0):
            raise DataError("FORWARD_VOLUME")
        rows[i] = (op, high, low, close, volume)
        prev = i
    if daily and None in rows:
        raise DataError("FORWARD_GAP")
    return rows


def _month(period, read):
    rows = read(period)
    for i in range(0, len(rows), 24):
        hours = rows[i : i + 24]
        if None in hours:
            fixed = read(f"{period}-{i // 24 + 1:02}")
            if any(a is not None and a != b for a, b in zip(hours, fixed, strict=True)):
                raise DataError("FORWARD_CONFLICT")
            rows[i : i + 24] = fixed
    return rows


def _collect(root, asset, until, client):
    end = _until(until)
    sources = []

    def read(period):
        raw, key = _archive(root, asset, period, client)
        sources.append(dict(period=period, sha256=key))
        return _page(raw, period)

    bars = []
    for month in MONTHS:
        bars.extend(_month(month, read))
    for i in range((end - CUTOFF).days):
        bars.extend(read((CUTOFF + timedelta(days=i)).isoformat()))
    expected = _hour(end) - _hour(FIRST)
    if len(bars) != expected:
        raise DataError("FORWARD_LENGTH")
    data = np.asarray(bars, dtype="<f8")
    manifest = encode(
        dict(
            schema=SCHEMA,
            asset=asset,
            first=FIRST.isoformat(),
            until=until,
            bars=expected,
            interval="1h",
            venue="Binance USD-M",
            host=HOST,
            terms=TERMS,
            sources=sources,
            inactive=int(np.count_nonzero(data[:, 4] == 0)),
            values=sha(data.tobytes()),
        )
    )
    rows = {key: data[:, i].copy() for i, key in enumerate(FIELDS)}
    rows["time"] = np.arange(_hour(FIRST), _hour(end), dtype=np.int64) * 3600
    return manifest, rows


def sync(root: Path, asset: str, until: str) -> str:
    """Fetch absent archives only. No live endpoints or fill-forward values."""
    _path(asset, MONTHS[0])
    _until(until)
    with closing(http.client.HTTPSConnection(HOST, timeout=20)) as client:
        manifest, _ = _collect(root, asset, until, client)
    digest = sha(manifest)
    publish(
        root / "forward" / "market" / "snapshots" / digest, {"manifest.json": manifest}
    )
    return digest


def load(root: Path, asset: str, digest: str) -> dict[str, np.ndarray]:
    """Read immutable cached archives offline and replay their exact manifest."""
    _path(asset, MONTHS[0])
    folder = root / "forward" / "market" / "snapshots" / require_id(digest)
    raw = bounded_bytes(folder / "manifest.json", 2**20, "FORWARD_SIZE")
    if sha(raw) != digest:
        raise DataError("FORWARD_MANIFEST")
    try:
        meta = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise DataError("FORWARD_MANIFEST") from exc
    if (
        not isinstance(meta, dict)
        or meta.get("asset") != asset
        or meta.get("schema") != SCHEMA
    ):
        raise DataError("FORWARD_MANIFEST")
    manifest, rows = _collect(root, asset, meta.get("until"), None)
    if manifest != raw:
        raise DataError("FORWARD_MANIFEST")
    return rows


def sync_all(root: Path, until: str, workers: int = 8) -> dict[str, str]:
    if type(workers) is not int or not 1 <= workers <= 8:
        raise DataError("FORWARD_WORKERS")
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="feed") as pool:
        return dict(
            zip(ASSETS, pool.map(lambda a: sync(root, a, until), ASSETS), strict=True)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--until", default=CUTOFF.isoformat())
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=8)
    parser.add_argument("--asset", choices=ASSETS)
    parser.add_argument("--verify", metavar="SHA256")
    args = parser.parse_args()
    root = args.root or default_root()
    if args.verify is not None:
        if args.asset is None:
            parser.error("--verify requires --asset")
        rows = load(root, args.asset, args.verify)
        print(
            json.dumps(
                {"asset": args.asset, "digest": args.verify, "bars": len(rows["time"])}
            )
        )
    else:
        pins = (
            {args.asset: sync(root, args.asset, args.until)}
            if args.asset
            else sync_all(root, args.until, args.workers)
        )
        print(json.dumps(pins, sort_keys=True))


if __name__ == "__main__":
    main()
