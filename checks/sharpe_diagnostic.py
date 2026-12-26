"""Secondary DSR sensitivity on the complete pinned validation grid. No reranking."""
import argparse
from html import escape
import json
import math
from numbers import Real
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validation_audit as audit  # noqa: E402
from html_output import save_html  # noqa: E402
from vision import DataError, sha  # noqa: E402

EULER = 0.5772156649015329
COUNTS = (1, 12, 36)


def threshold(sigma, trials):
    """Approximation to the best daily Sharpe under a zero-mean normal null."""
    if trials == 1:
        return 0.
    if sigma is None:
        return None
    quantile = statistics.NormalDist().inv_cdf
    return sigma * ((1 - EULER) * quantile(1 - 1 / trials)
                    + EULER * quantile(1 - 1 / (trials * math.e)))


def moments(series):
    n = len(series)
    audit.require(n > 3 and all(isinstance(x, Real) and not isinstance(x, bool)
                                and math.isfinite(x) and x >= -1 for x in series), "SHARPE_INPUT")
    if min(series) == max(series):
        return None
    mean = math.fsum(series) / n
    centered = [float(v) - mean for v in series]
    squares = math.fsum(x * x for x in centered)
    sample_sd = math.sqrt(squares / (n - 1))
    population_sd = math.sqrt(squares / n)
    audit.require(population_sd > 0 and math.isfinite(population_sd), "SHARPE_SCALE")
    skew = math.fsum((x / population_sd) ** 3 for x in centered) / n
    kurt = math.fsum((x / population_sd) ** 4 for x in centered) / n
    sr = mean / sample_sd
    return dict(dailySharpe=sr, annualSharpe=sr * math.sqrt(365), skewness=skew,
                kurtosis=kurt, excessKurtosis=kurt - 3)


def compare(stats, n, target):
    if stats is None or target is None:
        return None
    sr = stats["dailySharpe"]
    variance = 1 - stats["skewness"] * sr + (stats["kurtosis"] - 1) * sr ** 2 / 4
    if not math.isfinite(variance) or variance <= 0:
        return None
    z = (sr - target) * math.sqrt((n - 1) / variance)
    audit.require(math.isfinite(z), "SHARPE_SCALE")
    # Evaluate both tails directly. Subtracting from one loses tiny values.
    p = math.erfc(-z / math.sqrt(2)) / 2
    upper = math.erfc(z / math.sqrt(2)) / 2
    x = abs(z)
    if x < 30:
        log_tail = math.log10(min(p, upper))
    else:
        # Laplace's continued fraction for the Mills ratio. Work in logs
        # before even the smaller tail underflows in double precision.
        fraction = 0.
        for j in range(12, 0, -1):
            fraction = j / (x + fraction)
        log_tail = (-x * x / 2 - math.log(2 * math.pi) / 2 - math.log(x + fraction)) / math.log(10)
    return dict(z=z, probability=p, upperTail=upper, smallTail="probability" if z <= 0 else "upperTail",
                log10SmallTail=log_tail)


def sensitivity(daily):
    audit.require(len(daily) == 36 and all(len(v) == audit.DAYS for v in daily.values()), "SHARPE_GRID")
    moments_by_id = {key: moments(daily[key]) for key in sorted(daily)}
    ratios = [s["dailySharpe"] for s in moments_by_id.values() if s is not None]
    # Do not silently change the comparison population if a rule never trades.
    sigma = statistics.stdev(ratios) if len(ratios) == len(daily) else None
    if sigma == 0:
        sigma = None
    targets = {str(n): threshold(sigma, n) for n in COUNTS}
    rows = []
    for key, stats in moments_by_id.items():
        cases = {k: compare(stats, audit.DAYS, v) for k, v in targets.items()}
        if stats is None:
            state = "CONSTANT"
        elif cases["1"] is None:
            state = "UNDEFINED_VARIANCE"
        else:
            state = "OK" if sigma is not None else "BASELINE_ONLY"
        rows.append(dict(id=key, status=state, moments=stats, cases=cases))
    return dict(trialStdDev=sigma, defined=len(ratios), dailyBenchmarks=targets, rows=rows)


def diagnostic(root, digest):
    proof, daily = audit.audit_with_returns(root, digest)
    return dict(schema="sharpe-sensitivity-v1", status="DIAGNOSTIC_ONLY", accepted=False,
                disclosureAuthorized=False, holdoutRead=False, primaryMetricChanged=False,
                basis="net_daily_rule_return", annualDays=365, dailyRiskFree=0, feeBps=10, lagDays=1,
                first=str(audit.STOP), last=str(audit.VALIDATION_END - audit.DAY), days=audit.DAYS,
                assumedIndependentTrials=list(COUNTS), scope=proof["scope"], audit=proof, **sensitivity(daily))


def decimal(value):
    return "—" if value is None else f"{value:.5f}".replace(".", ",").replace("-", "−")


def probability(case):
    if case is None:
        return "—"
    p, upper = case["probability"], case["upperTail"]
    if min(p, upper) < .0001:
        small = min(p, upper)
        if small < 1e-300:
            exponent = math.floor(case["log10SmallTail"])
            mantissa = 10 ** (case["log10SmallTail"] - exponent)
            if round(mantissa, 2) == 10:
                mantissa, exponent = 1, exponent + 1
            number = f"{mantissa:.2f}e{exponent}"
        else:
            number = f"{small:.2e}"
        return ("1 − " if p > .5 else "") + number.replace(".", ",")
    return decimal(p)


