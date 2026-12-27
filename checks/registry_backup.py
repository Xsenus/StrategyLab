"""Verify registry links offline, export from dev, or rehearse in test with rollback."""

import argparse
from contextlib import contextmanager
import csv
from datetime import datetime
from functools import cache
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bundle_files import Members, regular  # noqa: E402
from dataset import ROOT, require_id, verified  # noqa: E402
from idea_evidence import check_passport, check_report_scope, recorded_catalog, semantic_rule  # noqa: E402
from indicators import COMBOS, FAMILIES  # noqa: E402
from morning import night_id, timestamp as postgres_time  # noqa: E402
from research import BUDGET, NIGHT, TEST, candidate  # noqa: E402
from review_packet import candidates, check_statistics, check_summary  # noqa: E402
from search import PLAN_SHA, grid, protocol  # noqa: E402
from snapshot_copy import check_copy  # noqa: E402
from vision import DAY, STOP, SYMBOLS, DataError, encode, sha  # noqa: E402

DLL = ROOT / "apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll"
JOB_FIELDS = {"id", "spec", "dataset", "state", "progress", "attempts", "created_at",
              "updated_at", "lease", "error", "fingerprint"}
RESULT_FIELDS = {"fingerprint", "digest", "variants", "created_at"}
INPUT_ERRORS = (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError,
                RecursionError, csv.Error, subprocess.SubprocessError)


@contextmanager
def at(**location):
    """Attach structured context on failure. Never parse filenames out of exceptions."""
    try:
        yield location
    except INPUT_ERRORS as error:
        error.registry_location = location | getattr(error, "registry_location", {})
        raise


def require(condition, code, **location):
    if not condition:
        error = DataError(code)
        error.registry_location = location
        raise error


class RegistryJobError(DataError):
    """Let a calendar review identify an affected observation without logging UUIDs."""
    def __init__(self, code, day, job_id):
        super().__init__(code)
        self.day = day
        self.job_id = job_id


class NightIdentityError(RegistryJobError):
    def __init__(self, day, job_id):
        super().__init__("TRIAL_NIGHT_ID", day, job_id)


class RegistryClockError(RegistryJobError):
    def __init__(self, job):
        super().__init__("REGISTRY_TIME", job["spec"].get("day"), job["id"])


def registry_time(job, value):
    try:
        return postgres_time(value, "REGISTRY_TIME")
    except DataError as exc:
        raise RegistryClockError(job) from exc


def timestamp(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "REGISTRY_TIME")
    return dt


def checked_spec(spec):
    # Dict equality alone treats 20.0 as 20 and True as 1. Check both
    # documents before comparing the job to its published result.
    require(isinstance(spec, dict) and all(type(spec.get(k)) is int for k in ("min", "max", "step")),
            "REGISTRY_SPEC")
    return spec


def finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def check_critic(row, days):
    critic, reasons = row.get("critic"), row.get("reasons")
    require(isinstance(critic, dict) and critic.get("verdict") == row["status"]
            and isinstance(reasons, list) and reasons and reasons == critic.get("reasons")
            and all(isinstance(reason, str) and reason.strip() for reason in reasons)
            and type(row.get("cycles")) is int and row["cycles"] >= 0,
            "REGISTRY_CRITIC")
    # Newer workers attach this note after review(), including in fallback
    # mode. Validate it separately from the critic's own measurements.
    if "leakage" in critic:
        critic = dict(critic)
        note = critic.pop("leakage")
        require(isinstance(note, dict)
                and set(note) == {"trainingThrough", "diagnosticDays", "signalCheck",
                                  "independentPeriod", "warning"}
                and note["trainingThrough"] == str(TEST - DAY)
                and type(note["diagnosticDays"]) is int and note["diagnosticDays"] == days
                and note["signalCheck"] == "prefix-replay" and note["independentPeriod"] is False
                and isinstance(note["warning"], str) and note["warning"].strip(), "REGISTRY_CRITIC")
    # review() has exactly one short form. A partial set of measurements
    # must never turn a truncated full critique into a valid fallback.
    if critic == {"verdict": "INSUFFICIENT", "reasons": ["Модуль критика недоступен."]}:
        return
    require(set(critic) == {"verdict", "reasons", "nDays", "nCycles", "lowerBps",
                            "quietBps", "volatileBps"}
            and type(critic["nDays"]) is int and critic["nDays"] == days
            and type(critic["nCycles"]) is int and critic["nCycles"] == row["cycles"]
            and finite_number(critic["lowerBps"]), "REGISTRY_CRITIC")
    quiet, volatile = critic["quietBps"], critic["volatileBps"]
    require((quiet is None and volatile is None)
            or (finite_number(quiet) and finite_number(volatile)), "REGISTRY_CRITIC")


