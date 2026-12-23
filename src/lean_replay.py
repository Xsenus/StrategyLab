"""Pass a verified immutable snapshot to the offline LEAN portfolio process."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from dataset import ROOT, publish, read_dataset, require_id
from history import default_root
from portfolio import COSTS, WINDOWS
from vision import SYMBOLS, DataError, encode, sha

PROJECT = ROOT / "apps/StrategyLab.Lean"
DLL = PROJECT / "bin/Release/net10.0/StrategyLab.Lean.dll"


def rules_for(symbol, validation):
    if validation:
        from search import FIXED, grid

        return [dict(family=family, period=n, bps=10)
                for s, family, n, _ in grid(FIXED) if s == symbol]
    return [dict(family=family, period=n, bps=bps)
            for family, windows in WINDOWS.items() for n in windows for bps in COSTS]


def invoke(request, *, raw=False):
    if not DLL.is_file():
        raise DataError("BUILD_LEAN_RELEASE")
    # Keep local project configurations and credentials out of the replay process.
    allowed = ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
               "DOTNET_ROOT", "DOTNET_ROOT_X64", "LD_LIBRARY_PATH")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
    with tempfile.TemporaryDirectory() as work:
        result = subprocess.run(
            ["dotnet", str(DLL)], cwd=work, env=env, input=encode(request),
            capture_output=True, timeout=90,
        )
    if result.returncode:
        raise DataError("LEAN_INPUT" if result.returncode == 3 else "LEAN_REPLAY")
    data = json.loads(result.stdout)
    if (data["engine"] != "QuantConnect"
            or any(data[k] != request[k] for k in ("symbol", "mode", "dataset"))
            or [s["rule"] for s in data["scenarios"]] != request["rules"]):
        raise DataError("LEAN_CONTRACT")
    # Keep the CLR decimal literals instead of round-tripping them through float.
    return result.stdout.rstrip(b"\r\n") + b"\n" if raw else data


def replay(root, version, validation=False):
    require_id(version)
    source = root / "validation" if validation else root
    pairs = read_dataset(source, version, validation=validation)
    mode = "validation" if validation else "development"
    files = {}
    for symbol in SYMBOLS:
        candles = [dict(day=b["day_utc"], close=b["close"], volume=b["volume"])
                   for b in pairs[symbol]]
        request = dict(dataset=version, mode=mode, symbol=symbol, bars=candles,
                       rules=rules_for(symbol, validation))
        files[symbol[:3] + ".json"] = invoke(request, raw=True)
    binaries = [DLL, *(DLL.parent / ("QuantConnect." + name + ".dll")
                       for name in ("Common", "Indicators"))]
    body = encode(dict(dataset=version, mode=mode, engine="LEAN portfolio",
                       binaries={f.name: sha(f.read_bytes()) for f in binaries},
                       files={name: sha(data) for name, data in files.items()}))
    digest = sha(body)
    publish(root / "reports" / "lean" / digest, {**files, "manifest.json": body})
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--validation", action="store_true")
    args = parser.parse_args()
    try:
        digest = replay(args.root or default_root(), args.dataset, args.validation)
        print(json.dumps(dict(dataset=args.dataset, replay=digest)))
        return 0
    except DataError as error:
        print(json.dumps({"error": str(error).split()[0]}), file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        print('{"error":"LEAN_UNAVAILABLE"}', file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
