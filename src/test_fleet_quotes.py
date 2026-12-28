"""No public requests. Exercise the complete HTTP and candle contracts in memory."""

from datetime import UTC, datetime
import json
import ssl
import unittest
from unittest.mock import patch

import fleet_quotes as q

STEP = 300000
NOW = int(datetime(2026, 12, 18, tzinfo=UTC).timestamp()) * 1000
LAST = NOW - STEP


def row(stamp=LAST, step=STEP):
    return [
        stamp,
        "10.1",
        "11",
        "9.5",
        "10.245",
        "2.000",
        stamp + step - 1,
        "20",
        3,
        "1",
        "10",
        "0",
    ]


class Response:
    def __init__(self, data=None, *, status=200, raw=None, headers=None):
        self.body = json.dumps(data).encode() if raw is None else raw
        self.status = status
        self.headers = headers or {}
        self.closed = False

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


class FleetQuotes(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch.object(q.http.client, "HTTPSConnection"))
        self.client = self.connect.return_value
        self.clock = self.enterContext(patch.object(q, "time"))
        self.clock.time.return_value = NOW / 1000
        self.clock.monotonic.return_value = 500.0
        self.enterContext(patch.object(q, "_pause_status", None))
        self.enterContext(patch.object(q, "_pause_until", 0.0))

    def script(self, *replies, server=NOW):
        self.client.reset_mock()
        self.client.getresponse.side_effect = [
            Response({"serverTime": server}),
            *replies,
        ]

    def test_warmup_aligned_with_closed_boundary_and_single_time_request(self):
        data = [row(LAST - STEP), row()]
        self.script(Response(data), Response(data))
        out = q.poll(["BTC", "SOL"], "5m", warmup=2)
        self.connect.assert_called_once_with("data-api.binance.vision", timeout=8)
        self.assertEqual(out["serverMs"], NOW)
        self.assertEqual(out["closedMs"], LAST)
        self.assertEqual(out["bars"]["BTC"], out["bars"]["SOL"])
        self.assertEqual(
            out["bars"]["BTC"][1],
            dict(
                time_utc="2026-12-17T23:55:00Z",
                open="10.1",
                high="11",
                low="9.5",
                close="10.245",
                volume="2.000",
                tradable="true",
                inactive_minutes=0,
                missing_minutes=0,
                irregular_minutes=0,
            ),
        )
        calls = self.client.request.call_args_list
        self.assertEqual(calls[0].args, ("GET", "/api/v3/time"))
        self.assertEqual(len(calls), 3)
        for call, symbol in zip(calls[1:], ("BTC", "SOL"), strict=True):
            self.assertEqual(
                call.args,
                (
                    "GET",
                    f"/api/v3/klines?symbol={symbol}USDT&interval=5m&startTime={LAST - STEP}&endTime={NOW - 1}&limit=2",
                ),
            )
            self.assertEqual(
                set(call.kwargs["headers"]), {"User-Agent", "Accept", "Cache-Control"}
            )
        self.client.close.assert_called_once()

    def test_after_is_exclusive_for_every_frame_before_boundary(self):
        for frame, minutes in q.FRAMES.items():
            step = minutes * 60000
            last = NOW - 2 * step
            self.script(Response([row(last, step)]), server=NOW - 1)
            out = q.poll(["ADA"], frame, last - step)
            self.assertEqual(out["closedMs"], last)
            self.assertEqual(len(out["bars"]["ADA"]), 1)
            self.assertTrue(
                self.client.request.call_args.args[1].endswith(
                    f"startTime={last}&endTime={last + step - 1}&limit=1"
                )
            )

    def test_no_new_candle_and_lag_bound(self):
        self.script()
        self.assertEqual(
            q.poll(["LINK", "NEAR"], "5m", LAST)["bars"], {"LINK": [], "NEAR": []}
        )
        self.assertEqual(self.client.request.call_count, 1)
        for cursor, reason in [
            (NOW, "FLEET_FUTURE"),
            (LAST - (q.MAX_BATCH + 1) * STEP, "FLEET_LAG"),
        ]:
            self.script()
            with self.assertRaisesRegex(q.QuoteError, reason):
                q.poll(["XRP"], "5m", cursor)
            self.assertEqual(self.client.request.call_count, 1)
        after = LAST - q.MAX_BATCH * STEP
        self.script(Response([row(after + (i + 1) * STEP) for i in range(q.MAX_BATCH)]))
        self.assertEqual(len(q.poll(["LTC"], "5m", after)["bars"]["LTC"]), q.MAX_BATCH)

    def test_input_rejected_before_any_request(self):
        for assets in (
            ["DOGE", "DOGE"],
            [],
            ["DOGE/USDT"],
            ["SOL&interval=1m"],
            "BTC",
            [None],
            ["SOL"] * 13,
        ):
            with self.assertRaisesRegex(q.QuoteError, "FLEET_ASSETS"):
                q.poll(assets, "5m")
        for frame in ("1d", "1m", "5M", "15m&limit=2", None):
            with self.assertRaisesRegex(q.QuoteError, "FLEET_FRAME"):
                q.poll(["BTC"], frame)
        for value in (True, -1, 501, 0, 1.0):
            with self.assertRaisesRegex(q.QuoteError, "FLEET_WARMUP"):
                q.poll(["BTC"], "5m", warmup=value)
        for value in (True, LAST + 1, LAST * 1000, LAST / 1000):
            with self.assertRaisesRegex(q.QuoteError, "FLEET_CURSOR"):
                q.poll(["BTC"], "5m", value)
        self.connect.assert_not_called()

    def test_clock_validation(self):
        for server in (
            NOW - 60001,
            NOW + 60001,
            True,
            float(NOW),
            str(NOW),
            NOW // 1000,
        ):
            self.script(server=server)
            with self.assertRaisesRegex(q.QuoteError, "FLEET_CLOCK"):
                q.poll(["BTC"], "5m")
            self.assertEqual(self.client.request.call_count, 1)

    def test_grid_failures_abort_entire_basket(self):
        prior = row(LAST - STEP)
        wrong_end = row()
        wrong_end[6] += 1
        for bad in (
            [prior],
            [row(), prior],
            [prior, prior],
            [prior, row(NOW)],
            [prior, wrong_end],
            [prior, row()[:-1]],
            None,
        ):
            self.script(Response([prior, row()]), Response(bad))
            with self.assertRaisesRegex(q.QuoteError, "FLEET_GRID"):
                q.poll(["BNB", "ETH"], "5m", warmup=2)
            self.client.close.assert_called_once()

    def test_malformed_price_and_trade_values(self):
        for index, value in [
            (1, "0"),
            (2, "9"),
            (3, "12"),
            (4, "NaN"),
            (4, 10),
            (4, "11.1234567890123"),
            (5, "-1"),
            (5, "0"),
            (7, "0"),
            (8, True),
            (8, 0),
            (8, -1),
            (9, "3"),
            (10, "30"),
            (11, None),
        ]:
            bad = row()
            bad[index] = value
            self.script(Response([bad]))
            with (
                self.subTest(index=index, value=value),
                self.assertRaises(q.QuoteError),
            ):
                q.poll(["ETH"], "5m", warmup=1)

    def test_empty_bar_is_blocked_without_inventing_a_trade(self):
        empty = [LAST, *["10.245"] * 4, "0", NOW - 1, "0", 0, "0", "0", "0"]
        self.script(Response([row(LAST - STEP), empty]))
        bar = q.poll(["TRX"], "5m", warmup=2)["bars"]["TRX"][1]
        self.assertEqual(bar["tradable"], "false")
        self.assertEqual(bar["inactive_minutes"], 5)
        empty[1:5] = ["10.5"] * 4
        self.script(Response([row(LAST - STEP), empty]))
        with self.assertRaisesRegex(q.QuoteError, "FLEET_VOLUME"):
            q.poll(["TRX"], "5m", warmup=2)

    def test_no_redirect_or_retries_for_errors_and_truncated_data(self):
        for reply, reason in [
            (
                Response(status=302, headers={"Location": "https://example.org"}),
                "FLEET_HTTP",
            ),
            (Response(status=403), "FLEET_HTTP"),
            (Response(status=451), "FLEET_HTTP"),
            (Response(raw=b"{}" * 1000), "FLEET_SIZE"),
            (Response(raw=b"{}", headers={"Content-Length": "9"}), "FLEET_SIZE"),
            (Response(raw=b"{} ", headers={"Content-Length": "-1"}), "FLEET_SIZE"),
            (Response(raw=b'{"serverTime":1,"serverTime":2}'), "FLEET_JSON"),
            (Response(raw=b"["), "FLEET_JSON"),
        ]:
            self.client.reset_mock()
            self.client.getresponse.side_effect = [reply]
            with self.assertRaisesRegex(q.QuoteError, reason):
                q.poll(["AVAX"], "5m")
            self.assertEqual(self.client.request.call_count, 1)
            self.assertTrue(reply.closed)
        self.clock.sleep.assert_not_called()

    def test_rate_limit_stops_batch_and_protects_next_poll(self):
        for status, header, expected in [
            (429, "153", 153),
            (418, "86400", 86400),
            (429, "bad", 60),
            (418, None, 259200),
        ]:
            self.script(Response(status=status, headers={"Retry-After": header}))
            with self.assertRaises(q.QuoteError) as failure:
                q.poll(["BTC", "ETH"], "5m", warmup=1)
            self.assertEqual(failure.exception.code, "FLEET_RATE_LIMIT")
            self.assertEqual(failure.exception.status, status)
            self.assertEqual(failure.exception.retry_after, expected)
            self.clock.monotonic.return_value += 1.2
            with self.assertRaises(q.QuoteError) as pause:
                q.poll(["ETH"], "1h")
            self.assertEqual(pause.exception.retry_after, expected - 1)
            self.assertEqual(self.client.request.call_count, 2)
            self.clock.monotonic.return_value += expected
        self.clock.sleep.assert_not_called()

    def test_transient_errors_retry_once_and_certificate_is_terminal(self):
        self.script(Response(status=503), Response([row()]))
        q.poll(["DOGE"], "5m", warmup=1)
        self.clock.sleep.assert_called_once_with(1)
        for replies, reason in [
            ([TimeoutError(), TimeoutError()], "FLEET_NETWORK"),
            ([Response(status=502), Response(status=503)], "FLEET_HTTP"),
            ([ssl.SSLCertVerificationError()], "FLEET_TLS"),
        ]:
            self.client.reset_mock()
            self.client.getresponse.side_effect = replies
            with self.assertRaisesRegex(q.QuoteError, reason):
                q.poll(["ADA"], "5m")
            self.assertEqual(self.client.request.call_count, len(replies))
