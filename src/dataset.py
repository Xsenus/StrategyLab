"""Publish a two-instrument release, then load it without any network calls."""

import csv
import io
import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from vision import (
    DAY,
    HEADER,
    START,
    STOP,
    SYMBOLS,
    TERMS,
    DataError,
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


def require_id(value):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value):
        raise DataError("INVALID_ID")
    return value


def verified(path, digest):
    data = path.read_bytes()
    if sha(data) != require_id(digest):
        raise DataError(f"DIGEST_MISMATCH {path.name}")
    return data


def publish(directory, files):
    """Stage on the same volume. Never replace an existing immutable release."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    if not directory.exists():
        with TemporaryDirectory(dir=directory.parent, prefix=".pending-") as tmp:
            for name, data in files.items():
                (Path(tmp) / name).write_bytes(data)
            try:
                Path(tmp).rename(directory)
            except OSError:
                if not directory.is_dir():
                    raise
    if any((directory / name).read_bytes() != data for name, data in files.items()):
        raise DataError("RELEASE_CONFLICT")


def import_pair(root, symbol, raw):
    with TemporaryDirectory(dir=root) as staging:
        path = Path(staging) / "input.csv"
        path.write_bytes(raw)
        result = subprocess.run(
            [
                "dotnet",
                str(DLL),
                "import",
                str(path),
                STOP.isoformat(),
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
        or meta["rows"] != DAYS
        or meta["first"] != START.isoformat()
        or meta["last"] != (STOP - DAY).isoformat()
    ):
        raise DataError("COVERAGE " + symbol)
    return meta


def latest(root):
    return require_id((root / "latest").read_text(encoding="ascii").strip())


def sync(root, refresh=False):
    root.mkdir(parents=True, exist_ok=True)
    if not DLL.is_file():
        raise DataError("Build StrategyLab.slnx -c Release first")
    inputs = download(root, refresh)
    series, quality = {}, {}
    for symbol in SYMBOLS:
        raw, pages = inputs[symbol]
        meta = import_pair(root, symbol, raw)
        snapshot = root / "snapshots" / require_id(meta["id"])
        series[symbol] = dict(
            id=meta["id"],
            pages=pages,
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
        profile=PROFILE,
        calendar="1d UTC 24/7",
        series=series,
        quality_sha256=sha(report),
        usage="Binance Vision, local personal research",
        terms=TERMS,
        license="CC BY-NC-SA 4.0 + Vision Dataset Terms",
        available_utc="estimated at next UTC midnight, historical publication times unknown",
        excluded="Before warmup and from 2021-01-01 UTC onwards",
    )
    previous = latest(root) if (root / "latest").exists() else None
    if previous:
        old = json.loads(
            verified(root / "versions" / previous / "manifest.json", previous)
        )
        if {k: old.get(k) for k in manifest} == manifest:
            read_dataset(root, previous)
            return previous
    body = encode(dict(**manifest, parent=previous, created_utc=utc_now()))
    version = sha(body)
    publish(
        root / "versions" / version, {"manifest.json": body, "quality.json": report}
    )
    read_dataset(root, version)
    replace(root / "latest", (version + "\n").encode())
    return version


def read_dataset(root, version):
    folder = root / "versions" / require_id(version)
    release = json.loads(verified(folder / "manifest.json", version))
    if release["profile"] != PROFILE or set(release["series"]) != set(SYMBOLS):
        raise DataError("UNSUPPORTED_DATASET")
    verified(folder / "quality.json", release["quality_sha256"])
    series = {}
    for symbol, entry in release["series"].items():
        snapshot = root / "snapshots" / require_id(entry["id"])
        m = json.loads(verified(snapshot / "manifest.json", entry["manifest_sha256"]))
        if (
            m["schema"] != "daily-v1"
            or m["id"] != entry["id"]
            or m["symbol"] != symbol
            or m["timeframe"] != "1d"
            or m["as_of_utc"] != STOP.isoformat()
        ):
            raise DataError("SNAPSHOT_METADATA")
        verified(snapshot / "source.csv", m["source_sha256"])
        bars = verified(snapshot / "bars.csv", m["bars_sha256"])
        reader = csv.DictReader(io.StringIO(bars.decode("ascii")))
        if reader.fieldnames != (HEADER + ",tradable").split(","):
            raise DataError("BARS_HEADER")
        rows = list(reader)
        if len(rows) != DAYS:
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
