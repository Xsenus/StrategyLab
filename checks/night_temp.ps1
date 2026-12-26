# Windows only. Check the same explicit drive path as the queue worker.
# Never ask GetTempPath to resolve it or test writability by creating files.
function Get-LabNightTempValue {
    param([ValidateSet('TMP','TEMP')][string] $Name, [switch] $Saved)
    if (!$Saved) { return [Environment]::GetEnvironmentVariable($Name) }
    $value = [Environment]::GetEnvironmentVariable($Name, 'User')
    if ($null -eq $value) { $value = [Environment]::GetEnvironmentVariable($Name, 'Machine') }
    return $value
}

function Test-LabNightTemp {
    param([switch] $Saved)
    $value = Get-LabNightTempValue TMP -Saved:$Saved
    if ([string]::IsNullOrEmpty($value)) { $value = Get-LabNightTempValue TEMP -Saved:$Saved }
    # The parent can stall creating redirected pipes before the child starts.
    return ($value -cmatch '\A[A-Za-z]:[\\/]' -and $value.Length -le 260 -and
            [IO.Directory]::Exists($value))
}
