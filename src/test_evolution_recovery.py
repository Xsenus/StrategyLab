"""Exercise archive refresh and offline replay together, with synthetic ZIPs."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import evolution as lab
import evolution_market as market
import test_evolution_market as synthetic


def files(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, market.sha(p.read_bytes()))
        for p in root.rglob("*")
        if p.is_file()
    }


class EvolutionRecovery(unittest.TestCase):
    def verify(self, root, digest, *, damaged=False):
        before = files(root)
        out, err = StringIO(), StringIO()
        with (
            patch.object(market, "_get", side_effect=AssertionError("network")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            status = lab.main(["--root", str(root), "verify", digest])
        self.assertEqual(files(root), before)
        if damaged:
            self.assertEqual((status, out.getvalue()), (3, ""))
            self.assertEqual(err.getvalue().strip(), "EVOLUTION_FAILED DataError")
        else:
            self.assertEqual((status, err.getvalue()), (0, ""))
            self.assertEqual(out.getvalue().strip(), "EVOLUTION_VERIFIED " + digest)

    def test_corrected_last_close_does_not_replace_old_replay_inputs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        args = (root, synthetic.SYMBOL, "1d", 7, 4, 2)
        with patch.object(market, "_get", side_effect=synthetic.fixture):
            old_id, old = lab.run(*args)

        # Only the very last hour changes, outside every training window.
        last = int(datetime(2020, 12, 31, 23, tzinfo=UTC).timestamp()) * 1000
        original = synthetic.candle

        def corrected(stamp):
            row = original(stamp)
            if stamp == last:
                row[4] = "2.5"
            return row

        with (
            patch.object(market, "_get", side_effect=synthetic.fixture),
            patch.object(synthetic, "candle", corrected),
        ):
            new_id, new = lab.run(*args, refresh=True)
        self.assertNotEqual(old_id, new_id)
        self.assertNotEqual(old["plan"]["snapshot"], new["plan"]["snapshot"])
        self.assertEqual(old["folds"][:3], new["folds"][:3])
        self.assertEqual(old["folds"][3]["selection"], new["folds"][3]["selection"])
        self.assertNotEqual(
            old["folds"][3]["result"]["hold"]["netPct"],
            new["folds"][3]["result"]["hold"]["netPct"],
        )

        folder = root / "evolution"
        self.assertEqual((folder / "latest" / "ADA-1d").read_bytes(), new_id.encode())
        self.verify(root, old_id)

        # The cache and latest point to a complete, newer release. Neither
        # can stand in for the damaged original when verifying its report.
        december = folder / "markets" / old["plan"]["snapshot"] / "ADAUSDT-1h-2020-12.zip"
        december.write_bytes(b"damaged")
        self.verify(root, old_id, damaged=True)
        self.verify(root, new_id)


if __name__ == "__main__":
    unittest.main()
