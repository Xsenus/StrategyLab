"""Package, receive or recheck a portable DEMO kit."""

import argparse
from io import BytesIO
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo
from zlib import error as ZlibError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import control_review  # noqa: E402
import demo_controls  # noqa: E402
import demo_rehearsal  # noqa: E402
import m1_review  # noqa: E402
import validation_audit  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import check_contents, require  # noqa: E402
from contracts import unique_object  # noqa: E402
import dataset  # noqa: E402
import lab_view  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

DATA = "data-kit"
CONTROLS = "control-kit"
M1 = "StrategyLab-M1.html"
LAB = "StrategyLab-DEMO.html"
LEDGERS = "StrategyLab-Controls.html"
CHECKSUMS = "CHECKSUMS.txt"
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 4096


def safe_name(name):
    # A release inventory contains POSIX names. Require unambiguous extraction
    # on both Windows and Unix, including the originally hidden lock files.
    return all(part not in (".", "..") and not part.endswith(".")
               and not PureWindowsPath(part).is_reserved()
               and re.fullmatch("[a-zA-Z0-9._-]+", part)
               for part in name.split("/"))


def load(path, pin):
    dataset._release_parents(path)
    dataset._release_entry(path)
    return dataset.verified(path, pin)


def manifest(root, name, pin):
    return json.loads(load(root / name, pin), object_pairs_hook=unique_object)


def reports(root, pin, out):
    """Rebuild reports rather than copying possibly edited HTML or private CLI output."""
    controls, source = root / CONTROLS, root / DATA
    proof = control_review.build(controls, pin, source, out / LEDGERS)
    controls_meta = manifest(controls, demo_controls.MANIFEST, pin)
    source_pin = proof["rehearsalSha256"]
    original = manifest(source, demo_rehearsal.MANIFEST, source_pin)
    data, dev = source / "data", original["development"]
    m1_review.review(data, dev["dataset"], dev["report"], dev["comparison"], html=out / M1)
    audit = validation_audit.audit(data, original["search"])
    require(audit["scope"] == "demo" and audit["decision"] == proof["decision"] == "NO_CANDIDATE"
            and audit["selected"] is None and audit["disclosureAuthorized"] is False, "KIT_DECISION")
    view = lab_view.render(data, [original["search"]], output=out / LAB,
                           decision=("demo", proof["packet"], proof["receipt"]))
    require(view["demo"] is True and view["variants"] == audit["variants"], "KIT_SCOPE")
    pages = {name: (out / name).read_bytes() for name in (M1, LAB, LEDGERS)}
    result = dict(schema="demo-kit-v1", mode="DEMO", decision=proof["decision"], accepted=False,
                  calendarDays=0, disclosureAuthorized=False, holdoutRead=False, controlsSha256=pin,
                  manifestSha256=source_pin, variants=audit["variants"], verifiedRows=proof["verifiedRows"],
                  pages={name: sha(body) for name, body in pages.items()})
    pages["summary.json"] = encode(result)
    # demo_rehearsal.inventory omits rehearsal.json at the root of each tree.
    inventories = {
        DATA: {**original["files"], demo_rehearsal.MANIFEST: source_pin},
        CONTROLS: {**controls_meta["files"], demo_rehearsal.MANIFEST: source_pin, demo_controls.MANIFEST: pin},
    }
    return pages, inventories, result


def checksums(pages, inventories):
    files = {name: sha(body) for name, body in pages.items()}
    for folder, members in inventories.items():
        for name, digest in members.items():
            require(safe_name(name), "KIT_NAME")
            files[folder + "/" + name] = dataset.require_id(digest)
    names = sorted(files)
    check_names(names)
    return "".join(f"{files[n]}  {n}\n" for n in names).encode("ascii")


def check_names(names):
    # Every component must have one spelling and one type after extraction.
    # A file named DATA would otherwise shadow the directory data on Windows.
    require(len(set(names)) == len(names), "KIT_NAME")
    entries = {}
    for name in names:
        parts = name.split("/")
        for count in range(1, len(parts) + 1):
            prefix = "/".join(parts[:count])
            item = (prefix, count == len(parts))
            require(entries.setdefault(prefix.lower(), item) == item, "KIT_NAME")


def recheck_inputs(root, inventories):
    """Check the same verified members again after the slow render or ZIP pass."""
    for prefix, members in inventories.items():
        folder = root / prefix
        for name, digest in members.items():
            load(folder / name, digest)
        check_contents(folder, members)


def publish_zip(root, target, pages, inventories):
    target = target.absolute()
    require(target.suffix.lower() == ".zip" and ":" not in target.name and not target.is_reserved()
            and not target.drive.startswith("\\\\") and ".." not in target.parts
            and target.parent.resolve(strict=True) == target.parent
            and not target.is_relative_to(root), "KIT_DESTINATION")
    require(not os.path.lexists(target), "KIT_EXISTS")
    with TemporaryDirectory(dir=target.parent, prefix=".demo-kit-") as folder:
        pending = Path(folder) / "pending.zip"
        with ZipFile(pending, "x") as archive:
            def add(name, body):
                # No local permissions, last-modified times or drive letters.
                entry = ZipInfo(name)
                entry.create_system = 0
                entry.external_attr = 0x20
                archive.writestr(entry, body, compress_type=ZIP_DEFLATED, compresslevel=6)

            for name, body in sorted(pages.items()):
                add(name, body)
            for prefix, inventory in sorted(inventories.items()):
                for name, checksum in sorted(inventory.items()):
                    add(prefix + "/" + name, load(root / prefix / name, checksum))
        with ZipFile(pending) as archive:
            require(archive.testzip() is None, "KIT_WRITE")
            count = len(archive.namelist())
        digest = sha(pending.read_bytes())
        recheck_inputs(root, inventories)
        pending.chmod(0o600)
        try:
            os.link(pending, target)
        except FileExistsError as error:
            raise DataError("KIT_EXISTS") from error
    return dict(status="DEMO_KIT_CREATED", zipSha256=digest, files=count)


