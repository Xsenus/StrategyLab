"""Build a portable, read-only view of selected published search series."""

import argparse
from datetime import date
import json
from math import isfinite
from pathlib import Path
import re
import sys

from dataset import ROOT, publish
from history import default_root
from indicators import COMBOS
from research import BUDGET, NIGHT, TEST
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
    require(number(report["capital"]) and report["capital"] > 0)
    rows = report["rows"]
    if mode == "research":
        require(spec == dict(NIGHT, day=str(date.fromisoformat(spec["day"]))))
        require(0 < len(rows) <= 2 * BUDGET)
        require(type(report["research"]["paidCalls"]) is int and report["research"]["paidCalls"] >= 0)
    else:
        expected = set(grid(spec))
        require(len(expected) == len(rows))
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
        require(detail["id"] == name and detail["metrics"]["net_pct"] == row["net"]
                and detail["metrics"]["max_dd_pct"] == row["dd"])
        for field in ("curve", "hold", "prices"):
            require(len(detail[field]) == days and all(number(x) for x in detail[field]))
        fills = 0
        previous = first - DAY
        for trade in detail["trades"]:
            day = date.fromisoformat(trade["day"])
            require(previous < day < end and trade["signal"] == str(day - DAY), "VIEW_PERIOD")
            require(trade["action"] in ("BUY", "SELL", "BLOCKED")
                    and number(trade["fee"]) and trade["fee"] >= 0)
            previous = day
            fills += trade["action"] != "BLOCKED"
        require(fills == row["fills"])
        variants[name] = raw
    return dict(digest=key, summary=original, variants=variants)


def render(root, ids, demo=False):
    require(ids and len(ids) == len(set(ids)), "VIEW_SELECTION")
    plan = PLAN.read_bytes()
    require(sha(plan) == PLAN_SHA, "PROTOCOL_CHANGED")
    data = dict(demo=demo, plan=plan.decode("utf-8"),
                series=[read_series(root, key) for key in ids])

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
