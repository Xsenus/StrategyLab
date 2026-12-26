"""Cross-check a verified L32 experiment against a standalone .NET decimal replay."""

import argparse
from collections import Counter
from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np

import compare_methods as methods
from dataset import ROOT, read_dataset
from research import review
from search import compact
from verify_methods import artifact, require, verify
from vision import DataError, NUMBER, SYMBOLS, sha

DLL = ROOT / "checks/MethodsAudit/bin/Release/net10.0/MethodsAudit.dll"
LOCAL_REPLAY = ROOT / "src/search_checkpoint.py"
CENT = Decimal("0.01")
CASES = ((10, 1), (20, 1), (10, 2))
INITIAL_USDT = 10_000.0


def invoke(symbol, bars, rules):
    source = []
    for b in bars:
        values = {k: b[k] for k in ("close", "high", "low", "volume")}
        require(all(NUMBER.fullmatch(v) for v in values.values()), "METHODS_AUDIT_BAR")
        source.append(dict(day=b["day_utc"], **values))
    request = dict(symbol=symbol, bars=source, rules=rules)
    allowed = ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
               "DOTNET_ROOT", "DOTNET_ROOT_X64", "LD_LIBRARY_PATH")
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
    with tempfile.TemporaryDirectory() as work:
        result = subprocess.run(["dotnet", str(DLL)], cwd=work, env=env, input=compact(request),
                                capture_output=True, timeout=90)
    require(result.returncode == 0, "METHODS_AUDIT_ENGINE")
    output = json.loads(result.stdout, parse_float=Decimal)
    require(output["symbol"] == symbol and isinstance(output["runs"], list),
            "METHODS_AUDIT_IDENTITY")
    return output["runs"]


def amount(value):
    require(type(value) in (Decimal, int, float), "METHODS_AUDIT_NUMBER")
    number = Decimal(str(value))
    require(number.is_finite(), "METHODS_AUDIT_NUMBER")
    return number


def differences(expected, observed, close):
    changed = []
    for field in ("day", "signalDay", "signal", "held", "action"):
        x, y = expected[field], observed[field]
        if type(x) is not type(y) or x != y:
            changed.append(field)
    with localcontext() as context:
        context.prec = 96
        for field in ("cash", "cost", "notional", "quantity", "equity"):
            delta = abs(amount(expected[field]) - amount(observed[field]))
            if field == "quantity":
                delta *= Decimal(close)
            if delta > CENT:
                changed.append(field)
    return changed


def check_idea(idea, ledgers, benchmarks):
    """Recover results from the checked marks, ignoring replay's metrics and daily vectors."""
    def equity(ledger):
        return np.array([INITIAL_USDT] + [row["equity"] for row in ledger])

    def daily(values):
        return values[1:] / values[:-1] - 1

    def drawdown(values):
        return float(100 * (1 - values / np.maximum.accumulate(values)).max())

    def check(fields, code):
        require(compact({k: idea[k] for k in fields}) == compact(fields), code)

    base, stress, late = ledgers
    hold, costly = benchmarks
    balances, hold_balances = equity(base), equity(hold)
    # Late execution still uses the ordinary 10 bps hold reference.
    hold_returns = daily(hold_balances)
    excess = daily(balances) - hold_returns
    actions = Counter(row["action"] for row in base)
    metrics = dict(
        edge=float(excess.mean() * 10_000),
        stress=float((daily(equity(stress)) - daily(equity(costly))).mean() * 10_000),
        late=float((daily(equity(late)) - hold_returns).mean() * 10_000),
        net=float(100 * (balances[-1] / INITIAL_USDT - 1)),
        dd=drawdown(balances), holdDD=drawdown(hold_balances), cycles=actions["SELL"],
    )
    check(metrics, "METHODS_AUDIT_METRICS")
    check(dict(buys=actions["BUY"], blocked=actions["BLOCKED"],
               executable=actions["BUY"] > 0 and actions["BLOCKED"] == 0,
               targets=sha(bytes(row["signal"] for row in base[:-1]))), "METHODS_AUDIT_EXECUTION")
    identity = {key: idea[key] for key in ("id", "symbol", "family", "period")}
    critic = review(dict(**identity, **metrics), excess * 10_000, idea["seed"])
    check(dict(critic=critic), "METHODS_AUDIT_CRITIC")


