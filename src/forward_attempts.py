"""Reconstruct every scored Forward training trial from a pinned frozen plan."""

import argparse
import json
import random
import re
import sys
from pathlib import Path

import forward
import forward_evolution as evolution
import forward_feed as feed
import forward_rules as rules
from dataset import _check_release, bounded_bytes, publish, require_id
from history import default_root
from search_checkpoint import compact
from vision import encode, sha

LIMIT = 2 * 1024 * 1024
SCHEMA = "forward-attempts-v1"


def _plan(root, digest):
    folder = root / "forward" / "plan"
    _check_release(folder, {"report.json", "sha256"})
    plan, key = forward.read(folder)
    if key != require_id(digest) or sha(compact(plan)) != key:
        raise ValueError("FORWARD_PLAN_HASH")
    rules.validate(plan)
    if len(feed.ASSETS) != 50 or len(plan["rows"]) != 50:
        raise ValueError("FORWARD_UNIVERSE")
    return plan


def _training_only(root, rows):
    # feed.load follows the manifest's until value. Check all 50 scopes before
    # the first archive read, even when the supplied plan has a matching hash.
    for index, asset in enumerate(feed.ASSETS):
        row = rows[asset]
        if row["seed"] != rules.CONFIG["seed"] + index:
            raise ValueError("FORWARD_ATTEMPT_SEED")
        pin = require_id(row["training"])
        path = root / "forward" / "market" / "snapshots" / pin / "manifest.json"
        raw = bounded_bytes(path, 2**20, "FORWARD_SIZE")
        if sha(raw) != pin:
            raise ValueError("FORWARD_MANIFEST")
        meta = json.loads(raw)
        if (
            type(meta) is not dict
            or raw != encode(meta)
            or meta.get("asset") != asset
            or meta.get("schema") != feed.SCHEMA
            or meta.get("first") != rules.START.isoformat()
            or meta.get("until") != rules.CUT.isoformat()
        ):
            raise ValueError("FORWARD_TRAINING_ONLY")


def _rank(row):
    # The original tie-break uses generation order of the parameter fields,
    # which differs from their alphabetical order in compact JSON.
    return -row["train"]["score"], tuple(row["gene"][k] for k in evolution.SPACE)


