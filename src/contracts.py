"""Strict v1 experiment contract. Parsing data never executes user commands."""

from datetime import date, timedelta
from pathlib import Path
import json
import math


class InvalidExperiment(ValueError):
    def __init__(self, code, field):
        super().__init__(f"{code}: {field}")
        self.code = code
        self.field = field


def require(condition, code, field):
    if not condition:
        raise InvalidExperiment(code, field)


def object_fields(value, names, field):
    require(type(value) is dict, "OBJECT_REQUIRED", field)
    require(not set(value).difference(names), "UNKNOWN_FIELD", field)
    require(not set(names).difference(value), "MISSING_FIELD", field)


def unique_object(items):
    result = {}
    for name, value in items:
        require(name not in result, "DUPLICATE_KEY", "json")
        result[name] = value
    return result


def validate(c):
    object_fields(
        c,
        {
            "schema",
            "run_mode",
            "series",
            "lookbacks",
            "days",
            "start_utc",
            "execution_lag_bars",
            "score_after_bars",
            "holdout_fraction",
            "cost_bps",
        },
        "experiment",
    )
    for key in ("schema", "execution_lag_bars"):
        require(type(c[key]) is int and c[key] == 1, "EXPECTED_ONE", key)
    require(c["run_mode"] == "SYNTHETIC_ONLY", "MODE_DISABLED", "run_mode")
    obj = c["series"]
    object_fields(obj, {"SIM-A", "SIM-B"}, "series")
    for seed in obj.values():
        require(type(seed) is int and 0 <= seed < 2**32, "INVALID_SEED", "series")
    require(len(set(obj.values())) == 2, "DUPLICATE_SEED", "series")
    windows = c["lookbacks"]
    object_fields(windows, {"sma", "momentum"}, "lookbacks")
    all_windows = []
    for name, values in windows.items():
        require(type(values) is list and bool(values), "EMPTY_GRID", name)
        for n in values:
            require(type(n) is int and 2 <= n <= 365, "INVALID_WINDOW", name)
        require(len(set(values)) == len(values), "DUPLICATE_VARIANT", name)
        all_windows.extend(values)
    require(len(all_windows) <= 30, "GRID_LIMIT", "lookbacks")
    warm = c["score_after_bars"]
    days = c["days"]
    require(
        type(warm) is int and warm >= max(all_windows) + 2,
        "WARMUP_TOO_SHORT",
        "score_after_bars",
    )
    require(
        type(days) is int and warm + 100 <= days <= 10000, "INVALID_DURATION", "days"
    )
    fraction = c["holdout_fraction"]
    require(
        type(fraction) is float and math.isfinite(fraction) and 0.1 <= fraction <= 0.5,
        "INVALID_FRACTION",
        "holdout_fraction",
    )
    require(
        c["cost_bps"] == [10, 20] and all(type(x) is int for x in c["cost_bps"]),
        "INVALID_COSTS",
        "cost_bps",
    )
    try:
        start = date.fromisoformat(c["start_utc"])
        end = start + timedelta(days=days - 1)
    except (ValueError, TypeError, OverflowError) as exc:
        raise InvalidExperiment("INVALID_DATE", "start_utc") from exc
    require(
        start.isoformat() == c["start_utc"] and start.year >= 1900 and end.year <= 2200,
        "INVALID_DATE",
        "start_utc",
    )


def read_experiment(path: Path):
    try:
        with path.open("rb") as infile:
            raw = infile.read(65537)
        require(len(raw) <= 65536, "FILE_LIMIT", "experiment")
        spec = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except OSError as exc:
        raise InvalidExperiment("READ_ERROR", "experiment") from exc
    except InvalidExperiment:
        raise
    except (ValueError, RecursionError) as exc:
        raise InvalidExperiment("INVALID_JSON", "experiment") from exc
    validate(spec)
    return spec, raw
