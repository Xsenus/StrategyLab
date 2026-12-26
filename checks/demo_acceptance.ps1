#Requires -Version 7.0
# Offline operator rehearsal. An interrupted directory is evidence of an
# incomplete run. Always use a fresh destination, never resume or clean it.
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$Python,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$Destination
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$expectedFiles = @{}
$paths = $ExecutionContext.SessionState.Path
$out = $paths.GetUnresolvedProviderPathFromPSPath($Destination)
$exe = if ($Python -in 'python', 'python3', 'python.exe') {
    (Get-Command -Name $Python -CommandType Application | Select-Object -First 1).Source
} else {
    $paths.GetUnresolvedProviderPathFromPSPath($Python)
}
if ($IsWindows -and ($out.StartsWith('\\') -or $exe.StartsWith('\\'))) {
    throw 'Use local paths for DEMO.'
}
if (Test-Path -LiteralPath $out) { throw 'DEMO destination already exists.' }
if (![IO.File]::Exists($exe)) { throw 'Python executable not found.' }

function Invoke-DemoPython([string]$Step, [string[]]$Arguments) {
    # ArgumentList keeps paths intact on both Windows and Linux, including
    # PowerShell versions that re-quote arguments to native commands.
    $info = [Diagnostics.ProcessStartInfo]::new($exe)
    $info.WorkingDirectory = $project
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    foreach ($arg in (@('-B', '-X', 'utf8') + $Arguments)) { $info.ArgumentList.Add($arg) }
    $child = [Diagnostics.Process]::Start($info)
    try {
        $errors = $child.StandardError.ReadToEndAsync()
        $raw = $child.StandardOutput.ReadToEnd()
        $child.WaitForExit()
        $message = $errors.GetAwaiter().GetResult()
        if ($child.ExitCode -ne 0) { throw "$Step failed ($($child.ExitCode)) $message" }
        return $raw
    } finally {
        $child.Dispose()
    }
}

function Save-DemoReceipt([string]$Name, [string]$Raw) {
    # A failed write must not leave a partially published acceptance.json.
    $path = Join-Path $out "$Name.json"
    $file = [IO.File]::Open("$path.partial", 'CreateNew', 'Write', 'None')
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($Raw)
        $file.Write($bytes, 0, $bytes.Length)
    } finally {
        $file.Dispose()
    }
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $expectedFiles[$path] = [BitConverter]::ToString($hasher.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
    [IO.File]::Move("$path.partial", $path)
}

function Assert-DemoFields($Record, [hashtable]$Expected, [string]$Step) {
    if ($Record -isnot [Collections.IDictionary] -or $Record.Contains('error') -or
        ($Record.Contains('status') -and !$Expected.Contains('status'))) {
        throw "$Step returned an invalid receipt."
    }
    foreach ($key in $Expected.Keys) {
        # Avoid PowerShell coercing strings, arrays and numbers into booleans.
        $value = $Expected[$key]
        if ($value -is [hashtable]) {
            Assert-DemoFields $Record[$key] $value "$Step.$key"
            continue
        }
        if ($value -is [int]) { $value = [long]$value }
        if (!$Record.Contains($key) -or ![object]::Equals($Record[$key], $value)) {
            throw "$Step returned unexpected $key."
        }
    }
}

function Invoke-DemoStep([string]$Name, [string[]]$Arguments, [hashtable]$Expected) {
    $raw = Invoke-DemoPython $Name $Arguments
    $record = ConvertFrom-Json -InputObject $raw -AsHashtable -NoEnumerate
    Assert-DemoFields $record $Expected $Name
    # Preserve the original JSON and line endings outside both verified trees.
    Save-DemoReceipt $Name $raw
    return $record
}

