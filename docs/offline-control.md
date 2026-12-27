# L02. Контрольный опыт из чистой копии

Опыт использует два искусственных ряда. Нужна доверенная копия проекта, локальный Python 3.11 и либо установленные пакеты, либо папка с пятью готовыми пакетами для Windows x64 или Linux x86-64 с glibc версии 2.27 или новее. PostgreSQL, .NET, биржевые данные, токены и планировщик не участвуют.

## Повторить без установки пакетов

Из корня проекта в подготовленном окружении выполните

```powershell
python -I -B checks/offline_control.py
if ($LASTEXITCODE -ne 0) { throw 'Проверка прервана' }
```

Команда печатает JSON в стандартный вывод. Ожидается `CONTROL_VERIFIED`, режим `SYNTHETIC_ONLY`, 32 расчёта и 38 400 проверенных наблюдений. Поле `files` содержит SHA-256 трёх таблиц. Без параметров результат сохраняется только на время проверки. Для сохранения в новом каталоге в Windows или Linux выполните

```powershell
$target = Join-Path (Get-Location) ("control-" + [guid]::NewGuid().ToString('N'))
python -I -B checks/offline_control.py --destination $target
if ($LASTEXITCODE -ne 0) { throw 'Нет подтверждённого результата' }
Get-ChildItem -LiteralPath $target
```

Родительский каталог должен существовать. Появятся `prices.csv`, `results.csv`, `trace.csv`, `experiment.json` и `manifest.json`. Если место успел занять другой процесс, существующая папка сохраняется. В Linux нужна поддержка `renameat2` с запретом замены.

## Подготовить пакеты для Windows x64

На машине с доступом к источнику пакетов используйте 64-разрядный CPython 3.11 с pip. Из корня проекта однократно выполните

```powershell
$wheels = Join-Path (Get-Location) 'work\control-wheels'
py -3.11 -I -m pip --isolated --disable-pip-version-check download --only-binary=:all: --require-hashes --dest $wheels -r checks/requirements-control-win311.txt
if ($LASTEXITCODE -ne 0) { throw 'Пакеты не собраны' }
```

В [списке пакетов](../checks/requirements-control-win311.txt) закреплены версии и SHA-256 пяти файлов wheel, включая косвенные зависимости. Перенесите папку `control-wheels` вместе с чистой копией проекта. Если запускатель `py` недоступен, вместо `py -3.11` используйте полный путь к доверенному `python.exe` этой версии.

## Развернуть лабораторию на Windows x64 без сети

Этот шаг нужен для работы на стенде с постоянным окружением. Подготовьте чистую копию проекта, Git, PowerShell 7.5 или новее, CPython 3.11 x64, .NET SDK 10, пять файлов wheel для Windows и локальный источник NuGet со всеми пакетами из файлов блокировки. Дистрибутивы и пакеты в учебный архив не входят. В PowerShell из корня проекта выполните

```powershell
$wheels = (Get-Item -LiteralPath (Read-Host 'Папка wheel для Windows')).FullName
$feed = (Get-Item -LiteralPath (Read-Host 'Локальный источник NuGet')).FullName
if (Test-Path -LiteralPath .venv) { throw 'Используйте чистый каталог проекта' }
py -3.11 -I -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'Не удалось создать окружение' }
$python = (Get-Item -LiteralPath '.\.venv\Scripts\python.exe').FullName
& $python -I -m pip --isolated --disable-pip-version-check install --no-index --only-binary=:all: --require-hashes --find-links $wheels -r checks/requirements-control-win311.txt
if ($LASTEXITCODE -ne 0) { throw 'Проверьте версии и контрольные суммы wheel' }
& $python -I -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Зависимости неполны' }
dotnet restore StrategyLab.slnx --locked-mode --source $feed
if ($LASTEXITCODE -ne 0) { throw 'Проверьте источник NuGet' }
dotnet build StrategyLab.slnx -c Release --no-restore
if ($LASTEXITCODE -ne 0) { throw 'Сборка не завершена' }
& $python -I -B checks/offline_control.py
if ($LASTEXITCODE -ne 0) { throw 'Таблицы не подтверждены' }
.\Start-Lab.ps1 -CheckLauncher
```

Ожидаются `CONTROL_VERIFIED`, 32 сценария и 38 400 наблюдений, затем `STRATEGYLAB_LAUNCHER_OK`. В каждом новом окне PowerShell для примеров с командой `python` из корня проекта выполните

```powershell
$env:PATH = (Get-Item -LiteralPath '.\.venv\Scripts').FullName + ';' + $env:PATH
(Get-Command python -CommandType Application | Select-Object -First 1).Source
```

Проверьте, что выбран именно файл `.venv\Scripts\python.exe` этой копии. Проверьте [права и схему](registry-access.md) отдельно перед первым запуском панели. Для репетиции с искусственной историей подключение к серверу не требуется.

## Подготовить пакеты для Linux x86-64

Для Linux с glibc версии от 2.27 нужен [свой список контрольных сумм](../checks/requirements-control-linux311.txt). Версии совпадают с версиями для Windows. Сборки NumPy и pandas различаются. Используйте 64-разрядный CPython 3.11 с `pip`, `venv` и `ensurepip`. Работайте в Bash из корня доверенной копии. Для подготовки исходных пакетов потребуется доступ к PyPI.