def check_totals(totals, group, size):
    fields = ("count", "positive", "investigate")
    require(isinstance(totals, dict) and all(type(totals.get(k)) is int for k in fields)
            and totals["count"] == len(group) == size and "meanEdge" in totals,
            "REGISTRY_GROUPS")
    edges = [row.get("edge") for row in group]
    require(all(finite_number(value) for value in edges)
            and totals["positive"] == sum(value > 0 for value in edges)
            and totals["investigate"] == sum(row["status"] == "INVESTIGATE" for row in group),
            "REGISTRY_GROUPS")
    if not group:
        require(totals["meanEdge"] is None, "REGISTRY_GROUPS")
        return
    # search.py computes totals before sorting. Use the morning report's
    # tolerance to allow a different summation order in the saved document.
    try:
        mean = math.fsum(edges) / size
    except OverflowError as error:
        raise DataError("REGISTRY_GROUPS") from error
    require(finite_number(totals["meanEdge"]) and math.isclose(
        totals["meanEdge"], mean, rel_tol=1e-12, abs_tol=1e-10), "REGISTRY_GROUPS")


def identity(row, *, grid_rows=None):
    symbol, family, period = (row.get(k) for k in ("symbol", "family", "period"))
    require(symbol in SYMBOLS and family in FAMILIES and type(period) is int, "TRIAL_RULE")
    if grid_rows is None:
        require(5 <= period <= 120, "TRIAL_RULE")
    else:
        # The registered validation grid also has 125- and 150-day neighbors.
        key = symbol, family, period, row["core"]
        require(type(row["core"]) is bool and key in grid_rows, "TRIAL_GRID")
    canonical = candidate(symbol, family, period)
    require(row.get("id") == canonical["id"], "TRIAL_ID")
    rule = semantic_rule(symbol, family, period)
    return dict(**canonical, semanticKey=sha(encode(rule)))


@cache
def research_pool():
    return frozenset(candidate(s, f, n)["id"] for s in SYMBOLS for f in COMBOS
                     for n in range(NIGHT["min"], NIGHT["max"] + 1))


def night_pool(study, training):
    pool = research_pool()
    previous = study.get("previous")
    require(isinstance(previous, list) and all(isinstance(k, str) and k in pool for k in previous)
            and len(previous) == len(set(previous)), "TRIAL_PREVIOUS")
    # Training includes single indicators. Only combined rules count against
    # the pool, and a previous pick can also occur in this night's training.
    excluded = set(previous) | {r["id"] for r in training if r["family"] in COMBOS}
    require(type(study.get("excluded")) is int and study["excluded"] == len(excluded)
            and type(study.get("available")) is int and study["available"] == len(pool) - len(excluded),
            "TRIAL_POOL")
    return pool - excluded


def night_selection(study, rows):
    calibration = study.get("training")
    require(isinstance(calibration, list), "TRIAL_TRAINING")
    training = []
    for number, row in enumerate(calibration, 1):
        with at(training=number):
            require(isinstance(row, dict), "TRIAL_TRAINING")
            training.append(identity(row))
    expected = {(s, f) for s in SYMBOLS for f in FAMILIES}
    require(len(training) == len(expected)
            and {(r["symbol"], r["family"]) for r in training} == expected, "TRIAL_TRAINING")
    available = night_pool(study, training)
    picks = set()
    for number, row in enumerate(rows, 1):
        require(row["id"] in available and row["id"] not in picks, "TRIAL_NIGHT", row=number)
        picks.add(row["id"])
    return training


