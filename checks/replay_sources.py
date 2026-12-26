"""Match a pinned report to local source trees without running the candidates."""

import argparse
import json
from pathlib import Path
import sys

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from recover_report import MemberError, check_path, read_report  # noqa: E402
from dataset import require_id  # noqa: E402
from search import PLAN_SHA, compact  # noqa: E402
from vision import DataError, sha  # noqa: E402

# Frozen source inventories of search-v1 producers. Never take a filename,
# interpreter or import path from a summary or execute code from a candidate.
BASE = ("search", "search_checkpoint", "portfolio", "dataset", "vision", "lab",
        "lean_sma", "qt_reference", "indicators")
RESEARCH = ("research", "verify_research", "idea_catalog", "night_verifier")
WINDOWS_MODEL = ("model_windows", "worker_windows")
WINDOWS_QUEUE = ("grid_exchange", "grid_windows", "research_exchange", "research_windows", "research_entry")
LIMIT = 4 * 1024 * 1024


def file_hash(root, member):
    check_path(root, member, directory=False)
    with (root / member).open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise DataError("SOURCE_SIZE")
    return sha(raw)


def candidate(root, key, model, expected):
    # The caller supplies local directories. Reject a redirected root too.
    root = root.absolute()
    check_path(root.parent, Path(root.name), directory=True)
    if file_hash(root, Path("protocol/search-v1.json")) != PLAN_SHA:
        return dict(status="PROTOCOL_CHANGED")

    code = {}

    def include(modules):
        for name in modules:
            code[name] = file_hash(root, Path("src") / (name + ".py"))

    def matches():
        return sha(compact(dict(key, code=code))) == expected

    modules = BASE
    if model is not None:
        modules += RESEARCH
        if model:
            modules += ("agents_lab",)
    include(modules)
    if matches():
        result = dict(status="MATCH", profile="grid" if model is None else "direct")
        if model is False:
            # Direct controls were produced without a model. Its bytes do not
            # enter that key, but its presence can change the next direct run.
            try:
                (root / "src/agents_lab.py").lstat()
            except FileNotFoundError:
                result["modelPresent"] = False
            else:
                result["modelPresent"] = True
        return result

    if model is not None:
        # Windows queue producers also cover both model modules for controls.
        # The older model-only profile exists only for a model-enabled run.
        try:
            include(WINDOWS_MODEL)
            if model and matches():
                return dict(status="MATCH", profile="windows-model")
            include(WINDOWS_QUEUE)
            if matches():
                return dict(status="MATCH", profile="windows-queue")
        except MemberError as error:
            if not isinstance(error.__cause__, FileNotFoundError):
                raise
            # Earlier direct versions do not ship the optional Windows sources.
    return dict(status="DIFFERENT")


def identify(backup, digest, roots):
    backup = backup.resolve(strict=True)
    relative = Path("search") / require_id(digest) / "summary.json"
    check_path(backup, relative, directory=False)
    if (backup / relative).stat().st_size > LIMIT:
        raise DataError("RESTORE_CONTENTS")
    summary, mode, version, _, _ = read_report(backup, digest)
    if sha(compact(summary)) != digest:
        raise DataError("RESTORE_CONTENTS")
    expected = require_id(summary["fingerprint"])
    model, previous = None, []
    if mode == "research":
        study = summary["research"]
        model, previous = study["model"], study["previous"]
        if (type(model) is not bool or not isinstance(previous, list)
                or not all(isinstance(item, str) for item in previous) or previous != sorted(set(previous))):
            raise DataError("RESTORE_CONTENTS")
    key = dict(spec=summary["spec"], previous=previous, version=version,
               protocol=PLAN_SHA, python=sys.version.split()[0], numpy=np.__version__)
    rows = []
    for index, root in enumerate(roots, 1):
        try:
            result = candidate(root, key, model, expected)
        except (OSError, DataError):
            result = dict(status="UNAVAILABLE")
        rows.append(dict(candidate=index, **result))

    report = dict(digest=digest, mode=mode, python=key["python"], numpy=key["numpy"], candidates=rows)
    if any(row["status"] == "MATCH" for row in rows):
        return dict(report, status="FINGERPRINT_MATCH")
    return dict(report, error="REPLAY_ENVIRONMENT_CHANGED")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--source", action="append", type=Path,
                        help="Project root to examine, repeat in order. Defaults to this installation.")
    args = parser.parse_args()
    try:
        result = identify(args.backup, args.digest, args.source or [HERE.parent])
    except DataError as error:
        result = dict(error=str(error))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError):
        result = dict(error="BACKUP_INVALID_OR_INACCESSIBLE")
    if "error" in result:
        print(json.dumps(result), file=sys.stderr)
        return 3
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
