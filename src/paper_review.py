"""Reconcile the persisted DEMO ledger against the batch portfolio engine."""

from datetime import date
from fractions import Fraction
from math import isclose
from pathlib import Path

from dataset import publish
from portfolio import simulate
from vision import DataError, encode, sha


def reference_targets(journal):
    """Reconstruct the trailing mean independently from exact rational prices."""
    if journal.family != "sma":
        return [int(journal.family == "hold")] * len(journal.bars)
    n = journal.window
    prices = [Fraction(b["close"]) for b in journal.bars]
    total, result = Fraction(), []
    for i, price in enumerate(prices):
        total += price
        if i >= n:
            total -= prices[i - n]
        result.append(int(i >= n - 1 and price > total / n))
    return result


def review(journal):
    if not journal.rows:
        raise DataError("PAPER_EMPTY")
    spec = journal.spec
    prices = [float(b["close"]) for b in journal.bars]
    tradable = [b["tradable"] == "true" for b in journal.bars]
    first = journal.first
    targets = reference_targets(journal)
    # The full calendar keeps the final MARK fixed even during a partial replay.
    _, reference = simulate(prices, targets, tradable, first, spec["bps"])
    rows = []
    for i, actual in enumerate(journal.rows):
        expected = reference[i]
        signal_day = journal.bars[first + i - 1]["day_utc"]
        day = journal.bars[first + i]["day_utc"]
        lag = (date.fromisoformat(actual["day"]) - date.fromisoformat(actual["signal_day"])).days
        mismatches = []
        if actual["day"] != day or actual["signal_day"] != signal_day:
            mismatches.append("calendar")
        if actual["target"] != expected["signal"]:
            mismatches.append("target")
        if actual["next_target"] != targets[first + i]:
            mismatches.append("next_target")
        if actual["action"] != expected["action"]:
            mismatches.append("action")
        for field in ("cost", "cash", "quantity", "equity", "drawdown_pct"):
            if not isclose(float(actual[field]), expected[field], rel_tol=1e-10, abs_tol=1e-9):
                mismatches.append(field)
        rows.append(dict(**actual, lag_days=lag, expected_action=expected["action"],
                         expected_equity=expected["equity"], expected_cost=expected["cost"],
                         delta=float(actual["equity"]) - expected["equity"],
                         mismatches=mismatches))
    errors = [r["day"] for r in rows if r["mismatches"]]
    planned = (date.fromisoformat(spec["last"]) - date.fromisoformat(spec["first"])).days + 1
    last = rows[-1]["day"]
    return dict(schema=1, spec=spec, stream=journal.stream, head=journal.head,
                paused=journal.paused, status="DIVERGED" if errors else "MATCH",
                complete=len(rows) == planned and last == spec["last"], last_day=last,
                planned_days=planned,
                first_error=errors[0] if errors else None, differences=len(errors),
                days=len(rows), blocked=sum(r["action"] == "BLOCKED" for r in rows),
                fills=sum(r["action"] in ("BUY", "SELL") for r in rows),
                costs=sum(float(r["cost"]) for r in rows),
                max_drawdown_pct=max(float(r["drawdown_pct"]) for r in rows),
                rows=rows)


def save_review(folder, journal):
    report = review(journal)
    data = encode(report)
    digest = sha(data)
    publish(folder / "reports" / digest, {"review.json": data})
    # Keep views separate: template edits must not invalidate historical JSON.
    page = html_view(data)
    view = folder / "views" / sha(page)
    publish(view, {"review.html": page})
    return dict(digest=digest, html=str(view / "review.html"),
                **{k: v for k, v in report.items() if k != "rows"})


def html_view(data):
    source = Path(__file__).resolve().parent
    mark = source.parent / "apps/StrategyLab.Web/wwwroot/mark.svg"
    template = (source / "paper_view.html").read_text(encoding="utf-8")
    return (template.replace("<!-- MARK -->", mark.read_text(encoding="utf-8"))
            .replace("/* PAPER_STYLE */", (source / "paper_view.css").read_text(encoding="utf-8"))
            .replace("/* PAPER_SCRIPT */", (source / "paper_view.js").read_text(encoding="utf-8"))
            .replace("PAPER_DATA", data.decode().replace("<", "\\u003c"))
            .encode("utf-8"))
