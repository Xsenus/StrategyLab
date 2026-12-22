import json
import tempfile
import unittest
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

from indicators import strategy
from portfolio import signals
from search import FIXED, decisions, search
from vision import DAY, START, STOP, VALIDATION_END


class DecimalSignals(unittest.TestCase):
    def test_strict_mean_equality_and_neighbors(self):
        for level in ("0.30", "1000000.000000000000", "9999999999999998.000000000000"):
            for change in (-1, 0, 1):
                with localcontext() as ctx:
                    ctx.prec = 40
                    tick = str(Decimal(level) + Decimal("0.000000000001") * change)
                for n in (5, 20, 120, 150):
                    values = [level] * (n + 10) + [tick, level]
                    with localcontext() as ctx:
                        ctx.prec = 6
                        self.assertEqual(signals(values, "sma", n),
                                         [0] * (n + 10) + [int(change > 0), int(change < 0)])
                        self.assertEqual(signals(values, "momentum", n)[-2], int(change > 0))

    def test_combinations_and_validation_use_unrounded_closes(self):
        values = ["1000000.000000000000"] * (VALIDATION_END - START).days
        t = (STOP - START).days - 1
        values[t] = "1000000.000000000001"
        self.assertEqual(float(values[t]), float(values[t - 1]))
        bars = [dict(close=x) for x in values]
        for family in ("sma", "momentum", "sma-and-momentum"):
            weights = strategy(bars, family, 20)
            self.assertEqual(sum(weights), 1)
            self.assertEqual(weights[t], 1)
            if "-and-" not in family:
                self.assertEqual(decisions(values, family, 20, True), weights)

    def test_search_fill_on_next_day_even_if_float_prices_are_equal(self):
        bars = [dict(day_utc=str(START + i * DAY), close="1000000.000000000000", tradable="true")
                for i in range((STOP - START).days)]
        bars[140]["close"] = "1000000.000000000001"
        with (tempfile.TemporaryDirectory() as work,
              patch("search.read_dataset", return_value={"BTC/USDT": bars})):
            cfg = dict(FIXED, mode="explore", family="all", symbol="BTC", min=20, max=20)
            digest = search(Path(work), cfg, "b" * 64)
            for family in ("sma", "momentum"):
                path = Path(work) / "search" / digest / f"BTC-{family}-20.json"
                trades = json.loads(path.read_bytes())["trades"]
                self.assertEqual([(t["action"], t["day"]) for t in trades],
                                 [("BUY", bars[141]["day_utc"]), ("SELL", bars[142]["day_utc"])])
