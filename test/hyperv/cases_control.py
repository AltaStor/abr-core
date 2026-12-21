# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Control of runs and what goes wrong around them: a stop in each stage of a backup, the backup server killed during a
# run, the S3 storage lost for a while and for good, a VM that moves between the hosts or whose storage moves, and
# a checkpoint removed by hand.

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from cases import case
from lab import CheckFailed, LabError, session_failure, session_text, warning_codes
from steps import (
    backup,
    check_backup,
    check_guest,
    expect_text,
    new_vm_args,
    newest_point,
    notes_of,
    restore_new,
    restored_vm,
    share_to_lose,
    slow_storage,
    vm_with_job,
)

# Windows holds the reads and writes of a lost share for about a minute before it gives them up, and a tool that only
# waited has nothing to recover from.
SHARE_LOST_SECONDS = 90


def expect_state(session, wanted, label):
    if session.get("state") != wanted:
        raise CheckFailed(
            f"{label}: the session ended {session.get('state')}, expected {wanted}: "
            f"{session_failure(session)[:400]}"
        )


@case(
    "control-stop",
    "a backup stopped before its checkpoint, while it writes the disks and while the checkpoint becomes a "
    "reference point: nothing stays, and the next backup is incremental and complete",
    "control",
)
def control_stop(lab):
    stages = (
        ("before the checkpoint", "abr-vhdx-tool is ready"),
        ("while it writes the disks", "Backing up disk 1/"),
        ("at the reference point", "into a reference point"),
    )
    with vm_with_job(lab, "stop", repository_key="s3_forwarded") as vm:
        vm.write("a")
        notes = [backup(lab, vm, "full", "Full")]
        for number, (stage, text) in enumerate(stages):
            vm.write(f"b{number}", data_mib=192, seek_mib=1 + 200 * number)
            with slow_storage(lab, 10 if number == 1 else None):
                session_id = lab.abr.start_job(vm.job)
                lab.abr.wait_text(session_id, text)
                asked = time.monotonic()
                stopped = lab.abr.stop(session_id)
            lab.log(f"  stop {stage}: {stopped.get('state')} after {time.monotonic() - asked:.0f} s")
            # A stop asked for in the last moments may come too late, and the backup is then complete.
            if number < 2 or stopped.get("state") != "completed":
                expect_state(stopped, "stopped", f"stop {stage}")
            vm.expect_clean(f"stop {stage}", reference_points=1)
            vm.remember("now")
            after = backup(lab, vm, f"backup after the stop {stage}", "Incremental")
            notes += [stopped, after]
        vm.expect_clean("the last backup", reference_points=1)
        restore_new(lab, vm, after, vm.expected["now"], "the last backup")
        return notes_of(*notes)


@case(
    "control-idle-connection",
    "a backup whose second disk takes over three minutes longer than its first: Windows closes the idle connection of "
    "the first one, and the backup completes all the same",
    "control",
)
def control_idle_connection(lab):
    with vm_with_job(lab, "idle", repository_key="s3_forwarded") as vm:
        vm.write("a")
        first = backup(lab, vm, "full", "Full")
        vm.write("b", data_mib=200, seek_mib=1, files=0)
        vm.remember("2")
        # Windows closes a connection after two idle minutes, and a Kerberos sign-in is renewed after five.
        with slow_storage(lab, 1):
            second = backup(lab, vm, "incremental with a long idle connection", "Incremental")
        done = {
            slot: entry.get("timestamp")
            for entry in second.get("logs") or []
            for slot in ("SCSI0:0", "SCSI0:1")
            if f"({slot}) backed up" in str(entry.get("message"))
        }
        idle = (datetime.fromisoformat(done["SCSI0:1"]) - datetime.fromisoformat(done["SCSI0:0"])).total_seconds()
        lab.log(f"  the first disk was done {idle:.0f} s before the second one")
        if not 130 < idle < 290:
            raise LabError(f"the connection was idle for {idle:.0f} s, so the case shows nothing")
        vm.expect_clean("incremental", reference_points=1)
        restore_new(lab, vm, second, vm.expected["2"], "incremental")
        return notes_of(first, second) + [{"idle_seconds": round(idle)}]


