# Read only the last execution of this checkout's task. No settings or history changes.
$ErrorActionPreference = 'Stop'
$name = 'StrategyLab-Nightly'
$root = Split-Path -Parent $PSScriptRoot
$log = 'Microsoft-Windows-TaskScheduler/Operational'
$task = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -EQ $name
if (!$task) { '{"error":"TASK_MISSING"}'; exit }
if ((Get-TimeZone).Id -ne 'N. Central Asia Standard Time') {
    '{"error":"TIME_ZONE"}'; exit
}
. (Join-Path $PSScriptRoot 'night_contract.ps1')
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (!(Test-LabNightTask $task $root $exe $identity.Name $identity.User.Value)) {
    '{"error":"TASK_MISMATCH"}'; exit
}
$info = Get-ScheduledTaskInfo -TaskPath '\' -TaskName $name
$start = $info.LastRunTime
# LastRunTime records only the most recent invocation. Include earlier
# launches of this task on the same Novosibirsk date, even before 02:00.
$historyFrom = $start.ToUniversalTime().AddHours(7).Date.AddHours(-7)
$boundary = [string]$task.Triggers[0].StartBoundary
if ($boundary -cnotmatch '(Z|[+-]\d\d:\d\d)\z') { $boundary += '+07:00' }
. (Join-Path $PSScriptRoot 'night_events.ps1')
$history = @{events=@(); processes=@()}
try {
    if ((Get-WinEvent -ListLog $log).IsEnabled) {
        $filter = @{ LogName=$log; Id=100,102,107,110,129; StartTime=$historyFrom
                     EndTime=$start.AddMinutes(41) }
        $history = ConvertTo-LabNightHistory @(Get-WinEvent -FilterHashtable $filter) $name $exe
    }
} catch { $history = @{events=@(); processes=@()} } # No proof from an incomplete history.
@{ state=[string]$task.State; start=$start.ToUniversalTime().ToString('o')
   startBoundary=$boundary; historyFrom=$historyFrom.ToString('o')
   result=$info.LastTaskResult; events=$history.events; processes=$history.processes } | ConvertTo-Json -Compress -Depth 3