function Get-DemoHash([string]$Path) {
    if ((Get-Item -LiteralPath $Path).Length -le 0) { throw "Empty DEMO file $Path" }
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

# The same parent checks as the two publishers reject redirected folders.
# mkdir(exist_ok=False) also closes the race between simultaneous operators.
$reserve = @'
from pathlib import Path
import sys
sys.path.insert(0, str(Path('src').resolve()))
from dataset import _release_parents
out = Path(sys.argv[1])
_release_parents(out, create=True)
out.mkdir(mode=0o700)
'@
$null = Invoke-DemoPython 'destination' @('-I', '-c', $reserve, $out)
$kit = Join-Path $out 'data-kit'
$data = Join-Path $kit 'data'
$accounts = Join-Path $out 'control-kit'
$m1Page = Join-Path $out 'StrategyLab-M1.html'
$labPage = Join-Path $out 'StrategyLab-DEMO.html'
$controlPage = Join-Path $out 'StrategyLab-Controls.html'

$runFields = @{
    schema = 1; scope = 'demo'; decision = 'NO_CANDIDATE'; checkedRules = 12
    disclosureAuthorized = $false; holdoutRead = $false; backup = 'BACKUP_VERIFIED'; restored = 'VERIFIED'
    development = @{ status = 'MATCH'; scenarios = 32; bars = 23392; differences = 0 }
    validation = @{ status = 'MATCH'; scenarios = 36; bars = 39420; differences = 0 }
}
$run = Invoke-DemoStep 'rehearsal' @(
    '-I', 'checks/demo_rehearsal.py', '--destination', $kit
) ($runFields + @{ status = 'DEMO_REHEARSED' })
$pin = Get-DemoHash (Join-Path $kit 'rehearsal.json')
Assert-DemoFields $run @{ status = 'DEMO_REHEARSED'; manifestSha256 = $pin } 'rehearsal'
$dev = $run.development

$m1 = Invoke-DemoStep 'm1-review' @(
    '-I', 'checks/m1_review.py', '--root', $data, '--dataset', $dev.dataset,
    '--report', $dev.report, '--comparison', $dev.comparison, '--html', $m1Page
) @{
    schema = 'm1-review-v1'; scope = 'demo'; dataset = $dev.dataset; accepted = $false; disclosureAuthorized = $false
    coverage = @{ status = 'MATCH'; archivesVerified = 58 }
    history = @{ status = 'REPRODUCED'; report = $dev.report; scenarios = 32; scoredRows = 23392 }
    lean = @{ status = 'MATCH'; comparison = $dev.comparison; replay = $dev.replay }
    rights = @{ status = 'DEMO' }
}
Assert-DemoFields $m1.view @{ html = $m1Page; sha256 = Get-DemoHash $m1Page } 'M1 HTML'

$null = Invoke-DemoStep 'validation-audit' @(
    '-I', 'checks/validation_audit.py', '--root', $data, '--digest', $run.search
) @{
    status = 'VALIDATION_AUDITED'; scope = 'demo'; decision = $run.decision; selected = $null
    digest = $run.search; dataset = $run.validation.dataset; protocol = $run.protocol
    days = 1095; variants = 36; eligible = 12; neighbours = 24; windows = 6
    scenarios = 108; adjusted = 108; disclosureAuthorized = $false
    samples = @{ '7' = 1999; '14' = 1999; '28' = 1999 }
}

# lab_view imports siblings from src. Ignore environment overrides and user packages.
$lab = Invoke-DemoStep 'lab-view' @(
    '-E', '-s', 'src/lab_view.py', '--root', $data, '--series', $run.search,
    '--decision', 'demo', $run.packet, $run.receipt, '--output', $labPage
) @{ demo = $true; series = 1; variants = 36; html = $labPage }
Assert-DemoFields $lab @{ demo = $true; series = 1; variants = 36; html = $labPage; sha256 = Get-DemoHash $labPage } 'lab HTML'

$common = @{
    mode = 'DEMO'; playback = 'accelerated'; calendarDays = 0; accepted = $false
    disclosureAuthorized = $false; holdoutRead = $false; decision = $run.decision
    rehearsalSha256 = $pin; packet = $run.packet; receipt = $run.receipt; dataset = $dev.dataset
}
$controls = Invoke-DemoStep 'controls' @(
    '-I', 'checks/demo_controls.py', '--rehearsal', $kit, '--sha256', $pin, '--destination', $accounts
) ($common + @{ schema = 1; status = 'DEMO_CONTROLS_REHEARSED' })
$controlPin = Get-DemoHash (Join-Path $accounts 'controls.json')
Assert-DemoFields $controls @{ status = 'DEMO_CONTROLS_REHEARSED'; manifestSha256 = $controlPin } 'controls'
$review = Invoke-DemoStep 'control-review' @(
    '-I', 'checks/control_review.py', '--controls', $accounts, '--sha256', $controlPin,
    '--rehearsal', $kit, '--html', $controlPage
) ($common + @{
    schema = 'control-review-v1'; status = 'MATCH'; controlsSha256 = $controlPin
    report = $dev.report; comparison = $dev.comparison; verifiedRows = 4386
})
Assert-DemoFields $review.view @{ html = $controlPage; sha256 = Get-DemoHash $controlPage } 'controls HTML'

# Re-open both independent copies after all consumers have finished.
$checked = Invoke-DemoStep 'controls-verify' @(
    '-I', 'checks/demo_controls.py', '--verify', $accounts, '--sha256', $controlPin
) ($common + @{ schema = 1; status = 'DEMO_CONTROLS_VERIFIED'; manifestSha256 = $controlPin })
foreach ($receipt in $controls, $checked, $review) {
    if ($receipt.accounts -isnot [array] -or $receipt.accounts.Count -ne 6) { throw 'Expected six DEMO accounts.' }
}
foreach ($account in ($controls.accounts + $checked.accounts)) {
    Assert-DemoFields $account @{ comparison = 'MATCH'; differences = 0; complete = $true; days = 731 } 'account'
}
$runFields.development += @{ dataset = $dev.dataset; comparison = $dev.comparison; report = $dev.report }
$runFields.validation += @{ dataset = $run.validation.dataset; comparison = $run.validation.comparison }
$verified = Invoke-DemoStep 'rehearsal-verify' @(
    '-I', 'checks/demo_rehearsal.py', '--verify', $kit, '--sha256', $pin
) ($runFields + @{
    status = 'DEMO_VERIFIED'; manifestSha256 = $pin; search = $run.search; receipt = $run.receipt; packet = $run.packet
})

# The two verified inventories do not cover the operator's loose reports.
# Check them against the producer bytes again after the last replay.
$expectedFiles[$m1Page] = $m1.view.sha256
$expectedFiles[$labPage] = $lab.sha256
$expectedFiles[$controlPage] = $review.view.sha256
foreach ($path in $expectedFiles.Keys) {
    if ((Get-DemoHash $path) -cne $expectedFiles[$path]) {
        throw "Changed DEMO output $([IO.Path]::GetFileName($path))"
    }
}
$summary = [ordered]@{
    status = 'DEMO_ACCEPTANCE_VERIFIED'; manifestSha256 = $pin; controlsSha256 = $controlPin
    decision = $verified.decision; calendarDays = $checked.calendarDays; accepted = $checked.accepted
} | ConvertTo-Json -Compress
Save-DemoReceipt 'acceptance' ($summary + [Environment]::NewLine)
$summary