def check_groups(spec, study, rows, days):
    require(isinstance(study, dict) and type(study.get("model")) is bool
            and type(study.get("budget")) is int and study["budget"] == BUDGET
            and type(study.get("paidCalls")) is int and study["paidCalls"] == 0,
            "REGISTRY_GROUPS")
    expected = {"baseline": BUDGET, "researcher": BUDGET if study["model"] else 0}
    groups = {arm: [] for arm in expected}
    for number, row in enumerate(rows, 1):
        with at(row=number):
            proposal = row.get("proposal")
            require(row["core"] and row["family"] in COMBOS
                    and NIGHT["min"] <= row["period"] <= NIGHT["max"]
                    and row.get("status") in ("INSUFFICIENT", "REJECT", "INVESTIGATE")
                    and isinstance(proposal, dict) and proposal.get("id") == row["id"]
                    and proposal.get("day") == spec["day"] and "prediction" in proposal,
                    "REGISTRY_GROUPS")
            arm, prediction = proposal.get("arm"), proposal["prediction"]
            require((arm == "baseline" and prediction is None)
                    or (arm == "researcher" and finite_number(prediction)), "REGISTRY_GROUPS")
            groups[arm].append(row)
    arms = study.get("arms")
    require(isinstance(arms, dict) and arms.keys() == expected.keys(), "REGISTRY_GROUPS")
    for arm, size in expected.items():
        require(len(groups[arm]) == size, "REGISTRY_GROUPS")
    require(type(days) is int and days == (STOP - TEST).days, "REGISTRY_CRITIC")
    for number, row in enumerate(rows, 1):
        with at(row=number):
            check_critic(row, days)
    require(len({"leakage" in row["critic"] for row in rows}) == 1, "REGISTRY_CRITIC")
    for arm, size in expected.items():
        check_totals(arms[arm], groups[arm], size)


def check_rows(spec, summary, rows):
    # The result count and all file digests can agree even if a row is missing.
    # Use the registered grid, including its long validation neighbors.
    night = spec["mode"] == "research"
    if not night:
        require("research" not in summary and all("proposal" not in row for row in rows), "REGISTRY_GRID")
    expected = None if night else set(grid(spec))
    for number, row in enumerate(rows, 1):
        with at(row=number):
            symbol, family, period, core = (row.get(k) for k in ("symbol", "family", "period", "core"))
            require(symbol in SYMBOLS and isinstance(family, str) and type(period) is int
                    and type(core) is bool and row["id"] == candidate(symbol, family, period)["id"],
                    "REGISTRY_GRID")
            if expected is not None:
                item = (symbol, family, period, core)
                require(item in expected, "REGISTRY_GRID")
                expected.remove(item)
                if spec["mode"] == "explore":
                    require(row.get("status") == "EXPLORE", "REGISTRY_GRID")
                elif core:
                    require(row.get("status") in ("REVIEW", "REJECTED", "INSUFFICIENT"), "REGISTRY_GRID")
                else:
                    require(row.get("status") == "NEIGHBOR", "REGISTRY_GRID")
    if night:
        require(summary.get("first") == str(TEST) and summary.get("last") == str(STOP - DAY),
                "REGISTRY_CRITIC")
        check_groups(spec, summary.get("research"), rows, summary.get("days"))
        study = summary["research"]
        night_selection(study, rows)
        catalog_id = recorded_catalog(study, summary["dataset"])
        for number, row in enumerate(rows, 1):
            with at(row=number):
                check_passport(row["proposal"], row, study, catalog_id)
    else:
        require(not expected, "REGISTRY_GRID")