@case(
    "control-server-killed",
    "the backup server killed while a backup writes the disks: when it is back it removes the "
    "checkpoint and what was written, and the next backup is incremental and complete",
    "control",
)
def control_server_killed(lab):
    with vm_with_job(lab, "killed", repository_key="s3_forwarded") as vm:
        vm.write("a")
        first = backup(lab, vm, "full", "Full")
        vm.write("b", data_mib=384, seek_mib=1)
        with slow_storage(lab, 10):
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 1/")
            time.sleep(5)
            lab.server("stop")
            if not vm.leftovers():
                raise LabError("the killed server left no checkpoint, so the case shows nothing")
            lab.server("start")
            lost = lab.abr.wait(session_id, timeout=900)
            lab.log(f"  the lost backup: {lost.get('state')}: {str(lost.get('message'))[:160]}")
            if lost.get("state") == "completed":
                raise CheckFailed("the backup that the server lost is shown as completed")
            vm.expect_clean("the lost backup", reference_points=1, timeout=400)
        vm.remember("2")
        second = backup(lab, vm, "backup after the restart", "Incremental")
        restore_new(lab, vm, second, vm.expected["2"], "backup after the restart")
        return notes_of(first, lost, second)


@case(
    "control-s3-lost",
    "the S3 storage lost for 40 s while a backup writes to it and while a restore reads from it: both "
    "wait, go on and are complete",
    "control",
)
def control_s3_lost(lab):
    with vm_with_job(lab, "s3lost", repository_key="s3_forwarded") as vm:
        vm.write("a", data_mib=384, seek_mib=1)
        vm.remember("1")
        with slow_storage(lab, 10) as storage:
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 1/")
            time.sleep(5)
            storage.cut()
            time.sleep(40)
            storage.restore()
            storage.slow(None)
            first = lab.abr.ended(vm.job, lab.abr.wait(session_id))
        check_backup(lab, vm, first, "backup over the loss", "Full")
        expect_text(first, "lost the S3 storage", "backup over the loss")
        vm.expect_clean("backup over the loss", reference_points=1)
        with slow_storage(lab, 10) as storage:
            name = f"{vm.name}-r1"
            session_id = lab.abr.start_restore(first["point_id"], *new_vm_args(lab, name, vm.host.name))
            lab.abr.wait_text(session_id, "Restoring disk")
            time.sleep(5)
            storage.cut()
            time.sleep(40)
            storage.restore()
            storage.slow(None)
            restored = lab.abr.wait(session_id)
        expect_state(restored, "completed", "restore over the loss")
        expect_text(restored, "lost the S3 storage", "restore over the loss")
        check_guest(lab, restored_vm(lab, name, vm.host.name), vm.expected["1"], "restore over the loss")
        return notes_of(first, restored)


@case(
    "control-s3-gone",
    "the S3 storage gone before a backup and gone for good during one: both fail and name the host and "
    "the storage, the VM keeps no checkpoint, and the next backup is incremental",
    "control",
)
def control_s3_gone(lab):
    with vm_with_job(lab, "s3gone", repository_key="s3_forwarded") as vm:
        vm.write("a")
        first = backup(lab, vm, "full", "Full")
        vm.write("b", data_mib=256, seek_mib=1)
        address = lab.config["s3_forwarder"]["listen"]
        with slow_storage(lab, 10) as storage:
            storage.cut()
            refused = lab.abr.run_job(vm.job, expect="failed")
            if "recovery checkpoint" in session_text(refused):
                raise CheckFailed("the backup took a checkpoint although the storage was gone")
            vm.expect_clean("backup without the storage", reference_points=1)
            storage.restore()
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 1/")
            time.sleep(5)
            storage.cut()
            failed = lab.abr.ended(vm.job, lab.abr.wait(session_id, timeout=1500), expect="failed")
            vm.expect_clean("backup that lost the storage", reference_points=1)
        for session, label in ((refused, "backup without the storage"), (failed, "backup that lost the storage")):
            if address not in session_failure(session) or vm.host.name.lower() not in session_failure(session).lower():
                raise CheckFailed(
                    f"{label}: the session does not name the host and the storage: {session_failure(session)}"
                )
        vm.remember("2")
        second = backup(lab, vm, "next backup", "Incremental")
        restore_new(lab, vm, second, vm.expected["2"], "next backup")
        return notes_of(first, refused, failed, second)


