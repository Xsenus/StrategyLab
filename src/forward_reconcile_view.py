"""Static Russian-language view of the Forward ledger reconciliation."""

from html import escape
from pathlib import Path
from string import Template

from selection_view import number


def table(label, headings, rows):
    head = "".join(f"<th scope='col'>{escape(title)}</th>" for title in headings)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return f"""<div class="scroll" tabindex="0" role="region" aria-label="{label}">
        <table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"""


def daily(row):
    return [
        row["day"], row["report"], row["lateDays"],
        ", ".join(row["assets"]) or "—", row["fills"], row["extraHours"],
        number(row["costs"], 4), number(row["equity"], 4),
        "—" if row["delta"] is None else number(row["recordedEquity"], 4),
        "—" if row["delta"] is None else number(row["delta"], 6, sign=True),
        number(row["drawdownPct"], 3), number(row["maxDrawdownPct"], 3),
        "Стоп" if row["halted"] else "—",
    ]


def render(result):
    folder = Path(__file__).resolve().parent
    template = Template((folder / "forward_reconcile_view.html").read_text(encoding="utf-8"))
    mark = folder.parent / "apps/StrategyLab.Web/wwwroot/mark.svg"
    days = result["days"]
    issues = result["issues"]
    discrepancies = ""
    if issues:
        fields = ("report", "day", "asset", "time", "field", "expected", "actual")
        discrepancies = table(
            "Расхождения",
            ["Выпуск", "День UTC", "Контракт", "Вход, Unix", "Поле", "Расчёт", "Журнал"],
            ([issue.get(field, "—") for field in fields] for issue in issues),
        )
    gaps = ", ".join(
        r["first"] if r["days"] == 1 else r["first"] + " – " + r["last"]
        for r in result["gaps"]
    )
    ledger = table(
        "Сверка по дням",
        ["День UTC", "Выпуск", "Опоздание, дн.", "Назначения", "Сделки",
         "Выход позже, ч", "Расходы", "Расчёт", "Журнал", "Разница",
         "Просадка, %", "Макс., %", "Стоп"],
        (daily(row) for row in days),
    ) if days else "<p>Первый выпуск фиксирует начальное состояние счёта.</p>"
    return template.substitute(
        style=(folder / "selection_view.css").read_text(encoding="utf-8"),
        mark=mark.read_text(encoding="utf-8"),
        first=result["first"], through=result["through"], reports=result["reports"],
        status="Расхождения в журнале" if issues else "Расчёты совпали",
        tone="reject" if issues else "tag", issues=len(issues),
        discrepancies=discrepancies, ledger=ledger, gaps=gaps or "нет",
        fills=result["fills"], costs=number(result["costs"]),
        equity=number(result["equity"]), drawdown=number(result["maxDrawdownPct"], 3),
        halt="Новые сделки остановлены." if result["halted"] else "",
        pin=result["sha256"], plan=result["plan"],
        provenance=("Сумма последнего выпуска совпала с указанной при запуске."
                    if result["pinned"] else "Отдельная контрольная сумма не указана."),
    )
