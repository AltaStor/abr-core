# Hyper-V backup and recovery

How AltaStor backs up and restores Microsoft Hyper-V virtual machines, what it
needs from the Hyper-V side, and what to expect when something goes wrong.
Hyper-V on Windows Server 2022 and 2025 is supported.

## The data mover runs on the host

VMware disks are moved by abr-vmdk-tool on the backup server, which reaches
them through VDDK. Hyper-V disks are moved by **abr-vhdx-tool**
(built in the `abr-disk-tools` repository), its Windows counterpart: the same commands,
options and `--json` results, and the same `.abr` repository format. It runs on
the Hyper-V host itself, where it opens a checkpoint's disk through the Windows
virtual disk service and reads exactly the sectors the guest sees -- VHD, VHDX
and differencing chains alike. The backup server starts it there over WinRM,
one run for each disk and two disks at a time by default, and follows its
progress.

At the start of each backup or restore the backup server makes sure the host holds
its copy of the tool and of its PowerShell scripts, in a folder named by their
SHA-256 under `ALTASTOR_HYPERV_WORK_DIR` (by default
`C:\ProgramData\AltaStor\abr-hyperv`). When that folder is there with every
file intact, nothing is uploaded; otherwise the files go to a staging folder,
are checked, and are moved into place. Another build of the backup server gets a
folder of its own, so several backup servers can share a host without replacing
each other's files. For the rest of the run the scripts are read from that
folder instead of being sent with every command.

The tool and the scripts run as the inventory account, an administrator of the
host, so nobody else may be able to change them. Before every run the backup server
closes the work folder to every account but SYSTEM and the Administrators group,
with inheritance off, and removes from it what other accounts put there while
it was open, links and junctions included. A folder of a build that holds a
file of no build, a file of another owner or a link is replaced with a fresh
copy. What had to be put right is a warning of the session. The run is refused
when the work folder, or a folder above it, is a link or a junction, or when a
folder above it lets another account replace the folders in it: then set
`ALTASTOR_HYPERV_WORK_DIR` to a folder that only administrators can change.
Old folders of the backup server stay usable, since every backup server connects as an
administrator.

Every run marks the folder it runs from with the time. When a new build is
uploaded, the folders of other builds that were not used for
`ALTASTOR_HYPERV_BUNDLE_KEEP_DAYS` (30 days; 0 keeps them all) are removed,
unless their tool is running or a file in them is open. A backup server that
still needs a removed folder uploads it again at its next run; one of a
version that does not mark its folder yet counts from the day of its upload.

abr-vhdx-tool itself takes the Windows libraries it needs from
System32 alone, never from the folder it lies in, and its OpenSSL reads no
configuration file. `ALTASTOR_VHDX_TOOL_PATH` names
the backup server's copy of `abr-vhdx-tool.exe`. Unset, the server takes the one the
`altastor-backup-vhdx-tools` package installs,
`/opt/altastor-backup/tools/abr-vhdx-tool/x64/abr-vhdx-tool.exe`, or a copy placed
in `tools/abr-vhdx-tool/` without the `x64/` folder. With no copy on
the backup server, each host must have the tool installed at
`ALTASTOR_HYPERV_TOOL_PATH` (by default `C:\Program Files\AltaStor\abr-vhdx-tool.exe`).

## What it needs

| From | What | Why |
| --- | --- | --- |
| Every Hyper-V host (every node of a cluster) | Windows Server 2022 or 2025 | The supported versions. The server does not check the version, so an older host is not refused, but it is not supported |
| Every Hyper-V host (every node of a cluster) | WinRM over HTTPS, TCP 5986 (or HTTP, TCP 5985, when the inventory is set to HTTP) | Inventory, checkpoints, VM configuration, running abr-vhdx-tool, building and changing VMs on restore |
| The registered account | Local administrator on every node, best a domain account (see *The account* below) | Hyper-V WMI, and the elevated token abr-vhdx-tool needs to attach virtual disks |
| The repository | **S3** (or S3-compatible), reachable from every host and from the backup server; or an **SMB** repository, a share every host reaches and the backup server mounts (see below) | The host writes and reads the disks; the server keeps the manifests, merges chains, applies retention and verifies. Both have to reach the same storage |
| The VM | Configuration version 8.0 or later for incremental backups | Resilient change tracking (RCT) starts with version 8.0; older VMs get a full backup every time |

### The account

Register the inventory with a domain account that is a local administrator of
every node. For a standalone host a local account will do as well.

Windows filters the rights of local accounts that sign in over the network:
only the built-in Administrator keeps the administrator rights. A host with the
Desktop Experience then refuses any other local administrator over WinRM, in
the same way as a wrong password. To use such an account, set this value on the
host; it counts from the next sign-in, without a restart:

```powershell
Set-ItemProperty HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System LocalAccountTokenFilterPolicy 1 -Type DWord
```

The value lifts the filter for every local administrator of the host, not only
for the registered account: anyone who has the password of one of them can then
administer the host over the network. A domain account needs no such change.
The built-in Administrator needs it only on a host whose security policy turns
on *Admin Approval Mode for the Built-in Administrator account*.

