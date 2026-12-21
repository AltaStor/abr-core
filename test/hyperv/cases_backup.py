# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Backups: chains of fulls and incrementals, encryption, both VM generations, a VM that is off, a VM with checkpoints of
# its own, and disks that were added or resized since the last backup.

import secrets

from cases import case
from lab import CheckFailed
from steps import backup, notes_of, restore_new, vm_with_job
from windows import WindowsVm


def expect_consistency(session, wanted, label):
    if session.get("consistency") != wanted:
        raise CheckFailed(
            f"{label}: the backup is {session.get('consistency')} consistent "
            f"({session.get('consistency_reason')}), expected {wanted}"
        )


@case(
    "backup-chain",
    "full, incremental, one with no changes, synthetic full and incremental on S3, restored to both " "hosts",
    "backup",
)
def backup_chain(lab):
    with vm_with_job(lab, "chain") as vm:
        vm.write("a", data_mib=96)
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        expect_consistency(first, "application", "full")
        vm.expect_clean("full", reference_points=1)
        vm.write("b", data_mib=48)
        vm.remember("2")
        second = backup(
            lab, vm, "incremental", "Incremental", disks={"SCSI0:0": "incremental", "SCSI0:1": "incremental"}
        )
        third = backup(lab, vm, "incremental with no changes", "Incremental")
        if int(third.get("transferred_bytes") or 0) > 32 << 20:
            raise CheckFailed(f"the incremental with no changes stored {third.get('transferred_bytes')} bytes")
        synthetic = backup(lab, vm, "synthetic full", "Full", synthetic=True)
        vm.write("c", data_mib=32)
        vm.remember("5")
        fifth = backup(lab, vm, "incremental after the synthetic full", "Incremental")
        # One reference point stays, that of the newest backup, whatever the kinds of the backups before it.
        vm.expect_clean("the chain", reference_points=1)
        restore_new(lab, vm, first, vm.expected["1"], "full")
        restore_new(lab, vm, third, vm.expected["2"], "incremental with no changes", lab.other_host(vm.host.name).name)
        restore_new(lab, vm, synthetic, vm.expected["2"], "synthetic full")
        restore_new(
            lab, vm, fifth, vm.expected["5"], "incremental on the synthetic full", lab.other_host(vm.host.name).name
        )
        return notes_of(first, second, third, synthetic, fifth)


@case(
    "backup-smb",
    "full, incremental, synthetic full and incremental on an SMB share, restored to both hosts",
    "backup",
    "smb",
)
def backup_smb(lab):
    with vm_with_job(lab, "smb", repository_key="smb") as vm:
        vm.write("a", data_mib=96)
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        vm.write("b", data_mib=48)
        vm.remember("2")
        second = backup(lab, vm, "incremental", "Incremental")
        synthetic = backup(lab, vm, "synthetic full", "Full", synthetic=True)
        vm.write("c")
        vm.remember("4")
        fourth = backup(lab, vm, "incremental after the synthetic full", "Incremental")
        vm.expect_clean("the chain", reference_points=1)
        restore_new(lab, vm, first, vm.expected["1"], "full", lab.other_host(vm.host.name).name)
        restore_new(lab, vm, second, vm.expected["2"], "incremental")
        restore_new(
            lab, vm, fourth, vm.expected["4"], "incremental on the synthetic full", lab.other_host(vm.host.name).name
        )
        return notes_of(first, second, synthetic, fourth)


@case("backup-gen1", "a generation 1 VM, with BIOS and an IDE system disk", "backup")
def backup_gen1(lab):
    with vm_with_job(lab, "gen1", generation=1) as vm:
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        vm.write("b")
        vm.remember("2")
        second = backup(
            lab, vm, "incremental", "Incremental", disks={"IDE0:0": "incremental", "SCSI0:0": "incremental"}
        )
        _, copy = restore_new(lab, vm, second, vm.expected["2"], "incremental", keep=True)
        slots = {disk["slot"] for disk in copy.disks()}
        if slots != {"IDE0:0", "SCSI0:0"}:
            raise CheckFailed(f"the restored VM has its disks at {sorted(slots)}")
        return notes_of(first, second)


