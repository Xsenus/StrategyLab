"""Build a portable, read-only view of selected published search series."""

import argparse
from datetime import date
import json
from math import isfinite, ulp
from pathlib import Path
import re
import sqlite3
import sys

from dataset import ROOT, publish
from history import default_root
from html_output import save_html
from idea_evidence import check_passport, recorded_catalog, report_demo
from indicators import COMBOS
from legacy_account import legacy_balances
from portfolio import INITIAL
from research import BUDGET, NIGHT, TEST
from search_checkpoint import verify_account
from search import FIXED, PLAN, PLAN_SHA, compact, folds, grid, protocol
from vision import DAY, SCORE, STOP, SYMBOLS, VALIDATION_END, DataError, encode, sha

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


def verify_validation(folder, report):
    # Comparison includes the six half-years and adjusted p-values. Check the
    # actual published null samples before showing these as evidence.
    from independent_review import check_statistics
    from review_packet import candidates

    require(compact(report["spec"]) == compact(FIXED), "VIEW_SPEC")
    windows = [[str(a), str(b), str(c - DAY)] for a, b, c in folds()]
    require(report["windows"] == windows, "VIEW_WINDOWS")
    candidates(report)
    samples, _ = checked(folder / "bootstrap.json", report["bootstrap"])
    require(isinstance(samples, dict), "VIEW_BOOTSTRAP")
    check_statistics(report["rows"], samples, protocol())


def decision_evidence(root, reports, pins):
    import decision_journal
    import independent_review

    scope, packet, receipt = pins
    require(scope in ("demo", "research") and DIGEST.fullmatch(packet)
            and DIGEST.fullmatch(receipt), "VIEW_PINS")
    record = decision_journal.metadata(root.resolve() / "reports" / "review" / PLAN_SHA / "packet.json", packet)
    key = record["search"]
    require(key in reports and reports[key]["spec"]["mode"] == "validation", "VIEW_BINDING")
    if record["status"] == "NO_CANDIDATE":
        result = decision_journal.verify(root, packet, scope, receipt)
    else:
        result = independent_review.verify(root, packet, scope, receipt)
    require(result["search"] == key and result["dataset"] == reports[key]["dataset"]
            and result["status"] == "VERIFIED" and result["disclosure_authorized"] is False
            and result["holdout_read_by_this_decision"] is False, "VIEW_DECISION")
    check = decision_journal.check_comparison(root.resolve(), result["comparison"],
                                              result["dataset"], result["lean"])
    require(check["first_error"] is None and check["tolerance_usdt"] == 0.01, "VIEW_COMPARISON")
    # Exclude CLI-only fields so the downloadable JSON hashes to the pinned receipt.
    entry = {k: v for k, v in result.items() if k not in ("status", "checked_rules", "receipt")}
    raw = encode(entry)
    require(sha(raw) == receipt, "VIEW_RECEIPT")
    return dict(entry=raw.decode(), receipt=receipt, bars=check["bars"], scenarios=check["scenarios"],
                tolerance=check["tolerance_usdt"])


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
        require(type(report["research"]["paidCalls"]) is int and report["research"]["paidCalls"] == 0)
        catalog_id = recorded_catalog(report["research"], report["dataset"])
    else:
        expected = set(grid(spec))
        require(len(expected) == len(rows))
    if mode == "validation":
        verify_validation(folder, report)
    legacy = legacy_balances(report)
    variants = {}
    for row in rows:
        symbol, family, period = row["symbol"], row["family"], row["period"]
        require(type(period) is int and type(row["core"]) is bool)
        if mode == "research":
            require(symbol in SYMBOLS and family in COMBOS and 5 <= period <= 120)
            proposal = row["proposal"]
            require(proposal["id"] == row["id"] and proposal["arm"] in ("baseline", "researcher"))
            require(all(isinstance(proposal[k], str) for k in ("hypothesis", "falsifier", "source")))
            require(proposal["day"] == spec["day"], "VIEW_IDEA_DATE")
            check_passport(proposal, row, report["research"], catalog_id)
            if catalog_id:
                ticket = proposal["passport"]
                require(isinstance(ticket.get("mechanism"), str) and isinstance(ticket.get("falsifier"), dict)
                        and all(isinstance(ticket["falsifier"].get(k), str) for k in ("criterion", "limitation")),
                        "VIEW_FALSIFIER")
                for name in ticket["components"]:
                    item = report["research"]["catalog"]["sources"][name]
                    require(all(isinstance(item.get(k), str) for k in ("rule", "mechanism", "limitation")),
                            "VIEW_COMPONENT")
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


