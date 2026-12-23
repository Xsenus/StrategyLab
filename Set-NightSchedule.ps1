# Run once from the local Windows account that owns the project's DPAPI file.
param([ValidateSet('Enable','Disable','Status','CheckLauncher')][string] $Action = 'Status')
$ErrorActionPreference = 'Stop'
$name = 'StrategyLab-Nightly'
$script = Join-Path $PSScriptRoot 'Start-Lab.ps1'
$path = Join-Path $PSScriptRoot 'nightly.local.json'
if ($Action -in 'Enable','CheckLauncher') {
    # Test the interpreter used by the task, even when called from PowerShell 7.
    # The probe returns before loading credentials, launching dotnet or touching the registry.
    $exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (-not (Get-Command -Name $script -CommandType ExternalScript).Parameters.ContainsKey('CheckLauncher')) {
        throw 'Launcher probe missing. Check the installed version.'
    }
    $probe = & {
        $PSNativeCommandUseErrorActionPreference = $false
        $reply = & $exe -NoLogo -NoProfile -NonInteractive -File $script -CheckLauncher 2>&1
        $LASTEXITCODE -eq 0 -and [string]$reply -ceq 'STRATEGYLAB_LAUNCHER_OK'
    }
    if (-not $probe) {
        throw 'LAUNCHER_UNAVAILABLE. Check Windows PowerShell script permissions for this task account. No changes made.'
    }
    if ($Action -eq 'CheckLauncher') {
        Write-Output 'STRATEGYLAB_LAUNCHER_OK'
        return
    }
}
$task = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if ($task -and ($task.Actions.Count -ne 1 -or -not $task.Actions[0].Arguments.Contains('"' + $script + '" -Nightly'))) {
    throw 'The task name belongs to another command. No changes made.'
}
if ($Action -eq 'Enable') {
    if ((Get-TimeZone).Id -ne 'N. Central Asia Standard Time') {throw 'Expected Asia/Novosibirsk.'}
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'strategylab_dev.dpapi'))) {throw 'Missing DPAPI credentials.'}
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll'))) {throw 'Build Release first.'}
    if (-not $task) {
        $argsList = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' + $script + '" -Nightly'
        $run = New-ScheduledTaskAction -Execute $exe -Argument $argsList -WorkingDirectory $PSScriptRoot
        $trigger = New-ScheduledTaskTrigger -Daily -At '02:00'
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 40) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $run -Trigger $trigger -Settings $settings -Principal $principal -Description 'StrategyLab local development research and daily report' | Out-Null
    } elseif ($task.Actions[0].Execute -ne $exe) {
        throw 'Unexpected task interpreter. No changes made.'
    } elseif ($task.State -eq 'Disabled') {
        Enable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
    }
}
if ($Action -eq 'Disable' -and $task) {
    Disable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
}
$task = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if ($task -and $task.State -ne 'Disabled') {
    $info = Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'
    if ($Action -ne 'Status') {
        [IO.File]::WriteAllText($path,'{"time":"02:00","zone":"Asia/Novosibirsk"}')
    }
    $info | Select-Object TaskName, LastRunTime, LastTaskResult, NextRunTime
} else {
    if ($Action -eq 'Enable') {throw 'Schedule not enabled.'}
    if ($Action -eq 'Disable' -and (Test-Path -LiteralPath $path)) {Remove-Item -LiteralPath $path}
    Write-Output 'StrategyLab schedule is disabled.'
}
