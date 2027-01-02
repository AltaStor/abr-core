# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The VM a target platform gives a restore from another platform, and what speaks against it.

Each platform has the rules: the controller and adapter models it offers, the first one its default, and its limits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from python.srv.services.engine import conversion_choices, vm_description

WINDOWS, LINUX = "windows", "linux"
LINUX_NAME = re.compile(r"linux|ubuntu|debian|red hat|centos|suse|fedora", re.IGNORECASE)
TIB = 1 << 40


@dataclass(frozen=True)
class Finding:
    """code is stable, text is for the user."""

    code: str
    text: str


@dataclass(frozen=True)
class Model:
    """limit is the number of disks or adapters of this model a VM can have."""

    id: str
    name: str
    limit: int


@dataclass(frozen=True)
class TargetRules:
    label: str
    controllers: tuple[Model, ...]
    adapters: tuple[Model, ...]
    sector_sizes: tuple[int, ...]
    largest_disk: int | None
    # Why the platform does not take a MAC address, or None
    mac_problem: Callable[[str], str | None]
    # Whether an adapter has a VLAN of its own, and not its network
    adapter_vlans: bool = True


@dataclass(frozen=True)
class TargetPlan:
    """vlans is the VLAN of each adapter in their order, None for no VLAN."""

    controller: Model
    adapter: Model
    vlans: tuple[int | None, ...]
    refusals: tuple[Finding, ...]
    warnings: tuple[Finding, ...]


def guest_family(vm: vm_description.VmDescription) -> str:
    """windows, linux, or an empty text when neither the inspection nor the recorded name of the guest tells."""
    if vm.guest is not None:
        return vm.guest.family
    return WINDOWS if "windows" in vm.guest_os.lower() else LINUX if LINUX_NAME.search(vm.guest_os) else ""


def multicast_problem(mac: str) -> str | None:
    return f"{mac} is a multicast address, which no adapter can have" if int(mac[:2], 16) & 1 else None


def unknown_mac(vm: vm_description.VmDescription) -> list[str]:
    return [adapter.label or "a network adapter" for adapter in vm.adapters if not adapter.mac]


def mac_findings(rules: TargetRules, vm: vm_description.VmDescription) -> list[Finding]:
    """Why the VM cannot keep its MAC addresses on the target."""
    found = []
    missing = unknown_mac(vm)
    if not vm.adapters:
        found.append(
            Finding("mac_not_recorded", "The restore point has no network adapters, so no MAC address to keep")
        )
    elif missing:
        found.append(
            Finding("mac_not_recorded", f"The restore point records no MAC address to keep for {', '.join(missing)}")
        )
    for adapter in vm.adapters:
        problem = rules.mac_problem(adapter.mac) if adapter.mac else None
        if problem:
            found.append(Finding("mac_refused", f"{adapter.label} cannot keep its MAC address: {problem}"))
    return found


def _chosen(models: tuple[Model, ...], wanted: str | None, name: str, label: str) -> Model:
    if wanted is None:
        return models[0]
    for model in models:
        if model.id == wanted:
            return model
    offered = ", ".join(model.id for model in models)
    raise conversion_choices.invalid(f"{label} takes {name} {offered} for this VM, not {wanted}", value=wanted)


def _disk_refusals(rules: TargetRules, vm: vm_description.VmDescription, controller: Model) -> list[Finding]:
    if not vm.disks:
        return [Finding("no_disks", "The restore point holds no disk")]
    found = []
    for disk in vm.disks:
        if disk.logical_sector_size not in rules.sector_sizes:
            text = f"{disk.label} has sectors of {disk.logical_sector_size} bytes, which {rules.label} does not offer"
            found.append(Finding("sector_size", f"{text}: the guest would not find its partitions"))
        if rules.largest_disk and disk.capacity_bytes > rules.largest_disk:
            size = f"{disk.capacity_bytes / TIB:.1f} TiB"
            limit = f"{rules.largest_disk / TIB:.0f} TiB"
            found.append(Finding("disk_too_large", f"{disk.label} has {size}, and {rules.label} takes up to {limit}"))
    if len(vm.disks) > controller.limit:
        text = (
            f"The VM has {len(vm.disks)} disks, and {rules.label} takes up to {controller.limit} on {controller.name}"
        )
        found.append(Finding("too_many_disks", text))
    return found


def _guest_refusals(vm: vm_description.VmDescription) -> list[Finding]:
    """What rules out a change of the guest, but not a copy of its disks."""
    found = []
    if vm.disks and vm.boot_disk is None:
        found.append(
            Finding(
                "no_boot_disk", "The disk the VM boots from is not in the restore point, so its guest cannot be changed"
            )
        )
    if any(item.code == "shielded" for item in vm.not_carried):
        found.append(
            Finding("shielded_vm", "The VM is shielded: its disks are encrypted, so its guest cannot be changed")
        )
    return found