def prepare_morning(root, pins, demo):
    from morning import STATES, prepare

    day, state, digest = pins
    when = date.fromisoformat(day)
    require(when.isoformat() == day, "VIEW_DAY")
    _, note, _, receipt = prepare(root.resolve(), Path(state), digest, when, demo)
    # Export only the selected job, never other tasks or the raw /api/state.
    return note, dict(receipt=receipt.decode(), digest=sha(receipt), message=STATES.get(note["status"]))


def pinned_legacy_test(pins, key, report):
    """An earlier unlabelled night needs its own binding to this test panel."""
    if report["spec"]["mode"] != "research" or not legacy_balances(report):
        return False
    from dataset import verified
    from morning import select, unique

    _, path, digest = pins
    state = json.loads(verified(Path(path), digest), object_pairs_hook=unique)
    if state["test"] is not True:
        return False
    job = select(state, date.fromisoformat(report["spec"]["day"]))
    return bool(job and job["state"] == "completed" and job["digest"] == key
                and job["dataset"] == report["dataset"] and job["variants"] == len(report["rows"])
                and compact(job["spec"]) == compact(report["spec"]))


def comparison_link():
    """The sole addition to the original demo-kit-v1 lab page."""
    return "\n" + (SOURCE / "lab_rule_link.js").read_text(encoding="utf-8")


def night_scripts(script, enabled):
    """Keep both demo-kit-v1 templates byte-identical when no night is present."""
    night = (SOURCE / "lab_night.js").read_text(encoding="utf-8")
    if enabled:
        night += "\n" + (SOURCE / "lab_night_trace.js").read_text(encoding="utf-8")
    night = night.replace("/* NIGHT_ROW */", "\n    addNightEvidence(row, item);" if enabled else "")
    night = night.replace("/* IDEA_TARGET */", "bindIdea(item, button);\n      " if enabled else "")
    script = script.replace("/* NIGHT_CONTROLS */", "\n  nightControls(source);" if enabled else "")
    script = script.replace("/* NIGHT_LINK */", "\n  offerIdea(current);" if enabled else "")
    script = script.replace("/* NIGHT_CHECKS */", "\n  addCycleChecks(current, checks);" if enabled else "")
    script = script.replace("/* PROTOCOL_SCOPE */", 'run.research ? validationTitle : ' if enabled else "")
    return script, night


