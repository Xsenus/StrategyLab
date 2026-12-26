"""Rebuild the nightly publication from frozen inputs in a second interpreter."""

from contextlib import nullcontext
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

from dataset import require_id
from indicators import replay_windows, strategy
from portfolio import INITIAL, simulate
from research import BUDGET, TEST, TRAIN_END, candidate, leakage_note, plan_night, queued_model, review
from search import PLAN_SHA, compact, data_credit
from verify_research import verify
from vision import DAY, START, STOP, SYMBOLS, DataError, sha

LIMIT = 2 * 1024 * 1024
FIELDS = ("day_utc", "close", "high", "low", "tradable")


def freeze(series, spec, previous, version):
    """No paths, report values, extra columns or post-development dates cross the pipe."""
    if set(series) != set(SYMBOLS):
        raise DataError("AUDIT_SYMBOLS")
    bars = {}
    for symbol in SYMBOLS:
        rows = series[symbol]
        if len(rows) != (STOP - START).days or any(
            row["day_utc"] != str(START + i * DAY) for i, row in enumerate(rows)
        ):
            raise DataError("AUDIT_DATE_LEAK")
        bars[symbol] = [{k: row[k] for k in FIELDS} for row in rows]
    request = compact(dict(
        series=bars, spec=spec, previous=sorted(set(previous)), version=require_id(version),
        **({"demo": True} if getattr(series, "demo", False) else {}),
    ))
    if len(request) > LIMIT:
        raise DataError("AUDIT_INPUT_LIMIT")
    return request


def check_before_publish(request, fingerprint, summary, details):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR")
           if k in os.environ}
    env["OPENBLAS_NUM_THREADS"] = "1"
    if queued_model():
        for key in ("STRATEGYLAB_WINDOWS_QUEUE", "STRATEGYLAB_MODEL_PIPE"):
            if not os.environ.get(key):
                raise DataError("AUDIT_MODEL_ISOLATION")
            env[key] = os.environ[key]
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(Path(__file__).resolve())],
            input=request, capture_output=True, env=env, timeout=180, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DataError("AUDIT_UNAVAILABLE") from exc
    if result.returncode == 4:
        raise DataError("AUDIT_SIGNAL_LEAK")
    if result.returncode:
        raise DataError("AUDIT_UNAVAILABLE")
    # Compare exact serialized output, including reasons, ordering and detail membership.
    # The worker's code fingerprint is an input to publication, not a financial result.
    report = json.loads(summary)
    if report.pop("fingerprint", None) != fingerprint or compact(
        dict(report, fingerprint=fingerprint)
    ) != summary:
        raise DataError("AUDIT_FINGERPRINT")
    if result.stdout != receipt(report, details):
        raise DataError("AUDIT_PUBLICATION_MISMATCH")


def receipt(report, details):
    return compact(dict(
        report=sha(compact(report)), details={name: sha(raw) for name, raw in details.items()},
    ))


def calculate(prices, weights, tradable, first, fee):
    metrics, ledger = simulate(prices, weights, tradable, first, fee)
    equity = np.asarray([row["equity"] for row in ledger])
    returns = equity / np.concatenate(([INITIAL], equity[:-1])) - 1
    return metrics, ledger, equity, returns


def causal_targets(bars, family, period):
    full = strategy(bars, family, period)
    # Each prefix computes its own positions. The first Jan 1 execution
    # uses Dec 30 in the delayed scenario and Dec 31 in the other two.
    with replay_windows() if "bollinger" in family else nullcontext():
        for stop in range(TRAIN_END - 1, len(bars)):
            if strategy(bars[:stop], family, period)[-1] != full[stop - 1]:
                raise DataError("AUDIT_SIGNAL_LEAK")
    return full


