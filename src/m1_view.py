"""Render only verified, in-memory development data for local inspection."""

import json
from pathlib import Path

from html_output import save_html
from vision import sha

SOURCE = Path(__file__).resolve().parent
COLUMNS = ("signal", "held", "action", "quantity", "notional", "cost", "cash", "equity", "drawdown_pct")


def export(path, root, review, sources, series, summary, trace):
    # Keep source decimal strings intact. A monthly provider URL would
    # misattribute a synthetic archive, whose name mirrors the real dataset.
    inputs = {}
    for symbol, proof in sources.items():
        archives = {}
        for month, record in proof["archives"].items():
            item = record.copy()
            if series.demo:
                item.pop("url", None)
            archives[month] = item
        candles = [[bar["day_utc"], bar["close"], bar["volume"]] for bar in series[symbol]]
        inputs[symbol] = dict(proof, archives=archives, candles=candles)

    # One ordered block per results.csv row, with headers on line 1 of both
    # CSV files. Preserve the physical trade line even for a filtered view.
    runs, trade_line = [], 1
    for index, row in enumerate(summary):
        count = len(series[row["symbol"]]) - review["history"]["warmupDays"]
        first = index * count
        rows = []
        for entry in trace[first:first + count]:
            filled = entry["action"] in ("BUY", "SELL")
            trade_line += int(filled)
            rows.append([*(entry[key] for key in COLUMNS), trade_line if filled else None])
        runs.append(dict(metrics=row, resultLine=index + 2, traceLine=first + 2, rows=rows))
    payload = dict(review=review, inputs=inputs, columns=[*COLUMNS, "tradeLine"], runs=runs)
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")

    def asset(extension):
        return (SOURCE / ("m1_view." + extension)).read_text(encoding="utf-8")

    mark = (SOURCE.parent / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    page = (asset("html").replace("<!-- MARK -->", mark).replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", asset("js")).replace("M1_DATA", data)).encode("utf-8")
    save_html(path, page, protected=[root], code="M1_HTML")
    return dict(html=str(path.absolute()), sha256=sha(page))
