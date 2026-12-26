"""Offline local morning note. No database, price feed or messaging client."""

import argparse
from collections import Counter
import csv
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

import numpy as np

from dataset import publish, read_dataset, require_id, verified
from idea_evidence import report_demo
from indicators import COMBOS
from legacy_account import legacy_balances
from portfolio import INITIAL
from research import BUDGET, NIGHT, TEST, candidate
from search import PLAN_SHA, compact
from search_checkpoint import benchmark_units, verify_account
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


def timestamp(value, code="MORNING_CLOCK"):
    # fromisoformat truncates fractional digits beyond microseconds. Check
    # the original JSON string before normalizing the timestamp for a receipt.
    require(isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:[.,][0-9]{1,6}0*)?(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)", value
    ), code)
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise DataError(code) from error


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
    created, updated = (timestamp(job[k]) for k in ("created", "updated"))
    require(created <= updated and created.astimezone(NSK).date() == day, "MORNING_CLOCK")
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
    return dict(job, created=created.isoformat(), updated=updated.isoformat())


def artifact(folder, name, digest):
    path = folder / name
    require(path.resolve() == path, "MORNING_PATH")
    raw = verified(path, digest)
    obj = json.loads(raw, object_pairs_hook=unique)
    require(compact(obj) == raw, "MORNING_FORMAT")
    return obj


def verify_benchmark(row, detail, benchmarks, *, legacy=False):
    """Check the published buy-and-hold path, after verify_account checked every fill."""
    code = "MORNING_BENCHMARK"
    prices, published = detail["prices"], detail.get("hold")
    require(type(published) is list and len(published) == len(prices)
            and all(number(x) for x in published)
            and all(number(row.get(k)) for k in ("hold", "holdDD", "edge")), code)
    # Before entry the benchmark is cash. A 10 bps entry always moves its
    # marked balance away from INITIAL, even rounded to four places. The
    # last close is mark-only. Tradability itself needs the original bars.
    entry = next((i for i, x in enumerate(published) if x != INITIAL), None)
    benchmark = np.full(len(prices), INITIAL, dtype=float)
    if entry is not None:
        require(entry < len(prices) - 1, code)
        units = benchmark_units(prices[entry], legacy=legacy)
        benchmark[entry:] = units * np.asarray(prices[entry:], dtype=float)
    require(benchmark.round(4).tolist() == published, code)
    require(row["hold"] == 100 * (benchmark[-1] / INITIAL - 1), code)
    peaks = np.maximum.accumulate(np.r_[INITIAL, benchmark])[1:]
    require(row["holdDD"] == 100 * float((1 - benchmark / peaks).max()), code)
    reference = (prices, entry)
    require(benchmarks.setdefault(row["symbol"], reference) == reference, code)

    # Reuse verified post-trade cash and units. Rounded chart points would
    # distort daily returns, especially for small balances.
    trades = {trade["day"]: trade for trade in detail["trades"]}
    cash, quantity = INITIAL, 0.0
    balances = []
    for i, price in enumerate(prices):
        trade = trades.get(str(TEST + i * DAY))
        if trade:
            if trade["action"] == "BLOCKED":
                require(i != entry, code)
            else:
                require(entry is not None and i >= entry, code)
            cash, quantity = trade["cash"], trade["quantity"]
        balances.append(cash + quantity * price)
    balances = np.asarray(balances)
    returns = balances / np.r_[INITIAL, balances[:-1]] - 1
    excess = returns - (benchmark / np.r_[INITIAL, benchmark[:-1]] - 1)
    require(row["edge"] == float(excess.mean() * 10_000), code)


def check_execution(row, detail, bars):
    """Replay the published rule, without proposing ideas or loading a critic."""
    from night_verifier import reconstruct

    idea = candidate(row["symbol"], row["family"], row["period"])
    try:
        expected, raw = reconstruct(idea, bars, {}, 0, model_factory=lambda: None)
    except DataError:
        raise  # Keep more specific diagnostics, including AUDIT_SIGNAL_LEAK.
    except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError) as exc:
        raise DataError("MORNING_SNAPSHOT_REPLAY") from exc
    # The critic and the choice of ideas are outside this comparison. The
    # detail bytes include marks, blocked trades, costs and both stress runs.
    fields = expected.keys() - {"proposal", "status", "reasons", "critic"}
    require(raw == compact(detail) and fields <= row.keys()
            and compact({k: row[k] for k in fields}) == compact({k: expected[k] for k in fields}),
            "MORNING_SNAPSHOT_MISMATCH")


