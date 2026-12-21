# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Test VMs: made from the test image on any host, written to inside the guest over SSH, and the state a restore must
# bring back, taken inside the guest.
#
# A test VM has a system disk from the image and data disks that no file system uses. The first block of a data disk
# names it, so the guest finds it behind any controller, and its checksum is that of the whole device. Files under
# /var/lib/abr-e2e cover the system disk's file system.

import time
import zlib

import paramiko

from image import image_path
from lab import CheckFailed, LabError

NAME_PREFIX = "abr-e2e-"
FILES = "/var/lib/abr-e2e"
MARK = "abr-e2e-disk-"

# The guest's data disks as "<device> <name>": disks without partitions, named by their first block.
DISKS = (
    "disks() { for d in $(lsblk -dnpo NAME,TYPE | awk '$2==\"disk\" {print $1}'); do "
    "lsblk -nro TYPE $d | grep -q part && continue; "
    "echo $d $(dd if=$d bs=4096 count=1 iflag=direct status=none | tr -d '\\0' | head -c 40); done; }; "
)

CREATE = """
$folder = "$($a.root)\\$($a.name)"
if (Get-VM -Name $a.name -ErrorAction SilentlyContinue) { throw "there is a VM $($a.name) already" }
if (Test-Path -LiteralPath $folder) { throw "$folder exists already" }
$null = New-Item -ItemType Directory -Path $folder
$system = "$folder\\system.vhdx"
Copy-Item -LiteralPath $a.image -Destination $system
$vm = New-VM -Name $a.name -Generation $a.generation -MemoryStartupBytes ($a.memory * 1MB) -Path $a.root -VHDPath $system -SwitchName $a.switch
Set-VM -VM $vm -StaticMemory -ProcessorCount 2 -AutomaticCheckpointsEnabled $false -CheckpointType Production -AutomaticStartAction Nothing -AutomaticStopAction TurnOff
Get-VMIntegrationService -VM $vm | ? { -not $_.Enabled } | Enable-VMIntegrationService
if ($a.generation -eq 2) { Set-VMFirmware -VM $vm -SecureBootTemplate $a.template }
if ($a.tpm) {
    Set-VMKeyProtector -VM $vm -NewLocalKeyProtector
    Enable-VMTPM -VM $vm
}
foreach ($disk in $a.disks) { Add-Disk $vm $folder $disk }
[string]$vm.Id
"""
ADD_DISK = """
function Add-Disk($vm, $folder, $disk) {
    $path = "$folder\\$($disk.name).$(if ($disk.format) { $disk.format } else { 'vhdx' })"
    $new = @{ Path = $path; SizeBytes = [long]$disk.gib * 1GB }
    if ($disk.fixed) { $new.Fixed = $true } else { $new.Dynamic = $true }
    if ($disk.sector) { $new.LogicalSectorSizeBytes = $disk.sector; $new.PhysicalSectorSizeBytes = 4096 }
    if ($disk.block_mib) { $new.BlockSizeBytes = $disk.block_mib * 1MB }
    $null = New-VHD @new
    Add-VMHardDiskDrive -VM $vm -ControllerType SCSI -ControllerNumber 0 -Path $path
}
"""


