"""Offline M1 rehearsal with invented ZIPs, real daily importer and saved LEAN journals."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import demo_history  # noqa: E402
import m1_review as audit  # noqa: E402
import compare_lean  # noqa: E402
import dataset  # noqa: E402
import history  # noqa: E402
import lean_replay  # noqa: E402
from test_history import fake_zip, response  # noqa: E402
import vision  # noqa: E402
from vision import encode, sha  # noqa: E402


def history_digest(root, version):
    return Path(history.backtest(root, version)["report"]).parent.name


def publish(folder, name, meta, files):
    raw = encode(meta)
    dataset.publish(folder / sha(raw), {name: raw, **files})
    return sha(raw)


def revisions(repo):
    """Create two local Git trees without a checkout or a remote, even on shallow CI."""
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    for who in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{who}_NAME"] = "Первый автор"
        env[f"GIT_{who}_EMAIL"] = "private@example.invalid"
        env[f"GIT_{who}_DATE"] = "2024-02-29T12:34:56+07:00"

    def git(*args, data=None):
        return subprocess.check_output(["git", "-C", repo, *args], env=env, input=data).strip().decode("ascii")

    git("init", "--quiet", "--bare", "--object-format=sha1")
    modules = {}
    for name in audit.HISTORY_MODULES:
        body = (dataset.ROOT / "src" / (name + ".py")).read_bytes()
        modules[name] = git("hash-object", "-w", "--stdin", data=body)

    def commit(*parents):
        lines = [f"100644 blob {oid}\t{name}.py\n" for name, oid in modules.items()]
        src = git("mktree", data="".join(lines).encode())
        tree = git("mktree", data=f"040000 tree {src}\tsrc\n".encode())
        return git("commit-tree", tree, *parents, "-m", "synthetic M1")

    current = modules["history"]
    modules["history"] = git("hash-object", "-w", "--stdin", data=b"older history\n")
    previous = commit()
    modules["history"] = current
    env["GIT_AUTHOR_NAME"] = 'Тест & "M1_DATA" Git'
    return previous, commit("-p", previous)


class M1Review(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.root = base / "учебная история"
        cls.root.mkdir()
        (cls.root / dataset.DEMO_MARKER).write_bytes(demo_history.LABEL)
        transport = cls.enterClassContext(patch.object(vision.http.client, "HTTPSConnection"))
        transport.return_value.request.side_effect = AssertionError("transport")
        cls.version = demo_history.prepare_profile(cls.root, False)["dataset"]
        cls.report = history_digest(cls.root, cls.version)
        cls.replay = lean_replay.replay(cls.root, cls.version)
        cls.comparison = compare_lean.compare(cls.root, cls.replay)["digest"]
        # Exercise the old unmarked provider-shaped manifests using only local
        # fake ZIPs. Even this branch must never claim verified data rights.
        cls.unmarked = base / "unmarked"
        with patch.object(vision.Client, "get", side_effect=response):
            cls.legacy = dataset.sync(cls.unmarked)
        cls.legacy_report = history_digest(cls.unmarked, cls.legacy)
        cls.enterClassContext(patch.object(vision, "Client", side_effect=AssertionError("transport")))
        cls.enterClassContext(patch.object(dataset, "download", side_effect=AssertionError("download")))

    def cli(self, *, root=None, version=None, report=None, comparison=None, html=None, error=None, process=False,
            commit=None):
        flags = ["--root", str(root or self.root), "--dataset", version or self.version,
                 "--report", report or self.report]
        if comparison is not None:
            flags += ["--comparison", comparison]
        if html is not None:
            flags += ["--html", str(html)]
        if commit is not None:
            flags += ["--commit", commit]
        if process:
            p = subprocess.run([sys.executable, "-I", "-B", audit.__file__, *flags],
                               text=True, capture_output=True, timeout=90)
            code, out, err = p.returncode, p.stdout, p.stderr
        else:
            guard = (nullcontext() if commit is not None else
                     patch.object(subprocess, "run", side_effect=AssertionError("unexpected process")))
            with (redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr, guard,
                  patch.object(dataset, "latest", side_effect=AssertionError("latest")),
                  patch.object(history, "publish", side_effect=AssertionError("report write")),
                  patch.object(compare_lean, "publish", side_effect=AssertionError("comparison write"))):
                code = audit.main(flags)
            out, err = stdout.getvalue(), stderr.getvalue()
        if error:
            self.assertEqual((code, out, json.loads(err)), (2, "", dict(error=error)))
            return
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def release(self, mutate, *, root=None, version=None):
        directory = (root or self.root) / "versions"
        original = directory / (version or self.version)
        meta = json.loads((original / "manifest.json").read_bytes())
        quality = json.loads((original / "quality.json").read_bytes())
        mutate(meta, quality)
        meta["quality_sha256"] = sha(encode(quality))
        return publish(directory, "manifest.json", meta, {"quality.json": encode(quality)})

    def test_optional_lean_run_reproduces_both_original_journals_without_touching_inputs(self):
        def inventory():
            return {p: (sha(p.read_bytes()), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}

        before = inventory()
        args = ["--root", str(self.root), "--dataset", self.version, "--report", self.report, "--rerun-lean"]
        with redirect_stderr(StringIO()) as err:
            self.assertEqual(audit.main(args), 2)
        self.assertEqual(json.loads(err.getvalue()), {"error": "M1_LEAN_OPTIONS"})
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(audit.main(args + ["--comparison", self.comparison]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(inventory(), before)
        self.assertIs(result["lean"]["engineRerun"], True)
        self.assertIs(result["lean"]["binariesVerified"], True)
        self.assertEqual(result["lean"]["replay"], self.replay)
        self.assertIs(result["accepted"], False)
        self.assertIs(result["disclosureAuthorized"], False)

    def test_optional_lean_requires_local_build_before_and_after_and_exact_journals(self):
        engine = json.loads((self.root / "reports/lean" / self.replay / "manifest.json").read_bytes())
        series = dataset.read_dataset(self.root, self.version)
        for name in engine["binaries"]:
            with self.subTest(file=name), patch.object(lean_replay, "invoke", side_effect=AssertionError("ran")), \
                    self.assertRaisesRegex(vision.DataError, "^M1_LEAN_BUILD$"):
                different = dict(engine, binaries={**engine["binaries"], name: "0" * 64})
                audit.replay_lean(self.version, series, different)
        with patch.object(lean_replay, "invoke", return_value=b"changed"), \
                self.assertRaisesRegex(vision.DataError, "^M1_LEAN_REPLAY$"):
            audit.replay_lean(self.version, series, engine)
        def substitute(request, *, raw):
            self.assertTrue(raw)
            engine["binaries"]["StrategyLab.Lean.dll"] = "0" * 64
            name = request["symbol"][:3] + ".json"
            return (self.root / "reports/lean" / self.replay / name).read_bytes()

        with patch.object(lean_replay, "invoke", side_effect=substitute) as run, \
                self.assertRaisesRegex(vision.DataError, "^M1_LEAN_BUILD$"):
            audit.replay_lean(self.version, series, engine)
        self.assertEqual(run.call_count, 2)

    def test_read_only_demo_replay_and_lean_match(self):
        def inventory():
            return {p: (sha(p.read_bytes()), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}

        before = inventory()
        result = self.cli(comparison=self.comparison)
        self.assertEqual(inventory(), before)
        self.assertEqual((result["scope"], result["rights"]["status"]), ("demo", "DEMO"))
        self.assertFalse(result["accepted"] or result["disclosureAuthorized"])
        self.assertFalse(result["rights"]["storagePermissionVerified"])
        self.assertEqual(result["coverage"]["archivesVerified"], 58)
        self.assertEqual(set(result["coverage"]["pairs"]), set(vision.SYMBOLS))
        for pair in result["coverage"]["pairs"].values():
            self.assertEqual((pair["archives"], pair["first"], pair["last"], pair["rows"]),
                             (29, "2018-08-24", "2020-12-31", 861))
        report, lean = result["history"], result["lean"]
        self.assertEqual((report["status"], report["scenarios"], report["scoredRows"], report["fills"],
                          report["blocked"]), ("REPRODUCED", 32, 23392, 414, 34))
        self.assertEqual((lean["status"], lean["bars"], lean["replay"]), ("MATCH", 23392, self.replay))
        self.assertFalse(lean["engineRerun"] or lean["binariesVerified"])

    def test_portable_html_pins_all_csv_rows_and_has_no_provider_urls_for_demo(self):
        path = self.root.parent / "m1.html"
        result = self.cli(html=path, comparison=self.comparison)
        page = path.read_bytes()
        self.assertEqual(result.pop("view"), dict(html=str(path), sha256=sha(page)))
        self.assertNotIn(str(self.root).encode(), page)
        self.assertNotIn(vision.HOST.encode(), page)
        self.assertIn(b"default-src 'none'", page)
        self.assertNotIn("producer", result)
        self.assertNotIn("Исходники расчёта в Git".encode(), page)
        self.assertIn((dataset.ROOT / "src/m1_view.js").read_text(encoding="utf-8").encode(), page)
        data = json.loads(page.split(b'id="data">')[1].split(b"</script>")[0])
        self.assertEqual(data["review"], result)
        self.assertEqual(len(data["runs"]), 32)
        folder = self.root / "reports" / self.report

        def table(name):
            return list(csv.DictReader((folder / (name + ".csv")).read_text().splitlines()))

        trace, trades, results = map(table, ("trace", "trades", "results"))
        trade = 1
        for pos, run in enumerate(data["runs"]):
            self.assertEqual(run["resultLine"], pos + 2)
            self.assertEqual(run["traceLine"], pos * 731 + 2)
            self.assertEqual(len(run["rows"]), 731)
            m = run["metrics"]
            self.assertEqual(m["net_pct"], float(results[pos]["net_pct"]))
            series = data["inputs"][m["symbol"]]
            self.assertIsNone(series["publicationUtc"])
            self.assertEqual(len(series["archives"]), 29)
            for i, record in enumerate(run["rows"]):
                values = dict(zip(data["columns"], record, strict=True))
                raw = trace[run["traceLine"] + i - 2]
                self.assertEqual([raw[k] for k in ("symbol", "rule", "lookback", "cost_bps")],
                                 [str(m[k]) for k in ("symbol", "rule", "lookback", "cost_bps")])
                self.assertEqual(raw["signal_day"], series["candles"][i + 129][0])
                self.assertEqual(raw["day_utc"], series["candles"][i + 130][0])
                self.assertEqual(float(raw["close"]), float(series["candles"][i + 130][1]))
                self.assertEqual(values["equity"], float(raw["equity"]))
                if values["action"] in ("BUY", "SELL"):
                    trade += 1
                    self.assertEqual(values["tradeLine"], trade)
                    self.assertEqual(raw, trades[trade - 2])
                else:
                    self.assertIsNone(values["tradeLine"])
        self.assertEqual(trade - 1, len(trades))
        self.cli(html=path, error="M1_HTML_EXISTS")
        self.assertEqual(page, path.read_bytes())
        self.cli(html=self.root / "bad.html", error="M1_HTML_PATH")
        self.assertFalse((self.root / "bad.html").exists())

    def test_commit_and_shallow_copy_bind_the_report_without_claiming_source_authorship(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = base / "локальный Git"
        previous, commit = revisions(repo)
        hashes = json.loads((self.root / "reports" / self.report / "manifest.json").read_bytes())["code"]
        for shallow in (False, True):
            if shallow:
                (repo / "shallow").write_bytes((commit + "\n").encode("ascii"))
            target = base / f"report-{shallow}.html"
            with self.subTest(shallow=shallow), patch.object(audit, "ROOT", repo):
                result = self.cli(commit=commit, html=target)
                page = target.read_bytes()
                self.assertEqual(result.pop("view")["sha256"], sha(page))
                payload = json.loads(page.split(b'id="data">')[1].split(b"</script>")[0])
                self.assertEqual(payload["review"], result)
                self.assertIn("Исходники расчёта в Git".encode(), page)
                self.assertNotIn("Не указан в отчёте".encode(), page)
                self.assertNotIn(b"private@example.invalid", page)
                for source in payload["inputs"].values():
                    self.assertEqual(source["author"], "StrategyLab · DEMO")
                    self.assertIsNone(source["publicationUtc"])
                producer = result["producer"]
                self.assertEqual(producer["revision"], commit)
                self.assertIs(producer["shallow"], shallow)
                self.assertEqual(set(producer["files"]), {f"src/{name}.py" for name in hashes})
                if shallow:
                    self.assertNotIn("Тест &".encode(), page)
                    self.assertIn("Авторы последних изменений неизвестны".encode(), page)
                else:
                    self.assertIn("Тест &amp; &quot;M1_DATA&quot; Git".encode(), page)
                for name, digest in hashes.items():
                    record = producer["files"][f"src/{name}.py"]
                    self.assertEqual(record["sha256"], digest)
                    self.assertIn(digest.encode(), page)
                    if shallow:
                        self.assertIsNone(record["lastChange"])
                    else:
                        self.assertEqual(record["lastChange"], dict(
                            commit=commit if name == "history" else previous,
                            author='Тест & "M1_DATA" Git' if name == "history" else "Первый автор",
                            authoredAt="2024-02-29T12:34:56+07:00"))

    def test_commit_must_exist_locally_and_match_all_seven_modules_before_html(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = base / "git"
        previous, commit = revisions(repo)
        path = base / "rejected.html"
        with patch.object(audit, "ROOT", repo):
            self.cli(commit=previous, html=path, error="M1_PRODUCER")
            self.cli(commit="0" * 40, html=path, error="M1_COMMIT")
            for invalid in (None, "HEAD", commit[:12], "--all", commit + ":src/history.py"):
                with self.subTest(invalid=invalid), patch.object(subprocess, "check_output") as run:
                    with self.assertRaisesRegex(vision.DataError, "^M1_COMMIT$"):
                        audit.producer(invalid, {})
                    run.assert_not_called()
        self.assertFalse(path.exists())

    def test_unmarked_html_has_no_approval_or_lean_claim(self):
        path = self.root.parent / "local.html"
        self.cli(root=self.unmarked, version=self.legacy, report=self.legacy_report, html=path)
        data = json.loads(path.read_bytes().split(b'id="data">')[1].split(b"</script>")[0])
        self.assertEqual(data["review"]["lean"]["status"], "NOT_CHECKED")
        self.assertEqual(data["review"]["scope"], "origin_unverified")
        self.assertFalse(data["review"]["accepted"])
        for pair in data["inputs"].values():
            self.assertIsNone(pair["author"])
            self.assertTrue(all(vision.HOST in item["url"] for item in pair["archives"].values()))

    def test_declarations_or_absence_never_authorize(self):
        result = self.cli(root=self.unmarked, version=self.legacy, report=self.legacy_report, process=True)
        self.assertEqual((result["rights"]["status"], result["scope"]), ("DECLARED", "origin_unverified"))
        self.assertFalse(result["rights"]["ownerApprovalVerified"] or result["accepted"])
        self.assertEqual(result["lean"], dict(status="NOT_CHECKED"))
        missing = self.release(lambda meta, q: meta.pop("license"), root=self.unmarked, version=self.legacy)
        report = history_digest(self.unmarked, missing)
        result = self.cli(root=self.unmarked, version=missing, report=report)
        self.assertEqual((result["rights"]["status"], result["rights"]["missing"]),
                         ("ABSENT", ["release.license"]))
        self.assertFalse(result["rights"]["storagePermissionVerified"] or result["accepted"])
        conflict = self.release(lambda meta, q: meta.update(terms="private"),
                                root=self.unmarked, version=self.legacy)
        self.cli(root=self.unmarked, version=conflict, report=self.legacy_report, error="M1_ATTRIBUTION")
        marker = self.unmarked / dataset.DEMO_MARKER
        marker.write_bytes(b"")
        self.addCleanup(marker.unlink)
        self.cli(root=self.unmarked, version=self.legacy, report=self.legacy_report, error="M1_SCOPE")

    def test_malformed_coverage_and_scope_even_with_new_digests(self):
        def pages(meta):
            return meta["series"]["BTC/USDT"]["pages"]

        for change, error in (
            (lambda m, q: m.update(profile="validation"), "M1_DEVELOPMENT"),
            (lambda m, q: m.update(calendar="1d local"), "M1_CALENDAR"),
            (lambda m, q: m.update(demo=False), "M1_SCOPE"),
            (lambda m, q: m.update(license="CC BY-NC-SA 4.0 + Vision Dataset Terms"), "M1_SCOPE"),
            (lambda m, q: pages(m).pop(), "M1_MONTHS"),
            (lambda m, q: pages(m)[0].update(ingested_utc="2026-01-02T12:00:00"), "M1_UTC"),
            (lambda m, q: pages(m)[0].update(ingested_utc="2018-07-01T00:00:00+00:00"), "M1_UTC"),
            (lambda m, q: pages(m)[1].pop("demo"), "EXPLAIN_SOURCE"),
            (lambda m, q: pages(m)[2].update(url="https://private"), "EXPLAIN_ARCHIVE"),
            (lambda m, q: q["BTC/USDT"].update(archives_verified=30), "M1_QUALITY"),
        ):
            with self.subTest(error=error):
                self.cli(version=self.release(change), error=error)

    def test_local_archive_and_checksum_must_correspond_to_source(self):
        filename = "BTCUSDT-1d-2018-08.zip"
        archive = next((self.root / "archives").glob("*/" + filename))
        proof = archive.with_suffix(".zip.CHECKSUM")
        for path, error in ((proof, "EXPLAIN_ARCHIVE_PROOF"), (archive, "EXPLAIN_ARCHIVE_DIGEST")):
            original = path.read_bytes()
            try:
                path.write_bytes(b"private")
                self.cli(error=error)
            finally:
                path.write_bytes(original)
        raw = fake_zip(filename)
        digest = sha(raw)
        dataset.publish(self.root / "archives" / digest, {
            filename: raw, filename + ".CHECKSUM": f"{digest}  {filename}\n".encode(),
        })
        version = self.release(lambda m, q: m["series"]["BTC/USDT"]["pages"][0].update(sha256=digest))
        self.cli(version=version, error="EXPLAIN_ARCHIVE_ROWS")

    def test_rehashed_report_does_not_replace_recalculation(self):
        folder = self.root / "reports" / self.report
        for name in sorted(audit.OUTPUTS):
            with self.subTest(name=name):
                meta = json.loads((folder / "manifest.json").read_bytes())
                files = {key: (folder / key).read_bytes() for key in meta["files"]}
                files[name] += b"extra\n"
                meta["files"][name] = sha(files[name])
                changed = publish(folder.parent, "manifest.json", meta, files)
                output = self.root.parent / "invalid.html"
                self.cli(report=changed, html=output, error="M1_REPLAY")
                self.assertFalse(output.exists())

    def test_claimed_match_with_rehashed_lean_rows_is_reconciled_again(self):
        folder = self.root / "reports" / "lean" / self.replay
        engine = json.loads((folder / "manifest.json").read_bytes())
        files = {key: (folder / key).read_bytes() for key in engine["files"]}
        files["BTC.json"], n = re.subn(rb'("signal"\s*:\s*)[01]', rb'\g<1>2', files["BTC.json"], count=1)
        self.assertEqual(n, 1)
        engine["files"]["BTC.json"] = sha(files["BTC.json"])
        changed = publish(folder.parent, "manifest.json", engine, files)
        checks = self.root / "reports" / "comparison"
        saved = json.loads((checks / self.comparison / "comparison.json").read_bytes())
        comparison = publish(checks, "comparison.json", dict(saved, replay=changed), {})
        self.cli(comparison=comparison, error="M1_COMPARISON")

    def test_wrong_pins_and_redirected_packages_are_rejected(self):
        self.cli(version="../validation", error="INVALID_ID")
        self.cli(report=self.legacy_report, root=self.unmarked, version=self.legacy,
                 comparison="bad", error="INVALID_ID")
        alias = self.root / "reports" / ("0" * 64)
        try:
            alias.symlink_to(self.root / "reports" / self.report, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.addCleanup(alias.unlink)
        self.cli(report=alias.name, error="RELEASE_CONFLICT")

    def test_replay_needs_matching_environment_and_comparison_profile(self):
        folder = self.root / "reports" / self.report
        meta = json.loads((folder / "manifest.json").read_bytes())
        meta["code"]["portfolio"] = "0" * 64
        files = {key: (folder / key).read_bytes() for key in meta["files"]}
        changed = publish(folder.parent, "manifest.json", meta, files)
        self.cli(report=changed, error="M1_ENVIRONMENT")
        checks = self.root / "reports" / "comparison"
        saved = json.loads((checks / self.comparison / "comparison.json").read_bytes())
        wrong_profile = publish(checks, "comparison.json", dict(saved, mode="validation"), {})
        self.cli(comparison=wrong_profile, error="M1_COMPARISON")


if __name__ == "__main__":
    unittest.main()
