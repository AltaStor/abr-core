#!/usr/bin/python3
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Builds small guests for the tests of the conversion worker: build_guests.py OUT, with the system Python.

They hold what an inspection reads and no system that could start:

- linux.img, a Debian 13 on an EFI partition, /boot and a root on LVM, with a kernel that has the drivers of every
  platform, one that has those of vSphere alone, and the folder of a removed one
- data.img, the file system that this Debian mounts as /srv
- windows.img, a Windows Server 2025 on NTFS, with VMware Tools and a static address
- payloads/virtio-win-0.1.302.iso, a file system with the folders of that ISO, and agent.exe, the service of the first
  start: both with texts in place of programs
- old-windows.img, a hibernated Windows Server 2016
- damaged-windows.img, windows.img with a broken NTFS
- luks.img, a disk with an encrypted partition alone
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys

import guestfs

MIB = 1 << 20
SZ, DWORD, MULTI_SZ = 1, 4, 7
FULL_KERNEL, VSPHERE_KERNEL, REMOVED_KERNEL = "6.12.10-amd64", "6.12.9-small", "6.12.1-amd64"
VSPHERE_MODULES = ("scsi/vmw_pvscsi", "net/vmxnet3/vmxnet3", "nvme/host/nvme")
OTHER_MODULES = (
    "scsi/virtio_scsi",
    "virtio/virtio_pci",
    "net/virtio_net",
    "scsi/hv_storvsc",
    "net/hyperv/hv_netvsc",
    "ata/ahci",
    "ata/ata_piix",
    "net/ethernet/intel/e1000e/e1000e",
)
OS_RELEASE = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nNAME="Debian GNU/Linux"\nVERSION_ID="13"\nID=debian\n'
FSTAB = (
    "LABEL=root / ext4 defaults 0 1\nLABEL=boot /boot ext4 defaults 0 2\nLABEL=EFI /boot/efi vfat umask=0077 0 1\n"
    "LABEL=srv /srv ext4 defaults 0 2\n"
)


def empty_hive() -> bytes:
    """A registry hive with its root key alone: the header, one block, the key, its security record and free space."""

    def cell(content: bytes, size: int) -> bytes:
        return struct.pack("<i", -size) + content.ljust(size - 4, b"\0")

    key_at, security_at, free_at = 0x20, 0x90, 0xF0
    nothing = 0xFFFFFFFF
    key = (
        struct.pack(
            "<2sHQIIIIIIIIIIIIIIIHH",
            b"nk",
            0x2C,
            0,
            0,
            nothing,
            0,
            0,
            nothing,
            nothing,
            0,
            nothing,
            security_at,
            nothing,
            0,
            0,
            0,
            0,
            0,
            5,
            0,
        )
        + b"$ROOT"
    )
    rights = struct.pack("<BBHIIII", 1, 0, 0x8000, 0, 0, 0, 0)
    security = struct.pack("<2sHIIII", b"sk", 0, security_at, security_at, 1, len(rights)) + rights
    block = struct.pack("<4sIIQQI", b"hbin", 0, 0x1000, 0, 0, 0)
    block += cell(key, security_at - key_at) + cell(security, free_at - security_at)
    block += struct.pack("<i", 0x1000 - free_at)
    header = struct.pack("<4sIIQIIIIIII", b"regf", 1, 1, 0, 1, 3, 0, 1, key_at, 0x1000, 1).ljust(508, b"\0")
    checksum = 0
    for (word,) in struct.iter_unpack("<I", header):
        checksum ^= word
    return (header + struct.pack("<I", checksum)).ljust(0x1000, b"\0") + block.ljust(0x1000, b"\0")


TOOLS = r"C:\Program Files\VMware\VMware Tools"
NETWORK_CLASS = "{4d36e972-e325-11ce-bfc1-08002be10318}"
ADAPTER, ADAPTER_GUID = r"PCI\VEN_15AD&DEV_07B0\005056FFFF01020300", "{44E1D536-B4F9-4444-9A24-D79343B89CFE}"
# What a Windows with VMware Tools and a static address has in its current control set
WINDOWS_KEYS: dict[str, dict[str, str | int | list[str]]] = {
    r"Services\Tcpip\Parameters": {"Hostname": "windows-guest"},
    r"Services\partmgr\Parameters": {"SanPolicy": 2},
    r"Services\LSI_SAS": {"Start": 3, "ImagePath": r"System32\drivers\lsi_sas.sys"},
    r"Services\LSI_SAS\StartOverride": {"0": 3},
    r"Services\VMTools": {"Start": 2, "ImagePath": f'"{TOOLS}\\vmtoolsd.exe"'},
    r"Services\vmci": {"Start": 0, "ImagePath": r"System32\drivers\vmci.sys"},
    r"Control\Class\{4d36e96f-e325-11ce-bfc1-08002be10318}": {
        "Class": "Mouse",
        "UpperFilters": ["vmmouse", "mouclass"],
    },
    rf"Control\Class\{NETWORK_CLASS}\0001": {
        "NetCfgInstanceId": ADAPTER_GUID,
        "DeviceInstanceID": ADAPTER,
        "*IfType": 6,
        "NetLuidIndex": 0x8002,
    },
    rf"Control\Network\{NETWORK_CLASS}\{ADAPTER_GUID}\Connection": {"Name": "Production"},
    rf"Enum\{ADAPTER}": {"Service": "vmxnet3ndis6"},
    rf"Services\Tcpip\Parameters\Interfaces\{ADAPTER_GUID}": {
        "EnableDHCP": 0,
        "IPAddress": ["10.20.30.40"],
        "SubnetMask": ["255.255.255.0"],
        "DefaultGateway": ["10.20.30.1"],
        "NameServer": "10.20.30.2,10.20.30.3",
    },
}