def reconstruct(idea, bars, proposal, seed, *, model_factory=None):
    prices = [float(b["close"]) for b in bars]
    tradable = [b["tradable"] == "true" for b in bars]

    def run(targets, fee=10):
        args = prices, targets, tradable, TRAIN_END, fee
        metrics, ledger, equity, returns = calculate(*args)
        verify(*args, metrics, ledger)
        return metrics, ledger, equity, returns

    targets = causal_targets(bars, idea["family"], idea["period"])
    m, ledger, equity, returns = run(targets)
    stress = run(targets, 20)
    late = run([0] + targets[:-1])
    hold = run([1] * len(bars))
    costly = run([1] * len(bars), 20)
    difference = returns - hold[3]
    trades = []
    for i, entry in enumerate(ledger, TRAIN_END):
        if entry["action"] in ("NONE", "MARK"):
            continue
        trades.append(dict(
            day=str(START + i * DAY), signal=str(START + (i - 1) * DAY),
            close=prices[i], action=entry["action"], fee=entry["cost"],
            cash=entry["cash"], quantity=entry["quantity"], equity=entry["equity"],
        ))
    detail = compact(dict(
        id=idea["id"], prices=prices[TRAIN_END:], trades=trades, metrics=m,
        curve=equity.round(4).tolist(), hold=hold[2].round(4).tolist(),
        stress=stress[0], late=late[0],
    ))
    row = dict(
        **idea, core=True, hash=sha(detail), windows=[], wins=0,
        edge=float(difference.mean() * 10000), net=m["net_pct"], dd=m["max_dd_pct"],
        hold=hold[0]["net_pct"], holdDD=hold[0]["max_dd_pct"],
        fills=m["fills"], cycles=m["cycles"], turnover=m["turnover"], sharpe=m["sharpe"],
        stress=float((stress[3] - costly[3]).mean() * 10000),
        late=float((late[3] - hold[3]).mean() * 10000),
        spark=equity[np.linspace(0, len(ledger) - 1, 45, dtype=int)].round(2).tolist(),
    )
    critic = review(row, difference * 10000, seed, model_factory=model_factory)
    critic["leakage"] = leakage_note()
    row.update(
        proposal=proposal, status=critic["verdict"], reasons=critic["reasons"], critic=critic,
    )
    return row, detail


def rebuild(series, spec, previous, version, *, model_factory=None, demo=False):
    history = {s: rows[:TRAIN_END] for s, rows in series.items()}
    jobs, book, study = plan_night(
        history, spec, previous, calculate, lambda _: None, dataset=version, model_factory=model_factory, demo=demo,
    )
    if len(jobs) != len(book) or len(jobs) != BUDGET * (1 + int(study["model"])):
        raise DataError("AUDIT_COUNT")
    rows, details = [], {}
    for symbol, family, period, _ in jobs:
        idea = candidate(symbol, family, period)
        key = idea["id"]
        row, raw = reconstruct(idea, series[symbol], book[key], study["seed"], model_factory=model_factory)
        rows.append(row)
        details[key + ".json"] = raw
    study["arms"] = {}
    for arm in ("baseline", "researcher"):
        group = [r for r in rows if r["proposal"]["arm"] == arm]
        edges = [r["edge"] for r in group]
        study["arms"][arm] = dict(
            count=len(group), meanEdge=sum(edges) / len(group) if group else None,
            positive=sum(edge > 0 for edge in edges),
            investigate=sum(r["status"] == "INVESTIGATE" for r in group),
        )
    rows.sort(key=lambda r: (-r["edge"], r["turnover"], r["id"]))
    report = dict(
        dataset=version, protocol=PLAN_SHA, spec=spec, first=str(TEST), last=str(STOP - DAY),
        capital=INITIAL, days=(STOP - TEST).days, windows=[], research=study, rows=rows,
        source=data_credit(demo),
    )
    return receipt(report, details)


def main():
    raw = sys.stdin.buffer.read(LIMIT + 1)
    if len(raw) > LIMIT:
        return 3
    try:
        sys.stdout.buffer.write(rebuild(**json.loads(raw)))
    except DataError as error:
        return 4 if str(error) == "AUDIT_SIGNAL_LEAK" else 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
