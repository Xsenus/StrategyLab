# One independent daily job after the UTC candle closes. No database credentials.
param([ValidateSet('Enable','Disable','Status','Run','Allocator','Team','EnableTeam','DisableTeam','Forward','EnableForward','DisableForward','League','EnableLeague','DisableLeague','Probe','Scheduled')][string]$Action = 'Status')
$ErrorActionPreference = 'Stop'
$windowsHost = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$name = 'StrategyLab-Director'
$marker = Join-Path $PSScriptRoot 'director.local.json'
$teamMarker = Join-Path $PSScriptRoot 'team.local.json'
$forwardMarker = Join-Path $PSScriptRoot 'forward.local.json'
$leagueMarker = Join-Path $PSScriptRoot 'league.local.json'
$assembly = Join-Path $PSScriptRoot 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll'
function Get-DirectorDataRoot {
    $config = Join-Path $PSScriptRoot 'history.local.json'
    $value = if ($Action -eq 'Scheduled') {
        (Get-Content -Raw -Encoding UTF8 -LiteralPath $marker | ConvertFrom-Json).root
    } elseif ($env:STRATEGYLAB_DATA) {
        $env:STRATEGYLAB_DATA
    } elseif (Test-Path -LiteralPath $config) {
        (Get-Content -Raw -Encoding UTF8 -LiteralPath $config | ConvertFrom-Json).root
    } else { Join-Path $PSScriptRoot 'runs/history' }
    if (!$value -or ![IO.Path]::IsPathRooted($value) -or
        ($windowsHost -and $value -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\]+\\[^\\]+)')) { throw 'Expected absolute data path.' }
    return [IO.Path]::GetFullPath($value)
}
function Test-StudyWorkspace([string]$Path, [string]$Binding) {
    if (!(Test-Path -LiteralPath $Binding -PathType Leaf)) { return $false }
    $bound = (Get-Content -Raw -Encoding UTF8 -LiteralPath $Binding | ConvertFrom-Json).root
    return $bound -and ([IO.Path]::GetFullPath($bound).TrimEnd('\','/') -eq $Path.TrimEnd('\','/'))
}
if ($Action -in 'DisableTeam','DisableForward','DisableLeague') {
    $binding = if ($Action -eq 'DisableTeam') { $teamMarker } elseif ($Action -eq 'DisableForward') { $forwardMarker } else { $leagueMarker }
    if (Test-Path -LiteralPath $binding) { Remove-Item -LiteralPath $binding }
    return
}
if ($Action -in 'Run','Allocator','Team','Forward','League','Probe','Scheduled') {
    Set-Location -LiteralPath $PSScriptRoot
    if (!(Test-Path -LiteralPath $assembly -PathType Leaf)) { throw 'Build the Release configuration first.' }
    $root = Get-DirectorDataRoot
    $local = if ($windowsHost) { Join-Path $PSScriptRoot '.venv/Scripts/python.exe' } else { Join-Path $PSScriptRoot '.venv/bin/python' }
    $interpreter = if ($windowsHost) { 'python' } else { 'python3' }
    $python = if (Test-Path -LiteralPath $local) { $local } else { (Get-Command $interpreter -CommandType Application | Select-Object -First 1).Source }
    $dotnet = (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
    if ($Action -eq 'Probe') { Write-Output 'DIRECTOR_OK'; return }
    $old = @($env:STRATEGYLAB_DATA,$env:STRATEGYLAB_DATABASE,$env:STRATEGYLAB_PYTHON)
    try {
        $env:STRATEGYLAB_DATA = $root
        $env:STRATEGYLAB_DATABASE = 'strategylab_dev'
        $env:STRATEGYLAB_PYTHON = $python
        $failed = @()
        if ($Action -in 'Run','Scheduled') {
            & $dotnet $assembly --director
            if ($LASTEXITCODE -ne 0) { $failed += 'director' }
        }
        if ($Action -in 'Allocator','Scheduled') {
            & $dotnet $assembly --allocator
            if ($LASTEXITCODE -ne 0) { $failed += 'allocator' }
        }
        if ($Action -eq 'Team' -or ($Action -eq 'Scheduled' -and (Test-StudyWorkspace $root $teamMarker))) {
            & $dotnet $assembly --team
            if ($LASTEXITCODE -ne 0) { $failed += 'team' }
        }
        if ($Action -eq 'Forward' -or ($Action -eq 'Scheduled' -and (Test-StudyWorkspace $root $forwardMarker))) {
            & $dotnet $assembly --forward
            if ($LASTEXITCODE -ne 0) { $failed += 'forward' }
        }
        if ($Action -eq 'League' -or ($Action -eq 'Scheduled' -and (Test-StudyWorkspace $root $leagueMarker))) {
            & $dotnet $assembly --league
            if ($LASTEXITCODE -ne 0) { $failed += 'league' }
        }
        if ($failed.Count) { throw ("Failed daily studies or stopped queue (" + ($failed -join ', ') + ").") }
    } finally {
        $env:STRATEGYLAB_DATA,$env:STRATEGYLAB_DATABASE,$env:STRATEGYLAB_PYTHON = $old
    }
    return
}
if (!$windowsHost) { throw 'The automatic schedule requires Windows Task Scheduler. Use Run for a manual cycle.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$exe = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$prefix = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' + $PSCommandPath + '" -Action '
$arguments = $prefix + 'Scheduled'
$legacy = $prefix + 'Run'
function Get-DirectorJob {
    $job = Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -EQ $name
    if (!$job) { return }
    if (@($job.Actions).Count -ne 1 -or $job.Actions[0].Execute -ne $exe -or $job.Actions[0].Arguments -cnotin @($arguments,$legacy) -or
        $job.Actions[0].WorkingDirectory -ne $PSScriptRoot -or $job.Principal.RunLevel -ne 'Limited' -or
        $job.Principal.LogonType -ne 'Interactive' -or $job.Principal.UserId -notin @($identity.Name,$identity.User.Value,$env:USERNAME) -or
        @($job.Triggers).Count -ne 1 -or $job.Triggers[0].DaysInterval -ne 1 -or
        $job.Triggers[0].StartBoundary -notmatch 'T07:15:00' -or $job.Settings.MultipleInstances -ne 'IgnoreNew') {
        throw 'Unexpected StrategyLab-Director task. No changes made.'
    }
    return $job
}
$task = Get-DirectorJob
$enableTeam = $Action -eq 'EnableTeam'
$enableForward = $Action -eq 'EnableForward'
$enableLeague = $Action -eq 'EnableLeague'
if ($enableTeam -or $enableForward -or $enableLeague) {
    $teamPython = Join-Path (Get-DirectorDataRoot) 'team/python/Scripts/python.exe'
    if (!(Test-Path -LiteralPath $teamPython -PathType Leaf)) { throw 'Install the separate environment described in docs/team-ml.md first.' }
    & $teamPython -I -B -c "import catboost, lightgbm, numpy, pandas"
    if ($LASTEXITCODE) { throw 'Team Python dependencies unavailable.' }
    $Action = 'Enable'
}
if ($Action -eq 'Enable') {
    if ((Get-TimeZone).Id -ne 'N. Central Asia Standard Time') { throw 'Expected Asia/Novosibirsk.' }
    $reply = & $exe -NoLogo -NoProfile -NonInteractive -File $PSCommandPath -Action Probe
    if ($LASTEXITCODE -ne 0 -or $reply -cne 'DIRECTOR_OK') { throw 'Director launcher unavailable.' }
    $dataRoot = Get-DirectorDataRoot
    $run = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $PSScriptRoot
    $minutes = 35
    if ($enableTeam -or (Test-StudyWorkspace $dataRoot $teamMarker)) { $minutes += 20 }
    if ($enableForward -or (Test-StudyWorkspace $dataRoot $forwardMarker)) { $minutes += 35 }
    if ($enableLeague -or (Test-StudyWorkspace $dataRoot $leagueMarker)) { $minutes += 35 }
    $limit = New-TimeSpan -Minutes $minutes
    if ($task) {
        $current = [Xml.XmlConvert]::ToTimeSpan($task.Settings.ExecutionTimeLimit)
        if ($current -gt [TimeSpan]::Zero -and $current -lt $limit) {
            $settings = $task.Settings
            $settings.ExecutionTimeLimit = [Xml.XmlConvert]::ToString($limit)
            Set-ScheduledTask -TaskName $name -TaskPath '\' -Settings $settings -Action $run | Out-Null
        } elseif ($task.Actions[0].Arguments -ceq $legacy) {
            Set-ScheduledTask -TaskName $name -TaskPath '\' -Action $run | Out-Null
        }
    }
    if (!$task) {
        $trigger = New-ScheduledTaskTrigger -Daily -At '07:15'
        $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit $limit -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 20)
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $run -Trigger $trigger -Settings $settings -Principal $principal -Description 'StrategyLab UTC daily research and simulated strategy rotation' | Out-Null
    } elseif ($task.State -eq 'Disabled') {
        Enable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
    }
} elseif ($Action -eq 'Disable' -and $task) {
    Disable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
}
$task = Get-DirectorJob
if ($task -and $task.State -ne 'Disabled') {
    if ($Action -eq 'Disable') { throw 'Director task still enabled.' }
    if ($Action -eq 'Enable') {
        if ($task.Actions[0].Arguments -cne $arguments) { throw 'Missing scheduled data root binding.' }
        $json = @{time='07:15';zone='Asia/Novosibirsk';root=$dataRoot} | ConvertTo-Json -Compress
        $bindings = @($marker)
        if ($enableTeam) { $bindings += $teamMarker }
        if ($enableForward) { $bindings += $forwardMarker }
        if ($enableLeague) { $bindings += $leagueMarker }
        foreach ($binding in $bindings) {
            $pending = "$binding.$([Guid]::NewGuid().ToString('N'))"
            [IO.File]::WriteAllText($pending,$json)
            if (Test-Path -LiteralPath $binding) {
                [IO.File]::Replace($pending,$binding,[System.Management.Automation.Language.NullString]::Value)
            } else {
                [IO.File]::Move($pending,$binding)
            }
        }
    }
    Get-ScheduledTaskInfo -TaskName $name -TaskPath '\' | Select-Object TaskName,LastRunTime,LastTaskResult,NextRunTime
} else {
    if ($Action -eq 'Enable') { throw 'Director task disabled.' }
    if ($Action -eq 'Disable' -and (Test-Path -LiteralPath $marker)) { Remove-Item -LiteralPath $marker }
    Write-Output 'Director schedule is disabled.'
}
