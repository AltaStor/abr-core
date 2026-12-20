# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

$local = @(Get-CimInstance Win32_Volume -Filter 'DriveType=3' -ErrorAction SilentlyContinue |
    ? { $_.DriveLetter } | % {
    [pscustomobject]@{
        name = "$($_.DriveLetter)"; path = "$($_.DriveLetter)\"
        capacity = $_.Capacity; free = $_.FreeSpace; shared = $false
    }
})

$dnsName = $env:COMPUTERNAME
try { $dnsName = [System.Net.Dns]::GetHostEntry($env:COMPUTERNAME).HostName } catch { }

# The guest OS, checkpoints and network adapters of all VMs come from one CIM query per class: the Hyper-V cmdlets
# take a third of a second for each adapter or checkpoint. Disk drives keep their cmdlets, whose slots jobs choose
# disks by. Settings of a VM itself have the InstanceID "Microsoft:<VM id>\...", those of its checkpoints another id.
$ns = 'root\virtualization\v2'
function Get-AbrCim([string]$Class) {
    return @(Get-CimInstance -Namespace $ns -ClassName $Class -ErrorAction SilentlyContinue)
}
function Add-AbrItem([hashtable]$Map, [string]$Key, $Item) {
    if (-not $Map.ContainsKey($Key)) { $Map[$Key] = [System.Collections.Generic.List[object]]::new() }
    $Map[$Key].Add($Item)
}

$guestOs = @{}
foreach ($component in Get-AbrCim Msvm_KvpExchangeComponent) {
    foreach ($item in @($component.GuestIntrinsicExchangeItems)) {
        try {
            $props = @{}
            foreach ($p in ([xml]$item).INSTANCE.PROPERTY) { $props[$p.NAME] = $p.VALUE }
            if ($props['Name'] -eq 'OSName') { $guestOs[[string]$component.SystemName] = [string]$props['Data']; break }
        } catch { }
    }
}

$checkpointCounts = @{}
$generations = @{}
foreach ($settings in Get-AbrCim Msvm_VirtualSystemSettingData) {
    $type = [string]$settings.VirtualSystemType
    if ($type -like 'Microsoft:Hyper-V:Snapshot:*') {
        $checkpointCounts[[string]$settings.VirtualSystemIdentifier] += 1
    } elseif ($type -eq 'Microsoft:Hyper-V:System:Realized') {
        if ([string]$settings.VirtualSystemSubType -match ':(\d+)$') {
            $generations[[string]$settings.VirtualSystemIdentifier] = [int]$Matches[1]
        }
    }
}
# Processor count and startup memory of each VM; Get-VM reads them VM by VM when they are first asked for.
function Get-AbrQuantities([string]$Class) {
    $quantities = @{}
    foreach ($settings in Get-AbrCim $Class) {
        if ([string]$settings.InstanceID -match '^Microsoft:([0-9A-Fa-f-]{36})\\') {
            $quantities[$Matches[1]] = [int]$settings.VirtualQuantity
        }
    }
    return $quantities
}
$processors = Get-AbrQuantities Msvm_ProcessorSettingData
$memories = Get-AbrQuantities Msvm_MemorySettingData

