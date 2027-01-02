# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Restoring a VM on another platform than the one it was backed up on."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from types import ModuleType
from typing import Any, Mapping

from python.srv.convert import payloads, profiles, support
from python.srv.services.api_errors import api_error
from python.srv.services.engine import (
    conversion_choices,
    target_hardware,
    vm_description,
    vm_platforms,
)

# The targets whose plugin can write a VM of another platform. The others are checked and reported, but not started.
READY_TARGETS = frozenset({"mock"})


@dataclass(frozen=True)
class Assessment:
    """What a restore to another platform would do. vm and plan are None when the restore point describes no VM.

    needs_guest tells that the disks have to be read before the restore can be judged: nothing rules it out so far, and
    it changes the guest.
    """

    source: str
    target: str
    choices: conversion_choices.Choices
    vm: vm_description.VmDescription | None
    plan: target_hardware.TargetPlan | None
    refusals: tuple[target_hardware.Finding, ...]
    warnings: tuple[target_hardware.Finding, ...]
    disk_only_possible: bool
    needs_guest: bool = False


def describe_vm(manifest: Mapping[str, Any]) -> vm_description.VmDescription:
    """The VM of a restore point in the terms of every platform.

    It needs the manifest alone: the inventory the VM was backed up on can be gone.
    """
    kind = str(manifest.get("hypervisor_kind") or "")
    if kind == "vcenter":
        from python.srv.plugins.vcenter import vcenter_describe as platform
    elif kind == "hyper-v":
        from python.srv.plugins.hyperv import describe as platform
    elif kind == "proxmox-ve":
        from python.srv.plugins.pve import describe as platform
    else:
        raise vm_description.VmDescriptionError(
            f"The restore point comes from {kind or 'an unknown platform'}, whose VMs cannot be restored on another one"
        )
    return platform.describe_vm(manifest)


def _target_platform(target: str) -> ModuleType:
    if target == "vsphere":
        from python.srv.plugins.vcenter import vcenter_target as platform
    elif target == "hyper-v":
        from python.srv.plugins.hyperv import target as platform
    elif target == "proxmox-ve":
        from python.srv.plugins.pve import target as platform
    elif target == "mock":
        from python.srv.plugins import mock_target as platform
    else:
        raise conversion_choices.invalid(f"No VM of another platform can be restored to {vm_platforms.label(target)}")
    return platform


def _not_ready(target: str) -> tuple[target_hardware.Finding, ...]:
    if target in READY_TARGETS:
        return ()
    text = f"This version cannot write a VM of another platform to {vm_platforms.label(target)} yet"
    return (target_hardware.Finding("target_not_ready", text),)


def assess(
    manifest: Mapping[str, Any],
    target: str,
    block: Any,
    *,
    keep_mac: bool | None = None,
    power_on: bool = False,
    cluster_role: bool | None = None,
    vlans: Mapping[int, int | None] | None = None,
) -> Assessment:
    platform = _target_platform(target)
    source = vm_platforms.platform_of_kind(manifest.get("hypervisor_kind"))
    vm, undescribed = None, ()
    try:
        vm = describe_vm(manifest)
    except vm_description.VmDescriptionError as exc:
        undescribed = (target_hardware.Finding("vm_not_described", str(exc)),)
    choices = conversion_choices.parse(
        block,
        keep_mac=keep_mac,
        mac_available=vm is not None and not target_hardware.mac_findings(platform.hardware_rules(vm), vm),
        power_on=power_on,
        cluster_role=cluster_role,
        vlans=vlans,
    )
    if vm is None:
        return Assessment(source, target, choices, None, None, undescribed, (), False)
    return _judged(source, target, choices, vm)


def with_guest(assessment: Assessment, found: Mapping[str, Any], store: payloads.Store) -> Assessment:
    """The assessment once the disks were read. found is the answer of the inspection, and store has what the server
    gives to a Windows guest."""
    vm, systems = assessment.vm, found["systems"]
    if systems:
        system = systems[0]
        guest = vm_description.GuestSystem(
            family=system["family"],
            name=system["name"],
            version=str(system["build"] or system["version"]),
            architecture=system["architecture"],
        )
        vm = replace(vm, guest=guest)
    judged = _judged(assessment.source, assessment.target, assessment.choices, vm)
    refused, warned = support.refusals(found), support.warnings(found)
    profile = profiles.platform(assessment.target)
    if not refused and profile is not None:
        boot = profile.boot_hardware(judged.plan.controller.id, vm.firmware)
        network = profile.network_hardware(judged.plan.adapter.id) if vm.adapters else profiles.Hardware()
        installs = assessment.choices.install_tools
        refused, lacking = support.hardware_problems(found, boot, network, profile, installs_tools=installs)
        warned += lacking
        if systems[0]["family"] == profiles.WINDOWS:
            absent, doubtful = payloads.problems(store, profile)
            refused, warned = [*refused, *absent], [*warned, *doubtful]
    return replace(
        judged,
        refusals=(*judged.refusals, *(target_hardware.Finding(*problem) for problem in refused)),
        warnings=(*judged.warnings, *(target_hardware.Finding(*problem) for problem in warned)),
        needs_guest=False,
    )


