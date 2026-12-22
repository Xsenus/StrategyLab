"""Reconcile the persisted DEMO ledger against the batch portfolio engine."""

from datetime import date
from math import isclose

from dataset import publish
from lab import signals
from portfolio import simulate
from vision import DataError, encode, sha


def review(journal):
    if not journal.rows:
        raise DataError("PAPER_EMPTY")
    spec = journal.spec
    prices = [float(b["close"]) for b in journal.bars]
    tradable = [b["tradable"] == "true" for b in journal.bars]
    first = journal.first
    targets = signals(prices, journal.family, journal.window)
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
    return dict(schema=1, spec=spec, stream=journal.stream, head=journal.head,
                paused=journal.paused, status="DIVERGED" if errors else "MATCH",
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
    return dict(digest=digest, **{k: v for k, v in report.items() if k != "rows"})
