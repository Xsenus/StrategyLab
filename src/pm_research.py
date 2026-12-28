"""Genetic search, bounded local language decisions and experiment memory."""

import json
import random
import numpy as np

import director_ai as ai
import pm_book as book
import pm_gp as gp
import pm_stats as stats
from search_checkpoint import compact
from vision import sha

MODES = ("trend", "defense", "reversal", "volume")
OPS = ("mean", "sub", "min", "max", "mul")
LEAVES = (
    "mom5",
    "mom20",
    "mom60",
    "trend20",
    "trend50",
    "vol10",
    "vol30",
    "liquidity20",
    "flow5",
    "draw20",
)


def key(tree):
    return sha(compact(gp.canonical(tree)))


def family(tree):
    return tree[0] if isinstance(tree, list) else "leaf"


def recall(previous):
    """Only training outcomes influence generation. Never feed test PnL back as fitness."""
    history = previous["memory"]["sessions"] if previous else []
    banned = {}
    ratings = {}
    champions = {}
    for session in history:
        for tree in session["failures"]:
            banned[key(tree)] = tree
        for name, pair in session["groups"].items():
            count, wins = ratings.setdefault(name, [0, 0])
            ratings[name] = [count + pair[0], wins + pair[1]]
    for item in history[::-1]:
        for tree in item["parents"]:
            if key(tree) not in banned:
                champions[key(tree)] = tree
    return list(banned.values()), ratings, list(champions.values())[:3]


def remember(previous, day, rows):
    groups = {}
    rejected = []
    for row in rows:
        count = groups.setdefault(family(row["tree"]), [0, 0])
        count[0] += 1
        if row["fit"] > 0:
            count[1] += 1
        else:
            rejected.append(row["tree"])
    leading = sorted(rows, key=lambda r: -r["fit"])
    parents = [r["tree"] for r in leading[:3] if r["fit"] > 0]
    current = dict(day=day, failures=rejected, groups=groups, parents=parents)
    past = previous["memory"] if previous else dict(sessions=[], attempts=0, days=0)
    return dict(
        sessions=(past["sessions"] + [current])[-7:],
        attempts=past["attempts"] + len(rows),
        days=past["days"] + 1,
    )


def proposal(complete, ratings, seed):
    """Generate three expressions with a finite grammar. No model output becomes code."""
    literal = ai.lm.literal

    def terms(words):
        return " | ".join(literal(literal(s)) for s in words)

    grammar = (
        'root ::= "[" pair "," pair "," pair "]"\n'
        'pair ::= "[" op "," atom "," atom "]"\n'
        'atom ::= leaf | "[" op "," leaf "," leaf "]" | "[" "\\"neg\\"" "," leaf "]"\n'
        f"op ::= {terms(OPS)}\nleaf ::= {terms(LEAVES)}\n"
    )
    prompt = ai.lm.chat(
        "Ты конструируешь три различные формулы ранжирования криптовалют. Верни только JSON.",
        "Выбери сочетания моментов mom5, mom20, mom60, тренда trend20, trend50, риска vol10, vol30, оборота liquidity20, flow5 и близости к максимуму draw20. "
        "Операции mean, sub, min, max, mul и neg. Чем выше результат, тем больше приоритет. "
        "История обучения по операциям, число попыток и число удач "
        + json.dumps(ratings, sort_keys=True),
    )
    expressions = None
    if complete:
        try:
            values = json.loads(complete(prompt, grammar, seed))
            if isinstance(values, list) and len(values) == 3:
                for t in values:
                    gp.validate(t)
                    if not isinstance(t, list) or t[0] not in OPS:
                        raise ValueError("PM_FORMULA")
                expressions = values
        except (TypeError, ValueError, OSError, TimeoutError, RecursionError):
            pass
    return dict(
        mode="model" if expressions else "fallback",
        raw=expressions,
        promptHash=sha(compact([prompt, grammar, seed])),
    )


def plan(previous, seed, complete):
    banned, ratings, parents = recall(previous)
    request = proposal(complete, ratings, seed)
    forbidden = {key(t) for t in banned}
    seeds = {}
    for tree in (request["raw"] or []) + parents:
        c = gp.canonical(tree)
        if key(c) not in forbidden and gp.viable(c):
            seeds[key(c)] = c
    used = len({key(t) for t in request["raw"] or []}.intersection(seeds))
    rng = random.Random(seed + 19)
    for _ in range(120):
        if len(seeds) >= 12:
            break
        tree = gp.canonical(gp.generate(rng, MODES[_ % len(MODES)]))
        if key(tree) not in forbidden and gp.viable(tree):
            seeds[key(tree)] = tree
    return dict(
        **request,
        starters=list(seeds.values()),
        used=used,
        excluded=len(forbidden),
        ratings=ratings,
        parents=len(parents),
        seed=seed,
    )


