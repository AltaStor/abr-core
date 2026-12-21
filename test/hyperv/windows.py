# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Windows test VMs. Their image is made on a host from the installation media the config names: Windows Server Core
# applied to a VHDX, booted once with an answer file, and shut down. The tests reach the guest through PowerShell Direct,
# so it needs no network, with the Administrator's password that was made for the image.

import json
import os
import secrets
import time

from lab import LabError
from testvm import MARK, TestVm, remove_vms

GUEST_FILES = "C:\\abr-e2e"

ANSWERS = """<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <UserAccounts><AdministratorPassword><Value>PASSWORD</Value><PlainText>true</PlainText></AdministratorPassword></UserAccounts>
      <OOBE><HideEULAPage>true</HideEULAPage><SkipMachineOOBE>true</SkipMachineOOBE><SkipUserOOBE>true</SkipUserOOBE></OOBE>
      <TimeZone>UTC</TimeZone>
    </component>
    <component name="Microsoft-Windows-International-Core" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
  </settings>
</unattend>
"""

APPLY = """
if (Test-Path -LiteralPath $a.target) { Remove-Item -LiteralPath $a.target -Force }
$null = New-Item -ItemType Directory -Force -Path (Split-Path $a.target)
$media = Mount-DiskImage -ImagePath $a.iso -Access ReadOnly -PassThru
try {
    $wim = "$(($media | Get-Volume).DriveLetter):\\sources\\install.wim"
    $index = (Get-WindowsImage -ImagePath $wim | ? { $_.ImageName -like '*Standard*' -and $_.ImageName -notlike '*Desktop*' } | select -First 1).ImageIndex
    if (-not $index) { $index = 1 }
    $disk = New-VHD -Path $a.target -SizeBytes 20GB -Dynamic | Mount-VHD -NoDriveLetter -Passthru | Get-Disk
    $mounts = "$env:ProgramData\\abr-e2e-image"
    try {
        $null = $disk | Initialize-Disk -PartitionStyle GPT -PassThru
        $disk | Get-Partition -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false
        $efi = $disk | New-Partition -Size 100MB -GptType '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}'
        $null = $disk | New-Partition -Size 16MB -GptType '{e3c9e316-0b5c-4db8-817d-f92df00215ae}'
        $windows = $disk | New-Partition -UseMaximumSize
        $null = $efi | Format-Volume -FileSystem FAT32 -Confirm:$false
        $null = $windows | Format-Volume -FileSystem NTFS -NewFileSystemLabel Windows -Confirm:$false
        foreach ($item in @($efi, 'efi'), @($windows, 'windows')) {
            $null = New-Item -ItemType Directory -Force -Path "$mounts\\$($item[1])"
            $item[0] | Add-PartitionAccessPath -AccessPath "$mounts\\$($item[1])"
        }
        $null = Expand-WindowsImage -ImagePath $wim -Index $index -ApplyPath "$mounts\\windows"
        $null = New-Item -ItemType Directory -Force -Path "$mounts\\windows\\Windows\\Panther"
        Set-Content -LiteralPath "$mounts\\windows\\Windows\\Panther\\unattend.xml" -Value $secret -Encoding UTF8
        $answer = & "$env:SystemRoot\\System32\\bcdboot.exe" "$mounts\\windows\\Windows" /s "$mounts\\efi" /f UEFI
        if ($LASTEXITCODE) { throw "bcdboot: $answer" }
        (Get-WindowsImage -ImagePath $wim -Index $index).ImageName
    } finally {
        foreach ($item in @($efi, 'efi'), @($windows, 'windows')) {
            if ($item[0]) { $item[0] | Remove-PartitionAccessPath -AccessPath "$mounts\\$($item[1])" -ErrorAction SilentlyContinue }
        }
        Dismount-VHD -DiskNumber $disk.Number
        Remove-Item -LiteralPath $mounts -Recurse -Force -ErrorAction SilentlyContinue
    }
} finally { $null = Dismount-DiskImage -ImagePath $a.iso }
"""

