#Requires -Version 5.1
# Optional local DEMO observation. No registration or execution by default.
[CmdletBinding(PositionalBinding=$false)]
param(
    [string]$Action = 'Status',
    [string]$Root,
    [string]$Source,
    [string]$Anchor
)
$ErrorActionPreference = 'Stop'
$name = 'StrategyLab-Observation'

function Get-LabObservationTask {
    # Query failures are not absence. Never replace another installation.
    $tasks = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object TaskName -EQ $name)
    if (!$tasks.Count) { return }
    if ($tasks.Count -ne 1 -or !(Test-LabObservationTask $tasks[0] $PSScriptRoot $identity.Name `
            $identity.User.Value $command -ForDisable:($Action -eq 'Disable'))) {
        throw 'OBS_SCHEDULE_MISMATCH'
    }
    return $tasks[0]
}

function Test-LabObservationJournal {
    if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        foreach ($path in $command.WorkingDirectory,$command.Journal) {
            $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($path))
            if ([string]$drive.DriveType -notin 'Fixed','Removable','Ram') { return $false }
        }
    }
    if (![IO.File]::Exists($command.Journal)) { return $false }
    # The same working directory, interpreter and quoted paths as the task.
    # Consume both streams privately, including errors from the launcher.
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $command.Execute
    $info.Arguments = $command.Check
    $info.WorkingDirectory = $command.WorkingDirectory
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $child = [Diagnostics.Process]::Start($info)
    try {
        $errors = $child.StandardError.ReadToEndAsync()
        $raw = $child.StandardOutput.ReadToEnd()
        $child.WaitForExit()
        $null = $errors.GetAwaiter().GetResult()
        if ($child.ExitCode -ne 0 -or !$raw.Trim().StartsWith('{')) { return $false }
        $reply = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
        $expected = @{status='CHECKED'; mode='DEMO'; source=$Source; anchor=$Anchor; accepted=$false}
        if ($reply -isnot [pscustomobject] -or $reply.PSObject.Properties.Name -contains 'error') { return $false }
        foreach ($key in $expected.Keys) {
            if ($reply.PSObject.Properties.Name -cnotcontains $key -or
                ![object]::Equals($reply.$key, $expected[$key])) { return $false }
        }
        return $true
    } finally {
        $child.Dispose()
    }
}

try {
    . (Join-Path $PSScriptRoot 'checks/observation_contract.ps1')
    $command = $null
    if ($Action -notin 'Status','Check','Enable','Disable') { throw 'OBS_SCHEDULE_INPUT' }
    if ($Action -ne 'Status' -or $PSBoundParameters.ContainsKey('Root') -or
        $PSBoundParameters.ContainsKey('Source') -or $PSBoundParameters.ContainsKey('Anchor')) {
        $command = New-LabObservationCommand $PSScriptRoot $Root $Source $Anchor
        if (!$command) { throw 'OBS_SCHEDULE_INPUT' }
    }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (!$identity.Name -or !$identity.User.Value) { throw 'OBS_SCHEDULE_ACCOUNT' }
    $task = Get-LabObservationTask
    $check = $Action -in 'Check','Enable'
    if (($check -or ($task -and $Action -eq 'Status')) -and
        (Get-TimeZone -ErrorAction Stop).Id -ne 'N. Central Asia Standard Time') {
        throw 'OBS_SCHEDULE_ZONE'
    }
    if ($check) {
        try { $ok = Test-LabObservationJournal } catch { $ok = $false }
        if (!$ok) { throw 'OBS_SCHEDULE_CHECK' }
    }
    if ($Action -eq 'Enable') {
        # The read-only journal replay may take time. Re-read the task before writing.
        $task = Get-LabObservationTask
        if (!$task) {
            $run = New-ScheduledTaskAction -Execute $command.Execute -Argument $command.Arguments `
                -WorkingDirectory $command.WorkingDirectory
            $trigger = New-ScheduledTaskTrigger -Daily -At '07:20'
            $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
            $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
                -ExecutionTimeLimit (New-TimeSpan -Minutes 40) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
            Register-ScheduledTask -TaskPath '\' -TaskName $name -Action $run -Trigger $trigger -Settings $settings `
                -Principal $principal -Description 'StrategyLab local DEMO controls at 00:20 UTC' -ErrorAction Stop | Out-Null
        } elseif ($task.State -eq 'Disabled') {
            Enable-ScheduledTask -InputObject $task -ErrorAction Stop | Out-Null
        }
    } elseif ($Action -eq 'Disable' -and $task -and $task.State -ne 'Disabled') {
        Disable-ScheduledTask -InputObject $task -ErrorAction Stop | Out-Null
    }
    if ($Action -eq 'Enable' -or ($Action -eq 'Disable' -and $task)) {
        $task = Get-LabObservationTask
        if (!$task -or (($task.State -eq 'Disabled') -ne ($Action -eq 'Disable'))) {
            throw 'OBS_SCHEDULE_READBACK'
        }
    }
    $state = if (!$task) { 'ABSENT' } elseif ($task.State -eq 'Disabled') { 'DISABLED' } else { 'ENABLED' }
    $status = if ($Action -eq 'Check') { 'CHECKED' } else { $state }
    [ordered]@{
        status=$status; schedule=$state; mode='DEMO'; accepted=$false
        argumentsMatched=[bool]($command -and $task); journalChecked=$check
    } | ConvertTo-Json -Compress
} catch {
    $code = $_.Exception.Message
    if ($code -cnotmatch '\AOBS_SCHEDULE_(INPUT|ACCOUNT|MISMATCH|ZONE|CHECK|READBACK)\z') {
        $code = 'OBS_SCHEDULE_UNAVAILABLE'
    }
    [Console]::Error.WriteLine($code)
    exit 1
}
exit 0