@case(
    "control-smb-lost",
    "the SMB share lost for 90 s while a backup writes to it and while a restore reads from it: both "
    "wait, go on and are complete",
    "control",
    "smb",
)
def control_smb_lost(lab):
    host = lab.config["lost_share"]["host"]
    with share_to_lose(lab), vm_with_job(
        lab, "smblost", repository_key="smb_lost", host=host, disks=[{"name": "d1", "gib": 4}]
    ) as vm:
        vm.write("a", data_mib=3072, seek_mib=1)
        vm.remember("1")
        session_id = lab.abr.start_job(vm.job)
        lab.abr.wait_text(session_id, "Backing up disk 2/")
        time.sleep(2)
        lab.share_route(False)
        time.sleep(SHARE_LOST_SECONDS)
        lab.share_route(True)
        first = check_backup(lab, vm, lab.abr.ended(vm.job, lab.abr.wait(session_id)), "backup over the loss", "Full")
        expect_text(first, "lost the repository share", "backup over the loss")
        vm.expect_clean("backup over the loss", reference_points=1)
        name = f"{vm.name}-r1"
        session_id = lab.abr.start_restore(first["point_id"], *new_vm_args(lab, name, host))
        lab.abr.wait_text(session_id, "Restoring disk")
        time.sleep(2)
        lab.share_route(False)
        time.sleep(SHARE_LOST_SECONDS)
        lab.share_route(True)
        restored = lab.abr.wait(session_id)
        expect_state(restored, "completed", "restore over the loss")
        expect_text(restored, "lost the repository share", "restore over the loss")
        check_guest(lab, restored_vm(lab, name, host), vm.expected["1"], "restore over the loss")
        return notes_of(first, restored)


def move_storage(lab, vm, folder):
    """Moves all files of a VM to a folder under its own one."""
    started = time.monotonic()
    vm.ps("Move-VMStorage -VM $vm -DestinationStoragePath $a.target", target=f"{lab.root}\\{vm.name}\\{folder}")
    seconds = time.monotonic() - started
    lab.log(f"  the storage of {vm.name} moved to {folder} in {seconds:.0f} s")


def wait_for_migration(vm, timeout=60):
    """Waits until Hyper-V has begun to move the VM's storage."""
    deadline = time.monotonic() + timeout
    while not any("StorageMigration" in status for status in vm.ps("$vm.OperationalStatus | % { [string]$_ }")):
        if time.monotonic() > deadline:
            raise LabError(f"Hyper-V has not begun to move the storage of {vm.name} within {timeout} s")
        time.sleep(1)


def check_old_files(lab, vm, session, folder, label):
    """Checks that a session names every disk file that a move left in a folder, and warns of none when there is none."""
    left = vm.ps(
        "Get-ChildItem -LiteralPath $a.folder -File -ErrorAction SilentlyContinue | % { $_.Name }", folder=folder
    )
    lab.log(f"  {label}: left in {folder}: {', '.join(left) or 'nothing'}")
    if bool(left) != ("old_disk_files_left" in warning_codes(session)):
        raise CheckFailed(f"{label}: {folder} keeps {left or 'nothing'}, the session warns of {warning_codes(session)}")
    for name in left:
        expect_text(session, name, label)
    return left