@case(
    "backup-encrypted",
    "an encrypted chain, a new key that starts a full, restores with both keys and with a key given " "by hand",
    "backup",
)
def backup_encrypted(lab):
    key1, key2 = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    with vm_with_job(lab, "enc", job_args=("--set-encryption",), job_env={"ABR_ENCRYPTION_KEY": key1}) as vm:
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "encrypted full", "Full")
        vm.write("b")
        vm.remember("2")
        second = backup(lab, vm, "encrypted incremental", "Incremental")
        lab.abr.run("job", "edit", "--name", vm.job, "--set-encryption", env={"ABR_ENCRYPTION_KEY": key2})
        vm.write("c")
        vm.remember("3")
        third = backup(lab, vm, "backup with the new key", "Full", reason="EncryptionKeyChanged")
        restore_new(lab, vm, second, vm.expected["2"], "incremental with the first key")
        restore_new(lab, vm, third, vm.expected["3"], "full with the second key")
        restore_new(
            lab,
            vm,
            first,
            vm.expected["1"],
            "full with its key given by hand",
            extra=("--encryption-key",),
            env={"ABR_ENCRYPTION_KEY": key1},
        )
        return notes_of(first, second, third)


@case(
    "backup-off", "a VM that is off: a full, an incremental of what it wrote before it was turned off again", "backup"
)
def backup_off(lab):
    with vm_with_job(lab, "off") as vm:
        vm.write("a")
        vm.remember("1")
        vm.shutdown()
        first = backup(lab, vm, "full of a VM that is off", "Full")
        expect_consistency(first, "crash", "full of a VM that is off")
        again = backup(lab, vm, "incremental of a VM that stayed off", "Incremental")
        vm.start()
        vm.write("b")
        vm.remember("2")
        vm.shutdown()
        second = backup(
            lab,
            vm,
            "incremental of a VM that is off",
            "Incremental",
            disks={"SCSI0:0": "incremental", "SCSI0:1": "incremental"},
        )
        vm.expect_clean("a VM that is off", reference_points=1)
        restore_new(lab, vm, again, vm.expected["1"], "incremental of a VM that stayed off")
        restore_new(lab, vm, second, vm.expected["2"], "incremental of a VM that is off")
        return notes_of(first, again, second)


@case("backup-checkpoints", "a VM with checkpoints of its own, taken and deleted between the backups", "backup")
def backup_checkpoints(lab):
    with vm_with_job(lab, "checkp") as vm:
        vm.write("a")
        vm.ps("Checkpoint-VM -VM $vm -SnapshotName 'before-b'")
        vm.write("b")
        vm.remember("1")
        first = backup(lab, vm, "full with a checkpoint", "Full")
        vm.write("c")
        vm.remember("2")
        second = backup(lab, vm, "incremental with a checkpoint", "Incremental")
        vm.ps("Checkpoint-VM -VM $vm -SnapshotName 'before-d'")
        vm.write("d")
        vm.remember("3")
        third = backup(lab, vm, "incremental after a second checkpoint", "Incremental")
        names = vm.ps("Get-VMSnapshot -VM $vm | % { $_.Name }")
        if sorted(names) != ["before-b", "before-d"]:
            raise CheckFailed(f"the VM has the checkpoints {names} after its backups")
        vm.ps(
            "Get-VMSnapshot -VM $vm | Remove-VMSnapshot\n"
            "while (@(Get-VMHardDiskDrive -VM $vm | ? { $_.Path -match '\\.avhdx?$' }).Count) { Start-Sleep 2 }"
        )
        vm.write("e")
        vm.remember("4")
        fourth = backup(lab, vm, "incremental after the checkpoints were deleted", "Incremental")
        vm.expect_clean("after the checkpoints were deleted", reference_points=1)
        for session, label, name in (
            (first, "1", "full with a checkpoint"),
            (second, "2", "incremental with a checkpoint"),
            (third, "3", "after a second checkpoint"),
            (fourth, "4", "after the checkpoints were deleted"),
        ):
            restore_new(lab, vm, session, vm.expected[label], name)
        return notes_of(first, second, third, fourth)


