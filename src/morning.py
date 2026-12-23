"""Offline local morning note. No database, price feed or messaging client."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import html
import json
import math
from pathlib import Path
import re
import sys
import uuid

from dataset import publish, require_id, verified
from indicators import COMBOS
from research import BUDGET, NIGHT, TEST, candidate
from search import PLAN_SHA, compact
from vision import DAY, STOP, SYMBOLS, DataError, sha

NSK = timezone(timedelta(hours=7))
STATES = {
    "queued": "Ожидает исполнителя. Проверьте очередь и время последнего запуска.",
    "running": "Идёт расчёт. Проверьте прогресс и время обновления задания.",
    "failed": "Расчёт прерван. Сверьте код ошибки и журнал исполнителя.",
    "cancelled": "Задание отменено. Уточните причину остановки у оператора.",
    "absent": "Задание не найдено среди последних 100 записей. Сверьте полный реестр и планировщик.",
}
VERDICTS = {
    "REJECT": "Отклонена", "INSUFFICIENT": "Мало данных", "INVESTIGATE": "На разбор",
}
ARMS = {"researcher": "Модель", "baseline": "Контроль"}


def require(ok, code="MORNING_INPUT"):
    if not ok:
        raise DataError(code)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "MORNING_DUPLICATE_KEY")
    return obj


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def night_id(day):
    raw = hashlib.sha256(f"StrategyLab/night-v1/{day}".encode()).digest()
    return str(uuid.UUID(bytes_le=raw[:16]))


def select(state, day):
    require(type(state["test"]) is bool and isinstance(state["jobs"], list))
    key = night_id(day)
    matches = [
        j for j in state["jobs"] if j["id"] == key or
        (j["spec"]["mode"] == "research" and j["spec"]["day"] == str(day))
    ]
    require(len(matches) <= 1, "MORNING_DUPLICATE_JOB")
    if not matches:
        return None
    job = matches[0]
    require(job["id"] == key and compact(job["spec"]) == compact(dict(NIGHT, day=str(day))),
            "MORNING_SPEC")
    require_id(job["dataset"])
    created, updated = (datetime.fromisoformat(job[k]) for k in ("created", "updated"))
    require(created.tzinfo and updated.tzinfo and created <= updated and
            created.astimezone(NSK).date() == day, "MORNING_CLOCK")
    require(type(job["attempts"]) is int and 0 <= job["attempts"] <= 3
            and type(job["progress"]) is int and 0 <= job["progress"] <= 100
            and type(job["variants"]) is int, "MORNING_JOB")
    if job["state"] == "completed":
        require(job["attempts"] and job["progress"] == 100 and job["error"] is None,
                "MORNING_JOB")
        require_id(job["digest"])
    else:
        require(job["state"] in STATES and job["state"] != "absent" and
                job["digest"] is None and job["variants"] == 0, "MORNING_JOB")
        require(job["error"] is None or re.fullmatch(r"[A-Z_]{1,48}", job["error"]))
    return job


def artifact(folder, name, digest):
    path = folder / name
    require(path.resolve() == path, "MORNING_PATH")
    raw = verified(path, digest)
    obj = json.loads(raw, object_pairs_hook=unique)
    require(compact(obj) == raw, "MORNING_FORMAT")
    return obj


def read_idea(folder, row, seen):
    require(row["symbol"] in SYMBOLS and row["family"] in COMBOS
            and type(row["period"]) is int and 5 <= row["period"] <= 120)
    key = candidate(row["symbol"], row["family"], row["period"])["id"]
    proposal = row["proposal"]
    require(key == row["id"] == proposal["id"] and key not in seen and proposal["arm"] in ARMS,
            "MORNING_VARIANT")
    seen.add(key)
    detail = artifact(folder, key + ".json", row["hash"])
    metrics = detail["metrics"]
    require(detail["id"] == key and number(row["net"]) and row["net"] == metrics["net_pct"]
            and number(row["edge"]) and number(row["dd"]) and row["dd"] == metrics["max_dd_pct"]
            and type(row["cycles"]) is int and row["cycles"] == metrics["cycles"], "MORNING_METRICS")
    require(row["status"] in VERDICTS and row["status"] == row["critic"]["verdict"]
            and isinstance(row["reasons"], list) and row["reasons"] == row["critic"]["reasons"]
            and all(isinstance(s, str) and s.strip() for s in row["reasons"]), "MORNING_CRITIC")
    fills = sells = 0
    fees = Decimal(0)
    previous = TEST - DAY
    for trade in detail["trades"]:
        day = date.fromisoformat(trade["day"])
        require(previous < day < STOP and trade["signal"] == str(day - DAY), "MORNING_DATE")
        previous = day
        action, fee = trade["action"], trade["fee"]
        require(action in ("BUY", "SELL", "BLOCKED") and number(fee) and fee >= 0
                and (action != "BLOCKED" or fee == 0), "MORNING_FEE")
        fills += action != "BLOCKED"
        sells += action == "SELL"
        fees += Decimal(str(fee))
    require(type(row["fills"]) is int and type(metrics["fills"]) is int
            and fills == row["fills"] == metrics["fills"] and sells == row["cycles"], "MORNING_FILLS")
    return dict(
        id=key, arm=proposal["arm"], verdict=row["status"], reasons=row["reasons"],
        cycles=sells, fills=fills, simulatedFees=str(fees), edgeBps=row["edge"], digest=row["hash"],
    )


def read_results(root, job):
    folder = root / "search" / job["digest"]
    summary = artifact(folder, "summary.json", job["digest"])
    require(summary["dataset"] == job["dataset"] and summary["protocol"] == PLAN_SHA
            and compact(summary["spec"]) == compact(job["spec"])
            and (summary["first"], summary["last"], summary["days"]) ==
            (str(TEST), str(STOP - DAY), (STOP - TEST).days), "MORNING_SERIES")
    study = summary["research"]
    require(type(study["model"]) is bool and type(study["paidCalls"]) is int
            and study["paidCalls"] == 0 and study["budget"] == BUDGET, "MORNING_BUDGET")
    seen = set()
    ideas = [read_idea(folder, row, seen) for row in summary["rows"]]
    require(len(ideas) == job["variants"], "MORNING_VARIANTS")
    for arm in ARMS:
        group = [i for i in ideas if i["arm"] == arm]
        count = BUDGET if arm == "baseline" or study["model"] else 0
        totals = study["arms"][arm]
        require(len(group) == totals["count"] == count and
                totals["investigate"] == sum(i["verdict"] == "INVESTIGATE" for i in group)
                and totals["positive"] == sum(i["edgeBps"] > 0 for i in group), "MORNING_ARM")
        if count:
            mean = math.fsum(i["edgeBps"] for i in group) / count
            require(number(totals["meanEdge"]) and math.isclose(
                totals["meanEdge"], mean, rel_tol=1e-12, abs_tol=1e-10
            ), "MORNING_MEAN")
        else:
            require(totals["meanEdge"] is None, "MORNING_MEAN")
    return study["model"], ideas


def safe_text(value):
    # Explanations stay plain text even in Markdown supporting inline HTML.
    return re.sub(r"([\\`*_{}\[\]()#!|~])", r"\\\1", html.escape(" ".join(value.split())))


def markdown(note):
    day, job, ideas = note["day"], note["job"], note["ideas"]
    lines = [
        f"# StrategyLab · Утренняя сводка за {day}", "",
        "**DEMO · Тестовые данные.**" if note["demo"] else "**Локальная диагностика.**",
        "Расчёты условные. Допуска к торговле нет.", "",
        f"План на ночь — {BUDGET} идеи модели и {BUDGET} контрольных. "
        f"Опубликовано {len(ideas)} из {2 * BUDGET}.",
        f"Дата задания по Новосибирску. [Квитанция и хеши](receipt.json) · `{note['status']}`.", "",
    ]
    if job is not None:
        lines.extend([
            f"Задание `{job['id']}` · попыток {job['attempts']} · готовность {job['progress']}%.",
            f"Создано {job['created']}. Последнее обновление {job['updated']}.", "",
        ])
    if not ideas:
        lines.append(STATES[note["status"]])
        if job and job["error"]:
            lines.append(f"Код `{job['error']}`.")
        lines.append("Расходы и выводы неизвестны до публикации результатов.")
    else:
        folder = "../../search/" + job["digest"]
        counts = Counter(i["verdict"] for i in ideas)
        lines.extend([
            f"[Сводный протокол]({folder}/summary.json) · "
            f"отклонено {counts['REJECT']} · мало данных {counts['INSUFFICIENT']} · "
            f"на разбор {counts['INVESTIGATE']}. Платных вызовов {note['paidCalls']}.", "",
        ])
        if note["status"] == "CONTROL_ONLY":
            lines.extend(["Исследователь недоступен. Выполнена только контрольная группа.", ""])
        lines.extend([
            "## Проверенные идеи", "",
            "| Правило и журнал | Группа | Разница, б.п. в день | Сделки | Циклы | Комиссии, USDT | Решение |",
            "|---|---|---:|---:|---:|---:|---|",
        ])
        for i in ideas:
            key = i["id"]
            lines.append(
                f"| [{key}]({folder}/{key}.json) | {ARMS[i['arm']]} | {i['edgeBps']:+.3f} | "
                f"{i['fills']} | {i['cycles']} | {Decimal(i['simulatedFees']):.4f} | "
                f"{VERDICTS[i['verdict']]} |"
            )
        lines.extend([
            "", "Разница рассчитана после издержек относительно удержания той же пары. "
            "Комиссии приведены по отдельным виртуальным счетам. Общего портфеля нет.",
            "", "## Причины и ограничения", "",
        ])
        grouped = {}
        for i in ideas:
            for reason in dict.fromkeys(i["reasons"] or ["Нет пояснения в протоколе."]):
                grouped.setdefault(reason, []).append(i["id"])
        for reason, keys in sorted(grouped.items(), key=lambda item: -len(item[1])):
            scope = "Все идеи" if len(keys) == len(ideas) else ", ".join(keys)
            lines.append(f"- **{scope}**. {safe_text(reason)}")
        lines.extend([
            "", "Проверки повторно используют 2020 год. Это ограничивает выводы о новых периодах.",
            "", "## Действия оператора", "",
            "Сверьте время запуска с журналом планировщика. Сводка сама по себе не подтверждает ночной запуск.",
        ])
        if counts["INVESTIGATE"]:
            lines.append("Передайте идеи со статусом «На разбор» на независимое воспроизведение.")
        if counts["INSUFFICIENT"]:
            lines.append("Для идей с нехваткой наблюдений проверьте число циклов и различимость режимов.")
        if note["status"] == "CONTROL_ONLY":
            lines.append("Проверьте доступность локальной модели до следующей серии.")
    return ("\n".join(lines) + "\n").encode()


def generate(root, state_file, digest, day, demo):
    root = root.resolve()
    state = json.loads(verified(state_file, digest), object_pairs_hook=unique)
    job = select(state, day)
    status = job["state"] if job else "absent"
    ideas = []
    if status == "completed":
        model, ideas = read_results(root, job)
        status = "COMPLETE" if model else "CONTROL_ONLY"
    # Retain only the selected job. Never export unrelated data from /api/state.
    fields = ("id", "state", "attempts", "progress", "error", "dataset", "digest", "variants")
    selected = None
    if job:
        selected = {k: job[k] for k in fields}
        for key in ("created", "updated"):
            selected[key] = datetime.fromisoformat(job[key]).isoformat()
    note = dict(
        schema="morning-v1", day=str(day), demo=demo or state["test"], stateSha256=digest,
        job=selected, status=status, plannedPerArm=BUDGET, paidCalls=0 if ideas else None, ideas=ideas,
    )
    body = markdown(note)
    receipt = compact(dict(note, reportSha256=sha(body)))
    folder = root / "morning" / sha(receipt)
    require(folder.resolve() == folder, "MORNING_PATH")
    publish(folder, {"report.md": body, "receipt.json": receipt})
    return dict(status=status, report=str(folder / "report.md"), receipt=folder.name)


def utc_clock():
    return datetime.now(timezone.utc)


def observe_receipt(root, receipt):
    """Record when these bytes were verified locally, including repeat observations."""
    root = root.resolve()
    folder = root / "morning" / require_id(receipt)
    note = artifact(folder, "receipt.json", receipt)
    require(note["schema"] == "morning-v1")
    report = folder / "report.md"
    require(report.resolve() == report, "MORNING_PATH")
    verified(report, note["reportSha256"])
    observed = utc_clock()
    deadline = datetime.fromisoformat(note["day"] + "T03:00:00+00:00")
    if note["job"]:
        require(datetime.fromisoformat(note["job"]["updated"]) <= observed, "MORNING_CLOCK")
    evidence = dict(
        schema="morning-observed-v1", day=note["day"], receipt=receipt,
        status=note["status"], demo=note["demo"], observedUtc=observed.isoformat(),
        deadlineUtc=deadline.isoformat(), observedByDeadline=observed <= deadline,
    )
    raw = compact(evidence)
    path = root / "morning-observations" / sha(raw) / "observed.json"
    require(path.resolve() == path, "MORNING_PATH")
    publish(path.parent, {path.name: raw})
    return dict(evidence, path=str(path), sha256=path.parent.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--record-time", action="store_true",
                        help="Record a separate local UTC observation of the published files")
    args = parser.parse_args()
    try:
        result = generate(args.root, args.state, args.sha256, args.day, args.demo)
        if args.record_time:
            result["observation"] = observe_receipt(args.root, result["receipt"])
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
        print(str(error) if isinstance(error, DataError) else "MORNING_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0 if result["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    sys.exit(main())