```bash
mkdir -p work/control-wheels
python3.11 -I -m pip --isolated --disable-pip-version-check download --only-binary=:all: --require-hashes --dest work/control-wheels -r checks/requirements-control-linux311.txt
```

При успешной загрузке перенесите папку с пятью файлами wheel вместе с проектом. Для автономного повтора из корня перенесённой копии выполните

```bash
python3.11 -I -B checks/offline_control.py --wheels work/control-wheels
```

Для сохранения таблиц добавьте `--destination` и путь к новому каталогу. Успешная проверка выдаёт `CONTROL_VERIFIED`. В CI полный путь от загрузки до расчёта проверяется в Linux и Windows.

## Запустить на месте без доступа к сети

Укажите путь к локальной папке пакетов. Нужен Python с модулями `venv` и `ensurepip`. Внешнего доступа при этом шаге не требуется.

```powershell
$wheels = Read-Host 'Путь к папке с пятью файлами wheel'
$target = Join-Path (Get-Location) ("control-" + [guid]::NewGuid().ToString('N'))
py -3.11 -I -B checks/offline_control.py --wheels $wheels --destination $target
if ($LASTEXITCODE -ne 0) { throw 'Автономная проверка не пройдена' }
```

Программа создаёт временное окружение без pip и отдельно запускает встроенный `ensurepip`. Этот порядок позволяет отключить запись кеша байткода в переносимый Python, включая [CPython 3.11.0](https://github.com/python/cpython/blob/v3.11.0/Lib/venv/__init__.py#L336-L343). При подготовке исключаются пользовательские модули и текущий каталог. Затем программа отключает индекс и кеш pip, устанавливает только бинарные пакеты с проверкой SHA-256 и выполняет `pip check`. Проверяющая программа читает версии пакетов из этого окружения. Она запускает новый Python только для расчёта. Родительский процесс сверяет результат, публикует его и выводит JSON. После опыта временное окружение удаляется. Настройки установленного Python остаются прежними. Используйте неизменяемые на время проверки каталоги проекта и пакетов. Параметры pip не устанавливают сетевых правил ОС.

## Как проверяется результат

1. Сверяется SHA-256 исходного [манифеста](../sample/manifest.json) из `9d74310`. Проверяются сами три CSV и два файла лицензий.
2. Семь входов проверяются до запуска и копируются в отдельный пустой каталог. Сверка фиксирует единственное изменение относительно исторической описи. В [7e30017](https://github.com/Xsenus/StrategyLab/commit/7e300172cea616a890918a1c8bf77964a0d3c466) добавлена запись об адаптере LEAN в `sources.json`. Допускается только точный хеш дополненного файла. В исходном манифесте остаётся прежняя сумма. Новый манифест показывает фактическую.
3. Эталон создан в Python 3.11.0. Допускаются исправления в пределах 3.11 при точном совпадении трёх CSV. Проверяются NumPy 2.4.4 и pandas 2.2.2. Текущие версии видны в `runtime`, исходная версия Python — в `reference_python`.
4. Отдельный процесс получает проверенные исходники и входы. В папке расчёта нет эталонных таблиц и прежних результатов. Каждая заново полученная таблица сравнивается с соответствующим файлом из `sample` побайтно. Затем проверяются копия задания и полный манифест результата. Публикация возможна только после этих проверок.

## Если проверка остановилась

При корректных аргументах командной строки код возврата 2 сопровождается полем `error` в JSON в стандартном потоке ошибок. При наличии `member` оно указывает на ожидаемый компонент. Код 3 и `CONTROL_UNAVAILABLE` означают ошибку доступа, импорта или чтения. Если файл отсутствует, выдаётся `CONTROL_MISSING`. Если вместо каталога встретился файл, выдаётся `CONTROL_PATH`. Ошибка доступа при проверке атрибутов существующего файла, как и при чтении, даёт код 3. Сохраните сведения об ошибке и повторите с проверенной копией. Не подгоняйте эталоны под результат.

| Код | Что проверить |
|---|---|
| `CONTROL_MISSING`, `CONTROL_PATH`, `CONTROL_DIGEST` | Комплектность, обычные файлы и каталоги без ссылок, точная версия и переводы строк LF |
| `CONTROL_VERSION`, `CONTROL_PLATFORM` | Версия Python, разрядность и пакеты. Сопоставьте `expected` и `actual`, если они выведены |
| `CONTROL_VENV`, `CONTROL_WHEELS`, `CONTROL_PACKAGES` | Доступность venv и ensurepip, пять локальных пакетов и их хеши, совместимость зависимостей |
| `CONTROL_TIMEOUT`, `CONTROL_RUN` | Лимит на каждый шаг установки составляет 300 секунд, на расчёт — 90 секунд. Если расчёт завершился с ошибкой, поле `exit_code` содержит код дочернего процесса. Оба режима возвращают код 2 и не публикуют результат |
| `CONTROL_TABLE`, `CONTROL_CONTENTS`, `CONTROL_MANIFEST` | Какой файл отличается, версии окружения и входов |
| `CONTROL_DESTINATION` | Новый путь в существующем каталоге на диске с поддержкой публикации без замены |
