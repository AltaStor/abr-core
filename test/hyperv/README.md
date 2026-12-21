# End-to-end tests on Hyper-V hosts

These scripts drive the backup server through its `abr` CLI against Hyper-V hosts, the way an administrator would:
they make test VMs, write data inside them, back them up with jobs, restore them as new VMs or in place, boot what was
restored and check inside the guest that it holds what the backup held. Many cases also break something on the way: a
stop, a killed backup server, a lost S3 storage or share, a VM that moves to another host.

- [What runs where](#what-runs-where)
- [Setting up](#setting-up)
- [Running](#running)
- [The cases](#the-cases)
- [How a restore is checked](#how-a-restore-is-checked)
- [How the storage is lost](#how-the-storage-is-lost)
- [Adding a case](#adding-a-case)

## What runs where

The scripts run on a machine that reaches the backup server's CLI, the hosts over WinRM and the guests over SSH, usually
the backup server itself. They use the hosts as an administrator, to make and remove test VMs and to look at what a run
left behind. The backup server reaches the hosts with the account of its inventory, as in production.

| File | What it holds |
| --- | --- |
| `run.py` | The runner: lists, selects and runs cases, and writes the log and the results |
| `lab.py` | The hosts over WinRM, the backup server through its CLI, the S3 forwarder, and the run's log |
| `image.py` | The Linux test image |
| `windows.py` | The Windows test image, and test VMs with Windows |
| `testvm.py` | Test VMs: making and removing them, writes and checksums inside the guest, what a run left on the VM |
| `steps.py` | Steps the cases share: a VM with its job, backups whose kind is checked, checked restores |
| `cases_*.py` | The cases, by topic |
| `lab.example.json` | The lab's description, to copy to `lab.json` |

## Setting up

1. **The hosts.** Two Hyper-V hosts in one failover cluster with a Cluster Shared Volume, a virtual switch of the same
   name on both, and DHCP behind it. Each needs 600 MiB of memory for VMs to spare, the
   first one 3 GiB for the Windows cases, and the volume about 60 GiB.
2. **The backup server** with the cluster added as an inventory (`abr inventory add --type hyper-v`, see
   `doc/HyperVBackup.md`) and the repositories of the config:

   | Key | Repository |
   | --- | --- |
   | `s3` | S3 |
   | `s3_forwarded` | The same storage with another prefix, whose endpoint is the `listen` address of `s3_forwarder` |
   | `smb` | An SMB share that writes as the backup server's user (Samba's `force user`), see `doc/HyperVBackup.md` |
   | `smb_lost` | An SMB share at an address that no host has a route to; see [below](#how-the-storage-is-lost) |

   Add `s3_forwarded` while a run goes on, since nothing answers at its endpoint otherwise.
3. **Python 3 with pypsrp, paramiko and requests** on the machine that runs the tests; abr-core's virtual environment has
   them. To make the image it also needs `qemu-img` and `virt-customize` (Debian: `qemu-utils`, `libguestfs-tools`).
4. **The config.** Copy `lab.example.json` to `lab.json`, which git ignores, and adapt it. `server` holds the commands
   that stop and start the backup server, for the case that kills it. `stop` must end it as a crash would, its task
   workers included (SIGKILL to its process group), and return once they are gone. `work_dir` is the server's
   `ALTASTOR_HYPERV_WORK_DIR`, by which the tests tell its tool processes on a host from those of other servers.
5. **The secrets**, in the environment only:

   | Variable | What it is |
   | --- | --- |
   | `HV_USER`, `HV_PASSWORD` | An administrator of the hosts, `DOMAIN\user`; `HV_SSL=1` for WinRM over HTTPS |
   | `ABR_USER`, `ABR_PASSWORD` | The backup server's account, to sign in again when the CLI's session runs out |

6. **The test image**, once:

   ```bash
   run.py --prepare-image
   ```

   It downloads the Debian cloud image and checks it against its publisher's checksums, installs the Hyper-V daemons and
   an SSH key made for the tests, and copies it as a VHDX to `image` under `folder` of the config. The image is never
   booted itself. It boots on both VM generations, and takes DHCP on any adapter by its MAC address.

7. **The Windows image**, once, for the cases tagged `windows`:

   ```bash
   run.py --prepare-windows-image
   ```

   It applies Windows Server Core from the installation media of the config (`windows.iso`, a path on the hosts) to a
   VHDX, boots it once and shuts it down. The Administrator's password is made at random and kept beside the Linux image
   in `work` of the config, readable by its owner alone. Windows is not activated, so make the image again when its
   grace period has ended.

## Running

```bash
cd test/hyperv
~/abr-core/.venv/bin/python run.py --list            # the cases and their tags
~/abr-core/.venv/bin/python run.py backup-chain      # one case
~/abr-core/.venv/bin/python run.py backup disks      # every case of these tags
~/abr-core/.venv/bin/python run.py all
~/abr-core/.venv/bin/python run.py --clean           # removes what an interrupted run left
```

Each run writes `run.log`, with every command and its output, and `results.json` to a folder of its own under `results`
of the config. A case passes, fails when a check does not hold, or ends in an error when the lab did not do what the
case needed. Only one run goes on at a time, and it runs one case after the other.

A lab is often shared. After a case that did not pass the run also records what others run on the hosts and how busy these
are, so run such a case again before you take it for a defect.

A case makes its VM `abr-e2e-<case>` from the image, with a job `E2E-<case>`. At the end it removes the VM, what was
restored from it and their folders. The job and its backups go too when the case has passed, and stay for a look when it
has not. `--keep` leaves everything in place. A VM whose name does not start with `abr-e2e-` is never touched.

## The cases

| Tag | Case | What it shows |
| --- | --- | --- |
| backup | `backup-chain` | Full, incremental, incremental with no changes, synthetic full and an incremental on it, on S3; one reference point stays; restored to both hosts |
| backup, smb | `backup-smb` | The same chain on an SMB share |
| backup | `backup-gen1` | A generation 1 VM: BIOS, the system disk on IDE; the restored VM has its disks in the same slots |
| backup | `backup-encrypted` | An encrypted chain, a new key that starts a full, restores with each key and with a key given by hand |
| backup | `backup-off` | A VM that is off: a full, an incremental without changes, and one of what the VM wrote before it was turned off again |
| backup | `backup-checkpoints` | A VM with checkpoints of its own: the backups stay incremental while checkpoints are taken and deleted, and the VM keeps its checkpoints |
| backup | `backup-resize-add` | A resized and an added disk are backed up in full, the others incrementally |
| backup, windows, smb | `backup-windows-vss` | A Windows guest: application-consistent backups after which no VSS writer has an error |
| disks | `disks-kinds` | A fixed disk, a 4K disk, a VHD and a disk with 1 MiB blocks: restored with the size, type, sector and block size they had; the VHD becomes a VHDX |
| restore | `restore-in-place` | A damaged running VM restored in place keeps its ID and adapter, the replaced disks are gone, and the next backup is a full |
| restore | `restore-in-place-stop` | A restore in place stopped while it writes the disks: the VM keeps its own disks and data |
| restore | `restore-stop` | A restore to the other host stopped midway leaves no VM, folder or tool process |
| restore, cluster | `restore-cluster-role` | The restore of a highly available VM gets a role of its own, and none with `--no-cluster-role` |
| restore | `restore-tpm` | The restore of a VM with a virtual TPM has a new one, and the session says so |
| restore | `restore-loader-file` | A generation 2 guest that boots from `\EFI\debian\shimx64.efi` and has no fallback loader: its restore as a new VM boots, or the session names the file and `\EFI\BOOT\BOOTX64.EFI` |
| control | `control-stop` | A backup stopped before its checkpoint, while it writes the disks, and while the checkpoint becomes a reference point: nothing stays, and the next backup is incremental |
| control | `control-idle-connection` | The second disk takes over three minutes longer than the first, so Windows closes the first one's WinRM connection: the backup completes |
| control | `control-server-killed` | The backup server killed while a backup writes the disks: once it is back it removes the checkpoint and the tool's process, and the next backup is incremental |
| control | `control-s3-lost` | The S3 storage lost for 40 s during a backup and during a restore: both wait and complete |
| control | `control-s3-gone` | The S3 storage gone before a backup, which then takes no checkpoint, and gone for good during one: both fail and name the host and the storage |
| control, smb | `control-smb-lost` | The SMB share lost for 90 s, longer than Windows itself bridges, during a backup and during a restore: both wait and complete |
| control | `control-storage-move` | The storage of a VM with four disks moves while a backup reads the first two: the others are read at the new place, and the session names the old files that stay. A backup that is done before a move has ended waits for it. The backups after it are incremental |
| control | `control-checkpoint-removed` | The recovery checkpoint removed by hand while the backup reads the disks: the backup holds the data of its checkpoint, warns that it left no reference point, and the next one is incremental |
| control, cluster | `control-migrate` | A highly available VM that moves to the other host and back is backed up incrementally on each |
| control, cluster | `control-migrate-during` | A VM that moves live to the other host while its backup runs: the backup completes and restores with the data of its checkpoint; nothing stays, and the next backup is incremental |

## How a restore is checked

A test VM has a system disk from the image and data disks that carry no file system. The first block of a data disk
names it, so that the guest finds it behind any controller. The tests write random blocks to the data disks and random
files under `/var/lib/abr-e2e` (`C:\abr-e2e` on Windows) on the system disk, and before a backup they take the SHA-256 of each whole data disk and
of each file inside the guest. After a restore the restored VM is started, and the same checksums taken inside it must match
those of the backup's point. A Linux guest is reached over SSH at the address it reports, so its network works as well; a
Windows guest is reached through PowerShell Direct on its host.

After a backup, and after one that was stopped or failed, `expect_clean` waits until the VM has no recovery checkpoint
and no disk with a checkpoint's file under it, the host runs no abr-vhdx-tool of this backup server, and the VM has
exactly the reference points it should have: one for each job.

## How the storage is lost

Nothing that others use is stopped:

- **S3:** `run.py` runs a TCP forwarder in front of the storage, at the `listen` address. A case breaks its connections,
  lets it refuse new ones, or limits what it carries, so that there is time to stop or break a run.
- **SMB:** the share of `smb_lost` is named by an address of the file server that the hosts have no route to, such as that
  of an internal bridge. A case gives one host a route to that single address and takes it away to lose the share. The
  route is in no permanent store, so a restart of the host ends it too.

The file server must not offer the hosts another of its addresses, or they go on over that one, so SMB Multichannel has
to be off there. With Samba on the backup server itself, one share serves both repositories, each in a folder of its own:

```ini
[global]
   server multi channel support = no

[abr-e2e]
   path = /srv/abr-e2e
   valid users = <share user>
   force user = <user the backup server runs as>
   read only = no
   create mask = 0640
   directory mask = 0750
```

```bash
abr repo add --name HV-E2E-SMB --type smb --path /srv/abr-e2e/plain --address '\\192.0.2.10\abr-e2e\plain' --username <share user> --password
abr repo add --name HV-E2E-SMB-Lost --type smb --path /srv/abr-e2e/lost --address '\\172.17.0.1\abr-e2e\lost' --username <share user> --password
```

The second one is added with a warning that its account was not checked, since no host has a route to it yet.

## Adding a case

A case is a function of the lab in a `cases_*.py` file, with `@case(name, title, tags...)`. It raises `CheckFailed` when
a check does not hold, and may return notes for `results.json`. `vm_with_job` gives it a running VM with a job and
removes both, `backup` runs the job and checks what kind of backup it was, and `restore_new` restores a backup as a new VM
and checks it.