@case(
    "control-storage-move",
    "the storage of a VM with four disks moves while a backup reads the first two: the others are read at the new place, and "
    "the session names the old files that Hyper-V could not delete; a backup that is done before a move has ended waits "
    "for it. Both have the right data, and the backups after the first are incremental",
    "control",
)
def control_storage_move(lab):
    names = ("d1", "d2", "d3")
    with vm_with_job(
        lab, "storage", repository_key="s3_forwarded", disks=[{"name": name, "gib": 1} for name in names]
    ) as vm:
        for name in names:
            vm.write(f"a-{name}", data_mib=128, seek_mib=1, disk=name, files=1)
        vm.remember("1")
        old_folder = f"{lab.root}\\{vm.name}"
        with slow_storage(lab, 5) as storage:
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 1/")
            time.sleep(3)
            move_storage(lab, vm, "moved")
            storage.slow(None)
            first = lab.abr.ended(vm.job, lab.abr.wait(session_id))
        check_backup(lab, vm, first, "backup during the move", "Full")
        if "Hyper-V has moved disk SCSI0:3 of" not in session_text(first):
            raise LabError("the last disk had not moved when its turn came, so the case shows nothing")
        if not check_old_files(lab, vm, first, old_folder, "backup during the move"):
            raise LabError("Hyper-V deleted every old file, so the case shows nothing")
        vm.expect_clean("backup during the move", reference_points=1)

        vm.write("b", data_mib=24, seek_mib=200, disk="d3", files=1)
        vm.remember("2")
        slots = [f"SCSI0:{number}" for number in range(4)]
        with slow_storage(lab, 1) as storage, ThreadPoolExecutor(1) as beside:
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 4/")
            moving = beside.submit(move_storage, lab, vm, "moved-again")
            # The backup has seconds left once the storage is fast again, and the move over half a minute.
            wait_for_migration(vm)
            storage.slow(None)
            second = lab.abr.ended(vm.job, lab.abr.wait(session_id))
            moving.result()
        check_backup(
            lab, vm, second, "backup done before the move", "Incremental", disks=dict.fromkeys(slots, "incremental")
        )
        if "for the move to end" not in session_text(second):
            raise LabError("the move had ended when the backup was done, so the case shows nothing")
        check_old_files(lab, vm, second, f"{old_folder}\\moved\\Virtual Hard Disks", "backup done before the move")
        vm.expect_clean("backup done before the move", reference_points=1)

        vm.write("c")
        vm.remember("3")
        third = backup(lab, vm, "next backup", "Incremental", disks=dict.fromkeys(slots, "incremental"))
        vm.expect_clean("next backup", reference_points=1)
        vm.shutdown()
        restore_new(lab, vm, first, vm.expected["1"], "backup during the move")
        restore_new(lab, vm, third, vm.expected["3"], "next backup")
        return notes_of(first, second, third)


@case(
    "control-checkpoint-removed",
    "the recovery checkpoint of a backup is removed by hand while the backup reads the disks: the backup completes with "
    "the data of its checkpoint, the session warns that it left no reference point, and the next backup is incremental "
    "and complete",
    "control",
)
def control_checkpoint_removed(lab):
    with vm_with_job(lab, "cpgone", repository_key="s3_forwarded") as vm:
        vm.write("a", data_mib=256, seek_mib=1)
        vm.remember("1")
        with slow_storage(lab, 5) as storage:
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 2/")
            vm.ps("Get-VMSnapshot -VM $vm -SnapshotType Recovery | Remove-VMSnapshot -Confirm:$false")
            # Over blocks that the backup still has to read
            vm.write("b", data_mib=192, seek_mib=64)
            if "into a reference point" in session_text(lab.abr.session(session_id)):
                raise LabError("the backup had read its disks before the guest wrote, so the case shows nothing")
            storage.slow(None)
            first = lab.abr.ended(vm.job, lab.abr.wait(session_id))
        check_backup(lab, vm, first, "backup without its checkpoint", "Full")
        if warning_codes(first) != ["reference_point_failed"]:
            raise CheckFailed(f"backup without its checkpoint: the session warns of {warning_codes(first)}")
        # Hyper-V could not merge the disks that the backup had open, and does so after the next checkpoint only.
        if left := vm.reference_points():
            raise CheckFailed(f"backup without its checkpoint: {vm.name} has {len(left)} reference point(s), expected none")

        vm.write("c")
        vm.remember("2")
        kinds = {"SCSI0:0": "incremental", "SCSI0:1": "incremental"}
        second = backup(lab, vm, "next backup", "Incremental", disks=kinds)
        vm.expect_clean("next backup", reference_points=1)
        vm.shutdown()
        restore_new(lab, vm, first, vm.expected["1"], "backup without its checkpoint")
        restore_new(lab, vm, second, vm.expected["2"], "next backup")
        return notes_of(first, second)


