# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

$vm = Get-AbrVm $AbrArgs.vm_id
$known = @{}
foreach ($checkpoint in @(Get-VMSnapshot -VM $vm)) {
    $known[$checkpoint.Id.ToString()] = $true
    $complete = $null -ne $checkpoint.HardDrives
    $files = New-Object System.Collections.ArrayList
    foreach ($drive in @($checkpoint.HardDrives)) {
        $path = [string]$drive.Path
        if (-not $path) { continue }
        try {
            foreach ($layer in (Get-AbrDiskChain $path)) { [void]$files.Add([string]$layer.path) }
        } catch {
            [void]$files.Add($path)
            $complete = $false
        }
    }
    [pscustomobject]@{
        id = $checkpoint.Id.ToString(); name = [string]$checkpoint.Name
        recovery = [string]$checkpoint.SnapshotType -eq 'Recovery'; files = @($files); files_known = $complete
    }
}
foreach ($settings in Get-AbrVmCheckpointSettings $vm) {
    $id = ([string]$settings.InstanceID) -replace '^Microsoft:', ''
    if ($known.ContainsKey($id.ToLowerInvariant())) { continue }
    [pscustomobject]@{
        id = $id; name = [string]$settings.ElementName
        recovery = [string]$settings.VirtualSystemType -eq 'Microsoft:Hyper-V:Snapshot:Recovery'; files = @(); files_known = $false
    }
}
