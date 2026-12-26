"""Offline evidence for the fixed DEMO selection exercise."""
from datetime import date
from html import escape
from math import ceil
from pathlib import Path
from string import Template


def number(value, places=2, *, sign=False):
    return format(value, f"{'+' if sign else ''},.{places}f").replace(",", " ").replace(".", ",").replace("-", "−")


def chart(series, row, *, test):
    summary, detail = series
    color = "loss" if test else "gain"
    title = "Новая серия" if test else "Отбор на истории"
    start, end = (date.fromisoformat(summary[k]).strftime("%d.%m.%Y") for k in ("first", "last"))
    # Start both axes at zero and show the numeric scale on each panel.
    step = 1000 * ceil(max(*detail["hold"], *detail["curve"]) / 4000)
    lines = []
    for i in range(5):
        y = 168 - 39 * i
        lines.append(f'<path d="M60 {y}H512"/><text x="50" y="{y + 4}">{number(step * i, 0)}</text>')
    for field in ("hold", "curve"):
        points = " ".join(f"{60 + 452 * i / (summary['days'] - 1):.2f},{168 - 39 * v / step:.2f}"
                          for i, v in enumerate(detail[field]))
        lines.append(f'<polyline class="{field}" points="{points}"/>')
    return f"""<article class="panel plot {color}">
        <div class="row"><h2>{title}</h2><span>{start} – {end}</span></div>
        <p class="score">{number(row["edge"], sign=True)} <small>б.п. в день</small></p>
        <svg viewBox="0 0 520 180" role="img" aria-label="Капитал. {title}, {summary['days']} дней">
        {''.join(lines)}</svg>
        <div class="legend"><span>Правило {number(row['net'], sign=True)}%</span>
            <span>Удержание {number(row['hold'], sign=True)}%</span></div>
        </article>"""


def bars(items):
    # The scale is fixed across the development and validation panels.
    result = []
    for label, edge in items:
        width = abs(edge)  # ±50 bp/day fills either half on these two fixed paths.
        left = 50 - width if edge < 0 else 50
        tone = "gain" if edge >= 0 else "loss"
        result.append(f"""<div class="bar {tone}"><span>{escape(label)}</span>
            <i aria-hidden="true"><b style="left:{left:.4f}%;width:{width:.4f}%"></b></i>
            <strong>{number(edge, sign=True)}</strong></div>""")
    return '<div class="bars">' + "".join(result) + "</div>"


def trades(title, series):
    _, data = series
    rows = []
    for trade in data["trades"]:
        action = {"BUY": "Покупка", "SELL": "Продажа"}[trade["action"]]
        rows.append(f"""<tr><td>{escape(trade['signal'])}</td><td>{escape(trade['day'])}</td>
            <td>{action}</td><td>{number(trade['close'])}</td><td>{number(trade['fee'], 6)}</td>
            <td>{number(trade['quantity'], 6)}</td><td>{number(trade['cash'])}</td>
            <td>{number(trade['equity'])}</td></tr>""")
    return f"""<details><summary>{title} · сделок {len(rows)}</summary>
      <div class="scroll" tabindex="0" role="region" aria-label="{title}. Список сделок">
      <table><thead><tr><th>Сигнал</th><th>Исполнение</th><th>Действие</th><th>Цена</th>
      <th>Комиссия</th><th>Позиция</th><th>Деньги</th><th>Капитал</th></tr></thead>
      <tbody>{''.join(rows)}</tbody></table></div></details>"""


def render(report, early, late):
    folder = Path(__file__).resolve().parent
    template = Template((folder / "selection_view.html").read_text(encoding="utf-8"))
    mark = folder.parent / "apps/StrategyLab.Web/wwwroot/mark.svg"
    chosen, audit, tested, gate = [report[k] for k in ("development", "audit", "tested", "gate")]
    ranking = bars((r["id"], r["edge"]) for r in chosen["rows"])
    periods = [(f'{i % 2 + 1}-е пол. {window[1][:4]}', edge)
               for i, (window, edge) in enumerate(zip(late[0]["windows"], tested["windows"], strict=True))]
    reasons = "<ul>" + "".join(f"<li>{escape(r)}</li>" for r in tested["reasons"]) + "</ul>"
    stats = [("Двойные издержки", number(tested["stress"], sign=True) + " б.п./день"),
             ("Доп. задержка на день", number(tested["late"], sign=True) + " б.п./день"),
             ("Просадка правила", number(tested["dd"]) + "%"),
             ("Просадка удержания", number(tested["holdDD"]) + "%")]
    stats += [(f"p · блок {k} дн.", number(tested["p"][k], 4)) for k in ("7", "14", "28")]
    statistics = '<dl class="stats">' + "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in stats) + "</dl>"
    captions = {"POSSIBLY_DISCLOSED": "Допуск израсходован", "COMPLETED": "Расчёт завершён",
                "ALREADY_CONSUMED": "Второй запрос отклонён"}
    events = "".join(f"""<li><span>{escape(item['createdUtc'].replace('T', ' '))}</span>
      <strong>{captions[item['event']]}</strong><code>{escape(item['event'])}</code></li>"""
                     for item in gate["events"])
    pins = [("rehearsal.json", report["sha256"]), ("selection.json", report["selectionSha256"]),
            ("gate.sqlite3", gate["journalSha256"]), ("Протокол", chosen["protocol"]),
            ("Набор отбора", chosen["dataset"]), ("Набор проверки", audit["dataset"])]
    pins.extend((r["id"], r["search"]) for r in chosen["rows"])
    pins.append(("Проверка 36 правил", audit["digest"]))
    links = "".join(f"<dt>{escape(label)}</dt><dd><code>{escape(value)}</code></dd>" for label, value in pins)
    return template.substitute(
        style=(folder / "selection_view.css").read_text(encoding="utf-8"), mark=mark.read_text(encoding="utf-8"),
        winner=escape(chosen["winner"]), ranking=ranking, windows=bars(periods),
        charts=chart(early, chosen["rows"][0], test=False) + chart(late, tested, test=True),
        cycles=tested["cycles"], variants=audit["variants"], reasons=reasons, statistics=statistics,
        window=escape(gate["window"]), events=events,
        trades=trades("Отбор", early) + trades("Проверка", late),
        pins=f'<p>Серии находятся в search/&lt;SHA-256&gt;/summary.json. Сделки — в соседнем BTC-sma-20.json.</p><dl class="pins">{links}</dl>'
    ).encode("utf-8")
