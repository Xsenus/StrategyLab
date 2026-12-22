"""Read-only spot archives. Two explicit profiles, no final-period endpoint."""

from __future__ import annotations

import calendar
import hashlib
import http.client
import io
import json
import re
import ssl
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

HOST = "data.binance.vision"
TERMS = f"https://{HOST}/terms-of-use.html"
SYMBOLS = ("BTC/USDT", "ETH/USDT")
SCORE = date(2019, 1, 1)
START = SCORE - timedelta(days=130)
STOP = date(2021, 1, 1)  # exclusive, including at the network boundary
VALIDATION_END = date(2024, 1, 1)
DAY = timedelta(days=1)
LIMIT = 128 * 1024
HEADER = "venue,symbol,day_utc,open,high,low,close,volume"
NUMBER = re.compile(r"[0-9]{1,16}(?:\.[0-9]{1,12})?")


class DataError(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def replace(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + uuid4().hex)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def months(validation=False):
    first = START.replace(day=1)
    while first < (VALIDATION_END if validation else STOP):
        yield first
        first += DAY * calendar.monthrange(first.year, first.month)[1]


def endpoint(symbol, first, validation=False):
    if symbol not in SYMBOLS or first not in months(validation):
        raise DataError("OUTSIDE_DEVELOPMENT")
    pair = symbol.replace("/", "")
    return f"/data/spot/monthly/klines/{pair}/1d/{pair}-1d-{first:%Y-%m}.zip"


class Client:
    """One reusable TLS connection per pair. No credentials or redirects."""

    def __init__(self):
        self.http = http.client.HTTPSConnection(HOST, timeout=12)

    def get(self, path):
        for attempt in range(5):
            try:
                self.http.request("GET", path, headers={"User-Agent": "StrategyLab/1"})
                with self.http.getresponse() as response:
                    status = response.status
                    data = response.read(LIMIT + 1)
                    if len(data) > LIMIT:
                        raise DataError("OVERSIZE " + path)
                    if status == 200:
                        return data
                    # Stop on access restrictions and throttling.
                    if status not in (408, 500, 502, 503, 504):
                        raise DataError(f"HTTP_{status} {path}")
                    reason = f"HTTP_{status}"
            except ssl.SSLCertVerificationError as exc:
                raise DataError("CERTIFICATE " + path) from exc
            except (OSError, http.client.HTTPException) as exc:
                reason = type(exc).__name__
            self.http.close()
            if attempt < 4:
                time.sleep(2**attempt)
        raise DataError(f"{reason} {path}")


def decode_page(data, filename, first, validation=False):
    """Allow one bounded CSV member, read in memory, never extract paths."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() != [filename[:-4] + ".csv"]:
                raise DataError("ZIP_MEMBER")
            info = archive.infolist()[0]
            if info.file_size > LIMIT:
                raise DataError("ZIP_SIZE")
            body = archive.read(info).decode("ascii")
    except (
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
        UnicodeError,
        EOFError,
    ) as exc:
        raise DataError("ZIP_FORMAT") from exc

    expected = first
    rows = []
    for line in body.splitlines():
        cells = line.split(",")
        opening = (expected - date(1970, 1, 1)).days * 86_400_000
        if (
            len(cells) != 12
            or cells[0] != str(opening)
            or cells[6] != str(opening + 86_399_999)
        ):
            raise DataError("UTC_CALENDAR")
        if (
            expected >= (VALIDATION_END if validation else STOP)
            or expected >= datetime.now(UTC).date()
        ):
            raise DataError("NOT_CLOSED")
        values = cells[1:6]
        if not all(NUMBER.fullmatch(v) for v in values):
            raise DataError("NUMBER")
        o, h, low, c = map(Decimal, values[:4])
        if min(o, h, low, c) <= 0 or low > min(o, c) or h < max(o, c):
            raise DataError("OHLC_RANGE")
        if expected >= START:
            rows.append((expected.isoformat(), *values))
        expected += DAY
    if expected != first + DAY * calendar.monthrange(first.year, first.month)[1]:
        raise DataError("MONTH_LENGTH")
    return rows


def load_month(root, symbol, first, get, refresh=False, validation=False):
    path = endpoint(symbol, first, validation)
    filename = path.rsplit("/", 1)[1]
    index = root / "cache" / (filename + ".json")
    now = utc_now()
    try:
        previous = json.loads(index.read_bytes()) if index.exists() else {}
    except (ValueError, UnicodeError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    cached = previous.get("sha256", "")
    checked = previous.get("checked_utc", "")
    checksum = data = b""
    try:
        if (
            refresh
            or not isinstance(checked, str)
            or checked[:10] != now[:10]
            or not isinstance(cached, str)
            or not re.fullmatch("[a-f0-9]{64}", cached)
        ):
            checksum = get(path + ".CHECKSUM")
            parts = checksum.split()
            if (
                len(parts) != 2
                or parts[1] != filename.encode()
                or not re.fullmatch(b"[0-9a-f]{64}", parts[0])
            ):
                raise DataError("CHECKSUM_FORMAT")
            digest = parts[0].decode()
        else:
            digest = cached
        raw = root / "archives" / digest / filename
        proof = raw.with_suffix(".zip.CHECKSUM")
        if raw.exists() and proof.exists():
            data = raw.read_bytes()
            if proof.read_bytes().split() != [digest.encode(), filename.encode()]:
                raise DataError("CACHE_PROOF")
        else:
            if not checksum:
                return load_month(root, symbol, first, get, True, validation)
            data = get(path)
        if sha(data) != digest:
            raise DataError("CHECKSUM_MISMATCH")
        rows = decode_page(data, filename, first, validation)
    except DataError as exc:
        folder = root / "quarantine" / uuid4().hex
        replace(folder / "error.json", encode(dict(path=path, at=now, reason=str(exc))))
        if checksum:
            replace(folder / "checksum.txt", checksum)
        if data:
            replace(folder / "response.bin", data)
        raise DataError(f"{filename} {exc}") from exc

    if not raw.exists() or not proof.exists():
        replace(raw, data)
        replace(proof, checksum)
    ingested = previous.get("ingested_utc") if digest == cached else None
    meta = dict(
        url=f"https://{HOST}{path}",
        sha256=digest,
        ingested_utc=ingested or utc_now(),
        first=rows[0][0],
        last=rows[-1][0],
    )
    if checksum:
        replace(index, encode({**meta, "checked_utc": now}))
    return rows, meta


def download(root, refresh=False, validation=False):
    def collect(symbol):
        client = Client()
        records = [HEADER]
        pages = []
        try:
            for first in months(validation):
                rows, page = load_month(
                    root, symbol, first, client.get, refresh, validation
                )
                pages.append(page)
                records.extend(",".join(("BINANCE", symbol, *row)) for row in rows)
        finally:
            client.http.close()
        return ("\n".join(records) + "\n").encode(), pages

    with ThreadPoolExecutor(max_workers=len(SYMBOLS)) as pool:
        return dict(zip(SYMBOLS, pool.map(collect, SYMBOLS)))
