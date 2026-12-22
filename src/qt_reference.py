"""Extracted from code/qtlib.py by @51bodila, MIT. Only backtest and its import retained.
Copyright (c) 2026 @51bodila. See ../licenses/BODILA.txt.
https://github.com/51bodila/awesome-chatgpt-trading/blob/8c9a1d24c4cd9ac144cdf980c842ee4e40c85daa/code/qtlib.py
"""
import pandas as pd

def backtest(prices: pd.DataFrame, weights: pd.DataFrame, cost_bps: float = 10.0,
             lag: int = 1) -> pd.DataFrame:
    """Daily portfolio returns from target weights.

    weights[t] is decided with information up to the close of day t.
    lag is the number of bars between that close and the trade: the trade fills at the close of day t+lag,
    so the first return it earns is close t+lag -> close t+lag+1.
      lag=1 (default): a Monday signal trades at Tuesday's close and first earns Wednesday's return.
      lag=0: trades at the same close the signal used (optimistic: assumes you can trade on a close you just saw).
    cost_bps is charged on turnover (sum of absolute weight changes).
    """
    if lag < 0:
        raise ValueError("lag must be 0 or more")
    prices = prices.sort_index()
    weights = weights.reindex(prices.index).ffill().fillna(0.0)
    held = weights.shift(lag + 1).fillna(0.0)  # held[s] earns the return close s-1 -> close s
    asset_rets = prices.pct_change().fillna(0.0)
    gross = (held * asset_rets).sum(axis=1)
    turnover = held.diff().abs().sum(axis=1).fillna(held.abs().sum(axis=1))
    costs = turnover * cost_bps / 10_000
    out = pd.DataFrame({"gross": gross, "cost": costs, "net": gross - costs, "turnover": turnover})
    first = held.abs().sum(axis=1).gt(0).idxmax() if held.abs().sum().sum() > 0 else prices.index[0]
    return out.loc[first:]


# --------------------------------------------------------------------------- stats
