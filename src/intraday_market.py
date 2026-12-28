"""Verified spot 5m snapshots with offline UTC aggregation. Isolated from the daily study."""

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
import http.client
import io
import json
from pathlib import Path
import re
import ssl
import time
import zipfile
import zlib

from dataset import _release_parents, bounded_bytes, publish, require_id
from vision import HOST, NUMBER, TERMS, DataError, encode, replace, sha

SYMBOLS = (
    "BTC/USDT",
    "ETH/USDT",
    "BNB/USDT",
    "XRP/USDT",
    "LTC/USDT",
    "ADA/USDT",
    "SOL/USDT",
    "DOGE/USDT",
    "LINK/USDT",
    "AVAX/USDT",
    "TRX/USDT",
    "NEAR/USDT",
)
FRAMES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}
EARLY_SYMBOLS = SYMBOLS[:6] + ("TRX/USDT",)
EARLY_MONTHS = tuple(
    f"{y}-{m:02}" for y in (2018, 2019, 2020) for m in range(7 if y == 2018 else 1, 13)
)
RECENT_MONTHS = tuple(f"2026-{m:02}" for m in range(1, 12))
MAX_PAGE = 2 * 1024 * 1024
MAX_CSV = 4 * 1024 * 1024
MAX_MONTHS = 11
STEP = 5

# Observed exceptions in the historical 5m files only. The final placeholder's
# close precedes its open. These slots can never authorize an execution.
EXCEPTIONAL_CLOSES = {
    1530663600000: (1530663745000, 1530663750000, True),
    1559941800000: (1559941993000, 1559941998000, False),
    1582112100000: (1582112132000, 1582112136000, True),
    1583313600000: (1583313706000, 1583313709000, True),
    1608559500000: (1608558440000, 1608558442000, False),
}


def months(symbol: str, start: str, end: str) -> tuple[str, ...]:
    """Allow a bounded, contiguous range in exactly one research period."""
    if (
        any(type(key) is not str for key in (symbol, start, end))
        or symbol not in SYMBOLS
    ):
        raise DataError("INTRADAY_SCOPE")
    allowed = (
        EARLY_MONTHS
        if symbol in EARLY_SYMBOLS and start in EARLY_MONTHS
        else RECENT_MONTHS
    )
    if start not in allowed or end not in allowed:
        raise DataError("INTRADAY_SCOPE")
    result = allowed[allowed.index(start) : allowed.index(end) + 1]
    if not 1 <= len(result) <= MAX_MONTHS:
        raise DataError("INTRADAY_RANGE")
    return result


def _path(symbol, month):
    months(symbol, month, month)
    pair = symbol.replace("/", "")
    return f"/data/spot/monthly/klines/{pair}/5m/{pair}-5m-{month}.zip"


def _get(client, symbol, month, proof):
    # Enforce the period and pair again at the network boundary. Never follow
    # redirects, switch origins, or retry a rate limit or an access restriction.
    path = _path(symbol, month) + (".CHECKSUM" if proof else "")
    limit = 256 if proof else MAX_PAGE
    for attempt in range(4):
        try:
            client.request("GET", path, headers={"User-Agent": "StrategyLab/1"})
            with client.getresponse() as response:
                status = response.status
                if status == 200:
                    body = response.read(limit + 1)
                    if len(body) > limit:
                        raise DataError("INTRADAY_SIZE")
                    return body
                if status not in (408, 500, 502, 503, 504):
                    raise DataError(f"HTTP_{status} {path}")
        except ssl.SSLCertVerificationError as exc:
            raise DataError("INTRADAY_CERTIFICATE") from exc
        except (OSError, http.client.HTTPException):
            pass
        client.close()
        if attempt < 3:
            time.sleep(2**attempt)
    raise DataError(f"INTRADAY_DOWNLOAD {path}")


def _proof(name, checksum):
    parts = checksum.split()
    if (
        len(parts) != 2
        or parts[1] != name.encode()
        or not re.fullmatch(b"[0-9a-f]{64}", parts[0])
    ):
        raise DataError("INTRADAY_PROOF")
    return parts[0].decode()


