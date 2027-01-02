# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Which inventory record a VM of vCenter has, and which VM a record means.

A name repeats in other folders and datacenters, and a clone or an imported OVF may have the BIOS UUID of its source.
Only the instance UUID is unique within a vCenter, and the MoRef names the VM as long as it stays registered."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)


class FoundVm(NamedTuple):
    moref: str
    bios_uuid: str
    instance_uuid: str
    name: str


def _age(moref: str) -> int:
    """vCenter numbers its VMs in the order they were registered."""
    digits = re.search(r"\d+$", moref)
    return int(digits.group()) if digits else 0


def with_recorded_uuids(found: Sequence[FoundVm], known: Mapping[str, Mapping[str, Any]]) -> list[FoundVm]:
    recorded = {
        (str(record.get("moref") or ""), str(record.get("name") or "")): str(record.get("instance_uuid") or "")
        for record in known.values()
    }
    return [vm if vm.instance_uuid else vm._replace(instance_uuid=recorded.get((vm.moref, vm.name), "")) for vm in found]


def inventory_ids(found: Sequence[FoundVm], known: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The ID of each VM's inventory record, in the order of the VMs. known holds the records of the last scan by ID.

    The ID is the BIOS UUID, which jobs and restore points have always used.
    A VM whose BIOS UUID another VM holds gets its instance UUID, so that each has a record of its own.
    A VM keeps the ID it has, and does not get the ID of a VM deleted since the last scan, whose jobs would go over to it."""
    ids = [""] * len(found)
    taken: set[str] = set()

    recorded: dict[tuple[str, str], str] = {}
    for vm_id, record in known.items():
        instance_uuid = str(record.get("instance_uuid") or "").lower()
        if instance_uuid:
            recorded[instance_uuid, str(record.get("moref") or "")] = vm_id
            recorded.setdefault((instance_uuid, ""), vm_id)
    for by_moref in (True, False):
        for index, vm in enumerate(found):
            vm_id = recorded.get((vm.instance_uuid.lower(), vm.moref if by_moref else "")) if not ids[index] else None
            if vm_id and vm_id not in taken:
                ids[index] = vm_id
                taken.add(vm_id)

    def of_another_vm(vm: FoundVm) -> bool:
        record = known.get(vm.bios_uuid) or {}
        instance_uuid = str(record.get("instance_uuid") or "").lower()
        return bool(instance_uuid and vm.instance_uuid) and (
            instance_uuid != vm.instance_uuid.lower() and str(record.get("moref") or "") != vm.moref
        )

    def claim(index: int) -> tuple[bool, int]:
        # A record from before the instance UUID was kept belongs to the VM with its name, or else to the oldest one
        vm = found[index]
        return str((known.get(vm.bios_uuid) or {}).get("name") or "") != vm.name, _age(vm.moref)

    for index in sorted((index for index, vm_id in enumerate(ids) if not vm_id), key=claim):
        vm = found[index]
        choices = ["" if of_another_vm(vm) else vm.bios_uuid, vm.instance_uuid, f"{vm.bios_uuid or vm.instance_uuid or 'vm'}-{vm.moref}"]
        ids[index] = next((choice for choice in choices if choice and choice not in taken), choices[-1])
        taken.add(ids[index])
        if vm.bios_uuid and ids[index] != vm.bios_uuid:
            logger.info("VM '%s' (%s) has the BIOS UUID of another VM, so its inventory ID is %s", vm.name, vm.moref, ids[index])
    return ids


def recorded_identity(resource: Mapping[str, Any]) -> dict[str, str]:
    """What an inventory record knows to find its VM by. A record from before this was kept has the BIOS UUID as its ID."""
    payload = resource.get("payload") if isinstance(resource.get("payload"), Mapping) else {}
    moref, instance_uuid = str(payload.get("moref") or ""), str(payload.get("instance_uuid") or "")
    if moref or instance_uuid:
        return {"moref": moref, "instance_uuid": instance_uuid}
    return {"bios_uuid": str(resource.get("external_id") or "")}
