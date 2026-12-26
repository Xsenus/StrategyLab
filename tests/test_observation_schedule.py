"""In-memory Windows cmdlets and a synthetic 'check' process. No real task or DB."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

BASE = Path(__file__).resolve().parents[1]
ENTRY = "Set-ObservationSchedule.ps1"
PWSH = shutil.which("pwsh")

PROBE = r"""
import json, os, sys
from pathlib import Path
assert sys.flags.isolated and sys.dont_write_bytecode
assert Path.cwd() == Path(__file__).parent.parent
assert sys.argv[1:4] == ['check', '--root', os.environ['FIXTURE_JOURNAL']]
assert sys.argv[4:] == ['--source', os.environ['FIXTURE_SOURCE'], '--anchor', 'ab'*32]
with open('checks.log', 'a') as log:
    log.write('checked\n')
reply = dict(status='CHECKED', mode='DEMO', accepted=False, source=sys.argv[5],
             anchor=sys.argv[7], prices='PRIVATE', local=str(Path.cwd()))
bad = os.environ.get('FIXTURE_REPLY', '')
print('PRIVATE', Path.cwd(), file=sys.stderr)
if bad == 'array': reply = [reply]
elif bad == 'missing': del reply['accepted']
elif bad == 'noise': print('PRIVATE')
elif bad and bad != 'exit': reply.update(json.loads(bad))
print(json.dumps(reply))
sys.exit(4 if bad == 'exit' else 0)
"""

SHELL = r"""
$ErrorActionPreference='Stop'
$entry = Join-Path $PSScriptRoot 'Set-ObservationSchedule.ps1'
$env:FIXTURE_JOURNAL = Join-Path $PSScriptRoot 'Journal location'
$env:FIXTURE_SOURCE = 'synthetic'
$env:FIXTURE_REPLY = ''
$log = Join-Path $PSScriptRoot 'checks.log'
$anchor = 'ab'*32
$pins = @{Root=$env:FIXTURE_JOURNAL; Source='synthetic'; Anchor=$anchor}
$fixture = @{zone='N. Central Asia Standard Time'; queries=0; writes=''; task=$null}
function Get-TimeZone {
    [CmdletBinding()]param()
    @{Id=$fixture.zone}
}
function Get-ScheduledTask {
    [CmdletBinding()]param($TaskPath)
    if ($TaskPath -ne '\' -or $fixture.offline) { throw 'PRIVATE' }
    $fixture.queries++
    if ($fixture.swap -eq $fixture.queries) { $fixture.task.Principal.UserId='LAB\other' }
    [pscustomobject]@{TaskName='StrategyLab-Nightly'}
    if ($fixture.task) { $fixture.task }
    if ($fixture.twice) { $fixture.task }
}
function New-ScheduledTaskAction {
    [CmdletBinding()]param($Execute,$Argument,$WorkingDirectory)
    @{CimClass=@{CimClassName='MSFT_TaskExecAction'}; Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}
}
function New-ScheduledTaskPrincipal {
    [CmdletBinding()]param($UserId,$LogonType,$RunLevel)
    @{UserId=$UserId; LogonType=$LogonType; RunLevel=$RunLevel}
}
function New-ScheduledTaskTrigger {
    [CmdletBinding()]param([switch]$Daily,$At)
    if (!$Daily -or $At -cne '07:20') {throw 'Trigger'}
    @{CimClass=@{CimClassName='MSFT_TaskDailyTrigger'}; StartBoundary='2020-02-29T07:20:00'
      DaysInterval=[uint16]1; Enabled=$true}
}
function New-ScheduledTaskSettingsSet {
    [CmdletBinding()]param([switch]$StartWhenAvailable,$MultipleInstances,$ExecutionTimeLimit,$RestartCount,$RestartInterval)
    @{StartWhenAvailable=[bool]$StartWhenAvailable; MultipleInstances=$MultipleInstances; Enabled=$true
      RunOnlyIfIdle=$false; RunOnlyIfNetworkAvailable=$false; RestartCount=[uint32]$RestartCount
      ExecutionTimeLimit=[Xml.XmlConvert]::ToString($ExecutionTimeLimit)
      RestartInterval=[Xml.XmlConvert]::ToString($RestartInterval)}
}
function Register-ScheduledTask {
    [CmdletBinding()]param($TaskPath,$TaskName,$Action,$Trigger,$Settings,$Principal,$Description)
    if ($fixture.task -or $TaskName -cne 'StrategyLab-Observation' -or $TaskPath -ne '\') {throw 'Registration'}
    $fixture.writes+='R'
    if (!$fixture.lost) {
        $fixture.task=[pscustomobject]@{TaskName=$TaskName; TaskPath=$TaskPath; Principal=$Principal
            State='Ready'; Settings=$Settings; Actions=@($Action); Triggers=@($Trigger)}
    }
}
function Disable-ScheduledTask {
    [CmdletBinding()]param($InputObject)
    if (![object]::ReferenceEquals($InputObject,$fixture.task)) { throw 'Wrong object' }
    $fixture.writes+='D'
    if (!$fixture.lost) {
        $InputObject.State='Disabled'
        $InputObject.Settings.Enabled=$false
    }
}
function Enable-ScheduledTask {
    [CmdletBinding()]param($InputObject)
    if (![object]::ReferenceEquals($InputObject,$fixture.task)) { throw 'Wrong object' }
    $fixture.writes+='E'
    $InputObject.State='Ready'
    $InputObject.Settings.Enabled=$true
}
function Invoke-Probe($Params,[string]$Status,[bool]$Journal=$false,[bool]$Matched=$false) {
    $writer=[IO.StringWriter]::new()
    $original=[Console]::Error
    $before=$fixture.writes
    try {
        [Console]::SetError($writer)
        $reply=& $entry @Params
        $exitCode=$LASTEXITCODE
    } finally { [Console]::SetError($original) }
    $problem=$writer.ToString().Trim()
    if ($Status -like 'OBS_SCHEDULE_*') {
        if ($exitCode -eq 0 -or $reply -or $problem -cne $Status) {throw "Expected $Status got $reply $problem"}
        if ($Status -ne 'OBS_SCHEDULE_READBACK' -and $fixture.writes -ne $before) { throw 'Unexpected mutation' }
        return
    }
    if ($problem -or $exitCode -ne 0 -or $reply -isnot [string]) {throw "Expected $Status got $problem"}
    $r=ConvertFrom-Json -InputObject $reply
    if ($r.status -cne $Status -or $r.mode -cne 'DEMO' -or ![object]::Equals($r.accepted,$false) -or
        ![object]::Equals($r.argumentsMatched,$Matched) -or ![object]::Equals($r.journalChecked,$Journal) -or
        $reply.Contains('PRIVATE') -or $reply.Contains('Journal location')) {throw "Bad response $reply"}
}
function Assert-Count([int]$Expected,[string]$Writes) {
    $count=if ([IO.File]::Exists($log)) { [IO.File]::ReadAllLines($log).Length } else { 0 }
    if ($fixture.writes -cne $Writes -or $count -ne $Expected) { throw "Unexpected calls $count $($fixture.writes)" }
}
$enable=$pins + @{Action='Enable'}
$disable=$pins + @{Action='Disable'}
$check=$pins + @{Action='Check'}
"""


@unittest.skipUnless(PWSH, "PowerShell 7 required for scheduler doubles")
class ObservationSchedule(unittest.TestCase):
    def probe(self, code):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "Лаборатория & DEMO"
            checks = root / "checks"
            checks.mkdir(parents=True)
            source = (BASE / ENTRY).read_text(encoding="ascii")
            identity = "[Security.Principal.WindowsIdentity]::GetCurrent()"
            self.assertEqual(source.count(identity), 1)
            source = source.replace(identity, r"@{Name='LAB\operator';User=@{Value='S-1-5-21-123'}}")
            (root / ENTRY).write_text(source, encoding="ascii")
            shutil.copyfile(BASE / "checks/observation_contract.ps1", checks / "observation_contract.ps1")
            (checks / "observation_task.py").write_text(PROBE, encoding="ascii")
            journal = root / "Journal location"
            journal.mkdir()
            (journal / "calendar.sqlite3").write_bytes(b"marker only, not a database")
            if os.name == "nt":
                venv.EnvBuilder(with_pip=False).create(root / ".venv")
            else:
                exe = root / ".venv/Scripts/python.exe"
                exe.parent.mkdir(parents=True)
                exe.symlink_to(sys.executable)
            harness = root / "simulate.ps1"
            harness.write_text(SHELL + code + "\n'OK'\n", encoding="ascii")
            result = subprocess.run([PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(harness)],
                                    cwd=tmp, capture_output=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr[-1600:])
            self.assertEqual(result.stdout.strip(), b"OK")
            self.assertFalse(result.stderr)

    def test_explicit_check_and_enable_only_and_pinned_disable_without_files(self):
        self.probe(r"""
Invoke-Probe @{} ABSENT
Invoke-Probe $disable ABSENT
Assert-Count 0 ''
Invoke-Probe $check CHECKED $true
Assert-Count 1 ''
Invoke-Probe $enable ENABLED $true $true
$task=$fixture.task
$worker = Join-Path $PSScriptRoot 'checks/observation_task.py'
$exe = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$expected = '-I -B "'+$worker+'" run --root "'+$pins.Root+'" --source synthetic --anchor '+$anchor
if ($task.Actions[0].Execute -cne $exe -or $task.Actions[0].WorkingDirectory -cne $PSScriptRoot -or
    $task.Actions[0].Arguments -cne $expected) {throw 'Unexpected command'}
Invoke-Probe @{} ENABLED
Invoke-Probe $pins ENABLED $false $true
Invoke-Probe $enable ENABLED $true $true
Assert-Count 3 'R'
Invoke-Probe $disable DISABLED $false $true
Invoke-Probe $disable DISABLED $false $true
Invoke-Probe @{} DISABLED
Invoke-Probe $enable ENABLED $true $true
Assert-Count 4 'RDE'
[IO.Directory]::Move($pins.Root,($pins.Root+' offline'))
[IO.Directory]::Move((Join-Path $PSScriptRoot '.venv'),(Join-Path $PSScriptRoot 'unavailable'))
Invoke-Probe @{} ENABLED
Invoke-Probe $pins ENABLED $false $true
Invoke-Probe $enable OBS_SCHEDULE_CHECK
$fixture.zone='UTC'
$fixture.task.Settings.RestartCount=1
Invoke-Probe $disable DISABLED $false $true
Assert-Count 4 'RDED'
""")

    def test_reject_invalid_pins_zone_query_and_launcher_without_writes(self):
        self.probe(r"""
foreach ($bad in @('abc',('A'*64),('a'*63),('a'*65),($anchor+"\n"),($anchor+[char]10))) {
    $p=$enable.Clone(); $p.Anchor=$bad
    Invoke-Probe $p OBS_SCHEDULE_INPUT
}
foreach ($bad in @('relative','\\server\share','C:relative',($pins.Root+'" --test'),
                  ($pins.Root+'%ENV%'),($pins.Root+'$(Arg0)'),($pins.Root+'/../other'))) {
    $p=$enable.Clone(); $p.Root=$bad
    Invoke-Probe $p OBS_SCHEDULE_INPUT
}
foreach ($bad in 'LOCAL','local --other','network','') {
    $p=$enable.Clone(); $p.Source=$bad
    Invoke-Probe $p OBS_SCHEDULE_INPUT
}
Invoke-Probe @{Action='Enable'} OBS_SCHEDULE_INPUT
Invoke-Probe @{Root=$pins.Root} OBS_SCHEDULE_INPUT
Invoke-Probe @{Action='Disable'} OBS_SCHEDULE_INPUT
Invoke-Probe @{Action='Run'} OBS_SCHEDULE_INPUT
$fixture.zone='UTC'
Invoke-Probe $check OBS_SCHEDULE_ZONE
Invoke-Probe $enable OBS_SCHEDULE_ZONE
$fixture.zone='N. Central Asia Standard Time'
$fixture.offline=$true
Invoke-Probe $enable OBS_SCHEDULE_UNAVAILABLE
$fixture.offline=$false
Assert-Count 0 ''
foreach ($bad in 'exit','noise','array','missing','{"mode":"research"}','{"accepted":true}',
    '{"accepted":0}','{"status":"UNKNOWN"}','{"source":"local"}','{"anchor":"wrong"}',
    '{"status":["CHECKED"]}','{"error":"PRIVATE"}') {
    $env:FIXTURE_REPLY=$bad
    Invoke-Probe $enable OBS_SCHEDULE_CHECK
}
Assert-Count 12 ''
$env:FIXTURE_SOURCE='local'
$env:FIXTURE_REPLY=''
$enable.Source='local'
Invoke-Probe $enable ENABLED $true $true
Assert-Count 13 'R'
""")

    def test_no_changes_to_other_account_script_trigger_or_binding(self):
        self.probe(r"""
Invoke-Probe $enable ENABLED $true $true
$t=$fixture.task
$a=$t.Actions[0]
$owner=$t.Principal
$daily=$t.Triggers[0]
foreach ($when in '2020-01-01T00:20:00Z','2020-01-01T07:20:00+07:00','2020-01-01T07:20:00.0000000') {
    $daily.StartBoundary=$when
    Invoke-Probe @{} ENABLED
}
$owner.UserId='S-1-5-21-123'
$t.State='Running'
Invoke-Probe $pins ENABLED $false $true
$t.State='Queued'
Invoke-Probe $pins ENABLED $false $true
$t.State='Ready'
foreach ($change in @(
    @($a,'Execute','python.exe'), @($a,'WorkingDirectory','elsewhere'),
    @($a.CimClass,'CimClassName','MSFT_TaskComHandlerAction'),
    @($a,'Arguments',($a.Arguments.Replace('-I','-i'))), @($a,'Arguments',($a.Arguments+' --root another')),
    @($a,'Arguments',($a.Arguments.Replace('observation_task.py','another.py'))),
    @($a,'Arguments',($a.Arguments.Replace(' run ',' check '))),
    @($owner,'UserId','OTHER\operator'), @($owner,'GroupId','BUILTIN\Users'),
    @($owner,'RunLevel','Highest'), @($owner,'LogonType','Password'),
    @($t,'TaskPath','\another\'), @($t,'Actions',@($a,$a)), @($t,'Triggers',@($daily,$daily)),
    @($daily,'DaysInterval',2), @($daily,'Enabled',$false), @($daily,'RandomDelay','PT5S'),
    @($daily,'Repetition',@{Interval='PT15M'}), @($daily,'EndBoundary','2027-01-01T00:20:00Z'),
    @($daily.CimClass,'CimClassName','MSFT_TaskWeeklyTrigger'),
    @($daily,'StartBoundary','2020-02-30T07:20:00'), @($daily,'StartBoundary','2020-01-01T07:20:00Z'),
    @($daily,'StartBoundary','2020-01-01T07:20:01'), @($daily,'StartBoundary','2999-01-01T07:20:00'),
    @($daily,'StartBoundary','2020-01-01T02:00:00')
)) {
    $target,$key,$value=$change
    $saved=$target.$key
    $target.$key=$value
    Invoke-Probe @{} OBS_SCHEDULE_MISMATCH
    Invoke-Probe $enable OBS_SCHEDULE_MISMATCH
    Invoke-Probe $disable OBS_SCHEDULE_MISMATCH
    $target.$key=$saved
}
$fixture.twice=$true
Invoke-Probe $enable OBS_SCHEDULE_MISMATCH
$fixture.twice=$false
foreach ($change in @(@('Root',($pins.Root+'x')), @('Source','local'), @('Anchor',('cd'*32)))) {
    foreach ($request in $pins,$check,$enable,$disable) {
        $other=$request.Clone()
        $other[$change[0]]=$change[1]
        Invoke-Probe $other OBS_SCHEDULE_MISMATCH
    }
}
Assert-Count 1 'R'
""")

    def test_safety_settings_and_concurrent_replacement(self):
        self.probe(r"""
$fixture.lost=$true
Invoke-Probe $enable OBS_SCHEDULE_READBACK
$fixture.lost=$false
Invoke-Probe $enable ENABLED $true $true
$t=$fixture.task
$s=$t.Settings
foreach ($change in @(
    @('RestartCount',0), @('RestartInterval','PT5M'), @('ExecutionTimeLimit','invalid'),
    @('ExecutionTimeLimit','PT0S'), @('StartWhenAvailable',$false), @('RunOnlyIfIdle',$true),
    @('RunOnlyIfNetworkAvailable',$true), @('MultipleInstances','Parallel')
)) {
    $key,$value=$change
    $saved=$s[$key]
    $s[$key]=$value
    Invoke-Probe $enable OBS_SCHEDULE_MISMATCH
    $s[$key]=$saved
}
$s.RestartInterval='PT900S'
$s.ExecutionTimeLimit='PT2400S'
Invoke-Probe @{} ENABLED
$fixture.lost=$true
Invoke-Probe $disable OBS_SCHEDULE_READBACK
$fixture.lost=$false
Invoke-Probe $disable DISABLED $false $true
$fixture.swap=$fixture.queries+2
Invoke-Probe $enable OBS_SCHEDULE_MISMATCH
Assert-Count 3 'RRDD'
if ($t.State -ne 'Disabled') { throw 'Enabled a replaced task' }
""")