@case("backup-resize-add", "a resized and an added disk are backed up in full, the others incrementally", "backup")
def backup_resize_add(lab):
    disks = [{"name": "d1", "gib": 1}, {"name": "d2", "gib": 1}]
    with vm_with_job(lab, "resize", disks=disks) as vm:
        vm.write("a", disk="d1")
        vm.write("a2", disk="d2")
        first = backup(lab, vm, "full", "Full")
        vm.ps(
            "Get-VMHardDiskDrive -VM $vm -ControllerType SCSI -ControllerNumber 0 -ControllerLocation 1 | "
            "% { Resize-VHD -Path $_.Path -SizeBytes 2GB }"
        )
        vm.add_disk(name="d3", gib=1)
        vm.write("b", disk="d1", seek_mib=1200)
        vm.write("b2", disk="d2")
        vm.write("b3", disk="d3")
        vm.remember("2")
        second = backup(
            lab,
            vm,
            "incremental",
            "Incremental",
            disks={"SCSI0:0": "incremental", "SCSI0:1": "full", "SCSI0:2": "incremental", "SCSI0:3": "full"},
        )
        vm.write("c", disk="d1", seek_mib=1500)
        vm.write("c3", disk="d3")
        vm.remember("3")
        third = backup(
            lab,
            vm,
            "next incremental",
            "Incremental",
            disks={slot: "incremental" for slot in ("SCSI0:0", "SCSI0:1", "SCSI0:2", "SCSI0:3")},
        )
        restore_new(lab, vm, second, vm.expected["2"], "incremental with two full disks")
        restore_new(lab, vm, third, vm.expected["3"], "next incremental")
        return notes_of(first, second, third)


# What VSS inside the guest has to say of a backup: the writers that a freeze went through, none of them failed.
WRITERS = """
$writers = (vssadmin list writers) -join "`n"
[regex]::Matches($writers, "Writer name: '(.+?)'[\\s\\S]*?State: \\[(\\d+)\\][\\s\\S]*?Last error: (.+)") | % {
    "$($_.Groups[1].Value)|$($_.Groups[2].Value)|$($_.Groups[3].Value.Trim())"
}
"""


@case(
    "backup-windows-vss",
    "a Windows guest: application-consistent backups through its VSS writers, restored",
    "backup",
    "windows",
    "smb",
)
def backup_windows_vss(lab):
    # The system disk holds several GiB, which the SMB share takes much faster than the lab's S3 storage.
    with vm_with_job(lab, "win", repository_key="smb", kind=WindowsVm) as vm:
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        expect_consistency(first, "application", "full")
        vm.write("b")
        vm.remember("2")
        second = backup(
            lab, vm, "incremental", "Incremental", disks={"SCSI0:0": "incremental", "SCSI0:1": "incremental"}
        )
        expect_consistency(second, "application", "incremental")
        writers = [line.split("|") for line in vm.guest(WRITERS)]
        failed = [writer for writer in writers if writer[2] != "No error"]
        if not writers or failed:
            raise CheckFailed(f"the guest's VSS writers are not well after the backups: {failed or 'none is listed'}")
        lab.log(f"  {len(writers)} VSS writers of the guest, none with an error")
        vm.expect_clean("the chain", reference_points=1)
        restore_new(lab, vm, first, vm.expected["1"], "full")
        restore_new(lab, vm, second, vm.expected["2"], "incremental")
        return notes_of(first, second)
