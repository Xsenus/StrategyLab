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
# The next eligible boundary rolls forward just after the scheduled instant.
$at = [DateTimeOffset]::new(2024,2,29,2,0,0,[TimeSpan]::FromHours(7))
foreach ($now in $at.AddTicks(-1),$at) {
    foreach ($start in '2024-02-29T02:00:00','2024-02-29T02:00:00.0000000+07:00','2024-02-28T19:00:00Z') {
        if (!(Test-LabNightBoundary $start $now)) { throw 'Nearest trigger rejected' }
    }
    if (Test-LabNightBoundary '2024-03-01T02:00:00' $now) { throw 'Skipped a night' }
}
if (!(Test-LabNightBoundary '2024-02-29T19:00:00Z' $at.AddTicks(1))) { throw 'Next date rejected' }
$exe = Join-Path $PWD 'powershell.exe'
$action = @{Execute=$exe;WorkingDirectory=$PWD.Path;Arguments=(
    '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "' +
    (Join-Path $PWD 'Start-Lab.ps1') + '" -Nightly')}
$owner = @{UserId='LAB\operator';LogonType='Interactive';RunLevel='Limited'}
$trigger = @{CimClass=@{CimClassName='MSFT_TaskDailyTrigger'};Enabled=$true;DaysInterval=1}
$settings = @{Enabled=$true;StartWhenAvailable=$true;MultipleInstances='IgnoreNew'
    ExecutionTimeLimit='PT40M';RestartCount=2;RestartInterval='PT15M'
    RunOnlyIfIdle=$false;RunOnlyIfNetworkAvailable=$false}
$task = @{TaskName='StrategyLab-Nightly';TaskPath='\';State='Ready';Actions=@($action)
    Principal=$owner;Triggers=@($trigger);Settings=$settings}
function Check-Expected([bool]$Expected) {
    $ok = Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123'
    if ($ok -ne $Expected) {throw 'Unexpected registration verdict'}
}
foreach($start in '2020-02-28T19:00:00Z','2020-02-29T02:00:00+07:00','2020-02-29T02:00:00') {
    $trigger.StartBoundary=$start
    Check-Expected $true
}
$owner.UserId='S-1-5-21-123'
Check-Expected $true
$owner.UserId='operator'
Check-Expected $false
if ($IsWindows) {
    $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    $owner.UserId=($identity.Name -split '\\')[-1]
    $sid=[Security.Principal.NTAccount]::new($owner.UserId).Translate([Security.Principal.SecurityIdentifier])
    $actual=Test-LabNightTask $task $PWD $exe $identity.Name $identity.User.Value
    if ($actual -ne ($sid.Value -eq $identity.User.Value)) {throw 'Short name resolution'}
    if (Test-LabNightTask $task $PWD $exe $identity.Name 'S-1-5-21-123') {throw 'Unverified account'}
}
$owner.UserId='LAB\operator'
foreach($case in @(
    @('StartWhenAvailable',$false), @('MultipleInstances','Parallel'), @('MultipleInstances','Queue'),
    @('ExecutionTimeLimit','PT1M'), @('ExecutionTimeLimit','PT0S'), @('ExecutionTimeLimit','bad'),
    @('RestartCount',0), @('RestartInterval','PT1M'), @('RestartInterval',$null),
    @('RunOnlyIfIdle',$true), @('RunOnlyIfNetworkAvailable',$true), @('RunOnlyIfNetworkAvailable',$null)
)) {
    $key, $bad = $case
    $saved=$settings[$key]
    $settings[$key]=$bad
    Check-Expected $false
    if (!(Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -ForDisable)) {throw 'Cannot stop'}
    $settings[$key]=$saved
}
$settings.ExecutionTimeLimit='PT2400S'
$settings.RestartInterval='PT0H15M0S'
Check-Expected $true
foreach($case in @(
    @($owner,'UserId','LAB\other'), @($owner,'LogonType','Password'), @($owner,'RunLevel','Highest'),
    @($trigger,'Enabled',$false), @($trigger,'DaysInterval',2), @($trigger,'StartBoundary','bad'),
    @($trigger,'StartBoundary','2999-01-01T02:00:00+07:00'), @($trigger,'StartBoundary','2998-12-31T19:00:00Z'),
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
    if (Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -ForDisable) {throw 'Wrong task'}
    $obj[$key]=$saved
}
Check-Expected $true
$task.State='Disabled'
$settings.Enabled=$false
if (!(Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -AllowDisabled)) {throw 'Reenable'}
$trigger.StartBoundary='2999-01-01T02:00:00'
if (Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -AllowDisabled) {throw 'Future task'}
$trigger.StartBoundary='2020-02-29T02:00:00'
$settings.RestartCount=1
if (Test-LabNightTask $task $PWD $exe 'LAB\operator' 'S-1-5-21-123' -AllowDisabled) {throw 'Retry count'}
Write-Output 'VERIFIED'
"""
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", check],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertEqual(proc.stdout.strip(), b"VERIFIED")
