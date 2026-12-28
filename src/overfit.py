"""Development-only screening on a whole, preselected family of hypotheses."""

import math
import re

import numpy as np

from search import maxima
from vision import DataError

FIELDS = {"id", "train", "test", "neighbors", "cycles"}
QUARTERS = ((0, 91), (91, 182), (182, 274), (274, 366))  # leap year 2020
BLOCK_DAYS = 14
RESAMPLES = 1999


def _series(values, days):
    if (
        type(values) is not list
        or len(values) != days
        or any(type(x) not in (int, float) or not abs(x) <= 1e12 for x in values)
    ):
        raise DataError("INVALID_OVERFIT_SERIES")


def _validate(cases, seed):
    if type(seed) is not int or not 0 <= seed < 2**128:
        raise DataError("INVALID_OVERFIT_SEED")
    if type(cases) is not list or not 1 <= len(cases) <= 160:
        raise DataError("INVALID_OVERFIT_FAMILY")
    seen = set()
    for case in cases:
        if (
            type(case) is not dict
            or case.keys() != FIELDS
            or type(case["id"]) is not str
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", case["id"])
            or case["id"] in seen
            or type(case["cycles"]) is not int
            or not 0 <= case["cycles"] <= 183
            or type(case["neighbors"]) is not list
            or len(case["neighbors"]) != 2
        ):
            raise DataError("INVALID_OVERFIT_CASE")
        seen.add(case["id"])
        _series(case["train"], 365)
        _series(case["test"], 366)
        for neighbor in case["neighbors"]:
            _series(neighbor, 366)


def _mean(values):
    return math.fsum(values) / len(values)


def _screen(case, null_maxima, size):
    train = _mean(case["train"])
    test = _mean(case["test"])
    quarters = [_mean(case["test"][a:b]) for a, b in QUARTERS]
    wins = sum(q > 0 for q in quarters)
    neighbors = [_mean(values) for values in case["neighbors"]]
    adjusted = (1 + np.count_nonzero(null_maxima >= test)) / (1 + RESAMPLES)

    reasons = []
    insufficient = case["cycles"] < 10
    if insufficient:
        reasons.append("В 2020 году завершено меньше 10 циклов покупки и продажи.")
    if train <= 0:
        reasons.append("В 2019 году нет преимущества над удержанием.")
    if test <= 0:
        reasons.append("В 2020 году нет преимущества над удержанием.")
    elif test < train / 2:
        reasons.append(
            "В 2020 году сохранилось меньше половины преимущества 2019 года."
        )
    if wins < 3:
        reasons.append("Преимущество есть менее чем в трёх кварталах 2020 года.")
    if min(neighbors) <= 0:
        reasons.append("Хотя бы одно соседнее окно не превосходит удержание.")
    if adjusted > 0.05:
        reasons.append("После поправки на перебор значение p превышает 0,05.")

    verdict = "INSUFFICIENT" if insufficient else "RISK" if reasons else "PASS"
    if not reasons:
        reasons.append("Фильтры пройдены. Нужна отдельная проверка на новых данных.")
    return dict(
        verdict=verdict,
        reasons=reasons,
        trainBps=train,
        testBps=test,
        dropBps=train - test,
        quartersBps=quarters,
        positiveQuarters=wins,
        neighborBps=neighbors,
        worstNeighborBps=min(neighbors),
        adjustedP=adjusted,
        familySize=size,
    )


def diagnose(cases, seed):
    """Screen a frozen batch including controls. All series are daily excess bps.

    Freeze identities and both neighbors before examining 2020. A missing or
    invalid series rejects the whole batch, never a convenient subset of it.
    """
    _validate(cases, seed)
    # Center every 2020 path separately and draw the same days for every path.
    # Keep low-activity candidates and both neighbors in the correction, too.
    paths = [values for c in cases for values in (c["test"], *c["neighbors"])]
    null_maxima = maxima(np.column_stack(paths), BLOCK_DAYS, RESAMPLES, seed)
    return {c["id"]: _screen(c, null_maxima, len(paths)) for c in cases}