def without_guest(assessment: Assessment, code: str, text: str) -> Assessment:
    """The assessment when the disks could not be read, or not yet: a guest nobody has seen is not changed."""
    refusals = (*assessment.refusals, target_hardware.Finding(code, text))
    return replace(assessment, refusals=refusals, needs_guest=False)


def _judged(
    source: str, target: str, choices: conversion_choices.Choices, vm: vm_description.VmDescription
) -> Assessment:
    platform = _target_platform(target)
    plan = platform.plan_target(vm, choices)
    disks_alone = replace(
        choices,
        mode=conversion_choices.DISK_ONLY,
        network=None,
        remove_tools=False,
        install_tools=False,
        wait_for_first_boot=False,
    )
    not_ready = _not_ready(target)
    return Assessment(
        source=source,
        target=target,
        choices=choices,
        vm=vm,
        plan=plan,
        refusals=(*plan.refusals, *not_ready),
        warnings=plan.warnings,
        disk_only_possible=not not_ready and not platform.plan_target(vm, disks_alone).refusals,
        needs_guest=choices.adapts and not plan.refusals and not not_ready,
    )


def task_parameters(assessment: Assessment) -> dict[str, Any]:
    """What the session keeps of the choices, with the target's defaults filled in."""
    choices, plan = assessment.choices, assessment.plan
    return {
        "source_platform": assessment.source,
        "target_platform": assessment.target,
        "mode": choices.mode,
        "network": choices.network,
        "preserve_mac_addresses": choices.keep_mac,
        "remove_tools": choices.remove_tools,
        "install_tools": choices.install_tools,
        "wait_for_first_boot": choices.wait_for_first_boot,
        "disk_controller": plan.controller.id if plan else choices.disk_controller,
        "adapter_model": plan.adapter.id if plan else choices.adapter_model,
        "adapter_vlans": _adapter_vlans(assessment),
    }


def _adapter_vlans(assessment: Assessment) -> list[dict[str, Any]]:
    """The VLAN of each adapter in their order. Empty where the target's networks have them."""
    vm, plan = assessment.vm, assessment.plan
    if vm is None or plan is None or not _target_platform(assessment.target).hardware_rules(vm).adapter_vlans:
        return []
    return [{"adapter": adapter.label, "vlan": vlan} for adapter, vlan in zip(vm.adapters, plan.vlans)]


def summary(assessment: Assessment) -> str:
    choices = assessment.choices
    text = f"from {vm_platforms.label(assessment.source)} to {vm_platforms.label(assessment.target)}, "
    if choices.adapts:
        text += f"the guest adapted, {'static addresses kept' if choices.network == conversion_choices.KEEP else 'switched to DHCP'}"
    else:
        text += "the disks alone"
    return text + (", MAC addresses kept" if choices.keep_mac else ", new MAC addresses")