def check_metrics(row, detail, *, night):
    """Match the six fields copied by search() and count only executed trades."""
    code = "REGISTRY_METRICS"
    metrics = detail.get("metrics")
    require(isinstance(metrics, dict) and type(metrics.get("cycles")) is int
            and type(row.get("cycles")) is int and metrics["cycles"] == row["cycles"],
            "REGISTRY_CRITIC" if night else code, field="cycles")
    for field, key in (("net", "net_pct"), ("dd", "max_dd_pct"), ("turnover", "turnover"),
                       ("sharpe", "sharpe")):
        require(field in row and key in metrics, code, field=field)
        left, right = row[field], metrics[key]
        if field == "sharpe" and left is None and right is None:
            continue
        require(finite_number(left) and finite_number(right) and left == right, code, field=field)

    trades = detail.get("trades")
    require(isinstance(trades, list), code, field="trades")
    fills = 0
    for number, trade in enumerate(trades, 1):
        require(isinstance(trade, dict) and finite_number(trade.get("fee")), code, trade=number, field="fee")
        if trade.get("action") == "BLOCKED":
            require(trade["fee"] == 0, code, trade=number, field="fee")
            continue
        # The account starts in cash and has at most one open position.
        require(trade.get("action") == ("BUY" if fills % 2 == 0 else "SELL"),
                code, trade=number, field="action")
        require(trade["fee"] > 0, code, trade=number, field="fee")
        fills += 1
    require(type(row.get("fills")) is int and type(metrics.get("fills")) is int
            and fills == row["fills"] == metrics["fills"], code, field="fills")
    require(fills // 2 == row["cycles"], code, field="cycles")


def verified_summary(root, result):
    digest = require_id(result["digest"])
    folder = root / "search" / digest
    summary_path = f"search/{digest}/summary.json"
    with at(file=summary_path):
        summary = json.loads(verified(folder / "summary.json", digest), object_pairs_hook=unique_fields)
        spec = checked_spec(summary["spec"])
        rows = summary["rows"]
        require(summary["fingerprint"] == result["fingerprint"]
                and summary["protocol"] == PLAN_SHA
                and type(result["variants"]) is int and 1 <= result["variants"] <= 160
                and isinstance(rows, list) and len(rows) == result["variants"], "REGISTRY_RESULT")
        ids = set()
        for number, row in enumerate(rows, 1):
            require(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] not in ids,
                    "REGISTRY_RESULT", row=number)
            ids.add(row["id"])
        check_rows(spec, summary, rows)
    for number, row in enumerate(rows, 1):
        key = row["id"]  # Canonical candidate checked by check_rows above.
        with at(row=number, file=f"search/{digest}/{key}.json"):
            body = json.loads(verified(folder / (key + ".json"), row["hash"]), object_pairs_hook=unique_fields)
            require(isinstance(body, dict) and body.get("id") == key, "REGISTRY_VARIANT")
            check_metrics(row, body, night=spec["mode"] == "research")
    if spec["mode"] == "validation":
        with at(file=f"search/{digest}/bootstrap.json"):
            samples = verified(folder / "bootstrap.json", summary["bootstrap"])
            maxima = json.loads(samples, object_pairs_hook=unique_fields)
        with at(file=summary_path):
            # Use the packet's rules and error codes even without a freeze.
            # verified_snapshot separately binds this dataset to the job.
            plan = protocol()
            check_summary(plan, summary, require_id(summary["dataset"]), "BUNDLE_PACKET")
            candidates(summary)
            check_statistics(rows, maxima, plan)
    return summary


def report(root, result):
    """Check one standalone report without assuming it is the first night."""
    summary = verified_summary(root, result)
    return summary["dataset"], summary["spec"]


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "REGISTRY_SCHEMA")
    return fields


def check_dataset(root, version, validation, locate):
    if locate:
        with at() as member:
            return check_copy(root, version, validation, member)
    return check_copy(root, version, validation, {})