def _trials(asset, bars, seed, context):
    """Replay the search control loop, keeping the discarded candidates too."""
    population = rules.CONFIG["population"]
    size = max(2, population // 4)
    data = evolution._prepare(bars, rules.predict, seed)
    rng = random.Random(seed)
    seen = {}
    records, elites, windows, history = [], [], [], []
    for generation in range(1, rules.CONFIG["generations"] + 1):
        start = len(records)
        for slot in range(population):
            duplicates = []
            for _ in range(256):
                gene = evolution._offspring(rng, elites, slot)
                identity = tuple(gene[k] for k in evolution.SPACE)
                if identity not in seen:
                    break
                duplicates.append(seen[identity])
            else:
                raise ValueError("EVOLUTION_DUPLICATES")
            attempt = len(records) + 1
            seen[identity] = attempt
            key = sha(compact([asset, gene]))
            train = evolution._assess(bars, data, gene, rules.simulate)
            signals = int(evolution._signals(data, gene)["mask"].sum())
            records.append(
                dict(
                    asset=asset,
                    trial=attempt,
                    generation=generation,
                    slot=slot + 1,
                    source="random" if not elites or slot % 8 == 0 else "crossover",
                    duplicateOf=duplicates,
                    key=key,
                    computation=sha(compact([context, key])),
                    gene=gene,
                    train=train,
                    signals=signals,
                    skippedVolume=signals - train["trades"],
                )
            )
        ranked = sorted(records, key=_rank)
        for rank, row in enumerate(ranked, 1):
            if row["trial"] > start:
                row["rankAtGeneration"] = rank
        elites = [r["gene"] for r in ranked[:size]]
        leader = ranked[0]
        history.append(
            dict(
                generation=generation,
                trials=len(records),
                side=leader["gene"]["side"],
                model=leader["gene"]["model"],
                **{
                    k: leader["train"][k]
                    for k in ("score", "trades", "netPct", "drawdownPct", "stressPct")
                },
            )
        )
        batch = records[start:]
        windows.append(
            dict(
                generation=generation,
                leader=leader["trial"],
                elite=[row["trial"] for row in ranked[:size]],
                duplicateDraws=sum(len(row["duplicateOf"]) for row in batch),
                withoutTrades=sum(row["train"]["trades"] == 0 for row in batch),
                positiveStress=sum(row["train"]["stressPct"] > 0 for row in batch),
                skippedVolume=sum(row["skippedVolume"] for row in batch),
            )
        )
    for rank, row in enumerate(ranked, 1):
        row["finalRank"] = rank
        row["selected"] = rank == 1
    summary = dict(
        winner=leader["gene"],
        key=leader["key"],
        trials=len(records),
        train=leader["train"],
        folds=data["folds"],
        fitted=data["fitted"],
        history=history,
    )
    return summary, records, windows


def _replay(root, digest):
    driver = forward.code_hash("forward_attempts")
    plan = _plan(root, digest)
    _training_only(root, plan["rows"])
    files, contracts, rows = {}, {}, {}
    for index, asset in enumerate(feed.ASSETS):
        expected = plan["rows"][asset]
        pin = expected["training"]
        bars = feed.load(root, asset, pin)
        rules.check_bars(bars, rules.CUT)
        prefix = rules.fingerprint(bars, rules.CUT)
        if prefix != expected["prefix"]:
            raise ValueError("FORWARD_TRAINING_CHANGED")
        seed = rules.CONFIG["seed"] + index
        context = sha(compact([asset, pin, seed, rules.CONFIG, plan["versions"]]))
        summary, records, windows = _trials(asset, bars, seed, context)
        row = dict(**summary, seed=seed, training=pin, prefix=prefix)
        if compact(row) != compact(expected):
            raise ValueError("FORWARD_ATTEMPT_MISMATCH")
        rows[asset] = row
        body = b"".join(compact(r) + b"\n" for r in records)
        files[asset + ".jsonl"] = body
        contracts[asset] = dict(
            sha256=sha(body),
            context=context,
            training=pin,
            prefix=prefix,
            seed=seed,
            folds=row["folds"],
            fitted=row["fitted"],
            winner=row["key"],
            trials=len(records),
            generations=windows,
        )

    # Also reject stray fields and changes to the code, packages or plan during replay.
    reconstructed = dict(
        schema="forward-plan-v1",
        config=rules.CONFIG,
        rows=rows,
        versions=rules.versions(),
    )
    if (
        sha(compact(reconstructed)) != digest
        or forward.code_hash("forward_attempts") != driver
        or _plan(root, digest) != plan
    ):
        raise ValueError("FORWARD_CHANGED")

    all_windows = [w for c in contracts.values() for w in c["generations"]]
    totals = dict(
        trials=sum(c["trials"] for c in contracts.values()),
        selected=len(contracts),
        **{
            k: sum(w[k] for w in all_windows)
            for k in (
                "duplicateDraws",
                "withoutTrades",
                "positiveStress",
                "skippedVolume",
            )
        },
    )
    files["manifest.json"] = compact(
        dict(
            schema=SCHEMA,
            plan=digest,
            driver=driver,
            config=rules.CONFIG,
            versions=plan["versions"],
            parameters=list(evolution.SPACE),
            assets=list(feed.ASSETS),
            contracts=contracts,
            totals=totals,
        )
    )
    if any(len(body) > LIMIT for body in files.values()):
        raise ValueError("FORWARD_ATTEMPT_SIZE")
    return files, totals


def export(root, digest, destination):
    if destination.resolve().is_relative_to((root / "forward").resolve()):
        raise ValueError("FORWARD_ATTEMPT_DESTINATION")
    files, totals = _replay(root, digest)
    publish(destination, files)
    return dict(
        status="FORWARD_ATTEMPTS_EXPORTED",
        plan=digest,
        manifestSha256=sha(files["manifest.json"]),
        **totals,
    )


def verify(root, digest, source, manifest_pin):
    """Check the saved copy without writes and repeat all training calculations."""
    names = {"manifest.json", *(a + ".jsonl" for a in feed.ASSETS)}
    _check_release(source, names)
    raw = bounded_bytes(source / "manifest.json", LIMIT, "FORWARD_ATTEMPT_SIZE")
    if sha(raw) != require_id(manifest_pin):
        raise ValueError("FORWARD_ATTEMPT_HASH")
    meta = json.loads(raw)
    if meta["schema"] != SCHEMA or meta["plan"] != require_id(digest):
        raise ValueError("FORWARD_ATTEMPT_PLAN")
    for asset in feed.ASSETS:
        path = source / (asset + ".jsonl")
        body = bounded_bytes(path, LIMIT, "FORWARD_ATTEMPT_SIZE")
        if sha(body) != meta["contracts"][asset]["sha256"]:
            raise ValueError("FORWARD_ATTEMPT_HASH")
    files, totals = _replay(root, digest)
    if files["manifest.json"] != raw:
        raise ValueError("FORWARD_ATTEMPT_REPLAY")
    return dict(
        status="FORWARD_ATTEMPTS_VERIFIED",
        plan=digest,
        manifestSha256=manifest_pin,
        **totals,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--plan", required=True, help="SHA-256 of the frozen plan")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--destination", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256", help="saved attempts manifest SHA-256")
    args = parser.parse_args(argv)
    if (args.verify is None) != (args.sha256 is None):
        parser.error("--verify and --sha256 must be supplied together")
    try:
        root = args.root or default_root()
        if args.verify is not None:
            record = verify(root, args.plan, args.verify, args.sha256)
        else:
            record = export(root, args.plan, args.destination)
    except (
        ArithmeticError,
        OSError,
        RuntimeError,
        ImportError,
        ValueError,
        LookupError,
        TypeError,
    ) as exc:
        code = (
            str(exc)
            if re.fullmatch("[A-Z][A-Z0-9_]{1,64}", str(exc))
            else type(exc).__name__
        )
        print("FORWARD_ATTEMPTS_FAILED", code, file=sys.stderr)
        return 3
    print(json.dumps(record, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
