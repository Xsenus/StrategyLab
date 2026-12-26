# Windows inputs for night_readiness.py. Do not query the database or create a task.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'night_contract.ps1')
. (Join-Path $PSScriptRoot 'night_temp.ps1')
function Get-LabRegistration {
    $tasks = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -EQ 'StrategyLab-Nightly')
    if (!$tasks.Count) { return 'ABSENT' }
    if ($tasks.Count -ne 1) { return 'MISMATCH' }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (!(Test-LabNightTask $tasks[0] $root $exe $identity.Name $identity.User.Value -AllowDisabled)) {
        return 'MISMATCH'
    }
    $enabled = $tasks[0].Settings.Enabled
    if ($enabled -isnot [bool] -or $enabled -ne ($tasks[0].State -ne 'Disabled')) { return 'MISMATCH' }
    if ($tasks[0].State -eq 'Disabled') { return 'DISABLED' }
    return 'ENABLED'
}

function Get-LabNightLog {
    $log = 'Microsoft-Windows-TaskScheduler/Operational'
    if (!(Get-WinEvent -ListLog $log -ErrorAction Stop).IsEnabled) { return 'DISABLED' }
    # An empty enabled channel is normal before the first run. A denied read is not.
    try {
        $null = Get-WinEvent -LogName $log -MaxEvents 1 -ErrorAction Stop
    } catch {
        if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound,*') { throw }
    }
    return 'READABLE'
}

function Test-LabNightLauncher {
    # Never invoke Start-Lab with -Nightly, or try a different shell on failure.
    $reply = & (Join-Path $root 'Set-NightSchedule.ps1') -Action CheckLauncher
    return ($reply -is [string] -and $reply -ceq 'STRATEGYLAB_LAUNCHER_OK')
}

function Get-LabNightRuntime {
    $hostPath = (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
    if ([IO.Path]::GetFileName($hostPath) -ine 'dotnet.exe') { return $false }
    $installed = @(& $hostPath --list-runtimes 2>$null)
    return ($LASTEXITCODE -eq 0 -and
            [bool]($installed -cmatch '^Microsoft\.NETCore\.App 10\.0\.\d+ \[') -and
            [bool]($installed -cmatch '^Microsoft\.AspNetCore\.App 10\.0\.\d+ \['))
}

function Get-LabNightPython {
    $python = Join-Path $root '.venv/Scripts/python.exe'
    if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
        $python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
        if ([IO.Path]::GetFileName($python) -ine 'python.exe' -or
            $python -like '*\Microsoft\WindowsApps\*') { return $false }
    }
    # The AppContainer runtime needs 64-bit Windows CPython. Keep Python
    # literals single-quoted for Windows PowerShell's legacy native arguments.
    $test = "import sys,struct,numpy,pandas; print('OK' if sys.platform=='win32' " +
            "and sys.implementation.name=='cpython' and sys.version_info[:2]==(3,11) " +
            "and struct.calcsize('P')==8 else 'UNSUPPORTED')"
    $reply = & $python -I -B -c $test 2>$null
    return ($LASTEXITCODE -eq 0 -and $reply -is [string] -and $reply -ceq 'OK')
}

$facts = @{}
$facts.workerTemp = try { Test-LabNightTemp -Saved } catch { $false }
$facts.registration = try { Get-LabRegistration } catch { 'UNKNOWN' }
$facts.eventLog = try { Get-LabNightLog } catch { 'UNKNOWN' }
$facts.timeZone = try { (Get-TimeZone).Id -eq 'N. Central Asia Standard Time' } catch { $false }
$facts.launcher = try { Test-LabNightLauncher } catch { $false }
# Use the persisted search path, not a development terminal's private additions.
$original = $env:PATH
try {
    $env:PATH = [Environment]::GetEnvironmentVariable('PATH','Machine') + ';' +
                [Environment]::GetEnvironmentVariable('PATH','User')
    $facts.runtime = try { Get-LabNightRuntime } catch { $false }
    $facts.python = try { Get-LabNightPython } catch { $false }
} finally { $env:PATH = $original }
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$facts | ConvertTo-Json -Compress