def report(
    assessment: Assessment,
    networks: Mapping[int, str],
    datastores: Mapping[str, str],
    inspection: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The report before the restore. networks is the target network of each adapter by its position, datastores the
    target datastore of each disk by its label. inspection is the state of the session that reads the guest, None when
    the report needs none."""
    vm = assessment.vm
    warnings = list(assessment.warnings)
    adapters = vm.adapters if vm is not None else ()
    unconnected = [item.label for position, item in enumerate(adapters) if item.network and not networks.get(position)]
    if unconnected:
        text = f"The target inventory lists no network, so {', '.join(unconnected)} will not be connected to one"
        warnings.append(target_hardware.Finding("adapter_without_network", text))
    not_carried = [asdict(item) for item in vm.not_carried] if vm is not None else []
    return {
        "allowed": not assessment.refusals and not assessment.needs_guest,
        "needs_confirmation": bool(warnings or not_carried),
        "disk_only_possible": assessment.disk_only_possible,
        "refusals": [asdict(item) for item in assessment.refusals],
        "warnings": [asdict(item) for item in warnings],
        "not_carried": not_carried,
        "conversion": task_parameters(assessment),
        "guest": None if vm is None else {**_guest(vm), "inspection": dict(inspection) if inspection else None},
        "target_vm": None if vm is None else _target_vm(assessment, vm, networks, datastores),
    }


def _guest(vm: vm_description.VmDescription) -> dict[str, Any]:
    guest = vm.guest
    return {
        "name": guest.name if guest else vm.guest_os,
        "family": target_hardware.guest_family(vm) or None,
        "inspected": guest is not None,
        "version": guest.version if guest else None,
        "architecture": guest.architecture if guest else None,
    }


def _target_vm(
    assessment: Assessment, vm: vm_description.VmDescription, networks: Mapping[int, str], datastores: Mapping[str, str]
) -> dict[str, Any]:
    return {
        "firmware": vm.firmware,
        "secure_boot": vm.secure_boot,
        "tpm": vm.tpm,
        "sockets": vm.sockets,
        "cores_per_socket": vm.cores_per_socket,
        "memory_mb": vm.memory_mb,
        "disks": [
            {
                "label": disk.label,
                "capacity_bytes": disk.capacity_bytes,
                "boot": disk.boot,
                "target_datastore": datastores.get(disk.label),
            }
            for disk in vm.disks
        ],
        "adapters": [
            {
                "label": adapter.label,
                "source_network": adapter.network or None,
                "target_network": networks.get(position),
                # A new address is made with the VM.
                "mac_address": adapter.mac if assessment.choices.keep_mac else None,
                "vlan": assessment.plan.vlans[position] if assessment.plan is not None else None,
            }
            for position, adapter in enumerate(vm.adapters)
        ],
    }


def context(manifest: Mapping[str, Any], target: str) -> dict[str, Any]:
    """What the user can choose for a restore to the target platform, and what speaks against it already."""
    platform = _target_platform(target)
    assessment = assess(manifest, target, {})
    disks_alone = assess(manifest, target, {"mode": conversion_choices.DISK_ONLY})
    vm = assessment.vm
    rules = platform.hardware_rules(vm) if vm is not None else None
    mac_problems = target_hardware.mac_findings(rules, vm) if rules is not None else list(assessment.refusals)
    return {
        "source_platform": assessment.source,
        "target_platform": target,
        "refusals": [asdict(item) for item in assessment.refusals],
        "disk_only_refusals": [asdict(item) for item in disks_alone.refusals],
        "not_carried": [asdict(item) for item in vm.not_carried] if vm is not None else [],
        "disk_controllers": [{"id": item.id, "name": item.name} for item in rules.controllers] if rules else [],
        "adapter_models": [{"id": item.id, "name": item.name} for item in rules.adapters] if rules else [],
        "supports_adapter_vlans": rules is not None and rules.adapter_vlans,
        "defaults": {
            key: value
            for key, value in task_parameters(assessment).items()
            if key not in ("source_platform", "target_platform", "preserve_mac_addresses")
        },
        "preserve_mac_addresses": assessment.choices.keep_mac,
        "preserve_mac_problem": "; ".join(item.text for item in mac_problems) or None,
    }


def own_disks(manifest: Mapping[str, Any], disks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The disks of a restore point, as the restore context lists them, that a VM of another platform gets: not the
    disks of the firmware and the TPM."""
    try:
        vm = describe_vm(manifest)
    except vm_description.VmDescriptionError:
        return disks
    labels = {disk.name: disk.label for disk in vm.disks}
    kept = []
    for entry, disk in zip(vm_description.entries(manifest.get("disks")), disks):
        name = next((str(entry[key]) for key in ("drive", "slot", "disk_label") if entry.get(key)), "")
        if name in labels:
            kept.append({**disk, "label": labels[name]})
    return kept


def ensure_allowed(found: Mapping[str, Any], *, accepted: bool) -> None:
    """Refuses a restore whose report refuses it, or has warnings nobody accepted."""
    target = vm_platforms.label(str(found["conversion"]["target_platform"]))
    if not found["allowed"]:
        reasons = "; ".join(item["text"] for item in found["refusals"])
        hint = ". Its disks can be restored alone, in disk-only mode" if found["disk_only_possible"] else ""
        raise api_error(
            409, "conversion_refused", f"The restore to {target} is refused: {reasons}{hint}", report=dict(found)
        )
    if found["needs_confirmation"] and not accepted:
        count = len(found["warnings"]) + len(found["not_carried"])
        raise api_error(
            409,
            "conversion_not_confirmed",
            f"The restore to {target} has {count} warning(s) to confirm first: read them in the report and start it "
            "again with conversion.accept_warnings",
            report=dict(found),
        )
