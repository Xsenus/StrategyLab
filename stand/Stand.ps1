#Requires -Version 7.2
[CmdletBinding()]
param(
    [ValidateSet('Check','Files','Install','Verify','Demo','Registry')]
    [string]$Action = 'Check',
    [string]$PythonExe
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$unixLab = $IsLinux -and [Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -eq 'X64'
$lab = Join-Path $PSScriptRoot 'Lab'
$payload = Join-Path $PSScriptRoot 'Payload'
$py = if ($IsLinux) { Join-Path $lab '.venv/bin/python' } else { Join-Path $lab '.venv/Scripts/python.exe' }
$wheels = if ($IsLinux) { 'linux311' } else { 'win311' }
$demo = Join-Path $PSScriptRoot 'Demo'
$cli = if ($PythonExe) { $PythonExe } elseif ($IsLinux) { 'python3.11' } else { 'py.exe' }
$flags = if ($PythonExe -or $IsLinux) { @() } else { @('-3.11') }
function Invoke-LabTool([string]$File,[string[]]$Parameters) {
    & $File @Parameters
    if ($LASTEXITCODE -ne 0) { throw "Tool failed (exit $LASTEXITCODE). See the previous diagnostic." }
}
function Test-LabPlatform {
    return ($IsWindows -and [Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -eq 'X64' -and [Environment]::Is64BitProcess)
}
function Get-LabManifestHash {
    $manifest = Join-Path $PSScriptRoot 'SHA256SUMS.txt'
    if (!(Test-Path -LiteralPath $manifest -PathType Leaf)) {
        throw 'Build the ZIP with stand/build.py and extract it first. See docs/stand.md.'
    }
    return (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash
}
function Test-LabFiles {
    $manifest = Join-Path $PSScriptRoot 'SHA256SUMS.txt'
    $rows = @(Get-Content -LiteralPath $manifest -Encoding utf8)
    if ($rows.Count -ne 29) { throw 'Incomplete manifest' }
    foreach ($dir in 'Payload','Payload/nuget','Payload/win311','Payload/linux311') {
        $item = Get-Item -LiteralPath (Join-Path $PSScriptRoot $dir) -Force
        if (!$item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Expected a local package directory'
        }
    }
    $seen = @{}
    foreach ($row in $rows) {
        if ($row -cnotmatch '^([a-f0-9]{64})  ([a-zA-Z0-9_./-]+)$') { throw 'Invalid manifest' }
        $sha = $Matches[1]
        $name = $Matches[2]
        if ($name.StartsWith('/') -or $name.Contains('..') -or $seen.ContainsKey($name)) { throw 'Invalid path' }
        $seen[$name] = $true
        $file = Join-Path $PSScriptRoot $name
        if (((Get-Item -LiteralPath $file -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $sha) { throw "Changed file $name" }
    }
    $items = @(Get-ChildItem -LiteralPath $payload -Force -Recurse)
    if (@($items | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }).Count) { throw 'Linked package' }
    $inventory = @($items | Where-Object { !$_.PSIsContainer })
    if ($inventory.Count -ne 25) { throw 'Expected one bundle, 10 wheels and 14 NuGet packages.' }
    foreach ($item in $inventory) {
        $relative = [IO.Path]::GetRelativePath($PSScriptRoot,$item.FullName).Replace('\','/')
        if (!$seen.ContainsKey($relative)) { throw 'Unlisted package' }
    }
    foreach ($required in 'Stand.ps1','New-Databases.sql','START.html','REVISION.txt','Payload/main.bundle') {
        if (!$seen.ContainsKey($required)) { throw 'Incomplete kit' }
    }
    if ((Get-LabManifestHash) -cne $manifestHash) { throw 'Manifest changed during verification.' }
}
function Test-LabBasePython {
    try {
        $value = & $cli @flags -I -B -c "import sys,struct,platform;print(sys.version_info[:2]==(3,11) and sys.implementation.name=='cpython' and struct.calcsize('P')==8 and platform.machine().lower() in ('amd64','x86_64'))" 2>$null
        return ($LASTEXITCODE -eq 0 -and "$value" -ceq 'True')
    } catch { return $false }
}
function Get-LabFacts {
    $info = [ordered]@{
        WindowsX64 = Test-LabPlatform
        LinuxX64 = $unixLab
        PowerShell = $PSVersionTable.PSVersion.ToString()
        Git = [bool](Get-Command git -CommandType Application -ErrorAction SilentlyContinue)
        Python311x64 = Test-LabBasePython
        DotNet10SDK = $false
        AspNet10 = $false
        Psql17 = $false
        PostgreSQLPort5433 = 'UNKNOWN'
        PanelPortsFree = 'UNKNOWN'
        Novosibirsk = $false
        TaskScheduler = $false
        TaskHistory = 'UNKNOWN'
        WindowsPowerShell = $false
        NativeNTFS = $false
        ReleasePresent = Test-Path -LiteralPath (Join-Path $lab 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll') -PathType Leaf
        Accepted = $false
    }
    try {
        $info.DotNet10SDK = [bool](@(& dotnet --list-sdks 2>$null) -match '^10\.')
        $info.AspNet10 = [bool](@(& dotnet --list-runtimes 2>$null) -match '^Microsoft.AspNetCore.App 10\.')
    } catch {}
    if ($IsWindows) {
        $psql = Join-Path $env:ProgramFiles 'PostgreSQL/17/bin/psql.exe'
        if (!(Test-Path -LiteralPath $psql -PathType Leaf)) { $psql = 'psql.exe' }
        try { $info.Psql17 = [bool]((& $psql --version 2>$null) -match '17\.') } catch {}
        try {
            $bindings = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            $v4 = @($bindings | Where-Object { $_.Address.ToString() -in '0.0.0.0','127.0.0.1','::' } | ForEach-Object Port)
            $info.PostgreSQLPort5433 = if (5433 -in $v4) { 'LISTENER_ONLY' } else { 'ABSENT' }
            $info.PanelPortsFree = (5188 -notin $v4 -and 5189 -notin $v4)
        } catch {}
        try { $info.Novosibirsk = (Get-TimeZone).Id -eq 'N. Central Asia Standard Time' } catch {}
        try {
            $info.TaskScheduler = ((Get-Service -Name Schedule).Status -eq 'Running' -and
                [bool](Get-Module -ListAvailable ScheduledTasks))
        } catch {}
        try {
            $channel = Get-WinEvent -ListLog 'Microsoft-Windows-TaskScheduler/Operational'
            $info.TaskHistory = if ($channel.IsEnabled) { 'ENABLED' } else { 'DISABLED' }
        } catch {}
        $info.WindowsPowerShell = Test-Path -LiteralPath (Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe')
        try {
            $disk = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($PSScriptRoot))
            $info.NativeNTFS = ($disk.DriveType -eq 'Fixed' -and $disk.DriveFormat -eq 'NTFS')
        } catch {}
    }
    if ($IsLinux) {
        try { $info.Psql17 = [bool]((& psql --version 2>$null) -match '17\.') } catch {}
        $info.TaskHistory = 'WINDOWS_ONLY'
    }
    return $info
}
function Assert-LabSource {
    $actual = Invoke-LabTool git @('-C',$lab,'rev-parse','HEAD')
    if ($actual -cne $commit) { throw 'Wrong Git revision.' }
    $dirty = Invoke-LabTool git @('-C',$lab,'status','--porcelain','--untracked-files=normal')
    if ($dirty) { throw 'The checkout has local changes. Use a clean installation.' }
}
function Assert-LabUnchanged {
    # Keep the original manifest pinned even if a package and its checksum both change.
    Test-LabFiles
    Assert-LabSource
}
function Assert-LabRoadmap($State) {
    # This command reads the index only. It must not claim tests ran or gates closed.
    if ($State -is [array] -or $State.schema -cne 'roadmap-v1' -or $State.status -cne 'NOT_RUN' -or
        $State.accepted -isnot [bool] -or $State.accepted -or $State.tasks.Count -ne 48 -or
        $State.counts.NOT_RUN -isnot [long] -or $State.counts.NOT_RUN -ne 48 -or
        $State.external -isnot [long]) { throw 'Unexpected roadmap' }
    $external = 0
    for ($i = 0; $i -lt 48; $i++) {
        $task = $State.tasks[$i]
        if ($task.id -cne ('L{0:D2}' -f ($i + 1)) -or $task.result.status -cne 'NOT_RUN') {
            throw 'Unexpected roadmap'
        }
        if ($null -ne $task.requires) { $external++ }
    }
    if ($State.external -ne $external) { throw 'Unexpected roadmap' }
}
function Confirm-LabControl {
    $control = Invoke-LabTool $py @('-I','-B','checks/offline_control.py') | ConvertFrom-Json
    if ($control.status -ne 'CONTROL_VERIFIED' -or $control.runs -ne 32 -or $control.bars_verified -ne 38400) { throw 'Unexpected baseline' }
    $state = Invoke-LabTool $py @('-I','-B','checks/roadmap.py') | ConvertFrom-Json -NoEnumerate
    Assert-LabRoadmap $state
    foreach ($name in 'Data','Web','Lean') {
        if (!(Test-Path -LiteralPath "apps/StrategyLab.$name/bin/Release/net10.0/StrategyLab.$name.dll" -PathType Leaf)) { throw 'Release assembly missing' }
    }
    Assert-LabUnchanged
    [ordered]@{status='CONTROL_VERIFIED';commit=$commit;runs=32;bars=38400;external=$state.external;accepted=$false} | ConvertTo-Json -Compress
}
if ($Action -eq 'Check') { Get-LabFacts | ConvertTo-Json; return }
$manifestHash = Get-LabManifestHash
Test-LabFiles
$commit = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'REVISION.txt') -Raw -Encoding ascii).Trim()
if ($commit -cnotmatch '^[a-f0-9]{40}$') { throw 'Invalid Git revision' }
if ($Action -eq 'Files') { Write-Output 'FILES_VERIFIED'; return }
if (!(Test-LabPlatform) -and !$unixLab) { throw 'Windows x64 or Linux x86-64 is required.' }
if ($Action -eq 'Registry' -and !$IsWindows) { throw 'DPAPI is Windows-only. See START.html for Linux.' }
if ($Action -eq 'Install') {
    if (Test-Path -LiteralPath $lab) { throw 'Lab already exists. Use Verify or a new directory.' }
    $facts = Get-LabFacts
    if ($IsWindows -and !$facts.NativeNTFS) { throw 'Use a local fixed NTFS drive.' }
    foreach ($key in 'Python311x64','Git','DotNet10SDK','AspNet10') {
        if (!$facts[$key]) { throw "Missing prerequisite $key" }
    }
    Invoke-LabTool git @('clone','--quiet','--branch','main','--single-branch','--config','core.autocrlf=false',(Join-Path $payload 'main.bundle'),$lab)
}
Assert-LabSource
$oldPackages = $env:NUGET_PACKAGES
Push-Location -LiteralPath $lab
try {
    if ($Action -eq 'Install') {
        $venvArgs = @('-I','-m','venv','.venv')
        if (!$PythonExe -and $IsWindows) { $venvArgs = @('-3.11') + $venvArgs }
        Invoke-LabTool $cli $venvArgs
        Invoke-LabTool $py @('-I','-m','pip','--isolated','--disable-pip-version-check','install','--no-index','--require-hashes','--only-binary=:all:','--find-links',(Join-Path $payload $wheels),'-r',"checks/requirements-control-$wheels.txt")
        Invoke-LabTool $py @('-I','-m','pip','check')
        $env:NUGET_PACKAGES = Join-Path $lab '.nuget/packages'
        Invoke-LabTool dotnet @('restore','StrategyLab.slnx','--locked-mode','--source',(Join-Path $payload 'nuget'))
        Invoke-LabTool dotnet @('build','StrategyLab.slnx','-c','Release','--no-restore')
        Assert-LabSource
    }
    if ($Action -in 'Install','Verify') { Confirm-LabControl; return }
    if ($Action -eq 'Demo') {
        if (Test-Path -LiteralPath $demo) { throw 'Demo already exists. Keep it unchanged.' }
        $exercise = Join-Path $PSScriptRoot ('Rehearsal-' + [guid]::NewGuid().ToString('N'))
        $archive = "$exercise.zip"
        $native = Invoke-LabTool pwsh @('-NoProfile','-NonInteractive','-File','checks/demo_acceptance.ps1','-Python',$py,'-Destination',$exercise) | ConvertFrom-Json
        if ($native.status -ne 'DEMO_ACCEPTANCE_VERIFIED' -or $native.calendarDays -ne 0 -or $native.decision -ne 'NO_CANDIDATE' -or $native.accepted) { throw 'Demo creation failed' }
        $pin = $native.controlsSha256
        $packed = Invoke-LabTool $py @('-I','-B','checks/demo_kit.py','pack','--root',$exercise,'--sha256',$pin,'--output',$archive) | ConvertFrom-Json
        if ($packed.status -ne 'DEMO_KIT_CREATED' -or $packed.holdoutRead -or $packed.disclosureAuthorized -or (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $packed.zipSha256) { throw 'ZIP mismatch' }
        Invoke-LabTool $py @('-I','-B','-m','zipfile','-e',$archive,$demo)
        $proof = Invoke-LabTool $py @('-I','-B','checks/demo_kit.py','verify','--root',$demo,'--sha256',$pin) | ConvertFrom-Json
        if ($proof.status -ne 'DEMO_KIT_VERIFIED' -or $proof.holdoutRead -or $proof.disclosureAuthorized -or $proof.calendarDays -ne 0 -or $proof.accepted -or $proof.files -ne $packed.files -or $proof.verifiedRows -ne 4386 -or $proof.manifestSha256 -ne $native.manifestSha256) { throw 'Unexpected DEMO result' }
        Assert-LabUnchanged
        $proof | Select-Object status,files,verifiedRows,decision,holdoutRead,accepted,controlsSha256,manifestSha256 | ConvertTo-Json -Compress
        $packed | Select-Object zipSha256 | ConvertTo-Json -Compress
        return
    }
    if ($Action -eq 'Registry') {
        $folder = Join-Path $PSScriptRoot ('Receipts-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $folder | Out-Null
        $review = @('-I','-B','checks/registry_evidence.py','review')
        $receipts = foreach ($db in 'test','dev') {
            $output = Join-Path $folder $db
            $proof = Invoke-LabTool $py @('-I','-B','checks/registry_evidence.py','check','--windows-dpapi',$db,'--output',$output) | ConvertFrom-Json
            if ($proof.status -ne 'REGISTRY_OK' -or $proof.sha256 -cnotmatch '^[a-f0-9]{64}$') { throw 'Registry check failed' }
            $proof | Select-Object status,database,serverVersionNum,sha256 | ConvertTo-Json -Compress
            $review += @("--$db",$output,"--$db-sha256",$proof.sha256)
        }
        $checked = Invoke-LabTool $py $review | ConvertFrom-Json
        if ($checked.status -ne 'REGISTRY_EVIDENCE_CHECKED') { throw 'Missing confirmation' }
        Assert-LabUnchanged
        $receipts
        $checked | Select-Object status,comparison,drill,accepted | ConvertTo-Json -Compress
    }
} finally {
    $env:NUGET_PACKAGES = $oldPackages
    Pop-Location
}
