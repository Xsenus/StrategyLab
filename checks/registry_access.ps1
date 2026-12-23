# Windows operator probe. Only the child process receives this database's password.
param([switch] $TestDatabase)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$database = if ($TestDatabase) { 'strategylab_test' } else { 'strategylab_dev' }
$secret = Join-Path $root "$database.dpapi"
$dll = Join-Path $root 'apps/StrategyLab.Web/bin/Release/net10.0/StrategyLab.Web.dll'
if (!(Test-Path -LiteralPath $dll -PathType Leaf) -or !(Test-Path -LiteralPath $secret -PathType Leaf)) {
    [Console]::Error.WriteLine('REGISTRY_CHECK_CONFIGURATION')
    exit 2
}
$info = [Diagnostics.ProcessStartInfo]::new()
$info.FileName = (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
$info.Arguments = '"' + $dll + '" --check-registry'
$info.WorkingDirectory = $root
$info.UseShellExecute = $false
$info.CreateNoWindow = $true
$info.EnvironmentVariables['STRATEGYLAB_DATABASE'] = $database
try {
    $password = ConvertTo-SecureString (Get-Content -Raw -LiteralPath $secret).Trim()
    $info.EnvironmentVariables['STRATEGYLAB_PASSWORD'] = [Net.NetworkCredential]::new('', $password).Password
    $child = [Diagnostics.Process]::Start($info)
    $child.WaitForExit()
    exit $child.ExitCode
} catch {
    [Console]::Error.WriteLine('REGISTRY_CHECK_CONFIGURATION')
    exit 2
} finally {
    $info.EnvironmentVariables.Remove('STRATEGYLAB_PASSWORD')
    if ($password) { $password.Dispose() }
    if ($child) { $child.Dispose() }
}
