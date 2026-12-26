# Проверка переносимости сборки LEAN

В [манифест воспроизведения](lean.md) входит SHA-256 файла `StrategyLab.Lean.dll`. В Release компилятор .NET 10 заменяет локальный корень пути в DLL и отладочных символах PDB на единый префикс. Перенос исходников в другую папку сохраняет оба хеша при прочих равных условиях. Debug сохраняет локальные пути для отладчика.

## Сравнить две сборки в PowerShell 7

Подготовьте два чистых клона одного коммита с одинаковым адресом исходного репозитория. Используйте одну ОС и одну версию SDK. В каждом клоне из корня проекта сверьте вывод `git rev-parse HEAD` и `dotnet --version`. Выполните `dotnet restore apps/StrategyLab.Lean --locked-mode` с доверенным источником пакетов. Для дальнейшего сравнения достаточно восстановленных пакетов.

```powershell
function Get-LeanBuildEvidence([string]$Folder) {
    Push-Location -LiteralPath $Folder -ErrorAction Stop
    try {
        $project = 'apps/StrategyLab.Lean'
        dotnet build $project -c Release --no-restore --no-incremental | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Сборка LEAN не завершена' }
        $bin = Join-Path $project 'bin/Release/net10.0'
        $dll = (Get-Item -LiteralPath (Join-Path $bin 'StrategyLab.Lean.dll') -ErrorAction Stop).FullName
        $pdb = (Get-Item -LiteralPath (Join-Path $bin 'StrategyLab.Lean.pdb') -ErrorAction Stop).FullName
        [pscustomobject]@{
            Version = [Diagnostics.FileVersionInfo]::GetVersionInfo($dll).ProductVersion
            DLL = (Get-FileHash -LiteralPath $dll -Algorithm SHA256 -ErrorAction Stop).Hash
            PDB = (Get-FileHash -LiteralPath $pdb -Algorithm SHA256 -ErrorAction Stop).Hash
        }
    } finally {
        Pop-Location
    }
}
$first = Get-LeanBuildEvidence (Read-Host 'Корень первого клона')
$second = Get-LeanBuildEvidence (Read-Host 'Корень второго клона')
$first, $second | Format-List
foreach ($field in 'Version', 'DLL', 'PDB') {
    if ($first.$field -cne $second.$field) { throw "Различается $field" }
}
```

В `Version` после знака `+` ожидается полный идентификатор коммита. При расхождении сверьте также содержимое исходников, параметры сборки и адрес для Source Link. Другая ревизия или другой адрес исходников могут изменить отладочные данные и хеш DLL. Для старых журналов сохраняйте исходную сборку.

У распакованного архива без метаданных Git компилятор также нормализует пути. Такой архив сам по себе не подтверждает версию Git. Сравнивайте его отдельно от клонов с историей.