def render(result):
    proof = result["audit"]
    demo = result["scope"] == "demo"
    heading = "DEMO · Искусственные данные" if demo else "Проверка · 2021–2023"
    benchmarks = "".join(
        f"<li><b>{count}</b> испыт. · {decimal(target)}</li>"
        for count, target in result["dailyBenchmarks"].items())
    headings = ["Правило", "Шарп за день", "Шарп за год", "Асимметрия", "Эксцесс", "PSR · 1", "DSR · 12", "DSR · 36"]
    header = "".join(f'<th scope="col">{name}</th>' for name in headings)
    rows = []
    for row in result["rows"]:
        stats = row["moments"] or {}
        numbers = [decimal(stats.get(k)) for k in ("dailySharpe", "annualSharpe", "skewness", "excessKurtosis")]
        numbers += [probability(row["cases"][str(n)]) for n in COUNTS]
        cells = "".join(f"<td>{v}</td>" for v in numbers)
        rows.append(f'<tr><th scope="row">{escape(row["id"])}</th>{cells}</tr>')
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Шарп и число испытаний · StrategyLab</title>
<style>
body {{ background:#f4f6fb; color:#192a46; font:15px/1.55 "Segoe UI",Arial,sans-serif;
       margin:28px auto; width:min(96%,1220px); font-variant-numeric:tabular-nums }}
header {{ color:#244bc7; font-weight:700 }} h1 {{font-size:clamp(25px,4vw,38px); line-height:1.14; letter-spacing:-.03em }}
p,li {{ max-width:920px }} ul {{ display:flex; flex-wrap:wrap; gap:8px; padding:0; list-style:none }}
li {{ background:#e3eaff; color:#183576; padding:6px 14px; border-radius:6px }}
section {{ border:1px solid #d8e1ec; border-radius:10px; background:white; overflow:auto; max-height:68vh }}
table {{ width:100%; border-spacing:0; white-space:nowrap; text-align:right; font-size:13px }}
th,td {{ padding:10px; border-bottom:1px solid #d8e1ec }}
thead th {{ position:sticky; top:0; background:#203656; color:white; z-index:1 }}
th:first-child {{ text-align:left; position:sticky; left:0 }} thead th:first-child {{ z-index:2 }}
tbody th {{ background:white }} tbody tr:hover>* {{background:#e9efff}} td:nth-child(6) {{border-left:2px solid #d8e1ec}}
footer {{color:#516682; overflow-wrap:anywhere; font-size:13px}}
@media print {{ section {{ max-height:none; overflow:visible }} th,td {{ padding:3px;font-size:9px }} }}
</style></head><body>
<header>StrategyLab · {heading}</header>
<h1>Как число испытаний влияет на оценку по Шарпу</h1>
<p>Первичный результат — <b>{escape(proof["decision"])}</b>. Диагностика не меняет решение и не даёт допуска к закрытому периоду.
За {result["days"]} дней рассмотрены все 36 правил исходной сетки, включая соседние параметры.
Коэффициент определён для {result["defined"]} правил.</p>
<p>В расчёте использованы доходности каждого правила после комиссии 10 б.п. на сторону. Безрисковая ставка равна нулю.
В столбце PSR ориентир равен нулю. В DSR он растёт с предполагаемым числом независимых испытаний.
Дневные ориентиры для трёх сценариев</p>
<ul>{benchmarks}</ul>
<section tabindex="0" aria-label="Показатели всех правил"><table>
<thead><tr>{header}</tr></thead><tbody>{''.join(rows)}</tbody></table></section>
<p>Значения PSR и DSR лежат от 0 до 1. Это оценки по нормальному приближению с поправками на форму распределения.
Соседние правила могут давать одинаковые сигналы, а доходности соседних дней могут быть зависимы.
Числа 12 и 36 — сценарии чувствительности. Вероятность будущей прибыли по ним определить нельзя.</p>
<p>При постоянной доходности коэффициент отсутствует. Если не хватает хотя бы одного коэффициента или все равны,
поперечный разброс для поправки не используется и в столбцах DSR стоит прочерк. Годовой Шарп дан для справки с множителем √365.</p>
<footer>Серия <code>{escape(proof["digest"])}</code><br>Снимок <code>{escape(proof["dataset"])}</code>
<br>Протокол <code>{escape(proof["protocol"])}</code></footer></body></html>""".encode("utf-8")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--html", type=Path)
    args = cli.parse_args(argv)
    try:
        result = diagnostic(args.root, args.sha256)
        if args.html:
            page = render(result)
            result["htmlSha256"] = sha(page)
        raw = json.dumps(result, sort_keys=True, allow_nan=False)
        if args.html:
            save_html(args.html, page, protected=(args.root,), code="SHARPE_HTML")
        print(raw)
        return 0
    except DataError as error:
        print(str(error).split()[0], file=sys.stderr)
    except (OSError, ValueError, LookupError, ArithmeticError, AttributeError, TypeError, RuntimeError):
        print("SHARPE_INPUT", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
