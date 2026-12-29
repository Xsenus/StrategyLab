"""Join L01–L48 to their checks. Optionally run both local suites on a clean checkout."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
GATES = {
    "history": "Сверить частные архивы обеих пар с условиями, описью и повтором M1.",
    "database": "Проверить роли, миграции и ключи в тестовой БД существующего PostgreSQL 17.",
    "isolation": "Проверить права процессов, остановку и границы доступа на целевой Windows.",
    "restart": "Подтвердить перезапуск службы по выгрузкам одной очереди на стенде.",
    "limits": "Проверить фактические лимиты и продолжение задания на целевой Windows.",
    "nights": "Сверить журналы трёх последовательных ночей на целевой установке.",
    "selection": "Провести отбор на разрешённой истории. Если есть кандидат, нужна независимая рецензия.",
    "decision": "Зафиксировать решение владельца по результату M2. Период 2024–2025 закрыт.",
    "restore": "Восстановить метаданные в изолированной тестовой БД и проверить ссылки на снимки.",
    "operator": "Второй оператор самостоятельно повторяет восстановление, остановку и контрольный опыт.",
    "pilot": "После выпуска M3 собрать 30 реальных дат и проверить 29 общих сроков, дубли и решения.",
}


class AuditError(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise AuditError(code)


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "ROADMAP_DUPLICATE")
    return dict(pairs)


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def catalog(root=ROOT):
    tasks = [dict(task, week=week["number"], group=week["name"])
             for week in read(root / "plan/backlog.json") for task in week["tasks"]]
    entries = read(root / "plan/verification.json")
    require([row["id"] for row in tasks] == [entry["id"] for entry in entries]
            == [f"L{i:02}" for i in range(1, 49)], "ROADMAP_COVERAGE")
    for task, entry in zip(tasks, entries, strict=True):
        require(set(entry) == {"id", "guide", "code", "tests", "checks", "requires"}
                and entry["checks"].strip() and task["title"].strip() and task["acceptance"].strip()
                and (entry["requires"] is None or entry["requires"] in GATES), "ROADMAP_ENTRY")
        for group in ("tests", "code"):
            files = entry[group]
            require(isinstance(files, list) and files and len(set(files)) == len(files), "ROADMAP_FILES")
        require(re.fullmatch(r"docs/[a-z0-9-]+\.md", entry["guide"])
                and all(re.fullmatch(r"(?:src|tests)/test_\w+\.py", name) for name in entry["tests"])
                and all(not Path(name).name.startswith("test_") for name in entry["code"]), "ROADMAP_PATH")
        for name in [entry["guide"], *entry["tests"], *entry["code"]]:
            path = root / name
            require(not Path(name).is_absolute() and ".." not in Path(name).parts and path.resolve() == path
                    and path.is_relative_to(root) and path.is_file() and path.stat().st_size, "ROADMAP_PATH")
        task.update(entry, pending=GATES.get(entry["requires"]))
    return tasks


def revision(root):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True,
                                       env=dict(os.environ, GIT_NO_LAZY_FETCH="1")).strip()

    require(not git("status", "--porcelain", "--untracked-files=normal"), "ROADMAP_DIRTY")
    return dict(commit=git("rev-parse", "HEAD"), tree=git("rev-parse", "HEAD^{tree}"))


def run_suite(folder):
    # Only fixed discovery directories are executable. The map supplies no
    # command, import name, test selector or program argument.
    with TemporaryDirectory() as temp:
        output = Path(temp) / "suite.json"
        process = subprocess.run([sys.executable, "-B", "-m", "checks.platform_suite",
                                  "--discover", folder, "--summary", str(output)], cwd=ROOT, stdout=sys.stderr)
        require(output.is_file(), "ROADMAP_RUN")
        result = read(output)
        require(process.returncode == (0 if result["successful"] else 1), "ROADMAP_RUN")
        return result


def aggregate(modules):
    return {field: sum(m[field] for m in modules.values()) for field in ("passed", "skipped", "failures")}


def classify(tests, modules):
    if modules is None:
        return dict(status="NOT_RUN")
    found = {name: modules[name] for name in tests if name in modules}
    totals = aggregate(found)
    missing = [name for name in tests if name not in found or not any(found[name].values())]
    if totals["failures"]:
        status = "FAILED"
    elif missing:
        status = "MISSING"
    elif not totals["passed"]:
        status = "SKIPPED"
    elif totals["skipped"]:
        status = "PARTIAL"
    else:
        status = "PASSED"
    return dict(totals, missing=missing, status=status)


def audit(run=False):
    start = revision(ROOT) if run else None
    tasks = catalog()
    modules = None
    result = dict(schema="roadmap-v1", accepted=False, status="NOT_RUN", tasks=tasks)
    if run:
        with ThreadPoolExecutor(2) as pool:
            suites = list(pool.map(run_suite, ("src", "tests")))
        require(revision(ROOT) == start, "ROADMAP_CHANGED")
        modules = {name: stats for suite in suites for name, stats in suite["modules"].items()}
        result.update(start, python=platform.python_version(), system=platform.system(),
                      checkedUtc=datetime.now(timezone.utc).isoformat(), modules=modules,
                      run=sum(s["run"] for s in suites), **aggregate(modules))
    for task in tasks:
        task["result"] = classify(task["tests"], modules)
    counts = Counter(row["result"]["status"] for row in tasks)
    result.update(counts=dict(counts), external=sum(bool(t["requires"]) for t in tasks))
    if run:
        if not all(s["successful"] for s in suites) or counts["FAILED"] or counts["MISSING"]:
            result["status"] = "FAILED"
        else:
            result["status"] = "PARTIAL" if result["skipped"] else "PASSED"
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--run", action="store_true", help="Run src and tests discovery on this checkout")
    cli.add_argument("--html", type=Path, help="New standalone report outside the repository")
    args = cli.parse_args(argv)
    try:
        if args.html is not None:
            sys.path.insert(0, str(ROOT / "src"))
            sys.path.insert(0, str(ROOT / "checks"))
            from html_output import save_html
            from roadmap_view import render
            from vision import DataError
            require(not os.path.lexists(args.html) and args.html.suffix.lower() == ".html"
                    and not args.html.resolve().is_relative_to(ROOT), "ROADMAP_DESTINATION")
        result = audit(args.run)
        if args.html is not None:
            try:
                save_html(args.html, render(result), protected=(ROOT,), code="ROADMAP_HTML")
            except DataError as exc:
                raise AuditError(str(exc)) from exc
    except AuditError as exc:
        print(json.dumps(dict(error=str(exc))), file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, AttributeError, subprocess.SubprocessError):
        print('{"error":"ROADMAP_INPUT"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] == "FAILED" else 0


if __name__ == "__main__":
    sys.exit(main())
