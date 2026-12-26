# Учебный комплект для другого оператора

Для проверки L47 запустите один сценарий PowerShell 7 из доверенной копии проекта. Все свечи искусственные. Сценарий не меняет планировщик, не запускает торги и не регистрирует календарное наблюдение.

Перед первым запуском [установите зависимости Python](../README.md#быстрый-старт) и соберите решение с .NET SDK 10 из корня проекта. Для подготовки может потребоваться сеть. Для самого прогона сеть и доступ к PostgreSQL не нужны.

```powershell
dotnet restore StrategyLab.slnx --locked-mode
if ($LASTEXITCODE -ne 0) { throw 'Не удалось получить зависимости' }
dotnet build StrategyLab.slnx -c Release --no-restore
if ($LASTEXITCODE -ne 0) { throw 'Сборка не завершена' }
```

## Создание

Выполните команды в активированном окружении Python 3.11. Для папки с результатами и ZIP нужны новые имена. Выберите существующую локальную папку за пределами истории и исходников проекта. На Windows используйте том с поддержкой жёстких ссылок и короткий путь к папке.

```powershell
$python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
$base = (Get-Item -LiteralPath (Read-Host 'Папка для результатов')).FullName
$name = "demo-" + [guid]::NewGuid()
$out = Join-Path $base $name
$zip = Join-Path $base "$name.zip"
$run = ./checks/demo_acceptance.ps1 -Python $python -Destination $out | ConvertFrom-Json
if ($run.status -ne 'DEMO_ACCEPTANCE_VERIFIED') { throw 'Прогон не завершён' }
$pin = $run.controlsSha256
$json = & $python -I -B checks/demo_kit.py pack --root $out --sha256 $pin --output $zip
if ($LASTEXITCODE -ne 0) { throw 'ZIP не создан' }
$packed = $json | ConvertFrom-Json
$packed | Select-Object status,zipSha256,controlsSha256,manifestSha256,files
```

Сохраните выданные контрольные суммы отдельно от ZIP. При прерывании сначала проверьте, на каком шаге произошёл сбой. Незавершённая папка может содержать часть результатов. Перед записью `acceptance.json` сценарий повторно сверяет три страницы и квитанции каждого шага. При сообщении `Changed DEMO output` сохраните изменённую копию для разбора. Для следующего запуска выберите новую папку.

## Что попадёт в ZIP

* `data-kit` содержит [снимки, журналы и отказ](demo-rehearsal.md). `control-kit` содержит [шесть восстановленных журналов](demo-controls.md) и их опись. Сохранены также служебные файлы из обеих описей.
* `StrategyLab-M1.html` позволяет пройти от метрики к сигналу и архиву. В `StrategyLab-DEMO.html` видны сравнения по полугодиям и решение. Страница `StrategyLab-Controls.html` показывает контрольные точки и сверку с M1.
* `summary.json` содержит результаты без локальных путей, а `CHECKSUMS.txt` закрепляет SHA-256 остальных файлов. Упаковщик пересчитывает страницы из проверенных материалов. Произвольные файлы верхнего уровня и локальные квитанции с путями остаются на исходной машине.

Команда предназначена для комплекта, полученного в доверенном учебном прогоне. Не добавляйте свои файлы в проверяемые каталоги. Не передавайте содержимое рабочей истории, личные решения или чужие данные. Упаковка не удостоверяет происхождение котировок и не даёт права распространять их.

## Проверка на другой машине

Понадобятся та же версия проекта, Python и зависимости. Сборка .NET при проверке копии не запускается. Используйте отдельно полученные `zipSha256` и `controlsSha256`. Перед распаковкой проверьте хеш ZIP. Только после проверки содержимого открывайте HTML.

```powershell
$python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
$zip = (Get-Item -LiteralPath (Read-Host 'Полученный ZIP')).FullName
$expected = Read-Host 'SHA-256 ZIP из описи отправителя'
$pin = Read-Host 'SHA-256 controls.json из описи отправителя'
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $expected) { throw 'ZIP изменён' }
$copy = Join-Path (Split-Path -Parent $zip) ("copy-" + [guid]::NewGuid())
& $python -I -B -m zipfile -e $zip $copy
if ($LASTEXITCODE -ne 0) { throw 'Распаковка не удалась' }
& $python -I -B checks/demo_kit.py verify --root $copy --sha256 $pin
if ($LASTEXITCODE -ne 0) { throw 'Сверка не пройдена' }
```

Ожидаются `DEMO_KIT_VERIFIED`, решение `NO_CANDIDATE`, 36 вариантов и 4 386 проверенных дневных записей по контрольным счетам. При `KIT_CONTENTS` сверьте состав папки. При `DIGEST_MISMATCH` проверьте версию шаблонов и целостность файлов. При `KIT_EXISTS` или `KIT_DESTINATION` выберите свободное имя вне исходной папки. В случае ошибки проверка выдаёт код 2 и не исправляет данные.

Проверка `demo-kit-v1` поддерживает обе версии страницы `StrategyLab-DEMO.html`. В новых комплектах есть кнопка [«Сравнить выбранное правило»](lab-view.md#сравнение-и-решение). В прежних откройте вкладку «Сравнение» и выберите правило вручную. В обоих случаях должны полностью совпадать байты страницы, её сводка и контрольные суммы, заново полученные из проверенных материалов.

Результат подтверждает техническую воспроизводимость на синтетических данных. Число календарных дней равно нулю, `accepted=false`. Порядок [проверки другого набора, остановки очереди и поиска расхождений](operator.md) выполняется на стенде оператора.
