"""One immutable report per UTC date. Research and paper trading only."""

import argparse
from datetime import UTC, date, datetime
import json
from pathlib import Path
import sys
import time

from dataset import _release_parents, bounded_bytes, publish, require_id
import director_ai as ai
import director_history as history
import director_lab as lab
import director_paper as paper
from fleet import code_hash
from fleet_quotes import QuoteError
from history import default_root
from language_lab import locked
from search_checkpoint import compact
from vision import replace, sha

VERSION = "director-v1"
LIMIT = 8 * 1024 * 1024
SOURCES = (
    "director",
    "director_ai",
    "director_history",
    "director_lab",
    "director_nsga",
    "director_rules",
    "director_paper",
    "fleet_basket",
    "fleet_quotes",
    "language_model",
    "search_checkpoint",
    "dataset",
    "vision",
)


def valid_day(s):
    if date.fromisoformat(s).isoformat() != s:
        raise ValueError("DIRECTOR_DATE")
    return s


def stamp():
    return datetime.now(UTC).date().isoformat()


def code():
    return {k: code_hash(k) for k in SOURCES}


def read(root, day):
    path = root / "director" / "reports" / valid_day(day)
    raw = bounded_bytes(path / "report.json", LIMIT, "DIRECTOR_REPORT")
    digest = require_id(
        bounded_bytes(path / "sha256", 64, "DIRECTOR_HASH").decode("ascii")
    )
    r = json.loads(raw)
    if sha(raw) != digest or r["day"] != day or r["schema"] != VERSION:
        raise ValueError("DIRECTOR_HASH")
    return r, digest


def prior(root, day):
    folder = root / "director" / "reports"
    days = (
        sorted(d.name for d in folder.iterdir() if d.name[:1].isdigit() and d.is_dir())
        if folder.exists()
        else []
    )
    if days and days[-1] > day:
        raise ValueError("DIRECTOR_CLOCK")
    before = [d for d in days if d < day]
    if before:
        previous, key = read(root, before[-1])
        if previous["code"] != code():
            raise ValueError("DIRECTOR_VERSION")
        return previous, key
    return None, None


def load_plan(folder, day, digest, context, seed, prev, complete):
    path = folder / "plans" / day
    if not path.exists():
        plan = ai.planning(complete, prev, seed)
        raw = compact(dict(day=day, context=context, snapshot=digest, plan=plan))
        publish(path, {"plan.json": raw, "sha256": sha(raw).encode()})
    raw = bounded_bytes(path / "plan.json", 128 * 1024, "DIRECTOR_PLAN")
    if sha(raw).encode() != bounded_bytes(path / "sha256", 64, "DIRECTOR_PLAN"):
        raise ValueError("DIRECTOR_PLAN")
    plan = json.loads(raw)["plan"]
    expected = ai.planning(repeat(plan), prev, seed)
    if raw != compact(dict(day=day, context=context, snapshot=digest, plan=expected)):
        raise ValueError("DIRECTOR_PLAN")
    return plan


def repeat(item):
    if item["mode"] == "model":
        return lambda *_: item["choice"]
    return None


def build(root, day, digest, previous, prev_hash, plan, batch, complete):
    result = lab.study(history.load(root, digest), plan)
    account = paper.advance(
        previous["paper"] if previous else None,
        batch,
        result["windows"][-1]["front"],
        day,
    )
    review = ai.review(complete, result["summary"], plan["seed"])
    return dict(
        schema=VERSION,
        day=day,
        snapshot=digest,
        previous=prev_hash,
        previousDay=previous["day"] if previous else None,
        plan=plan,
        review=review,
        study=result,
        paper=account,
        batch=batch,
        code=code(),
        model=ai.lm.MODEL,
        modelSha=ai.lm.GGUF_SHA,
        runtime=ai.lm.ENGINE,
        runtimeSha=ai.lm.ZIP_SHA,
    )


