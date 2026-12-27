# Run once from the local Windows account that owns the project's DPAPI file.
param([ValidateSet('Enable','Disable','Status','CheckLauncher')][string] $Action = 'Status')
$ErrorActionPreference = 'Stop'
$name = 'StrategyLab-Nightly'
$script = Join-Path $PSScriptRoot 'Start-Lab.ps1'
$path = Join-Path $PSScriptRoot 'nightly.local.json'
$exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if ($Action -in 'Enable','CheckLauncher') {
    # Test the interpreter used by the task, even when called from PowerShell 7.
    # The probe returns before loading credentials, launching dotnet or touching the registry.
    if (-not (Get-Command -Name $script -CommandType ExternalScript).Parameters.ContainsKey('CheckLauncher')) {
        throw 'Launcher probe missing. Check the installed version.'
    }
    $probe = & {
        $PSNativeCommandUseErrorActionPreference = $false
        $reply = & $exe -NoLogo -NoProfile -NonInteractive -File $script -CheckLauncher 2>&1
        # A redirected stderr record must never count as a stdout acknowledgement.
        $LASTEXITCODE -eq 0 -and $reply -is [string] -and $reply -ceq 'STRATEGYLAB_LAUNCHER_OK'
    }
    if (-not $probe) {
        throw 'LAUNCHER_UNAVAILABLE. Check Windows PowerShell script permissions for this task account. No changes made.'
    }
    if ($Action -eq 'CheckLauncher') {
        Write-Output 'STRATEGYLAB_LAUNCHER_OK'
        return
    }
}
. (Join-Path $PSScriptRoot 'checks/night_contract.ps1')
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
function Get-LabNightTask {
    # A scheduler query error is not evidence that the task is absent.
    $current = Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -EQ $name
    if (!$current) { return }
    if (!(Test-LabNightTask $current $PSScriptRoot $exe $identity.Name $identity.User.Value -AllowDisabled -ForDisable:($Action -eq 'Disable'))) {
        throw 'TASK_MISMATCH. Check the command, account, daily trigger and task settings in Task Scheduler.'
    }
    if ($Action -ne 'Disable' -and (Get-TimeZone).Id -ne 'N. Central Asia Standard Time') {
        throw 'Expected Asia/Novosibirsk.'
    }
    return $current
}
$task = Get-LabNightTask
if ($Action -eq 'Enable') {
    if ((Get-TimeZone).Id -ne 'N. Central Asia Standard Time') {throw 'Expected Asia/Novosibirsk.'}
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'strategylab_dev.dpapi'))) {throw 'Missing DPAPI credentials.'}
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll'))) {throw 'Build Release first.'}
    if (-not $task) {
        $argsList = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' + $script + '" -Nightly'
        $run = New-ScheduledTaskAction -Execute $exe -Argument $argsList -WorkingDirectory $PSScriptRoot
        $trigger = New-ScheduledTaskTrigger -Daily -At '02:00'
        $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 40) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $run -Trigger $trigger -Settings $settings -Principal $principal -Description 'StrategyLab local development research and daily report' | Out-Null
    } elseif ($task.State -eq 'Disabled') {
        Enable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
    }
}
if ($Action -eq 'Disable' -and $task) {
    Disable-ScheduledTask -TaskName $name -TaskPath '\' | Out-Null
}
$task = Get-LabNightTask
if ($task -and $task.State -ne 'Disabled') {
    if ($Action -eq 'Disable') {throw 'Schedule still enabled.'}
    $info = Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'
    if ($Action -eq 'Enable') {
        [IO.File]::WriteAllText($path,'{"time":"02:00","zone":"Asia/Novosibirsk"}')
    }
    $info | Select-Object TaskName, LastRunTime, LastTaskResult, NextRunTime
} else {
    if ($Action -eq 'Enable') {throw 'Schedule not enabled.'}
    if ($Action -eq 'Disable' -and (Test-Path -LiteralPath $path)) {Remove-Item -LiteralPath $path}
    Write-Output 'StrategyLab schedule is disabled.'
}
