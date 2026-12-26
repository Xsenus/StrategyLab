"""Assemble daily hypotheses using development data only. No model receives prices."""

from datetime import date
import os
from pathlib import Path
import random
import sys

from idea_catalog import catalog, passport
from indicators import COMBOS, FAMILIES, strategy
from verify_research import verify
from vision import DAY, SCORE, START, STOP, SYMBOLS, DataError, encode, sha

BUDGET = 3
TEST = date(2020, 1, 1)
TRAIN_END = (TEST - START).days
FIRST = (SCORE - START).days
NIGHT = dict(mode="research", symbol="ALL", family="combined", min=5, max=120, step=1)
MECHANISMS = {
    "sma": "цена удерживается выше скользящей средней",
    "momentum": "цена растёт относительно начала окна",
    "rsi": "усреднённые приросты преобладают над потерями",
    "macd": "разница быстрых и медленных средних выше сигнальной линии",
    "bollinger": "выход выше полосы подтверждает движение от средней",
    "atr": "дневной рост превышает недавний диапазон колебаний",
    "breakout": "пробой верхней границы предшествует продолжению роста",
}


def checked_replay(replay, prices, weights, tradable, start, bps):
    result = replay(prices, weights, tradable, start, bps)
    verify(prices, weights, tradable, start, bps, result[0], result[1])
    return result


def candidate(symbol, family, n):
    return dict(id=f"{symbol[:3]}-{family}-{n}", symbol=symbol, family=family, period=n)


def calibration_ideas(seed):
    rng = random.Random(seed)
    periods = (10, 15, 20, 25, 30, 40, 50, 60, 75, 90, 100, 120)
    return [candidate(s, f, rng.choice(periods)) for s in SYMBOLS for f in FAMILIES]


def candidate_pool():
    return [candidate(s, f, n) for s in SYMBOLS for f in COMBOS for n in range(5, 121)]


def calibration(series, replay, seed, progress):
    """Explicitly slice before computing any signal, benchmark or feature."""
    ideas = iter(calibration_ideas(seed))
    records = []
    for symbol in SYMBOLS:
        bars = series[symbol][:TRAIN_END]
        prices = [float(b["close"]) for b in bars]
        tradable = [b["tradable"] == "true" for b in bars]

        def run(weights, bps=10):
            return checked_replay(replay, prices, weights, tradable, FIRST, bps)

        hold = run([1] * len(bars))
        costly = run([1] * len(bars), 20)
        for family in FAMILIES:
            idea = next(ideas)
            weights = strategy(bars, family, idea["period"])
            m, _, _, daily = run(weights)
            stress = run(weights, 20)[3]
            delayed = run([0] + weights[:-1])[3]
            records.append(
                dict(
                    **idea,
                    edge=float((daily - hold[3]).mean() * 1e4),
                    stress=float((stress - costly[3]).mean() * 1e4),
                    late=float((delayed - hold[3]).mean() * 1e4),
                    dd=m["max_dd_pct"],
                    cycles=m["cycles"],
                    holdDD=hold[0]["max_dd_pct"],
                )
            )
            progress(2 + int(65 * len(records) / (len(FAMILIES) * len(SYMBOLS))))
    return records


def queued_model():
    return "STRATEGYLAB_WINDOWS_QUEUE" in os.environ or "STRATEGYLAB_MODEL_PIPE" in os.environ


def _model():
    if queued_model():
        if os.name != "nt" or os.environ.get("STRATEGYLAB_WINDOWS_QUEUE") != "1" or not os.environ.get(
            "STRATEGYLAB_MODEL_PIPE"
        ):
            raise DataError("AUDIT_MODEL_ISOLATION")
        try:
            Path(__file__).with_name("agents_lab.py").lstat()
        except FileNotFoundError:
            return None
        try:
            import model_windows
        except (ImportError, OSError, AttributeError) as exc:
            raise DataError("AUDIT_MODEL_ISOLATION") from exc
        return model_windows
    try:
        import agents_lab
    except ImportError:
        return None
    return agents_lab


