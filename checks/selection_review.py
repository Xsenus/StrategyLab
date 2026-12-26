"""Verify or inspect the pinned DEMO selection without opening a new gate."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import selection_rehearsal as rehearsal  # noqa: E402
from html_output import save_html  # noqa: E402
from selection_view import render  # noqa: E402
from validation_audit import document, require  # noqa: E402
from vision import DataError, sha  # noqa: E402


def details(root, digest, key):
    # Only use the immutable references from the pinned rehearsal. Never
    # resolve "latest" or read individual details without their summary hash.
    folder = root / "search" / digest
    summary = document(folder / "summary.json", digest)
    row, = [item for item in summary["rows"] if item["id"] == key]
    body = document(folder / (key + ".json"), row["hash"])
    require(body["id"] == key and len(body["curve"]) == len(body["hold"]) == summary["days"],
            "SELECTION_DETAIL")
    return summary, body


def review(root, pin, html=None):
    result = rehearsal.verify(root, pin)
    proof = dict(scope="demo", accepted=False, holdoutRead=False, disclosureAuthorized=False,
                 status="DEMO_SELECTION_VERIFIED", sha256=pin, winner=result["development"]["winner"],
                 decision=result["tested"]["status"], retry=result["gate"]["retry"])
    if html is not None:
        key = proof["winner"]
        require(key == "BTC-sma-20" and result["tested"]["id"] == key, "SELECTION_RULE")
        early = details(root, result["development"]["rows"][0]["search"], key)
        late = details(root, result["audit"]["digest"], key)
        page = render(result, early, late)
        save_html(html, page, protected=(root,), code="SELECTION_HTML")
        proof["htmlSha256"] = sha(page)
    return proof


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        result = review(args.root, args.sha256, args.html)
        print(json.dumps(result, sort_keys=True))
        return 0
    except DataError as error:
        code = str(error).split()[0]
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError, RuntimeError, sqlite3.Error):
        code = "SELECTION_INVALID"
    print(json.dumps({"error": code}), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