def verified_snapshot(root, data, *, locate=False, allow_unpublished=False):
    # Use the same regular-file and directory checks as the portable bundle.
    if isinstance(root, Path):
        root = Members(root, None, {})
    archive = json.loads(data, object_pairs_hook=unique_fields)
    require(isinstance(archive, dict) and set(archive) == {"schema", "jobs", "results"}
            and type(archive["schema"]) is int and archive["schema"] == 1
            and isinstance(archive["jobs"], list) and isinstance(archive["results"], list)
            and archive["jobs"] and (archive["results"] or allow_unpublished), "REGISTRY_SCHEMA")
    seen, versions, days = set(), {}, {}
    results, links = {}, {}
    for number, result in enumerate(archive["results"], 1):
        with at(result=number):
            require(set(result) == RESULT_FIELDS, "REGISTRY_SCHEMA")
            key = require_id(result["fingerprint"])
            require(key not in results, "REGISTRY_DUPLICATE")
            results[key] = number, result
    for number, job in enumerate(archive["jobs"], 1):
        with at(job=number):
            require(set(job) == JOB_FIELDS, "REGISTRY_SCHEMA")
            ident = uuid.UUID(job["id"])
            require(ident.int and str(ident) == job["id"] and ident not in seen, "REGISTRY_DUPLICATE")
            seen.add(ident)
            require(job["state"] in ("failed", "cancelled", "completed") and job["lease"] is None,
                    "REGISTRY_ACTIVE")
            require(job["error"] is None or re.fullmatch(r"[A-Z_]{1,48}", job["error"]),
                    "REGISTRY_ERROR")
            require(type(job["attempts"]) is int and 0 <= job["attempts"] <= 3
                    and (job["state"] != "failed" or job["attempts"] > 0)
                    and type(job["progress"]) is int and 0 <= job["progress"] <= 100,
                    "REGISTRY_JOB")
            spec = checked_spec(job["spec"])
            if spec["mode"] == "research":
                day = datetime.strptime(spec["day"], "%Y-%m-%d").date().isoformat()
                require(spec == dict(NIGHT, day=day), "REGISTRY_SPEC")
                # Failed and cancelled nights reserve their day but add no ideas.
                require(day not in days, "TRIAL_DAY", firstJob=days.get(day))
                days[day] = number
            else:
                grid(spec)
            if job["state"] == "completed" and job["error"] is not None:
                raise RegistryJobError("REGISTRY_ERROR", spec.get("day"), job["id"])
            updated = registry_time(job, job["updated_at"])
            require(registry_time(job, job["created_at"]) <= updated, "REGISTRY_JOB")
            version = require_id(job["dataset"])
            validation = spec["mode"] == "validation"
            if (version, validation) not in versions:
                versions[version, validation] = check_dataset(root, version, validation, locate)
            key = job["fingerprint"]
            if job["state"] == "completed":
                require(job["attempts"] > 0 and job["progress"] == 100 and key in results,
                        "REGISTRY_LINK")
                # A reused grid result may predate the job. Every linked job
                # must finish after (or at) publication, even on a cache hit.
                result_number, result = results[key]
                with at(result=result_number):
                    if registry_time(job, result["created_at"]) > updated:
                        raise RegistryClockError(job)
                link = (version, spec)
                first, expected = links.setdefault(key, (number, link))
                require(expected == link, "REGISTRY_LINK", firstJob=first)
            else:
                require(key is None, "REGISTRY_LINK")
    # A duplicate date still reports both row numbers, in either order.
    # Failed and cancelled research must reserve the same ID as a retry.
    for day, number in days.items():
        job_id = archive["jobs"][number - 1]["id"]
        if job_id != night_id(day):
            with at(job=number):
                raise NightIdentityError(day, job_id)
    for key, (number, _) in results.items():
        require(key in links, "REGISTRY_ORPHAN", result=number)

    # Keep the original positions even though we check nights in calendar
    # order. A result shared by several jobs is checked once, at its first link.
    def research_day(key):
        _, (_, spec) = links[key]
        return spec.get("day", "")

    previous = {}
    for key in sorted(links, key=research_day):
        job_number, link = links[key]
        result_number, result = results[key]
        with at(job=job_number, result=result_number):
            summary = verified_summary(root, result)
            with at(file=f"search/{result['digest']}/summary.json"):
                require(link == (summary["dataset"], summary["spec"]), "REGISTRY_LINK")
                demo = versions[link[0], link[1]["mode"] == "validation"]
                check_report_scope(summary, demo, "REGISTRY_SCOPE")
                if summary["spec"]["mode"] == "research":
                    declared = set(summary["research"]["previous"])
                    if declared != previous.keys():
                        missing = previous.keys() - declared
                        with at(missingIdeas=len(missing), extraIdeas=len(declared - previous.keys())) as place:
                            if missing:
                                place["sourceJob"] = min(previous[idea] for idea in missing)
                            raise DataError("TRIAL_HISTORY")
                    previous.update((row["id"], job_number) for row in summary["rows"])
    return archive, dict(jobs=len(seen), results=len(results), datasets=len(versions), sha256=sha(data))


def read_previous(previous, previous_digest):
    require((previous is None) == (previous_digest is None), "TRIAL_PREVIOUS_HASH")
    return verified(regular(previous), require_id(previous_digest)) if previous is not None else None


