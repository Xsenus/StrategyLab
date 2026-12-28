"""Manual development-only batches. Never call a model or extend search-v1."""

import argparse
from datetime import datetime
import itertools
import json
from pathlib import Path

from dataset import latest, read_dataset
from history import default_root
from language_lab import ZONE, evaluate, neighbors, package
from language_model import key
from search_checkpoint import compact
from strategy_catalog import FAMILIES
from vision import SYMBOLS, sha


def batch(rules, periods, instruments):
    if (
        not 1 <= len(rules) * len(periods) * len(instruments) <= 160
        or any(len(set(group)) != len(group) for group in (rules, periods, instruments))
        or any(f not in FAMILIES for f in rules)
        or any(s not in SYMBOLS for s in instruments)
        or any(type(n) is not int or not 5 <= n <= 120 for n in periods)
    ):
        raise ValueError("INVALID_CATALOG_BATCH")
    return [
        dict(
            id=key(symbol, family, n),
            symbol=symbol,
            family=family,
            period=n,
            neighbors=neighbors(n),
            arm="manual",
            challenge="both",
            why=None,
        )
        for symbol, family, n in itertools.product(instruments, rules, periods)
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--rules", nargs="+")
    parser.add_argument("--periods", nargs="+", type=int)
    parser.add_argument("--symbol", choices=["BTC", "ETH", "ALL"], default="ALL")
    args = parser.parse_args()
    if args.list:
        print("\n".join(FAMILIES))
        return
    if not args.rules or not args.periods:
        parser.error("Specify --rules and --periods")
    instruments = [s for s in SYMBOLS if args.symbol in (s[:3], "ALL")]
    picks = batch(args.rules, args.periods, instruments)
    root = default_root()
    version = latest(root)
    plan = dict(
        schema="manual-catalog-v1",
        day=datetime.now(ZONE).date().isoformat(),
        dataset=version,
        picks=picks,
        model=None,
        runtime=None,
        seed=7321,
        code={
            name: sha(Path(__file__).with_name(name + ".py").read_bytes())
            for name in (
                "catalog_search",
                "language_lab",
                "strategy_catalog",
                "indicators",
                "language_model",
                "overfit",
                "portfolio",
                "search",
                "search_checkpoint",
                "verify_research",
            )
        },
    )
    folder = root / "catalog" / sha(compact(plan))
    package(folder / "input", "plan.json", plan)
    report = evaluate(plan, read_dataset(root, version, validation=False))
    report["schema"] = "manual-results-v1"
    package(folder / "output", "summary.json", report, manual=True)
    print(
        json.dumps(
            dict(variants=len(picks), report=str(folder / "output" / "summary.json"))
        )
    )


if __name__ == "__main__":
    main()
