# Pure check of an already-read Windows task. Never registers or modifies a task.
function Test-LabNightBoundary([string]$Boundary, [DateTimeOffset]$Now) {
    if ($Boundary -cnotmatch '\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.0{1,7})?(Z|[+-]\d\d:\d\d)?\z') {
        return $false
    }
    try {
        # A floating boundary is local to Novosibirsk. Its daily 02:00
        # trigger is 19:00 UTC on the preceding date.
        if ($Boundary -cnotmatch '(Z|[+-]\d\d:\d\d)\z') { $Boundary += '+07:00' }
        $start = [DateTimeOffset]::Parse($Boundary, [Globalization.CultureInfo]::InvariantCulture)
        $time = [TimeSpan]::FromHours(19)
        $next = $Now.UtcDateTime.Date.Add($time)
        if ($next -lt $Now.UtcDateTime) { $next = $next.AddDays(1) }
        return $start.UtcDateTime.TimeOfDay -eq $time -and $start.UtcDateTime -le $next
    } catch { return $false }
}

function Test-LabNightTask {
    param($Task, [string]$Root, [string]$Interpreter, [string]$Account,
          [string]$AccountSid, [switch]$AllowDisabled, [switch]$ForDisable)
    if (!$Task -or $Task.TaskName -ne 'StrategyLab-Nightly' -or $Task.TaskPath -ne '\' -or
        $Task.Actions.Count -ne 1 -or $Task.Triggers.Count -ne 1) { return $false }
    $action = $Task.Actions[0]
    $script = Join-Path $Root 'Start-Lab.ps1'
    $expected = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' + $script + '" -Nightly'
    if ($action.Execute -ne $Interpreter -or $action.WorkingDirectory -ne $Root -or
        $action.Arguments -ne $expected) { return $false }
    $owner = $Task.Principal
    if (!$Account -or !$AccountSid -or $owner.UserId -isnot [string] -or !$owner.UserId -or
        $owner.GroupId -or
        [string]$owner.LogonType -ne 'Interactive' -or [string]$owner.RunLevel -ne 'Limited') {
        return $false
    }
    if ($owner.UserId -notin @($Account, $AccountSid)) {
        # Task Scheduler can return just the local login. A matching name
        # alone cannot distinguish the local account from a domain account.
        if ($owner.UserId -ne ($Account -split '\\')[-1]) { return $false }
        try {
            $login = [Security.Principal.NTAccount]::new($owner.UserId)
            if ($login.Translate([Security.Principal.SecurityIdentifier]).Value -ne $AccountSid) {
                return $false
            }
        } catch { return $false }
    }
    if ($Task.State -eq 'Disabled') {
        if (!$AllowDisabled) { return $false }
    } elseif ($Task.State -notin 'Ready','Running','Queued' -or !$Task.Settings.Enabled) {
        return $false
    }
    # A changed retry or runtime policy must not prevent the owner from
    # stopping the same task. Action, owner and trigger still have to match.
    if (!$ForDisable) {
        $settings = $Task.Settings
        if ($settings.StartWhenAvailable -isnot [bool] -or !$settings.StartWhenAvailable -or
            $settings.RunOnlyIfIdle -isnot [bool] -or $settings.RunOnlyIfIdle -or
            $settings.RunOnlyIfNetworkAvailable -isnot [bool] -or $settings.RunOnlyIfNetworkAvailable -or
            [string]$settings.MultipleInstances -ne 'IgnoreNew' -or $settings.RestartCount -ne 2) {
            return $false
        }
        try {
            if ([Xml.XmlConvert]::ToTimeSpan($settings.ExecutionTimeLimit) -ne [TimeSpan]::FromMinutes(40) -or
                [Xml.XmlConvert]::ToTimeSpan($settings.RestartInterval) -ne [TimeSpan]::FromMinutes(15)) {
                return $false
            }
        } catch { return $false }
    }
    $trigger = $Task.Triggers[0]
    if ($trigger.CimClass.CimClassName -ne 'MSFT_TaskDailyTrigger' -or
        !$trigger.Enabled -or $trigger.DaysInterval -ne 1 -or $trigger.EndBoundary -or
        $trigger.Repetition.Interval -or ($trigger.RandomDelay -and $trigger.RandomDelay -ne 'PT0S')) {
        return $false
    }
    return Test-LabNightBoundary $trigger.StartBoundary ([DateTimeOffset]::UtcNow)
}
