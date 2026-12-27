# Internal child of registry_evidence.py. Preserve the archive bytes on stdin.
#Requires -Version 7.2
param(
    [Parameter(Mandatory)][ValidateSet('strategylab_dev','strategylab_test')][string] $Database,
    [Parameter(Mandatory)][ValidateSet('before','check','drill')][string] $Operation
)
$ErrorActionPreference = 'Stop'
$info = [Diagnostics.ProcessStartInfo]::new()
$child = $password = $null
try {
    if (!$IsWindows -or ($Database -ne 'strategylab_test' -and $Operation -ne 'check')) {
        throw 'Unsupported configuration'
    }
    $root = Split-Path -Parent $PSScriptRoot
    $secret = Join-Path $root "$Database.dpapi"
    $dll = Join-Path $root 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll'
    foreach ($path in ($secret, $dll)) {
        $attributes = [IO.File]::GetAttributes($path)
        if ($attributes -band ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) {
            throw 'Invalid file'
        }
    }
    $info.FileName = (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($arg in ($dll, '--registry-evidence', $Operation)) { $info.ArgumentList.Add($arg) }
    $info.Environment.Clear()
    foreach ($name in ('PATH', 'SystemRoot', 'WINDIR', 'TMP', 'TEMP', 'DOTNET_ROOT', 'DOTNET_ROOT_X64')) {
        $value = [Environment]::GetEnvironmentVariable($name)
        if ($value) { $info.Environment[$name] = $value }
    }
    $info.Environment['STRATEGYLAB_DATABASE'] = $Database
    try {
        $password = ConvertTo-SecureString ([IO.File]::ReadAllText($secret).Trim())
        $info.Environment['STRATEGYLAB_PASSWORD'] = [Net.NetworkCredential]::new('', $password).Password
        $child = [Diagnostics.Process]::Start($info)
    } finally {
        $info.Environment.Clear()
        if ($password) { $password.Dispose() }
        $password = $null
    }
    try {
        if ($Operation -eq 'drill') {
            [Console]::OpenStandardInput().CopyTo($child.StandardInput.BaseStream)
        }
    } finally {
        $child.StandardInput.Close()
    }
    if (!$child.WaitForExit(75000)) {
        $child.Kill($true)
        throw 'Timed out'
    }
    exit $child.ExitCode
} catch {
    [Console]::Error.WriteLine('REGISTRY_DPAPI')
    exit 2
} finally {
    if ($child) { $child.Dispose() }
}