def render(root, ids, demo=False, *, decision=None, output=None, morning=None, producer_commit=None):
    require((ids or morning is not None) and len(ids) == len(set(ids)), "VIEW_SELECTION")
    ids = list(ids)
    morning_data = None
    morning_series = None
    if morning is not None:
        note, morning_data = prepare_morning(root, morning, demo)
        demo = note["demo"]
        if note["job"] and note["job"]["state"] == "completed":
            morning_series = note["job"]["digest"]
            if morning_series not in ids:
                ids.append(morning_series)
    plan = PLAN.read_bytes()
    require(sha(plan) == PLAN_SHA, "PROTOCOL_CHANGED")
    series = [read_series(root, key) for key in ids]
    reports = {item["digest"]: json.loads(item["summary"]) for item in series}
    scopes = set()
    for key, report in reports.items():
        synthetic = report_demo(report, "VIEW_SCOPE")
        if morning is not None:
            if demo and not synthetic:
                # An operator may label a standalone night as DEMO. For a
                # comparison the selected job needs the same evidence as
                # every other series: its identity alone cannot prove scope.
                standalone = len(reports) == 1 and key == morning_series
                synthetic = standalone or pinned_legacy_test(morning, key, report)
            require(synthetic == demo, "VIEW_SCOPE")
        scopes.add(synthetic)
    require(len(scopes) <= 1, "VIEW_SCOPE")
    demo = demo or True in scopes or (root / "SYNTHETIC-DEMO.txt").exists()
    evidence = None
    if decision is not None:
        require(len(decision) == 3 and (not demo or decision[0] == "demo"), "VIEW_SCOPE")
        evidence = decision_evidence(root, reports, decision)
        demo = demo or decision[0] == "demo"
    data = dict(demo=demo, plan=plan.decode("utf-8"), series=series, decision=evidence,
                morning=morning_data)

    def source(extension):
        return (SOURCE / ("lab_view." + extension)).read_text(encoding="utf-8")

    mark = (ROOT / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    # Only a verified source revision enables the replay command.
    script, hook = source("js"), ""
    validation = [r for r in reports.values() if r["spec"]["mode"] == "validation"]
    script = script.replace("/* COMPARISON_LINK */", comparison_link() if validation else "")
    research = morning is not None or any(r["spec"]["mode"] == "research" for r in reports.values())
    script, night = night_scripts(script, research)
    if producer_commit is not None:
        from explain_validation import producer
        require(validation, "VIEW_VALIDATION")
        for report in validation:
            producer(producer_commit, report)
        helper = ROOT / "apps/StrategyLab.Web/wwwroot/validation-command.js"
        script = helper.read_text(encoding="utf-8") + "\n" + script
        hook = ('\n  offerValidationReplay($("checks"), run.spec.mode, run.dataset, pack.digest, r.id, '
                + json.dumps(producer_commit) + ');')
    script = script.replace("/* VALIDATION_REPLAY */", hook)
    page = (source("html").replace("<!-- MARK -->", mark)
            .replace("/* STYLE */", source("css")).replace("/* SCRIPT */", script)
            .replace("/* COMPARISON */", (SOURCE / "lab_comparison.js").read_text(encoding="utf-8"))
            .replace("/* NIGHT */", night)
            .replace("SERIES_DATA", compact(data).decode().replace("<", "\\u003c")))
    body = page.encode("utf-8")
    if output is None:
        folder = root.resolve() / "views" / sha(body)
        require(folder.resolve() == folder, "VIEW_PATH")
        publish(folder, {"lab.html": body})
        output = folder / "lab.html"
    else:
        output = Path(output).absolute()
        save_html(output, body, protected=(root,), code="VIEW_HTML")
    return dict(html=str(output), sha256=sha(body), series=len(ids),
                variants=sum(len(s["variants"]) for s in data["series"]), demo=demo)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=default_root())
    parser.add_argument("--demo", action="store_true", help="Mark synthetic inputs explicitly")
    parser.add_argument("--series", nargs="+", default=[], metavar="DIGEST")
    parser.add_argument("--morning", nargs=3, metavar=("DAY", "STATE", "SHA256"),
                        help="Rebuild the selected morning from a pinned local /api/state response")
    parser.add_argument("--output", type=Path, help="New HTML file outside the data root")
    parser.add_argument("--producer-commit", help="Verify a full Git revision and include validation replay commands")
    parser.add_argument("--decision", nargs=3, metavar=("SCOPE", "PACKET", "RECEIPT"),
                        help="Attach a verified refusal or human review, including the reviewer's name")
    args = parser.parse_args()
    try:
        print(json.dumps(render(args.root, args.series, args.demo, decision=args.decision,
                                output=args.output, morning=args.morning, producer_commit=args.producer_commit)))
        return 0
    except (OSError, KeyError, TypeError, ValueError, OverflowError, AttributeError, RecursionError, sqlite3.Error) as error:
        print(str(error) if isinstance(error, DataError) else "VIEW_INPUT", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
