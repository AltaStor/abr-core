# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Point each drive at another file; report what it pointed at before, so the
# caller can put it back.
$vm = Get-AbrVm $AbrArgs.vm_id
$behind = $false
$failed = New-Object System.Collections.ArrayList
$rows = @(foreach ($disk in @($AbrArgs.disks)) {
    $type = [string]$disk.controller_type
    $number = [int]$disk.controller_number
    $location = [int]$disk.controller_location
    $wanted = [string]$disk.path
    if ($type -eq 'SCSI') {
        while (@(Get-VMScsiController -VM $vm).Count -le $number) { Add-VMScsiController -VM $vm }
    }
    $drive = Get-VMHardDiskDrive -VM $vm -ControllerType $type -ControllerNumber $number -ControllerLocation $location
    $previous = ''
    if ($drive) { $previous = [string]$drive.Path }
    try {
        if (-not $drive) {
            if ($wanted) {
                Add-VMHardDiskDrive -VM $vm -ControllerType $type -ControllerNumber $number -ControllerLocation $location -Path $wanted
            }
        } elseif (-not $wanted) {
            Remove-VMHardDiskDrive -VMHardDiskDrive $drive
        } elseif ($previous -ne $wanted) {
            Set-VMHardDiskDrive -VMHardDiskDrive $drive -Path $wanted
        }
    } catch {
        $reason = [string]$_.Exception.Message
        $changed = $false
        if ($reason -match 'Update-ClusterVirtualMachineConfiguration') {
            $drive = Get-VMHardDiskDrive -VM (Get-AbrVm $AbrArgs.vm_id) -ControllerType $type -ControllerNumber $number -ControllerLocation $location
            $current = ''
            if ($drive) { $current = [string]$drive.Path }
            $changed = $current -eq $wanted
        }
        if ($changed) {
            $behind = $true
        } elseif ($AbrArgs.every_disk) {
            [void]$failed.Add("$type$($number):$location to ${wanted}: $reason")
            continue
        } else {
            throw
        }
    }
    [pscustomobject]@{
        slot = "$type$($number):$location"
        controller_type = $type; controller_number = $number; controller_location = $location
        previous_path = $previous; path = $wanted; cluster_error = ''
    }
})
if ($behind) {
    try {
        Update-ClusterVirtualMachineConfiguration -VMId $vm.Id | Out-Null
    } catch {
        foreach ($row in $rows) { $row.cluster_error = [string]$_.Exception.Message }
    }
}
if ($failed.Count) { throw ($failed -join '; ') }
$rows
