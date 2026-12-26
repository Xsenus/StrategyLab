"""Compare the six restored DEMO ledgers against the original M1 trace, offline."""

import argparse
import csv
from io import StringIO
import json
from math import isclose
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bundle_files import require  # noqa: E402
from contracts import unique_object  # noqa: E402
import dataset  # noqa: E402
import demo_controls  # noqa: E402
import demo_rehearsal  # noqa: E402
from html_output import save_html  # noqa: E402
import m1_review  # noqa: E402
from vision import DAY, SCORE, STOP, SYMBOLS, DataError, sha  # noqa: E402

RULES = {"cash": ("cash", 0), "hold": ("hold", 0), "sma20": ("sma", 20)}
AMOUNTS = ("cash", "quantity", "cost", "equity", "drawdown_pct")
DAYS = (STOP - SCORE).days


def scenarios(raw):
    # Record physical 1-based line numbers, including the CSV header.
    result = {(symbol, rule): [] for symbol in SYMBOLS for rule in RULES}
    aliases = {value: key for key, value in RULES.items()}
    for line, row in enumerate(csv.DictReader(StringIO(raw.decode("ascii"))), 2):
        rule = aliases.get((row["rule"], int(row["lookback"])))
        if rule and row["cost_bps"] == "10":
            result[row["symbol"], rule].append((line, row))
    require(all(len(entries) == DAYS for entries in result.values()), "CONTROL_TRACE")
    return result


def reconcile(account, report, expected):
    """Fail on the first different event, including a non-trading day."""
    rows = report["rows"]
    require(len(rows) == len(expected) == DAYS, "CONTROL_ROWS")
    held = 0
    largest = 0.0
    events = []
    for i, ((line, source), row) in enumerate(zip(expected, rows, strict=True)):
        day = SCORE + i * DAY
        fields = dict(day=(row["day"] == source["day_utc"] == str(day)),
                      signal_day=(row["signal_day"] == source["signal_day"] == str(day - DAY)),
                      target=(row["target"] == int(source["signal"])),
                      held=(held == int(source["held"])),
                      close=(float(row["close"]) == float(source["close"])),
                      action=(row["action"] == source["action"]))
        for key in AMOUNTS:
            # paper uses Decimal for the mark and daily-v1 M1 publishes floats.
            fields[key] = isclose(float(row[key]), float(source[key]), rel_tol=1e-10, abs_tol=1e-9)
        for key, agrees in fields.items():
            if not agrees:
                raise DataError(f"CONTROL_DIVERGED {account['symbol']} {account['rule']} {day} {line} {key}")
        held = int(float(row["quantity"]) > 0)
        delta = abs(float(row["equity"]) - float(source["equity"]))
        largest = max(largest, delta)
        events.append([line, *[row[k] for k in ("day", "signal_day", "target", "action", "close", *AMOUNTS)],
                       source["equity"]])
    return dict(symbol=account["symbol"], rule=account["rule"], head=account["head"],
                digest=account["digest"], stream=account["stream"], checkpoint=account["checkpoint"],
                finalEquity=rows[-1]["equity"], maxAbsDeltaUsdt=largest, days=DAYS,
                costs=report["costs"], fills=report["fills"], blocked=report["blocked"],
                maxDrawdownPct=report["max_drawdown_pct"]), events


def build(controls, digest, rehearsal, html=None):
    controls = controls.absolute()
    rehearsal = rehearsal.absolute()
    checked = demo_controls.verify(controls, digest)
    original = demo_rehearsal.verify(rehearsal, checked["rehearsalSha256"])
    dev = original["development"]
    require(checked["dataset"] == dev["dataset"] and checked["decision"] == original["decision"] == "NO_CANDIDATE"
            and checked["receipt"] == original["receipt"] and checked["packet"] == original["packet"],
            "CONTROL_SOURCE")
    data = rehearsal / "data"
    audit = m1_review.review(data, dev["dataset"], dev["report"], dev["comparison"])
    require(audit["scope"] == "demo" and audit["lean"]["status"] == "MATCH", "CONTROL_SOURCE")
    trace = audit["history"]["files"]["trace.csv"]
    expected = scenarios(dataset.verified(data / "reports" / dev["report"] / "trace.csv", trace))
    accounts, daily = [], {}
    for account in checked["accounts"]:
        pair = account["symbol"], account["rule"]
        require(pair in expected, "CONTROL_SERIES")
        path = controls / account["report"]
        require(path.is_relative_to(controls) and ".." not in path.parts, "CONTROL_SERIES")
        dataset._release_parents(path)
        dataset._release_entry(path)
        report = json.loads(dataset.verified(path, account["digest"]), object_pairs_hook=unique_object)
        spec = report["spec"]
        require((spec["symbol"], spec["rule"]) == pair and spec["bps"] == 10 and spec["initial"] == 10000
                and spec["dataset"] == dev["dataset"] and report["stream"] == account["stream"]
                and report["head"] == account["head"] and report["status"] == "MATCH"
                and report["complete"] is True and report["differences"] == 0, "CONTROL_SERIES")
        summary, rows = reconcile(account, report, expected.pop(pair))
        accounts.append(summary)
        daily[account["stream"]] = rows
    require(not expected and len(daily) == 6, "CONTROL_SERIES")
    result = dict(schema="control-review-v1", status="MATCH", mode="DEMO", playback="accelerated",
                  calendarDays=0, accepted=False, disclosureAuthorized=False, holdoutRead=False,
                  decision=original["decision"], packet=original["packet"], receipt=original["receipt"],
                  rehearsalSha256=checked["rehearsalSha256"], controlsSha256=digest, dataset=dev["dataset"],
                  report=dev["report"], traceSha256=trace, comparison=dev["comparison"], initial=10000,
                  bps=10, verifiedRows=DAYS * len(accounts), accounts=accounts)
    if html is not None:
        page = render(result, daily)
        save_html(html, page, protected=[controls, rehearsal], code="CONTROL_HTML")
        result["view"] = dict(html=str(html.absolute()), sha256=sha(page))
    return result


def render(result, daily):
    src = dataset.ROOT / "src"

    def asset(extension):
        return (src / ("control_view." + extension)).read_text(encoding="utf-8")

    payload = dict(summary=result, rows=daily, columns=["line", "day", "signal_day", "target",
                   "action", "close", *AMOUNTS, "m1_equity"])
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False,
                         separators=(",", ":")).replace("<", "\\u003c")
    mark = (dataset.ROOT / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    base = (src / "m1_view.css").read_text(encoding="utf-8")
    return (asset("html").replace("<!-- MARK -->", mark).replace("/* BASE */", base)
            .replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", asset("js")).replace("CONTROL_DATA", encoded)).encode("utf-8")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--controls", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Pinned SHA-256 of controls.json")
    cli.add_argument("--rehearsal", type=Path, required=True)
    cli.add_argument("--html", type=Path, help="New HTML outside both input directories")
    args = cli.parse_args(argv)
    try:
        result = build(args.controls, args.sha256, args.rehearsal, args.html)
    except DataError as error:
        code, *detail = str(error).split()
        message = dict(error=code)
        if code == "CONTROL_DIVERGED":
            message.update(zip(("symbol", "rule", "day", "traceLine", "field"), detail, strict=True))
        print(json.dumps(message), file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError, RuntimeError,
            sqlite3.Error):
        print('{"error":"CONTROL_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
