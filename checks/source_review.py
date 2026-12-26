"""Prepare or inspect a local L05 source statement. No network or release permissions."""

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import m1_review  # noqa: E402
import dataset  # noqa: E402
import vision  # noqa: E402
from contracts import unique_object  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

PROFILES = ("development", "validation")
HOLD = "PENDING"
ALLOW = "PERSONAL_RESEARCH"
REFUSE = "DECLINED"


def require(ok, code="SOURCE_STATEMENT"):
    if not ok:
        raise DataError(code)


def plan(profile):
    require(profile in PROFILES, "SOURCE_PROFILE")
    validation = profile == "validation"
    stop = vision.VALIDATION_END if validation else vision.STOP
    months = list(vision.months(validation))
    archives = [vision.endpoint(symbol, month, validation) for symbol in vision.SYMBOLS for month in months]
    scope = dict(profile=profile, source="Binance Vision", market="spot", pairs=list(vision.SYMBOLS),
                 terms=vision.TERMS, license="CC BY-NC-SA 4.0 + Vision Dataset Terms",
                 purpose="local personal non-commercial historical research", storage="private local only",
                 calendar="1d UTC 24/7", archiveFirst=str(months[0]), firstRetained=str(vision.START),
                 lastRetained=str(stop - vision.DAY), rowsPerPair=(stop - vision.START).days,
                 archives=len(archives), archivePathsSha256=sha(encode(archives)))
    return dict(schema="source-review-v1", scope=scope, decision=HOLD, storageAllowed=False,
                reviewer="", reviewedUtc="", basis="")


def read_statement(path, pin, profile):
    dataset.require_id(pin)
    path = path.absolute()
    require(".." not in path.parts and not path.drive.startswith("\\\\"), "SOURCE_PATH")
    dataset._release_parents(path)
    require(dataset._release_entry(path).st_size <= 16 * 1024, "SOURCE_SIZE")
    raw = dataset.verified(path, pin)
    statement = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    template = plan(profile)
    require(isinstance(statement, dict) and statement.keys() == template.keys()
            and statement["schema"] == template["schema"])
    require(encode(statement["scope"]) == encode(template["scope"]), "SOURCE_SCOPE")
    decision = statement["decision"]
    require(decision in (HOLD, REFUSE, ALLOW) and statement["storageAllowed"] is (decision == ALLOW))
    if decision == HOLD:
        require(statement == template)
        return statement
    for field in ("basis", "reviewer"):
        value = statement[field]
        require(isinstance(value, str) and value.strip() and value.isprintable())
    stamp = statement["reviewedUtc"]
    require(isinstance(stamp, str), "SOURCE_TIME")
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        raise DataError("SOURCE_TIME") from None
    require(dt.tzinfo == UTC and stamp == dt.strftime("%Y-%m-%dT%H:%M:%SZ") and dt <= datetime.now(UTC),
            "SOURCE_TIME")
    return statement


def check(profile, path, pin, root=None, version=None):
    require((root is None) == (version is None), "SOURCE_PAIR")
    statement = read_statement(path, pin, profile)
    choice = statement["decision"]
    # Free text and the reviewer's identity stay in the private statement.
    result = dict(status="OWNER_STATEMENT" if choice == ALLOW else choice,
                  statementSha256=pin, scope=statement["scope"], reviewedUtc=statement["reviewedUtc"] or None,
                  decision=choice, storageDeclared=statement["storageAllowed"],
                  ownerIdentityVerified=False, rightsVerified=False, accepted=False, disclosureAuthorized=False)
    if choice != ALLOW or root is None:
        return result
    dataset.require_id(version)
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith("\\\\"), "SOURCE_PATH")
    validation = profile == "validation"
    source = root / "validation" if validation else root
    folder = source / "versions" / version
    dataset._check_release(folder, {"manifest.json", "quality.json"})
    release = m1_review.metadata(folder / "manifest.json", version)
    require(not dataset._marked(root) and not dataset._marked(source) and not dataset._demo_release(release),
            "SOURCE_DEMO")
    require(release["license"] == statement["scope"]["license"] and release["terms"] == vision.TERMS
            and release["usage"] == "Binance Vision, local personal research", "SOURCE_ATTRIBUTION")
    _, _, coverage = m1_review.check_source(source, version, release, validation=validation)
    require(coverage["archivesVerified"] == statement["scope"]["archives"]
            and all(item["rows"] == statement["scope"]["rowsPerPair"]
                    for item in coverage["pairs"].values()), "SOURCE_SCOPE")
    result.update(status="COVERAGE_MATCH", dataset=version, coverage=coverage)
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("action", choices=("plan", "check"))
    cli.add_argument("--profile", choices=PROFILES, required=True)
    cli.add_argument("--statement", type=Path)
    cli.add_argument("--sha256", help="Previously retained SHA-256 of the private statement")
    cli.add_argument("--root", type=Path, help="Existing history root, parent of validation/")
    cli.add_argument("--dataset", help="Pinned dataset for the selected profile")
    args = cli.parse_args(argv)
    try:
        if args.action == "plan":
            require(all(x is None for x in (args.statement, args.sha256, args.root, args.dataset)), "SOURCE_OPTIONS")
            print(json.dumps(plan(args.profile), indent=2))
            return 0
        require(args.statement is not None and args.sha256 is not None, "SOURCE_OPTIONS")
        result = check(args.profile, args.statement, args.sha256, args.root, args.dataset)
    except DataError as exc:
        print(json.dumps(dict(error=str(exc).split()[0])), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError, RuntimeError, AttributeError):
        print('{"error":"SOURCE_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["storageDeclared"] else 1


if __name__ == "__main__":
    sys.exit(main())