def fill_hive(g: guestfs.GuestFS, path: str, keys: dict[str, dict[str, str | int | list[str]]]) -> None:
    g.write(path, empty_hive())
    g.hivex_open(path, write=True)
    for key, values in keys.items():
        node = g.hivex_root()
        for part in key.split("\\"):
            node = g.hivex_node_get_child(node, part) or g.hivex_node_add_child(node, part)
        for name, value in values.items():
            if isinstance(value, int):
                kind, data = DWORD, struct.pack("<I", value)
            elif isinstance(value, str):
                kind, data = SZ, (value + "\0").encode("utf-16-le")
            else:
                kind, data = MULTI_SZ, "".join(text + "\0" for text in [*value, ""]).encode("utf-16-le")
            g.hivex_node_set_value(node, name, kind, data)
    g.hivex_commit(None)
    g.hivex_close()


def windows_program(company: str = "Microsoft Corporation") -> bytes:
    """The head of a 64-bit program, which is all that tells the architecture, and its company."""
    optional = struct.pack("<H", 0x20B).ljust(240, b"\0")
    return (
        b"MZ".ljust(60, b"\0")
        + struct.pack("<I", 64)
        + struct.pack("<4sHHIIIHH", b"PE\0\0", 0x8664, 0, 0, 0, 0, len(optional), 0x22)
        + optional
        + f"CompanyName\0\0{company}\0".encode("utf-16-le")
    )


def build_windows(g: guestfs.GuestFS, disk: str, name: str, build: str, hostname: str) -> None:
    g.part_init(disk, "mbr")
    g.part_add(disk, "p", 2048, -2048)
    g.part_set_mbr_id(disk, 1, 7)
    g.mkfs("ntfs", f"{disk}1", label="Windows")
    g.mount(f"{disk}1", "/")
    g.mkdir_p("/Windows/System32/config")
    g.mkdir_p("/Program Files")
    g.mkdir_p("/ProgramData")
    g.mkdir_p("/Windows/System32/drivers")
    g.mkdir_p("/Program Files/VMware/VMware Tools")
    g.write("/Windows/System32/cmd.exe", windows_program())
    g.write("/Windows/System32/drivers/lsi_sas.sys", windows_program())
    g.write("/Windows/System32/drivers/vmci.sys", windows_program("VMware, Inc."))
    g.write("/Program Files/VMware/VMware Tools/vmtoolsd.exe", windows_program("VMware, Inc."))
    fill_hive(
        g,
        "/Windows/System32/config/SOFTWARE",
        {
            r"Microsoft\Windows NT\CurrentVersion": {
                "ProductName": name,
                "CurrentBuild": build,
                "CurrentBuildNumber": build,
                "InstallationType": "Server",
                "EditionID": "ServerStandard",
                "CurrentMajorVersionNumber": 10,
                "CurrentMinorVersionNumber": 0,
            },
            r"Microsoft\Windows\CurrentVersion\Uninstall\{55F0F698-8B00-40BF-8583-A16452EC3FF9}": {
                "DisplayName": "VMware Tools",
                "DisplayVersion": "12.4.0",
                "WindowsInstaller": 1,
            },
        },
    )
    fill_hive(
        g,
        "/Windows/System32/config/SYSTEM",
        {
            "Select": {"Current": 1, "Default": 1},
            **{f"ControlSet001\\{key}": values for key, values in WINDOWS_KEYS.items()},
            r"ControlSet001\Services\Tcpip\Parameters": {"Hostname": hostname},
            "MountedDevices": {},
        },
    )


def build_payloads(g: guestfs.GuestFS, disk: str) -> None:
    """The file system of the drivers. The worker mounts what it is given, so it need not be an ISO 9660 one."""
    g.mkfs("ext4", disk)
    g.mount(disk, "/")
    for folder, name in (("vioscsi", "vioscsi"), ("NetKVM", "netkvm"), ("vioserial", "vioser"), ("viostor", "viostor")):
        g.mkdir_p(f"/{folder}/2k25/amd64")
        for kind in ("sys", "inf", "cat", "pdb"):
            g.write(f"/{folder}/2k25/amd64/{name}.{kind}", f"{name}.{kind} for Windows Server 2025")
    g.write("/virtio-win-guest-tools.exe", "the guest tools")


