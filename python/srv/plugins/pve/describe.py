# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
from typing import Any, Mapping

from ...services.engine import vm_description
from ..guest_network import mac_address
from .pve import (
    config_cpu_count,
    config_memory_mb,
    parse_property_string,
    vm_cdrom_drives,
    vm_disks,
    vm_network_adapters,
)

# Disks that hold the state of the firmware and the TPM, which the restored VM gets new
FIRMWARE_DRIVES = ("efidisk", "tpmstate")
# Without a boot order PVE boots from the first disk in this order of the buses.
BOOT_BUSES = ("ide", "scsi", "virtio", "sata")
DRIVE = re.compile(r"^(ide|scsi|virtio|sata)(\d+)$")
NOT_SETTINGS = re.compile(
    r"^((ide|sata|scsi|virtio|efidisk|tpmstate|net|unused)\d+|digest|meta|vmgenid|smbios1|parent|lock)$"
)
# What the description holds, and the hardware models and the guest agent's switch, which the target chooses
HELD = frozenset(
    "name description memory cores sockets vcpus bios boot bootdisk ostype scsihw machine cpu agent balloon".split()
)
ADAPTER_SETTINGS = {"rate": "rate limit", "trunks": "trunk VLANs", "mtu": "MTU", "queues": "queues"}


def describe_vm(manifest: Mapping[str, Any]) -> vm_description.VmDescription:
    recorded = vm_description.vm_config(manifest)
    config = recorded.get("config")
    if not isinstance(config, dict) or not config:
        raise vm_description.VmDescriptionError(
            "The restore point records no Proxmox VE configuration, so no VM can be built from it"
        )
    vmid = str(manifest.get("vm_external_id") or recorded.get("vmid") or "")
    backed_up = [
        disk
        for disk in vm_description.entries(manifest.get("disks"))
        if not str(disk.get("drive") or "").startswith(FIRMWARE_DRIVES)
    ]
    boot_drive = _boot_drive(vmid, config)
    sockets, cores = vm_description.topology(config_cpu_count(config), config.get("cores") or 1)
    efi = config.get("bios") == "ovmf"
    firmware_disk = parse_property_string(str(config.get("efidisk0") or ""), "file")
    return vm_description.VmDescription(
        platform="proxmox-ve",
        name=str(manifest.get("vm_name") or config.get("name") or ""),
        guest_os=str(recorded.get("guest_os") or ""),
        firmware="efi" if efi else "bios",
        # Secure Boot is on when the firmware's disk was made with Microsoft's keys.
        secure_boot=efi and firmware_disk.get("pre-enrolled-keys") == "1",
        tpm=bool(config.get("tpmstate0")),
        sockets=sockets,
        cores_per_socket=cores,
        memory_mb=vm_description.memory({"memory_mb": config_memory_mb(config)}),
        disks=tuple(
            vm_description.disk(
                disk,
                index,
                name=str(disk.get("drive") or ""),
                slot=str(disk.get("drive") or ""),
                boot=bool(boot_drive) and disk.get("drive") == boot_drive,
            )
            for index, disk in enumerate(backed_up, start=1)
        ),
        adapters=tuple(
            vm_description.NetworkAdapter(
                label=adapter["name"],
                network=adapter["network"],
                connected=adapter["connected"],
                mac=mac_address(adapter["mac"]),
                vlan=adapter["vlan"],
                interfaces=vm_description.guest_interfaces(recorded, adapter["name"]),
            )
            for adapter in vm_network_adapters(vmid, config)
        ),
        notes=str(config.get("description") or ""),
        highly_available=vm_description.highly_available(recorded),
        guest_network_missing=vm_description.guest_network_missing(recorded),
        not_carried=tuple(_not_carried(recorded, config, vmid, {str(disk.get("drive")) for disk in backed_up})),
    )


def _boot_drive(vmid: str, config: Mapping[str, Any]) -> str:
    disks = [disk["drive"] for disk in vm_disks(vmid, config) if DRIVE.match(disk["drive"])]
    boot = parse_property_string(str(config.get("boot") or ""), "legacy")
    order = boot["order"].split(";") if "order" in boot else [str(config.get("bootdisk") or "")]
    named = next((drive for drive in order if drive in disks), "")
    if named or "order" in boot:
        return named

    def place(drive: str) -> tuple[int, int]:
        bus, number = DRIVE.match(drive).groups()
        return BOOT_BUSES.index(bus), int(number)

    return min(disks, key=place, default="")


def _not_carried(
    recorded: Mapping[str, Any], config: Mapping[str, Any], vmid: str, backed_up: set[str]
) -> list[vm_description.NotCarried]:
    found = [
        vm_description.NotCarried("disk_not_in_backup", f"disk {disk['drive']}, which is not in the backup")
        for disk in vm_disks(vmid, config)
        if DRIVE.match(disk["drive"]) and disk["drive"] not in backed_up
    ]
    balloon = str(config.get("balloon") or "0")
    if balloon != "0" and balloon != str(config_memory_mb(config)):
        found.append(vm_description.NotCarried("dynamic_memory", f"memory ballooning down to {balloon} MB"))
    # Names alone: a value can be a password or a key of cloud-init.
    settings = sorted(
        key
        for key, value in config.items()
        if not NOT_SETTINGS.match(key) and key not in HELD and str(value) not in ("", "0")
    )
    if settings:
        found.append(
            vm_description.NotCarried("vm_settings", f"settings of the Proxmox VE configuration: {', '.join(settings)}")
        )
    for adapter in vm_network_adapters(vmid, config):
        properties = parse_property_string(str(config[adapter["name"]]))
        limits = [f"{name} {properties[key]}" for key, name in ADAPTER_SETTINGS.items() if properties.get(key)]
        if limits:
            found.append(vm_description.NotCarried("adapter_settings", f"{adapter['name']}: {', '.join(limits)}"))
    if str(recorded.get("firewall_config") or "").strip():
        found.append(vm_description.NotCarried("firewall", "the VM's firewall rules and options"))
    drives = vm_cdrom_drives(config)
    if any("cloudinit" in drive["media"] for drive in drives):
        found.append(vm_description.NotCarried("cloud_init", "the cloud-init drive"))
    media = [
        f"{drive['name']} ({drive['media'].rsplit('/', 1)[-1]})"
        for drive in drives
        if drive["media"] not in ("none", "cdrom") and "cloudinit" not in drive["media"]
    ]
    if media:
        found.append(vm_description.NotCarried("cd_media", f"the media of CD/DVD drives {', '.join(media)}"))
    return found
