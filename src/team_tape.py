"""Pinned BTC/ETH linear perpetual 5m closes, mark OHLC and funding events."""

import argparse
import calendar
from contextlib import closing
from datetime import UTC, datetime, timedelta
import http.client
import json
from pathlib import Path
import re
import ssl
import time

from dataset import bounded_bytes, publish, require_id
from history import default_root
from intraday_market import _csv, _proof, MAX_PAGE
from vision import HOST, NUMBER, TERMS, DataError, encode, sha

ASSETS = ("BTC", "ETH")
MONTHS = tuple(f"2026-{m:02}" for m in range(1, 12))
KINDS = ("klines", "markPriceKlines", "fundingRate")
SPAN = 300000
FUNDING = 8 * 60 * 60 * 1000
SCHEMA = "team-perpetual-5m-v1"
BARS_HEADER = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
)
FUNDING_HEADER = "calc_time,funding_interval_hours,last_funding_rate"
REPAIR_DAY = "2026-06-29"
RATE = re.compile(
    r"-?(?:0(?:\.[0-9]{1,12})?|[0-9](?:\.[0-9]{1,11})?E-(?:[1-9]|1[0-2]))"
)


def _path(asset, month, kind):
    if (
        any(type(v) is not str for v in (asset, month, kind))
        or asset not in ASSETS
        or kind not in KINDS
    ):
        raise DataError("TAPE_SCOPE")
    pair = asset + "USDT"
    if month == REPAIR_DAY and kind == "markPriceKlines":
        return f"/data/futures/um/daily/{kind}/{pair}/5m/{pair}-5m-{month}.zip"
    if month not in MONTHS:
        raise DataError("TAPE_SCOPE")
    root = f"/data/futures/um/monthly/{kind}/{pair}"
    if kind == "fundingRate":
        return f"{root}/{pair}-fundingRate-{month}.zip"
    return f"{root}/5m/{pair}-5m-{month}.zip"


def _get(client, asset, month, kind, proof):
    path = _path(asset, month, kind) + (".CHECKSUM" if proof else "")
    limit = 256 if proof else MAX_PAGE
    for attempt in range(4):
        try:
            client.request("GET", path, headers={"User-Agent": "StrategyLab/1"})
            with client.getresponse() as response:
                if response.status == 200:
                    raw = response.read(limit + 1)
                    if len(raw) > limit:
                        raise DataError("TAPE_SIZE")
                    return raw
                if response.status not in (408, 500, 502, 503, 504):
                    raise DataError(f"HTTP_{response.status} {path}")
        except ssl.SSLCertVerificationError as exc:
            raise DataError("TAPE_CERTIFICATE") from exc
        except (OSError, http.client.HTTPException):
            pass
        client.close()
        if attempt < 3:
            time.sleep(2**attempt)
    raise DataError(f"TAPE_DOWNLOAD {path}")


def _fetch(root, client, asset, month, kind):
    name = _path(asset, month, kind).rsplit("/", 1)[1]
    # Trade and mark archives use identical filenames but different ZIP content.
    cache = root / "team" / "market" / "cache" / asset / kind / month
    if not cache.exists():
        proof = _get(client, asset, month, kind, True)
        digest = _proof(name, proof)
        raw = _get(client, asset, month, kind, False)
        if sha(raw) != digest:
            raise DataError("TAPE_CHECKSUM")
        publish(cache, {name: raw, name + ".CHECKSUM": proof})
    return (
        bounded_bytes(cache / name, MAX_PAGE, "TAPE_SIZE"),
        bounded_bytes(cache / (name + ".CHECKSUM"), 256, "TAPE_SIZE"),
    )


def _parse_bar(line, stamp, mark=False):
    fields = line.split(",")
    if (
        len(fields) != 12
        or fields[0] != str(stamp)
        or fields[6] != str(stamp + SPAN - 1)
    ):
        raise DataError("TAPE_CALENDAR")
    if not re.fullmatch("[0-9]{1,16}", fields[8]) or not all(
        NUMBER.fullmatch(fields[i]) for i in (1, 2, 3, 4, 5, 7, 9, 10, 11)
    ):
        raise DataError("TAPE_NUMBER")
    opened, high, low, close, volume = map(float, fields[1:6])
    if not 0 < low <= min(opened, close) <= max(opened, close) <= high:
        raise DataError("TAPE_OHLC")
    if not mark and ((volume == 0) != (int(fields[8]) == 0)):
        raise DataError("TAPE_VOLUME")
    return close, low, high, volume > 0


