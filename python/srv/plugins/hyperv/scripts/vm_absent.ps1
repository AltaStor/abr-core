# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

$id = Get-AbrGuid $AbrArgs.vm_id 'VM id'
$null = Get-VMHost -ErrorAction Stop
$nodes = @()
$roles = @()
if (Get-Service ClusSvc -ErrorAction SilentlyContinue) {
    if (-not (Get-Command Get-ClusterNode -ErrorAction SilentlyContinue)) {
        throw "$env:COMPUTERNAME runs the cluster service but has no FailoverClusters PowerShell module to list the cluster nodes"
    }
    $nodes = @(Get-ClusterNode -ErrorAction Stop | ForEach-Object { [string]$_.Name })
    $roles = @(Get-ClusterResource -ErrorAction Stop |
        Where-Object { $_.ResourceType -eq 'Virtual Machine' } |
        Get-ClusterParameter -Name VmID -ErrorAction Stop |
        ForEach-Object { ([string]$_.Value).Trim('{}').ToLower() })
}
$absent = $false
try {
    $null = Get-VM -Id $id -ErrorAction Stop
} catch {
    if ([string]$_.CategoryInfo.Category -ne 'ObjectNotFound') { throw }
    $absent = $roles -notcontains $id.ToLower()
}
[pscustomobject]@{
    absent = $absent
    computer = $env:COMPUTERNAME
    cluster_nodes = $nodes
}
