# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Restores: in place over a damaged VM, stopped midway in place and as a new VM, a cluster role, a virtual TPM, a guest
# that boots from a loader file.

import time

from cases import case
from lab import CheckFailed, LabError, session_failure, session_text
from steps import backup, check_guest, new_vm_args, notes_of, restore_new, restored_vm, slow_storage, vm_with_job
from testvm import FILES, remove_vms


def paths(vm):
    return sorted(disk["path"] for disk in vm.disks())


def folder_files(vm, folder):
    return vm.host.ps(
        "Get-ChildItem -LiteralPath $a.folder -Recurse -File -ErrorAction SilentlyContinue | % FullName", folder=folder
    )


@case(
    "restore-in-place",
    "a damaged running VM restored in place keeps its ID and adapter, and its next backup is a full",
    "restore",
)
def restore_in_place(lab):
    with vm_with_job(lab, "inplace") as vm:
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        vm.write("b")
        second = backup(lab, vm, "incremental", "Incremental")
        vm.expect_clean("incremental", reference_points=1)
        mac, old = vm.ps("(Get-VMNetworkAdapter -VM $vm).MacAddress"), paths(vm)
        vm.guest(f"rm -rf {FILES}; sync")
        vm.write("damage", data_mib=256, seek_mib=1)
        vm.disconnect()
        restored = lab.abr.restore(first["point_id"], "--in-place", "--force", "--power-on")
        check_guest(lab, vm, vm.expected["1"], "in place, from the full")
        if vm.ps("(Get-VMNetworkAdapter -VM $vm).MacAddress") != mac:
            raise CheckFailed("the restore in place changed the adapter's MAC address")
        kept = [
            path for path in old if vm.host.ps("Test-Path -LiteralPath $a.path", path=path)[0] and path not in paths(vm)
        ]
        if kept:
            raise CheckFailed(f"the restore in place left the replaced disks {kept}")
        vm.write("c")
        vm.remember("3")
        third = backup(lab, vm, "backup after the restore in place", "Full")
        restore_new(lab, vm, third, vm.expected["3"], "backup after the restore in place")
        return notes_of(first, second, restored, third)


@case(
    "restore-in-place-stop",
    "a restore in place stopped while it writes the disks: the VM keeps its own disks and data, "
    "and no file of the restore stays",
    "restore",
)
def restore_in_place_stop(lab):
    with vm_with_job(lab, "ipstop", repository_key="s3_forwarded") as vm:
        vm.write("a", data_mib=512, seek_mib=1)
        first = backup(lab, vm, "full", "Full")
        vm.write("b")
        vm.remember("now")
        vm.expect_clean("full", reference_points=1)
        old = paths(vm)
        before = folder_files(vm, f"{lab.root}\\{vm.name}")
        with slow_storage(lab, 20):
            session_id = lab.abr.start_restore(first["point_id"], "--in-place", "--force")
            lab.abr.wait_text(session_id, "Restoring disk")
            time.sleep(10)
            stopped = lab.abr.stop(session_id)
        if stopped.get("state") != "stopped":
            raise CheckFailed(f"the stopped restore ended {stopped.get('state')}: {session_failure(stopped)}")
        if paths(vm) != old:
            raise CheckFailed(f"the VM has the disks {paths(vm)} after the stopped restore, it had {old}")
        left = sorted(set(folder_files(vm, f"{lab.root}\\{vm.name}")) - set(before))
        left = [path for path in left if path.lower().endswith((".vhd", ".vhdx", ".avhd", ".avhdx"))]
        if left:
            raise CheckFailed(f"the stopped restore left {left}")
        check_guest(lab, vm, vm.expected["now"], "after the stopped restore")
        vm.expect_clean("stopped restore in place", reference_points=1)
        return notes_of(first, stopped)


@case("restore-stop", "a restore as a new VM on the other host stopped midway leaves no VM and no file", "restore")
def restore_stop(lab):
    with vm_with_job(lab, "rstop", repository_key="s3_forwarded") as vm:
        vm.write("a", data_mib=512, seek_mib=1)
        first = backup(lab, vm, "full", "Full")
        name, host = f"{vm.name}-r1", lab.other_host(vm.host.name)
        with slow_storage(lab, 20):
            session_id = lab.abr.start_restore(first["point_id"], *new_vm_args(lab, name, host.name))
            lab.abr.wait_text(session_id, "Restoring disk")
            time.sleep(10)
            stopped = lab.abr.stop(session_id)
        if stopped.get("state") != "stopped":
            raise CheckFailed(f"the stopped restore ended {stopped.get('state')}: {session_failure(stopped)}")
        if lab.vms(name):
            raise CheckFailed(f"the stopped restore left the VM {name}")
        left = [
            folder
            for folder in (f"{lab.volume}\\{name}", f"{lab.volume}\\Hyper-V\\{name}")
            if host.ps("Test-Path -LiteralPath $a.folder", folder=folder)[0]
        ]
        tools = host.tool_runs(lab.config["work_dir"])
        if left or tools:
            raise CheckFailed(f"the stopped restore left the folders {left} and the tool processes {tools}")
        lab.log(f"  stopped restore: nothing left on {host.name}")
        return notes_of(first, stopped)


