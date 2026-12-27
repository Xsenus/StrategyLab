"""Fetch a private transfer or inspect, import and replay it offline."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_review as review  # noqa: E402
import dataset  # noqa: E402
import vision  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from contracts import unique_object  # noqa: E402
from source_review import require  # noqa: E402
from vision import DataError, encode, sha  # noqa: E402

RECEIPT = "source-intake.json"


def private_path(path):
    path = path.absolute()
    require(".." not in path.parts and not path.drive.startswith("\\\\"), "INTAKE_PATH")
    dataset._release_parents(path)
    require(not path.is_relative_to(dataset.ROOT), "INTAKE_GIT")
    parents = list(path.parents)
    if os.path.lexists(path):
        dataset._release_entry(path, folder=path.is_dir())
        if path.is_dir():
            parents.insert(0, path)
    for parent in parents:
        git = parent / ".git"
        if os.path.lexists(git):
            # Cloud workspaces can have an empty .git placeholder outside every checkout.
            require(git.is_dir() and not git.is_symlink() and not any(git.iterdir()), "INTAKE_GIT")
    return path


def authorize(statements):
    require(set(statements) in ({"development"}, set(review.PROFILES)), "INTAKE_PROFILES")
    for profile, (file, digest) in statements.items():
        result = review.check(profile, private_path(file), digest)
        require(result["status"] == "OWNER_STATEMENT", "INTAKE_PENDING")


def paths(validation):
    for symbol in vision.SYMBOLS:
        for month in vision.months(validation):
            path = vision.endpoint(symbol, month, validation)
            yield path
            yield path + ".CHECKSUM"


def read_file(path):
    data = dataset.bounded_bytes(path, vision.LIMIT, "INTAKE_SIZE")
    require(data, "INTAKE_SIZE")
    return data


def read_transfer(folder, validation):
    folder = private_path(folder)
    expected = {url.rsplit("/", 1)[1]: url for url in paths(validation)}
    sizes = dataset._check_release(folder, set(expected))
    require(all(0 < size <= vision.LIMIT for size in sizes.values()), "INTAKE_SIZE")
    # Keep the exact bytes hashed here. The importer never reopens the transfer.
    return {url: read_file(folder / name) for name, url in expected.items()}


def inventory(files):
    return sha(encode({url: sha(raw) for url, raw in files.items()}))


def proxy_address():
    raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    if not raw:
        return None
    address = urlsplit(raw)
    require(address.scheme == "http" and address.hostname and address.username is None
            and address.path in ("", "/") and not address.query and not address.fragment
            and address.port != 0, "INTAKE_PROXY")
    return address.hostname, address.port or 80


def fetch(folder, statements):
    authorize(statements)
    validation = "validation" in statements
    expected = set(paths(validation))
    folder = private_path(folder)
    require(not os.path.lexists(folder), "INTAKE_CONFLICT")
    with TemporaryDirectory(dir=folder.parent, prefix=".fetch-") as tmp:
        work = Path(tmp)
        client = vision.Client(work, validation=validation, proxy=proxy_address())
        files = {}

        def get(url):
            require(url in expected and url not in files, "INTAKE_SCOPE")
            files[url] = client.get(url)
            return files[url]

        try:
            for symbol in vision.SYMBOLS:
                vision.collect_pair(work, symbol, get, True, validation)
        finally:
            client.http.close()
        require(set(files) == expected, "INTAKE_SCOPE")
        ready = work / "transfer"
        ready.mkdir(mode=0o700)
        for url, data in files.items():
            (ready / url.rsplit("/", 1)[1]).write_bytes(data)
        require(read_transfer(ready, validation) == files, "INTAKE_CHANGED")
        publish_new(ready, folder, "INTAKE_CONFLICT")
    return dict(status="TRANSFER_VERIFIED", archives=len(files) // 2, inventorySha256=inventory(files),
                accepted=False)


def receipt_document(profiles):
    require(set(profiles) in ({"development"}, set(review.PROFILES)), "INTAKE_PROFILES")
    latest_profile = "validation" if "validation" in profiles else "development"
    for name, info in profiles.items():
        dataset.require_id(info["inventorySha256"])
        dataset.require_id(info["statementSha256"])
        dataset.require_id(info["dataset"])
        require(info["status"] == "COVERAGE_MATCH" and info["decision"] == review.ALLOW
                and info["storageDeclared"] is True and info["coverage"]["status"] == "MATCH"
                and encode(info["scope"]) == encode(review.plan(name)["scope"])
                and all(info[k] is False for k in ("accepted", "ownerIdentityVerified",
                                                    "rightsVerified", "disclosureAuthorized")), "INTAKE_RECEIPT")
    return dict(schema="source-intake-v1", archives=profiles[latest_profile]["scope"]["archives"],
                inventorySha256=profiles[latest_profile]["inventorySha256"],
                sharedArchives=58 if len(profiles) == 2 else 0, profiles=profiles, accepted=False,
                originAuthenticated=False, disclosureAuthorized=False)


def inspect_release(root, statements, versions):
    require(set(versions) == set(statements), "INTAKE_PROFILES")
    profiles, common = {}, {}
    for profile in review.PROFILES:
        if profile not in statements:
            continue
        validation = profile == "validation"
        folder = root / "validation" if validation else root
        version = versions[profile]
        result = review.check(profile, *statements[profile], root, version)
        require(result["status"] == "COVERAGE_MATCH", "INTAKE_PENDING")
        manifest = json.loads(dataset.verified(folder / "versions" / version / "manifest.json", version),
                              object_pairs_hook=unique_object)
        for symbol in vision.SYMBOLS:
            pages = manifest["series"][symbol]["pages"]
            for month, page in zip(vision.months(validation), pages, strict=True):
                url = vision.endpoint(symbol, month, validation)
                for suffix in ("", ".CHECKSUM"):
                    path = url + suffix
                    file = folder / "archives" / dataset.require_id(page["sha256"]) / path.rsplit("/", 1)[1]
                    raw = read_file(file)
                    if path in common:
                        require(common[path] == raw, "INTAKE_OVERLAP")
                    common[path] = raw
        require(set(common) == set(paths(validation)), "INTAKE_SCOPE")
        profiles[profile] = dict(result, inventorySha256=inventory(common))
    return receipt_document(profiles)


def read_receipt(root, pin):
    root = private_path(root)
    dataset._release_entry(root, folder=True)
    raw = read_file(root / RECEIPT)
    require(sha(raw) == dataset.require_id(pin), "INTAKE_RECEIPT")
    saved = json.loads(raw, object_pairs_hook=unique_object)
    require(encode(receipt_document(saved["profiles"])) == raw, "INTAKE_RECEIPT")
    return saved


def bind_statements(saved, statements):
    for name, (_, pin) in statements.items():
        require(name in saved["profiles"], "INTAKE_PROFILES")
        require(saved["profiles"][name]["statementSha256"] == pin, "INTAKE_STATEMENT")


def verify(root, pin, statements):
    authorize(statements)
    root = private_path(root)
    saved = read_receipt(root, pin)
    bind_statements(saved, statements)
    versions = {profile: info["dataset"] for profile, info in saved["profiles"].items()}
    require(encode(inspect_release(root, statements, versions)) == encode(saved), "INTAKE_REPLAY")
    return dict(saved, status="INTAKE_VERIFIED", receiptSha256=pin)


def intake(folder, statements, destination=None, pin=None):
    authorize(statements)
    require((destination is None) == (pin is None), "INTAKE_OPTIONS")
    validation = "validation" in statements
    if destination is not None:
        dataset.require_id(pin)
        destination = private_path(destination)
        require(not os.path.lexists(destination), "INTAKE_CONFLICT")
        require(not destination.is_relative_to(folder.absolute()), "INTAKE_PATH")
    files = read_transfer(folder, validation)
    digest = inventory(files)
    if destination is None:
        return dict(status="FILES_HASHED", archives=len(files) // 2, inventorySha256=digest, accepted=False)
    require(pin == digest, "INTAKE_CHANGED")
    with TemporaryDirectory(dir=destination.parent, prefix=".intake-") as tmp:
        root = Path(tmp)
        versions = {"development": dataset.sync(root, local_archives=files)}
        if validation:
            versions["validation"] = dataset.sync(root / "validation", validation=True, local_archives=files)
        receipt = inspect_release(root, statements, versions)
        require(receipt["inventorySha256"] == digest, "INTAKE_CHANGED")
        raw = encode(receipt)
        (root / RECEIPT).write_bytes(raw)
        publish_new(root, destination, "INTAKE_CONFLICT")
    return dict(receipt, status="INTAKE_IMPORTED", receiptSha256=sha(raw))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("action", choices=("fetch", "inventory", "import", "verify"))
    cli.add_argument("--development", required=True, nargs=2, metavar=("FILE", "SHA256"))
    cli.add_argument("--validation", nargs=2, metavar=("FILE", "SHA256"))
    cli.add_argument("--archives", type=Path)
    cli.add_argument("--root", type=Path)
    cli.add_argument("--inventory-sha256")
    cli.add_argument("--receipt-sha256")
    opts = cli.parse_args(argv)
    statements = {p: (Path(value[0]), value[1]) for p in review.PROFILES if (value := getattr(opts, p))}
    try:
        require((opts.archives is not None) == (opts.action != "verify")
                and (opts.root is not None) == (opts.action in ("import", "verify"))
                and (opts.inventory_sha256 is not None) == (opts.action == "import")
                and (opts.receipt_sha256 is not None) == (opts.action == "verify"), "INTAKE_OPTIONS")
        if opts.action == "fetch":
            result = fetch(opts.archives, statements)
        elif opts.action == "verify":
            result = verify(opts.root, opts.receipt_sha256, statements)
        else:
            result = intake(opts.archives, statements, opts.root, opts.inventory_sha256)
    except DataError as exc:
        if isinstance(exc.__cause__, DataError) and str(exc).split()[0].endswith(".zip"):
            exc = exc.__cause__
        code = str(exc).split()[0]
        print(json.dumps(dict(error=code)), file=sys.stderr)
        return 1 if code == "INTAKE_PENDING" else 2
    except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError, RuntimeError, AttributeError,
            subprocess.SubprocessError):
        print('{"error":"INTAKE_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
