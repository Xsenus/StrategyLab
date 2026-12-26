"""Publish an offline copy of the verified inspect response and a blank human form."""

from datetime import date
import json
from math import fsum
from pathlib import Path

from html_output import save_html
from search import PLAN_SHA, protocol
from vision import DAY, DataError, sha


def calendar(evidence):
    # The six folds differ in length. Use the saved means, without refitting,
    # changing positions, or evaluating the protocol on a shorter series.
    windows = [(date.fromisoformat(start), date.fromisoformat(end))
               for _, start, end in evidence["windows"]]
    days = [(end - start).days + 1 for start, end in windows]
    rows = [evidence["selected"], *evidence["neighbours"]]
    result = []
    for index, (start, _) in enumerate(windows):
        remaining = sum(days) - days[index]
        means = {}
        for row in rows:
            weighted = (n * value for n, value in zip(days, row["windows"], strict=True))
            means[row["id"]] = fsum(x for i, x in enumerate(weighted) if i != index) / remaining
        result.append(dict(trainEnd=str(start - DAY), days=days[index], remaining=remaining, without=means))
    return result


def export(path, root, review, checks):
    plan = protocol()
    if (review["status"] != "PENDING_REVIEW" or review["protocol"] != PLAN_SHA
            or review["scope"] not in ("demo", "research") or plan["holdout_enabled"] is not False
            or review["candidate"] != review["evidence"]["selected"]["id"]
            or review["disclosure_authorized"] is not False or review["holdout_read_by_this_decision"] is not False):
        raise DataError("REVIEW_BLOCKED")
    form = dict(scope=review["scope"], packet=review["packet"], candidate=review["candidate"],
                reviewer="", independent_human=False, decision="", reason="",
                checks={key: dict(result="", comment="") for key in sorted(checks)})
    payload = dict(review=review, plan=plan, calendar=calendar(review["evidence"]), form=form)
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    source = Path(__file__).resolve().parent

    def asset(extension):
        return (source / ("review_sheet." + extension)).read_text(encoding="utf-8")

    mark = (source.parent / "apps/StrategyLab.Web/wwwroot/mark.svg").read_text(encoding="utf-8")
    page = (asset("html").replace("<!-- MARK -->", mark).replace("/* STYLE */", asset("css"))
            .replace("/* SCRIPT */", asset("js")).replace("REVIEW_DATA", data)).encode("utf-8")
    save_html(path, page, protected=[root], code="REVIEW_HTML")
    return dict(html=str(path.absolute()), sha256=sha(page))
