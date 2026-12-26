"""Verify registry links offline, export from dev, or rehearse in test with rollback."""

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dataset import ROOT, read_dataset, require_id, verified  # noqa: E402
from indicators import COMBOS  # noqa: E402
from research import BUDGET, NIGHT, TEST, candidate  # noqa: E402
from search import PLAN_SHA, grid  # noqa: E402
from vision import DAY, STOP, SYMBOLS, DataError, sha  # noqa: E402

DLL = ROOT / "apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll"
JOB_FIELDS = {"id", "spec", "dataset", "state", "progress", "attempts", "created_at",
              "updated_at", "lease", "error", "fingerprint"}
RESULT_FIELDS = {"fingerprint", "digest", "variants", "created_at"}


def require(condition, code):
    if not condition:
        raise DataError(code)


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


def check_groups(spec, study, rows, days):
    require(isinstance(study, dict) and type(study.get("model")) is bool
            and type(study.get("budget")) is int and study["budget"] == BUDGET
            and type(study.get("paidCalls")) is int and study["paidCalls"] == 0,
            "REGISTRY_GROUPS")
    expected = {"baseline": BUDGET, "researcher": BUDGET if study["model"] else 0}
    groups = {arm: [] for arm in expected}
    for row in rows:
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
    for row in rows:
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
    for row in rows:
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
    else:
        require(not expected, "REGISTRY_GRID")


def report(root, result):
    digest = require_id(result["digest"])
    folder = root / "search" / digest
    summary = json.loads(verified(folder / "summary.json", digest), object_pairs_hook=unique_fields)
    spec = checked_spec(summary["spec"])
    rows = summary["rows"]
    require(summary["fingerprint"] == result["fingerprint"]
            and summary["protocol"] == PLAN_SHA
            and type(result["variants"]) is int and 1 <= result["variants"] <= 160
            and isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("id"), str)
                                               for r in rows)
            and len(rows) == result["variants"] == len({r["id"] for r in rows}),
            "REGISTRY_RESULT")
    check_rows(spec, summary, rows)
    for row in rows:
        key = row["id"]
        body = json.loads(verified(folder / (key + ".json"), row["hash"]), object_pairs_hook=unique_fields)
        require(body["id"] == key, "REGISTRY_VARIANT")
        if spec["mode"] == "research":
            metrics = body.get("metrics")
            require(isinstance(metrics, dict) and type(metrics.get("cycles")) is int
                    and metrics["cycles"] == row["cycles"], "REGISTRY_CRITIC")
    if spec["mode"] == "validation":
        verified(folder / "bootstrap.json", summary["bootstrap"])
    return summary["dataset"], spec


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "REGISTRY_SCHEMA")
    return fields


def verify(root, data):
    archive = json.loads(data, object_pairs_hook=unique_fields)
    require(isinstance(archive, dict) and set(archive) == {"schema", "jobs", "results"}
            and type(archive["schema"]) is int and archive["schema"] == 1
            and isinstance(archive["jobs"], list) and isinstance(archive["results"], list)
            and archive["jobs"] and archive["results"], "REGISTRY_SCHEMA")
    seen, versions, linked, results = set(), set(), set(), {}
    for result in archive["results"]:
        require(set(result) == RESULT_FIELDS, "REGISTRY_SCHEMA")
        timestamp(result["created_at"])
        key = require_id(result["fingerprint"])
        require(key not in results, "REGISTRY_DUPLICATE")
        results[key] = report(root, result)
    for job in archive["jobs"]:
        require(set(job) == JOB_FIELDS, "REGISTRY_SCHEMA")
        ident = uuid.UUID(job["id"])
        require(ident.int and str(ident) == job["id"] and ident not in seen, "REGISTRY_DUPLICATE")
        seen.add(ident)
        require(job["state"] in ("failed", "cancelled", "completed") and job["lease"] is None,
                "REGISTRY_ACTIVE")
        require(job["error"] is None or re.fullmatch(r"[A-Z_]{1,48}", job["error"]),
                "REGISTRY_ERROR")
        require(timestamp(job["created_at"]) <= timestamp(job["updated_at"])
                and type(job["attempts"]) is int and 0 <= job["attempts"] <= 3
                and type(job["progress"]) is int and 0 <= job["progress"] <= 100,
                "REGISTRY_JOB")
        spec = checked_spec(job["spec"])
        if spec["mode"] == "research":
            day = datetime.strptime(spec["day"], "%Y-%m-%d").date().isoformat()
            require(spec == dict(NIGHT, day=day), "REGISTRY_SPEC")
        else:
            grid(spec)
        version = require_id(job["dataset"])
        validation = spec["mode"] == "validation"
        if (version, validation) not in versions:
            read_dataset(root / "validation" if validation else root, version, validation=validation)
            versions.add((version, validation))
        key = job["fingerprint"]
        if job["state"] == "completed":
            require(job["attempts"] > 0 and job["progress"] == 100
                    and results.get(key) == (version, spec), "REGISTRY_LINK")
            linked.add(key)
        else:
            require(key is None, "REGISTRY_LINK")
    require(linked == set(results), "REGISTRY_ORPHAN")
    return dict(jobs=len(seen), results=len(results), datasets=len(versions), sha256=sha(data))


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


def execute(action, root, file, digest=None):
    if action == "export":
        require(file.name.endswith(".registry.local.json") and not file.exists(),
                "REGISTRY_DESTINATION")
        data = database(action, b"")
    else:
        require(action in ("verify", "drill"), "REGISTRY_ACTION")
        data = verified(file, require_id(digest))
    info = verify(root, data)
    if action == "export":
        with file.open("xb") as out:
            out.write(data)
        verified(file, info["sha256"])
    elif action == "drill":
        require(database(action, data) == b"ROLLED_BACK", "REGISTRY_DRILL")
    return dict(info, status={"verify": "VERIFIED", "drill": "ROLLED_BACK",
                             "export": "EXPORTED"}[action])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "verify", "drill"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    try:
        result = execute(args.action, args.root, args.file, args.sha256)
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError,
            subprocess.SubprocessError):
        print('{"error":"REGISTRY_INVALID"}', file=sys.stderr)
    else:
        print(json.dumps(result))
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
