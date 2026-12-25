param([switch] $TestDatabase, [switch] $Nightly, [ValidateSet('Stop','Resume','Status')] [string] $Queue,
      [switch] $CheckLauncher)
$ErrorActionPreference = 'Stop'
if ($CheckLauncher) {
    if ($Nightly -or $Queue -or $TestDatabase) { throw 'Use -CheckLauncher alone.' }
    Write-Output 'STRATEGYLAB_LAUNCHER_OK'
    return
}
Set-Location -LiteralPath $PSScriptRoot
$db = if ($TestDatabase) { 'strategylab_test' } else { 'strategylab_dev' }
if ($Queue) {
    if ($Nightly) { throw 'Choose either -Nightly or -Queue.' }
    $previousDatabase = $env:STRATEGYLAB_DATABASE
    try {
        $env:STRATEGYLAB_DATABASE = $db
        dotnet apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll --queue $Queue
        if ($LASTEXITCODE -ne 0) { throw 'Queue command failed.' }
    } finally {
        $env:STRATEGYLAB_DATABASE = $previousDatabase
    }
    return
}
if ($Nightly -and [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
    . (Join-Path $PSScriptRoot 'checks/night_temp.ps1')
    if (!(Test-LabNightTemp)) {
        [Console]::Error.WriteLine('NIGHT_TEMP_UNAVAILABLE')
        exit 1
    }
}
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
    # Keep the scheduler's exit status even when the caller uses strict native errors.
    if ($Nightly) { $PSNativeCommandUseErrorActionPreference = $false }
    dotnet apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll @mode
    if ($Nightly) { exit $LASTEXITCODE }
    if ($LASTEXITCODE -ne 0) { throw 'StrategyLab.Web failed to start' }
} finally {
    $env:STRATEGYLAB_PASSWORD = $null
}
