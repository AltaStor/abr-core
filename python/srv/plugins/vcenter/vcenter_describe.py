# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any, Mapping

from ...services.engine import vm_description
from ..guest_network import mac_address
from .vcenter_disk_types import describe_disk_placement

HOT_PLUG = {"cpu_hot_add": "CPU hot add", "cpu_hot_remove": "CPU hot remove", "memory_hot_add": "memory hot add"}
# The limits of remote consoles a VM has without a choice of its own
USUAL_CONSOLE_LIMITS = (None, -1, 40)


def describe_vm(manifest: Mapping[str, Any]) -> vm_description.VmDescription:
    config = vm_description.vm_config(manifest)
    backed_up = vm_description.entries(manifest.get("disks"))
    boot_disk = _boot_disk(config, backed_up)
    sockets, cores = vm_description.topology(config.get("num_cpu"), config.get("cores_per_socket"))
    return vm_description.VmDescription(
        platform="vsphere",
        name=str(manifest.get("vm_name") or config.get("name") or ""),
        guest_os=str(config.get("guest_os") or ""),
        firmware="efi" if config.get("firmware") == "efi" else "bios",
        secure_boot=bool(config.get("secure_boot_enabled")),
        tpm=bool(config.get("tpm_enabled")),
        sockets=sockets,
        cores_per_socket=cores,
        memory_mb=vm_description.memory(config),
        disks=tuple(
            vm_description.disk(
                disk,
                index,
                name=str(disk.get("disk_label") or ""),
                slot=describe_disk_placement(disk) if disk.get("controller_type") else "",
                boot=disk is boot_disk,
            )
            for index, disk in enumerate(backed_up, start=1)
        ),
        adapters=tuple(
            vm_description.NetworkAdapter(
                label=str(adapter.get("label") or ""),
                network=str(adapter.get("network") or ""),
                connected=bool(adapter.get("connected", True)),
                mac=mac_address(adapter.get("mac")),
                # A port group has the VLAN, not the adapter.
                vlan=None,
                interfaces=vm_description.guest_interfaces(config, str(adapter.get("label") or "")),
            )
            for adapter in vm_description.entries(config.get("network_adapters"))
        ),
        notes=str(config.get("notes") or ""),
        highly_available=vm_description.highly_available(config),
        guest_network_missing=vm_description.guest_network_missing(config),
        not_carried=tuple(_not_carried(manifest, config)),
    )


def _boot_disk(config: Mapping[str, Any], disks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The disk the boot order names first, or without one the disk in the first slot."""
    for entry in vm_description.entries(config.get("boot_order")):
        if entry.get("type") == "disk":
            key = "uuid" if entry.get("uuid") else "label"
            return next(
                (disk for disk in disks if entry.get(key) == disk.get("uuid" if key == "uuid" else "disk_label")), None
            )

    def place(disk: dict[str, Any]) -> tuple[int, int]:
        return vm_description.whole_number(disk.get("controller_bus")), vm_description.whole_number(
            disk.get("unit_number")
        )

    return min(disks, key=place, default=None)


def _not_carried(manifest: Mapping[str, Any], config: Mapping[str, Any]) -> list[vm_description.NotCarried]:
    found = vm_description.disks_left_out(manifest.get("skipped_disks"), "disk_label", "datastore_path")
    hot_plug = [name for key, name in HOT_PLUG.items() if config.get(key)]
    if hot_plug:
        found.append(vm_description.NotCarried("hot_plug", ", ".join(hot_plug)))
    if config.get("latency_sensitivity") not in (None, "normal"):
        found.append(
            vm_description.NotCarried("latency_sensitivity", f"latency sensitivity {config['latency_sensitivity']}")
        )
    video = config.get("video_card") if isinstance(config.get("video_card"), dict) else {}
    displays = vm_description.whole_number(video.get("displays"))
    if video.get("enable_3d") or displays > 1:
        text = f"video card with {displays} display{'s' if displays != 1 else ''}"
        found.append(
            vm_description.NotCarried("video_card", text + (" and 3D support" if video.get("enable_3d") else ""))
        )
    if config.get("max_mks_connections") not in USUAL_CONSOLE_LIMITS:
        found.append(
            vm_description.NotCarried("console_limit", f"limit of {config['max_mks_connections']} remote consoles")
        )
    return found
