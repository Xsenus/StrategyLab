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
$events = @()
try {
    if ((Get-WinEvent -ListLog $log).IsEnabled) {
        $filter = @{ LogName=$log; Id=100,102,107,110; StartTime=$start.AddSeconds(-30)
                     EndTime=$start.AddMinutes(41) }
        $events = @(Get-WinEvent -FilterHashtable $filter | ForEach-Object {
            $data = ([xml]$_.ToXml()).Event.EventData.Data
            if (($data | Where-Object Name -EQ TaskName).'#text' -eq "\$name") {
                @{ id=$_.Id; record=$_.RecordId; time=$_.TimeCreated.ToUniversalTime().ToString('o')
                   instance=($data | Where-Object Name -EQ InstanceId).'#text' }
            }
        })
    }
} catch { $events = @() } # Missing/disabled/inaccessible history cannot prove a timer trigger.
@{ state=[string]$task.State; start=$start.ToUniversalTime().ToString('o')
   result=$info.LastTaskResult; events=$events } | ConvertTo-Json -Compress -Depth 3
