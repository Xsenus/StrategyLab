"""Reconstruct the first month from closed candles, with no intermediate rounding."""

from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from vision import DAY, DataError


def display(value):
    if not value:
        return "0"
    with localcontext() as ctx:
        ctx.prec = 12
        return str(Decimal(value.numerator) / Decimal(value.denominator))


def compare(events, first):
    """Use only saved candles and the shadow's own last position, peak and signal."""
    output, previous = {}, {}
    for event in events:
        day = date.fromisoformat(event["recorded"][:10])
        if day >= first + 30 * DAY:
            break
        if event["status"] != "READY":
            continue
        accounts = {}
        for symbol, batch in event["batch"].items():
            prices = list(map(Fraction, batch["closes"]))
            close = prices[-1]
            signals = {"cash": 0, "hold": 1, "sma20": int(close > sum(prices) / len(prices))}
            for rule, signal in signals.items():
                key = f"{symbol}:{rule}"
                cash, units, peak, last, target = previous.get(
                    key, (Fraction(10000), Fraction(0), Fraction(10000), None, None))
                if last != day - DAY:
                    target = None
                action, fee = "NONE", Fraction(0)
                if target is not None and target != int(units > 0):
                    if not batch["tradable"]:
                        action = "BLOCKED"
                    elif target:
                        action, fee = "BUY", cash / 1001
                        units, cash = (cash - fee) / close, Fraction(0)
                    else:
                        action, fee = "SELL", units * close / 1000
                        cash, units = units * close - fee, Fraction(0)
                equity = cash + units * close
                peak = max(peak, equity)
                drawdown = (peak - equity) * 100 / peak
                previous[key] = cash, units, peak, day, signal

                # Compare at full precision. Only presentation values are rounded.
                actual = event["rows"][key]
                if (actual["action"], actual["target"], actual["next_target"]) != (action, target, signal):
                    raise DataError("OBS_SHADOW")
                row = dict(action=action, target=target, next_target=signal, shadow_equity=display(equity))
                for field, expected in (("equity", equity), ("cost", fee), ("drawdown_pct", drawdown)):
                    delta = Fraction(actual[field]) - expected
                    if abs(delta) > max(Fraction(1), abs(expected)) / 10**25:
                        raise DataError("OBS_SHADOW")
                    row[field] = actual[field]
                    row["delta_" + field] = display(delta)
                accounts[key] = row
        output[str(day)] = dict(candle=event["candle"], accounts=accounts)
    return output