def _guest_warnings(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> list[Finding]:
    family = guest_family(vm)
    if not choices.adapts:
        text = "Nothing in the guest is changed: it may not boot on the new hardware, and its network may need new settings"
        return [Finding("guest_not_adapted", text)]
    found = []
    if not family:
        name = f"its name is {vm.guest_os}" if vm.guest_os else "the restore point does not name it"
        text = f"ABR changes Windows and Linux guests, and cannot tell yet that this is one: {name}"
        found.append(Finding("guest_unknown", text))
    interfaces = [interface for adapter in vm.adapters for interface in adapter.interfaces]
    if choices.network == conversion_choices.KEEP and vm.adapters:
        # A platform that does not tell where an address came from leaves the question open.
        if not interfaces or any(interface.dhcp is not True and interface.addresses for interface in interfaces):
            text = (
                "The guest keeps its static addresses: while the source VM runs on the same network, the two conflict"
            )
            found.append(Finding("static_addresses_kept", text))
        if family == WINDOWS and not interfaces and len(vm.adapters) > 1:
            text = (
                "The restore point does not tell which network settings belong to which adapter: they are matched by the "
                "order of the adapters"
            )
            found.append(Finding("adapters_matched_by_order", text))
    return found


def _common_warnings(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> list[Finding]:
    found = []
    if choices.keep_mac and vm.adapters:
        text = (
            "The VM keeps its MAC addresses: while the source VM runs on the same network, both lose their connection"
        )
        found.append(Finding("mac_addresses_kept", text))
    if guest_family(vm) == WINDOWS:
        text = "Windows may ask for its activation again on the new hardware"
        if vm.platform == "hyper-v":
            text += ", and a key for automatic activation of VMs (AVMA) works on Hyper-V hosts only"
        found.append(Finding("windows_activation", text))
    if vm.tpm:
        text = (
            "The VM gets a new, empty TPM: what the guest keeps in the old one, such as the keys of BitLocker, does not "
            "come along"
        )
        found.append(Finding("tpm_new", text))
    return found


def _vlans(
    rules: TargetRules, vm: vm_description.VmDescription, choices: conversion_choices.Choices
) -> list[int | None]:
    if rules.adapter_vlans:
        return [choices.vlans.get(position, adapter.vlan) for position, adapter in enumerate(vm.adapters)]
    if choices.vlans:
        raise conversion_choices.invalid(
            f"On {rules.label} the network has the VLAN, not the adapter: map the adapter to a network with that VLAN"
        )
    return [None] * len(vm.adapters)


def _vlan_warnings(
    rules: TargetRules, vm: vm_description.VmDescription, choices: conversion_choices.Choices
) -> list[Finding]:
    if not rules.adapter_vlans or vm.platform != "vsphere":
        return []
    open_question = [adapter.label for position, adapter in enumerate(vm.adapters) if position not in choices.vlans]
    if not open_question:
        return []
    text = (
        f"On VMware the port group has the VLAN, and the restore point does not record it: {', '.join(open_question)} "
        "will have none. Choose one if the new network needs it"
    )
    return [Finding("vlan_not_recorded", text)]


def plan(
    rules: TargetRules,
    vm: vm_description.VmDescription,
    choices: conversion_choices.Choices,
    platform_warnings: tuple[Finding, ...] = (),
) -> TargetPlan:
    controller = _chosen(rules.controllers, choices.disk_controller, "the disk controllers", rules.label)
    adapter = _chosen(rules.adapters, choices.adapter_model, "the network adapter models", rules.label)
    refusals = _disk_refusals(rules, vm, controller)
    if len(vm.adapters) > adapter.limit:
        text = f"The VM has {len(vm.adapters)} network adapters, and {rules.label} takes up to {adapter.limit}"
        refusals.append(Finding("too_many_adapters", text))
    if choices.keep_mac:
        refusals += mac_findings(rules, vm)
    if choices.adapts:
        refusals += _guest_refusals(vm)
    return TargetPlan(
        controller=controller,
        adapter=adapter,
        vlans=tuple(_vlans(rules, vm, choices)),
        refusals=tuple(refusals),
        warnings=(
            *_guest_warnings(vm, choices),
            *_common_warnings(vm, choices),
            *_vlan_warnings(rules, vm, choices),
            *platform_warnings,
        ),
    )


def high_availability(vm: vm_description.VmDescription, label: str) -> tuple[Finding, ...]:
    if not vm.highly_available:
        return ()
    return (
        Finding(
            "high_availability", f"The source VM is highly available, the new one on {label} is not until you add it"
        ),
    )
