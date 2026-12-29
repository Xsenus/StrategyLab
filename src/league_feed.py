"""Hourly USD-M contracts and signed funding from verified monthly archives."""

import argparse
import calendar
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, UTC
import http.client
import json
from pathlib import Path
import re

import numpy as np

from dataset import bounded_bytes, publish, require_id
import forward_feed as price
from history import default_root
from intraday_market import _csv, _proof
from vision import DataError, HOST, TERMS, encode, sha

ASSETS = price.ASSETS
STARTS = {
    "SUI": "2023-05",
    "1000PEPE": "2023-05",
    "ICP": "2022-09",
    "APT": "2022-10",
    "ARB": "2023-03",
    "IMX": "2022-02",
    "INJ": "2022-08",
    "OP": "2022-06",
    "TIA": "2023-10",
    "1000BONK": "2023-11",
    "1000FLOKI": "2023-05",
    "PENDLE": "2023-07",
    "SEI": "2023-08",
    "STX": "2023-02",
    "WLD": "2023-07",
    "CAKE": "2023-11",
}
FIRST = date(2021, 12, 1)
CUT = date(2026, 12, 1)
SCHEMA = "league-hourly-v2"
HEADER = "calc_time,funding_interval_hours,last_funding_rate"
NUM = re.compile(r"-?[0-9]{1,2}(?:\.[0-9]{1,16})?(?:[eE]-[0-9]{1,2})?")
HOUR = 3600000


def _months(until):
    try:
        end = date.fromisoformat(until)
    except (ValueError, TypeError) as exc:
        raise DataError("LEAGUE_END") from exc
    if (
        end.isoformat() != until
        or end.day != 1
        or not CUT <= end <= datetime.now(UTC).date()
    ):
        raise DataError("LEAGUE_END")
    return [
        f"{m // 12:04}-{m % 12 + 1:02}"
        for m in range(FIRST.year * 12 + FIRST.month - 1, end.year * 12 + end.month - 1)
    ]


def _rates(text, period):
    lines = text.splitlines()
    if len(lines) < 2 or lines[0] != HEADER:
        raise DataError("LEAGUE_RATE_HEADER")
    first = date.fromisoformat(period + "-01")
    origin = price._hour(first)
    count = 24 * calendar.monthrange(first.year, first.month)[1]
    events = []
    for line in lines[1:]:
        f = line.split(",")
        if (
            len(f) != 3
            or not re.fullmatch("[0-9]{13}", f[0])
            or f[1] not in ("1", "2", "4", "8")
            or not NUM.fullmatch(f[2])
        ):
            raise DataError("LEAGUE_RATE")
        i, ms = divmod(int(f[0]), HOUR)
        interval, rate = int(f[1]), float(f[2])
        if not (
            origin <= i < origin + count
            and ms < 300000
            and abs(rate) < 1
            and (not events or events[-1][0] < i)
        ):
            raise DataError("LEAGUE_RATE_TIME")
        events.append((i, interval, rate, int(f[0])))
    return events


def _url(asset, period, kind):
    if (
        asset not in ASSETS
        or kind not in ("klines", "fundingRate")
        or not re.fullmatch("[0-9]{4}-(0[1-9]|1[012])(-[0-9]{2})?", period)
    ):
        raise DataError("LEAGUE_PATH")
    pair = asset + "USDT"
    suffix = "1h" if kind == "klines" else kind
    size = "daily" if len(period) == 10 else "monthly"
    return (
        f"/data/futures/um/{size}/{kind}/{pair}/"
        + ("1h/" if kind == "klines" else "")
        + f"{pair}-{suffix}-{period}.zip"
    )


def _archive(root, asset, period, kind, client):
    path = _url(asset, period, kind)
    name = path.rsplit("/", 1)[1]
    folder = root / "league" / "market" / "cache" / asset / period / kind
    old = root / "forward" / "market" / "cache" / asset / period
    if kind == "klines" and not folder.exists() and (old / name).is_file():
        folder = old
    cached = folder.exists()
    if cached:
        proof = bounded_bytes(folder / (name + ".CHECKSUM"), 256, "LEAGUE_PROOF")
        raw = bounded_bytes(folder / name, price.LIMIT, "LEAGUE_ZIP")
    elif client is None:
        raise DataError("LEAGUE_CACHE")
    else:
        proof = price._get(client, path + ".CHECKSUM", 256)
        raw = price._get(client, path, price.LIMIT)
    key = _proof(name, proof)
    if key != sha(raw):
        raise DataError("LEAGUE_HASH")
    text = _csv(name, raw)
    if kind == "klines":
        if text and text[0].isdigit():
            text = price.HEADER + "\n" + text
        data = price._page(text, period)
        if not any(data):
            raise DataError("LEAGUE_NO_BARS")
    else:
        data = _rates(text, period)
    if not cached:
        publish(folder, {name: raw, name + ".CHECKSUM": proof})
    return data, key


def _calendar(events, first, end):
    """Check both sides of interval changes, including month boundaries."""
    if not events or events[0][0] > first or events[-1][0] + events[-1][1] < end:
        raise DataError("LEAGUE_RATE_COVERAGE")
    gaps = np.zeros(end - first, dtype=bool)
    for left, right in zip(events, events[1:]):
        step = right[0] - left[0]
        if step in (left[1], right[1]):
            continue
        if left[1] != right[1] or step <= 0 or step % left[1]:
            raise DataError(f"LEAGUE_RATE_GAP {left[0]} {right[0]}")
        # A gap is not an observed zero. Expose every expected missing slot.
        for hour in range(left[0] + left[1], right[0], left[1]):
            if first <= hour < end:
                gaps[hour - first] = True
    rates = np.zeros(end - first, dtype="<f8")
    flags = np.zeros(end - first, dtype=bool)
    for hour, _, value, _ in events:
        if first <= hour < end:
            rates[hour - first] = value
            flags[hour - first] = True
    return rates, flags, gaps


