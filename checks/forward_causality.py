"""Offline look-ahead probes for frozen Forward rules at walk-forward boundaries."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import product
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import forward_evolution as ev  # noqa: E402
from forward_exits import simulate  # noqa: E402
import team_ml  # noqa: E402

SEED = 71231
HISTORY, HOURS = 168, 12
FIRST, BLOCK, ROWS = 180, 360, 924
CUTS = (180, 539, 540, 541, 899, 900, 901)
MODELS = ("cat", "light", "mean")


class Violation(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise Violation(code)


def candles():
    """Synthetic hourly OHLCV with persistent runs of both directions."""
    rng = np.random.default_rng(SEED)
    n = HISTORY + HOURS * ROWS
    regimes = np.cumprod(rng.choice([-1, 1], n // HOURS, p=[0.22, 0.78]))
    returns = 0.001 * np.repeat(regimes, HOURS) + rng.normal(0, 0.003, n)
    price = 100 * np.exp(np.r_[0.0, np.cumsum(returns)])
    opened, closed = price[:-1], price[1:]
    return dict(
        time=int(datetime(2001, 1, 1, tzinfo=UTC).timestamp()) + np.arange(n) * 3600,
        open=opened.copy(), close=closed.copy(),
        high=np.maximum(opened, closed) * rng.uniform(1.001, 1.005, n),
        low=np.minimum(opened, closed) * rng.uniform(0.995, 0.999, n),
        volume=rng.uniform(1, 100, n),
    )


def shock(bars, index):
    """Reverse all future price moves and remove liquidity at the tested open."""
    result = {k: v.copy() for k, v in bars.items()}
    pivot = 1.5 * bars["open"][index] ** 2
    for name, source in zip(("open", "close", "high", "low"), ("open", "close", "low", "high")):
        result[name][index:] = pivot / bars[source][index:]
    result["volume"][index:] *= 5
    result["volume"][index] = 0
    return result


def _scores(libs, x, y, future, seed):
    """Row-local test doubles only for the two uncalibrated model outputs."""
    bias = float(y.mean()) - 0.5
    return {
        model: 0.5 + 0.2 * np.tanh(future[:, col].astype(float) - x[:, col].mean() + bias)
        for col, model in ((0, "cat"), (2, "light"))
    }


@contextmanager
def _engine(boosters):
    if boosters:
        yield
        return
    # In this standalone check the actual splitting, calibration and ensemble
    # still run. No patches are applied in the optional native mode.
    libraries = (SimpleNamespace(__version__="synthetic"),) * 2
    with (
        patch.object(team_ml, "_libraries", return_value=libraries),
        patch.object(team_ml, "_train", _scores),
    ):
        yield


def _calendar(folds, rows):
    starts = range(FIRST, rows, BLOCK)
    require(len(folds) == len(starts), "FOLD_COUNT")
    for start, fold in zip(starts, folds):
        stop = min(rows, start + BLOCK)
        calibration_end = start - 1
        fit_end = calibration_end - min(180, calibration_end // 5) - 1
        expected = dict(start=start, stop=stop, fitStop=fit_end,
                        calibrationStart=fit_end + 1, calibrationStop=calibration_end,
                        purged=[fit_end, calibration_end], mode="models")
        for key, value in expected.items():
            require(fold[key] == value, f"FOLD_{key}@{start}")


@dataclass
class Trace:
    x: np.ndarray
    y: np.ndarray
    folds: list
    decisions: dict
    outcomes: dict


def _trajectory(bars, signal, gene):
    indices = signal["indices"]
    executable = signal["mask"] & (bars["volume"][indices] > 0)
    trades = simulate(
        bars, indices[executable], signal["atr"][executable],
        gene["side"], gene["stop"], gene["take"], gene["trail"], gene["hold"],
    )
    result = {"filled": executable}
    for key, values in trades.items():
        result[key] = np.zeros(len(indices), dtype=values.dtype)
        result[key][executable] = values
    result["equity"] = np.cumprod(1 + result["net"])
    return result


def trace(bars):
    inputs = {}
    prediction = None

    def capture(x, y, first, block, seed):
        nonlocal prediction
        require((first, block, seed) == (FIRST, BLOCK, SEED), "PREDICT_SETTINGS")
        if prediction is None:
            inputs.update(x=x.copy(), y=y.copy())
            prediction = team_ml.predict(x, y, first, block, seed)
            inputs["folds"] = prediction["folds"]
        else:
            # Frozen rules evaluate the same calendar. Share the forecast
            # only after checking identical features and labels.
            _equal(inputs["x"], x, "REUSED_FEATURE")
            _equal(inputs["y"], y, "REUSED_LABEL")
        return prediction

    prepared = ev._prepare(bars, capture, SEED)
    starts = np.arange(HISTORY, len(bars["time"]) - HOURS + 1, HOURS)
    _calendar(inputs["folds"], len(starts))
    labels = bars["close"][starts + HOURS - 1] > bars["open"][starts]
    require(np.array_equal(inputs["y"], labels), "DIRECTION_LABELS")
    require(inputs["x"].shape == (len(starts), 9), "FEATURES")
    require(np.array_equal(prepared["indices"], starts[FIRST:]), "DECISION_GRID")
    decisions = {k: prepared[k] for k in ("indices", "atr", "traded", "recent")}
    decisions.update(prepared["forecasts"])
    outcomes = {}
    for model, style, side in product((*MODELS, "off"), ("trend", "bounce"), (1, -1)):
        gene = dict(side=side, style=style, lookback=24, threshold=0.2,
                    model=model, probability=0.0 if model == "off" else 0.48,
                    stop=2.0, take=3.0, trail=1.5, hold=12)
        signal = ev.evaluate(bars, gene, simulate, capture, SEED)
        name = f"{model}.{style}.{side}"
        _equal(decisions["indices"], signal["indices"], name + ".indices", FIRST)
        _equal(decisions["atr"], signal["atr"], name + ".atr", FIRST)
        decisions[name] = signal["mask"]
        decisions[name + ".probability"] = signal["probability"]
        for key, values in _trajectory(bars, signal, gene).items():
            outcomes[f"{name}.{key}"] = values
    return Trace(**inputs, decisions=decisions, outcomes=outcomes)


def _equal(reference, observed, label, offset=0):
    require(reference.shape == observed.shape, f"{label}.shape")
    different = np.nonzero(reference != observed)[0]
    if len(different):
        raise Violation(f"{label}@{offset + different[0]}")


def _prefix(base, trial, row, *, closed):
    """At a changed open the decision is fixed, its execution is still unknown."""
    _equal(base.x[:row + 1], trial.x[:row + 1], "FEATURE")
    stop = row + 1 if closed else row
    _equal(base.y[:stop], trial.y[:stop], "LABEL")
    for left, right, count in (
        (base.decisions, trial.decisions, row - FIRST + 1),
        (base.outcomes, trial.outcomes, stop - FIRST),
    ):
        require(left.keys() == right.keys(), "TRACE_FIELDS")
        for name in left:
            _equal(left[name][:count], right[name][:count], name, FIRST)


def _purges(base):
    for fold in base.folds:
        start, stop = fold["start"], fold["stop"]
        # Labels from a forecast block are not available to that fit. Each
        # purged row must also be absent from training and calibration.
        for index in [*fold["purged"], start]:
            x, y = base.x.copy(), base.y.copy()
            if index == start:
                y[start:] = 1 - y[start:]
            else:
                y[index] ^= 1
                x[index] = 100 - x[index]
            other = team_ml.predict(x, y, FIRST, BLOCK, SEED)
            for model in MODELS:
                _equal(base.decisions[model][start - FIRST:stop - FIRST],
                       other[model][start:stop], f"PURGE_{index}_{model}", start)


def _positive_controls(base, trial, bars, changed, row):
    # Feed the same comparator a predictor using the not-yet-closed label and
    # a strategy demanding positive volume from the still-unseen entry hour.
    controls = (
        ("futureLabel", base.y[FIRST:], trial.y[FIRST:]),
        ("entryVolume", bars["volume"][base.decisions["indices"]] > 0,
         changed["volume"][trial.decisions["indices"]] > 0),
    )
    detected = []
    for name, original, altered in controls:
        try:
            faulty_base = replace(base, decisions={**base.decisions, name: original})
            faulty_trial = replace(trial, decisions={**trial.decisions, name: altered})
            _prefix(faulty_base, faulty_trial, row, closed=False)
        except Violation as error:
            if str(error) == f"{name}@{row}":
                detected.append(name)
                continue
            raise
        raise Violation(f"MISSED_{name}@{row}")
    return detected


def audit(boosters=False):
    bars = candles()
    with _engine(boosters):
        base = trace(bars)
        for model in MODELS:
            require(np.ptp(base.decisions[model]) > 0, f"CONSTANT_{model}")
        fills = {
            k.removesuffix(".filled"): int(v.sum())
            for k, v in base.outcomes.items() if k.endswith(".filled")
        }
        require(min(fills.values()) > 0, "NO_TRADES")
        _purges(base)
        checks = []
        for row in CUTS:
            index = HISTORY + row * HOURS
            changed = shock(bars, index)
            trial = trace(changed)
            _prefix(base, trial, row, closed=False)
            # Stop one hour before the following slot becomes complete.
            short = trace({k: v[:index + 2 * HOURS - 1] for k, v in bars.items()})
            require(len(short.y) == row + 1, "TRUNCATION")
            _prefix(base, short, row, closed=True)
            controls = _positive_controls(base, trial, bars, changed, row)
            instant = datetime.fromtimestamp(int(bars["time"][index]), UTC)
            checks.append(dict(row=row, decisionUtc=instant.isoformat(),
                               priorSlots=row - FIRST, detected=controls))
    return dict(
        schema="forward-causality-v1", status="FORWARD_CAUSALITY_VERIFIED",
        synthetic=True, seed=SEED,
        engine="boosters" if boosters else "synthetic_scores",
        versions=base.folds[0]["versions"], hours=len(bars["time"]),
        decisions=ROWS - FIRST, fills=fills, checks=checks,
        folds=[{k: fold[k] for k in ("start", "stop", "purged")} for fold in base.folds],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--boosters", action="store_true", help="Use installed CatBoost and LightGBM")
    args = parser.parse_args(argv)
    try:
        result = audit(args.boosters)
    except (ArithmeticError, ImportError, OSError, LookupError, RuntimeError,
            TypeError, ValueError) as exc:
        code = str(exc) if isinstance(exc, Violation) else type(exc).__name__
        if str(exc) == "TEAM_ML_UNAVAILABLE":
            code = str(exc)
        print(json.dumps(dict(status="FORWARD_CAUSALITY_FAILED", error=code)),
              file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