@case(
    "restore-cluster-role",
    "a highly available VM: its restore gets a role of its own, and none when asked so",
    "restore",
    "cluster",
)
def restore_cluster_role(lab):
    with vm_with_job(lab, "role") as vm:
        vm.ps("$null = Add-ClusterVirtualMachineRole -VMId $a.vm_id -Name $vm.Name")
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        for extra, wanted in (((), True), (("--no-cluster-role",), False)):
            _, copy = restore_new(
                lab,
                vm,
                first,
                vm.expected["1"],
                f"cluster role {'kept' if wanted else 'refused'}",
                lab.other_host(vm.host.name).name,
                extra=extra,
                keep=True,
            )
            if copy.ps("[bool]$vm.IsClustered") != [wanted]:
                raise CheckFailed(f"the restored VM {'has no' if wanted else 'has a'} cluster role")
            copy.disconnect()
            remove_vms(lab, copy.name)
        return notes_of(first)


@case("restore-tpm", "a VM with a virtual TPM: its restore has one too, with a warning that it is a new one", "restore")
def restore_tpm(lab):
    with vm_with_job(lab, "tpm", tpm=True) as vm:
        vm.write("a")
        vm.remember("1")
        first = backup(lab, vm, "full", "Full")
        restored, copy = restore_new(lab, vm, first, vm.expected["1"], "full", keep=True)
        if copy.ps("(Get-VMSecurity -VM $vm).TpmEnabled") != [True]:
            raise CheckFailed("the restored VM has no virtual TPM")
        if "virtual TPM" not in session_text(restored):
            raise CheckFailed("the restore does not say that the TPM is a new one")
        return notes_of(first, restored)


LOADER = "\\EFI\\debian\\shimx64.efi"
FALLBACK = "\\EFI\\BOOT\\BOOTX64.EFI"


@case(
    "restore-loader-file",
    "a generation 2 guest that boots from a loader file and has no fallback loader: its restore as a new VM boots, or "
    "the session names the file and the fallback loader",
    "restore",
)
def restore_loader_file(lab):
    with vm_with_job(lab, "loader") as vm:
        vm.guest(
            "set -e; test -f /boot/efi/EFI/debian/shimx64.efi; "
            "command -v efibootmgr >/dev/null || { apt-get update -qq && apt-get install -y -qq efibootmgr; }; "
            "part=$(findmnt -no SOURCE /boot/efi); disk=/dev/$(lsblk -no PKNAME $part); "
            "number=$(cat /sys/class/block/$(basename $part)/partition); "
            f"efibootmgr -q -c -d $disk -p $number -L abr-e2e -l '{LOADER}'; "
            "mv /boot/efi/EFI/BOOT /boot/efi/EFI/BOOT.away; sync"
        )
        vm.disconnect()
        vm.shutdown()
        vm.start()
        vm.wait_guest()
        first = vm.ps("$entry = @((Get-VMFirmware -VM $vm).BootOrder)[0]; '{0} {1}' -f $entry.BootType, $entry.FirmwarePath")
        if not first or not first[0].startswith("File ") or not first[0].endswith(LOADER):
            raise LabError(f"{vm.name} does not boot from {LOADER} first: {first}")
        vm.write("a")
        vm.remember("1")
        full = backup(lab, vm, "full", "Full")
        vm.restores += 1
        name = f"{vm.name}-r{vm.restores}"
        restored = lab.abr.restore(full["point_id"], *new_vm_args(lab, name, vm.host.name))
        copy = restored_vm(lab, name, vm.host.name, type(vm))
        copy.ps("Start-VM -VM $vm")
        try:
            copy.wait_guest(timeout=240)
        except LabError:
            booted = False
        else:
            booted = True
            check_guest(lab, copy, vm.expected["1"], "loader file")
        text = session_text(restored)
        if not booted and (LOADER not in text or FALLBACK not in text):
            raise CheckFailed(f"{name} does not boot, and the restore does not name {LOADER} and {FALLBACK}")
        lab.log(f"  {name} {'boots' if booted else 'does not boot, and the restore says why'}")
        copy.disconnect()
        remove_vms(lab, name)
        return notes_of(full, restored) + [{"restored_vm_boots": booted}]