# Raw reads and writes of the guest's disks, which .NET does only through a handle that Windows itself opened.
RAW = """
Add-Type -TypeDefinition @'
using System; using System.IO; using System.Security.Cryptography; using System.Text; using Microsoft.Win32.SafeHandles;
using System.Runtime.InteropServices;
public static class Raw {
    [DllImport("kernel32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    static extern SafeFileHandle CreateFile(string n, uint a, uint s, IntPtr sa, uint c, uint f, IntPtr t);
    static FileStream Open(int disk, bool write) {
        var h = CreateFile("\\\\\\\\.\\\\PhysicalDrive" + disk, write ? 0xC0000000 : 0x80000000, 3, IntPtr.Zero, 3, 0x20000000 | 0x80000000, IntPtr.Zero);
        if (h.IsInvalid) throw new IOException("open disk " + disk + ": " + Marshal.GetLastWin32Error());
        return new FileStream(h, write ? FileAccess.ReadWrite : FileAccess.Read, 1 << 20, false);
    }
    public static string Name(int disk) {
        using (var s = Open(disk, false)) { var b = new byte[1 << 20]; s.Read(b, 0, b.Length); return Encoding.ASCII.GetString(b, 0, 40).Split('\\0')[0]; }
    }
    public static void SetName(int disk, string name) {
        using (var s = Open(disk, true)) { var b = new byte[1 << 20]; Encoding.ASCII.GetBytes(name, 0, name.Length, b, 0); s.Write(b, 0, b.Length); s.Flush(); }
    }
    public static void Random(int disk, long at, int mib) {
        using (var s = Open(disk, true)) using (var r = RandomNumberGenerator.Create()) {
            var b = new byte[1 << 20]; s.Seek(at << 20, SeekOrigin.Begin);
            for (int i = 0; i < mib; i++) { r.GetBytes(b); s.Write(b, 0, b.Length); } s.Flush();
        }
    }
    public static string Hash(int disk, long size) {
        using (var s = Open(disk, false)) using (var sha = SHA256.Create()) {
            var b = new byte[1 << 20];
            for (long left = size; left > 0;) { int n = s.Read(b, 0, (int)Math.Min(b.Length, left)); if (n <= 0) throw new IOException("short read"); sha.TransformBlock(b, 0, n, null, 0); left -= n; }
            sha.TransformFinalBlock(b, 0, 0); return BitConverter.ToString(sha.Hash).Replace("-", "").ToLower();
        }
    }
}
'@
$data = @(Get-Disk | ? { -not $_.IsBoot -and -not $_.IsSystem } | Sort-Object Number)
"""

# Windows keeps a disk it has not seen before offline and read-only, and only reads go to such a disk.
WRITABLE = """
foreach ($disk in $data) {
    if ($disk.IsOffline) { Set-Disk -Number $disk.Number -IsOffline $false }
    if ((Get-Disk -Number $disk.Number).IsReadOnly) { Set-Disk -Number $disk.Number -IsReadOnly $false }
}
"""


def image_path(lab):
    return f"{lab.root}\\image\\{lab.config['windows']['file']}"


def password_file(lab):
    return os.path.join(lab.config["image"]["work"], "windows-password")


