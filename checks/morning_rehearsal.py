"""L27/L47. Rebuild one synthetic morning without the panel, scheduler or database."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import demo_rehearsal  # noqa: E402
from bundle_files import require  # noqa: E402
from dataset import _release_parents, verified  # noqa: E402
from html_output import save_html  # noqa: E402
import lab_view  # noqa: E402
import morning  # noqa: E402
from recover_report import copy_release  # noqa: E402
from research import BUDGET, queued_model  # noqa: E402
from search import compact, search  # noqa: E402
from vision import DataError, sha  # noqa: E402

DAY = date(2026, 12, 22)
NOTICE = "DEMO · Время и состояние очереди заданы для примера. Ночь и дни пилота не засчитываются."


def calculate(work, version):
    """Publish only inside the disposable directory. Six calculations, one simulated panel job."""
    root = work / "data"
    spec = dict(morning.NIGHT, day=str(DAY))
    digest = search(root, spec, version)
    job = dict(id=morning.night_id(DAY), spec=spec, state="completed", attempts=1, progress=100,
               dataset=version, digest=digest, variants=2 * BUDGET, error=None,
               created="2026-12-21T19:00:00Z", updated="2026-12-21T19:02:00Z")
    state = work / "panel.json"
    payload = compact(dict(test=True, jobs=[job]))
    state.write_bytes(payload)
    pin = sha(payload)
    proof = morning.generate(root, state, pin, DAY, True, snapshot=version)
    require(proof["status"] == "COMPLETE" and proof["verifiedSnapshot"] == version, "MORNING_REPLAY")
    note = json.loads(verified(Path(proof["report"]).parent / "receipt.json", proof["receipt"]))
    require(note["demo"] and note["paidCalls"] == 0 and len(note["ideas"]) == job["variants"],
            "MORNING_REPLAY")
    html = work / "report.html"
    result = lab_view.render(root, [], True, output=html, morning=(str(DAY), state, pin))
    raw = verified(html, result["sha256"])
    main = b'<main class="shell" id="main">'
    require(result["demo"] and result["variants"] == job["variants"] and raw.count(main) == 1
            and proof["receipt"].encode() in raw, "MORNING_VIEW")
    page = raw.replace(main, main + f'\n    <p><strong>{NOTICE}</strong></p>'.encode(), 1)
    return page, dict(status="DEMO_MORNING_REPRODUCED", simulatedState=True, demo=True,
                      accepted=False, calendarDays=0, holdoutRead=False, paidCalls=0, dataset=version,
                      day=str(DAY), variants=job["variants"], series=digest, job=job,
                      stateSha256=pin, receipt=proof["receipt"], htmlSha256=sha(page))


def exercise(rehearsal, pin, html):
    protected = rehearsal.parent if rehearsal.name.lower() == "data-kit" else rehearsal
    require(not queued_model(), "MORNING_ISOLATION")
    require(".." not in html.parts and html.suffix.lower() == ".html" and not os.path.lexists(html)
            and not html.drive.startswith("\\\\") and not html.resolve().is_relative_to(protected.resolve()),
            "MORNING_DESTINATION")
    _release_parents(html)
    record = demo_rehearsal.verify(rehearsal, pin)
    require(record["scope"] == "demo" and record["holdoutRead"] is False
            and record["disclosureAuthorized"] is False, "MORNING_SCOPE")
    version = record["development"]["dataset"]
    with TemporaryDirectory(dir=html.parent, prefix=".night-") as temp:
        work = Path(temp).resolve()
        # Only the development manifest and two pinned daily-v1 snapshots enter the calculation.
        require(copy_release(rehearsal / "data", work / "data", Path(), version), "MORNING_SCOPE")
        page, result = calculate(work, version)
    demo_rehearsal.verify(rehearsal, pin)
    save_html(html, page, protected=(protected,), code="MORNING_HTML")
    return dict(result, rehearsalSha256=pin)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--rehearsal", required=True, type=Path, help="L47 data-kit directory")
    parser.add_argument("--sha256", required=True, help="Independently saved SHA-256 of rehearsal.json")
    parser.add_argument("--html", required=True, type=Path, help="New HTML file outside the kit")
    args = parser.parse_args(argv)
    try:
        result = exercise(args.rehearsal, args.sha256, args.html)
    except DataError as exc:
        print(json.dumps({"error": str(exc).split()[0]}), file=sys.stderr)
        return 2
    except (OSError, ArithmeticError, ValueError, LookupError, TypeError, RuntimeError, AttributeError, sqlite3.Error):
        print('{"error":"MORNING_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
