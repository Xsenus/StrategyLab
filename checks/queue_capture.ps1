#Requires -Version 7.5
# Operator evidence for one dedicated Windows test installation. Never stop or reopen it here.
param(
    [Parameter(Mandatory)][string] $Directory,
    [Parameter(Mandatory)]
    [ValidateSet('before','interrupted','restarted','expired','recovered','blocked','resumed','after')]
    [string] $Phase,
    [switch] $ProbeBusy
)
$ErrorActionPreference = 'Stop'
$Phase = $Phase.ToLowerInvariant()
if ($ProbeBusy.IsPresent -ne ($Phase -eq 'blocked')) { throw 'Only blocked requires -ProbeBusy.' }
$base = 'http://127.0.0.1:5189'
$culture = [Globalization.CultureInfo]::InvariantCulture
$target = Join-Path (Resolve-Path -LiteralPath $Directory).ProviderPath "$Phase.json"
if (Test-Path -LiteralPath $target) { throw 'Use a new evidence file.' }

function Get-LabQueueOwner {
    $listener = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 5189)
    if ($listener.Count -ne 1) { throw 'Expected a single test listener.' }
    $process = Get-Process -Id $listener[0].OwningProcess
    if ($process.ProcessName -ne 'dotnet') { throw 'Expected dotnet.' }
    return @{pid=$process.Id; started=$process.StartTime.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss.ffffffZ', $culture)}
}

function Get-LabQueueTime {
    [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ss.ffffffZ', $culture)
}

function Get-LabQueueState {
    $reply = Invoke-WebRequest "$base/api/state" @web
    if ($reply.StatusCode -ne 200) { throw 'State unavailable.' }
    $state = $reply.Content | ConvertFrom-Json -DateKind String
    $profile = @($state.datasets | Where-Object mode -CEQ explore)
    if ($state.test -isnot [bool] -or !$state.test -or $profile.Count -ne 1 -or
        $profile[0].ready -isnot [bool] -or !$profile[0].ready -or
        $profile[0].demo -isnot [bool] -or !$profile[0].demo) {
        throw 'Expected the test panel with a prepared DEMO profile.'
    }
    return $state
}

if ($Phase -in 'before','after') {
    # Prompt in psql. Neither the archive nor the command line contains a password.
    if ($env:PGSERVICE -or $env:PGHOSTADDR) { throw 'Use a direct local test connection.' }
    $prior = $env:PGCLIENTENCODING
    $outputEncodingBefore = [Console]::OutputEncoding
    try {
        $env:PGCLIENTENCODING = 'UTF8'
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false, $true)
        $text = & psql -X -qAt -W -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5433 -U strategylab_test_app `
            -d strategylab_test -f (Join-Path $PSScriptRoot queue_snapshot.sql)
        if ($LASTEXITCODE -ne 0 -or !$text -or $text -isnot [string]) { throw 'No test registry snapshot.' }
    } finally {
        $env:PGCLIENTENCODING = $prior
        [Console]::OutputEncoding = $outputEncodingBefore
    }
} else {
    $web = @{NoProxy=$true; MaximumRedirection=0; SkipHttpErrorCheck=$true; TimeoutSec=10}
    $owner = Get-LabQueueOwner
    # Arm before STOP or resume in the other console. Do not confuse a
    # newly issued lease (1%) with work already in progress at interruption.
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $begin = Get-LabQueueTime
        $state = Get-LabQueueState
        $row = $state.jobs[0]
        if ($Phase -eq 'interrupted') {
            if ($state.queueStopped -and $row.state -ceq 'running' -and $row.attempts -eq 1 -and
                $row.progress -gt 1 -and $row.progress -lt 88) { break }
        } elseif ($Phase -eq 'recovered') {
            if (!$state.queueStopped -and $row.state -ceq 'running' -and $row.attempts -eq 2) { break }
        } else { break }
        if ($watch.Elapsed.TotalSeconds -ge 90) { throw 'Missed a running attempt.' }
        Start-Sleep -Milliseconds 200
    } while ($true)
    $record = @{owner=$owner; begin=$begin; state=$state}
    if ($state.queueStopped -isnot [bool] -or $state.queueStopped -ne ($Phase -notin 'recovered','resumed')) {
        throw 'Unexpected gate state.'
    }
    if ($Phase -in 'restarted','expired' -and ($row.state -cne 'running' -or $row.attempts -ne 1)) {
        throw 'Expected the interrupted attempt.'
    }
    if ($ProbeBusy) {
        # This is the sole write request. A faulty or concurrently reopened gate could admit it.
        $active = @($state.jobs | Where-Object state -In queued,running)
        $data = $state.datasets | Where-Object mode -CEQ explore
        if (!$state.queueStopped -or $active.Count -or
            $row.state -cne 'completed' -or $row.spec.mode -cne 'explore' -or
            $row.attempts -ne 2 -or $data.id -cne $row.dataset) { throw 'Expected idle test STOP.' }
        $request = @{id=[guid]::NewGuid().ToString(); spec=$row.spec}
        $reply = Invoke-WebRequest "$base/api/jobs" @web -Method Post -ContentType application/json `
            -Headers @{Origin=$base; 'X-StrategyLab'='1'} -Body ($request | ConvertTo-Json -Compress)
        $lookup = Invoke-WebRequest "$base/runs/$($request.id)" @web
        $record.probe = @{request=$request; status=[int]$reply.StatusCode
            response=($reply.Content | ConvertFrom-Json -DateKind String); lookup=[int]$lookup.StatusCode}
        $record.followup = Get-LabQueueState
    }
    $record.end = Get-LabQueueTime
    $again = Get-LabQueueOwner
    if ($again.pid -ne $owner.pid -or $again.started -cne $owner.started) { throw 'Listener changed.' }
    $text = $record | ConvertTo-Json -Depth 32 -Compress
}

$bytes = [Text.Encoding]::UTF8.GetBytes($text)
$out = [IO.File]::Open($target, 'CreateNew', 'Write', 'None')
try { $out.Write($bytes) } finally { $out.Dispose() }
$hash = [Convert]::ToHexStringLower([Security.Cryptography.SHA256]::HashData($bytes))
"$hash  $Phase.json"
