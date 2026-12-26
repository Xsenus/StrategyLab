"""Sync and backtest the predeclared development window. Never places orders."""

import argparse
import csv
import io
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from dataset import ROOT, latest, publish, read_dataset, sync
from portfolio import COSTS, INITIAL, WINDOWS, evaluate
from vision import DAY, SCORE, START, STOP, TERMS, DataError, encode, sha


def csv_bytes(records, *, columns=None):
    stream = io.StringIO()
    writer = csv.DictWriter(
        stream, fieldnames=columns or list(records[0]), lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(records)
    return stream.getvalue().encode()


def report(version, summary, *, demo=False):
    lines = [
        "# StrategyLab · Историческая проверка" + (" · DEMO" if demo else ""),
        "",
        f"Окно разработки с {SCORE} по {STOP - DAY} UTC. Прогрев с {START}.",
        f"Запуск каждого варианта с {INITIAL:,.0f} USDT. Пары оцениваются отдельно.",
        "Сигнал предыдущего закрытия исполняется на следующем закрытии. "
        "Издержки заданы в базисных пунктах от оборота на каждой стороне.",
        "В столбце «Итог» позиция оценена по последней цене. «С выходом» включает условную продажу.",
        "Просадка рассчитана по дневным закрытиям. Сравнение с удержанием дано в процентных пунктах.",
        "Это проверка методики, без независимой оценки на будущих периодах.",
        "",
        "| Пара | Правило | Окно | Б.п. | Итог, % | С выходом, % | Макс. просадка, % | К удержанию, п.п. | Сделки |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary:
        exit_value = r["liquidated_pct"]
        closed = "—" if exit_value is None else f"{exit_value:.2f}"
        lines.append(
            f"| {r['symbol']} | {r['rule']} | {r['lookback'] or '—'} | {r['cost_bps']} "
            f"| {r['net_pct']:.2f} | {closed} | {r['max_dd_pct']:.2f} | {r['vs_hold_pp']:+.2f} | {r['fills']} |"
        )
    lines.extend(
        [
            "",
            f"Версия данных `{version}`.",
            "",
            "[Метрики](results.csv) · [Сделки](trades.csv) · [По дням](trace.csv) · [Состав запуска](manifest.json)",
            "",
            "DEMO · Синтетические свечи StrategyLab." if demo else
            f"Рассчитано по дневным свечам [Binance Vision]({TERMS}). "
            "[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) "
            "и условия Binance Vision. Для личного исследования.",
            "",
        ]
    )
    return "\n".join(lines).encode()


def backtest(root, version):
    series = read_dataset(root, version)
    demo = getattr(series, "demo", False)
    warmup = (SCORE - START).days
    summary, trace = evaluate(series, warmup)
    trades = [row for row in trace if row["action"] in ("BUY", "SELL")]
    outputs = {
        "results.csv": csv_bytes(summary),
        "trace.csv": csv_bytes(trace),
        "trades.csv": csv_bytes(trades, columns=list(trace[0])),
        "report.md": report(version, summary, demo=demo),
    }
    sources = [
        "history",
        "portfolio",
        "lab",
        "lean_sma",
        "qt_reference",
        "dataset",
        "vision",
    ]
    meta = dict(
        status="DEVELOPMENT_ONLY",
        dataset=version,
        start=str(SCORE),
        end=str(STOP - DAY),
        warmup=warmup,
        windows=WINDOWS,
        cost_bps=COSTS,
        initial_usdt=INITIAL,
        lag_bars=1,
        last_bar="mark only, liquidation shown separately",
        scenarios=len(summary),
        scored_rows=len(trace),
        fills=len(trades),
        python=platform.python_version(),
        pandas=pd.__version__,
        numpy=np.__version__,
        code={
            name: sha((ROOT / "src" / (name + ".py")).read_bytes()) for name in sources
        },
        files={name: sha(data) for name, data in outputs.items()},
        data_credit="Binance Vision, CC BY-NC-SA 4.0",
        terms=TERMS,
    )
    if demo:
        meta.update(demo=True, data_credit="DEMO · StrategyLab", terms=None)
    manifest = encode(meta)
    folder = root / "reports" / sha(manifest)
    publish(folder, {**outputs, "manifest.json": manifest})
    return dict(
        status=meta["status"],
        **({"demo": True} if demo else {}),
        dataset=version,
        scenarios=len(summary),
        scored_rows=len(trace),
        fills=len(trades),
        report=str(folder / "report.md"),
    )


def default_root():
    if os.getenv("STRATEGYLAB_DATA"):
        return Path(os.environ["STRATEGYLAB_DATA"])
    local = ROOT / "history.local.json"
    if local.exists():
        return Path(json.loads(local.read_bytes())["root"])
    return ROOT / "runs" / "history"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "sync", "replay"])
    parser.add_argument(
        "--root", type=Path, help="Private dataset and result directory"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Recheck remote checksums now"
    )
    parser.add_argument("--dataset", help="Replay a pinned release instead of latest")
    opts = parser.parse_args()
    if (opts.dataset is not None and opts.action != "replay") or (
        opts.refresh and opts.action == "replay"
    ):
        parser.error("--dataset is for replay, --refresh is for run/sync")
    try:
        root = (opts.root or default_root()).resolve()
        if opts.action == "replay":
            version = latest(root) if opts.dataset is None else opts.dataset
        else:
            version = sync(root, opts.refresh)
        result = (
            dict(status="READY", dataset=version)
            if opts.action == "sync"
            else backtest(root, version)
        )
        print(json.dumps(result))
        return 0
    except (
        DataError,
        OSError,
        ValueError,
        KeyError,
        ArithmeticError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(json.dumps(dict(status="FAILED", error=str(exc))), file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
