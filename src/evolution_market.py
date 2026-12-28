"""Bounded Binance spot snapshots for the separate 2019–2020 evolution study."""

import calendar
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
import http.client
import io
import re
import ssl
import time
import zipfile
import zlib

from dataset import _release_parents, bounded_bytes, publish, require_id
from vision import HOST, NUMBER, TERMS, DataError, encode, replace, sha

SYMBOLS = ("BTC/USDT", "ETH/USDT", "BNB/USDT", "XRP/USDT", "LTC/USDT", "ADA/USDT")
FRAMES = {"1h": 1, "4h": 4, "1d": 24}
MONTHS = tuple(f"{y}-{m:02}" for y in (2019, 2020) for m in range(1, 13))
START = datetime(2019, 1, 1, tzinfo=UTC)
HOUR_MS = 3_600_000
MAX_PAGE = 256 * 1024
MAX_GAP = 24
MAX_INACTIVE = 120
# Four observed off-hour closes. In December the zero-volume placeholder
# even ends before its opening time. Never use such a bar as a fill.
# Bounds include the timestamp variation across the six instruments.
EXCEPTIONAL_CLOSES = {
    1559941200000: (1559941993000, 1559941998000, False),
    1582110000000: (1582112132000, 1582112136000, True),
    1583312400000: (1583313706000, 1583313709000, True),
    1608559200000: (1608558440000, 1608558442000, False),
}


def _path(symbol, month):
    if type(symbol) is not str or symbol not in SYMBOLS or month not in MONTHS:
        raise DataError("EVOLUTION_MARKET_SCOPE")
    pair = symbol.replace("/", "")
    return f"/data/spot/monthly/klines/{pair}/1h/{pair}-1h-{month}.zip"


def _get(client, symbol, month, proof):
    # Construct the only allowed target at the transport boundary. Never follow
    # redirects or retry an explicit access restriction.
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
                        raise DataError("EVOLUTION_MARKET_SIZE")
                    return body
                if status not in (408, 500, 502, 503, 504):
                    raise DataError(f"HTTP_{status} {path}")
        except ssl.SSLCertVerificationError as exc:
            raise DataError("EVOLUTION_CERTIFICATE") from exc
        except (OSError, http.client.HTTPException):
            pass
        client.close()
        if attempt < 3:
            time.sleep(2**attempt)
    raise DataError(f"EVOLUTION_DOWNLOAD {path}")


def _proof(name, checksum):
    parts = checksum.split()
    if (
        len(parts) != 2
        or parts[1] != name.encode()
        or not re.fullmatch(b"[0-9a-f]{64}", parts[0])
    ):
        raise DataError("EVOLUTION_PROOF")
    return parts[0].decode()


