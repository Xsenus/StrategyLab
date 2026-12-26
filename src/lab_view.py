"""Build a portable, read-only view of selected published search series."""

import argparse
from datetime import date
import json
from math import isfinite, ulp
from pathlib import Path
import re
import sys

from dataset import ROOT, publish
from history import default_root
from indicators import COMBOS
from legacy_account import legacy_balances
from portfolio import INITIAL
from research import BUDGET, NIGHT, TEST
from search_checkpoint import verify_account
from search import PLAN, PLAN_SHA, compact, grid
from vision import DAY, SCORE, STOP, SYMBOLS, VALIDATION_END, DataError, sha

SOURCE = Path(__file__).resolve().parent
DIGEST = re.compile("[a-f0-9]{64}")
PERIODS = {"research": (TEST, STOP), "explore": (SCORE, STOP),
           "validation": (STOP, VALIDATION_END)}
STATES = {"research": {"INVESTIGATE", "REJECT", "INSUFFICIENT"},
          "explore": {"EXPLORE"},
          "validation": {"REVIEW", "REJECTED", "INSUFFICIENT", "NEIGHBOR"}}


def require(ok, code="INVALID_SERIES"):
    if not ok:
        raise DataError(code)


def checked(path, digest):
    require(path.resolve() == path, "VIEW_PATH")
    body = path.read_bytes()
    require(sha(body) == digest, "VIEW_DIGEST")
    result = json.loads(body)
    # Do not silently drop duplicate keys or non-finite numbers when exporting.
    require(compact(result) == body)
    return result, body.decode("utf-8")


def number(value):
    return type(value) in (float, int) and isfinite(value)


def rounding_error(point):
    # search.py rounds plotted balances to four decimal places.
    return 0.00005 + 4 * ulp(point)


def verify_curve(points, capital, net, drawdown):
    # Bound the unrounded drawdown, including a loss on the very first day.
    # A previous peak and a current balance can round in opposite directions.
    peak_low = peak_high = capital
    worst_low = worst_high = 0.0
    for point in points:
        require(point >= 0 and abs(point - round(point, 4)) <= 4 * ulp(point), "VIEW_CURVE")
        error = rounding_error(point)
        low, high = max(0, point - error), point + error
        worst_low = max(worst_low, 1 - high / peak_low)
        worst_high = max(worst_high, 1 - low / peak_high)
        peak_low = max(peak_low, low)
        peak_high = max(peak_high, high)
    require(0 <= drawdown <= 100 and
            worst_low * 100 - 1e-10 <= drawdown <= worst_high * 100 + 1e-10,
            "VIEW_DRAWDOWN")
    expected = capital * (1 + net / 100)
    require(net >= -100 and abs(points[-1] - expected) <= rounding_error(points[-1]) + 4 * ulp(capital),
            "VIEW_RETURN")


