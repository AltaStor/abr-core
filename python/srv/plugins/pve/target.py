# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Proxmox VE as the target of a restore from another platform."""

from __future__ import annotations

from ...services.engine import conversion_choices, target_hardware, vm_description

LABEL = "Proxmox VE"
VIRTIO_SCSI = target_hardware.Model("virtio-scsi", "VirtIO SCSI", 31)
RULES = target_hardware.TargetRules(
    label=LABEL,
    controllers=(VIRTIO_SCSI, target_hardware.Model("sata", "SATA", 6)),
    adapters=(target_hardware.Model("virtio", "VirtIO", 32), target_hardware.Model("e1000e", "E1000E", 32)),
    sector_sizes=(512,),
    largest_disk=None,
    mac_problem=target_hardware.multicast_problem,
)


def hardware_rules(_vm: vm_description.VmDescription) -> target_hardware.TargetRules:
    return RULES


def plan_target(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> target_hardware.TargetPlan:
    warnings = target_hardware.high_availability(vm, LABEL)
    if (
        not choices.adapts
        and target_hardware.guest_family(vm) == target_hardware.WINDOWS
        and choices.disk_controller in (None, VIRTIO_SCSI.id)
    ):
        text = "Windows boots from VirtIO SCSI only with the drivers of virtio-win: without them, take the disk controller sata"
        warnings += (target_hardware.Finding("controller_driver", text),)
    return target_hardware.plan(RULES, vm, choices, warnings)