def prepare_windows_image(lab, force=False):
    """Makes the Windows image on the first host, unless it is there."""
    host, target = lab.host(), image_path(lab)
    if host.ps("Test-Path -LiteralPath $a.target", target=target)[0] and not force:
        lab.log(f"Windows image ready: {target}; --force makes it again")
        return
    password = secrets.token_hex(12) + "Aa1!"
    with open(
        os.open(password_file(lab), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8"
    ) as handle:
        handle.write(password)
    lab.log(f"applying Windows to {target} on {host.name}")
    part = target.replace(".vhdx", "-new.vhdx")
    name = host.ps(
        APPLY, timeout=5400, secret=ANSWERS.replace("PASSWORD", password), iso=lab.config["windows"]["iso"], target=part
    )[0]
    lab.log(f"first boot of {name}")
    remove_vms(lab, "abr-e2e-winimage")
    vm = WindowsVm.create(lab, "winimage", image=part, disks=[])
    vm.ps("Start-VM -VM $vm")
    finish_image(lab, vm, part)


def finish_image(lab, vm, part):
    """Waits for the end of the first setup, shuts the guest down and keeps its disk as the image."""
    target = image_path(lab)
    vm.wait_guest(timeout=2400)
    vm.guest(
        "Set-Service -Name wuauserv -StartupType Disabled; Remove-Item C:\\Windows\\Panther\\unattend.xml -Force "
        "-ErrorAction SilentlyContinue; Optimize-Volume -DriveLetter C -ReTrim"
    )
    vm.shutdown()
    vm.host.ps(
        "Copy-Item -LiteralPath $a.disk -Destination $a.target -Force; Remove-Item -LiteralPath $a.part -Force",
        timeout=3600,
        disk=f"{lab.root}\\{vm.name}\\system.vhdx",
        target=target,
        part=part,
    )
    remove_vms(lab, vm.name)
    lab.log(f"Windows image ready: {target}")


class WindowsVm(TestVm):
    """A test VM with Windows Server Core, reached through PowerShell Direct on its host."""

    MEMORY_MIB = 1536
    BOOT_TEMPLATE = "MicrosoftWindows"

    @staticmethod
    def default_image(lab):
        return image_path(lab)

    def guest(self, script, timeout=600, check=True, **args):
        """Runs a PowerShell script in the guest, with its arguments in $a, and returns the list of what it wrote."""
        with open(password_file(self.lab), encoding="utf-8") as handle:
            password = handle.read()
        return self.host.ps(
            "$account = New-Object Management.Automation.PSCredential('Administrator', (ConvertTo-SecureString $secret "
            "-AsPlainText -Force))\nInvoke-Command -VMId $a.vm_id -Credential $account -ArgumentList $a.guest_script, $a.guest_args "
            "-ScriptBlock { param($script, $json) $ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
            "$a = ConvertFrom-Json $json; & ([scriptblock]::Create($script)) } | % { [string]$_ }",
            timeout=timeout,
            secret=password,
            vm_id=self.id,
            guest_script=script,
            guest_args=json.dumps(args),
        )

    def wait_guest(self, timeout=600):
        """Waits until the guest answers through PowerShell Direct and has ended its first setup."""
        deadline, reason = time.monotonic() + timeout, ""
        while time.monotonic() < deadline:
            try:
                state = self.guest(
                    "(Get-ItemProperty HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Setup\\State).ImageState",
                    timeout=90,
                )
                if state == ["IMAGE_STATE_COMPLETE"]:
                    return
                reason = f"its setup is at {state}"
            except LabError as exc:
                reason = str(exc)
            time.sleep(5)
        raise LabError(f"the guest of {self.name} let nobody in within {timeout} s: {reason[:300]}")

    def connect(self, address):
        raise LabError("a Windows guest is reached through its host")

    def name_disks(self):
        self.guest(
            RAW + WRITABLE + "$n = @($data | ? { [Raw]::Name($_.Number).StartsWith($a.mark) }).Count\n"
            "foreach ($disk in $data | Sort-Object { [int](($_.Location -replace '.*LUN ', '')) }) {\n"
            '    if (-not [Raw]::Name($disk.Number).StartsWith($a.mark)) { $n++; [Raw]::SetName($disk.Number, "$($a.mark)d$n") }\n'
            "}",
            mark=MARK,
        )

    def write(self, label, data_mib=64, files=2, seek_mib=None, disk="d1"):
        self.guest(
            RAW + WRITABLE + "$disk = $data | ? { [Raw]::Name($_.Number) -eq $a.name }\n"
            "[Raw]::Random($disk.Number, $a.seek, $a.mib)\n$null = New-Item -ItemType Directory -Force -Path $a.folder\n"
            "$random = New-Object Random\nforeach ($i in 1..$a.files) {\n"
            "    $bytes = New-Object byte[] ($random.Next(1, 9) * 1MB); $random.NextBytes($bytes)\n"
            '    [IO.File]::WriteAllBytes("$($a.folder)\\$($a.label)-$i.bin", $bytes)\n}\nWrite-VolumeCache -DriveLetter C',
            name=MARK + disk,
            label=label,
            seek=seek_mib if seek_mib is not None else 1 + sum(label.encode()) % 768,
            mib=data_mib,
            files=files,
            folder=GUEST_FILES,
        )

    def state(self):
        lines = self.guest(
            RAW
            + 'foreach ($disk in $data) { "disk $([Raw]::Name($disk.Number)) $([Raw]::Hash($disk.Number, $disk.Size))" }\n'
            'Get-ChildItem -LiteralPath $a.folder -File | % { "file $($_.Name) $((Get-FileHash -LiteralPath $_.FullName).Hash)" }',
            timeout=1200,
            folder=GUEST_FILES,
        )
        state = {"disks": {}, "files": {}}
        for kind, name, digest in (line.split() for line in lines):
            state["disks" if kind == "disk" else "files"][name.removeprefix(MARK)] = digest
        if not state["disks"]:
            raise LabError(f"{self.name} shows no data disk to the guest")
        return state