class TestVm:
    """A VM of the tests, known by its ID. The host is the one that has it now, since VMs move."""

    MEMORY_MIB = 512
    BOOT_TEMPLATE = "MicrosoftUEFICertificateAuthority"

    def __init__(self, lab, vm_id, name, host_name):
        self.lab = lab
        self.id = vm_id
        self.name = name
        self.host = lab.host(host_name)
        self.expected = {}
        self.restores = 0
        self.job = None
        self.ssh = None

    @staticmethod
    def default_image(lab):
        return image_path(lab)

    @classmethod
    def create(cls, lab, tag, host=None, generation=2, disks=None, tpm=False, image=None):
        """Makes a test VM named abr-e2e-<tag>; a disk is {name, gib, format, fixed, sector, block_mib}."""
        name = NAME_PREFIX + tag
        remove_vms(lab, name)
        host = lab.host(host)
        lab.log(f"  creating {name} on {host.name}")
        vm_id = host.ps(
            ADD_DISK + CREATE,
            name=name,
            root=lab.root,
            image=image or cls.default_image(lab),
            generation=generation,
            switch=lab.config["switch"],
            tpm=tpm,
            memory=cls.MEMORY_MIB,
            template=cls.BOOT_TEMPLATE,
            disks=[{"name": "d1", "gib": 1}] if disks is None else disks,
        )[0]
        return cls(lab, vm_id, name, host.name)

    def ps(self, script, **args):
        """Runs a script on the VM's host with the VM in $vm."""
        return self.host.ps("$vm = Get-VM -Id $a.vm_id\n" + script, vm_id=self.id, **args)

    # Power

    def start(self):
        self.ps("if ($vm.State -ne 'Running') { Start-VM -VM $vm }")
        self.wait_guest()
        self.name_disks()

    def shutdown(self):
        """Shuts the guest down, and turns the VM off when the guest does not."""
        self.disconnect()
        self.ps(
            "if ($vm.State -eq 'Running') { try { Stop-VM -VM $vm -Force } catch { Stop-VM -VM $vm -TurnOff -Force } }"
        )

    def wait_guest(self, timeout=400):
        """Waits until the guest has reported an address and lets the tests in over SSH."""
        deadline = time.monotonic() + timeout
        address = reason = None
        while time.monotonic() < deadline:
            found = [
                ip
                for ip in self.ps("Get-VMNetworkAdapter -VM $vm | % { $_.IPAddresses }", quiet=True)
                if ip and ":" not in ip and not ip.startswith("169.254.")
            ]
            address = found[0] if found else None
            if address:
                try:
                    self.connect(address)
                    return
                except (paramiko.SSHException, OSError) as exc:
                    reason = exc
            time.sleep(3)
        raise LabError(
            f"the guest of {self.name} let nobody in within {timeout} s: "
            f"{f'{address}: {reason}' if address else 'it reported no address'}"
        )

    def connect(self, address):
        self.disconnect()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            address,
            username="root",
            key_filename=self.lab.config["ssh_key"],
            timeout=10,
            banner_timeout=20,
            look_for_keys=False,
            allow_agent=False,
        )
        client.get_transport().set_keepalive(15)
        self.ssh = client

    def disconnect(self):
        if self.ssh:
            self.ssh.close()
            self.ssh = None

    # Inside the guest

    def guest(self, script, timeout=300, check=True):
        """Runs a bash script in the guest as root and returns (exit code, stdout, stderr)."""
        if self.ssh is None or not self.ssh.get_transport() or not self.ssh.get_transport().is_active():
            self.wait_guest()
        stdin, stdout, stderr = self.ssh.exec_command("bash -s", timeout=timeout)
        stdin.write(script)
        stdin.channel.shutdown_write()
        out, err = stdout.read().decode(errors="replace"), stderr.read().decode(errors="replace")
        code = stdout.channel.recv_exit_status()
        self.lab.log.detail(f"[{self.name}] $ {script[:400]}\n-> {code}\n{out[-2000:]}{err[-2000:]}")
        if check and code != 0:
            raise LabError(f"a command in {self.name} exited with {code}: {(err or out).strip()[-500:]}")
        return code, out, err

    def name_disks(self):
        """Names the data disks that have no name yet, in the order of their slots."""
        self.guest(
            DISKS + "set -e; n=$(disks | grep -c " + MARK + " || true); "
            "for d in $(disks | awk 'NF==1 {print $1}' | while read d; do echo $(lsblk -dno HCTL $d) $d; done | "
            "sort -V | awk '{print $2}'); do n=$((n + 1)); "
            f"head -c 4096 <(printf {MARK}d$n; cat /dev/zero) | dd of=$d bs=4096 count=1 iflag=fullblock "
            "oflag=direct conv=fsync status=none; done"
        )

    def write(self, label, data_mib=64, files=2, seek_mib=None, disk="d1"):
        """Writes random blocks to a data disk and random files to the system disk, then syncs."""
        seek = seek_mib if seek_mib is not None else 1 + zlib.crc32(label.encode()) % 768
        self.guest(
            DISKS + f'set -e; d=$(disks | awk \'$2=="{MARK}{disk}" {{print $1}}\'); test -b "$d"; '
            f"dd if=/dev/urandom of=$d bs=1M count={data_mib} seek={seek} oflag=direct conv=fsync,notrunc "
            f"status=none; mkdir -p {FILES}; for i in $(seq 1 {files}); do head -c $((1 + RANDOM % 8))M "
            f"/dev/urandom > {FILES}/{label}-$i.bin; done; sync"
        )

    def state(self):
        """The checksum of every data disk and of every test file, as taken inside the guest."""
        _, out, _ = self.guest(
            DISKS + "set -e; sync; disks | while read d name; do echo disk ${name:-unnamed} "
            "$(dd if=$d bs=4M iflag=direct status=none | sha256sum | cut -c1-64); done; "
            f"cd {FILES} 2>/dev/null && sha256sum * | sed 's/^/file /' || true",
            timeout=900,
        )
        state = {"disks": {}, "files": {}}
        for line in out.splitlines():
            kind, *rest = line.split()
            if kind == "disk" and len(rest) == 2:
                state["disks"][rest[0].removeprefix(MARK)] = rest[1]
            elif kind == "file" and len(rest) == 2:
                state["files"][rest[1]] = rest[0]
        if not state["disks"]:
            raise LabError(f"{self.name} shows no data disk to the guest")
        return state

    def remember(self, label):
        """Takes the state that the next backup must hold, under a label of the case."""
        self.expected[label] = self.state()
        return self.expected[label]

    # What Hyper-V says of the VM

    def disks(self):
        """The VM's disks as [{slot, path, format, type, size, block, sector, parent}]."""
        return self.ps(
            "Get-VMHardDiskDrive -VM $vm | % { $v = Get-VHD -Path $_.Path; @{ slot = "
            '"$($_.ControllerType)$($_.ControllerNumber):$($_.ControllerLocation)"; path = $_.Path; '
            "format = [string]$v.VhdFormat; type = [string]$v.VhdType; size = $v.Size; block = $v.BlockSize; "
            "sector = $v.LogicalSectorSize; parent = [string]$v.ParentPath } }"
        )

    def add_disk(self, **disk):
        """Adds a data disk to the VM and names it in the guest."""
        self.ps(ADD_DISK + 'Add-Disk $vm "$($a.root)\\$($vm.Name)" $a.disk', root=self.lab.root, disk=disk)
        time.sleep(3)
        self.name_disks()

    def reference_points(self):
        return self.ps(
            "$system = Get-WmiObject -Namespace root\\virtualization\\v2 -Class Msvm_ComputerSystem -Filter "
            '"Name=\'$($vm.Id)\'"\nGet-WmiObject -Namespace root\\virtualization\\v2 -Query "ASSOCIATORS OF '
            '{$($system.__PATH)} WHERE ResultClass=Msvm_VirtualSystemReferencePoint" | % { [string]$_.InstanceID }'
        )

    def leftovers(self):
        """What a run must not leave on its VM and its host: a recovery checkpoint, a disk that still has a checkpoint's
        file under it, and a tool that still runs."""
        left = self.ps(
            "Get-VMSnapshot -VM $vm | ? { [string]$_.SnapshotType -eq 'Recovery' } | % { \"recovery checkpoint "
            "$($_.Id)\" }\nif (-not @(Get-VMSnapshot -VM $vm | ? { [string]$_.SnapshotType -ne 'Recovery' }).Count) "
            "{ Get-VMHardDiskDrive -VM $vm | ? { $_.Path -match '\\.avhdx?$' } | % { \"differencing disk "
            '$($_.Path)" } }',
            quiet=True,
        )
        return left + [f"abr-vhdx-tool process {pid}" for pid in self.host.tool_runs(self.lab.config["work_dir"])]

    def expect_clean(self, label, reference_points=None, timeout=180):
        """Waits until nothing of a run is left, since Hyper-V merges a checkpoint's files after it has removed it."""
        deadline = time.monotonic() + timeout
        while left := self.leftovers():
            if time.monotonic() > deadline:
                raise CheckFailed(f"{label}: {self.name} on {self.host.name} keeps {', '.join(left)}")
            time.sleep(5)
        if reference_points is not None:
            while (found := len(self.reference_points())) != reference_points:
                if time.monotonic() > deadline:
                    raise CheckFailed(
                        f"{label}: {self.name} has {found} reference point(s), expected {reference_points}"
                    )
                time.sleep(5)
        self.lab.log(
            f"  {label}: nothing left on {self.name}"
            + (f", {reference_points} reference point(s)" if reference_points is not None else "")
        )


