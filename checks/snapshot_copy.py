"""Check daily-v1 snapshot identities and source rows during offline recovery."""

from dataclasses import dataclass
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path

from contracts import unique_object
from dataset import read_dataset
from idea_evidence import release_demo
from vision import HEADER, NUMBER, STOP, VALIDATION_END, DataError, sha


@dataclass(frozen=True)
class DatasetPath:
    """Keep the exact bytes that passed read_dataset's digest checks, including in a bundle."""
    path: object
    relative: Path
    location: dict
    captured: dict

    def __truediv__(self, part):
        return DatasetPath(self.path / part, self.relative / part, self.location, self.captured)

    @property
    def name(self):
        return self.relative.name

    def read_bytes(self):
        self.location["file"] = self.relative.as_posix()
        data = self.path.read_bytes()
        if self.name in ("manifest.json", "source.csv"):
            self.captured[self.relative] = data
        return data


def check_source(raw, bars):
    # DailyReader accepts a UTF-8 BOM, CR/LF/CRLF and equal duplicate days.
    # Only the first occurrence advances the ordered sequence of candles.
    try:
        lines = StringIO(raw.decode("utf-8").lstrip("\ufeff"), newline=None)
    except UnicodeDecodeError as exc:
        raise DataError("SNAPSHOT_SOURCE") from exc
    if lines.readline().removesuffix("\n") != HEADER:
        raise DataError("SNAPSHOT_SOURCE")
    fields = HEADER.split(",")
    seen = {}
    for line in lines:
        parts = line.removesuffix("\n").split(",")
        if len(parts) != len(fields):
            raise DataError("SNAPSHOT_SOURCE")
        day = parts[2]
        if day not in seen:
            if len(seen) >= len(bars) or day != bars[len(seen)]["day_utc"]:
                raise DataError("SNAPSHOT_SOURCE")
            seen[day] = bars[len(seen)]
        bar = seen[day]
        if None in bar or parts[:2] != [bar["venue"], bar["symbol"]]:
            raise DataError("SNAPSHOT_SOURCE")
        stored = [bar[key] for key in fields[3:]]
        if not all(isinstance(v, str) and NUMBER.fullmatch(v) for v in stored + parts[3:]):
            raise DataError("SNAPSHOT_SOURCE")
        values = tuple(map(Decimal, stored))
        if values != tuple(map(Decimal, parts[3:])):
            raise DataError("SNAPSHOT_SOURCE")
        # Two reissued files can agree on an impossible candle. Apply the
        # daily-v1 bounds exactly, including when a strategy uses only closes.
        opening, high, low, close, _ = values
        if not (0 < low <= opening <= high and low <= close <= high):
            raise DataError("SNAPSHOT_SOURCE")
    if len(seen) != len(bars):
        raise DataError("SNAPSHOT_SOURCE")


def check_copy(root, version, validation, location):
    prefix = Path("validation") if validation else Path()
    stop = VALIDATION_END if validation else STOP
    captured = {}
    path = DatasetPath(root / prefix, prefix, location, captured)
    try:
        series = read_dataset(path, version, validation=validation)
    except (KeyError, TypeError, AttributeError, DataError) as error:
        # An invalid reference between reads must not blame the preceding CSV.
        if not isinstance(error, DataError) or str(error) == "INVALID_ID":
            location.clear()
        raise
    manifest = prefix / "versions" / version / "manifest.json"
    location["file"] = manifest.as_posix()
    release = json.loads(captured[manifest], object_pairs_hook=unique_object)
    demo = release_demo(release, "SNAPSHOT_SCOPE")
    for symbol, entry in release["series"].items():
        snapshot = entry["id"]
        source = prefix / "snapshots" / snapshot / "source.csv"
        location["file"] = source.as_posix()
        raw = captured[source]
        # Mirror StrategyLab.Data/Program.cs, including the exclusive UTC date.
        if snapshot != sha(f"StrategyLab/daily-v1/{stop}/{sha(raw)}".encode()):
            raise DataError("SNAPSHOT_ID")
        check_source(raw, series[symbol])
    return demo