def check_previous(archive, earlier):
    # Both exports are from a drained queue. Terminal jobs and published
    # results are immutable, but the array order and new entries can differ.
    for collection, key, label in (("jobs", "id", "job"), ("results", "fingerprint", "result")):
        current = {row[key]: (i, row) for i, row in enumerate(archive[collection], 1)}
        for number, row in enumerate(earlier[collection], 1):
            with at(**{label: number}):
                require(row[key] in current, "TRIAL_REGISTRY_CHANGED", change="missing")
                index, value = current[row[key]]
                if encode(value) != encode(row):
                    # Both schemas have already been checked. Report a field
                    # name only, never its original or replacement value.
                    field = next(k for k in sorted(row) if encode(row[k]) != encode(value[k]))
                    with at(change="changed", field=field, **{"current" + label.title(): index}):
                        raise DataError("TRIAL_REGISTRY_CHANGED")


def verify_registry(root, data, *, previous=None, locate=False, allow_unpublished=False):
    # The attempt ledger may start before the first successful run. All other
    # callers still need a publication to exercise backup and restore.
    with at(archive="current"):
        archive, info = verified_snapshot(root, data, locate=locate, allow_unpublished=allow_unpublished)
    if previous is not None and previous != data:
        with at(archive="previous"):
            earlier, _ = verified_snapshot(root, previous, locate=locate, allow_unpublished=allow_unpublished)
            check_previous(archive, earlier)
    return archive, info


def verify(root, data):
    return verified_snapshot(root, data)[1]


def database(action, data):
    require(action in ("export", "drill"), "REGISTRY_ACTION")
    db = "strategylab_dev" if action == "export" else "strategylab_test"
    require(os.getenv("STRATEGYLAB_DATABASE") == db and os.getenv("STRATEGYLAB_PASSWORD"),
            "REGISTRY_COPY_CONFIGURATION")
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
           "DOTNET_ROOT", "DOTNET_ROOT_X64", "LD_LIBRARY_PATH", "STRATEGYLAB_DATABASE",
           "STRATEGYLAB_PASSWORD") if k in os.environ}
    run = subprocess.run(["dotnet", str(DLL), "--registry-copy", action],
                         input=data, capture_output=True, timeout=90, env=env)
    require(run.returncode == 0, "REGISTRY_COPY_FAILED")
    return run.stdout


def execute(action, root, file, digest=None, *, previous=None, previous_digest=None, locate=False):
    require(not locate or action == "verify", "REGISTRY_ACTION")
    with at(archive="previous"):
        earlier = read_previous(previous, previous_digest)
    exporting = action in ("export", "export-attempts")
    if exporting:
        require(file.name.endswith(".registry.local.json") and not file.exists(),
                "REGISTRY_DESTINATION")
        data = database("export", b"")
    else:
        require(action in ("verify", "drill"), "REGISTRY_ACTION")
        with at(archive="current"):
            data = verified(regular(file), require_id(digest))
    _, info = verify_registry(root, data, previous=earlier, locate=locate,
                              allow_unpublished=action == "export-attempts")
    if previous is not None:
        info["checkedPreviousRegistry"] = previous_digest
    if exporting:
        with file.open("xb") as out:
            out.write(data)
        verified(file, info["sha256"])
    elif action == "drill":
        require(database(action, data) == b"ROLLED_BACK", "REGISTRY_DRILL")
    return dict(info, status={"verify": "VERIFIED", "drill": "ROLLED_BACK",
                             "export": "EXPORTED", "export-attempts": "ATTEMPTS_EXPORTED"}[action])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "export-attempts", "verify", "drill"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--previous-registry", type=Path, help="Previous full registry export to preserve")
    parser.add_argument("--previous-sha256", help="Independently retained SHA-256 of that export")
    parser.add_argument("--locate", action="store_true",
                        help="Verify only. Show the archive, one-based positions and relative file on failure.")
    args = parser.parse_args()
    if args.locate and args.action != "verify":
        parser.error("--locate requires verify")
    try:
        result = execute(args.action, args.root, args.file, args.sha256,
                         previous=args.previous_registry, previous_digest=args.previous_sha256,
                         locate=args.locate)
    except INPUT_ERRORS as error:
        code = str(error).split()[0] if isinstance(error, DataError) else "REGISTRY_INVALID"
        problem = {"error": code}
        if args.locate:
            problem["location"] = getattr(error, "registry_location", {})
        print(json.dumps(problem), file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
