# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# The VLAN of a network adapter and the settings that protect, limit or speed up its traffic: how a backup reads them
# and how a restore sets back those that differ.

# The name of a setting in a restore point, how it is read, the parameter that sets it and what a session calls it.
$AbrAdapterSettings = @(
    @('mac_spoofing', { $_.MacAddressSpoofing }, 'MacAddressSpoofing', 'MAC address spoofing'),
    @('dhcp_guard', { $_.DhcpGuard }, 'DhcpGuard', 'DHCP guard'),
    @('router_guard', { $_.RouterGuard }, 'RouterGuard', 'router advertisement guard'),
    @('port_mirroring', { $_.PortMirroringMode }, 'PortMirroring', 'port mirroring'),
    @('ieee_priority_tag', { $_.IeeePriorityTag }, 'IeeePriorityTag', 'IEEE priority tagging'),
    @('allow_teaming', { $_.AllowTeaming }, 'AllowTeaming', 'NIC teaming in the guest'),
    @('device_naming', { $_.DeviceNaming }, 'DeviceNaming', 'device naming'),
    @('storm_limit', { $_.StormLimit }, 'StormLimit', 'broadcast storm limit'),
    @('dynamic_ip_limit', { $_.DynamicIPAddressLimit }, 'DynamicIPAddressLimit', 'dynamic IP address limit'),
    @('maximum_bandwidth', { [int64]$_.BandwidthSetting.MaximumBandwidth }, 'MaximumBandwidth', 'maximum bandwidth'),
    @('minimum_bandwidth', { [int64]$_.BandwidthSetting.MinimumBandwidthAbsolute }, 'MinimumBandwidthAbsolute',
        'minimum bandwidth'),
    @('bandwidth_weight', { [int64]$_.BandwidthSetting.MinimumBandwidthWeight }, 'MinimumBandwidthWeight',
        'bandwidth weight'),
    @('vmq_weight', { $_.VmqWeight }, 'VmqWeight', 'virtual machine queue weight'),
    @('iov_weight', { $_.IovWeight }, 'IovWeight', 'SR-IOV weight'),
    @('ipsec_offload_limit', { $_.IPsecOffloadMaxSA }, 'IPsecOffloadMaximumSecurityAssociation', 'IPsec offload limit'),
    @('not_monitored_in_cluster', { if ($null -ne $_.ClusterMonitored) { -not $_.ClusterMonitored } },
        'NotMonitoredInCluster', 'protected network off')
)

function Get-AbrAdapterSettings($adapter) {
    $values = [ordered]@{}
    foreach ($row in $AbrAdapterSettings) {
        $value = $adapter | ForEach-Object $row[1]
        if ($null -ne $value) { $values[$row[0]] = [string]$value }
    }
    [pscustomobject]$values
}

# Sets what differs from the wanted settings, one by one, so that a setting this host refuses keeps none of the others.
function Set-AbrAdapterSettings($adapter, $wanted) {
    $changed = @()
    $failed = @()
    foreach ($row in $AbrAdapterSettings) {
        $want = $wanted.($row[0])
        if ($null -eq $want) { continue }
        $have = [string]($adapter | ForEach-Object $row[1])
        if ($have -eq [string]$want) { continue }
        $set = @{ VMNetworkAdapter = $adapter; ErrorAction = 'Stop' }
        $set[$row[2]] = if ($want -in 'True', 'False') { $want -eq 'True' } else { $want }
        try {
            Set-VMNetworkAdapter @set
            $changed += [pscustomobject]@{ setting = $row[3]; before = $have; after = [string]$want }
        } catch {
            $reason = ($_.Exception.Message -replace '\s+', ' ').Trim()
            $failed += [pscustomobject]@{ setting = $row[3]; after = [string]$want; reason = $reason }
        }
    }
    [pscustomobject]@{ changed = @($changed); failed = @($failed) }
}

function Get-AbrVlan($adapter) {
    $vlan = Get-VMNetworkAdapterVlan -VMNetworkAdapter $adapter -ErrorAction SilentlyContinue
    if (-not $vlan) { return }
    $mode = [string]$vlan.OperationMode
    if ($mode -eq 'Private') { $mode = [string]$vlan.PrivateVlanMode }
    switch ($mode) {
        'Access' { [pscustomobject]@{ mode = $mode; id = [int]$vlan.AccessVlanId } }
        'Trunk' {
            [pscustomobject]@{
                mode = $mode; native_id = [int]$vlan.NativeVlanId; allowed = [string]$vlan.AllowedVlanIdListString
            }
        }
        'Promiscuous' {
            [pscustomobject]@{
                mode = $mode; primary_id = [int]$vlan.PrimaryVlanId
                secondary = [string]$vlan.SecondaryVlanIdListString
            }
        }
        { $_ -in 'Isolated', 'Community' } {
            [pscustomobject]@{
                mode = $mode; primary_id = [int]$vlan.PrimaryVlanId; secondary = [string]$vlan.SecondaryVlanId
            }
        }
        default { [pscustomobject]@{ mode = $mode } }
    }
}

function Test-AbrSameVlan($one, $other) {
    $keys = @($one, $other | ForEach-Object {
        "$($_.mode)|$([int]$_.id)|$([int]$_.native_id)|$($_.allowed)|$([int]$_.primary_id)|$($_.secondary)"
    })
    $keys.Count -eq 2 -and $keys[0] -eq $keys[1]
}

# Gives an adapter its VLAN; returns the one it had when that was another.
function Set-AbrVlan($adapter, $wanted) {
    $before = Get-AbrVlan $adapter
    if (Test-AbrSameVlan $before $wanted) { return }
    $set = @{ VMNetworkAdapter = $adapter; ErrorAction = 'Stop' }
    switch ([string]$wanted.mode) {
        'Untagged' { $set.Untagged = $true }
        'Access' { $set.Access = $true; $set.VlanId = [int]$wanted.id }
        'Trunk' {
            $set.Trunk = $true; $set.NativeVlanId = [int]$wanted.native_id
            $set.AllowedVlanIdList = [string]$wanted.allowed
        }
        'Promiscuous' {
            $set.Promiscuous = $true; $set.PrimaryVlanId = [int]$wanted.primary_id
            $set.SecondaryVlanIdList = [string]$wanted.secondary
        }
        { $_ -in 'Isolated', 'Community' } {
            $set[$_] = $true; $set.PrimaryVlanId = [int]$wanted.primary_id
            $set.SecondaryVlanId = [int]$wanted.secondary
        }
        default { throw "'$($wanted.mode)' is no VLAN mode of a network adapter" }
    }
    # Values of the old mode would stay beside those of the new one, and a switch refuses the mix. Untagged clears them.
    if ($before.mode -and $before.mode -ne 'Untagged' -and $set.Untagged -ne $true) {
        Set-VMNetworkAdapterVlan -VMNetworkAdapter $adapter -Untagged -ErrorAction Stop
    }
    Set-VMNetworkAdapterVlan @set
    $before
}
