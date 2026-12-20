# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# The hard disks of a VM, each with the volume its file lies on and the room that volume has.
# A recovery checkpoint makes a running VM write to new files beside its disks, so that room is what a backup needs.
$vm = Get-AbrVm ([string]$AbrArgs.vm_id)
if (-not ('AbrVolumeRoom' -as [type])) {
    Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using System.Text;

public static class AbrVolumeRoom {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool GetDiskFreeSpaceExW(string folder, out ulong freeForCaller, out ulong total, out ulong free);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool GetVolumePathNameW(string path, StringBuilder volume, int length);

    // The volume a folder lies on, whether Windows tells its room, the free bytes and the size.
    // It works for a drive, a mounted folder, a Cluster Shared Volume and a share alike.
    public static object[] Of(string folder) {
        StringBuilder volume = new StringBuilder(1024);
        string name = GetVolumePathNameW(folder, volume, volume.Capacity) ? volume.ToString() : folder;
        ulong freeForCaller, total, free;
        bool known = GetDiskFreeSpaceExW(folder, out freeForCaller, out total, out free);
        return new object[] { name, known, known ? (long)free : 0L, known ? (long)total : 0L };
    }
}
'@
}
foreach ($drive in @(Get-VMHardDiskDrive -VM $vm)) {
    $path = [string]$drive.Path
    if (-not $path -or $null -ne $drive.DiskNumber) { continue }
    $size = [int64]0
    try { $size = [int64](Get-VHD -Path $path -ErrorAction Stop).Size } catch { }
    $room = [AbrVolumeRoom]::Of((Split-Path -Path $path -Parent))
    [pscustomobject]@{
        slot = Get-AbrDriveSlot $drive
        path = $path
        size = $size
        volume = ([string]$room[0]).TrimEnd('\')
        known = [bool]$room[1]
        free = [int64]$room[2]
        capacity = [int64]$room[3]
    }
}
