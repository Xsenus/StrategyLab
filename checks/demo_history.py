"""Create a new, offline StrategyLab DEMO directory with both synthetic profiles."""

import argparse
import calendar
from datetime import date
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dataset  # noqa: E402
import vision  # noqa: E402
from atomic_directory import publish_new  # noqa: E402
from bundle_files import DEMO, LABEL  # noqa: E402


def archive(symbol, first, validation, *, review_case=False, selection_case=False):
    # Always check the frozen window before generating even the first candle.
    path = vision.endpoint(symbol, first, validation)
    filename = path.rsplit("/", 1)[1]
    base, step, period, offset = (800, 3, 94, 0) if symbol == "BTC/USDT" else (240, 2, 82, 19)
    if selection_case:
        # L24 uses two unrelated artificial paths, including their warm-up.
        period, offset = (29 if validation else 65), 0
    elif review_case and symbol == "BTC/USDT":
        # Deliberate 28-day periodicity for testing the *positive* route to a
        # human reviewer. A 60-day lookback on this fixture is just four days.
        step, period = 6, 28

    def close(tick):
        phase = tick % period
        if selection_case:
            return 100 + (phase if validation else min(phase, period - 1 - phase))
        # A flat, untradable day just after the 20-day momentum signal turns up.
        if phase == 12:
            phase -= 1
        return base + step * min(phase, period - phase)

    lines = []
    for i in range(calendar.monthrange(first.year, first.month)[1]):
        day = first + vision.DAY * i
        tick = (day - vision.START).days + offset
        start = (day - date(1970, 1, 1)).days * 86_400_000
        opening, last = close(tick - 1), close(tick)
        volume = 0 if not selection_case and tick % period == 12 else 10 + tick % 23
        lines.append(f"{start},{opening},{max(opening, last)},{min(opening, last)},{last},"
                     f"{volume},{start + 86_399_999},{last * volume},{int(volume > 0)},0,0,0")
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as out:
        # Fixed ZIP metadata keeps the synthetic source hashes reproducible.
        member = ZipInfo(filename.removesuffix(".zip") + ".csv")
        member.create_system = 0
        out.writestr(member, "\n".join(lines).encode("ascii"))
    body = buffer.getvalue()
    return {path: body, path + ".CHECKSUM": f"{vision.sha(body)}  {filename}\n".encode("ascii")}


def prepare_profile(root, validation, *, review_case=False, selection_case=False):
    if not dataset._marked(root):
        raise vision.DataError("DEMO_SCOPE")
    inputs = {}
    # Keep verified archives for replay. Discard the loader's private cache so
    # synthetic digests cannot become fresh provider checksums in a later sync.
    with TemporaryDirectory(dir=root) as temp:
        staging = Path(temp)
        for symbol in vision.SYMBOLS:
            records, pages = [vision.HEADER], []
            for first in vision.months(validation):
                if selection_case:
                    replies = archive(symbol, first, validation, selection_case=True)
                else:
                    replies = archive(symbol, first, validation, review_case=review_case)
                rows, page = vision.load_month(staging, symbol, first, replies.__getitem__,
                                               validation=validation)
                pages.append(page)
                records.extend(",".join(("BINANCE", symbol, *row)) for row in rows)
            inputs[symbol] = ("\n".join(records) + "\n").encode("ascii"), pages
        (staging / "archives").rename(root / "archives")
    version = dataset.sync(root, validation=validation, demo_inputs=inputs)
    if dataset.latest(root) != version:
        raise vision.DataError("DEMO_RELEASE")
    end = vision.VALIDATION_END if validation else vision.STOP
    return dict(dataset=version, first=str(vision.START), last=str(end - vision.DAY),
                rowsPerSymbol=(end - vision.START).days)


def create(destination, *, review_case=False):
    if os.path.lexists(destination) or ".." in destination.parts:
        raise vision.DataError("DEMO_DESTINATION")
    if not dataset.DLL.is_file():
        raise vision.DataError("DEMO_BUILD")
    dataset._release_parents(destination, create=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".pending-demo-") as temp:
        stage = Path(temp) / "history"
        for folder in (stage, stage / "validation"):
            folder.mkdir()
            (folder / DEMO).write_bytes(LABEL)
        development = prepare_profile(stage, False, review_case=review_case)
        validation = prepare_profile(stage / "validation", True, review_case=review_case)
        if not all(dataset._marked(folder) for folder in (stage, stage / "validation")):
            raise vision.DataError("DEMO_SCOPE")
        publish_new(stage, destination, "DEMO_DESTINATION")
    return dict(status="DEMO_READY", scope="demo", development=development, validation=validation)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--destination", type=Path, required=True, help="New private directory")
    args = cli.parse_args(argv)
    try:
        result = create(args.destination)
    except vision.DataError as error:
        code = str(error)
        if code not in {"DEMO_DESTINATION", "DEMO_SCOPE", "DEMO_BUILD", "DEMO_RELEASE"}:
            code = "DEMO_PREPARATION"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        code = "DEMO_PREPARATION"
    else:
        print(json.dumps(result))
        return 0
    print(json.dumps(dict(status="DEMO_FAILED", error=code)), file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
