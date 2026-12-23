# Pure check of an already-read Windows task. Never registers or modifies a task.
function Test-LabNightTask {
    param($Task, [string]$Root, [string]$Interpreter, [string]$Account,
          [string]$AccountSid, [switch]$AllowDisabled)
    if (!$Task -or $Task.TaskName -ne 'StrategyLab-Nightly' -or $Task.TaskPath -ne '\' -or
        $Task.Actions.Count -ne 1 -or $Task.Triggers.Count -ne 1) { return $false }
    $action = $Task.Actions[0]
    $script = Join-Path $Root 'Start-Lab.ps1'
    $expected = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' + $script + '" -Nightly'
    if ($action.Execute -ne $Interpreter -or $action.WorkingDirectory -ne $Root -or
        $action.Arguments -ne $expected) { return $false }
    $owner = $Task.Principal
    if (!$Account -or !$AccountSid -or $owner.UserId -notin @($Account, $AccountSid) -or
        [string]$owner.LogonType -ne 'Interactive' -or [string]$owner.RunLevel -ne 'Limited') {
        return $false
    }
    if ($Task.State -eq 'Disabled') {
        if (!$AllowDisabled) { return $false }
    } elseif ($Task.State -notin 'Ready','Running','Queued' -or !$Task.Settings.Enabled) {
        return $false
    }
    $trigger = $Task.Triggers[0]
    if ($trigger.CimClass.CimClassName -ne 'MSFT_TaskDailyTrigger' -or
        !$trigger.Enabled -or $trigger.DaysInterval -ne 1 -or $trigger.EndBoundary -or
        $trigger.Repetition.Interval -or ($trigger.RandomDelay -and $trigger.RandomDelay -ne 'PT0S')) {
        return $false
    }
    # A floating boundary uses the task host's Novosibirsk clock. The Windows
    # cmdlet can also serialize the same trigger as 19:00Z on the previous date.
    $boundary = [string]$trigger.StartBoundary
    if ($boundary -cnotmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.0{1,7})?(Z|[+-]\d\d:\d\d)?$') {
        return $false
    }
    try {
        if ($boundary -cnotmatch '(Z|[+-]\d\d:\d\d)$') { $boundary += '+07:00' }
        $start = [DateTimeOffset]::Parse($boundary, [Globalization.CultureInfo]::InvariantCulture)
        return $start.ToOffset([TimeSpan]::FromHours(7)).TimeOfDay -eq [TimeSpan]::FromHours(2)
    } catch { return $false }
}