def _csv(name, data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() != [name[:-4] + ".csv"]:
                raise DataError("INTRADAY_MEMBER")
            info = archive.infolist()[0]
            if info.file_size > MAX_CSV or info.compress_type not in (
                zipfile.ZIP_DEFLATED,
                zipfile.ZIP_STORED,
            ):
                raise DataError("INTRADAY_ZIP")
            return archive.read(info).decode("ascii")
    except (
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
        UnicodeError,
        EOFError,
    ) as exc:
        raise DataError("INTRADAY_ZIP") from exc


def _decode(name, data, month):
    year, m = map(int, month.split("-"))
    origin = datetime(year, m, 1, tzinfo=UTC)
    # Binance spot timestamps changed unit in 2025. Infer from the approved
    # archive month, never from a potentially malformed individual row.
    unit, digits = (1_000, 13) if month in EARLY_MONTHS else (1_000_000, 16)
    first = int(origin.timestamp()) * unit
    span = STEP * 60 * unit
    rows = [None] * (calendar.monthrange(year, m)[1] * 1440 // STEP)
    previous = -1
    for line in _csv(name, data).splitlines():
        cells = line.split(",")
        if len(cells) != 12 or any(
            len(cells[k]) != digits or not cells[k].isdigit() for k in (0, 6)
        ):
            raise DataError("INTRADAY_COLUMNS")
        stamp, close = int(cells[0]), int(cells[6])
        i, offset = divmod(stamp - first, span)
        if offset or not previous < i < len(rows):
            raise DataError("INTRADAY_CALENDAR")
        previous = i
        if not re.fullmatch("[0-9]{1,16}", cells[8]) or not all(
            NUMBER.fullmatch(cells[k]) for k in (1, 2, 3, 4, 5, 7, 9, 10, 11)
        ):
            raise DataError("INTRADAY_NUMBER")
        o, h, low, c, volume = map(Decimal, cells[1:6])
        if not (0 < low <= min(o, c) and max(o, c) <= h):
            raise DataError("INTRADAY_OHLC")
        if (volume == 0) != (int(cells[8]) == 0):
            raise DataError("INTRADAY_TRADES")
        irregular = close != stamp + span - 1
        if irregular:
            if stamp not in EXCEPTIONAL_CLOSES:
                raise DataError("INTRADAY_CLOSE")
            early, late, active = EXCEPTIONAL_CLOSES[stamp]
            # The same interruption hit ADA before its first trade in this slot.
            if name == "ADAUSDT-5m-2020-03.zip" and stamp == 1583313600000:
                active = False
            if not early <= close <= late or active != (volume > 0):
                raise DataError("INTRADAY_CLOSE")
        rows[i] = (o, h, low, c, volume, irregular)
    return origin, rows


@dataclass
class _Grid:
    """Carry only past state across monthly boundaries, even for a leading outage."""

    previous: Decimal | None = None
    streak: int = 0
    missing: int = 0
    irregular: int = 0
    inactive: int = 0

    def append(self, row):
        missing = row is None
        if missing or row[4] == 0 or row[5]:
            self.streak += STEP
            self.inactive += STEP
            if (
                self.previous is None
                or self.streak > 24 * 60
                or self.inactive > 120 * 60
            ):
                raise DataError("INTRADAY_GAP")
        else:
            self.streak = 0
        if missing:
            self.missing += STEP
            row = (self.previous,) * 4 + (Decimal(0), False)
        elif row[4] == 0 and any(x != self.previous for x in row[:4]):
            raise DataError("INTRADAY_EMPTY_PRICE")
        self.previous = row[3]
        self.irregular += STEP * row[5]
        return (*row, missing)


def _bars(origin, points, minutes):
    width = minutes // STEP
    with localcontext(Context(prec=36)):
        for i in range(0, len(points), width):
            part = points[i : i + width]
            stamp = origin + timedelta(minutes=STEP * i)
            volume = sum(p[4] for p in part)
            inactive = STEP * sum(p[4] == 0 or p[5] for p in part)
            yield dict(
                time_utc=stamp.isoformat().replace("+00:00", "Z"),
                open=format(part[0][0], "f"),
                high=format(max(p[1] for p in part), "f"),
                low=format(min(p[2] for p in part), "f"),
                close=format(part[-1][3], "f"),
                volume=format(volume, "f"),
                missing_minutes=STEP * sum(p[6] for p in part),
                irregular_minutes=STEP * sum(p[5] for p in part),
                inactive_minutes=inactive,
                tradable="false" if inactive else "true",
            )


def _collect(symbol, start, end, read, frame=None):
    grid = _Grid()
    bars, files, pages = [], {}, []
    for month in months(symbol, start, end):
        path = _path(symbol, month)
        name = path.rsplit("/", 1)[1]
        raw, proof = read(month, name)
        digest = _proof(name, proof)
        if sha(raw) != digest:
            raise DataError(f"INTRADAY_CHECKSUM {name}")
        origin, rows = _decode(name, raw, month)
        points = [grid.append(row) for row in rows]
        if frame is not None:
            bars.extend(_bars(origin, points, FRAMES[frame]))
        files[name] = raw
        files[name + ".CHECKSUM"] = proof
        pages.append(
            dict(url=f"https://{HOST}{path}", sha256=digest, proof_sha256=sha(proof))
        )
    files["manifest.json"] = encode(
        dict(
            schema="intraday-vision-spot-5m-v1",
            terms=TERMS,
            symbol=symbol,
            start=start,
            end=end,
            pages=pages,
            missing_minutes=grid.missing,
            irregular_minutes=grid.irregular,
            inactive_minutes=grid.inactive,
        )
    )
    return files, bars


def _read(folder, name):
    return (
        bounded_bytes(folder / name, MAX_PAGE, "INTRADAY_SIZE"),
        bounded_bytes(folder / (name + ".CHECKSUM"), 256, "INTRADAY_PROOF_SIZE"),
    )


def sync(root: Path, symbol: str, start: str, end: str, *, refresh=False) -> str:
    """Validate all months before publishing. Refresh only archives whose SHA has changed."""
    months(symbol, start, end)
    cache = root / "intraday" / "cache" / symbol.replace("/", "")
    client = http.client.HTTPSConnection(HOST, timeout=12)
    fetched = []

    def read(month, name):
        try:
            raw, proof = _read(cache, name)
        except FileNotFoundError:
            raw = proof = None
        if refresh or proof is None:
            proof = _get(client, symbol, month, True)
            digest = _proof(name, proof)
            if raw is None or sha(raw) != digest:
                raw = _get(client, symbol, month, False)
            fetched.extend([name, name + ".CHECKSUM"])
        return raw, proof

    try:
        files, _ = _collect(symbol, start, end, read)
    finally:
        client.close()
    digest = sha(files["manifest.json"])
    publish(root / "intraday" / "markets" / digest, files)
    for name in fetched:
        _release_parents(cache / name, create=True)
        replace(cache / name, files[name])
    return digest


def load(root: Path, symbol: str, digest: str, frame: str) -> list[dict]:
    """Reconstruct one verified timeframe offline, independently of the mutable cache."""
    if type(frame) is not str or frame not in FRAMES:
        raise DataError("INTRADAY_FRAME")
    if type(symbol) is not str or symbol not in SYMBOLS:
        raise DataError("INTRADAY_SCOPE")
    folder = root / "intraday" / "markets" / require_id(digest)
    manifest = bounded_bytes(folder / "manifest.json", 32 * 1024, "INTRADAY_MANIFEST")
    if sha(manifest) != digest:
        raise DataError("INTRADAY_DIGEST")
    try:
        meta = json.loads(manifest)
    except (ValueError, RecursionError) as exc:
        raise DataError("INTRADAY_MANIFEST") from exc
    if not isinstance(meta, dict) or meta.get("symbol") != symbol:
        raise DataError("INTRADAY_MANIFEST")
    files, bars = _collect(
        symbol,
        meta.get("start"),
        meta.get("end"),
        lambda _, name: _read(folder, name),
        frame,
    )
    if files["manifest.json"] != manifest:
        raise DataError("INTRADAY_MANIFEST")
    return bars
