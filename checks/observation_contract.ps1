# Pure checks shared by registration and inspection. No filesystem or scheduler reads.
function ConvertTo-LabObservationPath([string]$Path) {
    # Task Scheduler can expand environment variables and task parameters.
    # Use a literal drive path, never UNC, a provider, or a relative path.
    if (!$Path -or $Path -match '[\x00-\x1f"<>|?*%]|\$\(|[. ]([\\/]|$)') { return }
    if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        if ($Path -cnotmatch '\A[A-Za-z]:[\\/][^:]+\z') { return }
    } elseif ($Path -cnotmatch '\A/[^/][^:]*\z') { return }
    try {
        $full = [IO.Path]::GetFullPath($Path)
        if ($full -eq [IO.Path]::GetPathRoot($full)) { return }
        return $full.TrimEnd([char[]]'\/')
    } catch { return }
}

function New-LabObservationCommand([string]$Project, [string]$Root, [string]$Source, [string]$Anchor) {
    $folder = ConvertTo-LabObservationPath $Root
    if (!$folder -or !(ConvertTo-LabObservationPath $Project) -or
        $Source -cnotmatch '\A(synthetic|local)\z' -or $Anchor -cnotmatch '\A[0-9a-f]{64}\z') { return }
    $worker = [IO.Path]::Combine($Project, 'checks', 'observation_task.py')
    $prefix = '-I -B "' + $worker + '" '
    $pins = ' --root "' + $folder + '" --source ' + $Source + ' --anchor ' + $Anchor
    return @{
        Execute = [IO.Path]::Combine($Project, '.venv', 'Scripts', 'python.exe')
        WorkingDirectory = $Project
        Arguments = $prefix + 'run' + $pins
        Check = $prefix + 'check' + $pins
        Journal = [IO.Path]::Combine($folder, 'calendar.sqlite3')
    }
}

function Test-LabObservationTask {
    param($Task, [string]$Project, [string]$Account, [string]$AccountSid, $Command, [switch]$ForDisable)
    if (!$Task -or $Task.TaskName -cne 'StrategyLab-Observation' -or $Task.TaskPath -ne '\' -or
        $Task.Actions.Count -ne 1 -or $Task.Triggers.Count -ne 1) { return $false }
    $action = $Task.Actions[0]
    if (!$Command) {
        # Status with no external pins verifies only the installed command's shape.
        if ($action.Arguments -cnotmatch '\A-I -B "[^"]+" run --root "([^"]+)" --source (synthetic|local) --anchor ([0-9a-f]{64})\z') {
            return $false
        }
        $Command = New-LabObservationCommand $Project $Matches[1] $Matches[2] $Matches[3]
    }
    # Compare literally. Python options such as -I and -i are not interchangeable.
    if (!$Command -or $action.CimClass.CimClassName -ne 'MSFT_TaskExecAction' -or
        ![object]::Equals($action.Execute, $Command.Execute) -or
        ![object]::Equals($action.WorkingDirectory, $Command.WorkingDirectory) -or
        ![object]::Equals($action.Arguments, $Command.Arguments)) { return $false }
    $owner = $Task.Principal
    if (!$Account -or !$AccountSid -or $owner.UserId -isnot [string] -or
        $owner.UserId -notin @($Account, $AccountSid) -or $owner.GroupId -or
        [string]$owner.LogonType -ne 'Interactive' -or [string]$owner.RunLevel -ne 'Limited') { return $false }

    $settings = $Task.Settings
    if ([string]$Task.State -notin 'Ready','Running','Queued','Disabled' -or
        $settings.Enabled -isnot [bool] -or $settings.Enabled -ne ($Task.State -ne 'Disabled')) { return $false }
    # Retry policy drift must not keep the owner from stopping this exact action.
    if (!$ForDisable) {
        if (![object]::Equals($settings.StartWhenAvailable, $true) -or
            ![object]::Equals($settings.RunOnlyIfIdle, $false) -or
            ![object]::Equals($settings.RunOnlyIfNetworkAvailable, $false) -or
            [string]$settings.MultipleInstances -ne 'IgnoreNew' -or [string]$settings.RestartCount -ne '2') {
            return $false
        }
        try {
            if ([Xml.XmlConvert]::ToTimeSpan($settings.RestartInterval) -ne [TimeSpan]::FromMinutes(15) -or
                [Xml.XmlConvert]::ToTimeSpan($settings.ExecutionTimeLimit) -ne [TimeSpan]::FromMinutes(40)) {
                return $false
            }
        } catch { return $false }
    }

    $trigger = $Task.Triggers[0]
    if ($trigger.CimClass.CimClassName -ne 'MSFT_TaskDailyTrigger' -or
        ![object]::Equals($trigger.Enabled, $true) -or [string]$trigger.DaysInterval -ne '1' -or
        $trigger.EndBoundary -or $trigger.Repetition.Interval -or
        ($trigger.RandomDelay -and $trigger.RandomDelay -ne 'PT0S')) { return $false }
    $start = [string]$trigger.StartBoundary
    if ($start -cnotmatch '\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.0{1,7})?(Z|[+-]\d\d:\d\d)?\z') {
        return $false
    }
    try {
        # Floating local time is Novosibirsk. Windows can also return UTC.
        if ($start -cnotmatch '(Z|[+-]\d\d:\d\d)\z') { $start += '+07:00' }
        $instant = [DateTimeOffset]::Parse($start, [Globalization.CultureInfo]::InvariantCulture)
        $time = [TimeSpan]::FromMinutes(20)
        $now = [DateTime]::UtcNow
        $next = $now.Date.Add($time)
        if ($next -lt $now) { $next = $next.AddDays(1) }
        return $instant.UtcDateTime.TimeOfDay -eq $time -and $instant.UtcDateTime -le $next
    } catch { return $false }
}
