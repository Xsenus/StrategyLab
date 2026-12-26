"""Render an audited L32 experiment with its matched benchmarks and local source references."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import audit_methods
import compare_methods as methods
from dataset import read_dataset
import explain_methods as explain
from html_output import save_html
from verify_methods import artifact, check_budget, costs, require
from vision import DataError, sha

HERE = Path(__file__).resolve().parent
COLUMNS = ("signal", "held", "action", "quantity", "notional", "cost", "cash", "equity",
           "equityBefore", "dailyReturn")


def flatten(rows, side):
    return [[row[side][key] for key in COLUMNS] for row in rows]


def collect(root, version, reports, digest):
    proof = audit_methods.audit(root, version, reports, digest)
    require(proof["status"] == "MATCH", "METHODS_VIEW_BLOCKED")
    directory = reports.resolve() / digest
    summary = json.loads(artifact(directory, "summary.json", digest))
    saved = json.loads(artifact(directory, "primary.json", proof["evidenceSha256"]))
    series = read_dataset(root, version, validation=False)
    require(proof.get("demo", False) is series.demo, "METHODS_VIEW_SCOPE")
    inputs, holds, trials = {}, {}, []
    for symbol, bars in series.items():
        origin = explain.source(root, version, symbol, bars, verify_archives=True)
        require(origin.get("demo", False) is series.demo, "METHODS_VIEW_SCOPE")
        if series.demo:
            for archive in origin["archives"].values():
                archive.pop("url", None)
        inputs[symbol] = dict(origin, candles=[[b["day_utc"], b["close"], b["tradable"] == "true"]
                                              for b in bars])

    # Store each buy-and-hold path once. The delayed rule still compares to
    # the one-day, 10 bps benchmark, just as in the underlying experiment.
    for arm in methods.ARMS:
        for slot, idea in enumerate(saved[arm], 1):
            symbol = idea["symbol"]
            cases = {}
            for metric in explain.METRICS:
                detail = explain.explain_value(series[symbol], idea, saved["benchmarks"][symbol], metric, None)
                rows = detail.pop("rows")
                key = detail["holdLedgerSha256"]
                if key not in holds:
                    holds[key] = flatten(rows, "hold")
                cases[metric] = dict(detail, rows=flatten(rows, "rule"),
                                     excess=[r["excessBps"] for r in rows],
                                     contribution=[r["contributionBps"] for r in rows])
            trials.append(dict(idea, arm=arm, slot=slot, cases=cases))
    signals = [{(r["symbol"], r["targets"]) for r in saved[arm]} for arm in methods.ARMS]
    return dict(demo=series.demo, scope="development-only", dataset=version, digest=digest,
                evidence=proof["evidenceSha256"], protocol=saved["protocol"],
                audit={k: proof[k] for k in ("days", "scenarios", "engineSha256", "verifierSha256",
                                             "localReplaySha256", "toleranceUsdt")},
                arms=summary["arms"], budget=check_budget(saved), overlap=summary["overlap"],
                signalOverlap=len(signals[0] & signals[1]), paidCalls=summary["paidCalls"],
                costs=costs(summary["timings"], len(saved["planned"])), trials=trials, inputs=inputs,
                holds=holds, columns=COLUMNS, firstIndex=methods.TRAIN_END)


def render(data):
    def asset(extension):
        return (HERE / ("methods_view." + extension)).read_text(encoding="utf-8")

    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    mark = (HERE.parent / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    return (asset("html").replace("<!-- MARK -->", mark).replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", asset("js")).replace("METHODS_DATA", raw)).encode("utf-8")


def export(root, version, reports, digest, output):
    data = collect(root, version, reports, digest)
    body = render(data)
    save_html(output, body, protected=(root, reports), code="METHODS_HTML")
    return dict(status="MATCH", scope=data["scope"], demo=data["demo"], summarySha256=digest,
                experiments=len(data["trials"]), checkedRows=data["audit"]["days"],
                html=str(output.absolute()), sha256=sha(body))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--dataset", required=True)
    cli.add_argument("--reports", type=Path, required=True)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--html", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        result = export(args.root, args.dataset, args.reports, args.sha256, args.html)
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError,
            RuntimeError, subprocess.SubprocessError):
        print('{"error":"METHODS_VIEW_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
