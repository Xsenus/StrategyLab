"""Exercise the worker contract before any access to the history root."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import search
from research import NIGHT, candidate_pool
from vision import DataError


class WorkerRequest(unittest.TestCase):
    version = "a" * 64
    night = dict(NIGHT, day="2026-12-26")

    def read(self, spec, **extra):
        body = json.dumps(dict(dataset=self.version, spec=spec, **extra)).encode()
        return search.read_worker_request(io.BytesIO(body))

    def test_queue_and_manual_payloads(self):
        self.assertEqual(self.read(search.FIXED)["spec"], search.FIXED)
        self.assertEqual(self.read(dict(search.FIXED, mode="explore"), previous=[])["previous"], [])
        self.assertEqual(self.read(self.night)["dataset"], self.version)
        ids = [row["id"] for row in candidate_pool()]
        self.assertEqual(self.read(self.night, previous=ids)["previous"], ids)

    def test_reject_numeric_lookalikes_in_frozen_specs(self):
        for field in ("min", "max", "step"):
            with self.subTest(field=field):
                changed = {**search.FIXED, field: float(search.FIXED[field])}
                with self.assertRaisesRegex(DataError, "^INVALID_GRID$"):
                    search.grid(changed)
                with self.assertRaisesRegex(DataError, "^RESEARCH_SPEC$"):
                    self.read({**self.night, field: float(NIGHT[field])})
        with self.assertRaisesRegex(DataError, "^RESEARCH_SPEC$"):
            self.read(dict(self.night, step=True))
        for day in ("2026-02-29", "20261226", "2026-12-26T12:00"):
            with self.assertRaisesRegex(DataError, "^RESEARCH_DATE$"):
                self.read(dict(self.night, day=day))

    def test_exclusions_are_unique_known_research_ideas_only(self):
        idea = "BTC-sma-and-momentum-5"
        for previous in (False, None, {}, idea, [1], [[]], ["BTC-sma-5"], [idea, idea]):
            with self.subTest(previous=previous), self.assertRaisesRegex(DataError, "^INVALID_PREVIOUS$"):
                self.read(self.night, previous=previous)
        with self.assertRaisesRegex(DataError, "^INVALID_PREVIOUS$"):
            self.read(search.FIXED, previous=[idea])

    def test_invalid_wire_data_is_bounded_and_never_starts_calculation(self):
        body = search.compact(dict(dataset=self.version, spec=search.FIXED))
        cases = [b"null", b"[]", b"{}", b"\xff", b"[" * 2000, body + b"{}",
                 body.replace(b'"spec":', b'"spec":null,"spec":'),
                 body.replace(b'"min":', b'"min":5,"min":'),
                 body.replace(b'"spec":', b'"private":1,"spec":'),
                 body.replace(search.compact(search.FIXED), b'null'),
                 body + b" " * search.MAX_JOB_BYTES]
        with tempfile.TemporaryDirectory() as tmp, patch("search.search") as run, \
                patch.object(sys, "argv", ["search.py", "worker", "--root", tmp]):
            for data in cases:
                stream = io.TextIOWrapper(io.BytesIO(data))
                with self.subTest(data=data[:80]), patch.object(sys, "stdin", stream), \
                        redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(search.main(), 3)
                    self.assertEqual(err.getvalue(), "INVALID_JOB\n")
                    self.assertEqual(out.getvalue(), "")
                    self.assertLessEqual(stream.buffer.tell(), search.MAX_JOB_BYTES + 1)
                stream.close()
            run.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])
