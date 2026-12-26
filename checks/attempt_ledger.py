"""Audit one complete registry export plus declared events outside the queue."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

from registry_backup import checked_spec, require, timestamp, unique_fields, verify
from dataset import publish, require_id, verified
from indicators import COMBOS, FAMILIES
from research import BUDGET, candidate
from search import grid
from vision import SYMBOLS, DataError, encode, sha

DECISIONS = {
    "explore": {"EXPLORE"},
    "validation": {"REVIEW", "NEIGHBOR", "REJECTED", "INSUFFICIENT"},
    "research": {"INVESTIGATE", "REJECT", "INSUFFICIENT"},
}


def semantic_rule(symbol, family, period):
    components = sorted(family.split("-and-"))
    return dict(symbol=symbol, period=period, components=components,
                operator="AND" if len(components) > 1 else "single",
                interval="1d", execution="next_close", portfolio="spot_long_or_cash")


def identity(row, *, grid_rows=None):
    symbol, family, period = row["symbol"], row["family"], row["period"]
    require(symbol in SYMBOLS and family in FAMILIES and type(period) is int, "TRIAL_RULE")
    if grid_rows is None:
        require(5 <= period <= 120, "TRIAL_RULE")
    else:
        # The registered validation grid also has 125- and 150-day neighbors.
        key = symbol, family, period, row["core"]
        require(type(row["core"]) is bool and key in grid_rows, "TRIAL_GRID")
    canonical = candidate(symbol, family, period)
    require(row["id"] == canonical["id"], "TRIAL_ID")
    rule = semantic_rule(symbol, family, period)
    return dict(**canonical, semanticKey=sha(encode(rule)))


def event_instant(value):
    """Preserve the final Windows tick when ordering operator declarations."""
    require(isinstance(value, str), "TRIAL_EVENT_TIME")
    match = re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:[.,][0-9]{1,6}([0-9])?0*)?)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)", value
    )
    require(match is not None, "TRIAL_EVENT_TIME")
    try:
        # fromisoformat retains microseconds. The tuple keeps the seventh
        # digit too and compares instants across offsets, not local strings.
        return timestamp(value), int(match[1] or 0)
    except ValueError as error:
        raise DataError("TRIAL_EVENT_TIME") from error


def read_events(events, event_digest, previous_events=None, previous_event_digest=None):
    """Check both pins and the append-only prefix before publishing any ledger."""
    require((events is None) == (event_digest is None), "TRIAL_EVENTS_HASH")
    require((previous_events is None) == (previous_event_digest is None)
            and (previous_events is None or events is not None), "TRIAL_PREVIOUS_EVENTS_HASH")
    if events is None:
        return None
    data = verified(events, require_id(event_digest))
    if previous_events is not None:
        old = verified(previous_events, require_id(previous_event_digest))
        earlier = json.loads(old, object_pairs_hook=unique_fields)
        current = json.loads(data, object_pairs_hook=unique_fields)
        require(isinstance(earlier, list) and isinstance(current, list), "TRIAL_EVENTS")
        # Preserve event order, even for equal timestamps. Canonical encoding
        # ignores JSON whitespace and key order but keeps 20 and 20.0 distinct.
        require(encode(earlier) == encode(current[:len(earlier)]), "TRIAL_EVENTS_CHANGED")
    return data


def declarations(data, job_ids):
    origins, outside, pauses = {}, [], []
    if data is None:
        return origins, outside, pauses
    entries = json.loads(data, object_pairs_hook=unique_fields)
    require(isinstance(entries, list), "TRIAL_EVENTS")
    last, seen, paused = None, set(), False
    for event in entries:
        base = {"event", "kind", "at"}
        key = event["event"]
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) and key not in seen, "TRIAL_EVENT_ID")
        seen.add(key)
        when = event_instant(event["at"])
        require(last is None or when >= last, "TRIAL_EVENT_TIME")
        last = when
        kind = event["kind"]
        if kind == "origin":
            job = event["job"]
            require(set(event) == base | {"job", "source"} and job in job_ids
                    and job not in origins and event["source"] in ("manual", "scheduled"),
                    "TRIAL_ORIGIN")
            origins[job] = event["source"]
            continue
        require(re.fullmatch(r"[A-Z_]{1,48}", event["reason"]), "TRIAL_REASON")
        if kind in ("pause", "resume"):
            require(set(event) == base | {"reason"} and (kind == "pause") != paused,
                    "TRIAL_PAUSE")
            paused = not paused
            pauses.append(event)
            continue
        require(kind in ("rejected", "withdrawn") and set(event) == base | {"reason", "idea"}
                and set(event["idea"]) == {"symbol", "family", "period"}, "TRIAL_MANUAL")
        idea = event["idea"]
        item = identity(candidate(idea["symbol"], idea["family"], idea["period"]))
        outside.append(dict(event, idea=item))
    return origins, outside, pauses


def night_pool(study, training):
    pool = {candidate(s, f, n)["id"] for s in SYMBOLS for f in COMBOS for n in range(5, 121)}
    previous = study["previous"]
    require(isinstance(previous, list) and all(isinstance(k, str) and k in pool for k in previous)
            and len(previous) == len(set(previous)), "TRIAL_PREVIOUS")
    # Training includes single indicators. Only combined rules count against
    # the pool, and a previous pick can also occur in this night's training.
    excluded = set(previous) | {r["id"] for r in training if r["family"] in COMBOS}
    require(type(study["excluded"]) is int and study["excluded"] == len(excluded)
            and type(study["available"]) is int and study["available"] == len(pool) - len(excluded),
            "TRIAL_POOL")
    return pool - excluded


def recorded_catalog(study, dataset):
    # Pre-L29 reports have no catalog or passports. Never reconstruct old
    # source digests from the code installed on the reviewing machine.
    if "catalog" not in study:
        return None
    catalog = study["catalog"]
    require(isinstance(catalog, dict) and catalog.get("schema") == "idea-catalog-v1"
            and catalog.get("dataset") == dataset
            and isinstance(catalog.get("sources"), dict)
            and isinstance(catalog.get("implementation"), dict), "TRIAL_CATALOG")
    for digest in catalog["implementation"].values():
        require(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest), "TRIAL_CATALOG")
    return sha(encode(catalog))


def check_passport(proposal, idea, study, catalog_id):
    if catalog_id is None:
        require("passport" not in proposal, "TRIAL_PASSPORT")
        return
    ticket = proposal.get("passport")
    require(isinstance(ticket, dict) and ticket.get("schema") == "idea-v1"
            and ticket.get("proposedOn") == proposal["day"]
            and ticket.get("catalogSha256") == catalog_id, "TRIAL_PASSPORT")
    require(ticket.get("semanticKey") == idea["semanticKey"], "TRIAL_KEY")
    rule = semantic_rule(idea["symbol"], idea["family"], idea["period"])
    # Canonical JSON distinguishes integers from floats and booleans.
    require(encode({k: ticket.get(k) for k in rule}) == encode(rule), "TRIAL_PASSPORT")
    catalog = study["catalog"]
    for component in ticket["components"]:
        source = catalog["sources"].get(component)
        require(isinstance(source, dict) and isinstance(source.get("modules"), list) and source["modules"]
                and all(isinstance(m, str) and m in catalog["implementation"] for m in source["modules"]),
                "TRIAL_CATALOG")


def published(root, result, *, expected_previous=None):
    folder = root / "search" / require_id(result["digest"])
    raw = verified(folder / "summary.json", result["digest"])
    report = json.loads(raw, object_pairs_hook=unique_fields)
    spec = checked_spec(report["spec"])
    mode = spec["mode"]
    rows, training = [], []
    if mode == "research":
        study = report["research"]
        require(type(study["model"]) is bool
                and type(study["budget"]) is int and study["budget"] == BUDGET
                and type(study["paidCalls"]) is int and study["paidCalls"] == 0, "TRIAL_BUDGET")
        training = [identity(row) for row in study["training"]]
        expected = {(s, f) for s in SYMBOLS for f in FAMILIES}
        require(len(training) == len(expected) and
                {(r["symbol"], r["family"]) for r in training} == expected, "TRIAL_TRAINING")
        available = night_pool(study, training)
        catalog_id = recorded_catalog(study, report["dataset"])
        if expected_previous is not None:
            require(set(study["previous"]) == expected_previous, "TRIAL_HISTORY")
    else:
        expected = set(grid(spec))
    for row in report["rows"]:
        idea = identity(row, grid_rows=None if mode == "research" else expected)
        require(type(row["core"]) is bool and row["status"] in DECISIONS[mode]
                and (row["status"] == "NEIGHBOR") == (not row["core"])
                and isinstance(row["reasons"], list)
                and all(isinstance(s, str) for s in row["reasons"]), "TRIAL_DECISION")
        if mode == "research":
            proposal = row["proposal"]
            arm = proposal["arm"]
            require(row["core"] and idea["id"] in available
                    and arm in ("baseline", "researcher") and proposal["id"] == idea["id"]
                    and proposal["day"] == spec["day"], "TRIAL_NIGHT")
            available.remove(idea["id"])
            check_passport(proposal, idea, study, catalog_id)
        else:
            arm = "grid" if row["core"] else "neighbor"
            expected.remove((row["symbol"], row["family"], row["period"], row["core"]))
        rows.append(dict(**idea, arm=arm, status=row["status"], reasonCount=len(row["reasons"]),
                         detail=require_id(row["hash"])))
    if mode == "research":
        require(Counter(r["arm"] for r in rows) == Counter(
            baseline=BUDGET, researcher=BUDGET if study["model"] else 0
        ), "TRIAL_GROUPS")
    else:
        require(not expected, "TRIAL_GRID")
    return dict(
        fingerprint=result["fingerprint"], digest=result["digest"], mode=mode,
        dataset=report["dataset"], rows=rows, calibration=training,
    )


def reconcile_results(root, jobs, results):
    # verify() has already matched each completed job with a report and
    # validated its spec. Mirror Registry.Previous across all dataset versions.
    by_day = {}
    for job in jobs:
        if job["spec"]["mode"] == "research":
            day = job["spec"]["day"]
            require(day not in by_day, "TRIAL_DAY")
            by_day[day] = job["fingerprint"]
    pending = {r["fingerprint"]: r for r in results}
    checked, previous = {}, set()
    for day in sorted(by_day):
        key = by_day[day]
        if key is not None:
            checked[key] = published(root, pending.pop(key), expected_previous=previous)
            previous.update(row["id"] for row in checked[key]["rows"])
    for key, result in pending.items():
        checked[key] = published(root, result)
    return checked


def check_previous(root, archive, previous):
    # Both exports are from a drained queue. Terminal jobs and published
    # results are immutable, but the array order and new entries can differ.
    verify(root, previous)
    earlier = json.loads(previous, object_pairs_hook=unique_fields)
    for collection, key in (("jobs", "id"), ("results", "fingerprint")):
        current = {row[key]: row for row in archive[collection]}
        for row in earlier[collection]:
            require(encode(current.get(row[key])) == encode(row), "TRIAL_REGISTRY_CHANGED")


def build(root, raw, extra=None, *, previous=None):
    info = verify(root, raw)
    archive = json.loads(raw, object_pairs_hook=unique_fields)
    if previous is not None and previous != raw:
        check_previous(root, archive, previous)
    jobs = sorted(archive["jobs"], key=lambda j: (timestamp(j["created_at"]), j["id"]))
    origins, outside, pauses = declarations(extra, {j["id"] for j in jobs})
    results = reconcile_results(root, jobs, archive["results"])
    requests, first = [], {}
    for job in jobs:
        ref = job["fingerprint"]
        retries = max(job["attempts"] - 1, 0)
        requests.append(dict(
            id=job["id"], source=origins.get(job["id"], "unknown"), spec=job["spec"],
            dataset=job["dataset"], created=job["created_at"], updated=job["updated_at"],
            state=job["state"], reason=job["error"], executions=job["attempts"],
            restarts=retries, result=ref, sameResultAs=first.get(ref),
            published=len(results[ref]["rows"]) if ref else None,
        ))
        if ref:
            first.setdefault(ref, job["id"])
    variants = [row for result in results.values() for row in result["rows"]]
    ideas = {row["semanticKey"] for row in variants}
    manual = {event["idea"]["semanticKey"] for event in outside}
    counts = dict(
        jobs=len(jobs), sources=dict(Counter(r["source"] for r in requests)),
        executions=sum(r["executions"] for r in requests),
        restarts=sum(r["restarts"] for r in requests),
        requestsWithSameResult=sum(r["sameResultAs"] is not None for r in requests),
        unpublishedJobs=sum(r["published"] is None for r in requests),
        distinctResults=len(results), rows=len(variants), distinctPublishedIdeas=len(ideas),
        decisions=dict(Counter(row["status"] for row in variants)),
        calibrationRows=sum(len(r["calibration"]) for r in results.values()),
        manualOutsideQueue=len(outside) if extra is not None else None,
        manualRejected=sum(e["kind"] == "rejected" for e in outside) if extra is not None else None,
        pauses=sum(p["kind"] == "pause" for p in pauses) if extra is not None else None,
        distinctIdeasIncludingManual=len(ideas | manual) if extra is not None else None,
    )
    return dict(schema="attempts-v1", registry=info["sha256"],
                declarations=sha(extra) if extra is not None else None,
                counts=counts, requests=requests, results=results, manual=outside, pauses=pauses)


def export(root, archive, digest, events=None, event_digest=None, *, previous=None, previous_digest=None,
           previous_events=None, previous_event_digest=None):
    require((previous is None) == (previous_digest is None), "TRIAL_PREVIOUS_HASH")
    raw = verified(archive, require_id(digest))
    extra = read_events(events, event_digest, previous_events, previous_event_digest)
    earlier = verified(previous, require_id(previous_digest)) if previous is not None else None
    record = build(root, raw, extra, previous=earlier)
    body = encode(record)
    path = root.resolve() / "attempts" / sha(body)
    require(path.resolve() == path, "TRIAL_PATH")
    publish(path, {"ledger.json": body})
    receipt = dict(ledger=str(path / "ledger.json"), sha256=path.name, counts=record["counts"])
    if previous is not None:
        receipt["checkedPreviousRegistry"] = previous_digest
    if previous_events is not None:
        receipt["checkedPreviousEvents"] = previous_event_digest
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--events", type=Path)
    parser.add_argument("--events-sha256")
    parser.add_argument("--previous-events", type=Path, help="Older trusted version of the event log")
    parser.add_argument("--previous-events-sha256", help="Pinned SHA-256 of that event log")
    parser.add_argument("--previous-registry", type=Path, help="Previous full registry export to preserve")
    parser.add_argument("--previous-sha256", help="Independently retained SHA-256 of that export")
    args = parser.parse_args()
    try:
        result = export(args.root, args.registry, args.sha256, args.events, args.events_sha256,
                        previous=args.previous_registry, previous_digest=args.previous_sha256,
                        previous_events=args.previous_events, previous_event_digest=args.previous_events_sha256)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
        print(str(error) if isinstance(error, DataError) else "TRIAL_INPUT", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