REMOVE = """
$vm = Get-VM -Id $a.vm_id -ErrorAction SilentlyContinue
if (-not $vm) { return }
if (-not $vm.Name.StartsWith($a.prefix)) { throw "refusing to remove $($vm.Name): not a VM of the tests" }
$files = @(Get-VMHardDiskDrive -VM $vm | % Path) + @(Get-VMSnapshot -VM $vm | % { Get-VMHardDiskDrive -VMSnapshot $_ } | % Path)
if ($vm.State -ne 'Off') { Stop-VM -VM $vm -TurnOff -Force }
if ($vm.IsClustered) {
    Get-ClusterGroup | ? { $_.GroupType -eq 'VirtualMachine' -and $_.Name -eq $vm.Name } | Remove-ClusterGroup -RemoveResources -Force
}
# A checkpoint merges into its parent after it is gone, and holds the files until then.
$deadline = (Get-Date).AddMinutes(5)
while ((Get-VM -Id $a.vm_id).Status -match 'Merging' -and (Get-Date) -lt $deadline) { Start-Sleep 2 }
Remove-VM -VM (Get-VM -Id $a.vm_id) -Force
foreach ($file in $files) {
    if ($file -and (Split-Path $file -Leaf) -and $file -like "*\\$($a.prefix)*" -and (Test-Path -LiteralPath $file)) { Remove-Item -LiteralPath $file -Force }
}
"""
REMOVE_FOLDERS = """
foreach ($root in $a.roots) {
    Get-ChildItem -LiteralPath $root -Directory -Filter "$($a.prefix)*" -ErrorAction SilentlyContinue |
        ? { $a.name -eq $a.prefix -or $_.Name -eq $a.name -or $_.Name -like "$($a.name)-r*" } | % {
        $folder = $_.FullName
        for ($attempt = 1; Test-Path -LiteralPath $folder; $attempt++) {
            try { Remove-Item -LiteralPath $folder -Recurse -Force } catch { if ($attempt -ge 10) { throw }; Start-Sleep 3 }
        }
        $folder
    }
}
"""


