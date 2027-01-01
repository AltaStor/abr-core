# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The mock platform as the target of a restore from another platform: it takes every VM and writes nothing."""

from __future__ import annotations

from ..services.engine import conversion_choices, target_hardware, vm_description

RULES = target_hardware.TargetRules(
    label="Mock",
    controllers=(target_hardware.Model("scsi", "SCSI", 64),),
    adapters=(target_hardware.Model("virtual", "virtual", 16),),
    sector_sizes=(512, 4096),
    largest_disk=None,
    mac_problem=target_hardware.multicast_problem,
)


def hardware_rules(_vm: vm_description.VmDescription) -> target_hardware.TargetRules:
    return RULES


def plan_target(vm: vm_description.VmDescription, choices: conversion_choices.Choices) -> target_hardware.TargetPlan:
    return target_hardware.plan(RULES, vm, choices)
