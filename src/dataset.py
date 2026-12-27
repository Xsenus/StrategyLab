"""Publish a two-instrument release, then load it without any network calls."""

import csv
import io
import json
import os
import re
import stat
import subprocess
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from vision import (
    DAY,
    HEADER,
    START,
    STOP,
    SYMBOLS,
    TERMS,
    VALIDATION_END,
    DataError,
    collect_pair,
    download,
    encode,
    replace,
    sha,
    utc_now,
)

ROOT = Path(__file__).resolve().parents[1]
DLL = ROOT / "apps/StrategyLab.Data/bin/Release/net10.0/StrategyLab.Data.dll"
DAYS = (STOP - START).days
PROFILE = "vision-spot-monthly-ms/dev-2019-2020/v1"
DEMO_MARKER = "SYNTHETIC-DEMO.txt"


class Series(dict):
    """Carry the scope of the pinned release even in an isolated worker."""

    demo = False


def require_id(value):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value):
        raise DataError("INVALID_ID")
    return value


def verified(path, digest):
    data = path.read_bytes()
    if sha(data) != require_id(digest):
        raise DataError(f"DIGEST_MISMATCH {path.name}")
    return data


def _release_entry(path, *, folder=False):
    info = path.lstat()
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    if (not kind(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not folder and info.st_nlink != 1):
        raise DataError("RELEASE_CONFLICT")
    return info


def _release_parents(directory, *, create=False):
    # Check each existing parent before creating anything below it.
    for parent in reversed(directory.absolute().parents):
        try:
            _release_entry(parent, folder=True)
        except FileNotFoundError:
            if not create:
                raise
            parent.mkdir(exist_ok=True)
            _release_entry(parent, folder=True)


def bounded_bytes(path, limit, code):
    """Check the open descriptor before reading a bounded, regular local file."""
    _release_parents(path)
    info = _release_entry(path)
    if info.st_size > limit:
        raise DataError(code)

    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=opener) as stream:
        actual = os.fstat(stream.fileno())
        if (not os.path.samestat(info, actual) or not stat.S_ISREG(actual.st_mode)
                or actual.st_nlink != 1 or info.st_size != actual.st_size):
            raise DataError(code)
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise DataError(code)
    return data


def _check_release(directory, names):
    _release_parents(directory)
    _release_entry(directory, folder=True)
    if {p.name for p in directory.iterdir()} != names:
        raise DataError("RELEASE_CONFLICT")
    return {name: _release_entry(directory / name).st_size for name in names}


def publish(directory, files):
    """Publish one flat package or verify an identical concurrent publication."""
    # The isolated Windows calculator imports dataset but never publishes.
    from atomic_directory import publish_new

    if not files or any(
        not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}", name)
        or name.endswith(".") or PureWindowsPath(name).is_reserved()
        for name in files
    ) or len({name.lower() for name in files}) != len(files):
        raise DataError("RELEASE_NAME")

    _release_parents(directory, create=True)
    if not os.path.lexists(directory):
        with TemporaryDirectory(dir=directory.parent, prefix=".pending-") as tmp:
            for name, data in files.items():
                (Path(tmp) / name).write_bytes(data)
            try:
                publish_new(tmp, directory, "RELEASE_CONFLICT")
            except DataError:
                if not os.path.lexists(directory):
                    raise
    sizes = _check_release(directory, files.keys())
    if any(sizes[name] != len(data) or (directory / name).read_bytes() != data
           for name, data in files.items()):
        raise DataError("RELEASE_CONFLICT")