$switchNames = @{}
foreach ($switch in Get-AbrCim Msvm_VirtualEthernetSwitch) {
    $switchNames[[string]$switch.Name] = [string]$switch.ElementName
}
$connections = @{}
foreach ($port in Get-AbrCim Msvm_EthernetPortAllocationSettingData) {
    $switch = ''
    if ($port.EnabledState -eq 2 -and "$($port.HostResource)" -match ',Name="([^"]+)"') {
        $switch = [string]$switchNames[$Matches[1]]
    }
    $connections[[string]$port.InstanceID] = $switch
}
$guestAddresses = @{}
foreach ($config in Get-AbrCim Msvm_GuestNetworkAdapterConfiguration) {
    $adapterId = [string]$config.InstanceID -replace '^Microsoft:GuestNetwork\\', 'Microsoft:'
    $guestAddresses[$adapterId] = @($config.IPAddresses)
}
$adapters = @{}
foreach ($class in 'Msvm_SyntheticEthernetPortSettingData', 'Msvm_EmulatedEthernetPortSettingData') {
    foreach ($port in Get-AbrCim $class) {
        $id = [string]$port.InstanceID
        if ($id -notmatch '^Microsoft:([0-9A-Fa-f-]{36})\\') { continue }
        Add-AbrItem $adapters $Matches[1] ([pscustomobject]@{
            Id = $id; Name = [string]$port.ElementName; MacAddress = [string]$port.Address
            SwitchName = $(if ($connections["$id\C"]) { [string]$connections["$id\C"] } else { $null })
            DynamicMacAddressEnabled = -not $port.StaticMacAddress
            IPAddresses = @($guestAddresses[$id])
        })
    }
}

$vms = @()
$disks = @()
$nics = @()

foreach ($vm in Get-VM) {
    $id = $vm.Id.ToString()
    $os = [string]$guestOs[$id]
    $cpu = if ($processors.ContainsKey($id)) { $processors[$id] } else { [int]$vm.ProcessorCount }
    $memory = if ($memories.ContainsKey($id)) { $memories[$id] } else { [int]($vm.MemoryStartup / 1MB) }
    $generation = if ($generations.ContainsKey($id)) { $generations[$id] } else { [int]$vm.Generation }
    $checkpoints = [int]$checkpointCounts[$id]
    $vmAdapters = @(if ($adapters.ContainsKey($id)) { $adapters[$id].ToArray() })
    $addresses = @($vmAdapters | % { $_.IPAddresses } | ? { $_ } | % { [string]$_ })

    $vms += [pscustomobject]@{
        vm_id = $vm.Id.ToString(); name = $vm.Name; power_state = [string]$vm.State
        num_cpu = $cpu; memory_mb = $memory
        generation = $generation; guest_os = $os; version = [string]$vm.Version
        checkpoints = [int]$checkpoints; ip_addresses = $addresses
        config_path = [string]$vm.ConfigurationLocation
        checkpoint_path = [string]$vm.SnapshotFileLocation
    }

    foreach ($d in Get-VMHardDiskDrive -VM $vm) {
        $info = $null
        try { $info = Get-VHD -Path $d.Path -ErrorAction SilentlyContinue } catch { }
        $disks += [pscustomobject]@{
            vm_id = $vm.Id.ToString(); path = $d.Path
            name = [System.IO.Path]::GetFileName($d.Path)
            controller = "$($d.ControllerType)$($d.ControllerNumber):$($d.ControllerLocation)"
            capacity_bytes = if ($info) { [int64]$info.Size } else { 0 }
            file_bytes = if ($info) { [int64]$info.FileSize } else { 0 }
            format = if ($info) { [string]$info.VhdFormat } else { '' }
            disk_type = if ($info) { [string]$info.VhdType } else { '' }
            identifier = if ($info) { [string]$info.DiskIdentifier } else { '' }
            parent_path = if ($info) { [string]$info.ParentPath } else { '' }
        }
    }

    foreach ($n in $vmAdapters) {
        $nics += [pscustomobject]@{
            vm_id = $vm.Id.ToString(); id = $n.Id; name = $n.Name
            mac = $n.MacAddress; network = $n.SwitchName; connected = [bool]$n.SwitchName
            dynamic_mac = [bool]$n.DynamicMacAddressEnabled
        }
    }
}

[pscustomobject]@{
    host = [pscustomobject]@{
        name = $env:COMPUTERNAME
        dns_name = $dnsName
        version = (Get-CimInstance Win32_OperatingSystem).Caption
        stores = $local
        networks = @(Get-VMSwitch -ErrorAction SilentlyContinue | % { $_.Name })
    }
    vms = $vms
    disks = $disks
    nics = $nics
}