def search(tape, previous, request):
    cut = tape.cut
    bank = gp.features(tape.close[:cut], tape.volume[:cut])
    ratings = request["ratings"]
    trained = {}

    def evaluate(tree):
        signals = tape.signals(gp.score(bank, tree))
        base, _ = book.simulate(tape, signals, book.WARMUP + 1, cut)
        stress, path = book.simulate(tape, signals, book.WARMUP + 1, cut, 2 * book.COST)
        worst = min(float(np.prod(1 + x) - 1) * 100 for x in np.array_split(path, 4))
        fit = stress["netPct"] - 0.6 * stress["ddPct"] + 0.4 * min(0.0, worst)
        if stress["fills"] < 10 or not signals[-30:].any():
            fit = -1000.0
        n, wins = ratings.get(family(tree), (0, 0))
        bonus = 4 * ((wins + 1) / (n + 2) - 0.5)
        trained[key(tree)] = dict(
            fit=fit, bonus=bonus, train=base, trainStress=stress["netPct"]
        )
        return fit + bonus

    trees = gp.evolve(
        evaluate,
        request["seed"],
        request["starters"],
        population=16,
        generations=3,
        exclude=recall(previous)[0],
    )
    if len(trees) != 48 or len({key(t) for t in trees}) != 48:
        raise ValueError("PM_POPULATION")
    return [
        dict(key=key(t), tree=t, name=gp.describe(t), **trained[key(t)]) for t in trees
    ]


def validate(tape, rows, seed):
    """Evaluate all trained formulas, including losers, on the same unseen suffix."""
    bank = gp.features(tape.close, tape.volume)
    paths = {}
    targets = {}
    n = len(tape.dates)
    base, benchmark = book.simulate(tape, None, tape.cut, n)
    for row in rows:
        k = row["key"]
        target = tape.signals(gp.score(bank, row["tree"]))
        metrics, paths[k] = book.simulate(tape, target, tape.cut, n)
        stress, _ = book.simulate(tape, target, tape.cut, n, 2 * book.COST)
        row.update(test=metrics, stressPct=stress["netPct"])
        targets[k] = target
    info = stats.assess(
        [paths[r["key"]].tolist() for r in rows], benchmark.tolist(), seed + 71
    )
    for row, mc in zip(rows, info.pop("rows"), strict=True):
        test = row["test"]
        active = test["fills"] >= 10 and float(np.std(paths[row["key"]])) > 1e-10
        research = active and row["train"]["fills"] >= 10 and test["ddPct"] <= 30
        gates = dict(
            activity=active,
            training=row["fit"] > 0,
            stress=row["stressPct"] > 0,
            drawdown=test["ddPct"] <= 20,
            loss=mc["lossProb"] <= 0.35,
            cash=mc["pCashAdj"] <= 0.05,
            benchmark=mc["pExcessAdj"] <= 0.05,
        )
        row.update(
            mc=mc,
            failed=[k for k, v in gates.items() if not v],
            passed=all(gates.values()),
            research=research,
        )
    rows.sort(
        key=lambda r: (
            not r["passed"],
            not r["research"],
            r["mc"]["pExcessAdj"],
            -r["stressPct"],
            r["test"]["ddPct"],
            r["key"],
        )
    )
    return (
        dict(
            **info,
            benchmark=base,
            trainFirst=tape.dates[book.WARMUP + 1],
            trainLast=tape.dates[tape.cut - 1],
            first=tape.dates[tape.cut],
            last=tape.dates[-1],
            passed=sum(r["passed"] for r in rows),
            profitable=sum(r["stressPct"] > 0 for r in rows),
        ),
        paths,
        targets,
    )


def decide(complete, regime, summary, rows, account, seed):
    overview = dict(
        regime=regime["code"],
        breadth=round(regime["breadth"], 3),
        volPct=round(regime["volPct"], 2),
        passed=summary["passed"],
        positiveStress=summary["profitable"],
        drawdown=round(account["drawdownPct"], 2),
        ceiling=regime["ceiling"],
        stopped=account["stopped"],
        lossProb=[round(r["mc"]["lossProb"], 3) for r in rows[:5]],
    )
    limits = (
        ["cash"]
        if account["stopped"]
        else [
            k
            for k, v in dict(cautious=0.25, balanced=0.5, broad=0.75, cash=0).items()
            if v <= regime["ceiling"]
        ]
    )
    menu = [limit + "_" + style for limit in limits for style in ("risk", "drawdown")]
    prompt = (
        "Выбери максимальную долю виртуального капитала для прошедших фильтр стратегий с учётом режима, ширины роста рынка и риска. "
        "cash — 0%, cautious — 25%, balanced — 50%, broad — 75%. Без допуска основной счёт остаётся в деньгах. "
        "Выбери также правило диверсификации для обоих счетов. risk — обратная волатильность, drawdown — сначала минимальная просадка, равные доли. "
        "Учитывай просадку и долю убыточных сценариев. "
        + json.dumps(overview, sort_keys=True)
    )
    # Unavailable inference => no increase in risk, target cash.
    selection = ai.choose(complete, prompt, menu, seed + 151, "cash_risk")
    policy, style = selection["choice"].split("_")
    return dict(**selection, context=overview, policy=policy, style=style)
