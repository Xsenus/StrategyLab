"""Verify a pinned M1 development release and historical report offline. Never grants data rights."""

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import compare_lean  # noqa: E402
from contracts import unique_object  # noqa: E402
import dataset  # noqa: E402
from dataset import ROOT, require_id, verified  # noqa: E402
from explain_methods import source  # noqa: E402
import history  # noqa: E402
import lean_replay  # noqa: E402
import vision  # noqa: E402
from vision import DAY, SCORE, START, STOP, SYMBOLS, DataError, encode, sha  # noqa: E402


OUTPUTS = {"results.csv", "trace.csv", "trades.csv", "report.md"}
HISTORY_MODULES = ("history", "portfolio", "lab", "lean_sma", "qt_reference", "dataset", "vision")
COMPARISON_MODULES = ("compare_lean", "lean_replay", "search", *HISTORY_MODULES[1:])


def require(ok, code):
    if not ok:
        raise DataError(code)


def metadata(path, digest):
    return json.loads(verified(path, digest), object_pairs_hook=unique_object)


def code_hashes(modules):
    return {name: sha((dataset.ROOT / "src" / (name + ".py")).read_bytes()) for name in modules}


class EnvironmentMismatch(DataError):
    """Describe the first mismatching report using only names from the local verifier."""
    def __init__(self, stage, saved, modules, versions):
        super().__init__("M1_ENVIRONMENT")
        code = saved["code"]
        self.details = dict(stage=stage, modules=[],
                            versions=[k for k, v in versions.items() if saved.get(k) != v])
        if isinstance(code, dict):
            self.details["modules"] = [k for k, v in modules.items() if code.get(k) != v]
            if code.keys() - modules.keys():
                self.details["unexpectedModules"] = True
        else:
            self.details["invalidModuleMap"] = True


def check_environment(stage, saved, names, **versions):
    modules = code_hashes(names)
    # Keep the original short-circuit order for incomplete manifests.
    if saved["code"] != modules or any(saved[k] != v for k, v in versions.items()):
        raise EnvironmentMismatch(stage, saved, modules, versions)


def producer(commit, hashes):
    """Bind the report's seven module digests to local Git objects without loading their code."""
    require(isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit), "M1_COMMIT")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")

    def git(*args):
        try:
            return subprocess.check_output(["git", "--no-replace-objects", "-C", ROOT, *args],
                                           env=env, timeout=15, stderr=subprocess.PIPE)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DataError("M1_COMMIT") from exc

    require(git("cat-file", "-t", commit).strip() == b"commit", "M1_COMMIT")
    shallow = git("rev-parse", "--is-shallow-repository").strip() != b"false"
    files = {}
    for name in HISTORY_MODULES:
        path = f"src/{name}.py"
        digest = sha(git("cat-file", "blob", f"{commit}:{path}"))
        require(digest == hashes[name], "M1_PRODUCER")
        change = None
        if not shallow:
            raw = git("log", "-1", "--no-show-signature", "--no-notes", "--encoding=UTF-8",
                      "--format=%H%x00%an%x00%aI", commit, "--", path)
            try:
                rev, author, when = raw.decode("utf-8").rstrip("\r\n").split("\0")
            except ValueError as exc:
                raise DataError("M1_COMMIT") from exc
            change = dict(commit=rev, author=author, authoredAt=when)
        files[path] = dict(sha256=digest, lastChange=change)
    return dict(revision=commit, shallow=shallow, files=files)


