"""Render roadmap evidence as a self-contained, printable checklist."""

from html import escape

STATUS = {"PASSED": "Пройдены", "FAILED": "Ошибка", "MISSING": "Нет результата",
          "PARTIAL": "Часть пропущена", "SKIPPED": "Все пропущены", "NOT_RUN": "Без запуска"}


def render(report):
    commit = report.get("commit")

    def path(name):
        label = escape(name)
        if commit:
            return f'<a href="https://github.com/Xsenus/StrategyLab/blob/{commit}/{label}">{label}</a>'
        return label

    def test(name):
        row = report.get("modules", {}).get(name)
        if not row:
            return path(name)
        return (f'{path(name)} · успешно {row["passed"]}, пропуски {row["skipped"]}, '
                f'ошибки {row["failures"]}')

    def card(row):
        code = row["result"]["status"]
        pending = row["pending"]
        kind = "external" if pending else "local"
        caution = " open" if code in ("FAILED", "MISSING", "SKIPPED") else ""
        next_step = f'<p class="next">{escape(pending)}</p>' if pending else ""
        items = "".join(f"<li>{test(name)}</li>" for name in row["tests"])
        files = " · ".join(map(path, row["code"]))
        return f"""<details id="{row['id']}" class="{kind} {code}"{caution}>
        <summary><b>{row['id']}</b><span>{escape(row['title'])}</span><em>{STATUS[code]}</em></summary>
        <div><small>Неделя {row['week']} · {escape(row['group'])}</small>
        <p><strong>Критерий.</strong> {escape(row['acceptance'])}</p>
        <p><strong>Что проверяем.</strong> {escape(row['checks'])}</p>{next_step}
        <p>{path(row['guide'])} · {files}</p><ul>{items}</ul></div></details>"""

    stats = ("Карта проверок без запуска тестов." if not commit else
             f'Общий результат · {STATUS[report["status"]]}<br>{report["system"]} · Python {report["python"]} · {report["checkedUtc"][:16]} UTC · '
             f'{commit[:12]}<br>Запущено {report["run"]} · успешно {report["passed"]} · '
             f'пропуски {report["skipped"]} · ошибки {report["failures"]}')
    total = len(report["tasks"])
    pending = report["external"]
    rows = "".join(map(card, report["tasks"]))
    counts = " · ".join(f"{STATUS[k]} {n}" for k, n in report["counts"].items())
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>StrategyLab · Проверки L01–L48</title>
<style>
*{{box-sizing:border-box}}body{{background:#f3f6f7;color:#182736;font:16px/1.5 system-ui;margin:0}}
main{{max-width:990px;margin:auto;padding:clamp(12px,3vw,32px)}}header{{background:#16354b;border-radius:16px;
color:white;padding:24px}}h1{{font-size:clamp(22px,4vw,36px);line-height:1.2;margin:10px 0}}
h2{{font-size:18px}}header small{{color:#a8e6da;letter-spacing:.12em}}details{{margin:8px 0;
border:1px solid #d6e1e6;border-radius:10px;background:#fff}}summary{{cursor:pointer;padding:14px;
display:grid;grid-template-columns:auto 1fr auto;gap:12px;align-items:center;font-weight:560}}
summary:hover,summary:focus-visible{{background:#eaf3f5}}summary b,a{{color:#145680}}summary b:before{{content:"+ "}}
details[open] b:before{{content:"− "}}em{{color:#394c5a;font:600 13px system-ui}}
.PASSED em{{color:#096853}}.FAILED em,.MISSING em{{color:#aa1f14}}.PARTIAL em,.SKIPPED em{{color:#975006}}
details div{{padding:0 18px 10px;overflow-wrap:anywhere}}.external summary span:after{{content:" •";color:#a85904}}
.next{{background:#fff3db;border-left:4px solid #c4750c;padding:12px}}li{{margin:6px 0}}
label{{display:block;padding:5px 0 5px 28px;cursor:pointer}}input{{float:left;margin:11px 0;accent-color:#127268}}
#outside:checked~section .local,#issues:checked~section .PASSED{{display:none}}
@media(max-width:600px){{summary{{grid-template-columns:auto 1fr}}em{{grid-column:2}}ul{{padding-left:16px}}}}
@media print{{label,input{{display:none}}details{{break-inside:avoid}}}}
</style><main><header><small>STRATEGYLAB / L01–L48</small><h1>Проверка дорожной карты</h1>{stats}</header>
<h2>Задачи по результатам тестов</h2><p>{counts}</p>
<p>Откройте задачу, чтобы увидеть критерий, код и тесты. Точка отмечает отдельное условие приёмки.
Один тест может относиться к нескольким задачам. Итоги запуска учитывают его один раз.
Учебные проверки не подтверждают выпуск M1, M2 или M3.</p>
<input type="checkbox" id="outside"><label for="outside">Внешние условия ({pending} из {total})</label>
<input type="checkbox" id="issues"><label for="issues">Скрыть полностью пройденные тесты</label>
<section>{rows}</section></main></html>""".encode("utf-8")