def add_kernel(g: guestfs.GuestFS, version: str, modules: tuple[str, ...], *, installed: bool = True) -> None:
    folder = f"/usr/lib/modules/{version}"
    g.mkdir_p(folder)
    g.write(f"{folder}/modules.dep", "".join(f"kernel/drivers/{name}.ko.xz:\n" for name in modules))
    g.write(f"{folder}/modules.builtin", "kernel/drivers/hv/hv_vmbus.ko\nkernel/fs/ext4/ext4.ko\n")
    if installed:
        g.write(f"/boot/vmlinuz-{version}", "no real kernel")


def build_linux(g: guestfs.GuestFS, disk: str, data: str) -> None:
    g.part_init(disk, "gpt")
    for first, size in ((1, 40), (41, 120)):
        g.part_add(disk, "p", first * 2048, (first + size) * 2048 - 1)
    g.part_add(disk, "p", 161 * 2048, -2048)
    g.part_set_gpt_type(disk, 1, "C12A7328-F81F-11D2-BA4B-00A0C93EC93B")
    g.mkfs("vfat", f"{disk}1", label="EFI")
    g.mkfs("ext4", f"{disk}2", label="boot")
    g.pvcreate(f"{disk}3")
    g.vgcreate("system", [f"{disk}3"])
    g.lvcreate_free("root", "system", 100)
    g.mkfs("ext4", "/dev/system/root", label="root")
    g.mkfs("ext4", data, label="srv")
    g.mount("/dev/system/root", "/")
    for folder in ("/etc", "/usr/bin", "/usr/lib", "/boot", "/srv", "/var/lib", "/tmp"):
        g.mkdir_p(folder)
    for name in ("bin", "lib"):
        g.ln_s(f"usr/{name}", f"/{name}")
    g.mount(f"{disk}2", "/boot")
    g.mkdir_p("/boot/efi")
    g.write("/etc/os-release", OS_RELEASE)
    g.write("/etc/debian_version", "13.2\n")
    g.write("/etc/hostname", "linux-guest\n")
    g.write("/etc/fstab", FSTAB)
    g.upload("/usr/bin/true", "/usr/bin/bash")
    add_kernel(g, FULL_KERNEL, VSPHERE_MODULES + OTHER_MODULES)
    add_kernel(g, VSPHERE_KERNEL, VSPHERE_MODULES)
    add_kernel(g, REMOVED_KERNEL, OTHER_MODULES, installed=False)


def open_disks(*paths: str) -> guestfs.GuestFS:
    g = guestfs.GuestFS(python_return_dict=True)
    for path in paths:
        g.add_drive_opts(path, format="raw", cachemode="unsafe")
    g.launch()
    return g


def damage_ntfs(image: str) -> None:
    """Wipes the copy of the first records of the file table, so that Linux does not open the volume."""
    with open(image, "r+b") as handle:
        handle.seek(MIB)
        boot = handle.read(512)
        sector, per_cluster = struct.unpack_from("<HB", boot, 11)
        (copy_at,) = struct.unpack_from("<Q", boot, 0x38)
        handle.seek(MIB + copy_at * sector * per_cluster)
        handle.write(bytes(4096))


def main(out: str) -> None:
    os.makedirs(out, exist_ok=True)
    os.makedirs(f"{out}/payloads", exist_ok=True)
    with open(f"{out}/agent.exe", "w", encoding="ascii") as handle:
        handle.write("the service of the first start")
    sizes = {"linux": 480, "data": 32, "windows": 600, "old-windows": 600, "luks": 64, "payloads": 16}
    paths = [f"{out}/{name}.img" for name in sizes]
    for path, size in zip(paths, sizes.values()):
        with open(path, "wb") as handle:
            handle.truncate(size * MIB)
    g = open_disks(*paths)
    build_linux(g, "/dev/sda", "/dev/sdb")
    g.umount_all()
    build_windows(g, "/dev/sdc", "Windows Server 2025 Standard", "26100", "windows-guest")
    g.umount_all()
    build_windows(g, "/dev/sdd", "Windows Server 2016 Standard", "14393", "old-guest")
    g.write("/hiberfil.sys", b"HIBR" + bytes(8192))
    g.umount_all()
    g.part_disk("/dev/sde", "mbr")
    g.luks_format("/dev/sde1", "secret", 0)
    build_payloads(g, "/dev/sdf")
    g.umount_all()
    g.shutdown()
    g.close()
    os.replace(f"{out}/payloads.img", f"{out}/payloads/virtio-win-0.1.302.iso")
    subprocess.run(["cp", "--sparse=always", f"{out}/windows.img", f"{out}/damaged-windows.img"], check=True)
    damage_ntfs(f"{out}/damaged-windows.img")
    shutil.copy(__file__, f"{out}/built-by.py")


if __name__ == "__main__":
    main(sys.argv[1])
