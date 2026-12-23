param([switch] $TestDatabase, [switch] $Nightly)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$db = if ($TestDatabase) { 'strategylab_test' } else { 'strategylab_dev' }
$secretFile = Join-Path $PSScriptRoot "$db.dpapi"
if (-not $env:STRATEGYLAB_DATA) {
    if (Test-Path -LiteralPath 'history.local.json') {
        $env:STRATEGYLAB_DATA = (Get-Content -Raw -Encoding UTF8 'history.local.json' | ConvertFrom-Json).root
    } else { $env:STRATEGYLAB_DATA = Join-Path $PSScriptRoot 'runs/history' }
}
$localPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$env:STRATEGYLAB_PYTHON = if (Test-Path -LiteralPath $localPython) {
    $localPython
} else {
    (Get-Command python -CommandType Application | Select-Object -First 1).Source
}
$env:STRATEGYLAB_DATABASE = $db
try {
    if (Test-Path -LiteralPath $secretFile) {
        $secure = ConvertTo-SecureString (Get-Content -Raw -LiteralPath $secretFile).Trim()
        $env:STRATEGYLAB_PASSWORD = [System.Net.NetworkCredential]::new('', $secure).Password
    }
    $mode = @(if ($Nightly) { '--nightly'; '--launcher'; [string]$PID })
    dotnet apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll @mode
    if ($LASTEXITCODE -ne 0) { throw 'StrategyLab.Web failed to start' }
} finally {
    $env:STRATEGYLAB_PASSWORD = $null
}