def utc(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise DataError("M1_UTC") from None
    require(stamp.tzinfo == UTC and stamp.isoformat(timespec="seconds") == value, "M1_UTC")
    return stamp


def rights(release, report, demo):
    # These fields describe an attribution in a saved document, not an approval.
    fields = (
        (release, "usage", "Binance Vision, local personal research", "StrategyLab synthetic data (DEMO)"),
        (release, "license", "CC BY-NC-SA 4.0 + Vision Dataset Terms", None),
        (release, "terms", vision.TERMS, None),
        (report, "data_credit", "Binance Vision, CC BY-NC-SA 4.0", "DEMO · StrategyLab"),
        (report, "terms", vision.TERMS, None),
    )
    missing = []
    for doc, key, declared, synthetic in fields:
        if demo:
            require(key in doc and doc[key] == synthetic, "M1_SCOPE")
        elif doc.get(key) in (None, ""):
            missing.append(("release." if doc is release else "report.") + key)
        else:
            require(doc[key] == declared, "M1_ATTRIBUTION")
    return dict(status="DEMO" if demo else "ABSENT" if missing else "DECLARED",
                usage=release.get("usage"), license=release.get("license"), terms=release.get("terms"),
                missing=missing, storagePermissionVerified=False, ownerApprovalVerified=False,
                notice="Указание лицензии не подтверждает право на хранение или использование данных.")


def check_source(root, version, release, *, validation=False):
    # L05 can inspect either supplied release. M1 itself always uses development.
    stop = vision.VALIDATION_END if validation else STOP
    profile = "vision-spot/validation-2021-2023/v1" if validation else dataset.PROFILE
    demo = dataset._demo_release(release)
    marked = dataset._marked(root)
    require(demo or not marked, "M1_SCOPE")
    require(release["profile"] == profile and set(release["series"]) == set(SYMBOLS),
            "M1_VALIDATION" if validation else "M1_DEVELOPMENT")
    available = ("Artificial daily candles for offline exercises only" if demo else
                 "estimated at next UTC midnight, historical publication times unknown")
    require(release["calendar"] == "1d UTC 24/7" and release["available_utc"] == available
            and release["excluded"] == f"Before warmup and from {stop} UTC onwards", "M1_CALENDAR")
    created = utc(release["created_utc"])
    require(created <= datetime.now(UTC), "M1_UTC")
    months = list(vision.months(validation))
    require(len(months) == (65 if validation else 29) and (stop - START).days == (1956 if validation else 861)
            and (SCORE - START).days == 130,
            "M1_CALENDAR")
    # Check paths before the common readers open their pinned dependencies.
    for symbol in SYMBOLS:
        item = release["series"][symbol]
        require(item.get("demo", demo) is demo, "M1_SCOPE")
        folder = root / "snapshots" / require_id(item["id"])
        dataset._check_release(folder, {"manifest.json", "source.csv", "bars.csv"})
        require(isinstance(item["pages"], list) and len(item["pages"]) == len(months), "M1_MONTHS")
        for month, page in zip(months, item["pages"], strict=True):
            received = utc(page["ingested_utc"])
            require(date.fromisoformat(page["last"]) < received.date() and received <= created, "M1_UTC")
            filename = vision.endpoint(symbol, month, validation).rsplit("/", 1)[1]
            dataset._check_release(root / "archives" / require_id(page["sha256"]),
                                   {filename, filename + ".CHECKSUM"})

    series = dataset.read_dataset(root, version, validation=validation)
    quality = {}
    coverage, sources = {}, {}
    for symbol, bars in series.items():
        # This also checks URL, month boundaries, every checksum, every ZIP
        # member and the source-to-bar correspondence for all OHLCV fields.
        proof = source(root, version, symbol, bars, verify_archives=True, validation=validation)
        sources[symbol] = proof
        snapshot = proof["snapshot"]
        meta = metadata(root / "snapshots" / snapshot / "manifest.json", proof["manifestSha256"])
        source_hash = proof["sourceSha256"]
        require(snapshot == sha(f"StrategyLab/daily-v1/{stop}/{source_hash}".encode()), "M1_SNAPSHOT")
        require(all(None not in bar and all(vision.NUMBER.fullmatch(bar[key])
                    for key in ("open", "high", "low", "close", "volume")) for bar in bars), "M1_BARS")
        facts = dict(rows=len(bars), first=str(START), last=str(stop - DAY), duplicates=0,
                     zero_volume_days=sum(row["tradable"] == "false" for row in bars))
        expected = dict(schema="daily-v1", id=snapshot, venue="BINANCE", symbol=symbol, timeframe="1d",
                        source_sha256=source_hash, bars_sha256=proof["barsSha256"], as_of_utc=str(stop), **facts)
        require(encode(meta) == encode(expected), "M1_SNAPSHOT")
        quality[symbol] = dict(**facts, gaps=0, rejected=0, archives_verified=len(months))
        received = [page["ingestedUtc"] for page in proof["archives"].values()]
        coverage[symbol] = dict(snapshot=snapshot, archives=len(months), sourceSha256=source_hash,
                                barsSha256=proof["barsSha256"], earliestIngestionUtc=min(received),
                                latestIngestionUtc=max(received), **facts)
    require(sha(encode(quality)) == release["quality_sha256"], "M1_QUALITY")
    return series, sources, dict(status="MATCH", profile=release["profile"], calendar=release["calendar"],
                        qualitySha256=release["quality_sha256"], archivesVerified=len(months) * len(coverage),
                        createdUtc=release["created_utc"], availability=available, pairs=coverage)


def check_history(root, version, report, series, release):
    folder = root / "reports" / report
    dataset._check_release(folder, OUTPUTS | {"manifest.json"})
    saved = metadata(folder / "manifest.json", report)
    require(saved.get("demo", False) is series.demo, "M1_SCOPE")
    attribution = rights(release, saved, series.demo)
    require(saved["dataset"] == version and set(saved["files"]) == OUTPUTS, "M1_REPORT")
    check_environment("history", saved, HISTORY_MODULES, python=platform.python_version(),
                      numpy=np.__version__, pandas=pd.__version__)

    # Replay in memory, without history.backtest's publication step.
    summary, trace = history.evaluate(series, 130)
    trades = [row for row in trace if row["action"] in ("BUY", "SELL")]
    expected = dict(status="DEVELOPMENT_ONLY", start=str(SCORE), end=str(STOP - DAY), warmup=130,
                    windows=history.WINDOWS, cost_bps=[10, 20], initial_usdt=10000.0, lag_bars=1,
                    last_bar="mark only, liquidation shown separately", scenarios=32,
                    scored_rows=32 * 731, fills=len(trades))
    require(len(summary) == 32 and len(trace) == expected["scored_rows"]
            and encode({key: saved[key] for key in expected}) == encode(expected), "M1_REPORT")
    outputs = {
        "results.csv": history.csv_bytes(summary),
        "trace.csv": history.csv_bytes(trace),
        "trades.csv": history.csv_bytes(trades, columns=list(trace[0])),
        "report.md": history.report(version, summary, demo=series.demo),
    }
    for name, fresh in outputs.items():
        require(verified(folder / name, saved["files"][name]) == fresh, "M1_REPLAY")
    result = dict(status="REPRODUCED", report=report, first=str(SCORE), last=str(STOP - DAY),
                  warmupDays=130, costsBps=[10, 20], scenarios=len(summary), scoredRows=len(trace),
                  fills=len(trades), blocked=sum(row["action"] == "BLOCKED" for row in trace), files=saved["files"])
    return attribution, summary, trace, result, saved["code"]


def replay_lean(version, series, engine, *, validation=False):
    """Compare raw journals in memory, using only the trusted local Release installation."""
    def check_build():
        try:
            for name in ("StrategyLab.Lean.dll", "QuantConnect.Common.dll", "QuantConnect.Indicators.dll"):
                binary = lean_replay.DLL.parent / name
                require(sha(binary.read_bytes()) == engine["binaries"][name], "M1_LEAN_BUILD")
        except OSError as exc:
            raise DataError("M1_LEAN_BUILD") from exc

    check_build()
    for symbol in SYMBOLS:
        bars = [dict(day=b["day_utc"], close=b["close"], volume=b["volume"]) for b in series[symbol]]
        request = dict(dataset=version, mode="validation" if validation else "development", symbol=symbol, bars=bars,
                       rules=lean_replay.rules_for(symbol, validation))
        raw = lean_replay.invoke(request, raw=True)
        require(sha(raw) == engine["files"][symbol[:3] + ".json"], "M1_LEAN_REPLAY")
    check_build()


def check_lean(root, version, comparison, series, *, rerun=False, validation=False):
    mode = "validation" if validation else "development"
    scenarios, days = (36, 1095) if validation else (32, 731)
    if comparison is None:
        return dict(status="NOT_CHECKED")
    folder = root / "reports" / "comparison" / comparison
    dataset._check_release(folder, {"comparison.json"})
    saved = metadata(folder / "comparison.json", comparison)
    require(saved["dataset"] == version and saved["mode"] == mode
            and saved["status"] == "MATCH", "M1_COMPARISON")
    check_environment("comparison", saved, COMPARISON_MODULES, python=sys.version.split()[0])
    replay = require_id(saved["replay"])
    folder = root / "reports" / "lean" / replay
    files = {symbol[:3] + ".json" for symbol in SYMBOLS}
    dataset._check_release(folder, files | {"manifest.json"})
    engine = metadata(folder / "manifest.json", replay)
    require(engine["dataset"] == version and engine["mode"] == mode
            and engine["engine"] == "LEAN portfolio" and set(engine["files"]) == files
            and set(engine["binaries"]) == {"StrategyLab.Lean.dll", "QuantConnect.Common.dll",
                                            "QuantConnect.Indicators.dll"}, "M1_LEAN")
    for digest in engine["binaries"].values():
        require_id(digest)
    cases = []
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = json.loads(verified(folder / name, engine["files"][name]),
                         object_pairs_hook=unique_object, parse_float=Decimal)
        require((doc["engine"], doc["dataset"], doc["symbol"], doc["mode"]) ==
                ("QuantConnect", version, symbol, mode), "M1_LEAN")
        cases.extend(compare_lean.reconcile(symbol, series[symbol], validation, doc["scenarios"]))
    expected = dict(cases=cases, scenarios=scenarios, bars=scenarios * days, differences=0, first_error=None,
                    tolerance_usdt=float(compare_lean.TOLERANCE))
    require(len(cases) == scenarios and all(not case["issues"] and case["bars"] == days for case in cases)
            and encode({key: saved[key] for key in expected}) == encode(expected), "M1_COMPARISON")
    if rerun:
        replay_lean(version, series, engine, validation=validation)
    return dict(status="MATCH", comparison=comparison, replay=replay, scenarios=scenarios, bars=scenarios * days,
                engineRerun=rerun, binariesVerified=rerun)


def review(root, version, report, comparison=None, *, html=None, rerun_lean=False, commit=None):
    require(type(rerun_lean) is bool and (not rerun_lean or comparison is not None), "M1_LEAN_OPTIONS")
    require_id(version)
    require_id(report)
    if comparison is not None:
        require_id(comparison)
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith("\\\\"), "M1_PATH")
    folder = root / "versions" / version
    dataset._check_release(folder, {"manifest.json", "quality.json"})
    release = metadata(folder / "manifest.json", version)
    series, sources, coverage = check_source(root, version, release)
    declarations, summary, trace, result, hashes = check_history(root, version, report, series, release)
    lean = check_lean(root, version, comparison, series, rerun=rerun_lean)
    review_result = dict(schema="m1-review-v1", scope="demo" if series.demo else "origin_unverified",
                         dataset=version, coverage=coverage, history=result, lean=lean, rights=declarations,
                         accepted=False, disclosureAuthorized=False)
    if commit is not None:
        review_result["producer"] = producer(commit, hashes)
    if html is not None:
        from m1_view import export
        review_result["view"] = export(html, root, review_result, sources, series, summary, trace)
    return review_result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path, help="Existing local development history")
    parser.add_argument("--dataset", required=True, help="Pinned SHA-256 of the release manifest")
    parser.add_argument("--report", required=True, help="Pinned SHA-256 of the history report manifest")
    parser.add_argument("--commit", help="Full local Git commit SHA to compare with the seven report modules")
    parser.add_argument("--comparison", help="Pinned development LEAN comparison SHA-256")
    parser.add_argument("--rerun-lean", action="store_true", help="Require the same three binaries and rerun both pairs")
    parser.add_argument("--html", type=Path, help="New offline HTML file outside the data folder")
    args = parser.parse_args(argv)
    try:
        result = review(args.root, args.dataset, args.report, args.comparison, html=args.html,
                        rerun_lean=args.rerun_lean, commit=args.commit)
    except DataError as error:
        print(json.dumps(dict(error=str(error).split()[0])), file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError,
            RuntimeError, subprocess.SubprocessError):
        print('{"error":"M1_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
