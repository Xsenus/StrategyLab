"""Verify the panel's pinned validation registration in a full registry copy."""

from decimal import Decimal
import json

from compare_lean import TOLERANCE, reconcile
from dataset import read_dataset, require_id, verified
from lean_replay import rules_for
from registry_backup import require, unique_fields
from review_packet import describe
from search import FIXED, PLAN_SHA, grid, protocol
from vision import SYMBOLS, encode, sha


def read(path, digest, **options):
    return json.loads(verified(path, require_id(digest)), object_pairs_hook=unique_fields, **options)


def panel_bytes(record):
    # Study.Format uses declaration order, camelCase and compact JSON. The
    # fixed passport, digests, GUID and rule identifiers contain only ASCII.
    return json.dumps(record, separators=(",", ":"), allow_nan=False).encode("ascii")


def study_bytes(spec, version):
    # PostgreSQL jsonb can reorder fields. Rebuild the declaration order of
    # Spec in Contracts.cs before computing the panel's study identifier.
    passport = {key: spec[key] for key in ("mode", "symbol", "family", "min", "max", "step")}
    budget = len(grid(spec))
    return panel_bytes(dict(passport=passport, dataset=version, budget=budget)), budget


def check_comparison(root, version, comparison, replay):
    reports = root / "reports"
    result = read(reports / "comparison" / comparison / "comparison.json", comparison)
    folder = reports / "lean" / replay
    manifest = read(folder / "manifest.json", replay)
    require(manifest["dataset"] == version and manifest["mode"] == "validation"
            and manifest["engine"] == "LEAN portfolio"
            and set(manifest["files"]) == {symbol[:3] + ".json" for symbol in SYMBOLS},
            "BUNDLE_LEAN")
    # Use the saved reports and the exact validation snapshot. The normal
    # compare() command would publish a new comparison with today's code hashes.
    series = read_dataset(root / "validation", version, validation=True)
    cases = []
    for symbol in SYMBOLS:
        name = symbol[:3] + ".json"
        doc = read(folder / name, manifest["files"][name], parse_float=Decimal)
        require(doc["dataset"] == version and doc["mode"] == "validation"
                and doc["engine"] == "QuantConnect" and doc["symbol"] == symbol
                and encode([c["rule"] for c in doc["scenarios"]]) == encode(rules_for(symbol, True)),
                "BUNDLE_LEAN")
        cases.extend(reconcile(symbol, series[symbol], True, doc["scenarios"]))
    expected = dict(status="MATCH", mode="validation", dataset=version, replay=replay,
                    scenarios=len(cases), bars=sum(c["bars"] for c in cases), differences=0,
                    first_error=None, tolerance_usdt=float(TOLERANCE), cases=cases)
    require(not any(c["issues"] for c in cases)
            and encode({k: result[k] for k in expected}) == encode(expected), "BUNDLE_COMPARISON")
    return expected["bars"]


def verify_registration(root, data, digest):
    """Only call after registry_backup.verify has validated every job and result."""
    studies = root / "studies"
    raw = verified(studies / "freezes" / (PLAN_SHA + ".json"), require_id(digest))
    entry = json.loads(raw, object_pairs_hook=unique_fields)
    require(entry["protocol"] == PLAN_SHA and entry["disclosureAuthorized"] is False, "BUNDLE_FREEZE")
    # A cached result may belong to more than one run. Never choose by digest alone.
    archive = json.loads(data, object_pairs_hook=unique_fields)
    run = next((r for r in archive["jobs"] if r["id"] == entry["runId"]), None)
    require(run is not None and run["state"] == "completed" and run["error"] is None
            and encode(run["spec"]) == encode(FIXED) and run["dataset"] == entry["dataset"],
            "BUNDLE_FREEZE_RUN")
    result = next(r for r in archive["results"] if r["fingerprint"] == run["fingerprint"])
    plan = protocol()
    require(result["digest"] == entry["search"] and result["variants"] == plan["universe"]
            and plan["holdout_enabled"] is False, "BUNDLE_FREEZE_RUN")
    version = run["dataset"]
    study, budget = study_bytes(FIXED, version)
    require(budget == result["variants"], "BUNDLE_STUDY")
    study_id = sha(study)
    require(entry["studyId"] == study_id and (studies / (study_id + ".json")).read_bytes() == study,
            "BUNDLE_STUDY")
    search = result["digest"]
    summary = read(root / "search" / search / "summary.json", search)
    comparison, replay = require_id(entry["comparison"]), require_id(entry["lean"])
    packet = describe(plan, summary, search, comparison, replay)
    saved = read(root / "reports" / "review" / PLAN_SHA / "packet.json", entry["packet"])
    require(encode(saved) == encode(packet), "BUNDLE_PACKET")
    candidate = packet["selected"]["id"] if packet["selected"] else None
    expected = dict(studyId=study_id, runId=run["id"], protocol=PLAN_SHA, dataset=version,
                    search=search, packet=entry["packet"], comparison=comparison, lean=replay,
                    status=packet["status"], candidate=candidate, disclosureAuthorized=False)
    require(panel_bytes(expected) == raw, "BUNDLE_FREEZE")
    bars = check_comparison(root, version, comparison, replay)
    return dict(sha256=digest, studyId=study_id, runId=run["id"], status=packet["status"],
                candidate=candidate, disclosureAuthorized=False, bars=bars)
