# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

if ($AbrArgs.vm_id) {
    # The checkpoint disks beside the disks of a VM that were made from them and that nothing has open.
    # Hyper-V names them <disk>_<GUID>.avhdx.
    $vm = Get-AbrVm $AbrArgs.vm_id
    $own = @(Get-VMHardDiskDrive -VM $vm | ForEach-Object { [string]$_.Path } | Where-Object { $_ })
    foreach ($disk in $own) {
        $pattern = '^' + [regex]::Escape([System.IO.Path]::GetFileNameWithoutExtension($disk)) + '_[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}$'
        foreach ($file in @(Get-ChildItem -LiteralPath (Split-Path -Parent $disk) -Filter '*.avhdx' -File)) {
            if ($file.BaseName -notmatch $pattern -or $own -contains $file.FullName) { continue }
            $parent = try { [string](Get-VHD -Path $file.FullName -ErrorAction Stop).ParentPath } catch { '' }
            if ($parent -ne $disk) { continue }
            try { [System.IO.File]::Open($file.FullName, 'Open', 'Read', 'None').Close() } catch { continue }
            [pscustomobject]@{ path = $file.FullName }
        }
    }
} else {
    # Every disk file the VMs of this node and their checkpoints refer to, with the parents of each.
    $files = @{}
    $drives = @(Get-VM | Get-VMHardDiskDrive) + @(Get-VM | Get-VMSnapshot | Get-VMHardDiskDrive)
    foreach ($path in @($drives | ForEach-Object { [string]$_.Path })) {
        while ($path -and -not $files.ContainsKey($path.ToLowerInvariant())) {
            $files[$path.ToLowerInvariant()] = $true
            $path = try { [string](Get-VHD -Path $path -ErrorAction Stop).ParentPath } catch { '' }
        }
    }
    [pscustomobject]@{ used = @($files.Keys) }
}
