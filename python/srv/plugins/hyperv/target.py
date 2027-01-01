# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Hyper-V as the target of a restore from another platform."""

from __future__ import annotations

from dataclasses import replace

from ...services.engine import conversion_choices, target_hardware, vm_description

LABEL = "Hyper-V"
SYNTHETIC = target_hardware.Model("synthetic", "synthetic", 8)
GENERATION_2 = target_hardware.TargetRules(
    label=LABEL,
    controllers=(target_hardware.Model("scsi", "SCSI", 256),),
    adapters=(SYNTHETIC,),
    sector_sizes=(512, 4096),
    largest_disk=64 * target_hardware.TIB,
    mac_problem=target_hardware.multicast_problem,
)
# A BIOS guest becomes a VM of Generation 1: it boots from an IDE disk and can have the old emulated adapters.
GENERATION_1 = replace(
    GENERATION_2,
    controllers=(target_hardware.Model("scsi", "SCSI", 257),),
    adapters=(SYNTHETIC, target_hardware.Model("legacy", "legacy", 4)),
)


def hardware_rules(vm: vm_description.VmDescription) -> target_hardware.TargetRules:
    return GENERATION_2 if vm.firmware == "efi" else GENERATION_1


def plan_target(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> target_hardware.TargetPlan:
    # Without a choice the cluster role follows the source VM, as in a restore on Hyper-V.
    warnings = target_hardware.high_availability(vm, LABEL) if choices.cluster_role is False else ()
    return target_hardware.plan(hardware_rules(vm), vm, choices, warnings)
