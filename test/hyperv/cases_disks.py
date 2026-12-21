# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Disks of every format and layout that Hyper-V has for a VM.

from cases import case
from lab import CheckFailed
from steps import backup, notes_of, restore_new, vm_with_job


@case(
    "disks-kinds",
    "a fixed, a 4K, a VHD and a 1 MiB block disk: backed up, and restored with the layout they had",
    "disks",
)
def disks_kinds(lab):
    disks = [
        {"name": "d1", "gib": 1, "block_mib": 1},
        {"name": "d2", "gib": 1, "fixed": True},
        {"name": "d3", "gib": 1, "sector": 4096},
        {"name": "d4", "gib": 1, "format": "vhd"},
    ]
    with vm_with_job(lab, "kinds", disks=disks) as vm:
        for name in ("d1", "d2", "d3", "d4"):
            vm.write(f"a{name}", disk=name, files=1)
        first = backup(lab, vm, "full", "Full")
        for name in ("d1", "d2", "d3", "d4"):
            vm.write(f"b{name}", disk=name, data_mib=32, files=1)
        vm.remember("2")
        second = backup(lab, vm, "incremental", "Incremental")
        vm.expect_clean("incremental", reference_points=1)
        before = {disk["slot"]: disk for disk in vm.disks()}
        _, copy = restore_new(lab, vm, second, vm.expected["2"], "incremental", keep=True)
        after = {disk["slot"]: disk for disk in copy.disks()}
        if set(after) != set(before):
            raise CheckFailed(f"the restored VM has its disks at {sorted(after)}, the source at {sorted(before)}")
        for slot, disk in before.items():
            # A VHD comes back as a VHDX with that format's own block size; everything else keeps its layout.
            keys = ("size", "type", "sector") + (
                ("block",) if disk["format"] == "VHDX" and disk["type"] == "Dynamic" else ()
            )
            changed = {key: (disk[key], after[slot][key]) for key in keys if disk[key] != after[slot][key]}
            if changed or after[slot]["format"] != "VHDX" or after[slot]["parent"]:
                raise CheckFailed(f"disk {slot} was restored with another layout: {changed or after[slot]}")
        lab.log("  the restored disks have the layout of the source's")
        return notes_of(first, second)