def read_idea(folder, row, seen, day, benchmarks, series, *, legacy=False):
    require(row["symbol"] in SYMBOLS and row["family"] in COMBOS
            and type(row["period"]) is int and 5 <= row["period"] <= 120)
    key = candidate(row["symbol"], row["family"], row["period"])["id"]
    proposal = row["proposal"]
    require(row.get("core") is True and proposal.get("day") == day, "MORNING_PROPOSAL")
    require(key == row["id"] == proposal["id"] and key not in seen and proposal["arm"] in ARMS,
            "MORNING_VARIANT")
    seen.add(key)
    detail = artifact(folder, key + ".json", row["hash"])
    # The receipt binds file bytes. Reconcile the account independently before
    # quoting charges or revalidating an old observation from those files.
    verify_account(row, detail, TEST, (STOP - TEST).days, code="MORNING_ACCOUNT", legacy=legacy)
    verify_benchmark(row, detail, benchmarks, legacy=legacy)
    if series is not None:
        check_execution(row, detail, series[row["symbol"]])
    metrics = detail["metrics"]
    require(detail["id"] == key and number(metrics["net_pct"]) and number(metrics["max_dd_pct"])
            and type(metrics["cycles"]) is int and number(row["net"]) and row["net"] == metrics["net_pct"]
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


def read_results(root, job, series=None):
    folder = root / "search" / job["digest"]
    summary = artifact(folder, "summary.json", job["digest"])
    require(summary["dataset"] == job["dataset"] and summary["protocol"] == PLAN_SHA
            and type(summary["days"]) is int
            and compact(summary["spec"]) == compact(job["spec"])
            and (summary["first"], summary["last"], summary["days"]) ==
            (str(TEST), str(STOP - DAY), (STOP - TEST).days), "MORNING_SERIES")
    require(number(summary.get("capital")) and summary["capital"] == INITIAL, "MORNING_ACCOUNT")
    study = summary["research"]
    require(type(study["model"]) is bool and type(study["paidCalls"]) is int and type(study["budget"]) is int
            and study["paidCalls"] == 0 and study["budget"] == BUDGET, "MORNING_BUDGET")
    seen, benchmarks = set(), {}
    legacy = series is None and legacy_balances(summary)
    ideas = [read_idea(folder, row, seen, job["spec"]["day"], benchmarks, series, legacy=legacy)
             for row in summary["rows"]]
    require(len(ideas) == job["variants"], "MORNING_VARIANTS")
    for arm in ARMS:
        group = [i for i in ideas if i["arm"] == arm]
        count = BUDGET if arm == "baseline" or study["model"] else 0
        totals = study["arms"][arm]
        require(all(type(totals[k]) is int for k in ("count", "investigate", "positive"))
                and len(group) == totals["count"] == count and
                totals["investigate"] == sum(i["verdict"] == "INVESTIGATE" for i in group)
                and totals["positive"] == sum(i["edgeBps"] > 0 for i in group), "MORNING_ARM")
        if count:
            mean = math.fsum(i["edgeBps"] for i in group) / count
            require(number(totals["meanEdge"]) and math.isclose(
                totals["meanEdge"], mean, rel_tol=1e-12, abs_tol=1e-10
            ), "MORNING_MEAN")
        else:
            require(totals["meanEdge"] is None, "MORNING_MEAN")
    synthetic = report_demo(summary, "MORNING_SOURCE")
    if series is not None:
        require(synthetic == getattr(series, "demo", False), "MORNING_SOURCE")
    return study["model"], ideas, synthetic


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


def load_snapshot(root, version):
    """Read only the pinned development release, never the latest pointer."""
    try:
        return read_dataset(root, version)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError, csv.Error) as exc:
        raise DataError("MORNING_SNAPSHOT_INPUT") from exc


def prepare(root, state_file, digest, day, demo, *, snapshot=None):
    """Rebuild the exact expected bytes without publishing or reading the clock."""
    state = json.loads(verified(state_file, digest), object_pairs_hook=unique)
    job = select(state, day)
    status = job["state"] if job else "absent"
    ideas = []
    series = None
    if snapshot is not None:
        require(status == "completed", "MORNING_SNAPSHOT_JOB")
        require(job["dataset"] == snapshot, "MORNING_SNAPSHOT_ID")
        series = load_snapshot(root, snapshot)
    if status == "completed":
        model, ideas, synthetic = read_results(root, job, series)
        demo = demo or synthetic
        status = "COMPLETE" if model else "CONTROL_ONLY"
    # Retain only the selected job. Never export unrelated data from /api/state.
    fields = ("id", "state", "attempts", "progress", "error", "dataset", "digest", "variants",
              "created", "updated")
    selected = {k: job[k] for k in fields} if job else None
    note = dict(
        schema="morning-v1", day=str(day), stateSha256=digest,
        demo=demo or state["test"] or (root / "SYNTHETIC-DEMO.txt").exists(),
        job=selected, status=status, plannedPerArm=BUDGET, paidCalls=0 if ideas else None, ideas=ideas,
    )
    body = markdown(note)
    receipt = compact(dict(note, reportSha256=sha(body)))
    folder = root / "morning" / sha(receipt)
    require(folder.resolve() == folder, "MORNING_PATH")
    return folder, note, body, receipt


def generate(root, state_file, digest, day, demo, *, snapshot=None):
    folder, note, body, receipt = prepare(root.resolve(), state_file, digest, day, demo, snapshot=snapshot)
    publish(folder, {"report.md": body, "receipt.json": receipt})
    result = dict(status=note["status"], report=str(folder / "report.md"), receipt=folder.name)
    if snapshot is not None:
        result["verifiedSnapshot"] = snapshot
    return result


