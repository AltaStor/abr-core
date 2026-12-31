# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

$vm = Get-AbrVm $AbrArgs.vm_id
$name = [string]$AbrArgs.name

function Get-AbrReplicaDiskPaths($Vm) {
    @(Get-VMHardDiskDrive -VM $Vm | ForEach-Object { [string]$_.Path })
}

# The disk files of a VM and all their parents.
function Get-AbrReplicaDiskFiles($Vm) {
    $files = [ordered]@{}
    foreach ($path in Get-AbrReplicaDiskPaths $Vm) {
        while ($path -and -not $files.Contains($path.ToLowerInvariant())) {
            $files[$path.ToLowerInvariant()] = $path
            $path = try { [string](Get-VHD -Path $path -ErrorAction Stop).ParentPath } catch { '' }
        }
    }
    @($files.Values)
}

# An attached disk cannot be opened alone, and neither can its parents.
function Test-AbrFileInUse([string]$Path) {
    try {
        [System.IO.File]::Open($Path, 'Open', 'Read', 'None').Close()
        return $false
    } catch {
        return @(0x80070020, 0x80070021) -contains $_.Exception.GetBaseException().HResult
    }
}

function Wait-AbrReplicaDisks($Vm, [string]$Extension, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ($true) {
        $current = Get-VM -Id $Vm.Id
        $paths = Get-AbrReplicaDiskPaths $current
        $matching = @($paths | Where-Object { $_.ToLowerInvariant().EndsWith($Extension) })
        if ($paths.Count -gt 0 -and $matching.Count -eq $paths.Count) { return $paths }
        if ((Get-Date) -gt $deadline) {
            throw "Hyper-V did not finish switching the disks of $($Vm.Name) within $Seconds s: $($paths -join ', '), status $($current.Status)"
        }
        Start-Sleep -Milliseconds 500
    }
}

$checkpoint = if ($name) { Get-VMSnapshot -VM $vm -Name $name -ErrorAction SilentlyContinue | Select-Object -First 1 }
switch ([string]$AbrArgs.action) {
    'look' {
        $merging = ([string]$vm.Status).ToLowerInvariant().Contains('merg')
        [pscustomobject]@{
            action = 'look'
            disks = @(Get-AbrReplicaDiskPaths $vm)
            checkpoints = @(Get-VMSnapshot -VM $vm -ErrorAction SilentlyContinue | ForEach-Object { [string]$_.Name })
            merging = $merging
            in_use = @(if (-not $merging) { Get-AbrReplicaDiskFiles $vm | Where-Object { Test-AbrFileInUse $_ } })
        }
    }
    'create' {
        if ($checkpoint) { throw "Checkpoint $name already exists on $($vm.Name)" }
        Checkpoint-VM -VM $vm -SnapshotName $name
        [pscustomobject]@{ action = 'create'; name = $name; disks = @(Wait-AbrReplicaDisks $vm '.avhdx' 60) }
    }
    # Hyper-V merges the disks after these return. A checkpoint that is gone was removed by a call whose answer got lost.
    'revert' {
        if ($checkpoint) {
            Restore-VMSnapshot -VMSnapshot $checkpoint -Confirm:$false
            Remove-VMSnapshot -VMSnapshot $checkpoint
        }
        [pscustomobject]@{ action = 'revert'; name = $name }
    }
    'remove' {
        if ($checkpoint) { Remove-VMSnapshot -VMSnapshot $checkpoint }
        [pscustomobject]@{ action = 'remove'; name = $name }
    }
    # Hyper-V tries a merge once. Removing another checkpoint makes it merge what the failed one left as well.
    'merge' {
        if (-not $checkpoint) { $checkpoint = Checkpoint-VM -VM $vm -SnapshotName $name -Passthru }
        Remove-VMSnapshot -VMSnapshot $checkpoint
        [pscustomobject]@{ action = 'merge'; name = $name }
    }
    default { throw "Unknown checkpoint action $($AbrArgs.action)" }
}
