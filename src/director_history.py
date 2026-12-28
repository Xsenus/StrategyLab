"""Closed UTC days on three independent, fixed development calendars."""

import argparse
from calendar import isleap
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import http.client
import json
from pathlib import Path
import ssl
import time

from dataset import _release_parents, bounded_bytes, publish, require_id
from history import default_root
import intraday_market as market
from search_checkpoint import compact
from vision import DataError, HOST, NUMBER, replace, sha

BITSTAMP = "www.bitstamp.net"
YEARS = tuple(range(2012, 2021))
ASSETS = ("BTC", "ETH", "BNB", "XRP", "LTC", "ADA", "TRX")
# Do not merge separate markets, bridge the reserved years, or fetch open bars.
SEGMENTS = {
    "cycles": ("2012-01-01", "2020-12-31", ("BTC",)),
    "early": ("2018-07-01", "2020-12-31", ASSETS),
    "recent": ("2026-01-01", "2026-11-30", ASSETS),
}
PARTS = {
    "early": tuple(
        (f"{y}-{a}", f"{y}-{b}")
        for y in (2018, 2019, 2020)
        for a, b in (("01", "06"), ("07", "12"))
        if y != 2018 or a == "07"
    ),
    "recent": (("2026-01", "2026-11"),),
}
SCHEMA = "director-daily-v1"
MAX_YEAR = 128 * 1024
MAX_DAYS = 8 * 1024 * 1024


def _year(year):
    if type(year) is not int or year not in YEARS:
        raise DataError("DIRECTOR_PERIOD")
    days = 365 + isleap(year)
    first = int(datetime(year, 1, 1, tzinfo=UTC).timestamp())
    end = first + (days - 1) * 86400
    return first, days, f"/api/v2/ohlc/btcusd/?step=86400&limit={days}&end={end}"


def _download(client, year):
    _, _, path = _year(year)
    for attempt in range(3):
        try:
            client.request("GET", path, headers={"User-Agent": "StrategyLab/1"})
            with client.getresponse() as response:
                if response.status == 200:
                    data = response.read(MAX_YEAR + 1)
                    if len(data) > MAX_YEAR:
                        raise DataError("BITSTAMP_SIZE")
                    return data
                if response.status not in (408, 500, 502, 503, 504):
                    raise DataError(f"BITSTAMP_HTTP_{response.status}")
        except ssl.SSLCertVerificationError as exc:
            raise DataError("BITSTAMP_CERTIFICATE") from exc
        except (OSError, http.client.HTTPException):
            pass
        client.close()
        if attempt < 2:
            time.sleep(2**attempt)
    raise DataError("BITSTAMP_DOWNLOAD")


def _unique(entries):
    row = dict(entries)
    if len(row) != len(entries):
        raise DataError("DIRECTOR_DUPLICATE")
    return row


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise DataError("DIRECTOR_JSON") from exc


def _bitstamp(year, raw, previous):
    first, days, _ = _year(year)
    body = _json(raw)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or data.get("pair") != "BTC/USD":
        raise DataError("BITSTAMP_PAIR")
    rows = data.get("ohlc")
    if not isinstance(rows, list) or len(rows) != days:
        raise DataError("BITSTAMP_DAYS")
    bars = []
    fields = ("open", "high", "low", "close", "volume")
    for i, row in enumerate(rows):
        ts = first + i * 86400
        if not isinstance(row, dict) or row.get("timestamp") != str(ts):
            raise DataError("BITSTAMP_TIME")
        if any(
            type(row.get(k)) is not str or not NUMBER.fullmatch(row[k]) for k in fields
        ):
            raise DataError("BITSTAMP_PRICE")
        op, hi, lo, price, volume = (Decimal(row[k]) for k in fields)
        if not 0 < lo <= min(op, price) or hi < max(op, price):
            raise DataError("BITSTAMP_OHLC")
        if volume == 0 and not (op == hi == lo == price == previous):
            raise DataError("BITSTAMP_EMPTY")
        previous = price
        bars.append(
            dict(
                time_utc=datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT00:00:00Z"),
                **{k: row[k] for k in fields},
                tradable="true" if volume else "false",
            )
        )
    return bars


def _read_market(root, client, symbol, refresh):
    """Share the existing five-minute cache read-only. Bootstrap it privately on a miss."""
    cache = root / "intraday" / "cache" / symbol.replace("/", "")

    def read(month, name):
        try:
            raw, proof = market._read(cache, name)
        except FileNotFoundError:
            raw = proof = None
        if refresh or proof is None:
            proof = market._get(client, symbol, month, True)
            if raw is None or sha(raw) != market._proof(name, proof):
                raw = market._get(client, symbol, month, False)
        return raw, proof

    return read


def _sources():
    for year in YEARS:
        yield f"bitstamp-{year}", "cycles", "BTC", year, None
    for segment, periods in PARTS.items():
        for asset in ASSETS:
            for start, end in periods:
                yield f"binance-{asset}-{start}-{end}", segment, asset, start, end