def _funding(rows, start, count):
    # For BTCUSDT and ETHUSDT in this period, the exchange settled every 8h.
    # Its calc_time is a few milliseconds after HH:00:00, in the opening slot.
    if len(rows) * FUNDING != count * SPAN:
        raise DataError("TAPE_FUNDING_COUNT")
    rates = {}
    for i, line in enumerate(rows):
        fields = line.split(",")
        if (
            len(fields) != 3
            or not re.fullmatch("[0-9]{13}", fields[0])
            or fields[1] != "8"
            or not RATE.fullmatch(fields[2])
        ):
            raise DataError("TAPE_FUNDING")
        offset = int(fields[0]) - start
        if not 0 <= offset - i * FUNDING < SPAN:
            raise DataError("TAPE_FUNDING_DATE")
        rates[offset // SPAN] = float(fields[2])
    return rates


def _merge(month, trade, mark, raw_funding, repair):
    year, num = map(int, month.split("-"))
    origin = datetime(year, num, 1, tzinfo=UTC)
    start = int(origin.timestamp()) * 1000
    count = calendar.monthrange(year, num)[1] * 288
    if len(trade) != count:
        raise DataError("TAPE_TRADES_COUNT")
    if month == "2026-06" and len(mark) == count - 288:
        # Only the known complete outage is eligible. All surrounding slots,
        # the daily archive and every intermediate timestamp are checked below.
        extra = repair()
        if len(extra) != 288:
            raise DataError("TAPE_REPAIR")
        mark = mark[: 28 * 288] + extra + mark[28 * 288 :]
    if len(mark) != count:
        raise DataError("TAPE_MARK_COUNT")
    rates = _funding(raw_funding, start, count)
    for i, (trade_line, mark_line) in enumerate(zip(trade, mark, strict=True)):
        stamp = start + i * SPAN
        price, _, _, live = _parse_bar(trade_line, stamp)
        value, low, high, _ = _parse_bar(mark_line, stamp, mark=True)
        yield dict(
            time_utc=(origin + timedelta(minutes=i * 5))
            .isoformat()
            .replace("+00:00", "Z"),
            close=price,
            mark=value,
            low=low,
            high=high,
            funding=rates.get(i, 0.0),
            tradable=live,
        )


def _collect(asset, read):
    files, sources, bars = {}, [], []

    def page(period, kind):
        path = _path(asset, period, kind)
        name = path.rsplit("/", 1)[1]
        local = kind + "." + name
        raw, proof = read(period, kind, local)
        digest = _proof(name, proof)
        if sha(raw) != digest:
            raise DataError("TAPE_CHECKSUM")
        rows = _csv(name, raw).splitlines()
        header = FUNDING_HEADER if kind == "fundingRate" else BARS_HEADER
        if not rows or rows[0] != header:
            raise DataError("TAPE_HEADER")
        files[local] = raw
        files[local + ".CHECKSUM"] = proof
        sources.append(
            dict(url=f"https://{HOST}{path}", sha256=digest, proof_sha256=sha(proof))
        )
        return rows[1:]

    for month in MONTHS:
        bars.extend(
            _merge(
                month,
                *(page(month, kind) for kind in KINDS),
                repair=lambda: page(REPAIR_DAY, "markPriceKlines"),
            )
        )
    files["manifest.json"] = encode(
        dict(
            schema=SCHEMA,
            asset=asset,
            terms=TERMS,
            first=MONTHS[0],
            last=MONTHS[-1],
            bars=len(bars),
            inactive=sum(not r["tradable"] for r in bars),
            sources=sources,
        )
    )
    return files, bars


def sync(root: Path, asset: str) -> str:
    """Fill the immutable archive cache once, then publish a replayable snapshot."""
    _path(asset, MONTHS[0], KINDS[0])
    with closing(http.client.HTTPSConnection(HOST, timeout=15)) as client:
        files, _ = _collect(
            asset, lambda period, kind, name: _fetch(root, client, asset, period, kind)
        )
    digest = sha(files["manifest.json"])
    publish(root / "team" / "market" / "snapshots" / digest, files)
    return digest


def load(root: Path, asset: str, digest: str) -> list[dict]:
    """Verify source bytes and reconstruct both markets and all payments offline."""
    _path(asset, MONTHS[0], KINDS[0])
    folder = root / "team" / "market" / "snapshots" / require_id(digest)
    manifest = bounded_bytes(folder / "manifest.json", 32768, "TAPE_SIZE")
    if sha(manifest) != digest:
        raise DataError("TAPE_DIGEST")
    try:
        info = json.loads(manifest)
    except (ValueError, RecursionError) as exc:
        raise DataError("TAPE_MANIFEST") from exc
    if not isinstance(info, dict) or info.get("asset") != asset:
        raise DataError("TAPE_MANIFEST")

    def read(period, kind, name):
        return (
            bounded_bytes(folder / name, MAX_PAGE, "TAPE_SIZE"),
            bounded_bytes(folder / (name + ".CHECKSUM"), 256, "TAPE_SIZE"),
        )

    files, bars = _collect(asset, read)
    if files["manifest.json"] != manifest:
        raise DataError("TAPE_MANIFEST")
    return bars


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    parser.add_argument("asset", choices=ASSETS)
    parser.add_argument("--verify", metavar="SHA256")
    args = parser.parse_args()
    root = args.root or default_root()
    digest = args.verify or sync(root, args.asset)
    rows = load(root, args.asset, digest)
    print(
        json.dumps(
            dict(
                digest=digest,
                asset=args.asset,
                bars=len(rows),
                inactive=sum(not r["tradable"] for r in rows),
                first=rows[0]["time_utc"],
                last=rows[-1]["time_utc"],
            )
        )
    )


if __name__ == "__main__":
    main()
