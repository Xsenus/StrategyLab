"""Public spot candles for paper trading, with one UTC cutoff for the basket."""

from datetime import UTC, datetime
from decimal import Decimal
import http.client
import json
import math
import ssl
from threading import Lock
import time
from urllib.parse import quote

from intraday_market import FRAMES as HISTORY_FRAMES, SYMBOLS
from vision import NUMBER

HOST = "data-api.binance.vision"
ASSETS = tuple(pair.split("/")[0] for pair in SYMBOLS)
FRAMES = {k: v for k, v in HISTORY_FRAMES.items() if k != "1d"}
MAX_BATCH = 500
CLOCK_TOLERANCE_MS = 60_000
_LOCK = Lock()
_pause_until = 0.0
_pause_status = None


class QuoteError(ValueError):
    """Sanitized failure. The caller persists retry_after across restarts."""

    def __init__(self, code, *, status=None, retry_after=0):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


def _rate_limited(status, raw):
    global _pause_until, _pause_status
    delay = 259200 if status == 418 else 60
    if raw and len(raw) <= 10 and raw.isascii() and raw.isdecimal():
        delay = int(raw) or delay
    _pause_until = time.monotonic() + delay
    _pause_status = status
    raise QuoteError("FLEET_RATE_LIMIT", status=status, retry_after=delay)


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise QuoteError("FLEET_JSON")
    return result


def _get(client, path, limit):
    # The caller builds the entire path from constants and validated scalars.
    for attempt in range(2):
        try:
            client.request(
                "GET",
                path,
                headers={
                    "User-Agent": "StrategyLab/1",
                    "Accept": "application/json",
                    "Cache-Control": "no-cache",
                },
            )
            with client.getresponse() as response:
                status = response.status
                if status in (418, 429):
                    _rate_limited(status, response.getheader("Retry-After"))
                if status == 200:
                    length = response.getheader("Content-Length")
                    if length is not None and (
                        len(length) > 10
                        or not length.isascii()
                        or not length.isdecimal()
                        or int(length) > limit
                    ):
                        raise QuoteError("FLEET_SIZE")
                    raw = response.read(limit + 1)
                    if len(raw) > limit or (
                        length is not None and len(raw) != int(length)
                    ):
                        raise QuoteError("FLEET_SIZE")
                    try:
                        return json.loads(
                            raw.decode("utf-8"), object_pairs_hook=_object
                        )
                    except (ValueError, RecursionError) as exc:
                        raise QuoteError("FLEET_JSON") from exc
                if status not in (408, 500, 502, 503, 504) or attempt:
                    raise QuoteError("FLEET_HTTP", status=status)
        except ssl.SSLCertVerificationError as exc:
            raise QuoteError("FLEET_TLS") from exc
        except (OSError, http.client.HTTPException) as exc:
            if attempt:
                raise QuoteError("FLEET_NETWORK") from exc
        client.close()
        time.sleep(1)


