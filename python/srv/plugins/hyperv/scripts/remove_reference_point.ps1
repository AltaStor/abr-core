# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Destroys reference points that earlier backups left; one already gone is not
# an error. The change tracking itself stays on. One row per reference point asked for.
$wanted = @($AbrArgs.reference_point_ids | ForEach-Object { [string]$_ })
$vm = Get-VM -Id (Get-AbrGuid $AbrArgs.vm_id 'VM id') -ErrorAction SilentlyContinue
if (-not $vm) {
    foreach ($id in $wanted) { [pscustomobject]@{ id = $id; removed = $false; reason = 'vm_missing' } }
    return
}
$system = Get-WmiObject -Namespace $AbrNs -Class Msvm_ComputerSystem -Filter "Name='$($vm.Id)'"
$points = @(Get-WmiObject -Namespace $AbrNs -Query (
    "ASSOCIATORS OF {$($system.__PATH)} WHERE ResultClass=Msvm_VirtualSystemReferencePoint"))
$service = Get-WmiObject -Namespace $AbrNs -Class Msvm_VirtualSystemReferencePointService
foreach ($id in $wanted) {
    $point = $points | Where-Object { [string]$_.InstanceID -eq $id } | Select-Object -First 1
    if (-not $point) {
        [pscustomobject]@{ id = $id; removed = $false; reason = 'reference_point_missing' }
        continue
    }
    $in = $service.GetMethodParameters('DestroyReferencePoint')
    $in.AffectedReferencePoint = $point.__PATH
    $null = Wait-AbrWmiJob ($service.InvokeMethod('DestroyReferencePoint', $in, $null)) 'Removing the reference point'
    [pscustomobject]@{ id = $id; removed = $true; reason = '' }
}