def reconcile(symbol, bars, evidence):
    # The first two runs are the buy-and-hold references for both arms.
    entries = [("benchmark", dict(id="hold", family="hold", period=0,
                                  ledgers=evidence["benchmarks"][symbol]))]
    entries.extend((arm, row) for arm in methods.ARMS for row in evidence[arm]
                   if row["symbol"] == symbol)
    rules = [dict(family=row["family"], period=row["period"]) for _, row in entries]
    observed = invoke(symbol, bars, rules)
    require(len(observed) == 2 + 3 * (len(entries) - 1), "METHODS_AUDIT_COUNT")
    runs = iter(observed)
    benchmarks = []
    for (arm, idea), rule in zip(entries, rules, strict=True):
        ledgers, reports = [], []
        if arm == "benchmark":
            weights = [1] * len(bars)
            cases = CASES[:2]
        else:
            weights = methods.strategy(bars, idea["family"], idea["period"])
            cases = CASES
        for (bps, lag), digest in zip(cases, idea["ledgers"], strict=True):
            actual = next(runs)
            identity = {k: actual[k] for k in ("rule", "bps", "lag")}
            require(compact(identity) == compact(dict(rule=rule, bps=bps, lag=lag)),
                    "METHODS_AUDIT_IDENTITY")
            targets = weights if lag == 1 else [0] + weights[:-1]
            ledger = methods.run_case(bars, targets, bps)[1]
            require(sha(compact(ledger)) == digest, "METHODS_AUDIT_LEDGER")
            rows = actual["rows"]
            require(isinstance(rows, list) and len(rows) == len(ledger) == 366,
                    "METHODS_AUDIT_CALENDAR")
            ledgers.append(ledger)
            issues = []
            for i, (row, other) in enumerate(zip(ledger, rows, strict=True), methods.TRAIN_END):
                expected = dict(row, day=bars[i]["day_utc"], signalDay=bars[i - lag]["day_utc"])
                fields = differences(expected, other, bars[i]["close"])
                if fields:
                    issues.append(dict(day=expected["day"], fields=fields))
            reports.append(dict(symbol=symbol, arm=arm, id=idea["id"], bps=bps, lag=lag,
                                days=len(ledger), ledgerSha256=digest, differences=issues))
        if arm == "benchmark":
            benchmarks = ledgers
        else:
            check_idea(idea, ledgers, benchmarks)
        yield from reports


def audit(root, version, reports, digest):
    require(DLL.is_file(), "BUILD_METHODS_AUDIT_RELEASE")
    binary = sha(DLL.read_bytes())
    replay = sha(LOCAL_REPLAY.read_bytes())
    proof = verify(root, version, reports, digest)
    saved = artifact(reports.resolve() / digest, "primary.json", proof["evidenceSha256"])
    evidence = json.loads(saved)
    series = read_dataset(root, version, validation=False)
    runs = [r for s in SYMBOLS for r in reconcile(s, series[s], evidence)]
    require(len(runs) == 76, "METHODS_AUDIT_COUNT")
    require(sha(DLL.read_bytes()) == binary and sha(LOCAL_REPLAY.read_bytes()) == replay,
            "METHODS_AUDIT_BUILD_CHANGED")
    errors = sum(len(r["differences"]) for r in runs)
    result = dict(status="BLOCKED" if errors else "MATCH", scope="development-only",
                  dataset=version, summarySha256=digest, evidenceSha256=proof["evidenceSha256"],
                  engineSha256=binary, verifierSha256=sha(Path(__file__).read_bytes()),
                  localReplaySha256=replay, toleranceUsdt=str(CENT), scenarios=len(runs),
                  days=sum(r["days"] for r in runs), differingDays=errors, runs=runs)
    if proof.get("demo") is True:
        result["demo"] = True
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--dataset", required=True, help="Pinned development dataset SHA-256")
    cli.add_argument("--reports", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Pinned L32 summary SHA-256")
    args = cli.parse_args(argv)
    try:
        result = audit(args.root, args.dataset, args.reports, args.sha256)
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError,
            ImportError, AttributeError, IndexError, subprocess.SubprocessError):
        print("METHODS_AUDIT_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "MATCH" else 1


if __name__ == "__main__":
    sys.exit(main())
