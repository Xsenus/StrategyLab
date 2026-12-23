# No scheduler calls. Only retain what is needed to verify the launcher.
function ConvertTo-LabNightHistory {
    param($Records, [string]$Name, [string]$Exe)
    $events = @()
    $processes = @()
    foreach ($item in $Records) {
        $data = ([xml]$item.ToXml()).Event.EventData.Data
        if (($data | Where-Object Name -EQ TaskName).'#text' -ne "\$Name") { continue }
        $time = $item.TimeCreated.ToUniversalTime().ToString('o')
        if ($item.Id -eq 129) {
            $activity = if ($item.ActivityId -and $item.ActivityId -ne [guid]::Empty) {
                $item.ActivityId.ToString('D')
            }
            $processes += @{record=$item.RecordId; time=$time; activity=$activity
                pid=[uint32]($data | Where-Object Name -EQ ProcessID).'#text'
                launcher=(($data | Where-Object Name -EQ Path).'#text' -eq $Exe)}
        } else {
            $instance = [guid]($data | Where-Object Name -EQ InstanceId).'#text'
            if ($instance -eq [guid]::Empty) { throw 'Empty instance' }
            $events += @{id=$item.Id; record=$item.RecordId; time=$time; instance=$instance.ToString('D')}
        }
    }
    return @{events=$events; processes=$processes}
}