def utc_clock():
    return datetime.now(timezone.utc)


def stored_receipt(root, receipt):
    folder = root / "morning" / require_id(receipt)
    note = artifact(folder, "receipt.json", receipt)
    require(note["schema"] == "morning-v1")
    report = folder / "report.md"
    require(report.resolve() == report, "MORNING_PATH")
    verified(report, note["reportSha256"])
    return note


def observation(note, receipt, observed):
    require(observed.utcoffset() == timedelta(0), "MORNING_CLOCK")
    deadline = datetime.fromisoformat(note["day"] + "T03:00:00+00:00")
    if note["job"]:
        job = note["job"]
        require(timestamp(job["created"]) <= timestamp(job["updated"]) <= observed, "MORNING_CLOCK")
    return dict(
        schema="morning-observed-v1", day=note["day"], receipt=receipt,
        status=note["status"], demo=note["demo"], observedUtc=observed.isoformat(),
        deadlineUtc=deadline.isoformat(), observedByDeadline=observed <= deadline,
    )


def observe_receipt(root, receipt):
    """Record when these bytes were verified locally, including repeat observations."""
    root = root.resolve()
    note = stored_receipt(root, receipt)
    evidence = observation(note, receipt, utc_clock())
    raw = compact(evidence)
    path = root / "morning-observations" / sha(raw) / "observed.json"
    require(path.resolve() == path, "MORNING_PATH")
    publish(path.parent, {path.name: raw})
    return dict(evidence, path=str(path), sha256=path.parent.name)


def check_night_link(root, note, key):
    """Compare the job stored by L28. The separate L28 audit verifies Windows events."""
    path = root / "reports" / "night-evidence" / require_id(key) / "night.json"
    require(path.resolve() == path, "MORNING_PATH")
    record = json.loads(verified(path, key), object_pairs_hook=unique)
    require(type(record["schema"]) is int and record["schema"] == 1
            and record["test"] is False
            and record["scope"] == ("demo" if note["demo"] else "observation"),
            "MORNING_NIGHT_SCOPE")
    job = note["job"]
    require(job is not None and job["state"] == "completed"
            and isinstance(record["job"], dict), "MORNING_NIGHT_JOB")
    fields = ("id", "dataset", "state", "attempts", "variants", "digest")
    expected = {name: job[name] for name in fields}
    expected["spec"] = dict(NIGHT, day=note["day"])
    actual = dict(record["job"])
    # Early L28 captures omitted these completion fields.
    for field in ("progress", "error"):
        if field in actual:
            expected[field] = job[field]
    for field in ("created", "updated"):
        require(timestamp(actual.pop(field), "MORNING_NIGHT_JOB") == timestamp(job[field]),
                "MORNING_NIGHT_JOB")
    require(compact(actual) == compact(expected), "MORNING_NIGHT_JOB")


def verify_observation(root, state_file, digest, day, demo, key, night_evidence=None, *, snapshot=None):
    """Verify an earlier observation against the original state without repairing any files."""
    root = root.resolve()
    path = root / "morning-observations" / require_id(key)
    evidence = artifact(path, "observed.json", key)
    folder, note, body, receipt = prepare(root, state_file, digest, day, demo, snapshot=snapshot)
    require(evidence["receipt"] == sha(receipt), "MORNING_RECEIPT")
    stored_receipt(root, folder.name)
    observed = timestamp(evidence["observedUtc"])
    expected = observation(note, folder.name, observed)
    require(compact(evidence) == compact(expected), "MORNING_OBSERVATION")
    result = dict(status=note["status"], receipt=folder.name, reportSha256=sha(body),
                  observation=dict(expected, sha256=key), verified=True)
    if snapshot is not None:
        result["verifiedSnapshot"] = snapshot
    if night_evidence is not None:
        check_night_link(root, note, night_evidence)
        result["matchingNightJob"] = night_evidence
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--snapshot-sha256", metavar="SHA256",
                        help="Replay each rule from the pinned local development dataset")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record-time", action="store_true",
                      help="Record a separate local UTC observation of the published files")
    mode.add_argument("--verify-observation", metavar="SHA256",
                      help="Read and verify a saved UTC observation without publishing any files")
    parser.add_argument("--night-evidence", metavar="SHA256",
                        help="Also match the original job captured for L28 (verification only)")
    args = parser.parse_args(argv)
    if args.night_evidence is not None and args.verify_observation is None:
        parser.error("--night-evidence requires --verify-observation")
    try:
        inputs = args.root, args.state, args.sha256, args.day, args.demo
        if args.verify_observation is not None:
            result = verify_observation(*inputs, args.verify_observation, args.night_evidence,
                                        snapshot=args.snapshot_sha256)
        else:
            result = generate(*inputs, snapshot=args.snapshot_sha256)
            if args.record_time:
                result["observation"] = observe_receipt(args.root, result["receipt"])
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
        print(str(error) if isinstance(error, DataError) else "MORNING_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result))
    if args.verify_observation is not None and not result["observation"]["observedByDeadline"]:
        return 1
    return 0 if result["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    sys.exit(main())
