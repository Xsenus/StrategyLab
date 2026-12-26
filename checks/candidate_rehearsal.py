"""Prepare a deliberately periodic DEMO case for review. Never supply a human opinion."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import demo_history  # noqa: E402
import compare_lean  # noqa: E402
import dataset  # noqa: E402
import independent_review  # noqa: E402
import lean_replay  # noqa: E402
import review_packet  # noqa: E402
import search  # noqa: E402
import validation_audit  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import require  # noqa: E402
from vision import DataError  # noqa: E402


def rehearse(root):
    require(search.protocol()["holdout_enabled"] is False, "DEMO_PROTOCOL")
    generated = demo_history.create(root, review_case=True)
    version = generated["validation"]["dataset"]
    digest = search.search(root, search.FIXED, version)
    audit = validation_audit.audit(root, digest)
    require(audit["scope"] == "demo" and audit["dataset"] == version
            and audit["decision"] == "PENDING_REVIEW" and audit["selected"] == "BTC-momentum-60"
            and audit["disclosureAuthorized"] is False, "DEMO_SELECTION")
    replay = lean_replay.replay(root, version, validation=True)
    comparison = compare_lean.compare(root, replay)
    require(comparison["status"] == "MATCH", "DEMO_COMPARISON")
    review = review_packet.prepare(root, digest, comparison["digest"])
    info = independent_review.inspect(root, review["packet"], "demo")
    require(info["candidate"] == review["candidate"] == audit["selected"]
            and info["search"] == digest and info["lean"] == replay and info["dataset"] == version
            and info["comparison"] == comparison["digest"]
            and info["disclosure_authorized"] is False and info["holdout_read_by_this_decision"] is False
            and not os.path.lexists(independent_review.path_for(root)), "DEMO_REVIEW")
    return dict(schema="demo-candidate-v1", scope="demo", fixture="periodic-28",
                status="PENDING_REVIEW", accepted=False, holdoutRead=False, disclosureAuthorized=False,
                packet=info["packet"], protocol=info["protocol"], dataset=version, search=digest,
                comparison=info["comparison"], lean=replay, checkedBars=comparison["bars"],
                candidate=info["candidate"], neighbours=[r["id"] for r in info["evidence"]["neighbours"]],
                variants=audit["variants"], scenarios=audit["scenarios"])


def create(destination):
    require(not os.path.lexists(destination) and ".." not in destination.parts, "DEMO_DESTINATION")
    require(dataset.DLL.is_file() and lean_replay.DLL.is_file(), "DEMO_BUILD")
    dataset._release_parents(destination, create=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".candidate-") as temp:
        root = Path(temp).resolve() / "demo"
        result = rehearse(root)
        publish_new(root, destination, "DEMO_DESTINATION")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--destination", required=True, type=Path, help="New private directory for a DEMO case")
    args = cli.parse_args(argv)
    try:
        result = create(args.destination)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError,
            RuntimeError, subprocess.SubprocessError) as error:
        code = str(error).split()[0] if isinstance(error, DataError) and str(error) else "DEMO_INVALID"
        print(json.dumps(dict(error=code, scope="demo")), file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