def _bars(rows, first, count, step):
    if not isinstance(rows, list) or len(rows) != count:
        raise QuoteError("FLEET_GRID")
    result = []
    previous = None
    for index, row in enumerate(rows):
        stamp = first + index * step
        if (
            not isinstance(row, list)
            or len(row) != 12
            or type(row[0]) is not int
            or type(row[6]) is not int
            or row[0] != stamp
            or row[6] != stamp + step - 1
        ):
            raise QuoteError("FLEET_GRID")
        if (
            not all(
                isinstance(row[k], str) and NUMBER.fullmatch(row[k])
                for k in (1, 2, 3, 4, 5, 7, 9, 10, 11)
            )
            or type(row[8]) is not int
            or not 0 <= row[8] < 10**16
        ):
            raise QuoteError("FLEET_FIELDS")
        opening, high, low, close, volume = map(Decimal, row[1:6])
        quote = Decimal(row[7])
        if not 0 < low <= min(opening, close) <= max(opening, close) <= high:
            raise QuoteError("FLEET_OHLC")
        if (
            (not volume) != (row[8] == 0)
            or (not volume) != (not quote)
            or Decimal(row[9]) > volume
            or Decimal(row[10]) > quote
            or (
                not volume
                and (low != high or (previous is not None and previous != close))
            )
        ):
            raise QuoteError("FLEET_VOLUME")
        result.append(
            dict(
                time_utc=datetime.fromtimestamp(stamp // 1000, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                open=row[1],
                high=row[2],
                low=row[3],
                close=row[4],
                volume=row[5],
                tradable="true" if volume else "false",
                missing_minutes=0,
                inactive_minutes=0 if volume else step // 60000,
                irregular_minutes=0,
            )
        )
        previous = close
    return result


def _snapshot(client, assets, frame, after, warmup):
    before = int(time.time() * 1000)
    clock = _get(client, "/api/v3/time", 1024)
    now = int(time.time() * 1000)
    server = clock.get("serverTime") if isinstance(clock, dict) else None
    if (
        type(server) is not int
        or not 10**12 <= server < 10**13
        or not before - CLOCK_TOLERANCE_MS <= server <= now + CLOCK_TOLERANCE_MS
        or abs(server - now) > CLOCK_TOLERANCE_MS
    ):
        raise QuoteError("FLEET_CLOCK")
    step = FRAMES[frame] * 60000
    closed = server - server % step - step
    first = closed - (warmup - 1) * step if after is None else after + step
    count = (closed - first) // step + 1
    if count < 0:
        raise QuoteError("FLEET_FUTURE")
    if count > MAX_BATCH:
        raise QuoteError("FLEET_LAG")
    bars = {a: [] for a in assets}
    if count:
        for asset in assets:
            path = (
                f"/api/v3/klines?symbol={asset}USDT&interval={frame}"
                f"&startTime={first}&endTime={closed + step - 1}&limit={count}"
            )
            bars[asset] = _bars(
                _get(client, path, 1024 * count + 1024), first, count, step
            )
    return dict(serverMs=server, closedMs=closed, bars=bars)


def ticker(assets):
    """Latest indicative prices, never an input to a decision or a fill."""
    if (
        not isinstance(assets, (tuple, list))
        or not 1 <= len(assets) <= len(ASSETS)
        or any(type(a) is not str or a not in ASSETS for a in assets)
        or len(assets) != len(set(assets))
    ):
        raise QuoteError("FLEET_ASSETS")
    pairs = {a + "USDT": a for a in assets}
    encoded = quote(json.dumps(list(pairs), separators=(",", ":")), safe="")
    with _LOCK:
        delay = _pause_until - time.monotonic()
        if delay > 0:
            raise QuoteError(
                "FLEET_RATE_LIMIT", status=_pause_status, retry_after=math.ceil(delay)
            )
        try:
            client = http.client.HTTPSConnection(HOST, timeout=8)
            try:
                rows = _get(client, "/api/v3/ticker/price?symbols=" + encoded, 16384)
            finally:
                client.close()
        except (OSError, http.client.HTTPException) as exc:
            raise QuoteError("FLEET_NETWORK") from exc
    if not isinstance(rows, list) or len(rows) != len(pairs):
        raise QuoteError("FLEET_TICKER")
    result = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("symbol")) is not str
            or row["symbol"] not in pairs
            or type(row.get("price")) is not str
            or not NUMBER.fullmatch(row["price"])
            or not 0 < float(row["price"]) <= 1e16
        ):
            raise QuoteError("FLEET_TICKER")
        result[pairs.pop(row["symbol"])] = float(row["price"])
    return result


def poll(
    assets: list[str], frame: str, after: int | None = None, *, warmup: int = 240
) -> dict:
    """Return all closed bars after a cursor, or warmup bars on the first call.

    Both after and closedMs are *opening* timestamps in UTC milliseconds.
    No partial response, forward filling or silent truncation is allowed.
    """
    if not isinstance(assets, (list, tuple)) or not 1 <= len(assets) <= len(ASSETS):
        raise QuoteError("FLEET_ASSETS")
    assets = tuple(assets)
    if any(type(a) is not str or a not in ASSETS for a in assets) or len(
        set(assets)
    ) != len(assets):
        raise QuoteError("FLEET_ASSETS")
    if type(frame) is not str or frame not in FRAMES:
        raise QuoteError("FLEET_FRAME")
    if type(warmup) is not int or not 1 <= warmup <= MAX_BATCH:
        raise QuoteError("FLEET_WARMUP")
    if after is not None and (
        type(after) is not int
        or not 10**12 <= after < 10**13
        or after % (FRAMES[frame] * 60000)
    ):
        raise QuoteError("FLEET_CURSOR")
    with _LOCK:
        delay = _pause_until - time.monotonic()
        if delay > 0:
            raise QuoteError(
                "FLEET_RATE_LIMIT", status=_pause_status, retry_after=math.ceil(delay)
            )
        try:
            client = http.client.HTTPSConnection(HOST, timeout=8)
            try:
                return _snapshot(client, assets, frame, after, warmup)
            finally:
                client.close()
        except (OSError, http.client.HTTPException) as exc:
            raise QuoteError("FLEET_NETWORK") from exc
