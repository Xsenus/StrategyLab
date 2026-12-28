"""Bounded offline planning. The decoder may only select predefined options."""

from contextlib import ExitStack, contextmanager
import json

import language_model as lm
from search_checkpoint import compact
from vision import sha

BUDGETS = {"wide": (36, 2), "balanced": (24, 3), "deep": (18, 4)}
GOALS = {
    "stability": "Устойчивость в слабом квартиле",
    "costs": "Доходность при двойных издержках",
    "risk": "Минимальная просадка",
}
REASONS = {
    "coverage": "Расширить стартовый набор правил",
    "diversity": "Сравнить семейства при равном бюджете",
    "refine": "Проверить больше поколений потомков",
}
ISSUES = {
    "idle": "Недостаточно завершённых циклов",
    "fragile": "Прибыль исчезает при росте издержек",
    "highRisk": "Просадка выше лимита",
    "losses": "Отрицательный или нулевой результат",
    "test": "Нет устойчивой прибыли во всех трёх проверках",
    "monitor": "Продолжить наблюдение на новых данных",
}
FIXES = {
    "idle": "Расширить набор стартовых правил",
    "fragile": "Сравнить варианты при удвоенных издержках",
    "highRisk": "Предпочесть меньшую просадку",
    "losses": "Усилить проверку худшего отрезка",
    "test": "Проверить устойчивость на следующем независимом отрезке",
    "monitor": "Сверить сигналы с виртуальными исполнениями",
}
NEXT = {
    "idle": ("wide", "stability"),
    "fragile": ("balanced", "costs"),
    "highRisk": ("deep", "risk"),
    "losses": ("wide", "stability"),
    "test": ("balanced", "stability"),
    "monitor": ("deep", "costs"),
}


@contextmanager
def advisor(assets, enabled):
    with ExitStack() as stack:
        complete = None
        if enabled:
            try:
                complete = stack.enter_context(lm.offline(assets))
            except (ValueError, OSError, TimeoutError):
                pass
        yield complete


def choose(complete, task, menu, seed, fallback):
    if fallback not in menu:
        raise ValueError("DIRECTOR_FALLBACK")
    prompt = lm.chat(
        "Ты директор исследовательской лаборатории. Выбери один вариант из списка. Не давай финансовых рекомендаций.",
        task + "\nВерни только один код. Варианты — " + ", ".join(menu),
    )
    grammar = "root ::= " + " | ".join(lm.literal(k) for k in menu) + "\n"
    choice = None
    if complete:
        try:
            reply = complete(prompt, grammar, seed)
            if type(reply) is str and reply in menu:
                choice = reply
        except (ValueError, OSError, TimeoutError):
            pass
    return dict(
        choice=choice or fallback,
        mode="model" if choice else "fallback",
        promptHash=sha(compact([prompt, grammar, seed])),
        options=list(menu),
    )


def planning(complete, previous, seed):
    diagnosis = previous["review"]["choice"] if previous else None
    default = NEXT[diagnosis] if diagnosis else ("balanced", "stability")
    evidence = dict(
        previousProblem=diagnosis,
        previousSummary=previous["study"]["summary"] if previous else {},
        preferred=default,
    )
    menu = [a + "_" + b for a in BUDGETS for b in GOALS]
    task = (
        "Спланируй серию NSGA-II на 72 проверки в каждом окне. "
        "wide — больше разных стартовых правил, deep — больше поколений, balanced — баланс. "
        "После подчёркивания укажи цель отбора из фронта. costs — двойные издержки, stability — худшая из четырёх частей, risk — просадка. "
        "Данные предыдущего дня и рекомендуемый профиль "
        + json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    )
    item = choose(complete, task, menu, seed, "_".join(default))
    profile, goal = item["choice"].split("_")
    size, gens = BUDGETS[profile]
    return dict(
        **item,
        objective=goal,
        goal=GOALS[goal],
        population=size,
        generations=gens,
        seed=seed,
        profile=profile,
        focus=REASONS[
            dict(wide="coverage", balanced="diversity", deep="refine")[profile]
        ],
        previousIssue=diagnosis,
        paidCalls=0,
        model=lm.MODEL if item["mode"] == "model" else None,
    )


def review(complete, summary, seed):
    # Do not let a single atypical trial drive tomorrow's entire research plan.
    issues = [
        k
        for k in ("idle", "fragile", "highRisk", "losses")
        if summary[k] * 20 >= summary["trials"] and summary[k] > 0
    ]
    if summary["robust"] < 3:
        issues.append("test")
    if not issues:
        issues = ["monitor"]
    evidence = {k: ISSUES[k] for k in issues}
    task = (
        "Выбери важнейшую проблему следующего дня из фактически обнаруженных. "
        "trials — всего попыток, active — проверок со сделками из трёх, robust — прибыльных при двойных расходах из трёх. "
        + json.dumps([summary, evidence], ensure_ascii=False, sort_keys=True)
    )
    fallback = max(issues, key=lambda k: summary.get(k, 0))
    decision = choose(complete, task, issues, seed + 100, fallback)
    issue = decision["choice"]
    return dict(
        **decision,
        problem=ISSUES[issue],
        action=FIXES[issue],
        suggested=list(NEXT[issue]),
    )
