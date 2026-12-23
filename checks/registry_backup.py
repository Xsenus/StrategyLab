"""Verify registry links offline, export from dev, or rehearse in test with rollback."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dataset import ROOT, read_dataset, require_id, verified  # noqa: E402
from research import NIGHT  # noqa: E402
from search import PLAN_SHA, grid  # noqa: E402
from vision import DataError, sha  # noqa: E402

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


def report(root, result):
    digest = require_id(result["digest"])
    folder = root / "search" / digest
    summary = json.loads(verified(folder / "summary.json", digest), object_pairs_hook=unique_fields)
    spec = checked_spec(summary["spec"])
    rows = summary["rows"]
    require(summary["fingerprint"] == result["fingerprint"]
            and summary["protocol"] == PLAN_SHA
            and type(result["variants"]) is int and 1 <= result["variants"] <= 160
            and len(rows) == result["variants"] == len({r["id"] for r in rows}),
            "REGISTRY_RESULT")
    for row in rows:
        key = row["id"]
        require(re.fullmatch(r"(BTC|ETH)-[a-z]{2,12}(-and-[a-z]{2,12})?-[0-9]{1,3}", key),
                "REGISTRY_VARIANT")
        body = json.loads(verified(folder / (key + ".json"), row["hash"]), object_pairs_hook=unique_fields)
        require(body["id"] == key, "REGISTRY_VARIANT")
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
