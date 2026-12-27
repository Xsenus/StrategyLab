"""Bind an offline M1 replay and optional existing L36 packet to an authorized, pinned intake."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_intake as intake  # noqa: E402
import m1_review  # noqa: E402
import source_review  # noqa: E402
import validation_audit  # noqa: E402
import compare_lean  # noqa: E402
import dataset  # noqa: E402
import explain_validation  # noqa: E402
import history  # noqa: E402
import lean_replay  # noqa: E402
import review_packet  # noqa: E402
import search  # noqa: E402
from dataset import require_id  # noqa: E402
from source_review import require  # noqa: E402
from vision import DataError, encode  # noqa: E402


def check_packet(root, version, packet_pin, commit):
    """Recompute the fixed validation selection without publishing or requesting a decision."""
    plan = search.protocol()
    require(plan["holdout_enabled"] is False, "RESEARCH_PROTOCOL")
    folder = root / "reports" / "review" / search.PLAN_SHA
    dataset._check_release(folder, {"packet.json"})
    packet = m1_review.metadata(folder / "packet.json", require_id(packet_pin))
    require(packet["dataset"] == version, "RESEARCH_DATASET")
    digest, comparison, replay = (require_id(packet[k]) for k in ("search", "comparison", "lean"))
    expected_files = {"summary.json", "bootstrap.json", *(key + ".json" for key in explain_validation.choices())}
    dataset._check_release(root / "search" / digest, expected_files)
    summary = validation_audit.document(root / "search" / digest / "summary.json", digest)
    review_packet.check_summary(plan, summary, version)
    expected = review_packet.describe(plan, summary, digest, comparison, replay)
    require(encode(expected) == encode(packet), "RESEARCH_PACKET")
    # Stage the pinned inputs in a disposable directory. The original search and its
    # bootstrap table are checked against both their producer and an independent audit.
    checked = explain_validation.verify(root, version, digest, commit)
    audit = validation_audit.audit(root, digest)
    selected = packet["selected"]
    require(audit["scope"] == "validation" and audit["dataset"] == version
            and audit["decision"] == packet["status"]
            and audit["selected"] == (selected["id"] if selected else None), "RESEARCH_SELECTION")
    lean = m1_review.check_lean(root, version, comparison, checked.series, validation=True, rerun=True)
    require(lean["replay"] == replay, "RESEARCH_LEAN")
    return dict(packet=packet_pin, dataset=version, audit=audit, lean=lean,
                fingerprint=checked.producer["fingerprint"], replayedSearch=checked.replay_digest)


def inspect(root, receipt, statements, commit, *, prepare=False, report=None, comparison=None, packet=None):
    require((packet is not None) == ("validation" in statements), "RESEARCH_OPTIONS")
    require((report is None) == (comparison is None) == prepare and not (prepare and packet is not None),
            "RESEARCH_OPTIONS")
    for pin in (report, comparison, packet, receipt):
        if pin is not None:
            require_id(pin)
    root = intake.private_path(root)
    if packet is None:
        # Even when both profiles were transferred, M1 never opens validation prices.
        intake.authorize(statements)
        intake_doc = intake.read_receipt(root, receipt)
        intake.bind_statements(intake_doc, statements)
        profile = intake_doc["profiles"]["development"]
        version = require_id(profile["dataset"])
        proof = intake.inspect_release(root, statements, {"development": version})
        require(encode(proof["profiles"]["development"]) == encode(profile), "RESEARCH_SOURCE")
    else:
        intake_doc = intake.verify(root, receipt, statements)
        version = intake_doc["profiles"]["development"]["dataset"]
    if prepare:
        # Verify the proposed commit before writing any reports.
        reports = root / "reports"
        intake.private_path(reports)
        if reports.exists():
            for folder in ("lean", "comparison"):
                intake.private_path(reports / folder)
        m1_review.producer(commit, m1_review.code_hashes(m1_review.HISTORY_MODULES))
        report = Path(history.backtest(root, version)["report"]).parent.name
        result = compare_lean.compare(root, lean_replay.replay(root, version))
        require(result["status"] == "MATCH", "RESEARCH_BLOCKED")
        comparison = result["digest"]
    m1 = m1_review.review(root, version, report, comparison, commit=commit, rerun_lean=True)
    require(m1["scope"] == "origin_unverified" and m1["rights"]["status"] == "DECLARED"
            and m1["lean"]["status"] == "MATCH", "RESEARCH_SCOPE")
    result = dict(status="DEVELOPMENT_REPRODUCED", commit=commit, intakeSha256=receipt,
                  statementSha256={p: pair[1] for p, pair in statements.items()},
                  development=dict(dataset=version, history=m1["history"], lean=m1["lean"]),
                  accepted=False, rightsVerified=False, originAuthenticated=False, independentReviewVerified=False,
                  disclosureAuthorized=False, holdoutRead=False)
    if packet is not None:
        validation = intake_doc["profiles"]["validation"]["dataset"]
        result.update(status="SELECTION_REPRODUCED", validation=check_packet(root, validation, packet, commit))
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("action", choices=("prepare", "replay"))
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--receipt-sha256", required=True)
    cli.add_argument("--development", required=True, nargs=2, metavar=("FILE", "SHA256"))
    cli.add_argument("--validation", nargs=2, metavar=("FILE", "SHA256"))
    cli.add_argument("--commit", required=True)
    cli.add_argument("--report")
    cli.add_argument("--comparison")
    cli.add_argument("--packet")
    opts = cli.parse_args(argv)
    statements = {p: (Path(pair[0]), pair[1]) for p in source_review.PROFILES if (pair := getattr(opts, p))}
    try:
        result = inspect(opts.root, opts.receipt_sha256, statements, opts.commit, prepare=opts.action == "prepare",
                         report=opts.report, comparison=opts.comparison, packet=opts.packet)
    except DataError as exc:
        print(json.dumps(dict(error=str(exc).split()[0])), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError, RuntimeError, AttributeError,
            subprocess.SubprocessError):
        print('{"error":"RESEARCH_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