def move(lab, vm, kind="Live"):
    """Moves a highly available VM to the other host and waits until it runs there."""
    target = lab.other_host(vm.host.name)
    vm.host.ps(
        "$null = Move-ClusterVirtualMachineRole -Name $a.name -Node $a.target -MigrationType $a.kind -Wait 300",
        name=vm.name,
        target=target.name,
        kind=kind,
    )
    vm.host = target
    if vm.ps("[string]$vm.State") != ["Running"]:
        raise LabError(f"{vm.name} does not run on {target.name} after its migration")
    lab.log(f"  {vm.name} moved to {target.name}")


@case(
    "control-migrate",
    "a highly available VM that moves between its backups is found on its new host without a scan, and "
    "backed up incrementally there",
    "control",
    "cluster",
)
def control_migrate(lab):
    with vm_with_job(lab, "move") as vm:
        vm.ps("$null = Add-ClusterVirtualMachineRole -VMId $a.vm_id -Name $vm.Name")
        lab.abr.rescan()
        vm.write("a")
        first = backup(lab, vm, "full", "Full")
        move(lab, vm)
        vm.write("b")
        vm.remember("2")
        second = backup(lab, vm, "backup on the other host", "Incremental")
        vm.expect_clean("backup on the other host", reference_points=1)
        move(lab, vm)
        vm.write("c")
        vm.remember("3")
        third = backup(lab, vm, "backup after it came back", "Incremental")
        vm.expect_clean("backup after it came back", reference_points=1)
        restore_new(lab, vm, second, vm.expected["2"], "backup on the other host", extra=("--no-cluster-role",))
        restore_new(lab, vm, third, vm.expected["3"], "backup after it came back", extra=("--no-cluster-role",))
        return notes_of(first, second, third)


@case(
    "control-migrate-during",
    "a highly available VM that moves to the other host while its backup runs: the backup completes with the data of its "
    "checkpoint, or fails with a reason if Hyper-V refuses the move; nothing stays, and the next backup is complete",
    "control",
    "cluster",
)
def control_migrate_during(lab):
    with vm_with_job(lab, "movedur", repository_key="s3_forwarded") as vm:
        vm.ps("$null = Add-ClusterVirtualMachineRole -VMId $a.vm_id -Name $vm.Name")
        lab.abr.rescan()
        vm.write("a", data_mib=384, seek_mib=1)
        vm.remember("1")
        moved = False
        with slow_storage(lab, 10) as storage:
            session_id = lab.abr.start_job(vm.job)
            lab.abr.wait_text(session_id, "Backing up disk 1/")
            try:
                move(lab, vm)
                moved = True
            except LabError as exc:
                lab.log(f"  Hyper-V refused the move: {str(exc)[:200]}")
            storage.slow(None)
            first = lab.abr.ended(vm.job, lab.abr.wait(session_id), expect=None)
        lab.log(
            f"  the VM {'moved' if moved else 'stayed'}, the backup {first.get('state')}: "
            f"{session_failure(first)[:300]} {warning_codes(first)}"
        )
        completed = first.get("state") == "completed"
        if completed:
            first["point_id"] = newest_point(lab, vm)["id"]
        vm.expect_clean("backup during the move")
        vm.write("b")
        vm.remember("2")
        if completed:
            second = check_backup(lab, vm, lab.abr.run_job(vm.job), "next backup", "Incremental")
        else:
            second = lab.abr.run_job(vm.job)
            second["point_id"] = newest_point(lab, vm)["id"]
        vm.expect_clean("next backup", reference_points=1)
        # The VM and its restores would not all fit into the memory of one of the small lab hosts.
        vm.shutdown()
        if completed:
            restore_new(lab, vm, first, vm.expected["1"], "backup during the move", extra=("--no-cluster-role",))
        restore_new(lab, vm, second, vm.expected["2"], "next backup", extra=("--no-cluster-role",))
        return notes_of(first, second) + [{"moved": moved}]
