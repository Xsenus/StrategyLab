"""Exercise the actual Npgsql calls with a stalled loopback peer and no database."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/StrategyLab.Web"


class RegistryDeadline(unittest.TestCase):
    def test_console_history_and_publication_cancel_while_waiting_for_a_connection(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "apps/StrategyLab.Web"
            folder.mkdir(parents=True)
            for pattern in ("*.cs", "*.csproj", "*.sql", "packages.lock.json"):
                for src in WEB.glob(pattern):
                    shutil.copyfile(src, folder / src.name)
            files = folder.parent / "StrategyLab.Data/SnapshotFiles.cs"
            files.parent.mkdir()
            shutil.copyfile(WEB.parent / "StrategyLab.Data/SnapshotFiles.cs", files)
            (Path(work) / "protocol").mkdir()
            shutil.copyfile(ROOT / "protocol/search-v1.json", Path(work) / "protocol/search-v1.json")
            # Keep all production types and their dependencies in this disposable build.
            program = folder / "Program.cs"
            source = program.read_text(encoding="utf-8")
            init = source.index("var test =")
            probe = Path(__file__).with_name("registry_deadline.cs").read_text(encoding="utf-8")
            program.write_text(source[:init] + probe + "\n" + source[init:], encoding="utf-8")
            for cmd in (["dotnet", "restore", "--locked-mode"],
                        ["dotnet", "build", "--no-restore", "-c", "Release"],
                        ["dotnet", "bin/Release/net10.0/StrategyLab.Web.dll", "probe"]):
                result = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip().splitlines(), [
                f"{phase} {kind} cancelled" for kind in ("handshake", "pool")
                for phase in ("history", "result", "state", "find", "enqueue", "claim", "pulse", "fail")
            ])