def _assemble(root, fetch, hashes=None, refresh=False):
    """Convert private source bundles into daily bars, with no network on replay."""
    folder = root / "director" / "history" / "sources"
    bars = {name: {a: [] for a in assets} for name, (_, _, assets) in SEGMENTS.items()}
    sources = {}
    for key, segment, asset, start, end in _sources():
        path = None if fetch else folder / require_id(hashes[key])
        target = bars[segment][asset]
        if segment == "cycles":
            body = (
                _download(fetch[0], start)
                if fetch
                else bounded_bytes(path / "year.json", MAX_YEAR, "BITSTAMP_SIZE")
            )
            batch = _bitstamp(
                start, body, Decimal(target[-1]["close"]) if target else None
            )
            digest = sha(body)
            files = {"year.json": body}
        else:
            symbol = asset + "/USDT"
            if fetch:
                read = _read_market(root, fetch[1], symbol, refresh)
            else:

                def read(_, name, src=path):
                    return market._read(src, name)

            files, batch = market._collect(symbol, start, end, read, "1d")
            digest = sha(files["manifest.json"])
            if (
                not fetch
                and bounded_bytes(path / "manifest.json", 32 * 1024, "DIRECTOR_SOURCE")
                != files["manifest.json"]
            ):
                raise DataError("DIRECTOR_SOURCE")
        if fetch:
            publish(folder / digest, files)
        elif digest != hashes[key]:
            raise DataError("DIRECTOR_SOURCE")
        target.extend(batch)
        sources[key] = digest
    return bars, sources


def _manifest(bars, sources, payload):
    if type(sources) is not dict or sources.keys() != {key for key, *_ in _sources()}:
        raise DataError("DIRECTOR_SOURCES")
    for digest in sources.values():
        require_id(digest)
    if type(bars) is not dict or bars.keys() != SEGMENTS.keys():
        raise DataError("DIRECTOR_SEGMENTS")
    stats = {}
    for name, (start, end, assets) in SEGMENTS.items():
        rows = bars[name]
        if type(rows) is not dict or rows.keys() != set(assets):
            raise DataError("DIRECTOR_ASSETS")
        first = date.fromisoformat(start)
        size = (date.fromisoformat(end) - first).days + 1
        unavailable = {}
        for asset in assets:
            if type(rows[asset]) is not list or len(rows[asset]) != size:
                raise DataError("DIRECTOR_SIZE")
            for i, row in enumerate(rows[asset]):
                if (
                    type(row) is not dict
                    or row.get("time_utc")
                    != (first + timedelta(days=i)).isoformat() + "T00:00:00Z"
                    or row.get("tradable") not in ("true", "false")
                    or type(row.get("close")) is not str
                    or not NUMBER.fullmatch(row["close"])
                    or Decimal(row["close"]) <= 0
                ):
                    raise DataError("DIRECTOR_DAY")
            unavailable[asset] = sum(row["tradable"] == "false" for row in rows[asset])
        stats[name] = dict(
            start=start,
            end=end,
            days=size,
            blocked=unavailable,
            quote="USD" if name == "cycles" else "USDT",
        )
    return compact(
        dict(
            schema=SCHEMA,
            days=sha(payload),
            sources=sources,
            segments=stats,
            bitstamp=[f"https://{BITSTAMP}" + _year(y)[2] for y in YEARS],
        )
    )


def _snapshot(root, digest):
    path = root / "director" / "history" / "snapshots" / require_id(digest)
    manifest = bounded_bytes(path / "manifest.json", 64 * 1024, "DIRECTOR_MANIFEST")
    if sha(manifest) != digest:
        raise DataError("DIRECTOR_DIGEST")
    meta = _json(manifest)
    raw = bounded_bytes(path / "daily.json", MAX_DAYS, "DIRECTOR_SIZE")
    if type(meta) is not dict or meta.get("days") != sha(raw):
        raise DataError("DIRECTOR_PAYLOAD")
    bars = _json(raw)
    if _manifest(bars, meta.get("sources"), raw) != manifest:
        raise DataError("DIRECTOR_MANIFEST")
    return bars, meta


def load(root: Path, digest: str) -> dict[str, dict[str, list[dict]]]:
    """Read and validate the daily snapshot without opening network connections."""
    return _snapshot(root, digest)[0]


def verify(root: Path, digest: str) -> dict:
    """Reparse every input file without consulting the network or shared cache."""
    _, meta = _snapshot(root, digest)
    bars, sources = _assemble(root, None, meta["sources"])
    if sha(_manifest(bars, sources, compact(bars))) != digest:
        raise DataError("DIRECTOR_REPLAY")
    return meta["segments"]


def sync(root: Path, *, refresh=False) -> str:
    folder = root / "director" / "history"
    pointer = folder / "latest"
    if not refresh:
        try:
            digest = bounded_bytes(pointer, 64, "DIRECTOR_POINTER").decode("ascii")
        except FileNotFoundError:
            pass
        else:
            load(root, digest)
            return digest
    with (
        closing(http.client.HTTPSConnection(BITSTAMP, timeout=15)) as bitstamp,
        closing(http.client.HTTPSConnection(HOST, timeout=15)) as binance,
    ):
        bars, sources = _assemble(root, (bitstamp, binance), refresh=refresh)
    raw = compact(bars)
    if len(raw) > MAX_DAYS:
        raise DataError("DIRECTOR_SIZE")
    manifest = _manifest(bars, sources, raw)
    digest = sha(manifest)
    publish(
        folder / "snapshots" / digest, {"manifest.json": manifest, "daily.json": raw}
    )
    _release_parents(pointer, create=True)
    replace(pointer, digest.encode("ascii"))
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("sync").add_argument("--refresh", action="store_true")
    actions.add_parser("verify").add_argument("digest")
    args = parser.parse_args()
    root = args.root or default_root()
    if args.action == "sync":
        digest = sync(root, refresh=args.refresh)
        segments = _snapshot(root, digest)[1]["segments"]
    else:
        digest = args.digest
        segments = verify(root, digest)
    print(json.dumps(dict(digest=digest, segments=segments)))


if __name__ == "__main__":
    main()
