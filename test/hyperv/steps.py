# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Steps the test cases share: a test VM with its job, backups whose kind is checked, and restores checked inside the
# restored guest.

import contextlib
import re

from lab import CheckFailed, LabError, session_failure, session_text
from testvm import TestVm, compare, remove_vms


@contextlib.contextmanager
def vm_with_job(lab, tag, repository_key="s3", job_args=(), job_env=None, start=True, kind=TestVm, **vm_args):
    """A running test VM and a job of its own named E2E-<tag>. The VM and what was restored from it go away at the end,
    and so does the job with its backups once the case has passed."""
    vm = kind.create(lab, tag, **vm_args)
    vm.job = f"E2E-{tag}"
    try:
        if start:
            vm.start()
        lab.abr.create_job(vm.job, vm.name, lab.repository(repository_key), *job_args, env=job_env)
        yield vm
        if not lab.keep:
            lab.abr.delete_job(vm.job)
    finally:
        vm.disconnect()
        if not lab.keep:
            remove_vms(lab, vm.name)


@contextlib.contextmanager
def slow_storage(lab, mib_per_second):
    """The S3 forwarder limited to a rate, and open and unlimited again afterwards."""
    lab.forwarder.slow(mib_per_second)
    try:
        yield lab.forwarder
    finally:
        lab.forwarder.slow(None)
        if lab.forwarder.server is None:
            lab.forwarder.restore()


@contextlib.contextmanager
def share_to_lose(lab):
    """The share that a case may lose, on the one host that has a route to it meanwhile."""
    lab.share_route(True)
    try:
        yield
    finally:
        lab.share_route(False)


def disk_kinds(session):
    """How each disk was backed up in the end, {"SCSI0:1": "incremental", ...}, from the session's log."""
    return {
        slot: kind
        for slot, kind in re.findall(
            r"^Backing up disk \d+/\d+ \((\S+), .*? on \S+: (full|incremental)", session_text(session), re.M
        )
    }


def backup(lab, vm, label, kind, full=False, synthetic=False, disks=None, reason=None):
    """Runs the VM's job and checks what it was: Full or Incremental, its reason, and the kind of single disks."""
    session = lab.abr.run_job(vm.job, full=full, synthetic=synthetic)
    return check_backup(lab, vm, session, label, kind, disks=disks, reason=reason)


def check_backup(lab, vm, session, label, kind, disks=None, reason=None):
    resolved, why = str(session.get("resolved_backup_type") or ""), session.get("resolved_backup_reason")
    if kind == "Full" and "Full" not in resolved or kind == "Incremental" and resolved != "Incremental":
        raise CheckFailed(f"{label}: the backup was {resolved} ({why}), expected {kind}")
    if reason and why != reason:
        raise CheckFailed(f"{label}: the backup ran for {why}, expected {reason}")
    kinds = disk_kinds(session)
    for slot, expected in (disks or {}).items():
        if kinds.get(slot) != expected:
            raise CheckFailed(f"{label}: disk {slot} was backed up {kinds.get(slot)}, expected {expected}")
    session["point_id"] = newest_point(lab, vm)["id"]
    return session


def newest_point(lab, vm):
    """The newest restore point of the VM's job."""
    points = [
        point for chain in lab.abr.chains(lab.abr.job(vm.job)["id"]) for point in chain.get("restore_points") or []
    ]
    if not points:
        raise LabError(f"job {vm.job} has no restore point")
    return max(points, key=lambda point: point.get("created_at") or "")


def expect_text(session, text, label):
    if text not in session_text(session):
        raise CheckFailed(f"{label}: the session does not say '{text}': {session_failure(session)[:300]}")


def new_vm_args(lab, name, host):
    return (
        "--new-name",
        name,
        "--target-inventory",
        lab.abr.inventory,
        "--target-host",
        host,
        "--datastore",
        lab.volume,
    )


def restore_new(lab, vm, session, expected, label, host=None, extra=(), env=None, keep=False):
    """Restores a backup as a new VM abr-e2e-<tag>-r<n>, checks it inside the guest and removes it; returns the restore
    session and the VM."""
    vm.restores += 1
    name = f"{vm.name}-r{vm.restores}"
    host = host or vm.host.name
    restored = lab.abr.restore(session["point_id"], *new_vm_args(lab, name, host), *extra, env=env)
    copy = restored_vm(lab, name, host, type(vm))
    check_guest(lab, copy, expected, label)
    if not keep:
        copy.disconnect()
        remove_vms(lab, name)
    return restored, copy


def restored_vm(lab, name, host, kind=TestVm):
    """The VM a restore made, which must be on the host it was asked for."""
    found = [(vm_id, vm) for vm_id, vm in lab.vms(name).items() if vm["name"] == name]
    if [vm["host"] for _, vm in found] != [host]:
        raise CheckFailed(f"the restore to {host} left {name} on {[vm['host'] for _, vm in found] or 'no host'}")
    return kind(lab, found[0][0], name, host)


def check_guest(lab, vm, expected, label):
    """Boots a VM and checks inside it that its data disks and files are those of the backup."""
    vm.ps("if ($vm.State -ne 'Running') { Start-VM -VM $vm }")
    vm.wait_guest()
    compare(label, vm.name, vm.state(), expected)
    lab.log(
        f"  {label}: {vm.name} boots on {vm.host.name}, its {len(expected['disks'])} data disk(s) and "
        f"{len(expected['files'])} files match"
    )


def notes_of(*sessions):
    """Durations and sizes of sessions, for the results."""
    return [
        {
            "session": session.get("id"),
            "type": session.get("type"),
            "kind": session.get("resolved_backup_type"),
            "started": session.get("started_at"),
            "finished": session.get("finished_at"),
            "read": session.get("processed_bytes"),
            "stored": session.get("transferred_bytes"),
        }
        for session in sessions
    ]