def _csv(name, data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() != [name[:-4] + ".csv"]:
                raise DataError("EVOLUTION_MEMBER")
            info = archive.infolist()[0]
            if info.file_size > MAX_PAGE or info.compress_type not in (
                zipfile.ZIP_DEFLATED,
                zipfile.ZIP_STORED,
            ):
                raise DataError("EVOLUTION_ZIP")
            return archive.read(info).decode("ascii")
    except (
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
        UnicodeError,
        EOFError,
    ) as exc:
        raise DataError("EVOLUTION_ZIP") from exc


def _decode(name, data, month):
    year, m = map(int, month.split("-"))
    first = int(datetime(year, m, 1, tzinfo=UTC).timestamp()) * 1000
    hours = calendar.monthrange(year, m)[1] * 24
    rows = [None] * hours
    previous = -1
    for line in _csv(name, data).splitlines():
        cells = line.split(",")
        if len(cells) != 12 or not re.fullmatch("[0-9]{13}", cells[0]):
            raise DataError("EVOLUTION_COLUMNS")
        stamp = int(cells[0])
        i, offset = divmod(stamp - first, HOUR_MS)
        if (
            offset
            or not previous < i < hours
            or not re.fullmatch("[0-9]{13}", cells[6])
        ):
            raise DataError("EVOLUTION_CALENDAR")
        previous = i
        if not re.fullmatch("[0-9]{1,16}", cells[8]) or not all(
            NUMBER.fullmatch(cells[k]) for k in (1, 2, 3, 4, 5, 7, 9, 10, 11)
        ):
            raise DataError("EVOLUTION_NUMBER")
        o, h, low, c, volume = map(Decimal, cells[1:6])
        if not (0 < low <= min(o, c) and max(o, c) <= h):
            raise DataError("EVOLUTION_OHLC")
        if (volume == 0) != (int(cells[8]) == 0):
            raise DataError("EVOLUTION_TRADES")
        irregular = int(cells[6]) != stamp + HOUR_MS - 1
        if irregular:
            if stamp not in EXCEPTIONAL_CLOSES:
                raise DataError("EVOLUTION_CLOSE")
            early, late, active = EXCEPTIONAL_CLOSES[stamp]
            if not early <= int(cells[6]) <= late or active != (volume > 0):
                raise DataError("EVOLUTION_CLOSE")
        rows[i] = (o, h, low, c, volume, irregular)
    return rows


def _grid(rows):
    # Carry forward the last known close. Never fill backwards from a later bar.
    inactive = streak = 0
    points = []
    for row in rows:
        if row is None or row[4] == 0 or row[5]:
            streak += 1
            inactive += 1
            if not points or streak > MAX_GAP or inactive > MAX_INACTIVE:
                raise DataError("EVOLUTION_GAP")
        else:
            streak = 0
        if row is None:
            c = points[-1][3]
            points.append((c, c, c, c, Decimal(0), False, 1))
        else:
            if row[4] == 0 and any(x != points[-1][3] for x in row[:4]):
                raise DataError("EVOLUTION_EMPTY_PRICE")
            points.append((*row, 0))
    return points


def _bars(points, width):
    result = []
    with localcontext(Context(prec=36)):
        for i in range(0, len(points), width):
            part = points[i : i + width]
            stamp = START + timedelta(hours=i)
            volume = sum(p[4] for p in part)
            inactive = sum(p[4] == 0 or p[5] for p in part)
            result.append(
                dict(
                    time_utc=stamp.isoformat().replace("+00:00", "Z"),
                    open=format(part[0][0], "f"),
                    high=format(max(p[1] for p in part), "f"),
                    low=format(min(p[2] for p in part), "f"),
                    close=format(part[-1][3], "f"),
                    volume=format(volume, "f"),
                    missing_hours=sum(p[6] for p in part),
                    irregular_hours=sum(p[5] for p in part),
                    inactive_hours=inactive,
                    tradable="false" if inactive else "true",
                )
            )
    return result


def _collect(symbol, read):
    rows, files, pages = [], {}, []
    for month in MONTHS:
        path = _path(symbol, month)
        name = path.rsplit("/", 1)[1]
        raw, proof = read(month, name)
        digest = _proof(name, proof)
        if sha(raw) != digest:
            raise DataError(f"EVOLUTION_CHECKSUM {name}")
        rows.extend(_decode(name, raw, month))
        files[name] = raw
        files[name + ".CHECKSUM"] = proof
        pages.append(
            dict(url=f"https://{HOST}{path}", sha256=digest, proof_sha256=sha(proof))
        )
    points = _grid(rows)
    files["manifest.json"] = encode(
        dict(
            schema="evolution-vision-spot-1h-2019-2020-v1",
            terms=TERMS,
            symbol=symbol,
            pages=pages,
            missing_hours=sum(p[6] for p in points),
            irregular_hours=sum(p[5] for p in points),
            inactive_hours=sum(p[4] == 0 or p[5] for p in points),
        )
    )
    return files, points


def _read(folder, name):
    return (
        bounded_bytes(folder / name, MAX_PAGE, "EVOLUTION_MARKET_SIZE"),
        bounded_bytes(folder / (name + ".CHECKSUM"), 256, "EVOLUTION_PROOF_SIZE"),
    )


def sync(root, symbol, *, refresh=False):
    """Verify cached pairs and fetch missing archives. Return the immutable ID."""
    _path(symbol, MONTHS[0])
    cache = root / "evolution" / "cache" / symbol.replace("/", "")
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
        files, _ = _collect(symbol, read)
    finally:
        client.close()
    digest = sha(files["manifest.json"])
    publish(root / "evolution" / "markets" / digest, files)
    for name in fetched:
        _release_parents(cache / name, create=True)
        replace(cache / name, files[name])
    return digest


def load(root, symbol, digest, frame):
    """Reconstruct and verify the snapshot entirely offline, ignoring the cache."""
    if type(frame) is not str or frame not in FRAMES:
        raise DataError("EVOLUTION_FRAME")
    _path(symbol, MONTHS[0])
    folder = root / "evolution" / "markets" / require_id(digest)
    manifest = bounded_bytes(folder / "manifest.json", 32 * 1024, "EVOLUTION_MANIFEST")
    if sha(manifest) != digest:
        raise DataError("EVOLUTION_DIGEST")
    files, points = _collect(symbol, lambda _, name: _read(folder, name))
    if files["manifest.json"] != manifest:
        raise DataError("EVOLUTION_MANIFEST")
    return _bars(points, FRAMES[frame])