def select_candidates(pool, training, seed, *, model_factory=None):
    model = _model() if model_factory is None else model_factory()
    if model is None:
        # Keep the offline control arm alive, never label it as a model run.
        picks = random.Random(seed).sample(pool, BUDGET)
        return [
            dict(
                id=p["id"],
                arm="baseline",
                prediction=None,
                rationale="Контрольная выборка. Исследователь недоступен.",
            )
            for p in picks
        ], False
    # Both schemas contain only scalar fields. Never share mutable rows with
    # the planner's execution catalog or the stored calibration evidence.
    available = {x["id"] for x in pool}
    options = [dict(row) for row in pool]
    calibration_rows = [dict(row) for row in training]
    picks = model.propose(options, calibration_rows, seed, BUDGET)
    if options != pool or calibration_rows != training:
        raise DataError("PROPOSAL_INPUT_CHANGED")
    if type(picks) is not list or len(picks) != 2 * BUDGET:
        raise DataError("PROPOSAL_BUDGET")
    used = set()
    for item in picks:
        if (
            type(item) is not dict
            or set(item) != {"id", "arm", "prediction", "rationale"}
            or type(item["id"]) is not str
            or item["id"] not in available
            or item["id"] in used
            or type(item["arm"]) is not str
            or item["arm"] not in ("baseline", "researcher")
            or type(item["rationale"]) is not str
            or len(item["rationale"]) > 1024
            or not item["rationale"].strip()
            or any(0xD800 <= ord(ch) <= 0xDFFF for ch in item["rationale"])
            or (item["arm"] == "baseline" and item["prediction"] is not None)
            or (
                item["arm"] == "researcher"
                and (
                    type(item["prediction"]) not in (int, float)
                    or not abs(item["prediction"]) <= sys.float_info.max
                )
            )
        ):
            raise DataError("INVALID_PROPOSAL")
        used.add(item["id"])
    if sum(p["arm"] == "baseline" for p in picks) != BUDGET:
        raise DataError("UNBALANCED")
    return [dict(item) for item in picks], True


def plan_night(series, spec, previous, replay, progress, *, dataset, model_factory=None, demo=False):
    if set(series) != set(SYMBOLS) or any(len(bars) != TRAIN_END for bars in series.values()):
        raise DataError("AUDIT_TRAINING_LEAK")
    if set(spec) != set(NIGHT) | {"day"} or spec != {**NIGHT, "day": spec["day"]}:
        raise DataError("RESEARCH_SPEC")
    day = date.fromisoformat(spec["day"])
    if day.isoformat() != spec["day"]:
        raise DataError("RESEARCH_DATE")
    seed = day.toordinal()
    sources = catalog(dataset, TEST)
    catalog_id = sha(encode(sources))
    training = calibration(series, replay, seed, progress)
    used = set(previous) | {x["id"] for x in training}
    pool = candidate_pool()
    available = {p["id"]: p for p in pool if p["id"] not in used}
    if len(available) < 2 * BUDGET:
        raise DataError("POOL_EXHAUSTED")
    picks, online = select_candidates(list(available.values()), training, seed, model_factory=model_factory)
    jobs, book = [], {}
    for pick in picks:
        c = available[pick["id"]]
        jobs.append((c["symbol"], c["family"], c["period"], True))
        mechanism = " и ".join(MECHANISMS[k] for k in c["family"].split("-and-"))
        book[c["id"]] = dict(
            **pick,
            hypothesis="Проверяем продолжение роста, когда " + mechanism + ".",
            falsifier="Сравнить с удержанием при двойных расходах и дополнительной задержке.",
            source=("DEMO · indicators.py · 2019" if demo else "StrategyLab · indicators.py · Binance Vision (2019)"),
            day=spec["day"],
            passport=passport(c, spec["day"], catalog_id),
        )
    return (
        jobs,
        book,
        dict(
            seed=seed,
            catalog=sources,
            training=training,
            trainingYear=2019,
            critiqueYear=2020,
            available=len(available),
            excluded=len(pool) - len(available),
            previous=sorted(set(previous)),
            model=online,
            budget=BUDGET,
            paidCalls=0,
        ),
    )


def review(row, daily, seed, *, model_factory=None):
    model = _model() if model_factory is None else model_factory()
    if model is None:
        return {"verdict": "INSUFFICIENT", "reasons": ["Модуль критика недоступен."]}
    result = model.critique(dict(row), daily.tolist(), seed)
    if (
        result.get("verdict") not in ("INSUFFICIENT", "REJECT", "INVESTIGATE")
        or not isinstance(result.get("reasons"), list)
        or not all(isinstance(x, str) for x in result["reasons"])
    ):
        raise DataError("INVALID_CRITIQUE")
    return result


def leakage_note():
    return dict(
        trainingThrough=str(TEST - DAY), diagnosticDays=(STOP - TEST).days,
        signalCheck="prefix-replay", independentPeriod=False,
        warning="Повторная диагностика на 2020 годе. Подбор по этим выводам "
        "переносит информацию о проверочном годе в выбор следующей идеи.",
    )


def compare_arms(rows):
    totals = {}
    for name in ("researcher", "baseline"):
        arm = [r for r in rows if r["proposal"]["arm"] == name]
        totals[name] = dict(
            count=len(arm),
            positive=sum(r["edge"] > 0 for r in arm),
            meanEdge=sum(r["edge"] for r in arm) / len(arm) if arm else None,
            investigate=sum(r["status"] == "INVESTIGATE" for r in arm),
        )
    return totals
