# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# A VM with the hardware the backup recorded and no disks yet; the restore
# attaches them next. Anything that fails part way removes the VM again.
$memory = [int64]$AbrArgs.memory_mb * 1MB
$create = @{
    Name = $AbrArgs.name; Generation = [int16]$AbrArgs.generation; MemoryStartupBytes = $memory; NoVHD = $true
    Path = $AbrArgs.path
}

# The configuration version of the backup, when this host can create it.
# A newer version cannot be undone, and a cluster with nodes of two Windows versions needs the older one.
$version = [string]$AbrArgs.version
$versionKept = $false
if ($version -and (@(Get-VMHostSupportedVersion | ForEach-Object { [string]$_.Version }) -contains $version)) {
    $create.Version = $version
    $versionKept = $true
}
$vm = New-VM @create
$missingMedia = @()
$adapterResults = @()
try {
    Set-VMProcessor -VM $vm -Count ([int64]$AbrArgs.num_cpu)
    if ($AbrArgs.dynamic_memory) {
        $min = [int64]$AbrArgs.memory_minimum_mb * 1MB
        $max = [int64]$AbrArgs.memory_maximum_mb * 1MB
        if ($min -le 0 -or $min -gt $memory) { $min = $memory }
        if ($max -lt $memory) { $max = $memory }
        Set-VMMemory -VM $vm -DynamicMemoryEnabled $true -MinimumBytes $min -MaximumBytes $max
        if ([int]$AbrArgs.memory_buffer -gt 0) { Set-VMMemory -VM $vm -Buffer ([int]$AbrArgs.memory_buffer) }
    }
    if ([int]$AbrArgs.generation -ge 2 -and $null -ne $AbrArgs.secure_boot_enabled) {
        if ($AbrArgs.secure_boot_enabled) {
            if ($AbrArgs.secure_boot_template) {
                Set-VMFirmware -VM $vm -EnableSecureBoot On -SecureBootTemplate $AbrArgs.secure_boot_template
            } else {
                Set-VMFirmware -VM $vm -EnableSecureBoot On
            }
        } else {
            Set-VMFirmware -VM $vm -EnableSecureBoot Off
        }
    }
    if ($AbrArgs.notes) { Set-VM -VM $vm -Notes $AbrArgs.notes }
    while (@(Get-VMScsiController -VM $vm).Count -lt [int]$AbrArgs.scsi_controllers) {
        Add-VMScsiController -VM $vm
    }
    Get-VMNetworkAdapter -VM $vm | Remove-VMNetworkAdapter
    foreach ($adapter in @($AbrArgs.network_adapters)) {
        $add = @{ VM = $vm; Name = $adapter.name; Passthru = $true }
        if ($adapter.switch) { $add.SwitchName = $adapter.switch }
        # Only a generation 1 VM has legacy adapters.
        if ($adapter.legacy -and [int]$AbrArgs.generation -eq 1) { $add.IsLegacy = $true }
        if ($adapter.mac) { $add.StaticMacAddress = [string]$adapter.mac }
        $nic = Add-VMNetworkAdapter @add
        if ($adapter.vlan.mode) { $null = Set-AbrVlan $nic $adapter.vlan }
        $result = Set-AbrAdapterSettings $nic $adapter.settings
        $adapterResults += [pscustomobject]@{ label = $adapter.name; changed = $result.changed; failed = $result.failed }
    }

    # The DVD drives of the backup, in their slots. A new generation 1 VM comes with one of its own,
    # which goes when the backup recorded none there. Media that this host does not have leaves the drive empty.
    if ($null -ne $AbrArgs.dvd_drives) {
        $wanted = @($AbrArgs.dvd_drives)
        $slots = @($wanted | ForEach-Object { [string]$_.slot })
        foreach ($drive in @(Get-VMDvdDrive -VM $vm)) {
            if ($slots -notcontains (Get-AbrDriveSlot $drive)) { Remove-VMDvdDrive -VMDvdDrive $drive }
        }
        foreach ($item in $wanted) {
            $at = @{
                VM = $vm; ControllerNumber = [int]$item.controller_number
                ControllerLocation = [int]$item.controller_location
            }
            $drive = Get-VMDvdDrive @at -ErrorAction SilentlyContinue
            if (-not $drive) { $drive = Add-VMDvdDrive @at -Passthru }
            $media = [string]$item.path
            if ($media -and (Test-Path -LiteralPath $media -PathType Leaf)) {
                Set-VMDvdDrive -VMDvdDrive $drive -Path $media
            } elseif ($media) {
                $missingMedia += [pscustomobject]@{ slot = [string]$item.slot; path = $media }
            }
        }
    }
    $tpm = $false
    if ($AbrArgs.tpm_enabled -and [int]$AbrArgs.generation -ge 2) {
        Set-VMKeyProtector -VM $vm -NewLocalKeyProtector
        Enable-VMTPM -VM $vm
        $tpm = $true
    }
} catch {
    Remove-VM -VM $vm -Force -ErrorAction SilentlyContinue
    throw
}
[pscustomobject]@{
    vm_id = $vm.Id.ToString()
    name = $vm.Name
    path = [string]$vm.ConfigurationLocation
    version = [string]$vm.Version
    version_kept = $versionKept
    missing_media = @($missingMedia)
    adapters = @($adapterResults)
    tpm_enabled = $tpm
}
