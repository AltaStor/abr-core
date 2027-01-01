# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
from pathlib import PureWindowsPath
from typing import Any, Mapping

from ...services.engine import vm_description
from ..guest_network import mac_address
from .hyperv import recorded_adapter_settings, recorded_vlan, vlan_text

GUEST_SERVICES = "Guest Service Interface"
# What a new VM and a new adapter of Hyper-V have: only what differs is worth a word
NEW_VM = {
    "automatic_start_action": ("StartIfRunning", "automatic start action"),
    "automatic_start_delay": (0, "automatic start delay"),
    "automatic_stop_action": ("Save", "automatic stop action"),
    "checkpoint_type": ("Production", "checkpoint type"),
    "cpu_reserve": (0, "CPU reserve"),
    "cpu_limit": (100, "CPU limit"),
    "cpu_weight": (100, "CPU weight"),
    "memory_priority": (50, "memory weight"),
    "nested_virtualization": (False, "nested virtualization"),
}
NEW_ADAPTER = {
    "mac_spoofing": ("Off", "MAC address spoofing"),
    "dhcp_guard": ("Off", "DHCP guard"),
    "router_guard": ("Off", "router advertisement guard"),
    "port_mirroring": ("None", "port mirroring"),
    "ieee_priority_tag": ("Off", "IEEE priority tagging"),
    "allow_teaming": ("Off", "NIC teaming in the guest"),
    "device_naming": ("Off", "device naming"),
    "storm_limit": ("0", "broadcast storm limit"),
    "dynamic_ip_limit": ("0", "dynamic IP address limit"),
    "maximum_bandwidth": ("0", "maximum bandwidth"),
    "minimum_bandwidth": ("0", "minimum bandwidth"),
    "bandwidth_weight": ("0", "bandwidth weight"),
    "vmq_weight": ("100", "virtual machine queue weight"),
    "iov_weight": ("0", "SR-IOV weight"),
    "ipsec_offload_limit": ("512", "IPsec offload limit"),
    "not_monitored_in_cluster": ("False", "protected network off"),
}


def describe_vm(manifest: Mapping[str, Any]) -> vm_description.VmDescription:
    config = vm_description.vm_config(manifest)
    backed_up = vm_description.entries(manifest.get("disks"))
    boot_slot = _boot_slot(config, [str(disk.get("slot") or "") for disk in backed_up])
    sockets, cores = vm_description.topology(config.get("num_cpu"))
    return vm_description.VmDescription(
        platform="hyper-v",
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
                name=str(disk.get("slot") or disk.get("disk_label") or ""),
                slot=str(disk.get("slot") or ""),
                boot=bool(boot_slot) and disk.get("slot") == boot_slot,
            )
            for index, disk in enumerate(backed_up, start=1)
        ),
        adapters=tuple(_adapter(config, adapter) for adapter in vm_description.entries(config.get("network_adapters"))),
        notes=str(config.get("notes") or ""),
        highly_available=vm_description.highly_available(config, "clustered"),
        guest_network_missing=vm_description.guest_network_missing(config),
        not_carried=tuple(_not_carried(manifest, config)),
    )


def _slot_order(slot: str) -> tuple[str, list[int]]:
    return re.sub(r"\d.*", "", slot), [int(number) for number in re.findall(r"\d+", slot)]


def _boot_slot(config: Mapping[str, Any], backed_up: list[str]) -> str:
    """The slot of the disk the VM boots from: Generation 1 knows only the IDE controllers, and Generation 2 names
    its drives in the boot order, some of them DVD drives."""
    attached = [
        str(drive.get("slot") or "") for drive in vm_description.entries(config.get("hard_drives"))
    ] or backed_up
    if config.get("firmware") != "efi":
        return min((slot for slot in attached if slot.startswith("IDE")), key=_slot_order, default="")
    order = [str(entry.get("device") or "") for entry in vm_description.entries(config.get("boot_order"))]
    return next((slot for slot in order if slot in attached), min(attached, key=_slot_order, default=""))


def _adapter(config: Mapping[str, Any], adapter: dict[str, Any]) -> vm_description.NetworkAdapter:
    label = str(adapter.get("label") or "")
    vlan = recorded_vlan(adapter)
    return vm_description.NetworkAdapter(
        label=label,
        network=str(adapter.get("network") or ""),
        connected=bool(adapter.get("connected")),
        mac=mac_address(adapter.get("mac")),
        vlan=(vm_description.whole_number(vlan.get("id")) or None) if vlan.get("mode") == "Access" else None,
        interfaces=vm_description.guest_interfaces(config, label),
    )


def _differing(values: Mapping[str, Any], usual: Mapping[str, tuple[Any, str]]) -> list[str]:
    return [
        f"{name} {values[key]}"
        for key, (default, name) in usual.items()
        if values.get(key) is not None and values[key] != default
    ]


def _not_carried(manifest: Mapping[str, Any], config: Mapping[str, Any]) -> list[vm_description.NotCarried]:
    found = vm_description.disks_left_out(manifest.get("excluded_disks"), "slot", "path")
    if config.get("shielded"):
        found.append(vm_description.NotCarried("shielded", "the protection of a shielded VM"))
    if config.get("dynamic_memory"):
        limits = f"{config.get('memory_minimum_mb')} to {config.get('memory_maximum_mb')} MB"
        text = f"dynamic memory from {limits}: the VM gets its startup memory of {config.get('memory_mb')} MB"
        found.append(vm_description.NotCarried("dynamic_memory", text))
    settings = _differing(config, NEW_VM)
    if settings:
        found.append(vm_description.NotCarried("vm_settings", ", ".join(settings)))
    for adapter in vm_description.entries(config.get("network_adapters")):
        label, vlan = str(adapter.get("label") or "a network adapter"), recorded_vlan(adapter)
        if vlan.get("mode") not in (None, "Untagged", "Access"):
            found.append(vm_description.NotCarried("adapter_vlan", f"{label}: {vlan_text(vlan)}"))
        settings = _differing(recorded_adapter_settings(adapter), NEW_ADAPTER)
        if settings:
            found.append(vm_description.NotCarried("adapter_settings", f"{label}: {', '.join(settings)}"))
    services = [
        f"{service.get('name')} {'on' if service.get('enabled') else 'off'}"
        for service in vm_description.entries(config.get("integration_services"))
        if bool(service.get("enabled")) == (service.get("name") == GUEST_SERVICES)
    ]
    if services:
        found.append(vm_description.NotCarried("integration_services", f"integration services: {', '.join(services)}"))
    media = [
        f"{drive.get('slot')} ({PureWindowsPath(str(drive['path'])).name})"
        for drive in vm_description.entries(config.get("dvd_drives"))
        if drive.get("path")
    ]
    if media:
        found.append(vm_description.NotCarried("cd_media", f"the media of DVD drives {', '.join(media)}"))
    return found