def remove_vms(lab, name):
    """Removes a test VM with the VMs restored from it, and their folders; never one whose name is not of the tests."""
    if not name.startswith(NAME_PREFIX):
        raise LabError(f"refusing to remove {name}: not a VM of the tests")
    for vm_id, vm in lab.vms(name).items():
        if vm["name"] == name or vm["name"].startswith(name + "-r") or name == NAME_PREFIX:
            lab.host(vm["host"]).ps(REMOVE, vm_id=vm_id, prefix=NAME_PREFIX)
            lab.log(f"  removed {vm['name']} from {vm['host']}")
    lab.host().ps(REMOVE_FOLDERS, roots=[lab.root, lab.volume, f"{lab.volume}\\Hyper-V"], name=name, prefix=NAME_PREFIX)


def clean_up(lab):
    """Removes every VM, folder and job of the tests, as an interrupted run leaves them."""
    remove_vms(lab, NAME_PREFIX)
    for job in lab.abr.items("job", "list"):
        if str(job.get("name", "")).startswith("E2E-"):
            lab.abr.delete_job(job["name"])
            lab.log(f"  deleted job {job['name']}")


def compare(label, name, state, expected):
    """Fails when a guest's disks or files are not those of the backup."""
    for kind in ("disks", "files"):
        now, then = state[kind], expected[kind]
        if now != then:
            missing = sorted(set(then) - set(now))
            changed = sorted(key for key in then if key in now and now[key] != then[key])
            extra = sorted(set(now) - set(then))
            raise CheckFailed(
                f"{label}: the {kind} of {name} differ from the backup's: missing {missing}, changed "
                f"{changed}, extra {extra}"
            )