The server checks the rights of the account each time it signs in. An account
that gets in without administrator rights, as a member of *Remote Management
Users* does, is refused when the inventory is added.

### WinRM: HTTPS by default

A Hyper-V inventory connects over WinRM HTTPS (port 5986) unless it is set to
HTTP (`--protocol http`, port 5985; *Protocol* in the web UI). `--port` moves
the port and keeps the protocol. The server never falls back from HTTPS to
HTTP: when a host has no HTTPS listener, or offers a certificate the server
does not trust, adding the inventory is refused and a backup or restore fails
with that reason. A self-signed certificate is accepted with `--insecure`
(*Skip TLS verification*). Every node of a cluster is reached the same way.

An inventory registered before the setting existed is checked once: the first
connection tries HTTPS, then HTTP, and the protocol that answered is saved.
From then on it is used strictly; an inventory that settled on HTTP logs a
warning to set up HTTPS and switch it with `abr inventory edit --protocol https`.

A WinRM HTTPS listener with a self-signed certificate, on each node:

```powershell
$cert = New-SelfSignedCertificate -DnsName $env:COMPUTERNAME -CertStoreLocation Cert:\LocalMachine\My
New-Item -Path WSMan:\localhost\Listener -Transport HTTPS -Address * -CertificateThumbPrint $cert.Thumbprint -Force
New-NetFirewallRule -DisplayName 'WinRM HTTPS' -Direction Inbound -Protocol TCP -LocalPort 5986 -Action Allow
```

### Signing in: Kerberos first, then NTLM

A domain account signs in to the hosts with Kerberos, and with NTLM where
Kerberos cannot be used. Nothing has to be set for it: the server may be
outside the domain, use another DNS and know the hosts by their addresses.
Every scan of the inventory first asks the host it is registered with for the
DNS name of the account's domain, the domain controllers nearest to the host
and the DNS names of all nodes, and keeps them with the inventory. The scan
signs in to the nodes with them, and so do the next connections. The server
log says which one was used: `Connected to Hyper-V host ... with Kerberos`.

NTLM is used

- for a local account of the hosts, which no domain knows;
- for the first connection of an inventory, and after its username changed,
  until a scan has asked the host. Where NTLM is switched off or the account
  is in *Protected Users*, register the inventory with the DNS name of a node
  or of the cluster and the account as `user@domain` with the DNS name of its
  domain (`backup@corp.example.com`), on a server whose DNS or
  `/etc/krb5.conf` knows the domain: the first connection then uses Kerberos
  too, and so does every connection to the nodes, by the names the cluster
  gives for them;
- when Kerberos fails, for example because no domain controller answers the
  server on port 88 (TCP and UDP) or the clocks differ by more than five
  minutes. The server log gives the reason, and Kerberos is tried again after
  10 minutes. A wrong or expired password and a locked account are not tried a
  second time with NTLM, so they count as one bad attempt.

The server writes the domain controllers into `krb5-hyperv.conf` in the folder
of its credentials key. `/etc/krb5.conf`, or the file `KRB5_CONFIG` names,
comes first, so settings made there win. A backup may take longer than a
ticket lasts, so a run signs in again every five minutes; when no domain
controller answers at that moment, the sign-in it has stays in use.

Kerberos needs the Python modules `gssapi` and `krb5` on the server. Without
them it uses NTLM alone and says so once in its log.

### A shared local repository

The quickest repository for Hyper-V is a local one: the server shares every
local repository it adds, the Initial Repo it creates itself included, as a
hidden SMB share with a generated account, and gives the hosts its address and
the account on every run; nothing is set up on the hosts. Every host needs TCP
445 to the backup server. A local repository added unshared (`--no-share`), or one
whose share could not be made, is shared later with `abr repo share add` or the
"Share over SMB" switch in its settings. `DeploymentBuildAndScenario.md` covers
how the share is made. `abr repo share protect on` locks each backup session
against the hosts once it is written (`LockedSessions.md`).

### An SMB repository

A local repository is a folder of the backup server, which Windows cannot see. For
Hyper-V, use an SMB repository: a share every Hyper-V host reaches, which the
backup server mounts as a folder of its own (Samba on the backup server sharing that
folder, or a NAS share the backup server mounts):

```bash
abr repo add --name "HV-SMB" --type smb --path /mnt/hv --address '\\backup01\hv' --username 'CORP\backupsvc' --password
```

`--address` (or `--server` and `--share`) names `\\backup01\hv`, which must be
the same storage as `--path` (the share may go on into a folder of it,
`\\backup01\hv\altastor`). abr-vhdx-tool then writes each backup to that folder
through the share, and the backup server reads it at `--path`. The backup server does
not mount the share itself; `--path` must already be mounted.
Local repositories that named a share before SMB repositories existed become
SMB repositories when the server starts. A WinRM session has no network credentials
of its own, so the host opens the share for each run with the repository's
`--username` and `--password`, or with its host account (`--host-user` and
`--host-password`) when it has one. The inventory's account is never used for
the share: a share mounted by hand without an account is refused for Hyper-V
jobs, restores and replicas. With a host account the hosts get only that
account, and each backup session is locked against it once it is written, so a
compromised host cannot change the backups written before; `LockedSessions.md`
covers how to prepare the share for it.
`--password` without a value reads `ABR_REPO_PASSWORD` or prompts for it, so the
password never shows on the command line.