def import_pair(root, symbol, raw, stop=STOP):
    with TemporaryDirectory(dir=root) as staging:
        path = Path(staging) / "input.csv"
        path.write_bytes(raw)
        result = subprocess.run(
            [
                "dotnet",
                str(DLL),
                "import",
                str(path),
                stop.isoformat(),
                str(root / "snapshots"),
            ],
            capture_output=True,
            timeout=60,
        )
    if result.returncode:
        folder = root / "quarantine" / uuid4().hex
        replace(folder / "source.csv", raw)
        replace(folder / "error.json", result.stderr)
        raise DataError(
            "IMPORT " + symbol + " " + result.stderr.decode(errors="replace")[:300]
        )
    meta = json.loads(result.stdout)
    if (
        meta["symbol"] != symbol
        or meta["venue"] != "BINANCE"
        or meta["rows"] != (stop - START).days
        or meta["first"] != START.isoformat()
        or meta["last"] != (stop - DAY).isoformat()
    ):
        raise DataError("COVERAGE " + symbol)
    return meta


def latest(root):
    return require_id((root / "latest").read_text(encoding="ascii").strip())


def _marked(root):
    try:
        info = (root / DEMO_MARKER).lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise DataError("DEMO_SCOPE")
    return True


def _demo_release(release):
    demo = release.get("demo", False)
    if type(demo) is not bool:
        raise DataError("UNSUPPORTED_DATASET")
    return demo


def _release_metadata(root, version, demo):
    folder = root / "versions" / require_id(version)
    _check_release(folder, {"manifest.json", "quality.json"})
    manifest = json.loads(verified(folder / "manifest.json", version))
    if _demo_release(manifest) != demo:
        raise DataError("DEMO_SCOPE")
    return manifest


def _current_release(root, demo):
    if os.path.lexists(root / "latest"):
        _release_entry(root / "latest")
        version = latest(root)
        return version, _release_metadata(root, version, demo)
    # Standalone restores intentionally have no marker or latest pointer.
    # Check immutable releases before creating any cache, lock or live client.
    versions = root / "versions"
    if os.path.lexists(versions):
        _release_entry(versions, folder=True)
        for folder in versions.iterdir():
            if re.fullmatch(r"[a-f0-9]{64}", folder.name):
                _release_metadata(root, folder.name, demo)
    return None, None


def _scope(root, validation, demo):
    base = root.parent if validation else root
    if _marked(base) != demo or (validation and _marked(root) != demo):
        raise DataError("DEMO_SCOPE")
    _current_release(root, demo)
    # A restored validation tree must not receive a new live development
    # release either, and vice versa.
    other = base if validation else base / "validation"
    if _marked(other) and not demo:
        raise DataError("DEMO_SCOPE")
    _current_release(other, demo)


def sync(root, refresh=False, *, validation=False, demo_inputs=None, local_archives=None):
    """Only a marked DEMO tree can receive generated inputs. Never refresh it online."""
    from search_storage import publication_lock

    demo = demo_inputs is not None
    if demo and (refresh or local_archives is not None):
        raise DataError("DEMO_SCOPE")
    if local_archives is not None and refresh:
        raise DataError("OFFLINE_REFRESH")
    _scope(root, validation, demo)
    root.mkdir(parents=True, exist_ok=True)
    if not DLL.is_file():
        raise DataError("Build StrategyLab.slnx -c Release first")
    # Holding the per-profile lock across the cache read and every refresh
    # prevents a delayed reader from publishing superseded candles. An OS
    # lock is released on exit, including after an interrupted download.
    lock = root / ".release.lock"
    _release_parents(lock)
    if os.path.lexists(lock):
        _release_entry(lock)
    with publication_lock(lock):
        _release_entry(lock)
        previous, old = _current_release(root, demo)
        if local_archives is not None:
            # A local inventory must never borrow an older archive or a cached proof.
            if previous or any(os.path.lexists(root / name) for name in ("archives", "cache", "versions")):
                raise DataError("OFFLINE_CONFLICT")
            # Local ingestion is not a same-day check against the publisher.
            with TemporaryDirectory(dir=root) as staging:
                inputs = {symbol: collect_pair(Path(staging), symbol, local_archives.__getitem__, True, validation)
                          for symbol in SYMBOLS}
                (Path(staging) / "archives").rename(root / "archives")
        elif demo:
            inputs = demo_inputs
        else:
            inputs = download(root, refresh, validation)
        return _publish_inputs(root, validation, demo, inputs, previous, old)


