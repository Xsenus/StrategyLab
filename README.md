# StrategyLab

[![Проверки](https://github.com/Xsenus/StrategyLab/actions/workflows/check.yml/badge.svg)](https://github.com/Xsenus/StrategyLab/actions/workflows/check.yml)

Локальная лаборатория для воспроизводимого поиска и проверки торговых гипотез. Из каждого результата можно вернуться к ценам, сигналам и параметрам эксперимента. Используются искусственные цены. Доступ к брокеру и отправка заявок отсутствуют.

[План разработки](plan/StrategyLab.md) · [Задачи L01–L48](plan/backlog.json) · [Участие в разработке](CONTRIBUTING.md) · [Контрольная выборка](sample/results.csv)

## Состояние разработки

| Этап | Реализовано |
|---|---|
| L01–L04 | [Контрольный эксперимент](docs/experiment-v1.md), проверка входов и воспроизводимость Python |
| L05 | Требуется согласованный источник истории и условия использования данных |
| L06–L08 | [Локальный импорт CSV](docs/daily-v1.md), проверка дневных свечей и версионирование. Автоматическая загрузка и интеграция с расчётом впереди. |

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

## Что проверяем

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