def read_series(root, key):
    require(DIGEST.fullmatch(key), "VIEW_ID")
    folder = root.resolve() / "search" / key
    report, original = checked(folder / "summary.json", key)
    spec = report["spec"]
    mode = spec["mode"]
    require(mode in PERIODS and report["protocol"] == PLAN_SHA)
    first, end = PERIODS[mode]
    days = (end - first).days
    require((report["first"], report["last"], report["days"]) ==
            (str(first), str(end - DAY), days), "VIEW_PERIOD")
    require(DIGEST.fullmatch(report["fingerprint"]) and DIGEST.fullmatch(report["dataset"]))
    require(number(report["capital"]) and report["capital"] == INITIAL, "VIEW_ACCOUNT")
    rows = report["rows"]
    if mode == "research":
        require(spec == dict(NIGHT, day=str(date.fromisoformat(spec["day"]))))
        require(0 < len(rows) <= 2 * BUDGET)
        require(type(report["research"]["paidCalls"]) is int and report["research"]["paidCalls"] >= 0)
    else:
        expected = set(grid(spec))
        require(len(expected) == len(rows))
    legacy = legacy_balances(report)
    variants = {}
    for row in rows:
        symbol, family, period = row["symbol"], row["family"], row["period"]
        require(type(period) is int and type(row["core"]) is bool)
        if mode == "research":
            require(symbol in SYMBOLS and family in COMBOS and 5 <= period <= 120)
            proposal = row["proposal"]
            require(proposal["id"] == row["id"] and proposal["arm"] in ("baseline", "researcher"))
            require(all(isinstance(proposal[k], str) for k in ("hypothesis", "falsifier")))
        else:
            require((symbol, family, period, row["core"]) in expected)
        name = f"{symbol[:3]}-{family}-{period}"
        require(row["id"] == name and name not in variants)
        require(row["status"] in STATES[mode] and isinstance(row["reasons"], list)
                and all(isinstance(item, str) for item in row["reasons"]))
        require(isinstance(row["windows"], list) and type(row["wins"]) is int
                and 0 <= row["wins"] <= len(row["windows"]))
        require(all(number(row[k]) for k in ("edge", "net", "dd", "hold", "holdDD", "stress", "late")))
        detail, raw = checked(folder / (name + ".json"), row["hash"])
        metrics = detail["metrics"]
        require(detail["id"] == name and number(metrics["net_pct"]) and number(metrics["max_dd_pct"])
                and metrics["net_pct"] == row["net"] and metrics["max_dd_pct"] == row["dd"])
        for field in ("curve", "hold", "prices"):
            require(isinstance(detail[field], list) and len(detail[field]) == days
                    and all(number(x) for x in detail[field]))
        require(all(p > 0 for p in detail["prices"]), "VIEW_PRICE")
        verify_curve(detail["curve"], report["capital"], row["net"], row["dd"])
        verify_curve(detail["hold"], report["capital"], row["hold"], row["holdDD"])
        require(isinstance(detail["trades"], list))
        fills = cycles = 0
        previous = first - DAY
        for trade in detail["trades"]:
            day = date.fromisoformat(trade["day"])
            require(previous < day < end and trade["signal"] == str(day - DAY), "VIEW_PERIOD")
            require(trade["action"] in ("BUY", "SELL", "BLOCKED")
                    and number(trade["fee"]) and trade["fee"] >= 0)
            index = (day - first).days
            point = detail["curve"][index]
            require(number(trade["close"]) and trade["close"] == detail["prices"][index]
                    and number(trade["equity"]) and abs(trade["equity"] - point) <= rounding_error(point),
                    "VIEW_TRADE")
            previous = day
            fills += trade["action"] != "BLOCKED"
            cycles += trade["action"] == "SELL"
        for field, total in (("fills", fills), ("cycles", cycles)):
            require(type(row[field]) is int and type(metrics[field]) is int
                    and total == row[field] == metrics[field], "VIEW_COUNTS")
        verify_account(row, detail, first, days, code="VIEW_ACCOUNT", legacy=legacy)
        variants[name] = raw
    return dict(digest=key, summary=original, variants=variants)


def render(root, ids, demo=False):
    require(ids and len(ids) == len(set(ids)), "VIEW_SELECTION")
    plan = PLAN.read_bytes()
    require(sha(plan) == PLAN_SHA, "PROTOCOL_CHANGED")
    series = [read_series(root, key) for key in ids]
    sources = [json.loads(item["summary"]).get("source", "") for item in series]
    require(all(isinstance(s, str) for s in sources), "VIEW_SCOPE")
    scopes = {s.startswith("DEMO") for s in sources}
    require(len(scopes) == 1, "VIEW_SCOPE")
    demo = demo or True in scopes or (root / "SYNTHETIC-DEMO.txt").exists()
    data = dict(demo=demo, plan=plan.decode("utf-8"), series=series)

    def source(extension):
        return (SOURCE / ("lab_view." + extension)).read_text(encoding="utf-8")

    mark = (ROOT / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    page = (source("html").replace("<!-- MARK -->", mark)
            .replace("/* STYLE */", source("css")).replace("/* SCRIPT */", source("js"))
            .replace("SERIES_DATA", compact(data).decode().replace("<", "\\u003c")))
    body = page.encode("utf-8")
    folder = root.resolve() / "views" / sha(body)
    require(folder.resolve() == folder, "VIEW_PATH")
    publish(folder, {"lab.html": body})
    return dict(html=str(folder / "lab.html"), series=len(ids),
                variants=sum(len(s["variants"]) for s in data["series"]), demo=demo)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=default_root())
    parser.add_argument("--demo", action="store_true", help="Mark synthetic inputs explicitly")
    parser.add_argument("--series", nargs="+", required=True, metavar="DIGEST")
    args = parser.parse_args()
    try:
        print(json.dumps(render(args.root, args.series, args.demo)))
        return 0
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as error:
        print(str(error) if isinstance(error, DataError) else "VIEW_INPUT", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