def _collect(root, asset, until, client):
    periods = _months(until)
    start = STARTS.get(asset, "2021-12")
    records = []
    events = []
    bars = []
    for m in periods:
        if m < start:
            continue
        candles, kpin = _archive(root, asset, m, "klines", client)
        payments, fpin = _archive(root, asset, m, "fundingRate", client)
        repairs = {}
        offset = (
            0
            if m != start or start == "2021-12"
            else next(i for i, row in enumerate(candles) if row is not None)
        )
        for i in range(offset // 24 * 24, len(candles), 24):
            left = max(i, offset)
            if None not in candles[left : i + 24]:
                continue
            day = f"{m}-{i // 24 + 1:02}"
            fixed, repairs[day] = _archive(root, asset, day, "klines", client)
            if any(
                a is not None and a != b
                for a, b in zip(candles[i : i + 24], fixed, strict=True)
            ):
                raise DataError("LEAGUE_CONFLICT")
            candles[left : i + 24] = fixed[left - i :]
        records.append(dict(month=m, klines=kpin, funding=fpin, repairs=repairs))
        bars.extend(candles)
        events.extend(payments)
    origin = price._hour(date.fromisoformat(start + "-01"))
    end = price._hour(date.fromisoformat(until))
    if not events or not any(bars) or len(bars) != end - origin:
        raise DataError("LEAGUE_LENGTH")
    listing = origin + next(i for i, x in enumerate(bars) if x is not None)
    # Use whole UTC days after both series begin. Retain the source onset
    # separately, since it need not be the original exchange listing date.
    first = ((max(listing, events[0][0]) + 23) // 24) * 24
    if first >= end or None in bars[first - origin :]:
        raise DataError("LEAGUE_PRICE_GAP")
    if start == "2021-12" and first > origin:
        raise DataError("LEAGUE_FIRST")
    rates, flags, gaps = _calendar(events, first, end)
    a = np.asarray(bars[first - origin :], dtype="<f8")
    rows = {k: a[:, i].copy() for i, k in enumerate(price.FIELDS)}
    rows.update(
        time=np.arange(first, end, dtype=np.int64) * 3600,
        funding=rates,
        funding_event=flags,
        funding_gap=gaps,
    )
    manifest = encode(
        dict(
            schema=SCHEMA,
            asset=asset,
            sourceStart=listing * 3600,
            firstFundingMs=events[0][3],
            first=first * 3600,
            until=until,
            bars=end - first,
            payments=int(flags.sum()),
            gaps=int(gaps.sum()),
            inactive=int(np.count_nonzero(a[:, 4] == 0)),
            venue="Binance USD-M",
            interval="1h",
            host=HOST,
            terms=TERMS,
            sources=records,
            values=sha(
                a.tobytes() + rates.tobytes() + flags.tobytes() + gaps.tobytes()
            ),
        )
    )
    return manifest, rows


def sync(root: Path, asset: str, until: str) -> str:
    if not isinstance(asset, str) or asset not in ASSETS:
        raise DataError("LEAGUE_ASSET")
    with closing(http.client.HTTPSConnection(HOST, timeout=20)) as client:
        data, _ = _collect(root, asset, until, client)
    digest = sha(data)
    publish(root / "league" / "market" / "snapshots" / digest, {"manifest.json": data})
    return digest


def sync_all(root: Path, until: str, workers: int = 8) -> dict[str, str]:
    if type(workers) is not int or not 1 <= workers <= 12:
        raise DataError("LEAGUE_WORKERS")
    _months(until)
    with ThreadPoolExecutor(workers, thread_name_prefix="league") as pool:
        return dict(
            zip(ASSETS, pool.map(lambda a: sync(root, a, until), ASSETS), strict=True)
        )


def load(root: Path, asset: str, digest: str) -> dict[str, np.ndarray]:
    if not isinstance(asset, str) or asset not in ASSETS:
        raise DataError("LEAGUE_ASSET")
    path = (
        root / "league" / "market" / "snapshots" / require_id(digest) / "manifest.json"
    )
    raw = bounded_bytes(path, 2**20, "LEAGUE_MANIFEST")
    if sha(raw) != digest:
        raise DataError("LEAGUE_HASH")
    meta = json.loads(raw)
    if (
        not isinstance(meta, dict)
        or meta.get("schema") != SCHEMA
        or meta.get("asset") != asset
    ):
        raise DataError("LEAGUE_HEADER")
    actual, rows = _collect(root, asset, meta.get("until"), None)
    if actual != raw:
        raise DataError("LEAGUE_REPLAY")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--until", default=CUT.isoformat())
    parser.add_argument("--asset", choices=ASSETS)
    parser.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    parser.add_argument("--verify", metavar="SHA256")
    args = parser.parse_args()
    root = args.root or default_root()
    if args.verify is not None:
        if not args.asset:
            parser.error("--verify requires --asset")
        t = load(root, args.asset, args.verify)
        print(
            json.dumps(
                dict(
                    asset=args.asset,
                    bars=len(t["time"]),
                    payments=int(t["funding_event"].sum()),
                )
            )
        )
    else:
        keys = (
            {args.asset: sync(root, args.asset, args.until)}
            if args.asset
            else sync_all(root, args.until, args.workers)
        )
        print(json.dumps(keys, sort_keys=True))


if __name__ == "__main__":
    main()