Every node needs TCP 445 to the share. The backup server creates every backup
folder itself, so the hosts must be able to write into folders it made:

- **A share on another server** is mounted on the backup server with the
  repository's account, which the hosts use as well, so it needs no
  `force user`.
- **A share that Samba on the backup server itself serves** from `--path` must
  write as the user the server runs as (Samba's `force user`): the
  folders belong to that user and nobody else may write into them (mode 0750).
- **A share for a host account** must not have `force user`. It keeps NT ACLs,
  by which the server opens each session for the hosts and locks it again; see
  `LockedSessions.md`.

The encryption keys and the S3 secret key reach the tool on its standard
input (`--stdin-keys`), never on its command line, where process-creation
auditing (event 4688) would keep them. They travel to the host as PSRP secure
strings, parameters of the remote command rather than script text, so they
also stay out of PowerShell's script block logging. The S3 access key, an
identifier rather than a secret but half of the credentials, goes the same
way when the backup server's abr-vhdx-tool reads it from its standard input; with
an older tool it stays on the command line.

For an S3 repository the tool is started with
`AWS_EC2_METADATA_DISABLED=true`. Its S3 client would otherwise ask the EC2
instance metadata service for a region first, and on a host outside EC2 that
question takes 21 seconds to time out, in every run of the tool.

Supported disks are VHDX, VHD and differencing disks (a VM with checkpoints of
its own). Pass-through physical disks, shared VHD Sets (`.vhds`) and drives
without a disk file are skipped with a warning in the session. A VM with no supported disk fails.

## How a backup runs

It mirrors the VMware backup step for step:

| VMware | Hyper-V |
| --- | --- |
| ESXi host connected? | VM state backup-ready? (running, off, saved or paused; not mid-transition, not critical, not merging disks or migrating) |
| Quiesced snapshot | Recovery checkpoint (snapshot type 32768), application-consistent through the guest's VSS, crash-consistent as a fallback (or a failed session with `--on-quiesce-failure fail`) |
| abr-vmdk-tool reads the snapshot disk through VDDK, CBT says what changed | abr-vhdx-tool on the host reads the checkpoint's disk, RCT says what changed |
| Remove the snapshot | Turn the checkpoint into a reference point |

The work is done on the hosts and the server only follows it, so Hyper-V
backups do not count against `MAX_CONCURRENT_BACKUPS`. Up to
`ALTASTOR_HYPERV_BACKUPS_PER_HOST` of them (2 by default) run at a time on each
node, counted by the node that owned the VM at the inventory's last scan.
Together with the backups of the other platforms and backup copies they leave
one of the `BACKUP_WORKER_COUNT` workers free for restores and other tasks. Two backups of the same VM never run at once. A backup copy
counts against `MAX_CONCURRENT_BACKUPS`, since its data moves through the
server.

1. Any recovery checkpoint an interrupted backup of the same VM left behind is
   removed first. The same cleanup runs when the server starts.
2. abr-vhdx-tool on the node that owns the VM checks that it can reach the
   repository (`info` on the run's folder, with the same storage options and
   credentials the backup uses) and, for an SMB repository, that it can write
   there (a small `abr-write-check` metadata file it saves and removes again).
   A node that cannot reach it, or whose share account may only read, fails the
   run with the reason before the VM is touched: no checkpoint is taken and the
   previous backup's reference point stays.
3. For a running VM the volumes that hold its disks are asked for their free
   space, since the VM writes beside its disks while the backup holds the
   checkpoint, and a volume that fills stops every VM on it. With less than
   `ALTASTOR_HYPERV_CHECKPOINT_MIN_FREE_MIB` free (1024 MiB; or less than the
   size of the VM's disks there, when they are smaller) the run fails before
   the checkpoint is taken. With less than
   `ALTASTOR_HYPERV_CHECKPOINT_WARN_PERCENT` (10 %) of the size of those disks
   it goes on with a warning. 0 turns either check off. A drive, a mounted
   folder, a Cluster Shared Volume and a share are all measured; a volume that
   does not tell its free space is not checked, and a VM that is off, saved or
   paused writes nothing.
4. The checkpoint freezes the VM's disks: from then on the VM writes to new
   differencing disks, and the files the backup reads no longer change. Taking
   it also turns RCT on for the VM's disks.
5. Each disk is backed up by abr-vhdx-tool on the node that owns the VM:
   `backup --vhdx <checkpoint disk>` for a full backup, with
   `--type incremental --change-id <RCT id>` for an incremental, against the
   RCT id the previous backup recorded for that disk. The tool reports the
   disk's new RCT id, which the manifest keeps for the next incremental.
   `ALTASTOR_HYPERV_PARALLEL_DISKS` disks (2 by default) run at a time, each
   with its own tool run and WinRM connection; when one fails, the others still
   running are stopped and the run fails with the first failure.
   A disk may take as long as it needs, also to a slow NAS. It is stopped, and
   the run fails, only when the tool reports no further percent for
   `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` (900 s by default), or for the
   time in which 1% of the disk moves at 1 MB/s if that is longer (about 3
   hours for a disk of 1 TB). The same holds for a restore and for the update
   of a replica.
6. The checkpoint is turned into a **reference point**: Hyper-V merges it back
   into the VM's disks and keeps the change tracking position it marked. The
   session records the new reference point at once.
7. Once the restore point is in the catalog, the reference points of the VM
   that no job needs any more are removed, in one call, after an active full
   as after an incremental. One already gone is not an error; one that cannot
   be removed is a warning of the session (`reference_point_left`), and the
   next sweep tries again.

The catalog records every reference point that a backup of this server left, by
inventory, VM and job, apart from the restore points. A job needs only the
newest reference point it left on a VM, while the job exists, still protects
the VM, and the restore point of that reference point is in the catalog. The
rest are removed after a backup of the VM, in the background after a job or a
chain is deleted or a VM is taken out of a job, after a rescan of the
inventory, and when the server starts. The first start of this version records
the reference points that the existing restore points name, so those that
earlier versions left go too. A configuration export carries the records, and
an import takes them over, also from an export of an earlier version, whose
restore points name the reference points. `abr repo rebuild` records those of
the sessions it adds. A reference point that another server or another product
made is never touched, since the catalog does not name it; the same holds for a
session taken over with `abr backup import`, and for one of 26.11 or earlier
that a rebuild adds, which does not name its server. When every node of the
inventory answers and none has the VM any more, its records are dropped, since
its reference points went with it; while a node does not answer, they are kept
for the next sweep.

When the host loses its repository while a disk is written (an SMB share during
a network outage, a file server failover or a Samba restart; an S3 storage that
stops answering during a network outage, a load balancer failover or a restart
of the S3 service), the run goes on: the server checks from the host whether the
repository can be reached again, waits up to `ALTASTOR_HYPERV_RECONNECT_SECONDS`
(300 s by default) for it, removes what the failed attempt wrote and backs that
disk up again from the start, from the same checkpoint, up to
`ALTASTOR_HYPERV_STORAGE_ATTEMPTS` (3) times. The session log says so with a
warning. A share lost just before the tool opens it is waited for the same way;
a folder missing on a share the host does open, or an account the share refuses,
fails the run at once. A repository that cannot be reached again within that
time, or a disk that fails on every attempt, fails the run, naming the host and
the share or the S3 endpoint. An S3 storage that does not answer is reported as
such, whether before the run or during it, and not as a missing bucket. **Do not
move a VM's storage while its backup runs**, and start no backup during a move
(it is refused as `is busy (StorageMigrationPhaseOne)`). Hyper-V allows the
move, and the backup still has the right data:

- A disk that is being read stays readable at its old place to the end. A disk
  whose turn comes later, or that is started again, is read from where the
  checkpoint has it by then. The change tracking moves with the disks, so the
  next backup is incremental.
- Hyper-V deletes the old file of a disk when that disk has moved, and does not
  try again when the backup has the file open. Such `.vhdx`, `.rct` and `.mrt`
  files stay in the old folder. The session names them in a warning
  (`old_disk_files_left`) and leaves it to you to delete them, since another VM
  may use a disk they are the parent of.
- During a move Hyper-V neither turns a checkpoint into a reference point nor
  removes it. A backup that has read its disks by then waits up to
  `ALTASTOR_HYPERV_MOVE_WAIT_SECONDS` (3600) for the move to end, whether of the
  storage or of the VM to another node. After that the backup is kept with a
  warning (`checkpoint_left`), and the next backup of the VM removes
  the checkpoint and can still be incremental. A stop during the wait ends
  the run without a restore point.

A write that failed because the share is full is not retried: the session says
that the repository ran out of space, with the free space when the disk
started and the room the disk takes on the host before compression (an upper
bound, since the data is compressed). The count of written bytes abr-vhdx-tool
prints with a write error is left out of every message: it does not reflect
what was written.

A job's runs follow the usual schedule rules: the first backup is full, the
following ones incremental, with active and synthetic full backups on their own
schedules or on demand. A synthetic full merges the chain on the backup server
(abr-vmdk-tool `copy`) and keeps the newest RCT ids, so the next incremental
carries on from it. Each planned full, active or synthetic, starts its chain in
the repository folder `<job id>/<vm id>`, and each incremental goes into the
folder of the restore point it continues, as the catalog records it, also when
it turns into a full during the run (`IncrementalFallbackToFull`). A chain an
older server started in a folder named after the VM continues there until its
next planned full.

An incremental backs up in full only the disks that need it, each with a
warning in the session, and goes on incrementally with the others:

- a disk with no RCT id from the previous backup, such as a disk added since or
  a VHD disk (`change_tracking_missing`);
- a disk that changed size since the previous backup (`disk_size_changed`);
- a disk whose previous id RCT no longer knows, such as a disk that was moved,
  compacted, merged by hand or replaced (`change_tracking_reset`). The tool
  refuses such an incremental before writing anything, so that disk starts over
  at once and the disks already written are kept.

Such a restore point holds full backups of some disks and incrementals of the
others, as on VMware and Proxmox VE: a restore and a synthetic full start each
disk's chain at its own newest full backup. When every disk starts over, as for
a VM of configuration version below 8.0, the session is a full backup with the
reason `IncrementalFallbackToFull`.

Whatever happens, the checkpoint does not outlive the run, and a failed or
stopped run leaves no disk image in the repository: a stop ends abr-vhdx-tool
on the host, then the session's folder is removed, retried for up to
`ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS` while the host lets go of its files. A
folder that still cannot be removed is named in the session's message, and the
next backup of the job removes it. The same holds when the server stops or
crashes during a backup: when it starts again it ends the abr-vhdx-tool run of
that session on every node of the inventory, then removes the checkpoint and the
session's folder the same way. Until then the session says that what it had
written is being removed. A folder still held by then, or one on a share that is
not mounted yet, is named in the session's message with the reason and left to
the next backup of the job. A failed run keeps the
previous backup's reference point, so the next incremental still has its
position, and removes the reference point it made itself, also when it fails
after the checkpoint was turned into one. A session the server lost at that
point leaves its reference point recorded, and the next backup of the VM
removes it.

If the checkpoint cannot be turned into a reference point, it is removed
instead, with a warning (`reference_point_failed`). If it cannot be removed
either, it stays, with the warning `checkpoint_left`, and the next backup of
the VM removes it. The backup is kept in both cases, and so are the change
tracking positions: Hyper-V tells what changed since a position also without
a reference point, so the next backup is incremental. A disk whose position
Hyper-V no longer knows is backed up in full then (`change_tracking_reset`).

## SQL Server, Exchange and their logs

The backup of a running Windows VM is application-consistent: Hyper-V has
the VSS writers in the guest, those of SQL Server and Exchange among them,
bring their files into a consistent state before the checkpoint is taken.
The writers see it as a **copy** backup, not as a full one:

- **It does not truncate logs.** Exchange deletes its transaction logs only
  after a full or incremental backup, and SQL Server truncates the log of
  a database in the full or bulk-logged recovery model only after a log backup.
  With ABR backups alone these logs grow until their disk is full.
- **It does not disturb the application's own backups.** The log chain of
  a SQL Server database and the base of its differential backups stay as they
  are. That base cannot be an ABR backup, so the application's own tool still
  needs full backups of its own.

Keep the logs in check inside the guest, as you would without ABR:

- with the application's own backups: log backups of the SQL Server databases,
  and for Exchange full or incremental backups by a tool that supports it, such
  as Windows Server Backup set to *VSS full Backup*. They also cover a restore
  to a moment between two ABR backups;
- or with the simple recovery model of SQL Server or the circular logging of
  Exchange, where losing the changes since the last backup is acceptable.

No setting turns ABR backups into full ones for the writers, and the registry
value `BackupType` under `HKLM\SOFTWARE\Microsoft\Virtualization\VssRequestor`
in the guest does not either. This is on purpose: Hyper-V tells the writers
that the backup is complete a few seconds after the freeze, before ABR has read
the disks. After a full backup an application would delete its logs at that
moment, while no backup holds them yet.

A crash-consistent backup (`--guest-consistency crash`, a VM that is not
running, or the fallback when the guest cannot be quiesced) does not involve
the writers at all, so it truncates no logs either.

## What a restore point holds

Per VM (`vm_config` in the manifest): generation, configuration version,
processor count, startup/dynamic memory, firmware (BIOS/UEFI, Secure Boot and
its template, boot order), TPM, network adapters (switch, MAC, VLAN with its
trunk or private settings, and the settings below), the
controller slot of every hard disk and DVD drive, automatic start/stop actions,
notes, and which integration services are on (Time Synchronization, Heartbeat,
Key-Value Pair Exchange, Shutdown, VSS, Guest Service Interface); the reference
point the backup left.

Of each network adapter also: MAC address spoofing, DHCP guard, router
advertisement guard, port mirroring, IEEE priority tagging, NIC teaming in the
guest, device naming, the limits of broadcasts and of dynamic IP addresses, the
bandwidth limits, the weights of virtual machine queues and SR-IOV, the IPsec
offload limit and whether the cluster watches its network. A restore as a new
VM and one in place set back those that differ. A setting the host refuses, for
example SR-IOV on a switch without it, is a warning. Access control lists and
isolation by virtual subnet are not recorded.

Of a running guest also its network as the integration services report it, by
adapter (`guest_network`): whether an address comes from a DHCP server, the
addresses, the gateways and the DNS servers. A Linux guest may not tell about
DHCP; it is recorded as unknown then. When nothing is reported, `missing` says
why, for example `vm_not_running`. Restores to Hyper-V do not use it.

Per disk: controller slot, the base disk path and identifier, virtual size,
logical and physical sector size, block size, VHDX type, the RCT id, and where
its backup is in the repository.

## Recovery

A Hyper-V restore point is restored to a Hyper-V inventory only. Its disks are
written by abr-vhdx-tool on the target node, straight from the repository:
`restore --vhdx` creates the VHDX from the full backup, then applies each
incremental up to the restore point onto it (`--force`), in order. Up to
`ALTASTOR_HYPERV_PARALLEL_DISKS` disks are restored at a time, as in a backup.

A dynamic disk is created with the block size the backup recorded for its
source (`--block-size`), so it takes the room the source took: a disk made
with 1 MiB blocks, as recommended for Linux guests, would take more with the
default of 32 MiB. A disk asked for as fixed is created as a fixed VHDX
(`--fixed`) and restored into. On NTFS, and on a Cluster Shared Volume over
it, Windows fills a new fixed disk with zeros first, which takes time in
proportion to its size; the session log says how far that is. Both need
abr-disk-tools with these options. With an older tool a dynamic disk gets the
default block size, and a fixed disk is restored as a dynamic one and
converted on the host afterwards, which writes its data twice and needs room
for both files meanwhile.

**Out of place** (`abr restore start --new-name ... --target-host ... --datastore ...`,
or *New location* in the console's restore wizard) builds a new VM on the chosen
host: the disks go under `<volume>\Hyper-V\<new name>\Virtual Hard Disks`
(at the root of a Cluster Shared Volume or share), the VM gets the backup's
generation, configuration version, processors, memory, Secure Boot settings,
adapters and DVD drives, each adapter on the virtual switch the network mapping
names, and boots from the disk it booted from (see below for a guest that boots
from a loader file). It also gets what an in-place
restore sets back (below): the processor's reserve, limit and weight, nested
virtualization, the memory weight, the automatic start and stop actions, the
checkpoint type and the integration services; the session lists what differed
from a new VM's defaults, and a setting that cannot be set is a warning. The
configuration version is kept when the host can create it, else the VM gets the
host's default with a
warning: a VM of a newer version does not run on nodes of an older Windows. A
legacy adapter of a generation 1 VM is created as one. A DVD drive gets its
media when the host has that file, else it stays empty with a warning. With
`--preserve-mac` each adapter gets the MAC address the backup recorded as a
static one; without it the adapters get new ones, since the source VM may still
be on the network.

A generation 2 guest can boot through an entry in the VM's UEFI variables that
names a loader file, for example `\EFI\debian\shimx64.efi`, which the Debian
installer sets up. A new VM starts with empty UEFI variables, so that entry is
not brought back and the firmware looks only for the fallback loader
`\EFI\BOOT\BOOTX64.EFI` on the EFI partition. A guest without that file does not
boot (Hyper-V logs event 18603, "failed to boot an operating system"), and the
session warns about it with the name of the file the source booted from. A
replica is created the same way and gets the same warning. Windows Boot Manager
needs none: Windows keeps the fallback loader beside it, and Debian's cloud
images have one too. In a Debian guest,
`grub-install --force-extra-removable` before the backup writes it; a restored
VM that does not boot can be started from a Debian installation medium in
rescue mode to reinstall GRUB to the removable media path. An in-place restore
keeps the VM's own UEFI variables.

On a node of a failover cluster the new VM becomes highly available, with a
cluster role of its own, when the source VM was and the VM's configuration and
disks go to a Cluster Shared Volume or an SMB share. `--cluster-role` asks for
the role whatever the source was, and is refused before anything is written
when the host is not a cluster node or a file would be on local storage;
`--no-cluster-role` leaves the VM to its host. A copy of a highly available VM
restored to local storage gets no role, and the session says why. The VM's configuration goes to the `--datastore` volume, under
`<volume>\Hyper-V\<new name>`. `--datastore-map` places the disks of each source storage location,
and `--disk-datastore "SCSI0:1=E:"` one disk by its slot, which wins over the
mapping of its location; both move only disks, never the configuration; `--network-map` connects the adapters of each source
switch, and `--nic-network "nic2=Isolated"` one adapter by its name, so two
adapters on one switch can land on different ones. The source VM is not touched. Before anything is written the
restore checks, on the host itself, that every target storage location exists
there and has room, that every mapped virtual switch exists, and that the name
is free. The room a dynamic disk needs is what its file took on the host when the
backup was made; for a backup made before that was recorded, what the disk took
at a later backup of it, else what the source VM's disk takes now (asked of the
source VM's own inventory when the restore goes to another one, for up to
`ALTASTOR_HYPERV_SOURCE_SIZE_SECONDS`), and only without any of these the data
of the chain's backups, at most the disk's capacity. The session log names, per
disk, how much it needs and where that figure comes from. For a backup that
recorded what its disks took on the host, `abr restore context` gives that figure
as the disk's `used_bytes`, and `abr restore start` refuses a target storage
location with less free space at its last scan before the session starts. A VM that had a virtual TPM gets a new one, so secrets sealed to the
old TPM (BitLocker keys, for one) need their recovery keys; the session warns
about it.

A restore rides out a short loss of the repository the way a backup does: when
the host loses the share (a network outage, a Samba restart on the file server
or on this server) or the S3 storage while it reads a disk, the server waits up
to `ALTASTOR_HYPERV_RECONNECT_SECONDS` for the host to reach it again, removes
the unfinished disk and restores that disk again from its full backup, up to
`ALTASTOR_HYPERV_STORAGE_ATTEMPTS` times, with a warning in the session log.
A share that does not come back in time, or a disk that cannot be read on any
attempt, fails the restore naming the host and the share; any other failure
(a wrong key, a full target volume, an account the share refuses, a backup folder
missing on a share the host does open) is not retried.

A Windows guest restored out of place sees its disks as new ones: with the
default SAN policy (`OfflineShared`) it boots from the system disk but leaves
the data disks Offline in Disk Management. The data is there; bring the disks
online in the guest:

```powershell
Get-Disk | Where-Object IsOffline | Set-Disk -IsOffline $false
```

(`Set-Disk -IsReadOnly $false` for a disk that comes up read-only), or set
`san policy=OnlineAll` with `diskpart` in the source VM beforehand, so later
restores come up online.

**In place** (`abr restore start --in-place --force`, or *Original location*
with the typed confirmation in the console) keeps the VM itself -- its id and
cluster role -- and replaces its disks. The restored disks are written next to
the current ones, then the VM is turned off, set back to the configuration the
backup recorded, pointed at the restored files, and only then are the replaced
files deleted. A VM with checkpoints is refused: replacing disks under a
checkpoint chain would break it; when the checkpoint belongs to a backup that is
running, the session names that backup. Its next backup is a full one, since the
new disks start their change tracking over.

A backup may start while the restore writes the disks. The VM then gets the
restored disks all the same and can be used, and the session goes on until the
backup has removed its checkpoint and the replaced files are deleted. Stopping
the session at that point only ends the wait. Files that have to stay, since a
checkpoint somebody took during the restore needs them or since they are not the
disks the VM had when the restore started, are named in a warning
(`in_place_checkpoint_disks`).

What an in-place restore sets back to the restore point, and the session lists
what it changed:

- processor count, reserve, limit and weight, and nested virtualization;
- memory, dynamic memory with its minimum, maximum and buffer, and memory weight;
- notes, automatic start and stop actions, and checkpoint type;
- the integration services: each is turned on or off as the backup recorded it,
  so a VM that keeps its own time keeps Time Synchronization off; a service the
  host does not have or does not let change stays as it is, and the session
  warns and names it;
- the boot order, when the VM booted from one of the restored disks (generation
  2) or always (generation 1);
- the network adapters: an adapter of the backup that the VM no longer has is
  created again with its name, switch, VLAN, settings and, if it had one, its
  static MAC address; an adapter added after the backup is removed; one moved to
  another switch or VLAN, or with other settings, goes back. Adapters are matched by the id the backup
  recorded; when that adapter is gone, one that already has its name, switch,
  VLAN and static MAC address is kept as it is (an adapter an earlier in-place
  restore recreated, for one). Restore points taken before the id was recorded
  match adapters by MAC address, then by name. A switch the backup recorded that the host no longer
  has refuses the restore before anything changes.

What it deliberately leaves as it is, and names in a session warning when it
differs from the restore point:

- Secure Boot and its template, and the virtual TPM: changing them under an
  installed guest can stop it from booting or lose the secrets sealed to the TPM
  (BitLocker keys, for one);
- DVD drives and the media in them;
- hard disks attached after the backup: their data is not in the backup, so they
  stay attached as they are;
- the configuration version, which cannot go back;
- the boot order of a generation 2 VM that did not boot from a restored disk.

A failure removes what the restore created and, in place, points the VM back at
its original disks, whichever of them had been replaced by then. If the host
refuses that too, the restored files the VM still uses stay, and the session
names them and the original disks to attach by hand.

A clustered VM is restored in place on whichever node it is. After a change of
its disks the cluster's record of the VM is updated as well; when the cluster
refuses that, the VM uses the restored disks all the same and the session warns
with the command to run (`Update-ClusterVirtualMachineConfiguration`).

## Monitoring and logging

Every backup and restore is a session in *Activity* (and `abr session list` /
`abr session log`), with its progress, statistics and log: what was backed up
or restored, from and to where (host, VM, repository, storage, mappings), full
or incremental and why, the checkpoint and reference point, every disk with
its size and RCT id, the checks a restore made and their outcome, warnings and
the cause of a failure. The server log (`python.srv.*` loggers) carries the same
events plus connection and authentication outcomes, discovery results, every
abr-vhdx-tool run on a host (its command line with keys masked, its exit code
and duration), storage operations (bucket and path, never keys) and Object
Lock validation. Credentials and encryption keys are never written to either.

## Troubleshooting

| Session says | Look at |
| --- | --- |
| `reaches S3 and SMB repositories only` | Point the job at an S3 or SMB repository (`abr repo add --type smb`) |
| `cannot reach repository` | The reason that follows it: the S3 endpoint, keys and bucket the repository names, or its share, as seen from that node |
| `can read repository ... but cannot write to it` | Give the account it names write access to the share, or set an account that has it (`abr repo edit --username ... --password`) |
| `abr-vhdx-tool on ... ended unexpectedly (exit code ...)` | The tool stopped without reporting an error of its own: it was killed, ran out of memory or was stopped by antivirus software on that host (the host's Application event log, and the antivirus log). Its last output is quoted for context only |
| `cannot open the repository share` | The Windows error that ends the line, the share's account (the repository's host account, else its `--username`), and that every node reaches the share on TCP 445 |
| `could not be opened for the host account` | The repository account could not give the host account Modify on the new session; the reason follows (`LockedSessions.md`) |
| `could not be locked against the hosts` | A warning: the backup is kept and the server locks the session later; the reason follows (`LockedSessions.md`) |
| `The cause: the session folder ... is not open for the host account` | The session lost its ACL entry before the host wrote: look for another process that resets the folder's permissions |
| `lost the repository share` | The network between that node and the file server, and the file server itself. The run waited for the share and wrote the disk again; it fails only when the share stays away longer than `ALTASTOR_HYPERV_RECONNECT_SECONDS` or the disk fails on every attempt |
| `the backup data is damaged` | The backup's data on the repository fails its check or its file is cut short, so the restore ends at once and removes the unfinished disk. Run `abr backup verify --id <chain>`, which the message names, to mark the damaged restore points, and restore from an earlier one that is intact |
| `the backup data could not be decrypted` | The encryption key is not the one the restore point was made with: give that one with `--encryption-key` |
| `lost the S3 storage`, `the S3 storage ... did not answer` | The network between that node and the S3 endpoint (firewall, load balancer, proxy) and the S3 service itself. During a run the backup waited for it and wrote the disk again, the same as for a share |
| `ran out of space` | Free space in the repository's filesystem (the share), or point the job at another repository |
| `has only ... free: too little for what the guest writes there` | The volume that holds the VM's disks on the host is nearly full: free room there or move the disks. The backup took no checkpoint. `ALTASTOR_HYPERV_CHECKPOINT_MIN_FREE_MIB` sets the floor |
| `less than N% of the size of those disks` | A warning: the same volume is getting full; the backup ran. `ALTASTOR_HYPERV_CHECKPOINT_WARN_PERCENT` sets the share |
| `did not answer WinRM over HTTPS on port ...` | No HTTPS listener on that port of the host: set one up, or set the inventory to HTTP (`abr inventory edit --protocol http`) |
| `the port answers without TLS` | The port is an HTTP listener: give the HTTPS listener's port, or set the inventory to HTTP |
| `The TLS certificate of Hyper-V host ... was not trusted` | Give the host a certificate the server trusts, or accept it with `--insecure` (*Skip TLS verification*) |
| `Could not sign in to Hyper-V host ... with Kerberos` (server log) | The reason that follows: the server reaches no domain controller on port 88, its clock is off, or the domain does not know the host's name. NTLM is used meanwhile |
| `rejected the credentials for ...: Failed to authenticate the user ... with ntlm` | The host refused a sign-in with NTLM: the username or the password is wrong, or it is a local account whose rights Windows filters (see *The account* above), or the account may not use NTLM (it is in *Protected Users*, or the domain has NTLM switched off) while Kerberos could not be used for this connection. See *Signing in* above for what Kerberos needs |
| `rejected the credentials for ...: the password is wrong` | The domain refused the account (also `has expired`, `is disabled or locked out`): set the password with `abr inventory edit --password` |
| `may sign in to ... but lacks the rights this needs` | The account is not a local administrator of that host, or it is a local account whose rights Windows filters. See *The account* above |
| `abr-vhdx-tool is not installed on ...` | Install the `altastor-backup-vhdx-tools` package on the backup server, set `ALTASTOR_VHDX_TOOL_PATH`, or install the tool on the host at `ALTASTOR_HYPERV_TOOL_PATH` |
| `needs an elevated (administrator) process` | The registered account is not a local administrator of that node |
| `may not boot: its source booted from the loader file` | A warning of a restore as a new VM: the guest boots only with the fallback loader `\EFI\BOOT\BOOTX64.EFI` on its EFI partition (see *Recovery*) |
| `is in the OffCritical state` | The host lost the VM's storage or configuration |
| `is busy (MergingDisks)` | A checkpoint merge from an earlier operation is still running; retry later |
| `Checkpoint ... was not reverted within ... s: ... is still in use on ...` | After an update of a replica was stopped, another program on the host kept its disk open. The checkpoint is left, and the next run of the replication job reverts it |
| `Hyper-V did not merge ... The next run tries it again` | A replica is on a differencing disk without a checkpoint. The next run merges it, and removes the unused `.avhdx` file beside it that no VM or checkpoint uses. By hand, take a checkpoint of the VM in Hyper-V Manager and delete it: Hyper-V then merges both |
| `Application-consistent checkpoint ... failed` | The guest's *Backup (volume shadow copy)* integration service or VSS writers |
| `no longer knows the previous backup's position` | Expected after a disk was moved or replaced; that disk was backed up in full and the others incrementally |
| `was moved while this backup read its disks, so Hyper-V could not delete the old files` | A warning: the backup is complete. Delete the files it names from the old folder once you are sure that no other VM uses them |
| `waiting up to ... s for the move to end` | The VM or its storage is being moved. The backup goes on when Hyper-V has finished (`ALTASTOR_HYPERV_MOVE_WAIT_SECONDS`) |
| `Virtual switch(es) ... do not exist on` | Map the adapters to switches the target host has; in place, recreate the switch the VM was connected to, or restore out of place |
| `did not list its VMs within` (server log) | That node's Hyper-V management service or cluster storage; the node is shown as unavailable and the rest of the cluster goes on. A node may take 90 s, and 2 s more for each VM it had at the inventory's last scan |
| `has N checkpoint(s); replacing its disks would break` | Delete the VM's checkpoints, or restore out of place |
