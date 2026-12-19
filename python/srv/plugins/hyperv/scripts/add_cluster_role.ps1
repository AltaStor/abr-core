# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Makes a VM highly available: the cluster gets a role for it, which can move it to another node.
# Its configuration and disks have to be on storage that every node reaches.
$vm = Get-AbrVm $AbrArgs.vm_id
$group = Add-ClusterVirtualMachineRole -VMId $vm.Id -ErrorAction Stop
[pscustomobject]@{ group = [string]$group.Name; owner = [string]$group.OwnerNode }
