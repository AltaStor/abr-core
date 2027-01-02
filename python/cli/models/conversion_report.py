# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The report on a restore to another platform, as text."""

from __future__ import annotations

from typing import Any, Mapping

from .views import human_size

CHOICES = (
    ("mode", "Mode"),
    ("network", "Guest network"),
    ("preserve_mac_addresses", "Keep MAC addresses"),
    ("remove_tools", "Remove the old tools"),
    ("install_tools", "Install the new tools"),
    ("wait_for_first_boot", "Wait for the first boot"),
    ("disk_controller", "Disk controller"),
    ("adapter_model", "Adapter model"),
)


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "-" if value is None else str(value)


def _items(title: str, items: Any) -> list[str]:
    return ["", f"{title}:", *(f"  - {item.get('text')}" for item in items)] if items else []


def _guest(guest: Mapping[str, Any]) -> list[str]:
    name = guest.get("name") or "not recorded"
    if not guest.get("inspected"):
        return ["", "Guest, as the restore point records it:", f"  {name}"]
    build = f", build {guest['version']}" if guest.get("family") == "windows" else ""
    return ["", "Guest, as its disks tell:", f"  {name}{build}, {guest.get('architecture')}"]


def _vm(vm: Mapping[str, Any]) -> list[str]:
    cpus = int(vm.get("sockets") or 0) * int(vm.get("cores_per_socket") or 0)
    features = [name for key, name in (("secure_boot", "Secure Boot"), ("tpm", "a new TPM")) if vm.get(key)]
    firmware = ", ".join([str(vm.get("firmware") or "").upper(), *features])
    lines = ["", "New VM:", f"  {firmware}, {cpus} vCPU, {human_size(int(vm.get('memory_mb') or 0) << 20)} of memory"]
    for disk in vm.get("disks") or []:
        boot = ", boot disk" if disk.get("boot") else ""
        lines.append(
            f"  {disk.get('label')}: {human_size(disk.get('capacity_bytes'))} on {disk.get('target_datastore')}{boot}"
        )
    for adapter in vm.get("adapters") or []:
        vlan = f", VLAN {adapter['vlan']}" if adapter.get("vlan") else ""
        network = adapter.get("target_network") or "no network"
        lines.append(f"  {adapter.get('label')}: {network}, MAC address {adapter.get('mac_address') or 'new'}{vlan}")
    return lines


def report_lines(report: Mapping[str, Any]) -> list[str]:
    conversion = report.get("conversion") or {}
    lines = [f"Restore from {conversion.get('source_platform')} to {conversion.get('target_platform')}"]
    lines += [f"  {name}: {_shown(conversion.get(key))}" for key, name in CHOICES]
    lines += _guest(report.get("guest") or {})
    if report.get("target_vm"):
        lines += _vm(report["target_vm"])
    lines += _items("Refused", report.get("refusals"))
    if not report.get("allowed") and report.get("disk_only_possible"):
        lines.append("  The disks can be restored alone, with --convert disk-only.")
    lines += _items("Warnings", report.get("warnings"))
    lines += _items("Not carried over", report.get("not_carried"))
    return lines
