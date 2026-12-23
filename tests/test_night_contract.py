"""Only in-memory task objects. The scheduler and its event log are never touched."""

from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is unavailable")
class NightContract(unittest.TestCase):
    def test_registration_matches_account_action_and_daily_time(self):
        check = r"""
$ErrorActionPreference = 'Stop'
. ./checks/night_contract.ps1
$exe = Join-Path $PWD 'powershell.exe'
$action = @{Execute=$exe;WorkingDirectory=$PWD.Path;Arguments=(
    '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' +
    (Join-Path $PWD 'Start-Lab.ps1') + '" -Nightly')}
$owner = @{UserId='LAB\operator';LogonType='Interactive';RunLevel='Limited'}
$trigger = @{CimClass=@{CimClassName='MSFT_TaskDailyTrigger'};Enabled=$true;DaysInterval=1}
$task = @{TaskName='StrategyLab-Nightly';TaskPath='\';State='Ready';Actions=@($action)
    Principal=$owner;Triggers=@($trigger);Settings=@{Enabled=$true}}
function Check-Expected([bool]$Expected) {
    $ok = Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123'
    if ($ok -ne $Expected) {throw 'Unexpected registration verdict'}
}
foreach($start in '2026-12-22T19:00:00Z','2026-12-23T02:00:00+07:00','2026-12-23T02:00:00') {
    $trigger.StartBoundary=$start
    Check-Expected $true
}
$owner.UserId='S-1-5-21-123'
Check-Expected $true
$owner.UserId='LAB\operator'
foreach($case in @(
    @($owner,'UserId','LAB\other'), @($owner,'LogonType','Password'), @($owner,'RunLevel','Highest'),
    @($trigger,'Enabled',$false), @($trigger,'DaysInterval',2), @($trigger,'StartBoundary','bad'),
    @($trigger,'StartBoundary','2026-12-23T02:00:00Z'), @($trigger,'StartBoundary','2026-12-23T02:00:01'),
    @($trigger,'RandomDelay','PT1M'), @($trigger,'EndBoundary','2026-12-31T02:00:00'),
    @($trigger,'Repetition',@{Interval='PT15M'}), @($trigger.CimClass,'CimClassName','Weekly'),
    @($action,'Execute','other.exe'), @($action,'Arguments',$action.Arguments+' -Other'),
    @($action,'WorkingDirectory','elsewhere'), @($task.Settings,'Enabled',$false),
    @($task,'State','Disabled'), @($task,'TaskPath','\another\'),
    @($task,'Triggers',@($trigger,$trigger)), @($task,'Actions',@($action,$action))
)) {
    $obj, $key, $bad = $case
    $saved=$obj[$key]
    $obj[$key]=$bad
    Check-Expected $false
    $obj[$key]=$saved
}
Check-Expected $true
$task.State='Disabled'
if (!(Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -AllowDisabled)) {throw 'Reenable'}
Write-Output 'VERIFIED'
"""
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", check],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertEqual(proc.stdout.strip(), b"VERIFIED")
