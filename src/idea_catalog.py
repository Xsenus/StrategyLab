"""Versioned idea provenance for exploratory research. No executable expressions."""

from datetime import date
from pathlib import Path

from dataset import require_id
from indicators import COMBOS, SINGLE
from vision import DAY, SCORE, START, STOP, SYMBOLS, DataError, encode, sha

DEFINITIONS = {
    "sma": (
        "Закрытие выше простого среднего за окно, включая текущий день.",
        "Если спрос нарастает постепенно, цена может оставаться выше недавней средней.",
        "В боковом диапазоне частые пересечения увеличивают расходы.",
    ),
    "momentum": (
        "Закрытие выше закрытия n дней назад.",
        "Растянутый во времени спрос может поддерживать начавшееся движение.",
        "Разовый скачок в начале окна может исказить сравнение.",
    ),
    "rsi": (
        "Сглаженный RSI выше 55 с учётом допуска на границе.",
        "Устойчивый перевес приростов над потерями может указывать на спрос.",
        "На развороте сглаженная оценка запаздывает.",
    ),
    "macd": (
        "Разность быстрой и медленной средних выше сигнальной EMA за 9 дней.",
        "Ускорение движения может отражать приток новых покупателей.",
        "После короткого импульса сигнал может сохраниться дольше спроса.",
    ),
    "bollinger": (
        "Вход выше средней плюс два стандартных отклонения за предыдущие n дней. "
        "Выход на средней или ниже.",
        "Выход из недавнего диапазона может привлечь участников, следующих за трендом.",
        "После сжатия диапазона даже небольшой скачок может дать ложный вход.",
    ),
    "atr": (
        "Вход при росте больше предыдущего ATR. Выход при падении больше него.",
        "Движение сверх обычного дневного диапазона может отражать новый спрос.",
        "Единичный всплеск волатильности может быстро смениться откатом.",
    ),
    "breakout": (
        "Вход выше максимума предыдущих n дней. Выход на середине диапазона или ниже.",
        "После преодоления прежнего максимума остаточный спрос может поддержать рост.",
        "Выход за границу на малом объёме может оказаться кратковременным.",
    ),
}


def catalog(dataset, diagnostic_start):
    if set(DEFINITIONS) != set(SINGLE) or diagnostic_start != date(2020, 1, 1):
        raise DataError("INVALID_RESEARCH_CATALOG")
    code = {
        module: sha(Path(__file__).with_name(module + ".py").read_bytes())
        for module in ("indicators", "lab", "lean_sma")
    }
    sources = {}
    for name, (rule, mechanism, limitation) in DEFINITIONS.items():
        modules = ["indicators"]
        if name in ("sma", "momentum"):
            modules.append("lab")
        if name == "sma":
            modules.append("lean_sma")
        sources[name] = dict(
            modules=modules, rule=rule, mechanism=mechanism, limitation=limitation,
        )
    return dict(
        schema="idea-catalog-v1", dataset=require_id(dataset), implementation=code, sources=sources,
        scope=dict(
            mode="development", warmup=str(START), trainingFrom=str(SCORE),
            trainingThrough=str(diagnostic_start - DAY), diagnosticFrom=str(diagnostic_start),
            diagnosticThrough=str(STOP - DAY), interval="1d", timezone="UTC",
            execution="next_close", portfolio="spot_long_or_cash", paidCalls=0,
            limitation="Повторно используемый 2020 год пригоден только для диагностики. "
            "По нему нельзя подтвердить результат на новом периоде.",
        ),
    )


def passport(idea, day, catalog_id):
    family = idea["family"]
    n = idea["period"]
    if (
        family not in COMBOS or idea["symbol"] not in SYMBOLS
        or type(n) is not int or not 5 <= n <= 120
        or not isinstance(day, str) or day != date.fromisoformat(day).isoformat()
    ):
        raise DataError("INVALID_RESEARCH_IDEA")
    components = sorted(family.split("-and-"))
    key = dict(
        symbol=idea["symbol"], period=n, components=components, operator="AND",
        interval="1d", execution="next_close", portfolio="spot_long_or_cash",
    )
    return dict(
        **key, schema="idea-v1", proposedOn=day, semanticKey=sha(encode(key)),
        catalogSha256=require_id(catalog_id),
        mechanism="Два подтверждения спроса могут сократить число ложных входов. "
        "Совпадение может также задержать вход и пропустить движение.",
        falsifier=dict(
            benchmark="hold_same_symbol", metric="mean_daily_net_minus_hold_bps",
            baseBps=10, stressBps=20, extraLagDays=1, minCycles=10,
            criterion="При достаточном числе циклов гипотеза отклоняется, если хотя бы "
            "в одном из трёх сценариев средняя дневная разница с удержанием не выше нуля.",
            limitation="Положительная разница не отменяет проверок просадки, режимов "
            "и устойчивости. При нехватке циклов вывод откладывается.",
        ),
    )