def _publish_inputs(root, validation, demo, inputs, previous, old):
    stop = VALIDATION_END if validation else STOP
    series, quality = {}, {}
    for symbol in SYMBOLS:
        raw, pages = inputs[symbol]
        meta = import_pair(root, symbol, raw, stop)
        snapshot = root / "snapshots" / require_id(meta["id"])
        series[symbol] = dict(
            id=meta["id"],
            pages=[dict(page, demo=True) for page in pages] if demo else pages,
            manifest_sha256=sha((snapshot / "manifest.json").read_bytes()),
        )
        quality[symbol] = dict(
            rows=meta["rows"],
            first=meta["first"],
            last=meta["last"],
            duplicates=meta["duplicates"],
            zero_volume_days=meta["zero_volume_days"],
            gaps=0,
            rejected=0,
            archives_verified=len(pages),
        )
    report = encode(quality)
    manifest = dict(
        profile=PROFILE if not validation else "vision-spot/validation-2021-2023/v1",
        calendar="1d UTC 24/7",
        series=series,
        quality_sha256=sha(report),
        usage="Binance Vision, local personal research",
        terms=TERMS,
        license="CC BY-NC-SA 4.0 + Vision Dataset Terms",
        available_utc="estimated at next UTC midnight, historical publication times unknown",
        excluded=f"Before warmup and from {stop} UTC onwards",
    )
    if demo:
        manifest.update(demo=True, usage="StrategyLab synthetic data (DEMO)", terms=None, license=None,
                        available_utc="Artificial daily candles for offline exercises only")
    if previous and {k: old.get(k) for k in manifest} == manifest:
        read_dataset(root, previous, validation=validation)
        return previous
    body = encode(dict(**manifest, parent=previous, created_utc=utc_now()))
    version = sha(body)
    publish(root / "versions" / version, {"manifest.json": body, "quality.json": report})
    read_dataset(root, version, validation=validation)
    replace(root / "latest", (version + "\n").encode())
    return version


def read_dataset(root, version, *, validation=False):
    stop = VALIDATION_END if validation else STOP
    profile = "vision-spot/validation-2021-2023/v1" if validation else PROFILE
    folder = root / "versions" / require_id(version)
    release = json.loads(verified(folder / "manifest.json", version))
    if release["profile"] != profile or set(release["series"]) != set(SYMBOLS):
        raise DataError("UNSUPPORTED_DATASET")
    verified(folder / "quality.json", release["quality_sha256"])
    series = Series()
    series.demo = _demo_release(release)
    for symbol, entry in release["series"].items():
        snapshot = root / "snapshots" / require_id(entry["id"])
        m = json.loads(verified(snapshot / "manifest.json", entry["manifest_sha256"]))
        if (
            m["schema"] != "daily-v1"
            or m["id"] != entry["id"]
            or m["symbol"] != symbol
            or m["timeframe"] != "1d"
            or m["as_of_utc"] != stop.isoformat()
        ):
            raise DataError("SNAPSHOT_METADATA")
        verified(snapshot / "source.csv", m["source_sha256"])
        bars = verified(snapshot / "bars.csv", m["bars_sha256"])
        reader = csv.DictReader(io.StringIO(bars.decode("ascii")))
        if reader.fieldnames != (HEADER + ",tradable").split(","):
            raise DataError("BARS_HEADER")
        rows = list(reader)
        if len(rows) != (stop - START).days:
            raise DataError("COVERAGE")
        for i, row in enumerate(rows):
            if (
                row["venue"] != "BINANCE"
                or row["symbol"] != symbol
                or row["day_utc"] != (START + i * DAY).isoformat()
                or row["tradable"] != ("true" if float(row["volume"]) > 0 else "false")
            ):
                raise DataError("BARS_CALENDAR")
        series[symbol] = rows
    return series
