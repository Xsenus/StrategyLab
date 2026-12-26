"""Render only verified, in-memory development data for local inspection."""

from html import escape
import json
from pathlib import Path

from html_output import save_html
from vision import sha

SOURCE = Path(__file__).resolve().parent
COLUMNS = ("signal", "held", "action", "quantity", "notional", "cost", "cash", "equity", "drawdown_pct")


def producer_section(producer):
    parts = ["<details><summary>Исходники расчёта в Git</summary><dl>",
             f'<dt>Сверенный коммит</dt><dd><code>{escape(producer["revision"])}</code></dd>']
    if producer["shallow"]:
        parts.append("<dt>История неполная</dt><dd>Авторы последних изменений неизвестны.</dd>")
    else:
        parts.append("<dt>Последние изменения</dt><dd>Имена и даты взяты из Git для каждого файла расчёта.</dd>")
    for path, entry in producer["files"].items():
        parts.append(f"<dt><code>{escape(path)}</code></dt><dd>")
        change = entry["lastChange"]
        if change is not None:
            parts.append(f'{escape(change["author"])} · {escape(change["authoredAt"])}<br>'
                         f'Коммит <code>{escape(change["commit"])}</code><br>')
        parts.append(f'SHA-256 <code>{escape(entry["sha256"])}</code></dd>')
    parts.append("</dl></details>")
    return "".join(parts)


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
    # Default pages are members of previously pinned portable kits.
    script = asset("js")
    if "producer" in review:
        script = script.replace('["Автор изменения", "Не указан в отчёте"]',
                                '["Изменения кода", "См. раздел «Исходники расчёта в Git»"]')
    page = (asset("html").replace("<!-- MARK -->", mark).replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", script).replace("M1_DATA", data))
    if "producer" in review:
        # Insert after template substitution so author names are never interpreted as placeholders.
        anchor = '<div class="bar save">'
        page = page.replace(anchor, producer_section(review["producer"]) + "\n    " + anchor, 1)
    page = page.encode("utf-8")
    save_html(path, page, protected=[root], code="M1_HTML")
    return dict(html=str(path.absolute()), sha256=sha(page))