def execute(root, pin, *, output=None):
    root = root.absolute()
    require(".." not in root.parts and not root.drive.startswith("\\\\"), "KIT_ROOT")
    dataset._release_parents(root)
    dataset._release_entry(root, folder=True)
    root = root.resolve(strict=True)
    dataset.require_id(pin)
    with TemporaryDirectory() as private:
        pages, inventories, result = reports(root, pin, Path(private).resolve())
    if output is None:
        require({p.name for p in root.iterdir()} == {DATA, CONTROLS, CHECKSUMS, *pages}, "KIT_CONTENTS")
        # Early v1 kits predate the direct comparison button. Length only picks
        # the template. Derive the previous page from the fresh, trusted render,
        # never from the supplied HTML. Verify every byte and both inventories.
        link = lab_view.comparison_link().encode("utf-8")
        if (pages[LAB].count(link) == 1 and
                (root / LAB).lstat().st_size == len(pages[LAB]) - len(link)):
            pages[LAB] = pages[LAB].replace(link, b"", 1)
            result["pages"][LAB] = sha(pages[LAB])
            pages["summary.json"] = encode(result)
    pages[CHECKSUMS] = checksums(pages, inventories)
    if output is not None:
        return dict(result, **publish_zip(root, output, pages, inventories))
    for name, body in pages.items():
        require(load(root / name, sha(body)) == body, "KIT_CONTENTS")
    recheck_inputs(root, inventories)
    require({p.name for p in root.iterdir()} == {DATA, CONTROLS, *pages}, "KIT_CONTENTS")
    return dict(result, status="DEMO_KIT_VERIFIED", files=len(pages) + sum(map(len, inventories.values())))


def read_zip(path, digest):
    raw = dataset.bounded_bytes(path, MAX_ZIP_BYTES, "KIT_ZIP_SIZE")
    require(sha(raw) == digest, "DIGEST_MISMATCH")
    return raw


def unpack(raw, stage):
    # Inspect the complete list before creating files. Only materialize ordinary
    # files from the pinned bytes, never output paths or permissions from a ZIP.
    with ZipFile(BytesIO(raw)) as archive:
        members = archive.infolist()
        require(len(members) <= MAX_MEMBERS and
                sum(item.file_size for item in members) <= MAX_EXPANDED_BYTES, "KIT_ZIP_SIZE")
        pages = {M1, LAB, LEDGERS, "summary.json", CHECKSUMS}
        names = [item.filename for item in members]
        for item in members:
            name = item.filename
            require(item.orig_filename == name and len(name) <= 1024 and safe_name(name), "KIT_NAME")
            require(name in pages or name.startswith((DATA + "/", CONTROLS + "/")), "KIT_CONTENTS")
        check_names(names)
        require(pages.issubset(names) and f"{CONTROLS}/{demo_controls.MANIFEST}" in names, "KIT_CONTENTS")
        for item in members:
            target = stage / item.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(archive.read(item))


def receive(archive, zip_pin, pin, destination):
    """Verify a sender's two independent pins before publishing a new directory."""
    archive, destination = archive.absolute(), destination.absolute()
    require(all(".." not in p.parts and not p.drive.startswith("\\\\") and ":" not in p.name
                and not p.is_reserved() for p in (archive, destination)), "KIT_DESTINATION")
    dataset._release_parents(destination)
    require(not os.path.lexists(destination), "KIT_EXISTS")
    digest = dataset.require_id(zip_pin.lower())
    dataset.require_id(pin)
    raw = read_zip(archive, digest)
    with TemporaryDirectory(dir=destination.parent, prefix=".demo-kit-") as private:
        stage = Path(private) / "kit"
        stage.mkdir()
        unpack(raw, stage)
        del raw
        load(stage / CONTROLS / demo_controls.MANIFEST, pin)
        result = execute(stage, pin)
        read_zip(archive, digest)
        publish_new(stage, destination, "KIT_EXISTS")
    return dict(result, zipSha256=digest)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("pack", "verify", "receive"):
        sub = commands.add_parser(action, allow_abbrev=False)
        if action == "receive":
            sub.add_argument("--archive", type=Path, required=True, help="Local ZIP from pack")
            sub.add_argument("--zip-sha256", required=True, help="Independent SHA-256 of the ZIP")
            sub.add_argument("--destination", type=Path, required=True, help="New folder for the verified copy")
        else:
            sub.add_argument("--root", type=Path, required=True, help="Folder with data-kit and control-kit")
        sub.add_argument("--sha256", required=True, help="Independent control-kit/controls.json SHA-256")
        if action == "pack":
            sub.add_argument("--output", type=Path, required=True, help="New ZIP outside the kit")
        else:
            sub.add_argument("--diagnose", action="store_true",
                             help="Name mismatched M1 modules and dependencies on verification failure")
    args = cli.parse_args(argv)
    try:
        if args.action == "receive":
            result = receive(args.archive, args.zip_sha256, args.sha256, args.destination)
        else:
            result = execute(args.root, args.sha256, output=getattr(args, "output", None))
    except DataError as error:
        failure = dict(error=str(error).split()[0])
        if getattr(args, "diagnose", False) and isinstance(error, m1_review.EnvironmentMismatch):
            failure["environment"] = error.details
        print(json.dumps(failure), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError,
            sqlite3.Error, BadZipFile, ZlibError, EOFError):
        print('{"error":"KIT_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
