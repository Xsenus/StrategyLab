# StrategyLab

[![Проверки](https://github.com/Xsenus/StrategyLab/actions/workflows/check.yml/badge.svg)](https://github.com/Xsenus/StrategyLab/actions/workflows/check.yml)

Локальная лаборатория для воспроизводимого поиска и проверки торговых гипотез. Контрольный режим использует искусственные цены. Исторический режим загружает спотовые свечи BTC/USDT и ETH/USDT с Binance Vision и ведёт журнал условных сделок. Доступ к брокеру и отправка заявок отсутствуют.

[План разработки](plan/StrategyLab.md) · [Задачи L01–L48](plan/backlog.json) · [Участие в разработке](CONTRIBUTING.md) · [Контрольная выборка](sample/results.csv)

## Состояние разработки

| Этап | Реализовано |
|---|---|
| L01–L04 | [Контрольный эксперимент](docs/experiment-v1.md), проверка входов и воспроизводимость Python |
| L05 | [Источник и условия](docs/history.md) для личного исследования за 2019–2020 годы с прогревом |
| L06–L08 | Автозагрузка, проверка SHA-256, [импорт CSV](docs/daily-v1.md), карантин и версии снимков |
| L11–L16, частично | Сигналы и эталоны, денежный учёт, 32 сценария, сверка и локальные отчёты |

## Быстрый старт

Проверенная версия Python 3.11. Из корня репозитория в PowerShell выполните

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -m unittest discover -s src -v
.\.venv\Scripts\python.exe -B src/lab.py
```

В Linux и macOS используйте `python3.11 -m venv .venv` и `.venv/bin/python` вместо Windows-пути к интерпретатору. После установки зависимостей контрольный расчёт работает без сети и БД.

[Регламент, поля JSON и коды ошибок](docs/experiment-v1.md)

## Проверка на исторических котировках

Понадобится .NET SDK 10 и установленное выше окружение Python. Перед загрузкой ознакомьтесь с [условиями Binance Vision](https://data.binance.vision/terms-of-use.html). Из корня проекта выполните

```powershell
dotnet build StrategyLab.slnx -c Release
.\.venv\Scripts\python.exe -B src/history.py run
```

Команда загружает недостающие месяцы, проверяет оба инструмента и рассчитывает все сценарии. Поля `dataset` и `report` в ответе содержат идентификатор версии и путь к отчёту. Для повтора без сети используйте `src/history.py replay`. [Подробная инструкция и методика](docs/history.md).

Исследование ограничено 2019–2020 годами и 130 днями прогрева. Результаты не проверены на независимой выборке. Данные и отчёты хранятся локально, в Git они не входят.

## Что проверяем на искусственных ценах

Два случайных ряда, по три окна для скользящей средней и импульса, денежный остаток и удержание, два уровня издержек. Всего 32 сценария и 38 400 наблюдений. Сигнал на закрытии дня t меняет позицию на следующем закрытии. По каждому дню сверяем векторный расчёт с пошаговой реализацией.

Запуск записывает локальные результаты в `runs/latest/`. Папка `sample/` содержит фиксированные контрольные таблицы. Совпадение с ними проверяет вычисления. Доходность искусственного ряда не характеризует реальный рынок.

[Подробности и формат таблиц](docs/prototype.md) · [Интерактивный план для открытия в браузере после скачивания](plan/StrategyLab.html)

## Дневные свечи · .NET 10

Откройте [StrategyLab.slnx](StrategyLab.slnx) в среде разработки или выполните из корня проекта

```shell
dotnet build StrategyLab.slnx -c Release
dotnet run --project apps/StrategyLab.Data -c Release --no-build -- import tests/fixtures/daily.csv 2024-03-02 runs/snapshots
python -B -m unittest discover -s tests -v
```

Пограничная дата исключена. Локальный снимок содержит три демонстрационные свечи, включая 29 февраля и один день с нулевым объёмом. Подробнее в [спецификации daily-v1](docs/daily-v1.md).

## Происхождение кода

Вычислительная функция из [awesome-chatgpt-trading](https://github.com/51bodila/awesome-chatgpt-trading) и адаптация индикатора с тестами из [QuantConnect LEAN](https://github.com/QuantConnect/Lean) описаны в [sources.json](sources.json). Авторские уведомления и тексты лицензий сохранены в [licenses](licenses/).
