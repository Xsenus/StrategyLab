"""Publish a standalone daily trace for one verified 2021–2023 validation rule."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import explain_validation as trace
from html_output import save_html
from verify_methods import require
from vision import DataError, sha

HERE = Path(__file__).resolve().parent
CASE_FIELDS = ("metric", "valueBps", "feeBps", "lagDays", "holdLagDays", "metrics", "benchmark", "rows")


def collect(root, version, digest, commit, rule):
    trace.check_selection(rule, "edge", None)
    verified = trace.verify(root, version, digest, commit)
    # Verify the complete 36-rule experiment just once. Keep the original rows,
    # including unrounded daily contributions and separate signal references.
    common, cases = None, {}
    for metric in trace.METRICS:
        detail = trace.explain(verified, rule, metric)
        case = {key: detail.pop(key) for key in CASE_FIELDS}
        require(case["metric"] == metric and len(case["rows"]) == trace.DAYS, "TRACE_CASE")
        if common is None:
            common = detail
        else:
            # Folds and adjusted probabilities always refer to the base case.
            require(common == detail, "TRACE_CASE")
        cases[metric] = case
    demo = verified.series.demo
    require(common.get("demo", False) is demo and common["source"].get("demo", False) is demo, "TRACE_SCOPE")
    return dict(common, demo=demo, credit=verified.summary["source"], cases=cases)


def render(data):
    def asset(extension):
        return (HERE / ("validation_view." + extension)).read_text(encoding="utf-8")

    mark = (HERE.parent / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    # Author names come from the local Git history and may contain HTML.
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    return (asset("html").replace("<!-- MARK -->", mark).replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", asset("js")).replace("VALIDATION_DATA", payload)).encode("utf-8")


def export(root, version, digest, commit, rule, output):
    data = collect(root, version, digest, commit, rule)
    body = render(data)
    save_html(output, body, protected=(root,), code="VALIDATION_HTML")
    return dict(status="VALIDATION_TRACE_VERIFIED", demo=data["demo"], scope=data["scope"],
                dataset=version, summarySha256=digest, commit=commit, rule=rule,
                days=data["days"], scenarios=len(data["cases"]), accepted=False,
                html=str(output.absolute()), sha256=sha(body))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True, help="Contains search/ and validation/")
    parser.add_argument("--dataset", required=True, help="SHA-256 of the validation release manifest")
    parser.add_argument("--sha256", required=True, help="SHA-256 of the original summary.json")
    parser.add_argument("--commit", required=True, help="Full local Git revision of the original calculation")
    parser.add_argument("--rule", required=True, help="Rule ID from the verified summary")
    parser.add_argument("--output", type=Path, required=True, help="New .html file outside the input tree")
    args = parser.parse_args(argv)
    try:
        result = export(args.root, args.dataset, args.sha256, args.commit, args.rule, args.output)
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RuntimeError, AttributeError,
            ImportError, StopIteration, subprocess.SubprocessError):
        print("TRACE_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
