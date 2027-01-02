# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""vSphere as the target of a restore from another platform."""

from __future__ import annotations

import re

from ...services.engine import conversion_choices, target_hardware, vm_description
from .vcenter_hardware import manual_mac_problem

LABEL = "VMware"
# Four controllers with 15 disks each, which every supported version of ESXi takes
LSI_SAS = target_hardware.Model("lsi-sas", "LSI Logic SAS", 60)
PVSCSI = target_hardware.Model("pvscsi", "PVSCSI", 60)
NVME = target_hardware.Model("nvme", "NVMe", 60)
WINDOWS_WITH_PVSCSI = re.compile(r"20(22|25)")


def _mac_problem(mac: str) -> str | None:
    # vCenter takes any address, also one no adapter can have, and ESXi then does not power the VM on.
    return target_hardware.multicast_problem(mac) or manual_mac_problem(mac)


def hardware_rules(vm: vm_description.VmDescription) -> target_hardware.TargetRules:
    linux = target_hardware.guest_family(vm) == target_hardware.LINUX
    return target_hardware.TargetRules(
        label=LABEL,
        controllers=(PVSCSI, LSI_SAS, NVME) if linux else (LSI_SAS, PVSCSI, NVME),
        adapters=(target_hardware.Model("vmxnet3", "VMXNET3", 10), target_hardware.Model("e1000e", "E1000E", 10)),
        sector_sizes=(512,),
        largest_disk=62 * target_hardware.TIB,
        mac_problem=_mac_problem,
        adapter_vlans=False,
    )


def plan_target(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> target_hardware.TargetPlan:
    warnings = list(target_hardware.high_availability(vm, LABEL))
    tagged = [f"{adapter.label} (VLAN {adapter.vlan})" for adapter in vm.adapters if adapter.vlan]
    if tagged:
        text = (
            f"On VMware the port group has the VLAN, not the adapter: map {', '.join(tagged)} to a port group with it"
        )
        warnings.append(target_hardware.Finding("vlan_in_port_group", text))
    if vm.tpm:
        text = "vCenter adds the new TPM only when it has a key provider: without one the VM has no TPM"
        warnings.append(target_hardware.Finding("tpm_needs_key_provider", text))
    windows = target_hardware.guest_family(vm) == target_hardware.WINDOWS
    if windows and choices.disk_controller == PVSCSI.id and not WINDOWS_WITH_PVSCSI.search(vm.guest_os):
        text = "Windows has its own driver for PVSCSI from Windows Server 2022 on: an older one does not boot from it"
        warnings.append(target_hardware.Finding("controller_driver", text))
    return target_hardware.plan(hardware_rules(vm), vm, choices, tuple(warnings))