def brief(report):
    plan, study, account = report["plan"], report["study"], report["paper"]
    m = study["summary"]

    def engine(item):
        return report["model"] if item["mode"] == "model" else "Резервный алгоритм"

    active = account["pool"].get(account["active"])
    results = []
    for window in study["windows"][:-1]:
        test = window["test"]
        metric = test["strategy"]
        outcome = (
            f"{metric['netPct']:+.2f}% / {metric['stressPct']:+.2f}%"
            if metric and metric["fills"]
            else "Без сделок"
        )
        results.append(
            f"| {test['first']} — {test['last']} | {outcome} | {test['equal']['netPct']:+.2f}% |"
        )
    return "\n".join(
        [
            f"# StrategyLab · отчёт за {report['day']} UTC",
            "",
            f"{engine(plan)}. {plan['focus']}. {plan['goal']}.",
            f"В каждом из четырёх окон {plan['population']} правил × {plan['generations']} поколений. Всего {m['trials']} проверок.",
            "",
            "| Проверка | Обычные / двойные расходы | Равные доли |",
            "| --- | ---: | ---: |",
            *results,
            "",
            f"Из трёх проверок со сделками — {m['active']}, прибыльных — {m['profitable']}, прибыльных при двойных расходах — {m['robust']}.",
            f"Вариантов с недостаточным числом циклов — {m['idle']}. Прибыль исчезла при росте расходов у {m['fragile']}. Выше лимита просадки — {m['highRisk']}.",
            "",
            f"Разбор · {engine(report['review'])}. {report['review']['problem']}. {report['review']['action']}.",
            "",
            f"Виртуальный счёт на {account['last']} · {account['account']['equity']:.2f} USDT. Шагов {account['steps']}. Исполнений {account['account']['fills']}.",
            active["name"] if active else "Цель — остаться в USDT.",
            f"В резерве {len(account['pool']) - int(bool(active))} правил. Смен после старта — {sum(d['old'] is not None for d in account['decisions'])}.",
            "",
            "Периоды разработки пересекаются между выпусками. Будущая доходность неизвестна. Все операции виртуальные.",
            f"Снимок истории · {report['snapshot']}",
            "",
        ]
    ).encode("utf-8")


def run(root, *, enabled=True):
    folder = root / "director"
    _release_parents(folder / "writer.lock", create=True)
    with locked(folder):
        day = stamp()
        dest = folder / "reports" / day
        if dest.exists():
            return read(root, day)
        prev, prev_hash = prior(root, day)
        digest = history.sync(root)
        retry = folder / "retry"
        if (
            retry.exists()
            and int(bounded_bytes(retry, 32, "DIRECTOR_RETRY")) > time.time()
        ):
            raise ValueError("DIRECTOR_RETRY")
        try:
            batch = paper.fetch(day, prev["paper"] if prev else None)
        except QuoteError as exc:
            if exc.retry_after:
                replace(retry, str(int(time.time()) + exc.retry_after + 1).encode())
            raise
        seed = date.fromisoformat(day).toordinal()
        pin = sha(compact([code(), prev_hash]))
        with ai.advisor(root / "language-assets", enabled) as complete:
            plan = load_plan(folder, day, digest, pin, seed, prev, complete)
            report = build(root, day, digest, prev, prev_hash, plan, batch, complete)
        raw = compact(report)
        if (
            stamp() != day
            or len(raw) > LIMIT
            or report["code"] != code()
            or pin != sha(compact([report["code"], prev_hash]))
        ):
            raise ValueError("DIRECTOR_BOUNDARY")
        key = sha(raw)
        publish(
            dest,
            {"report.json": raw, "sha256": key.encode(), "brief.md": brief(report)},
        )
        return report, key


def verify(root, day):
    report, key = read(root, day)
    if report["code"] != code():
        raise ValueError("DIRECTOR_VERSION")
    earlier = sorted(
        p.name
        for p in (root / "director" / "reports").iterdir()
        if p.is_dir() and p.name[:1].isdigit() and p.name < day
    )
    previous = None
    prev_hash = None
    for name in earlier:
        item, current = read(root, name)
        if item["previous"] != prev_hash:
            raise ValueError("DIRECTOR_CHAIN")
        previous, prev_hash = item, current
    seed = date.fromisoformat(day).toordinal()
    plan = ai.planning(repeat(report["plan"]), previous, seed)
    expected = build(
        root,
        day,
        report["snapshot"],
        previous,
        prev_hash,
        plan,
        report["batch"],
        repeat(report["review"]),
    )
    raw = compact(
        dict(
            day=day,
            context=sha(compact([code(), prev_hash])),
            snapshot=report["snapshot"],
            plan=plan,
        )
    )
    stored = root / "director" / "plans" / day
    if (
        sha(compact(expected)) != key
        or bounded_bytes(stored / "plan.json", 128 * 1024, "DIRECTOR_PLAN") != raw
        or bounded_bytes(stored / "sha256", 64, "DIRECTOR_PLAN") != sha(raw).encode()
        or bounded_bytes(
            root / "director" / "reports" / day / "brief.md",
            128 * 1024,
            "DIRECTOR_BRIEF",
        )
        != brief(expected)
    ):
        raise ValueError("DIRECTOR_REPLAY")
    return key


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("run").add_argument("--no-model", action="store_true")
    commands.add_parser("verify").add_argument("day")
    args = cli.parse_args()
    try:
        root = args.root or default_root()
        if args.command == "verify":
            print("DIRECTOR_VERIFIED", verify(root, args.day))
        else:
            result, digest = run(root, enabled=not args.no_model)
            print(
                "DIRECTOR_COMPLETED",
                result["day"],
                digest,
                result["plan"]["mode"],
                result["review"]["mode"],
            )
        return 0
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        OSError,
        RuntimeError,
        RecursionError,
    ) as exc:
        print("DIRECTOR_FAILED", type(exc).__name__, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
