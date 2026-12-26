"""Standalone rendering of a verified pilot review. No reopening the input files."""

from datetime import UTC, date, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from string import Template

from html_output import save_html


VERDICTS = {
    "IN_PROGRESS": "Наблюдение продолжается",
    "TIMING_FAILED": "Недостаточно дней в срок",
    "SPLIT_GAPS": "Пропуски в разные дни",
    "DEMO_ONLY": "Порог достигнут на учебных данных",
    "REVIEW_REQUIRED": "Нужна ручная проверка",
}
STATUS = {
    "TIMELY": ("good", "✓", "В срок"),
    "RECOVERED": ("retry", "↻", "В срок после повтора"),
    "LATE": ("late", "!", "Опоздание"),
    "PENDING": ("idle", "–", "Ожидается"),
    "UPCOMING": ("idle", "–", "Окно ещё не открыто"),
    "MISSING_EVIDENCE": ("bad", "×", "Нет отметок"),
    "INCOMPLETE": ("bad", "×", "Нет полной сводки"),
    "MISSING_RUN": ("bad", "×", "Нет попыток"),
}
RULES = {"hold": "Удержание", "cash": "Деньги", "sma20": "SMA20"}


def calendar_date(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def utc(value):
    instant = datetime.fromisoformat(value).astimezone(UTC)
    return instant.strftime("%d.%m.%Y · ") + instant.time().isoformat()


def identifiers(items):
    rows = "".join(f"<dt>{escape(name)}</dt><dd><code>{escape(value)}</code></dd>"
                   for name, value in items if value)
    return f'<details><summary>Идентификаторы SHA-256</summary><dl>{rows}</dl></details>' if rows else ""


def accounts(controls):
    totals = controls["controls_first_30"]
    if not totals:
        return "<p>Пока нет успешных расчётов. Позиции и затраты появятся после первой записи.</p>"

    def amount(value, digits=2):
        # Keep the exact decimal available, even for a small nonzero position.
        number = Decimal(value)
        text = f"{number:,.{digits}f}".replace(",", " ").replace(".", ",")
        if 0 < number < Decimal(1).scaleb(-digits):
            text = "&lt; 0," + "0" * (digits - 1) + "1"
        return f'<data value="{escape(value)}" title="{escape(value)}">{text}</data>'

    rows = []
    for name, item in sorted(totals.items()):
        symbol, rule = name.split(":")
        last = item["last"]
        rows.append(f"""
          <tr><th scope="row">{escape(symbol)} <span>{RULES[rule]}</span></th>
            <td>{amount(last["quantity"], 6)}</td><td>{amount(last["cash"])}</td>
            <td><b>{amount(last["equity"])}</b></td><td>{item["fills"]}</td><td>{item["blocked"]}</td>
            <td>{amount(item["costs_days_1_15"])}</td><td>{amount(item["costs_days_16_30"])}</td>
            <td><b>{amount(item["costs"])}</b></td><td>{amount(item["max_drawdown_pct"])} %</td></tr>""")
    candle = next(iter(totals.values()))["last"]["day"]
    initial = f'{controls["spec"]["initial"]:,.0f}'.replace(",", " ")
    return f"""
        <p>Последняя учтённая свеча за {calendar_date(candle)}.
          Расчёты есть за {controls["ready_first_30"]} из 30 дней, включая опоздания.</p>
        <p class="pan">Прокрутите таблицу вправо, чтобы увидеть затраты и просадку.</p>
        <div class="scroll" tabindex="0" role="region" aria-label="Позиции и затраты по счетам">
          <table>
            <thead><tr><th scope="col">Счёт и правило</th><th scope="col">Позиция, ед.</th>
              <th scope="col">Деньги</th><th scope="col">Капитал</th><th scope="col">Сделки</th>
              <th scope="col">Блокировки</th><th scope="col">Затраты<br>дни 1–15</th>
              <th scope="col">Затраты<br>дни 16–30</th><th scope="col">Затраты<br>всего</th>
              <th scope="col">Макс.<br>просадка</th></tr></thead>
            <tbody>{"".join(rows)}</tbody>
          </table>
        </div>
        <p>На старте каждого счёта было {initial} условных единиц.
          Затраты на одну сторону — {controls["spec"]["bps"]} б.п. Числа округлены.</p>"""


def detail(day, checks, snapshots):
    proof = []
    morning = ""
    if checks:
        first = next((check for check in checks if check["status"] == "COMPLETE"), None)
        ref = first or checks[-1]
        label = "Первая полная сводка" if first else "Последняя отметка · " + escape(ref["status"])
        morning = f'<p>{label} · {utc(ref["observedUtc"])} UTC</p>'
        proof.extend([("Отметка L27", ref["observation"]), ("Квитанция", ref["receipt"]),
                      ("Состояние", ref["stateSha256"]), ("Ночное задание", ref.get("nightEvidence"))])
    proof.append(("Пересчитанный снимок L27", day.get("verifiedSnapshot")))
    proof.extend((f"Снимок L48 · {symbol}", value) for symbol, value in sorted(snapshots.items()))
    lines = []
    if day["controlRecordedUtc"]:
        lines.append("Последняя запись · " + utc(day["controlRecordedUtc"]) + " UTC")
    if day["controlErrors"]:
        lines.append("Ошибки · " + " → ".join(map(escape, day["controlErrors"])))
    controls = "".join(f"<p>{line}</p>" for line in lines)
    registry = ""
    if "registryLink" in day:
        registry = "<p>Реестр · " + escape(day["registryLink"])
        if day["registryState"]:
            registry += f' · {escape(day["registryState"])} · попыток {day["registryAttempts"]}'
        registry += "</p>"
    if "events" in day:
        log = day["events"]
        registry += (f'<p>Источник по журналу · {escape(log["source"] or "нет задания")}. '
                     f'Отказов {log["rejected"]}, отзывов {log["withdrawn"]}, '
                     f'пауз {log["pauses"]}, возобновлений {log["resumes"]}.</p>')
    return morning, controls, registry + identifiers(proof)


def calendar(days, reports, controls):
    by_day = {row["day"]: row for row in controls["calendar"]}
    # Prioritise actual incidents. Future dates are not missed deadlines.
    selected = next((day for day in days if day["controlErrors"]
                     or day["morningStatus"] in ("LATE", "MISSING_EVIDENCE", "INCOMPLETE")
                     or day["controlStatus"] == "MISSING_RUN"
                     or day["controlStatus"] == "READY" and not day["controlTimely"]), None)
    if selected is None:
        selected = next((d for d in reversed(days) if d["morningStatus"] != "UPCOMING"), days[0])
    items = []
    for i, (day, report) in enumerate(zip(days, reports["calendar"], strict=True), 1):
        label = calendar_date(day["day"])
        checked = "checked" if day is selected else ""
        state = day["controlStatus"]
        if state == "READY":
            state = ("RECOVERED" if day["controlErrors"] else "TIMELY") if day["controlTimely"] else "LATE"
        left, icon, report_label = STATUS[day["morningStatus"]]
        right, mark, account_label = STATUS.get(state, ("bad", "×", "Ошибка расчёта"))
        checks = report["checks"]
        morning, control, evidence = detail(day, checks, by_day.get(day["day"], {}).get("snapshots", {}))
        items.append(f"""
          <label class="day">
            <input type="radio" name="day" aria-label="{label}. Сводка. {report_label}. Счета. {account_label}."
                   aria-controls="day-{i}" {checked}>
            <span aria-hidden="true"><time datetime="{day["day"]}">{label[:5]}</time>
              <b class="{left}">{icon}</b><b class="{right}">{mark}</b></span>
          </label>
          <article id="day-{i}" aria-labelledby="date-{i}">
            <div class="flex"><h3 id="date-{i}">{label}</h3><span>День {i} из 30</span></div>
            <div class="line"><strong>Утренняя сводка</strong><b class="{left}">{report_label}</b></div>
            <p>Отметок {len(checks)}</p>{morning}
            <div class="line"><strong>Счета DEMO</strong><b class="{right}">{account_label}</b></div>
            <p>Попыток {day["controlAttempts"]}</p>{control}{evidence}
          </article>""")
    return "".join(items)


def evidence(result):
    reports = result["morning"]
    controls = result["controls"]
    pins = [("Перечень L27", reports["indexSha256"]), ("Журнал L48", controls["head"]),
            ("Первые 30 дат L48", controls["windowSha256"])]
    texts = []
    if "replay" in reports:
        info = reports["replay"]
        texts.append(f'Пересчёт L27 · дат {info["days"]}, версий {info["versions"]}, вариантов {info["variants"]}.')
    if "registry" in result:
        reg = result["registry"]
        texts.append(f'Реестр · заданий за период {reg["inWindow"]}, совпавших итогов {reg["terminalMatches"]}.')
        pins.extend([("Реестр", reg["sha256"]), ("Прошлая версия реестра", reg.get("previousSha256"))])
        if "events" in reg:
            log = reg["events"]
            pins.extend([("События", log["sha256"]), ("Прошлая версия событий", log.get("previousSha256"))])
    return "".join(f"<p>{line}</p>" for line in texts) + identifiers(pins)


def render(result, reports, controls):
    source = Path(__file__).resolve().parent
    mark = source.parent / "apps/StrategyLab.Web/wwwroot/mark.svg"
    template = Template((source / "pilot_view.html").read_text(encoding="utf-8"))
    morning = result["morning"]
    daily = result["controls"]
    return template.substitute(
        style=(source / "pilot_view.css").read_text(encoding="utf-8"), mark=mark.read_text(encoding="utf-8"),
        checked=utc(result["checkedUtc"]), first=calendar_date(result["firstDay"]),
        last=calendar_date(result["lastDay"]), required=result["required"], status=result["status"],
        verdict=VERDICTS[result["status"]], together=result["timelyTogether"],
        morning=morning["timelyCompleteDays"], controls=daily["timelyDays"],
        morning_source="Учебные сводки" if morning["scope"] == "demo" else "Наблюдение",
        control_source="Синтетические данные" if daily["source"] == "synthetic" else "Локальные снимки",
        calendar=calendar(result["calendar"], reports, controls), accounts=accounts(controls),
        evidence=evidence(result),
    ).encode("utf-8")


def save(path, result, reports, controls, *, protected):
    save_html(path, render(result, reports, controls), protected=protected, code="PILOT_HTML")
