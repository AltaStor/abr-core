# Changelog

All notable changes to this project are documented in this file.

## Unreleased

### Added

- `abr backup verify --quick` checks a chain without reading its data: the index of each disk backup, the size of its
  data file and, on S3 storage that keeps CRC32C checksums, that the storage was given the data the index describes. It
  finds a data object replaced by another backup's with one request for each disk. It does not tell whether the storage
  still holds the data intact, and clears no corrupt mark. Needs the disk tools of this version; the data of backups
  written by earlier versions, and of folders, is listed as not compared. API `POST /api/v1/backups/{id}/verify` with
  `{"quick": true}`.
- The system information (`GET /api/v1/system/info`) says how the server was installed: `installation` is `appliance`
  when it runs from the appliance image, which marks itself with the file `/etc/altastor-backup/appliance`, and
  `package` otherwise.
- A restore point records what the guest's network looks like from inside, as VMware Tools, the Hyper-V integration
  services or the QEMU guest agent report it: the addresses of each network adapter and, where the platform tells them,
  DHCP, gateways and DNS servers. When the guest reports nothing, it records why. On vSphere it also records the VM's
  notes and whether vSphere HA protects it, on Proxmox VE whether the HA manager looks after it. This prepares restores
  to another hypervisor; the restores of this version do not use it, and a guest that does not answer fails no backup.

### Changed

- Proxmox VE: an in-place restore of a VM that Proxmox VE replicates to another node warns that its replication ends, and
  names the job to delete and create again and its target node.
- Adding an SMB share that the server mounts itself searches it for existing backups once instead of twice, each time for
  up to 10 minutes, so a share with many other files is added sooner. When the search is cut short or fails, the warning
  says to register the backups with `abr repo rebuild`.
- S3 repositories sign in with their access key and secret key only. `abr repo add` requires both, the option
  `--profile` is gone from `repo add` and `repo edit`, and the API refuses `profile`. The sign-in without any key, which
  took what the server's host had (environment variables, the default AWS profile or an EC2 role), is gone too. Neither
  worked in every place: a file-level restore did not open with a profile, and Proxmox VE jobs were refused. **Before
  the upgrade, or after it, give each S3 repository without keys both of them**: `abr repo edit --name <repository>
  --access-key <key> --secret-key`. Until then it is shown as unavailable with this command, its jobs fail before they
  touch a VM, and its restore points stay in the catalog. The keys leave its backups as they are.
- vSphere: backups, restores and the first run of a replication move two disks of a VM at a time, and two backups run at
  a time on each ESXi host, where one disk moved after another and one backup ran at a time on the whole server. A full backup of a VM
  with two disks of 1.5 GB data took 20 seconds in place of 23 in a test lab. New settings hold the limits:
  `ALTASTOR_VSPHERE_PARALLEL_DISKS`, `ALTASTOR_VSPHERE_BACKUPS_PER_HOST`, `ALTASTOR_VSPHERE_DISKS_PER_DATASTORE` and
  `ALTASTOR_VSPHERE_DISKS_PER_SERVER`. `MAX_CONCURRENT_BACKUPS` is now for backup copies only, and backups and copies
  together leave one worker free for restores. A restore over the vSphere SOAP API still writes one disk after another.
  When ESXi drops the connection while a disk is opened, as happens now and then when two disks are opened there in the
  same instant, the disk is opened again, up to two times.
  [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes them.
- vSphere: an incremental asks vCenter for the changed areas of each disk once, where the server and `abr-vmdk-tool`
  each asked for all of them. The server only checks, with a question about one sector of each disk, that vCenter still
  accepts its change ID, before anything is stored. When vCenter does not, or refuses it only once the tool asks, or
  calls it malformed, every disk of the VM is backed up in full; the last two failed the backup. An incremental over
  VDDK now has the time limit of the whole disk, as over the SOAP API. Needs the disk tools of this version.
- vSphere: a restore in place, a restore as a new VM and an update of a replica settle on their VM once, by its MoRef,
  and no longer list every VM of vCenter to find it again at each step. On a vCenter with about 210 VMs a restore in
  place listed them 16 times and now once, an update of a replica 14 times and now twice. A restore as a new VM goes on
  with the VM it created when that is renamed meanwhile, and never takes another VM of the same name for it.
- vSphere: a replication job finds the replicas that an interrupted run left with one request for the notes of all VMs,
  where the configuration of each VM was read by itself. On a vCenter with 259 VMs that takes 6 requests in place of 265.
- vSphere: a restore reads the manifest of each restore point of its chain once and uses it for every disk. A VM with 3
  disks restored from a chain of 5 restore points read them 31 times, each a run of the disk tool and, in an S3
  repository, a request to the bucket.
- vSphere: an inventory scan asks vCenter only for the fields of each VM that it records, not for the whole summary and
  configuration. On a vCenter with 264 VMs that read takes about 0.55 seconds in place of 1.0 and finds the same.
- The server keeps only the sessions that are open or left something to clean up, and the newest 1,000 ended ones without
  their logs, in memory, and reads the others from the catalog database when they are asked for. With 10,000 sessions it
  starts with 28 MB for them in place of 278 MB and loads them in 0.3 seconds in place of 1.7; 100,000 sessions take
  77 MB. The session list, its filters, the logs, retries and the history clean-up answer as before. The first start
  adds the indexes this needs, which takes about 3 seconds with 100,000 sessions. While the database does not answer,
  the session list shows the sessions in memory. [doc/TaskProcessing.md](doc/TaskProcessing.md#what-stays-in-memory)
  describes it.
- File-level restore keeps up to 256 decoded blocks of a disk in place of 64 (`ALTASTOR_FLR_CACHE_CHUNKS`), still at
  most 256 MiB. A disk with NTFS can have many small blocks, and a session read the same ones from the repository again
  and again: 101 MiB in place of 407 in a test with small files and one of 250 MiB. Such a session takes more memory
  than before, up to what one with large files took already.
- The session log says in words what a backup takes and why, for example "full backup (the first of this VM by the job)",
  and no longer "ActiveFull (FirstRun)". The API, the manifests and `abr job start` keep the names.
- Messages, e-mails, the help and the documentation call the host of the server "backup server" instead of "appliance",
  which only an installation from the appliance image is. The codes of the API keep their names.
- The server compresses the scripts and styles of the web console and the JSON answers of the API with gzip for clients
  that accept it, and lets browsers keep the console's files under `/assets`, whose names change with their content. The
  first visit loads 0.4 MB instead of 1.8 MB, and later ones only `index.html` and answers of the API. Downloads are
  sent as they are stored. `index.html` and the API are still not to be kept (`no-store`). The new setting
  `ABR_WEB_ASSETS_CACHE_CONTROL` holds the header for `/assets`; empty, it is `no-store` there too.
- The Content-Security-Policy allows only scripts, styles, fonts and requests of the server itself. An installation that
  sets `ABR_SECURITY_HEADER_CSP` keeps its own policy. The web console has to be of this version too: an older one
  shows the dark theme for a moment before a light one.

### Fixed

- Hyper-V: after a configuration export was imported into a reinstalled server, the reference point of the last backup
  before the export stayed on the VM for good, and so did that of a session `abr repo rebuild` had added. They are
  removed now, like the others, after the next backup of the job. Exports of earlier versions work as well.
- Hyper-V: the name of a VM's disk file grew by 24 characters with every in-place restore of a backup taken after the one
  before, until Windows refused the path. The mark of the restore before is replaced now.
- Hyper-V: an in-place restore left the VM's old disk on the host, in full size and without a warning, when a backup of the
  VM started while the restore wrote the disks. The old files are deleted once the backup has removed its checkpoint, and
  the VM can be used meanwhile. Files a checkpoint taken during the restore still needs are named in a warning. A restore
  started while a backup of the VM runs names that backup, and no longer asks to delete its checkpoint.
- Hyper-V: an in-place restore of a clustered VM failed on a node that did not own the core cluster group, and its undo
  deleted the restored disk file the VM already pointed at, so the VM no longer started. The restore completes on every
  node now and updates the cluster's record of the VM. An in-place restore that fails while it replaces the disks, on a
  cluster or on one host, puts the VM back on all the disks it had. When the host refuses even that, the restored files
  the VM uses are kept and the session names the original disks.
- An action whose request also held something the catalog database cannot store, such as a number of 23 digits in an
  unknown field, was carried out but missing from the audit log. It is recorded now, without its parameters.
- A user's full name was saved with control characters and in any length, so `abr user list` printed escape sequences that
  could hide a row. It must be one line without control characters now, at most 255 characters.
- `abr session list --since` with a value that is no date ended with "The server hit an unexpected error" (exit 1). It is
  refused as `abr audit list --since` does, naming the option (exit 2).
- A request the server could not read was answered with 500 and wrote a traceback of 8 to 18 KB to the server's log, also
  without a sign-in: a file name with a zero byte or of 300 characters, JSON nested too deep, text or a password that is
  not valid Unicode. Whoever reached the server could push the log's history out. Such requests get 4xx and at most a line
  in the log now, and a sign-in with such a password counts against the limits. The name of a refused sign-in is recorded
  as one short line. An offset or a time no database can take is refused as well.
- A repository could be removed, or given another folder or S3 bucket, while a backup session still wrote into it or waited to, once
  the job was moved to another repository. The session completed, its restore point was recorded in the job's new
  repository without data, and sessions that still waited wrote their backups to the server's own disk. These changes are
  now refused with `409 repository_in_use` until the sessions have ended. A session whose repository is gone all the same
  fails, says so and writes nothing to the server's disk.
- A session that waited while its job was moved to another repository took the newest restore point of the new repository
  as its base, although it wrote into the old one. It now builds on the chain of the repository it writes into.
- Deleting a backup chain, or the newest full backup of it, while the job wrote an incremental onto it was accepted. The
  incremental was then linked to an older full backup, verified as valid and restored a disk of mixed old and new
  blocks, or was left without any full backup. Backup copy jobs had the same defect in their target repository.
  The delete is now refused with `409 backup_chain_in_use` until that session has finished. If the restore point an
  incremental was taken against is gone all the same, the session fails, says so and removes its data.
- The archive of a file-level restore could hold paths that lead out of the folder it is unpacked in, such as
  `../../etc/cron.d/job`, when the backed-up machine had a mount point, a volume label or a file name made for that. The
  parts `.` and `..`, also between backslashes, and a leading slash, backslash or drive letter's colon become `_` now.
  Other paths stay as they were.
- A tar.gz of a file-level restore held the files of a volume mounted below a symbolic link, such as `/var/run/disk`
  with `/var/run` a link to `/run`, under the link itself: GNU tar did not unpack them, and other programs could write
  them where the link points. Such a link is left out now and listed in the session log, and so is a link of the root
  volume that a volume mounted over its folder hides. Files hidden that way no longer replace the visible ones in the
  archive of a machine with ten volumes or more.
- A folder with two spaces in a row was shared over SMB as the folder with one, since Samba joins them. The shares broker
  refuses it, and `abr repo share check` and `abr repo verify` name it on a share made earlier.
- A signed-in user who may not import a configuration could still send a request of 128 MiB to the import. It is refused
  with 403 now once it is larger than other requests may be (`ABR_MAX_REQUEST_BYTES`).
- The shares broker, which runs as root, accepted a folder whose name held a line break, and what followed it became a
  setting of the share in the Samba configuration, so a process of the server's account could change what Samba does
  as root. The broker now refuses a folder with a control character or line separator in its path, or with a space or
  backslash at its end, and writes no value that is not one line.
- The server read a request of any size into memory before it checked the sign-in, so anyone who reached its HTTPS port
  could use up its memory and stop running backups. A request over the limit is now refused with 413
  `request_too_large` and not kept: 64 KiB without a sign-in, 16 MiB with one (`ABR_MAX_REQUEST_BYTES`), and 128 MiB
  for the import of a configuration export from a file (`ABR_MAX_IMPORT_BYTES`).
- A command that took longer than the login lasts (`ABR_SESSION_TTL_SECONDS`, 5 minutes), such as `abr repo rebuild` or
  `abr repo rescan` of a large repository, ended the login of the user who ran it, so a script stopped at its next
  command with exit code 5. The time now counts from the end of a request as well, and a login does not end while a
  request of its user runs. The same holds for the Web UI; its limit since sign-in is unchanged.
- A backup whose index was changed passed a verify, and a restore wrote wrong data without an error: the checksums that
  the disk tools check are part of the index itself, and the server compared only its first 4096 bytes, and nothing at
  all in S3 repositories. The manifest now records the SHA-256 of the whole index for every kind of repository
  (`index_digest`), as the disk tool reported it with the backup. A verify, a restore, a file-level restore, a synthetic
  full and a backup copy compare it before they start, and refuse a point whose index was changed or replaced, naming the
  disk. The disk tools and the Proxmox VE provider get the digests too, and compare them before they open a target.
  Points of earlier versions are compared as before.
- An S3 storage that was busy or out of reach for a few seconds failed the backup, restore, copy or verify that ran, and
  a verify marked the restore points corrupt whose data it could not read meanwhile. The disk tools now try reads and
  uploads again for about 45 seconds. When the storage gives out no data after that, a verify fails without marking
  anything. Needs the disk tools of this version.
- vSphere: a backup whose vCenter took a request and never answered it, as after a crash of vCenter or with a hung
  service, stayed running without an end. A stop did not end it, and the other vSphere backups waited in the queue
  until the server was restarted. A request now fails after `BACKUPSERVER_VSPHERE_ANSWER_SECONDS` (5 minutes) without an
  answer, also while the server signs in, and the session names vCenter as the cause. After such a failure, and on a
  stop request, a request waits for at most 30 s, so the session ends soon. The same limits hold for restores, replica
  updates and inventory scans, and for an ESXi host.
- vSphere: a backup that lost its connection to vCenter while the snapshot was created forgot that snapshot, so it could
  stay on the VM. The backup now removes it, or the next backup of the VM does.
- Proxmox VE: a restore that failed because the node lost the repository for some minutes gave only the `qemu-img`
  command and its exit code when the repository was back by the time the server checked it. The session now says that the
  node could not read the disk from the repository during the copy, whether the backup data is whole, and which log on
  the node gives the reason. When the disk could not be written, it names the target storage and its error.
- vSphere: a restore that was stopped or failed while vCenter did not answer left the VM it had created on the host,
  and only the server log said so. The session now has a warning that names the VM and the reason. An in-place restore
  names its temporary VM and new disk files in the same way, and it stays stopped, or keeps the cause of its failure,
  where the failed clean-up had made it fail with an error such as `[Errno 22] Invalid argument`.
- vSphere: a backup from an ESXi host whose license does not allow backups, such as the free one, fails at once and is
  not retried: every attempt failed in the same way. The session and the notification say that the license of the host
  is the cause. They showed the raw fault `vim.fault.RestrictedVersion`.
- Hyper-V: a backup whose VM is removed from the host right after its checkpoint was taken fails with "Virtual machine
  ... is not on any node of ..." and no longer with "has no disk this backup can read (pass-through physical disk)". A
  drive without a disk file is skipped as "the drive has no disk file", not as a pass-through disk.
- Hyper-V: a stopped backup, restore or replica update also ended every other run of the disk tool on that host that read
  the same backup. A check of a share account that ran out of time ended every backup and restore that used the share on
  that host. They failed with "abr-vhdx-tool on ... ended unexpectedly". Only the run that is stopped is ended now.
- Hyper-V: a backup or restore of a disk to or from a slow repository, such as an old NAS, was stopped after 15 minutes,
  or after the time the whole disk takes at 10 MB/s, although its data was still moving. A disk may now take as long as
  it needs. It is stopped only when the disk tool reports no progress for `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS`
  (15 minutes), or for the time in which 1% of the disk moves at 1 MB/s if that is longer. The error says how far the
  disk got and names the repository. It read as if the host hung: "abr-vhdx-tool on ... did not finish within 900s".
- Hyper-V: the update of a replica held its session until someone stopped it when the disk tool on the host hung. It now
  ends like a backup, when the tool reports no progress for the same time, names the disk and the repository, and the
  replica stays at the restore point it was at.
- Hyper-V: a replica whose update was stopped, by a user or because the disk tool hung, could stay on a differencing disk
  that Hyper-V did not merge, and every later run of its job failed. Windows may detach the disk of a stopped tool only
  minutes after the tool has ended, and Hyper-V gives up a merge while a disk is in use. The server now waits until the
  disks are free before it reverts the checkpoint, and starts a merge that did not come about again. The next run also
  repairs a replica that an earlier version left like this, and removes the unused `.avhdx` file beside its disks when
  no VM or checkpoint on any node uses it. The error of a hung tool names the disk and the repository also when the host
  is slow to end the tool, where the session showed only a WinRM timeout.
- A synthetic full or a backup copy of a disk to or from a slow repository was stopped after the time the whole disk
  takes at 10 MB/s, although its data was still moving. It is now stopped only when no data moves for
  `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` (15 minutes).
- `abr backup verify`, the verify schedule of a job and `abr repo verify` failed a disk whose check took longer than one
  hour, although its data was still being read. A check is now stopped only when it reads no data for
  `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` (15 minutes). The verify then says that the disk was not checked in full,
  and marks nothing as corrupt. The setting `ALTASTOR_VERIFY_TIMEOUT_SECONDS` is gone. The check of the backup data after
  a failed Proxmox VE restore had no limit, and has the same one now.
- Proxmox VE: a backup or a restore whose disk tool hung on the node, as on a share that no longer answers, never ended
  by itself and kept the VM locked. A disk may still take as long as it needs, but one without progress for
  `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` (15 minutes), or for the time in which 1% of it moves at 1 MB/s if that
  is longer, is now stopped. Proxmox VE then cleans up as after any failure, and the session says how far the disk got
  and what to check. For backups this needs abr-pve-backup 1.0.31 on the node.
- vSphere: a backup to a NAS that is slow or away for a few minutes failed after 180 seconds with "Lost the connection to
  ESXi host", although the host was fine. The time in which the disk tool waits for the repository is now counted apart
  and limited by `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` (15 minutes), and the session and the error name the
  repository. This also holds for restores and replica updates.
- vSphere: a backup of a disk to or from a slow storage was stopped after the time the whole disk takes at 10 MB/s,
  although its data was still moving. It is now stopped only when no data moves, like a restore. The setting
  `BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS` is gone.
- A session whose disk tool was stopped while a share did not answer waited for the tool until the share came back. It
  now goes on after 60 seconds.
- `abr repo add` and `repo edit` with `--create-bucket` say when the access key may not create the bucket and give the
  storage's reason, such as "not entitled" of Backblaze B2. They said that the bucket does not exist and advised to pass
  `--create-bucket`, which was passed.
- A repository whose storage does not answer, as on an NFS server that is down, no longer stops `abr repo list` and
  `repo info` for every repository, nor the whole API after about 40 such requests. It is shown as unavailable after at
  most 10 seconds, with the reason in `repo info`, and the other repositories are listed and used as usual, also when a
  repository is added, a backup chain is deleted or the inventory backups are listed.
- A network adapter of a Hyper-V VM that never ran is listed for a restore without a MAC address, in place of
  `000000000000`, and the reason why a restore point cannot keep its MAC addresses no longer names it by its ID.
- A second in-place restore of a VM is refused while the first one is queued or running (409 `restore_target_busy`). Two
  of them, as after a double click on Start, both ran: on vSphere the disks of one stayed on the datastore unused, and
  on Proxmox VE the VM lost what it had written in between.
- A backup job is not started again while it has a session queued or running (409 `job_already_running`), as was already
  so for the other kinds of jobs. The second run backed up every VM of the job once more. Two starts of any job at the
  same moment make one run.
- vSphere: an inventory rescan while a VM was inaccessible in vCenter, as when its datastore is away, gave the VM another ID
  and moved its backup jobs to it: the next backup was an extra full in a new chain, and the replication of the VM failed
  until the inventory was rescanned again. The VM keeps its ID and its jobs now, and the next backup goes on with the chain.
- Hyper-V: a restore of a damaged backup from a repository shared over SMB said that the host "lost the repository share"
  and wrote the disk from the start twice more before it failed. It fails at the first attempt now and says that the backup
  data is damaged, with the `abr backup verify` command that marks the damaged restore points. A backup that cannot be
  decrypted with the given key is named so too.
- A command that the server refused for a value out of range said only "Request validation failed". The error line names
  the field and its limit now, as in "limit: Input should be less than or equal to 500". The help of `abr session list`
  says that `--limit` takes 1 to 500; it read as if a larger number were cut. The output of `--output json` is as before.
- `abr job list` and `abr job info` showed a backup job whose only schedule is that of its full backups as "Manual only",
  though it runs by itself. It is shown as "By hand, and scheduled full backups" now, as in the web console.
- vSphere: a VM restored, or a replica created, while vCenter did not answer at the end stayed blocked for Storage vMotion
  and DRS, and the session had no warning. The server keeps trying until the block is lifted now, also after a restart,
  and the session has a warning, as after a backup.
- vSphere: a restore or a replication to an ESXi host whose license does not allow it failed with the raw fault object of
  the VMware library. The message names the host and its license now, as for a backup.
- Hyper-V: a backup or a restore failed at once when the host lost the repository share just before the disk tool opened
  it, or could not connect to it for a network failure. It waits for the share now and starts the disk again, as when
  the share is lost in the middle of a disk.
- Proxmox VE: the log of a restore from a backup copy, and the session's result, gave the time of the copy as the time the
  restore point was taken. They give the time of the backup now, and the log the time of the copy after it, as on Hyper-V.
- Proxmox VE: a backup that started while the VM was being restored in place failed with "has no disk vzdump backs up:
  each is marked backup=0", though no disk was marked so. It says that PVE holds the VM locked now.
- Proxmox VE: an in-place restore of a VM that a restore cut short had left locked was refused with "is now named VM
  <VMID>". It names the lock now, and the command that lifts it.
- File-level restore: a session on a copied restore point, and the name of its archive, gave the time of the copy as the
  time the point was taken. They give the time of the backup now.

## v26.12 (2026-12-25)

This release backs up and recovers the VMs of Proxmox VE 9 clusters, and keeps the configuration of the cluster
itself in inventory backups with restore guides.
File-level restore opens a restore point of a vSphere, Hyper-V or Proxmox VE VM and downloads single files and
folders.
The backup sessions of SMB repositories can be locked against the hypervisors that wrote them.
A server that lost its catalog gets it back from the repositories, by a rebuild or from a configuration backup.

### Added

- The console of the AltaStor Appliance can reset time shift protection: after a jump of the clock its administrator
  confirms the time there, without a user of the server, and retention deletes expired restore points again. Running
  sessions are not touched. The server listens for it on `/run/altastor-backup/console.sock`, which only root and its
  own user may open and which reads and confirms the clock, nothing else. The audit log names the console.
  [doc/RBAC.md](doc/RBAC.md#the-appliance-console) describes it.
- An agent skill for AI agents with a shell, such as Claude Code: `abr-cli` in the Agent Skills format, shipped with
  the CLI in `/opt/altastor-backup/python/cli/agent_skills`. It teaches the agent to answer questions about the server
  with `abr --output json` read commands, to start a job, a verification or a rescan only when the user asks, and never
  to restore, stop, delete or change anything; the user signs in. A test keeps its commands in step with the CLI and
  their functions in the read and operate categories. [doc/CLI.md](doc/CLI.md) says how to install it.
- The server tells systemd the state of its catalog database as the service's status text (`systemctl show -p
  StatusText altastor-backup-server`), readable without a sign-in: waiting for it at the start, unavailable, or missing
  and to be restored, and empty while it answers. A running server checks the database every 10 seconds. The service
  needs `NotifyAccess=main`.
- Inventory backups: the configuration of a Proxmox VE cluster, kept by an inventory-backup job in the repositories that
  hold its VM backups, in their folder `.abr-inventory`. A backup holds a consistent copy of the cluster database, the
  files of `/etc/pve` and the corosync key and configuration from a quorate node, and from every node a list of its
  files, each marked restore or reference, with a report of its versions, disks, pools, network and accounts. The node
  helper collects them read-only over SSH (abr-pve-backup's `collect-config`). The archive is encrypted with the job's
  password and an optional recovery key, held under Object Lock where the repository holds backups so, and the newest 14
  are kept; an envelope in front names the inventory, cluster and nodes without a password. `abr job
  create-inventory-backup`, and `abr inventory-backup list`, `show`, `verify`, `files`, `extract`, `diff` and `guide`;
  API under `/api/v1/inventory-backups`. Two rights, `inventory_backup.view` and `inventory_backup.open`, the
  Administrator's. `abr inventory-backup guide` writes the restore guide for a lost node, a lost cluster, a file changed
  by mistake or a damaged database from the backup, with the cluster's own names, addresses, disks and files. A rebuild
  gives the inventories it recreates their name, cluster and nodes from the envelope of their newest inventory backup.
  [doc/InventoryBackup.md](doc/InventoryBackup.md) describes them.
- `abr backup key add --id <chain>` and `abr job key add` try the given encryption keys on every encrypted restore point
  that has none, as after a rebuild without a configuration backup, and keep each with the points it opens. Needs
  abr-disk-tools with `info --key`. API `POST /api/v1/backups/{id}/keys` and `POST /api/v1/jobs/{id}/keys`.
- `abr repo cleanup --name <name> --orphans` removes the session folders that hold disk data and no manifest, after
  listing them. API `POST /api/v1/repositories/{id}/cleanup`.
- The rebuild report names the repositories that had a host account or a protected share, which only an admin can give
  again, and an inventory from the job definitions comes back with its address filled in.
- Sessions of 26.11 and earlier get their `manifest.abrm` after the upgrade: a pass a minute after the start, daily,
  after a rebuild or an import, and in `abr repo rescan` and `abr repo verify` has the disk tool store it from their
  `manifest.json`, which stays in place, or from the copy the server kept of an S3 session the bucket never took.
- Restore points record their session folder relative to the repository, older ones from the start of this server, and
  retention, deletion, file-level restore and the writers find sessions by it, also in a repository that moved.
- The restore point API names a manifest the repository has not taken (`manifest_pending`, `manifest_error`), the
  repository counts them (`pending_manifests`) and the dashboard warns of them.
- Every repository holds the job definitions of the server under `.abr-catalog/<server ID>/`: its jobs with their VMs,
  schedules, retention and GFS policy, its inventories and repositories, and the GFS marks and recycle bin states of
  restore points, as plain JSON without keys, credentials or user names. They are written after backups, at most every
  15 minutes, and once a day, held under Object Lock where the repository holds backups so, and the newest 14 are kept.
  `abr repo show-jobs --name <name>` shows them, API `GET /api/v1/repositories/{id}/job-definitions`. The rebuild gives
  the jobs and inventories it recreates their settings from them, and the points their GFS marks and bin states.
- `abr repo add` and `abr repo verify` write a marker, `.abr-catalog/repository`, that names the repository and the
  server that added it. Adding a location that holds one, or sessions, says what it holds, and the repository takes
  the repository ID they were written under. A location another server wrote into within the last two days is refused
  (409 `repository_used_by_another_server`) unless `--force` is given. Every server that writes there is seen, by the
  marker and by the names of its job definitions and configuration backups, also after another one was added with
  `--force`, and `abr repo verify` warns of each.
- The rebuild and `abr backup import` read all manifests of a repository with one run of the disk tool
  (`meta_load --recursive`), and the rebuild takes from one `info --recursive` the exact size of the disks of older
  sessions and, in an S3 repository with Object Lock, until when each point is held. With a disk tool without
  `--recursive` they read one manifest a run, as before.
- `abr repo rebuild --name <name> [--dry-run] [--use-config-backup [--previous | --backup <name>] [--from-server
  <server>]] [--adopt-server <id>]` and `abr repo rebuild --all` register the sessions of a repository the catalog does
  not hold, under the restore point, job and session IDs their manifests name (IDs derived from the repository and the
  session for manifests of 26.11), with chains built by job and VM and each link checked disk by disk and, for Proxmox
  VE, by SMBIOS UUID. Missing jobs and inventories come back as disabled placeholders whose retention waits until an
  admin enables the job. With the password of a configuration backup of the repository, the points, sessions, jobs,
  inventories and keys it recorded come back from it without reading their manifests, and only newer sessions are read.
  API `POST /api/v1/repositories/{id}/rebuild`, permission `repository.rebuild`, and `system.import` as well when the
  password is given; the session type is `repository-rebuild`.
- Restore points keep the useful part of their manifest in the catalog as `details`, with the same keys for vSphere,
  Hyper-V and Proxmox VE (VM, backup, encryption, sizes, disks, platform), and record `server_id`, `job_type` and the
  parent's session folder; the restore point API shows them with `session_id` and `recovered`. Points recorded before
  get them from the catalog's copy of their manifest at startup or when the manifest is next read.
- Configuration backups in the repositories: `abr system export --repo <name>` stores the encrypted catalog export in
  the server's own folder of a repository as `.abr-catalog/<server ID>/config-<UTC time>`, through the disk tool, and
  keeps the newest 14 made so. Several servers can use one repository, and none touches the configuration backups of
  another. `abr system import --repo <name> [--previous | --backup <name>]` restores one of this server; that of another
  server has to be named with `--from-server <server ID or host name>` (409 `config_backup_server_needed`), unless this
  server holds no restore point and the repository only those of one server. `abr system config-backups --repo <name>`
  lists them, each with its server, without the password. The object is JSON with the time, the server's ID and host
  name, the job, the product version and the counts in plain text, and the archive encrypted as before. In an S3
  repository with Object Lock each is held for the repository's retention, as its backups are, and one the bucket does
  not lock fails the backup (502 `config_backup_not_locked`).
- Config-backup jobs: `abr job create-config-backup --name <name> --repo <name> [--repo ...] [--keep N] --schedule ...`
  exports the catalog into each of its repositories on its schedule and keeps the newest N it made there, 14 by default.
  Its password is kept encrypted with the credential key and never shown; `abr job edit --set-password` gives it again.
  API `POST /api/v1/jobs/config-backup`. Creating one needs `system.export`, and changing one needs it besides
  `job.edit`, since the job writes the whole catalog under its password.
- `abr backup import` finds sessions with the disk tool's `list --recursive --metadata` and reads their manifests with
  `meta_load`, so it works for S3 repositories as well; `abr repo rescan` counts the sessions S3 repositories hold that
  the catalog does not know. It needs abr-disk-tools with `list --metadata`.
- Manifests are written in format 2: they name the restore point, the session, the job, the inventory, the repository
  and the server by ID and name, and the parent by restore point and by session folder relative to the repository,
  instead of absolute `manifest.json` paths. The encryption key is never in them, only its number.
- File-level restore: open a restore point of a vSphere, Hyper-V or Proxmox VE VM from any repository, browse and
  search its file systems, and download files and folders as tar.gz or zip, without restoring the VM.
  The API is under `/api/v1/restore/files`, the CLI is `abr restore files open | sessions | volumes | ls | find | size |
  get | close`, and downloads go through one-time links that a browser opens without the session token.
  New functions `restore.files_browse`, `restore.files_download` and `restore.files_restore` (reserved for restores
  into VMs) go to the Administrator, Backup Administrator and Restore Operator roles.
  A session is seen only by its owner and administrators; every download is audited with the restore point and the
  first paths, and the session log keeps every path.
  A session serves one request at a time: `file_browse.busy` names the download, search or count that holds it, with
  the bytes of a download's archive made so far, and `abr restore files sessions` shows it in BUSY.
  Needs nbdkit, `python3-guestfs` and nbdkit-abr-plugin on the backup server; see `doc/FileLevelRestore.md`.
- Proxmox VE backup and recovery: full and incremental backups of the VMs of a Proxmox VE 9 cluster, taken by vzdump
  through AltaStor's backup provider, with incrementals from the dirty bitmaps PVE keeps for the disks of a running VM;
  synthetic fulls, backup copies and retention as for VMware and Hyper-V; recovery to a new VM or in place, with target
  node, storage and bridge mapping.
  Containers are not backed up.
  The provider and its data movers, abr-nbd-tool and nbdkit-abr-plugin (built in the `abr-disk-tools` repository), come
  in the abr-pve-backup package, which the backup server installs on every node that lacks it or has an older one, from
  `tools/abr-pve-backup/` or `ALTASTOR_PVE_PACKAGE_PATH`. Packages of several architectures lie side by side in that
  folder, and each node gets the one for its Debian architecture; a node of an architecture without a package keeps
  the package it has and is refused without one.
  The backup server reaches the nodes through the PVE API on TCP 8006 and over SSH on TCP 22, and the nodes reach the
  repository themselves: S3 with an access key of its own, SMB, or a local repository shared over SMB.
  A node that stops answering over SSH for 15 seconds fails the backup, restore or rescan, naming its address, instead
  of holding it until the node answers again.
  A session keeps the UPID of its PVE task and follows the task again after a server restart, also one the server was
  starting when it stopped.
  See `doc/ProxmoxBackup.md`.
  Needs abr-disk-tools with the `empty` command at `ALTASTOR_DISK_TOOL_PATH`, and the abr-pve-backup package.
- Proxmox VE inventories: `abr inventory add --type proxmox-ve --username root@pam` takes root's password once, from
  `ABR_INVENTORY_PASSWORD` or a prompt, and sets the cluster up over SSH.
  The setup installs AltaStor's own SSH key, limited to the backup server's address, with the node helper
  `abr-node-helper` as its forced command; pins the nodes' host keys and the API's certificates; and creates the PVE
  user `abr@pve` with role `AltaStorBackup` and an API token per inventory.
  It also installs the abr-pve-backup package and adds the backup storage `abr` on every node.
  The password is not kept, a first setup that fails takes its key and token back, and a cluster or a node of one that
  is added already is refused before anything on it changes.
  `abr inventory edit --password` sets the cluster up again with the same key, `abr inventory rescan` reads the nodes
  that joined and renewed certificates without the password, and `abr inventory remove` takes the token and key back
  and reports what it could not take back as `warnings`.
  A rescan also checks the key on every online node and fails, naming the nodes, when one refuses it or cannot be
  reached, as it does for a refused API token.
  The key runs only the helper's commands, and a run's secrets, the repository's keys and the encryption key, reach the
  run's task over an SSH channel the backup server keeps open, never through a file or a command line on the node.
  The SSH key and the token are encrypted at rest and masked in the API.
  New Python dependency `paramiko`.
- Proxmox VE backups run vzdump on the `abr` storage, one at a time per node, with fleecing images on the VM's own
  storage; up to `ALTASTOR_PVE_PARALLEL_DISKS` disks of a VM are read at a time, and a run file expires
  `ALTASTOR_PVE_RUN_FILE_MINUTES` after the backup server wrote it.
  The free space on the fleecing storage is checked before vzdump starts: a backup without room for the VM's disks on
  thick LVM or on ZFS that is not sparse is refused, and on a thin storage it starts with a warning, unless less than
  `ALTASTOR_PVE_FLEECING_MIN_FREE_MIB` is free.
  The TPM state and a disk whose bitmap PVE lost, through a restart, a stop or a migration that moved the disk, are
  backed up in full within the incremental; an EFI disk is backed up incrementally like the others.
  A vzdump run that succeeded in a session that failed afterwards makes the next backup a full, since PVE moved the
  bitmaps on with it.
  A stopped VM that has not run since its previous backup gets a restore point without changes, an empty incremental of
  each disk written by the backup server, instead of a vzdump run that reads its disks in full;
  `--unchanged-stopped-vm full` on `abr job create|edit` (`pve_unchanged_stopped_vm`) runs vzdump every time.
  `--bandwidth-limit` (`pve_bandwidth_limit`) caps how fast a backup reads, in MiB/s, split evenly among the disks read
  at a time.
- Proxmox VE recovery restores each disk from its newest full backup and the incrementals on top of it, which nbdkit
  serves on a kernel NBD device of the node for PVE's `qemu-img` to write; the node's `nbd` module and a free NBD device
  are checked before anything starts.
  `abr restore start` takes a node as `--target-host`, storages as `--datastore`, `--datastore-map` and
  `--disk-datastore`, and bridges as `--network-map` and `--nic-network`.
  A new VM gets the cluster's next free VMID, new MAC addresses and a new SMBIOS uuid, a name PVE cannot take is
  refused when the restore is requested (`invalid_restore`), and a restore to a new VM that fails or is stopped removes
  it.
  An in-place restore turns the VM off and restores over it, each disk on the storage it is on now, and is refused
  while the VM is protected or locked, or when it is no longer named as at the backup; it is refused before the VM is
  turned off when the node lacks a bridge of the VM's adapters, since the restored VM could not start.
  A physical disk, which no storage holds, is left as it is in place and written to a volume of a new VM, with a
  warning.
- SMB repositories take a second account for the hypervisors: `abr repo add` and `abr repo edit` with `--host-user`
  and `--host-password` (or `ABR_REPO_HOST_PASSWORD`), and `abr repo edit --no-host-user` to remove it.
  The host account is the only one Hyper-V hosts and Proxmox VE nodes get, for backups, restores and replicas, while
  `--username` stays on the backup server; the two must differ, and the host account needs the repository's own
  account with it.
  Its password is stored encrypted and never shown.
  The repository's `session_lock` (in `abr repo info` and the API) says whether its backup sessions are locked against
  the hosts and which account the hosts use.
  A repository with one account works as before, its sessions open to the hosts.
- Locked backup sessions in SMB repositories with a host account: the backup server makes each session folder of a
  Hyper-V or Proxmox VE backup, opens it for the host account while the hosts write the backup, and locks it once the
  manifest is written.
  The lock limits the host account to Read & execute on every folder and file of the session, denies it every right to
  change them ahead of any group entry such as Everyone, and makes the repository's account their owner, so a
  compromised hypervisor can no longer change, delete or rename a finished backup, while restores and incrementals read
  as before.
  A lock also fails when the host account can still write into a folder above the session, naming it.
  The work is done with smbcacls and rpcclient of the `smbclient` package, as the repository's account, sending the
  DACL alone.
  A lock that fails keeps the backup with a warning (`session_lock_failed`); the server tries again when it starts and
  every `ALTASTOR_SESSION_LOCK_RETRY_MINUTES` (15), and the same pass locks the sessions a repository held before it
  got its host account, and those this server wrote itself.
  A session `abr backup import` takes in where it lies, outside the repository's folder, is left as it is and recorded
  as not locked, with the reason.
  `abr backup info` shows a SESSION LOCK column, and `abr repo info` how many sessions are locked, pending and failed.
  When the hosts cannot write into an open session, the error names the cause the server finds by writing into it as
  the host account: a password the file server refuses, a share the account may not open, or a session that is not
  open.
  `ALTASTOR_SMB_ACL_CALL_SECONDS` (60) limits each smbcacls call.
  `doc/LockedSessions.md` tells how to prepare a share for it and what the lock covers and what it does not.
- The share of an SMB repository with a host account is checked for locked sessions before the host account is
  taken: `abr repo add`, `abr repo edit` of the share or an account, the SMB connection test and `abr repo verify`
  open, write, lock and probe a session in a folder `abr-lock-check-<hex>` as both accounts, all over SMB, and delete
  it again.
  The host account must write into the open session only, must not change the permissions of its own files (share
  permission Full allows that), must read the locked session and must be refused every change after the lock,
  with backup intent too (Administrators and Backup Operators pass over every lock).
  A share that fails is refused with the first unmet expectation and its fix, and nothing is stored.
  A passed check keeps both accounts' SIDs in the repository (`metadata.lock_sids`), which the backups use instead
  of a lookup while the account names stay the same.
  The CLI waits up to 15 minutes for such an add or edit.
- `abr repo share protect on|off` (`PUT /api/v1/repositories/{id}/share/protection`) locks the backup sessions of a
  share of this server against the hosts.
  In the protected mode Samba serves the share as its own account instead of as the service user, with inherit owner
  and inherit acls, and POSIX ACLs limit the account to Read on every backup and to writing into the session of a
  running backup.
  The server opens each Hyper-V and Proxmox VE session for the account and locks it once the manifest is written,
  leaving folders 2750 and files 0640 and others nothing, as it leaves the sessions it writes itself (VMware backups,
  backup copies, synthetic fulls); failed locks are tried again by the same background pass, and an imported session
  outside the repository's folder is left as it is.
  protect on locks the sessions already there, lets the account pass through folders above the repository that the
  service user owns (`/var/lib/altastor-backup` for the Initial Repo), proves the share with a probe session and puts
  the share back when the probe fails; it needs a file system with POSIX ACLs.
  protect off moves the share back and removes the account's entries, with a warning.
  `abr repo share check` probes a protected share the same way, `abr repo share show` has a PROTECTED column, and a
  protected share is restored in its mode when the server starts.
  The ACLs are written through the kernel's extended attributes, so the `acl` package is not needed.
- A repository's `storage` has `volume_id`, the device of the file system a local or SMB repository is on (null for S3
  and for a folder that cannot be read), and `backup_bytes`, what its restore points take in the catalog.
  `used_bytes` is the whole volume's, so two repositories on one disk each reported the disk: the web console counts a
  volume once in its totals and shows `backup_bytes` apart.
- vSphere backups record each network adapter's model, MAC address and address type, the VM's cores per socket and
  whether it has a vTPM.
  A restore as a new VM recreates the adapter models (VMXNET3 where the target cannot have one), the cores per socket
  and, with a default key provider in vCenter, a new, empty vTPM; an in-place restore sets the cores per socket, gives
  the adapters it adds their model and adds a missing vTPM, and replicas get the models and cores per socket.
  `abr restore start --preserve-mac` (`preserve_mac_addresses` in the API) keeps the recorded MAC addresses, for
  VMware restore points that record them; `GET /restore/context` shows the models, the MAC source, `cores_per_socket`,
  `tpm_enabled` and whether the option is available.
- `abr settings history show | set` and `GET`/`PUT /api/v1/system/history` limit how long finished sessions and audit
  records are kept, by age and by count: 90 days or 10,000 sessions, and 365 days or 500,000 audit records by default.
  A server upgraded from an earlier version removes what is beyond these limits after its start. `set` tells how many
  records new limits remove and asks first.
- `abr backup import --path` also takes the root of a repository or the folder of a job or VM and imports every session
  under it, oldest first. Sessions already imported are skipped, one that fails is named with its reason, and the rest
  still go in.
- `abr inventory list-vms` shows the connection state of a vSphere VM. The backup of one that is orphaned, inaccessible
  or invalid fails before a snapshot is taken and says what to do; the job's other VMs are backed up.

### Changed

- The key of an encrypted backup is protected with Argon2id and a salt of each backup's own. Before, it was one SHA-256
  of the key, so whoever had a copy of a repository could try keys fast, on all its backups at once. The disk tools do
  it for vSphere, Hyper-V and Proxmox VE. Earlier backups restore as before.
  - A server of an earlier version cannot restore the new encrypted backups and says that the key does not decrypt
    them. Upgrade every server that uses the same repositories.
  - Earlier backups keep the weaker protection, and a key guessed from one of them also opens later backups made with
    the same key. Give each encrypted job a new key after the upgrade: `abr job edit --name <job> --set-encryption`.
    Its next backup is then a full one.
- A running session saves its progress faster: only what changed is written to the catalog database, and new log lines
  are added to the stored ones. One update of a session with 2,000 log lines takes 0.5 ms instead of 10, with 20 lines
  0.4 instead of 0.55. While the database is slow or does not answer, a session that saves its progress no longer
  holds up the others and the stop of a session.
- The API page `/docs` is served by the server itself, with Swagger UI 5.36.0, and works without internet access. It
  loaded its program from a public server (cdn.jsdelivr.net), and that program saw a session token entered on the page.
  The browser is now told to load nothing from other servers. `/redoc`, which showed the same description, is gone.
- An installed server no longer allows web pages of `http://localhost:5173` and `http://localhost:3000`, the addresses
  of a console in development, to call its API. The new setting `ABR_CORS_ORIGINS` names the origins to allow, none by
  default, and `scripts/run_srv.sh` sets it for development.
- The output of the disk tools no longer fills `/tmp`, which is in memory on Debian 13. Only its end was ever used, and
  the space of what is older is now freed while the tool runs: 60 MB of output take 6 MB.
- A sign-in session is written to the catalog database at most every 30 seconds while it is used, and no longer with
  every request, each of which started a thread for it. A session may so end up to 30 seconds, or a tenth of a shorter
  idle time, earlier than its last request asks for.
- The audit log reads the answer of a request only for the functions that take the name of what they changed from it,
  so a long list is no longer decoded a second time after it was sent.
- Looking up one job, inventory, repository or restore point by its ID no longer copies the whole list it is in.
- An export of the catalog, which a configuration backup makes as well, no longer holds up sessions and requests: with
  10,000 sessions kept, each waited up to 1.5 seconds for the copy of the catalog and now waits a few milliseconds.
  The export itself takes half the time.
- The scheduler, the retries of failed backups and the job list look through the kept sessions once and not once for
  each job or failed session: with 10,000 sessions a pass of the scheduler takes 6 ms instead of 42, the retries 11 ms
  instead of 87 and the job list 8 ms instead of 60.
- The lists of repositories, backups and restore points and the backup tree take less of the server's time with many
  restore points: with 4,660 points in 5 repositories the repository list went from 1.9 seconds to 0.04, the backups
  and the restore points from 0.4 to 0.1, and the tree from 0.7 to 0.23. Every request that names a repository, such
  as starting a job, gains as well.
- The session list builds only the sessions of the page it returns, so a page no longer takes longer with every session
  kept: 50 of 10,000 sessions took 5 seconds of server time and take 5 ms. The queue of waiting sessions is read from
  the catalog database through an index, which the server creates at its start.
- Hyper-V is supported on Windows Server 2022 and 2025. Nothing changes in the server, which does not check the
  version of a host. [doc/HyperVBackup.md](doc/HyperVBackup.md) names the versions.
- The Hyper-V guide says that a backup is a VSS copy backup for the applications in the guest: it does not truncate
  the logs of SQL Server and Exchange and does not disturb their own backups. It names ways to keep the logs in check.
- The Proxmox VE guide says that a backup is a VSS full backup for the applications in a Windows guest by default, which
  makes SQL Server's own differential backups fail, and how to set the QEMU guest agent to copy backups.
- Development runs on the Python libraries of the server package: `scripts/check_deps.sh` installs Debian 13's
  `python3-*` packages the package depends on (with `python3-pypsrp` and `python3-krb5` when the AltaStor APT
  repository is configured) and creates `.venv` with `--system-site-packages`, and `python/requirements.txt` names the
  package's version ranges. An older `.venv`, or one in which a library from PyPI hides Debian's, is made again, not
  while a process runs from it; the script ends with each library's version and where it comes from. The four
  certificate fields of `GET /api/v1/system/tls-certificate` that may be null are required in the API description on
  these versions too.
- The unit tests run without `abr-vmdk-tool` and the VDDK: they point the server at a stand-in for the disk tool that
  answers no option, so a clean checkout and one with `tools/` give the same results. `scripts/check_deps.sh` takes
  the Python libraries from `python/requirements.txt` instead of a list of its own, and installs `python3-guestfs`
  too. `scripts/run_tests.py --junit-xml FILE` also writes the result of every test to FILE as JUnit XML. The FLR
  worker starts the timer of a close before it queues the close, so a close that ends at once always stops it.
- The unit tests keep the credential key, the TLS certificate and the FLR folder in a temporary folder of their own,
  so they pass as a normal user on a machine where the server package is installed and keeps /var/lib/altastor-backup
  and /etc/altastor-backup/tls to its own user.
- `scripts/run_tests.py srv` runs each folder under python/tests/srv on its own, several at once, as a run of every
  folder does, instead of the whole of srv in one process.
- Proxmox VE: the backup server takes the node helper out of the abr-pve-backup package once per package file, not
  for every backup and restore, which took about 0.1 s each.
- Proxmox VE backups run side by side, one at a time on each node, since Proxmox VE allows one VM backup at a time on a
  node, and no longer count against `MAX_CONCURRENT_BACKUPS`: vzdump and the data mover run on the VM's node, and the
  backup server only follows them. The task pool counts them by the node that held the VM at the inventory's last scan,
  as it counts Hyper-V backups per host, so the backups of a job whose VMs are spread over several nodes take about a
  node's share of the time.
  A backup copy of a Hyper-V or Proxmox VE chain counts against `MAX_CONCURRENT_BACKUPS`, since its data moves
  through the backup server; a Hyper-V copy used to take a place on the host instead.
- Hyper-V: a backup records the trunk and private VLAN settings of a VM's network adapters, and their MAC address
  spoofing, DHCP and router guard, port mirroring, priority tagging, teaming, device naming, bandwidth and other limits,
  queue and SR-IOV weights and cluster monitoring. Restores as a new VM and in place set them back and name them in the
  session; one the host refuses is a warning. Until now only an access VLAN was recorded, so a firewall or router VM
  came back untagged and without MAC address spoofing. Restore points taken before do not have these settings.
- Hyper-V: a domain account signs in to the hosts with Kerberos; until now every connection used NTLM, which an account
  in Protected Users may not use and which domains are switching off. Each scan of an inventory asks a host for the
  account's domain, its domain controllers and the DNS names of the nodes, so the server needs no setup, also outside
  the domain. NTLM remains for local accounts, for the first connection and when Kerberos fails, with the reason in the
  server log. A wrong password is not tried a second time with NTLM. A run that outlives its ticket signs in again and
  goes on. Needs the Python modules `gssapi` and `krb5`; without them the server uses NTLM as before.
  [doc/HyperVBackup.md](doc/HyperVBackup.md) describes it.
- Hyper-V: an inventory scan reads the guest OS, checkpoints, network adapters, processor count and startup memory of
  the VMs of a node with one CIM query each, where Hyper-V's cmdlets took about a third of a second for each VM or
  adapter; a node with 22 VMs is scanned in about a third less time. Disk drives are still read with the cmdlets, since
  jobs choose disks by their slots. A node may take 90 s and 2 s more for each VM it had at the inventory's last scan
  before it is shown as unavailable; until now every node had 90 s.
- Hyper-V: backups no longer wait for each other through `MAX_CONCURRENT_BACKUPS` (1), which was set for the backups
  this server reads itself: a Hyper-V backup's data mover runs on the host. Two backups run at a time on each node
  (`ALTASTOR_HYPERV_BACKUPS_PER_HOST`), counted by the node that owns the VM at the inventory's last scan, and together
  they leave one of the `BACKUP_WORKER_COUNT` workers free for restores and other tasks. A job of many VMs on several
  hosts so runs several VMs at once instead of one after the other.
- Hyper-V: a backup and a restore run two disks of a VM at a time, each with its own abr-vhdx-tool on the node and its
  own WinRM connection; until now one disk ran after the other. `ALTASTOR_HYPERV_PARALLEL_DISKS` sets how many, 1
  runs them one after the other. The session's progress is the mean of the disks', and a disk that fails stops the
  others still running.
- The server log names the module each line of the backup engine comes from, `python.srv.services.engine.<module>`
  (for example `python.srv.services.engine.chain_retention` or `python.srv.services.engine.job_start`), where they used
  to say `python.srv.services.abr_v41`, or `python.srv.services.internal.replication.<module>` for replication; a log
  filter on the old names now takes `python.srv.services.engine`, which covers all of them.
- `abr backup import` keeps the restore point ID, job ID and session ID each manifest names, as `abr repo rebuild`
  does, and recreates a job or inventory the catalog lacks from the manifests, disabled; only a manifest without a job
  ID still gives the job "Imported Backup". `abr repo rescan` suggests `abr repo rebuild` for the sessions the catalog
  does not hold.
- The manifest of a new session is written only by the disk tool, as `manifest.abrm`, with the manifest on the tool's
  standard input: the server writes no `manifest.json` and no temporary file into the session folder, in file and S3
  repositories alike. A copy is kept in the catalog database (collection `manifests`), which backups, copies, synthetic
  fulls, verify and the Proxmox VE check of a replaced VM read. Restores read the repository: `manifest.abrm`, and the
  `manifest.json` of a session of 26.11 or earlier only when the tool reports that there is none; a `manifest.abrm`
  that cannot be read fails the restore instead of falling back. A manifest the repository does not take after three
  tries leaves the point `manifest_pending`, and `abr repo verify` and `abr repo rescan` save it later.
- vSphere no longer writes `<disk>.diagnostics.json` into the session folder after a failed incremental: what the disk
  tool was given and answered goes to the server log.
- The server does not start without its catalog database: it waits `ALTASTOR_DATABASE_WAIT_SECONDS` (120) for MongoDB
  and exits with the reason. A server that had a catalog (`catalog-identity.json` next to the credentials key) refuses
  a database that is missing, empty or of another server, unless `ALTASTOR_START_WITH_EMPTY_CATALOG=1` is set for one
  start, to restore the catalog from a configuration backup.
- Backups of Proxmox VE and Hyper-V jobs lie in `<job id>/<vm id>` of the repository, as those of vSphere jobs and
  backup copies do, instead of in a folder named after the VM, so two jobs of one VM no longer share a folder.
  Each planned full, active or synthetic, starts its chain there, and an incremental goes into the folder of the
  restore point it continues, as the catalog records it, instead of searching the repository for the newest manifest.
  Chains in a folder named after the VM are not moved: they continue there until their next planned full, and
  retention removes them as usual.
- Audit log: a POST is recorded whatever its headers say; only a GET with `X-ABR-Refresh: 1` counts as a client's own
  background refresh and is left out.
- Hyper-V hosts no longer open a repository's share with the Hyper-V inventory's account, which is often a domain
  administrator, when the repository has no account of its own.
  Only a share mounted by hand can lack one: such a repository is refused for Hyper-V and Proxmox VE jobs when they
  are added or edited (`repository_without_account`), and a backup, restore or replica of an existing job fails at its
  start, both naming `abr repo edit --username --password` as the fix.
  Give such repositories an account before upgrading; vSphere jobs keep using them as they are.
- Restores, synthetic fulls and backup copies read a chain on an S3 repository with the threads and read-ahead of
  `ALTASTOR_S3_READ_THREADS` (8) and `ALTASTOR_S3_READ_AHEAD` (16): abr-vmdk-tool and abr-vhdx-tool take them as
  `--read-threads` and `--read-ahead`, and a Proxmox VE restore passes them to nbdkit-abr-plugin on the node through
  its run file. More requests in flight hide the endpoint's latency; in the lab, 8 threads read a chain from MinIO in
  half the time 4 took. Tools and providers older than the options read with their own defaults.
- A vCenter inventory is read with a few bulk requests: 41 on a vCenter with 98 VMs and 8 hosts, where a rescan made
  about 840, one after the other.
- `abr repo add`, `edit` and `verify` and the connection test of an S3 repository name what failed: the credentials, the
  region with the one expected, TLS, the bucket, or the permission to read or delete. The connection test and `abr repo
  verify` no longer create a missing bucket.
- `--active-full-every` and `--verify-every` take one day or more, as `--synthetic-full-every` does. A job stored with a
  shorter interval keeps it.
- The descriptions of repositories and inventories may be written in any script, as those of jobs.
- Removing the server package also removes the `abr-smb-*` accounts of its shares.

### Fixed

- Hyper-V: a backup into an SMB repository can be restored when a repository rescan, or anything else that lists the
  repository, ran while it was written. The server read the finished index as zeros, recorded a wrong fingerprint of
  it, and refused the good restore point and its incrementals as the files of another backup. Points already affected
  can be restored again, and `abr backup verify` clears their corrupt mark.
- `abr backup verify` no longer marks a good restore point corrupt when the file server of an SMB repository, or the
  disk of a local one, gives read errors during the check: the verify fails, names the read error and marks nothing.
  Damage is only a range that was read and fails its checksum, or a data file that ends too early.
- A Proxmox VE backup that started within seconds after another backup of the same VM could fail at once with "vzdump
  task ... still runs on node ...", although that task had ended: a VM in two jobs whose times meet, or a run started by
  hand right after another one. The server took the node's list of active tasks at its word, and Proxmox VE gives a task
  as running there until its end is recorded, up to 10 s later when it has replaced the pvedaemon worker that started
  the task, as it does after 1000 requests and on a reload. The server now asks for the state of the task it found and
  refuses only beside a run that still runs. Such a task is no longer named as the holder of a node's backup lock
  either, and a lost run of the VM that has ended is named by how it ended, not as "still runs".
- A Proxmox VE node that is not in a cluster could not be used once it served its API with a certificate of its own
  (`/etc/pve/nodes/<node>/pveproxy-ssl.pem`) in place of the default one. Every rescan, the first one after
  `abr inventory add` included, dropped the certificate the setup had pinned and failed with "The TLS certificate of
  the PVE API ... is not the one AltaStor trusts", so the inventory listed no VMs while `abr inventory add` reported it
  available. The node helper named the certificates of a cluster's members only. The helper of abr-pve-backup 1.0.29
  names such a node too, and a rescan now replaces an older helper in `/etc/pve/priv` by the appliance's before it asks
  for the nodes and certificates, as backups and restores do.
- The help of abr repo edit --no-host-user said that locked sessions stay locked. It now says that they are no longer
  protected: the hosts get the repository's account again, which may change and delete every backup.
- POST /api/v1/repositories refused a folder that does not exist or cannot be reached without naming the check that
  failed, unlike the connection test and verify, so the console could not ask whether the share is mounted there. The
  refusal now carries the failed check `exists`.
- In an S3 repository with Object Lock the server tried to delete every job definitions document beyond the newest 14
  again at each write, also while Object Lock still held it, and logged each refusal as a warning: up to 2000 lines a
  day with a retention of one day. A document still held is now not tried, a longer hold is no warning, and any other
  refusal still is one. [doc/ServerStateRecovery.md](doc/ServerStateRecovery.md) describes it.
- abr repo share protect on was refused for a local repository at the root of an ext4 disk of its own: "cannot change
  the ACL of <repo>/lost+found: it belongs to root", so its backup sessions could not be locked until lost+found was
  given to the service account by hand. The lost+found of such a file system is now left out of the protection when
  it belongs to another account and the service account cannot open it, as it is of the listing of the repository.
  [doc/LockedSessions.md](doc/LockedSessions.md) describes it.
- A refused abr repo share protect on, for example on a file in the repository that belongs to root, left the ACL
  entries it had given the share account on the folder, its files and the folders above it, and abr repo share del or
  abr repo remove of a share that was not protected removed the account but not its entries; a system account made
  later with the same user id could read the backups. A refused protect on now takes its entries back, and del and
  remove take the account's entries off whether the share is protected or not.
  [doc/LockedSessions.md](doc/LockedSessions.md) describes it.
- abr backup import from an S3 repository with Object Lock registered the restore points without the date their data
  is locked until: backup info showed no IMMUTABLE UNTIL, and a backup delete before the lock ended was tried again at
  every start and every 15 minutes, with warnings, until it ended. The import now reads that date as abr repo rebuild
  does. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- A notification queued while the server started, such as "Server clock jumped forward; retention is paused"
  after the server was off for more than a day, went out twice: the start took it for one left waiting from before
  the restart and queued it again, and its delivery history showed two attempts. The start now takes up only what
  waited before the server stopped. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- Hyper-V: the reference point records of a VM deleted in Hyper-V were never dropped. After every deletion of a
  Hyper-V job or backup, every inventory rescan and every server start the server looked for the VM on every node
  again and logged a warning. When every node answers that the VM is not there, its records are now dropped; a
  node that does not answer keeps them as before. [doc/HyperVBackup.md](doc/HyperVBackup.md) describes it.
- abr repo add --type nfs added a repository that no backup could go into: repo verify answered success, even for
  an export that does not exist, and every backup failed at once with a message about a folder of the server itself.
  The type is no longer offered: repo add --type nfs and the API refuse it and say to mount the export on the server
  and add its folder as a local repository. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- abr repo rescan of a repository with a few hundred restore points, or of an SMB repository over a slow link, and
  abr repo add of an SMB share over a slow link ended after 30 s with "Read timed out" (exit code 1) while the server
  went on and finished, so what the rescan found was lost and the add looked failed. Both commands now wait as long
  as the server works and show the time elapsed, and a rescan lists the repository's backups in one run of the disk
  tool instead of one for each session folder. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- A backup that held an incremental without its full backup, as abr repo rebuild registers it after the full is
  lost, could not be deleted: abr backup delete answered "Repository/catalog state is inconsistent", with --force
  too, so the fulls the job made since and the repository stayed. Such a backup is now deleted like any other, with
  its files. An incremental linked to nothing while it is still marked available is refused with a message that
  names it and says to run abr repo rescan first. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- abr repo rescan set an incremental whose full backup is lost, which abr repo rebuild had registered as
  chain_broken, back to available. A vSphere restore of it then ended successfully with empty disks, and the job's
  next run built an incremental on it. The rescan now leaves such a point chain_broken until the point it builds on
  is back, a vSphere restore refuses a disk whose chain holds no full backup before it creates the VM, as the
  file-level, Hyper-V and Proxmox VE restores do, and the job's next run takes a full.
  [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- abr repo remove, repo edit and repo add --force of an SMB repository the server mounts itself were refused now
  and then with "is in use, so it is not unmounted" though nothing used the share: over a slow link MongoDB's
  diagnostics read the mounted share at that moment, and the unmount was tried only once. A busy unmount is now
  tried again for 5 seconds before the command is refused. [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- When the data files of one full backup lay in the session folder of another full of the same VM, for example after a
  wrong copy in the repository, abr backup verify and abr repo verify answered "valid", and a restore or a file-level
  restore of that point gave the other backup's data without a word. A new manifest now records a fingerprint of each
  disk's index; in local and SMB repositories a verify that finds other files marks the point corrupt naming the disk,
  and a restore of it, or of a point that builds on it, is refused with the same reason, as is a synthetic full or a
  backup copy that would read those files.
  [doc/AltaStorCLI.md](doc/AltaStorCLI.md) describes it.
- A Proxmox VE backup that waited for the node's backup lock, held by another vzdump task such as a PVE backup job,
  showed only "Started vzdump task" at 15 % until it got the lock, up to 55 minutes. The session now says that it
  waits, names the vzdump task that holds the lock and when it gives up, and says how long it waited once it goes on.
  [doc/ProxmoxBackup.md](doc/ProxmoxBackup.md) describes it.
- `abr inventory edit --password` of a Proxmox VE inventory could lose the inventory's access and say it was "left as it
  was": when the API of the node at the inventory's address stopped during the setup, another node's answer passed for
  the cluster's, the API token was replaced, and the new one was dropped. The token is now replaced only once that node
  answers itself, and when the check of the new token still fails, the edit fails and the inventory keeps the new token,
  shown as unavailable with the reason.
- Proxmox VE's `pveproxy`, the API and web console of a node, could stay down after AltaStor installed its package there,
  when the reload of Proxmox VE's services met another one, as from logrotate, and later backups failed with "Connection
  refused" alone. The node helper (abr-pve-backup 1.0.28) starts the services again that ended so, the session says so,
  and an error of a node whose API service has stopped names it and the command that starts it.
- An inventory rescan that ran while `abr inventory edit` saved a wrong password set the inventory back to available
  and cleared the reason at its end. A rescan, the first scan after `abr inventory add` and `abr inventory test` now
  keep their result only while the connection settings are the ones they used; a rescan whose settings were changed
  fails with 409 `inventory_changed_during_rescan` and the inventory keeps the status the edit's check gave it.
- After the server was killed while it uploaded a disk to S3, the restarted server left the unfinished multipart upload
  in the bucket, where no object listing shows it and the parts are still billed, and the session said its partial
  output was discarded. A vSphere or Hyper-V backup, a backup copy and a synthetic full now record each disk's name
  before writing it, the clean-up removes it by that name, which aborts the upload, and a session whose output could
  not all be removed says where it is.
- A disk backup in a file or SMB repository whose disk tool was killed outright, as by a crash, a power loss or a
  host that restarts, left an empty index beside a part of its data. A listing of the repository showed it as a
  backup that could not be opened. The disk tools now write the index as `<name>.abri.tmp` and give it its name only
  when the backup is complete and flushed to stable storage, so a listing shows no backup that was not finished, and
  they flush the data and the index themselves, which only the server did for its sessions before. The clean-up after
  a server that was killed removes such a disk by the name the session recorded, as it does in an S3 repository;
  `abr repo cleanup` removes the folders of sessions older than a day as before.
- A backup that is finished in the repository is no longer removed when the server starts with a catalog that holds its
  session as running. That is the catalog of a server restored from a snapshot or an image backup of its VM taken
  during the backup, the backup that took that image included, and of a server that stopped right after the session
  wrote its manifest. The start took the disk backups and the manifest for what an interrupted session left and
  deleted them, so the restore point was lost with the incrementals on it, and a rebuild could not bring it back. Now
  the start reads the session's folder first: when the manifest and every disk backup it names are there, it removes
  nothing, registers the restore point from the manifest, as a rebuild does, and completes the session. A Proxmox VE
  session does the same before it follows its vzdump task again. A folder without a manifest is removed as before.
  When the repository cannot be read, nothing is removed, and the session says that its backup could not be checked.
  [doc/ServerStateRecovery.md](doc/ServerStateRecovery.md#a-server-restored-from-a-snapshot-or-an-image-backup)
  describes it.
- A Backup Administrator could run and delete an inventory-backup job, and a Backup Operator run one, without
  `inventory_backup.open`, and both could stop its run. Starting, stopping, deleting and any other action on an
  inventory-backup job now need that right too, as creating and changing one did.
- `abr backup verify` and `abr repo verify` answered "valid" for a restore point whose manifest.abrm in the
  repository was damaged: the restore of it failed, and a value changed in it, such as the memory size, went into the
  restored VM. Both verifies now read the manifest of every point they check and compare it with the catalog's copy;
  one that cannot be read, is gone or differs is written again from the copy with a warning, and one no restore could
  use makes the verdict invalid. A restore from the point's own repository uses the catalog's copy. What a
  `repo rebuild` or a `backup import` added to the copy of a point it recovered, a disk's exact size or the VM's name
  and id, is no difference.
- A backup session read "completed" before its restore point was linked to it: the clean-up on the hypervisor,
  retention and Object Lock ran in between, about 12 s for a Hyper-V incremental, so `abr job start --wait --output json`
  gave `backup_id` and `restore_point_id` null, and a server stopped in that time left them null for good. A session
  now reads completed with both, and at its start the server links a backup session an earlier run left without them
  to its restore point, completing one that was still running when its point had been recorded.
- Changing the share or account of an SMB repository the server mounts itself could fail with 409
  `repository_share_busy` because the trial mount of the new settings was still in use, and that mount then stayed at
  `/run/altastor-backup-mounts/<repository id>.trial`, even after the repository was removed. A trial mount in use is
  now detached, and one left behind goes with the next such edit or with the repository. While it was there, a new
  password for the same share was not tried before the swap.
- vSphere: a backup over the SOAP API of a VM whose quiesced snapshot keeps the disk in a delta of its own, as Windows
  with VSS does, failed with "no disk matching the given selector".
- vSphere: an incremental over the SOAP API reads through the whole disk, but got only the time its changed blocks
  would take, and was stopped on a large disk. It now gets the time of a full backup.
- vSphere: when vCenter's task to create the VM of a restore failed and the host finished the VM all the same, it stayed
  behind, powered off. The restore now waits for such a VM and removes it, or names it in a warning.
- Two restores onto the same new VM name could run at once, and the one that failed removed the VM of the other. The
  second is now refused with 409 `restore_target_busy`.
- The result of a disk tool could arrive damaged, because reading its progress moved the place it wrote at.
- `abr repo edit` of an S3 repository refused an option given with the value it has.
- A backup into a repository whose disk was not mounted was written to the system disk, into the folder the disk is
  mounted at, and hidden there once the disk was back. The server now remembers where the disk of a repository is
  mounted, and refuses backups, copies, verifications, rescans and deletes at once while its folder is gone, on another
  file system or without any of its backups (409 `repository_disk_not_mounted`). The repository list and the dashboard
  name the repository and the reason, and everything goes on by itself when the disk is mounted again.
  `abr repo edit --new-disk` takes the folder as it is after a disk was replaced for good and marks the restore points
  that are not there as missing. `abr backup delete --force` takes the restore points of a lost disk out of the catalog.
- When the files of a VM's last backup were gone from the repository, deleted by hand for example, the next run was an
  incremental on it, ended as completed and could not be restored. A run now looks for the files of the backups it
  builds on, marks those without files missing, and goes on from the newest whole backup or takes an active full
  (`MissingBackups`), with a warning in its session.
- A restore point whose data file (.abrd) was gone while its index (.abri) was left stayed available: the next run was
  an incremental on it without a warning, `abr repo rescan` and `abr repo rebuild` took it as whole, and no later
  restore point could be restored. Runs, rescans and rebuilds now count such a point as missing, the same as one whose
  folder is gone; S3 repositories are not looked at.
- A local repository at the mount point of an ext4 disk could not be listed past the disk's `lost+found`, which belongs
  to root: `abr repo rebuild` failed and registered nothing, `abr repo add` said the disk held no sessions and `abr repo
  rescan` did not count unknown ones. The server now lists such a repository folder by folder and leaves `lost+found`
  out; any other folder it cannot open is still an error.
- `abr backup verify` of a chain in a repository whose disk was not mounted read the empty folder: the tool's
  "Directory does not exist" failed it with exit 4 instead of the refusal that `abr repo rescan` gives. It is now refused
  at once (409 `repository_disk_not_mounted`, or `repository_share_not_mounted` for a share) with the message that
  names the disk and what to do, and starts no session; a scheduled verify fails its session with that message and
  sends `backup.verify_failed`.
- One local repository whose folder the server could not read (owner or mode changed, a disk with I/O errors) made
  `abr repo list` and every command that reads it answer internal_error for all repositories, and a scheduled backup
  into it left no session. Such a repository is now shown unavailable with "cannot be opened" and the reason, its
  backups end as failed sessions that name the folder, and the other repositories work as before.
- Proxmox VE: a VM with a disk whose configuration line had no `size=`, which PVE keeps for information only, could not
  be backed up ("run file: disks.drive-scsi1.size is out of range"), while vzdump backed it up. The size of such a disk
  is now read from its storage; when the storage tells none, the backup fails naming the disk and `qm disk rescan`.
  The inventory reads it the same way, so the VM tree shows its size and `abr inventory list-vms --output json` counts
  it in the VM's `disk_capacity_bytes`; when the storage tells none, the disk is still shown as 0 B.
- `abr repo rebuild --output json` ended with exit code 0 when a session was unreadable or had no parent, while the
  table form ended with 4 as documented, so a script took an incomplete rebuild for a complete one. Both forms exit 4.
- Anybody who reaches the server could lock a user out with five wrong passwords, try passwords for many user names
  without a limit, and take the processor time from every other request by sending sign-ins at the same time, which also
  let more than five attempts through. Failed attempts are now counted for the user name together with the client's
  address, for the address, and for the user name, with second-factor codes counted apart, and few passwords are checked
  at a time. On the server itself only the first limit applies. The refusal says how long to wait, also in a
  `Retry-After` header. New settings: `ABR_LOGIN_ADDRESS_MAX_ATTEMPTS`, `ABR_LOGIN_NAME_MAX_ATTEMPTS`,
  `ABR_LOGIN_NAME_MAX_CODES` and `ABR_LOGIN_PARALLEL_CHECKS`. A server behind a reverse proxy on another machine needs
  `FORWARDED_ALLOW_IPS`. [doc/TwoFactorSignIn.md](doc/TwoFactorSignIn.md) describes the limits.
- A stop or restart of the server did not stop its backups and restores. It waited until those whose data is moved
  elsewhere, such as Hyper-V backups, had finished or systemd killed the server after 90 seconds, and a VMware backup
  failed with "the data mover ended unexpectedly". The server now stops its sessions and gives them
  `ABR_STOP_SESSIONS_SECONDS` (60) to clean up. They end as failed with "The server was stopped while this session ran",
  so the retries of the job take a backup up again after the start. A session that follows a Proxmox VE task is left
  alone and goes on after the start. The service needs `KillMode=mixed`.
- A stop or restart of the server did not stop its verifications. systemd killed their disk tools, the session stayed
  `running` until the next start, and the last verify run of the job said `running` even after it. They now stop with
  the backups and restores: the disk tools end at once, the session ends as failed with "The server was stopped while
  this session ran", and the run of the job as stopped. A repository check that is cut off keeps the last verdict of the
  repository. `abr session stop` ends a verify at once too, and no longer after the disks it was reading.
- A server that stopped or was killed while Apprise sent a message left a folder in `/tmp` with the address and token
  of the target. The server now ends the run, removes the folder and sends the message after the next start. The start
  removes the folders that a killed server left.
- While job retention, Object Lock or the hypervisor took its time after a backup, the whole server waited with it:
  other backups and restores did not go on, could not be stopped, and no new session began, for as long as a slow S3
  repository needed to delete old restore points. Only the finished backup's own worker and VM wait now.
- One job with a schedule the server no longer accepts, such as a cron expression an older version stored, kept every
  job after it from running and made the job list, the repository list and the dashboard fail. Such a schedule no
  longer runs, `abr job list` and `abr job info` say which one it is and why, its state is `invalid`, and
  `abr job edit` gives the job a new one. An error in one job, whatever its reason, no longer keeps the scheduler from
  the others; `last_scheduler_error` of the job says what it was.
- A cron schedule for 29 February was refused in most years, and a job with one that had run was started again and
  again. Its next run is now looked for up to eight years ahead.
- The dashboard's problem list named neither a job whose last run failed nor a repository that cannot be used, and its
  last sessions were not always the last ones. It now names enabled jobs whose last run failed, with the number of
  VMs, jobs that do not run as scheduled, and repositories whose folder, share or bucket is not available, checked in
  the background so that a file server that does not answer holds no request. The last sessions are in the order of
  their start, newest first. API: `problem_areas` and `recent_jobs` of `GET /api/v1/dashboard/summary`.
- The folder of a local repository that was gone, as when its disk is not mounted, was made anew within a minute to
  take the job definitions, so the repository looked available. It is left alone now, and the definitions are
  written once it is back.
- `abr session stop` on a session that was just about to start could be lost: the session ran on, or the server went on
  counting a stopped one as queued and held back the job's later runs until a restart. A stop now always counts, also
  for a session that follows a Proxmox VE task again after a restart, and for a backup of a Proxmox VE VM that waits
  before its vzdump task, which is then not started.
- A session that was being stopped when the server ended stayed `stopping` for good, and its job was not started again.
  The next start ends it as `stopped` and removes what it left in the repository and on the VM. One whose Proxmox VE
  task still runs ends that task first.
- A change to a job made while a run of it started, by its schedule, by hand or as a retry, could be overwritten with
  the settings from before, and a change could overwrite what a run had just saved, such as its next start or an added
  encryption key. Both are kept now, a job disabled or deleted meanwhile stays so, and two changes of different
  settings at the same time are both saved.
- A full vSphere backup of a VM with two disks showed its progress go back from 54 to 25 when the first disk was
  stored, and its read bytes climb to about the first disk's whole size, then fall to the data read: the live count
  followed the space CBT says the disk holds, which for a thick or zero-filled disk is its whole size, while the tool
  only counts the blocks that hold data. The live count now follows the data the tool has stored, the bytes written
  count the data files only, and progress, read and written bytes never go back while the session runs. Into an S3
  repository, where nothing is measured while a disk is read, a disk of a full backup counts when it is done.
- abr repo add refused a read-only folder of mode 0755, as 26.11 kept its repository folders, as if it held no backup
  sessions: the disk tool does not read a folder of that mode and the server cannot narrow it there. Its permissions
  warning told to run chmod on a read-only file system and promised that the sessions could be rebuilt, restored and
  browsed. The refusal now names the mode and the command that narrows the folder without letting the server write into
  it; on a file system mounted read-only it tells to run it while the file system can be written, or to add a writable
  copy.
- Inventory backups: a node that had a file with a backslash in its name gave no part to the backup, which was then
  partial and held only the cluster's files. systemd names such files after a storage with a dash in its name, such as
  `mnt-pve-pve\x2d01.mount` for a directory storage or `zfs-import@pve\x2d02.service` for a ZFS pool. These names are
  now taken as they are, and the guides start the mount unit that came back with the node's files. A link the guides
  leave out of a folder they copy back is named to tar with its backslashes and wildcard characters escaped, so tar
  matches it as it is written.
- `abr inventory add` offered `--type xcp-ng`, which the product does not support: such an inventory was added at any
  address and its rescan listed made-up hosts and VMs. The type is no longer offered, and the API refuses it (422
  invalid_inventory).
- `abr system export --output json` printed its text summary; it now answers one JSON object with where the export
  went, its size, what it includes and its warnings.
- Hyper-V: a backup did not record the VM's integration services, so a restore as a new VM turned on a service the
  source had turned off, such as Time Synchronization on a domain controller, and left off one it had turned on. A
  backup now records each service, and a restore, as a new VM or in place, sets it as recorded; the session lists the
  services it changed and warns about one it could not set. Restore points made before keep the services of the
  target VM.
- Hyper-V: a generation 2 guest that boots through an entry of its UEFI variables naming a loader file, such as a
  Debian guest from the installer (`\EFI\debian\shimx64.efi`), did not boot after a restore as a new VM or as a
  replica when it had no fallback loader `\EFI\BOOT\BOOTX64.EFI`, and the session said nothing. The session now warns
  and names the file; the Hyper-V guide describes the case and how to give the guest a fallback loader.
- Job retention: when the storage refused part of an expired restore point's data (a file in a local repository the
  server cannot delete, a disk an S3 repository refuses), the point went back to available although its other disks
  were already gone, so it was offered for restore and the restore failed. It now stays marked for deletion, as after
  `abr backup delete`, and the server deletes it once the storage accepts. The older points it needs stay available.
- When a file of a restore point in a local repository could not be deleted, because of an immutable flag, missing
  permissions or a file system error, `abr backup delete` deleted the other files of the point, took it out of the
  catalog and spoke of files outside the repository's storage root. The delete now fails with the file or folder and
  the system's reason, and the point stays in the catalog marked for deletion, as with an S3 repository. The server
  tries again every `BACKUPSERVER_DELETE_RETRY_SECONDS`. In every repository, a disk that cannot be deleted now keeps
  the disks after it and the manifest, so a point that job retention could not remove is not emptied any further.
- Locked sessions: a TrueNAS share (Samba on ZFS, NFSv4 ACLs) failed the repository check of `abr repo add
  --host-user`. The lock wrote an item's DACL before it made the repository's account the owner, and such a file
  server keeps an entry for the item's owner as the owner's entry: the entry that denies the host account write moved
  to the repository's account. The lock now changes the owner first, then writes the DACL.
- vSphere: a VM restored as a new VM lost its CD/DVD drives and their SATA controller, got the default video memory,
  remote console limit and memory hot plug, and every adapter allowed the guest to disconnect it. A backup now records
  the drives, the video card, the remote console limit, the latency sensitivity, CPU and memory hot plug and the
  guest control of adapters and drives, and a restore as a new VM sets them; when vCenter refuses them the VM is created
  with its defaults and a warning. Points made before restore as before, and the session says so.
- Hyper-V: a backup or restore no longer fails with `Bad HTTP response returned from the server. Code: 400` when one of
  its disks is done more than two minutes before another. Windows closes a WinRM connection that is idle for that long,
  and the next command on it, such as turning the checkpoint into a reference point, could not be read by the host. The
  server now signs in again and sends the command once more. Only inventories over HTTP were affected, with Kerberos and
  NTLM alike, since backups and restores run two disks at a time.
- Hyper-V: an account that may not use NTLM, such as a member of Protected Users, could not scan a cluster. The scan
  signed in to the host it is registered with through Kerberos and then to the nodes by their addresses through NTLM,
  since it asked for the nodes' DNS names, which Kerberos needs, only afterwards. A scan now asks for them first, and
  every connection uses the names the cluster gives for its nodes when no scan has kept them yet. The first scan of
  any domain account signs in to the nodes with Kerberos that way.
- vSphere: a backup found its VM by name and took the first match, while vCenter allows one name in several folders
  and datacenters, so a job could snapshot and read another VM of the same name. VMs that share a BIOS UUID, as a
  clone or an imported OVF may with its source, had one inventory record between them, and only one of them could be
  chosen. The inventory now also keeps the instance UUID and the MoRef of each VM, and a backup, its clean-up and a
  disk restore find the VM by them. A VM whose BIOS UUID another VM holds is listed with its instance UUID as ID. All
  other VMs keep their ID, so jobs and restore points go on as they are. A VM that is gone fails its backup with that
  reason, also when another VM has taken its name. Run an inventory rescan after the upgrade: until then a VM is found
  by its BIOS UUID.
- A snapshot that an interrupted vSphere backup had left could be forgotten when another VM of the same name was
  backed up next. The session now notes whose snapshot it is.
- After an inventory rescan, a job whose VM was gone went over to any VM with the same name, also to one that had
  stood beside it all along and may have a job of its own. It now moves only to the one VM that took the name since
  the last scan, as a VM that was restored or renamed. Otherwise the job keeps its VM, and its sessions fail and say
  that the VM is gone.
- `abr restore start` takes `--disk-provisioning thin|thick|eager-zeroed` and `--no-preserve-firmware`, which only the
  API had. The server refused the `eager-zeroed` its API describes once the restore ran; it now creates eager-zeroed
  thick disks on VMware.
- `abr job start --wait` of a job with several VMs did not wait and exited with 0, so a script took the job for done. It
  now follows the sessions of every VM to their end and exits with the code of the worst one.
- CLI: one poll the server did not answer ended `--wait` and `session info --watch` with an error, although the session
  ran on. A watch now tries again for two minutes, with growing pauses, and then says that the session may still be
  running and how to follow it again, with the new exit code 8.
- A vSphere backup on an ESXi host registered directly ran abr-vmdk-tool up to five more times for a disk that failed,
  whatever the failure was, each time with the whole time budget of the disk. Half of these runs left out the snapshot,
  so that they would have read the disk while the VM went on writing to it. The disk now fails at once with its cause.
- vSphere: the certificate thumbprint that tells abr-vmdk-tool which vCenter or ESXi host to trust was read on a
  connection that checked nothing, so whoever intercepted that one connection could receive the vCenter password from
  the data mover, also with certificate checking on. It is now the certificate of the connection the session itself
  logged in over. A host that accepted the connection and stayed silent held the session; the timeout now applies.
- A vSphere restore or replica update whose ESXi host stopped answering held its session until someone stopped it. Both
  now give up like a backup, when no data moved for `BACKUPSERVER_DATA_PATH_STALL_SECONDS` (180), and say which disk and
  host it was. The watch also counts what the data mover sends and receives over the network: before, a healthy backup
  over the vSphere SOAP API into an S3 repository could be taken for a stalled one and stopped.
- A vSphere session waited for a vCenter task without an end, and saw a stop request only after it. It now waits for at
  most `BACKUPSERVER_VSPHERE_TASK_SECONDS` (1 hour), or `BACKUPSERVER_VSPHERE_DISK_TASK_SECONDS` (24 hours) for tasks
  that move or erase disk data, and fails with the task's name. On a stop request vCenter is asked to cancel the task
  and the session ends within seconds. Only for a backup snapshot that vCenter goes on creating it waits longer, up to
  `BACKUPSERVER_SNAPSHOT_CREATION_WAIT_SECONDS` (10 minutes), to remove it.
- vSphere: change tracking was asked for with a SCSI key in the VMX file (`scsi0:1.ctkEnabled`) also for disks on SATA,
  NVMe and IDE controllers. Each key now names the controller the disk is on, such as `sata0:1.ctkEnabled`.
- vSphere: a disk smaller than 1 GiB was restored into a disk of 1 GiB, which abr-vmdk-tool refuses over the VDDK
  because its size is not that of the backup. It now gets its own size.
- A vSphere restore from a point without stored data for a disk failed with a Python error, for a new VM after it was
  created. It now says that no restore layers were found for the disk, before anything is created.
- vSphere incrementals recorded every changed area of a disk in the manifest, the catalog and the session, where
  nothing read it. A fragmented disk of about 400,000 changed areas made a catalog document as large as MongoDB takes
  (16 MiB), and its backup failed after the transfer. Only the number of areas and their bytes are recorded now.
- A vSphere restore to a new VM destroyed the finished VM when it could not be powered on, as when HA admission control
  refused it, or when its boot order could not be set. Once the last disk is written the VM is now kept: the restore
  completes with the warning `power_on_failed` or `boot_order_not_restored`. A stop request that comes later keeps the
  VM too and does not power it on (`stopped_after_completion`).
- A vSphere backup whose data and manifest were stored was deleted when the first removal of its snapshot failed, as
  when another task held the VM for a moment. The restore point is now kept: the removal is tried once more, and a
  snapshot that stays is the session warning `snapshot_left` and removed by the next backup of the VM.
- CLI: the server's pinned key was checked on a connection of its own, and the requests went out on others that checked
  nothing, so whoever intercepted the traffic could let the check through and receive the session token or the password
  of `abr auth login`. The check was also skipped when its connection failed. The key is now checked on every connection
  that carries a request, through a proxy too, before anything is sent over it. The requests of a command share one
  connection.
- Proxmox VE: several backup servers that backed up the same VMs of a cluster shared one storage, `abr`, and with it
  each VM's dirty bitmaps and run files on the nodes: each server took the other's vzdump runs for its own, and its
  incrementals missed the changes those runs had moved the bitmaps past. Each server now has a storage of its own,
  `abr-<id>`, which a setup adds, and a server set up before moves to at its next backup or restore of the cluster
  (abr-pve-backup 1.0.24); its run files carry the storage's name, and removing the inventory removes the storage. The
  first backup of each VM on the new storage is a full, and its session says why. The shared `abr` stays for servers not
  yet upgraded.
- Proxmox VE: a backup that waited more than an hour for the node's vzdump lock, held for example by a nightly PVE
  backup job to Proxmox Backup Server, failed with "run file ... expired", which did not say that another backup held
  the node, and raising `ALTASTOR_PVE_RUN_FILE_MINUTES` did not help, since the node helper kept the secrets for an
  hour at most. vzdump now waits for the lock up to the run file's life less 5 minutes, and the session then names
  the vzdump task that held it. The node helper keeps the secrets as long as the run file is valid (abr-pve-backup
  1.0.24).
- Proxmox VE: a backup or restore session ended at the first error answer of the API while its PVE task ran on: a
  node that could not reach the task's node (595, 596), a pveproxy that restarted (5xx), or the token that
  `abr inventory edit --password` had just replaced (401). Following a task now tries again through the next node for
  up to 15 minutes, up from 5 for an unreachable API alone, and a session takes the inventory's new token from the
  catalog as soon as the setup has stored it.
- Proxmox VE: a backup whose session lost its vzdump task left a gap in the chain that nothing reported. The task ran
  on, its run moved the VM's dirty bitmaps on, and the next backup registered an incremental that missed every change
  between the previous restore point and that run. A session that loses its task now asks the provider to end the run
  and records the run's end as unknown. Before a backup uses the bitmaps, it asks PVE about every run of the VM since
  the chain's own whose end it did not see: one that ended OK, still runs or is gone from the node's task history, and
  a successful run of an AltaStor token that the server did not start, make every disk full, with a warning that names
  the run. A backup no longer starts while an AltaStor vzdump run of the VM still runs on its node, whose run files it
  would overwrite: it fails and names the task.
- Proxmox VE: a restore whose session lost its task removed, or tried to remove, the VM that the task went on to
  restore. It now asks PVE how the task stands, and leaves the VM to a task that still runs or ended OK, naming the
  task; a new VM is removed only when its task failed.
- A request to the shares or mounts broker that found its socket holding 4 connections was dropped by systemd and
  failed at once as "could not be reached ... (Connection reset by peer)" or "(Broken pipe)", naming the package's
  socket unit. The server now connects again for up to 15 s, so the request goes through once a slot is free; when
  none is, it says the broker is busy.
- A weekday option of abr job create and abr job edit (--days, --active-full-days, --synthetic-full-days,
  --verify-days) given no weekday, such as "" or ",", was refused naming "--weekdays", an option the CLI does not have.
  The refusal now names only the option given and lists the weekdays: "argument --days: must include at least one
  weekday (Mon, Tue, Wed, Thu, Fri, Sat, Sun)".
- abr repo add refused a folder the server cannot write into ("Path is not readable and writable"), so after a
  catalog loss the sessions on a share mounted read-only could not be rebuilt without making the share writable. A
  folder that holds backup sessions is now added read-only, with a warning that nothing can be written into it: it can
  be rebuilt, restored from and browsed, backups into it fail, and the server writes no manifest, marker or job
  definitions into it until abr repo verify finds it writable again. An empty folder that cannot be written is still
  refused.
- The shares broker shared the server's own state folder, /var/lib/altastor-backup with its credentials key and
  catalog identity, when asked, read-write as the service user, and repo add refused a local repository there only
  because the Initial Repo lies inside it. The broker now refuses the state folder, the service user's home folder and
  every folder above them, whoever owns them; a folder inside, such as the Initial Repo's, is shared as before. repo add,
  and repo edit when it moves a repository, refuse the same folders whatever other repositories exist (422
  repository_path_in_server_state). A share made there before is not closed by itself: abr repo share check and abr
  repo verify name it, and abr repo share del removes it.
- abr backup verify of a restore point whose data object (.abrd) was gone from an S3 repository reported every data
  range as corrupt, each behind an S3 read error, and never named the object. It now reports one error: the data
  object, with its key and bucket, is missing, or cannot be read with what S3 answered. The point is still marked
  corrupt. A Proxmox VE restore that stops on such an object says it cannot be read, not that it fails its CRC32C
  check.
- GFS counted its weeks, months and years in UTC, so on an appliance east of UTC a full made after local midnight on
  a Monday, on the 1st or on 1 January was put in the period before, and the full the period was meant to keep was
  marked a day later. They are now counted in the time zone of the job's schedule, or the appliance's own zone for a
  job whose schedule names none. A full that already has its mark keeps it, also when two marked fulls now fall in one
  period; that period still counts once.
- After the server's clock was set back, the job definitions were not written into the repositories again, after
  backups or daily, until the clock passed the time of their last write, and nothing was logged. A last write dated
  later than the clock now counts as long ago: they are written at the next check, and the server log says why. The
  documents written while the clock was ahead are read after the others, by abr repo show-jobs and by a rebuild, and a
  backup that finished while the clock was ahead no longer makes them due at every check.
- `abr repo rebuild --all` ended at the first repository it could not read, with that repository's error alone,
  and the repositories after it were neither rebuilt nor named. It now goes on through every repository, names each
  one it could not rebuild with its error, and ends with a non-zero exit code.
- A Proxmox VE restore whose node lost the repository while PVE copied a disk failed with only qemu-img's exit code.
  The session now says the node lost the repository during the copy, with the node's reason and the share, or the
  bucket with its endpoint or region, and says that the backup data is whole when the check on the appliance found it
  so.
- Hyper-V: the folder on a host that holds abr-vhdx-tool and the scripts, `C:\ProgramData\AltaStor\abr-hyperv`,
  inherited the permissions of `C:\ProgramData`, so any local user could put files into it, and Windows loads the
  libraries the tool imports from the tool's own folder first: a way for a local user to run code as the inventory
  account. Before every run the server now leaves the folder to SYSTEM and the Administrators group alone, removes what
  other accounts put there, links and junctions included, and replaces a build's folder that holds anything but its own
  files; the session warns of what it put right. A run is refused when the folder or one above it is a link, or when a
  folder above lets another account replace it. Folders are removed without following links, which the cleanup of old
  staging folders did. Needs no new tool; abr-disk-tools with the System32 library search closes the same door from
  the tool's side. [doc/HyperVBackup.md](doc/HyperVBackup.md) describes it.
- Hyper-V: the folders that earlier builds of the server left under `C:\ProgramData\AltaStor\abr-hyperv` on the hosts,
  each with a copy of abr-vhdx-tool, were never removed. Every run now marks the folder it runs from, and the upload of
  a new build removes the folders not used for `ALTASTOR_HYPERV_BUNDLE_KEEP_DAYS` (30 days, 0 keeps all) and not in use.
- Hyper-V with an S3 repository: the access key no longer shows on the command line of abr-vhdx-tool on the hosts,
  where process auditing keeps it. It travels as a PSRP secure string and reaches the tool on its standard input, as
  the secret key does, when the server's abr-vhdx-tool reads it there (abr-disk-tools with `access-key` in
  `--stdin-keys`).
- Hyper-V with an S3 repository: every run of abr-vhdx-tool on a host began with a wait of about 24 seconds, in which
  its S3 client asked the EC2 instance metadata service for a region and Windows gave up on the connection. The server
  runs the tool once to check the repository and once for each disk, so a backup of a VM with two disks lost over a
  minute. For a repository with keys of its own the tool is now started with `AWS_EC2_METADATA_DISABLED=true`.
- Hyper-V: a backup removed the reference point of the job's previous backup before its own restore point was in the
  catalog, so a session that failed after that left the VM without the reference point the last registered backup
  relied on, and with one of its own that no restore point named. The earlier reference points are now removed once
  the new restore point is registered, and a session that ends without a restore point removes the one it made; one
  the server lost is removed by the next backup of the VM. An active full now removes the reference point of the
  previous chain too: until now every active full left one more on the VM. Only reference points that the job's own
  backups made are removed.
- Hyper-V: the reference points of a deleted job, of a deleted chain and of a VM taken out of a job stayed on the VMs.
  The catalog now records every reference point a backup leaves (collection `reference_points`), and those that no job
  needs any more are removed after a backup of the VM, after a job, a chain or a VM's place in a job goes, after a
  rescan and when the server starts. The first start records the reference points that the existing restore points
  name, so the ones earlier versions left are removed too. Reference points that another server or product made are
  never touched.
- Hyper-V: one disk that could not be backed up incrementally turned the whole incremental into a full backup of the
  VM: a disk added since the previous backup, a VHD disk, a disk that changed size, or one whose position resilient
  change tracking lost. In the last case the run also discarded what it had written and started over. Now only that
  disk is backed up in full, with a warning, and the other disks go on incrementally; a session in which every disk
  starts over is still a full backup (`IncrementalFallbackToFull`).
- Hyper-V restore as a new VM onto a cluster node: the restored VM is made highly available, with a cluster role of its
  own, when the source VM was and its configuration and disks are on a Cluster Shared Volume or a share. Before, a
  restored VM was never added to the cluster. `abr restore start --cluster-role` asks for the role whatever the source
  was, `--no-cluster-role` leaves it out (API `cluster_role`). A role asked for that cannot be given refuses the
  restore before anything is written; a copy of a highly available VM on local storage is restored with a warning.
- Hyper-V restore as a new VM: the VM lost the processor's reserve, limit and weight, nested virtualization, the memory
  weight, the automatic start delay and stop action, the checkpoint type, its configuration version, its legacy
  adapters and its DVD drives; a VM that stopped with ShutDown came back with Save, and ProductionOnly became
  Production. The new VM now gets these as an in-place restore sets them back, and the session lists what differed
  from a new VM's defaults. The configuration version is kept when the host can create it, else a warning names it. A
  DVD drive whose media the host lacks stays empty with a warning. `--preserve-mac` (`preserve_mac_addresses`) now
  works for Hyper-V restore points too and gives each adapter its recorded MAC address as a static one.
- Hyper-V restore: a dynamic disk came back with the default block size of 32 MiB, whatever its source had. A disk made
  with 1 MiB blocks so took more room on the host than before, and more than the restore's room check had counted. The
  restored disk now gets the block size the backup recorded (abr-vhdx-tool `restore --block-size`).
- Hyper-V restore: a disk asked for as fixed was restored as a dynamic disk and converted with `Convert-VHD`, which
  wrote the data twice, needed room for both files, showed no progress and could not be stopped. It is now created as
  a fixed VHDX and restored into (`restore --fixed`), the room check counts one file, and the session log says how far
  Windows is with filling the new disk with zeros. Both need abr-disk-tools with these options; with an older tool a
  restore works as before.
- Hyper-V: a backup failed when the VM's storage was moved while it ran (`Move-VMStorage`). A disk that waited for its
  turn, in a VM with more than two disks, was looked for at its old path ("cannot find the file specified"), and a
  backup that was done before the move had ended failed because Hyper-V changes no checkpoint during a move. A disk is
  now read from where the checkpoint has it when its turn comes, and the end of the backup waits for the move, for up to
  `ALTASTOR_HYPERV_MOVE_WAIT_SECONDS` (3600). The old files of the disks that were being read stay behind, since Hyper-V
  cannot delete an open file. The session said nothing of them and now names them in the warning `old_disk_files_left`.
- Hyper-V: the next backup of a VM was a full one when Hyper-V had not turned the recovery checkpoint into a reference
  point, though Hyper-V tells what changed since a backup without one too. The change tracking positions are now kept,
  and the next backup is incremental, also after a storage move that outlasted the backup. A backup whose checkpoint
  could then not be removed either failed, and its finished data was discarded. It is now kept with the warning
  `checkpoint_left`, and the next backup of the VM removes the checkpoint.
- Hyper-V: a host with the Desktop Experience refuses a local administrator other than the built-in Administrator until
  its registry value `LocalAccountTokenFilterPolicy` is 1, and the server reported it as wrong credentials alone. The
  message now names the value for an account that may be a local one, and the Hyper-V guide describes it. An account
  that gets in without administrator rights, such as a member of Remote Management Users, is now refused with that reason
  when the inventory is added; it used to fail with "Access denied".
- Hyper-V: a backup took its recovery checkpoint without looking at the free space of the volumes that hold the VM's
  disks. A running VM writes beside its disks while the checkpoint is held, and a volume that fills stops every VM on
  it. The backup of a running VM now reads the free space of those volumes first: below
  `ALTASTOR_HYPERV_CHECKPOINT_MIN_FREE_MIB` (1024 MiB, or the size of the VM's disks there when that is less) it fails
  before the checkpoint, and below `ALTASTOR_HYPERV_CHECKPOINT_WARN_PERCENT` (10 %) of the size of those disks it runs
  with the warning `checkpoint_room_low`. 0 turns either check off.
- An inventory-backup job's retention in an S3 repository with Object Lock took every refused delete for a hold and
  kept the backup without a word, also when the access key may not delete objects. A backup now counts as held while
  it is within the hold the repository's lock gave it, or when the storage names the hold; any other refusal is a
  warning of the run that names the cause as `abr repo verify` does, such as a key without s3:DeleteObject.
- `abr job list`, and the output of `abr job create-config-backup`, `create-inventory-backup` and `edit`, showed a
  config-backup or inventory-backup job with 0 VMs, a compression level, ENCRYPTED False and only its first
  repository, and the last run's result counted in VMs. The table now shows - for VMS and COMPRESSION, ENCRYPTED true,
  since their archives are always encrypted, every repository, and the result alone; `--output json` is unchanged.
- `abr repo show-jobs` showed an inventory-backup or config-backup job as "0 VM(s) ... retention - day(s)". Each job
  now says in the words of its type what it backs up, into which repositories, and how many an inventory-backup or
  config-backup job keeps.
- `abr inventory-backup verify`, `files`, `extract`, `diff` and `guide` without `--password`, for a backup that no
  password of the server's jobs opens, said that the backup needs a password without naming the flag. The error now
  says to give it with `--password`, which reads ABR_INVENTORY_BACKUP_PASSWORD or asks for it.
- The restore guide of an inventory backup named every guest of a node or cluster, in the node's facts and again in
  the ABR step, some 3,700 lines for 5,000 guests. It names the first 20 and counts the rest, the ABR step lists their
  files with `abr inventory-backup files`, and the guide's data still holds every guest.
- Restore guide for a damaged cluster database: the step that copies the database to the node was refused with root's
  SSH key. Proxmox VE keeps root's `authorized_keys` in `/etc/pve`, which is empty while `pve-cluster` is down. The
  step now signs in with root's password and says why, and names the console for a node that takes none.
- Restore guides for a lost node and a lost cluster: the package sources of the new installation stayed beside the
  restored ones, so `apt update` failed with 401 Unauthorized for the enterprise repositories on a node without a
  subscription. The guides now remove the sources the old node did not have first.
- Restore guide for a lost node: it placed the node's HA guests on the node, though HA moves them to another one when it
  fences theirs. The guide now says so. It disables in HA the guests whose disks were on the lost node's own storage,
  moves their configurations back once the node has joined, and gives them their old HA state after the restore. Guests
  on shared storage or with storage replication are left where they run.
- Restore guides for a lost node and a lost cluster: they warned that SSH refuses the new installation because its host
  key changed, but not that it does so again after the reboot, when the node's old key is back. The guides now say so
  at the download and at the check after the reboot, with the command that removes the new installation's key.
- Restore guide for a lost cluster or a single node from an inventory backup without a usable database copy: it said not
  to reboot yet and later what to check after the reboot, but never to reboot, so the SSH host keys and the kernel
  settings put back were not in use. A step after the file tree now reboots the node, or every node of the cluster.
- The same guide made a cluster again without its QDevice and then expected the QDevice's vote. It now adds the QDevice
  after the reboot, and first removes the old QDevice files, with which `pvecm qdevice setup` refuses to run. For a
  single node it said to leave out the keys in `priv/` and copied them: they belong there, and the guide now says so.
  Its copy into `/etc/pve` no longer prints `Operation not permitted` for every new file.
- Restore guide for a lost cluster from an inventory backup without a usable database copy: its commands copied only
  the guest configurations into the cluster made again, so the storages, users, HA resources, firewall rules, SDN and
  jobs stayed missing, guests on those storages could neither start nor be restored, and the guide still said that
  `/etc/pve` held the cluster's settings. The guide now copies every file of the backup's tree once all nodes have
  joined and the cluster is quorate, and compares the files after the copy. It leaves out `corosync.conf`, which stays
  the new cluster's own, and the files Proxmox VE writes itself. It stops HA before the copy, gives every node its old
  ID, votes and corosync links, and its summary and its step on the old nodes no longer speak of a database copy.
- Restore guides for a lost node and a lost cluster: a node installed again had no vnets of the SDN configuration, also
  after it joined the cluster, since Proxmox VE writes them at a boot only when the configuration changed. A step now
  reloads the node's network after the join, or applies SDN for the whole cluster once the nodes are up.
- Restore guide for a lost node: it numbered the node's corosync links by their position and named none in a cluster
  with one link. `pvecm add` refuses a node that does not name exactly the cluster's links, so the join failed in a
  cluster that lacks link 0 or skips a number, and with one link the node joined on the address of its name, which need
  not be on the corosync network. The guide now names every link with its number, and the node's old ID and votes. The
  guides copy the download to the address of the node's name, not to its first corosync link, and count the votes of
  the nodes, not the nodes, for the quorum they expect.
- Restore guides for a lost cluster: HA started the cluster's HA guests by itself, and one whose disks were gone ended
  in the error state, in which it refuses every start, also after its restore. The guides now disable in HA the guests
  that had disks on a node's own storage before the ABR step, which clears that state, and start them after it.
- `abr inventory-backup diff` printed a node's `report.json`, one line of some 270 KB, twice whole whenever anything in
  it changed, as it does on every run. The reports and HA's status files are now named without their lines, which the
  new `--path` (API `paths`) shows. JSON on one long line is compared laid out over lines, and other long lines are cut
  at 400 characters.
- Every Proxmox VE and Hyper-V backup into a protected share of this server ended with the warning
  `manifest_pending`: the session folder was still 2770 for the share account when the manifest was written, and
  the disk tool takes it only into a folder of 750 or stricter, so the session had no manifest until a repo verify
  or rescan saved it. The server now limits the share account to Read & execute on the session folder once the
  hosts have written the backup, and the manifest is written with the backup.
- A vSphere backup whose session could not be locked against the hosts ended completed with no warning, while
  Hyper-V and Proxmox VE sessions warn; the restore point alone said the lock failed. A vSphere backup now locks its
  session once the manifest is written and ends with the warning `session_lock_failed`, naming the reason and that
  the server tries again.
- `abr system import` of an export taken while a backup ran wrote that backup's session back as running, though it
  had completed since; it stayed running, `abr session stop` did not end it, and the next restart marked it failed
  with partial output discarded. A session the archive holds as queued, running or stopping is now left as this server
  has it, or, when the server does not have it, recorded as ended with a message that says why, and not retried; the
  config-backup session that wrote the imported configuration backup is recorded as completed. The import names both.
- An inventory-backup job's `--keep` counted every backup of the inventory in the repository, so a job that keeps 1
  removed the backups another job of the same inventory had stored there. A backup's name now ends in the job that
  made it, `-job-<job ID>`, and a job keeps the newest it made itself; a backup that no job storing there made, such as
  one of a deleted job, counts for the job only while it is the only one of the inventory in that repository.
- `abr repo add` took the repository ID from the marker in `.abr-catalog`, which the repository's own S3 key can
  rewrite even under Object Lock, over the ID the manifests of its sessions name; the marker's ID is now taken only
  when a manifest names it too or none names any, and the recovery guide says what Object Lock holds in
  `.abr-catalog` and what a rebuild takes from it.
- A manifest `abr repo verify` or `abr repo rescan` saved into its repository stayed `manifest_pending` in the
  catalog database, so after a restart of the server its restore point and repository showed it as missing again.
- A vSphere or Hyper-V backup, a synthetic full or a backup copy whose manifest the repository did not take completed
  with no warning, though its restore point was marked `manifest_pending`; the session now warns `manifest_pending`
  with the repository's reason and the VM, as a Proxmox VE backup did.
- A restore request with `connect_nics: null` left the restored VM's network adapters disconnected, although the API
  says null connects them; it now connects them, as when the field is left out. A vSphere in-place restore with
  `connect_nics: false` no longer leaves the VM's adapters disconnected: as on Hyper-V and Proxmox VE, an in-place
  restore puts them back as the restore point records them.
- `GET /api/v1/backups` and `GET /api/v1/backups/{id}` reported `manifest_pending` false for every restore point, also
  for one whose manifest its repository did not take, so the web UI marked none of them, in the restore wizard either.
  They now give `manifest_pending` and `manifest_error` as the repository's `pending_manifests` counts them.
- `abr repo info` and `abr repo list` of an SMB repository the server mounts itself waited for each mount attempt the
  server made while the SMB server did not answer, up to 90 s, and the CLI timed out after 30 s. They now answer at
  once with the last reason and that an attempt to mount it is in progress.
- A Proxmox VE backup or restore whose node cannot open an SMB repository with a host account names the cause after
  the node's mount error, as Hyper-V does: a host account password the file server refuses, with `abr repo edit
  --host-password`, or a share the account may not open.
- The live bytes read of a Proxmox VE full backup (`processed_bytes`) counted each disk's capacity while it was read
  and dropped to the bytes vzdump read when the disk ended, so it went back at every disk and a rate computed from it
  went negative. A disk being read in full now counts against the data its storage says the volume holds (the
  storage content's `used`, as a qcow2 file tells it). Where the storage does not tell it, as LVM-thin does not, the
  disk counts with what the backup has stored of it so far in a local or SMB repository, and with the bytes vzdump
  read once it is done; its size, which the completed session could end far below, no longer counts. The counter never
  goes back while the backup runs. The completed session still counts what vzdump read.
- A synthetic full's session log numbered the disks it merged ("Merging disk 2/2 failed: ...") without naming them,
  while a full and an incremental name each disk. Each merge line now names the disk as the VM does (scsi0, Hard disk
  1, a Hyper-V slot), or by its backup name: "Merging disk 2/2 (scsi1)", "Merging disk 2/2 (scsi1) failed: ...".
- A Proxmox VE setup (`abr inventory add`, or `abr inventory edit --password`) that reached the nodes and failed on one
  of them, as when apt could not install abr-pve-backup because dpkg's lock was held, answered 422
  `inventory_unreachable` with `details.service` `ssh` and port 22, as for a node SSH cannot reach. It now answers 422
  `inventory_setup_failed` with the node (`details.node`), what failed there (`details.failure`: `package_install` or
  `package_missing`) and apt's cause (`details.apt`: `lock`, `repositories`, `outdated`, `missing` or `other`), and no
  service or port. The message is unchanged. A node that cannot be reached, refuses a key or has a closed port is still
  `inventory_unreachable`.
- User passwords were stored as a plain SHA-256 of the name and the password, without a salt, so a copy of the catalog
  let anyone test guesses at the speed of a plain hash. They are now stored as PBKDF2-HMAC-SHA256 with 600,000
  iterations and a random salt per user; a password stored the old way still signs in and is stored the new way at
  that sign-in. An older version cannot check the new hashes.
- A Proxmox VE node helper in `/etc/pve` of another build than the abr-pve-backup package on the node, as a newer one
  that another appliance put there and that stays, was used by backups and restores without any notice. A backup or a
  restore now warns of it in its session before the run (code `helper_mismatch`), with the helper's version and the
  package's, and goes on with the helper as it is; a setup writes the warning to the server's log.
- When one disk of a Proxmox VE VM failed, the backup's error named every disk not yet backed up as failed with that
  disk's cause, also disks whose backup had not started, and the session had no warning. With abr-pve-backup 1.0.23 the
  error names only the disks that failed themselves, and each disk stopped or not started because of them is a warning
  of the session that names the disk that failed. An error that names one disk no longer repeats its cause from the PVE
  task log ("; the task log says: drive-scsi0: ...").
- A Proxmox VE backup that waited for the node's vzdump lock failed with "the secrets of run ... are not on offer" when
  the backup server was restarted, upgraded or killed in that wait, although the session followed its task again. The
  node helper of abr-pve-backup 1.0.22 keeps the run's secrets while the task runs, also without the server, so the task
  finds them once it gets the lock, and the session registers its restore point.
- A Proxmox VE restore onto a bridge on which AltaStor's PVE user had no `SDN.Use` was refused saying the node did not
  have the bridge, or, after a rescan, that the network was not in the inventory: PVE hides such a bridge from the
  user. The refusal now names the missing `SDN.Use`, the user and the bridge's ACL path.
- Proxmox VE discovery left a VM's CD-ROM drives and unused volumes out of its record, so `abr inventory list-vms`
  did not show that a VM had an unused volume, whose data no backup holds. `proxmox.cdrom_drives` (with the ISO or
  `none`) and `proxmox.unused_volumes` (with the storage and size) now list them, each marked as not backed up. The
  size needs the new `VM.Config.Disk` privilege, which an inventory set up before gets with `abr inventory edit
  --password`.
- `abr backup delete` of a chain in an S3 repository that refused to delete its data (an access key the storage no
  longer knows, a wrong secret key, a key without s3:DeleteObject, or a storage that did not answer) exited 0, removed
  the chain from the catalog and said its files lay outside the repository, while every object stayed in the bucket.
  The delete now fails naming what the storage refused, as `abr repo verify` does, and keeps the restore points in the
  catalog marked for deletion: the server tries again every `BACKUPSERVER_DELETE_RETRY_SECONDS`, and running the
  delete again once the storage accepts removes them at once.
- A Proxmox VE backup or restore from an S3 repository whose access key the storage refused (disabled, deleted or
  rotated there) failed saying the node could not reach the repository, advised creating the bucket, and asked to
  remove by hand what the run had written, which was nothing. The session now names what the storage refused, as
  `abr repo verify` does, with `abr repo edit` for a changed key, and gives no clean-up advice for a run that did not
  start.
- A Proxmox VE restore as a new VM under the name of a VM made after the inventory's last rescan completed and left
  two VMs of that name, while after a rescan the same restore was refused. `abr restore start` now asks the cluster's
  nodes and is refused with 409 `target_vm_exists` either way, and the session asks again before it makes the VM and
  fails, naming the VMID and node of the VM that has the name, which stays as it is.
- `abr job edit --inventory` without `--vm` moved a backup job to another inventory and kept the VM IDs of the old one,
  so every run failed saying the VM was no longer in the inventory. The job's VMs are now found by name in the new
  inventory, and the edit is refused with `vm_not_in_inventory`, naming the VMs, when one is not there.
- A Proxmox VE backup of a VM on a cluster did not name the cluster: its session log named the node only and the restore
  point's `vm.cluster` was null. The session names the node "of cluster <name>", and the manifest keeps the cluster's
  name; a standalone node has none.
- A Proxmox VE backup into an S3 repository with Object Lock did not say in its session log that the lock holds it. It
  now names the lock mode, the days and the date before which the point cannot be deleted, in the session log and the
  server log, as a Hyper-V backup does.
- A request the server refused up front, such as a Proxmox VE node refusing the root password at `abr inventory add` or
  an in-place restore refused for room, left only "result=failed" in the server log. The audit line of a denied or
  failed request now ends with its HTTP status and cause as the CLI got them, credentials masked, at WARNING (a failed
  read stays INFO). A refused SSH login reads "refused this password (Authentication failed)".
- `abr restore start` could not leave a restored VM's network adapters disconnected, though the API can
  (`connect_nics: false`). `--disconnect-nics` does so for a restore as a new VM on vSphere, Hyper-V and Proxmox VE, for a
  copy restored beside a source VM that still runs.
- An ESXi host that a vCenter keeps outside any cluster was registered by `abr inventory add` beside its registered
  vCenter, so its VMs were listed twice, and refused with a message about clusters when that vCenter was not
  registered. A host that a vCenter manages is now refused either way, naming the vCenter to go through, with
  `esx_host_managed_by_vcenter` (`esx_host_in_cluster` when that vCenter answers that the host is in a cluster);
  `inventory add --bypass-vcenter` registers it directly for use while that vCenter is down, with a warning to remove
  the inventory once it is back.
- A Proxmox VE restore checked the free room of its storages by the last inventory scan, so an in-place restore onto a
  storage that had filled up since was accepted, stopped the VM, and failed after PVE had removed its disks. The room is
  now also read from the node, where the VM runs now, when the restore starts and again before the VM is stopped or
  created, and a restore whose disks cannot fit on a thick LVM storage even after the VM's own volumes are removed is
  refused.
- A first setup of a Proxmox VE cluster that failed, for example because apt could not install the package on the
  second node, left the abr-pve-backup package on the nodes it reached, with its dependencies, although the key, the
  token, the user and the role were taken back. The setup now removes the package it installed from nodes that had none,
  through the node helper's new `remove-package`, together with the user, the role, the storage and the helper it made,
  and names in the error what it could not remove, each with its command. A helper from a package older than 1.0.19
  does not know `remove-package`: the package stays and the error says how to remove it.
- A Proxmox VE backup to S3 whose node lost the endpoint while it wrote reported only a failed abort of a multipart
  upload and asked to delete a partial backup by hand, although nothing of the run stayed in the bucket. The failure now
  names the node, the S3 endpoint, the bucket and the disks, drops that advice, and names a partial backup only when
  one stays or the server could not check, with the command that removes it, or as kept by Object Lock until its
  retention expires.
- `abr inventory list-vms` and the inventory tree showed a Proxmox VE VM's disks but not its firmware, machine type,
  network adapters (model, MAC, bridge, VLAN), guest agent setting, tags, pool or HA state. They are listed now; the
  pool needs the new `Pool.Audit` privilege, which an inventory set up before gets with `abr inventory edit --password`.
- A restore point registered by `abr repo rebuild` from a repository copied to another S3 prefix, bucket or path kept the
  original repository and chain in its details, and a restore read its disks under the original prefix and failed,
  although verify said the chain was valid. A rebuild now has the point name the repository and chain it is in, and
  restores of every platform read its disks where the session lies now, also for points rebuilt before, whose details
  keep the names they had.
- Adding or setting up a Proxmox VE cluster whose API port did not answer, or answered as another service, wrote the
  node helper and the SSH key and went through the packages and the storage before it failed on the API. The setup now
  asks the Proxmox VE API at the address it was given before it signs in over SSH or changes anything, so a closed API
  port is named even beside a wrong root password, and the refusal lists each port that did not answer, SSH and the API
  both when neither does.
- After a start on an empty catalog had shared the Initial Repo's folder under a new name, the catalog brought back
  could not get its own share of that folder back: every start was refused because the folder was already shared, and
  said it would try again. The server now removes a share of the folder that no repository of its catalog records,
  with its account, before it puts its own share back.
- When the server was killed or crashed during a Hyper-V backup, abr-vhdx-tool went on writing on the host, the
  restarted server tried once to remove the session's files while the tool still held them, and the whole copied disk
  stayed in the repository with no restore point, while the session said its partial output was discarded. The
  restarted server now ends that tool run on the inventory's nodes, removes the session folder with retries, says
  that the output is being removed until it is gone, and names the folder it still cannot remove, which the next
  backup of the job then removes.
- When the ESXi host of a vSphere backup stopped answering, the backup failed, but its session ran on for about 20 more
  minutes while each cleanup call to the lost host waited out the network's own limits, still saying it waited for the
  connection. The server now gives a vSphere host 10 s to accept a connection and 30 s to acknowledge what it was sent
  (`BACKUPSERVER_VSPHERE_CONNECT_SECONDS`, `BACKUPSERVER_VSPHERE_UNANSWERED_SECONDS`), so the session ends failed
  within about two minutes, and from the failure on it says why the backup failed and that it is cleaning up. The
  warning about a relocation block left on a standalone ESXi host names it an ESXi host, not a vCenter.
- In a Hyper-V failover cluster, the restore context listed a volume each node has of its own (C:, F:) once, as one
  datastore of all nodes with one node's free space, so a nearly full volume of the chosen node could be shown as
  free and a restore to it failed only on the host. Such a volume is now a datastore of each node, with its own free
  space and an ID naming the node; the volume the nodes share stays one datastore. The same holds for a storage each
  Proxmox VE node has of its own. A datastore given by name or by its former ID is the one of the target host. A
  Hyper-V node's volumes are read as the node mounts them: the cluster-wide volume list also holds the other nodes'
  disks under the same letters, which gave one node another node's free space and capacity.
- Ctrl+C on a running `abr` command printed a Python traceback. It now prints one line saying what was stopped: a
  download says it wrote nothing or that its output is incomplete, a command following a session names it and how to
  stop it on the server. The exit status stays that of SIGINT (130).
- A backup through a standalone ESXi host whose VM was deleted while it ran failed with "failed to open disk ...
  Unknown error" and did not say why, since the host refuses the event query vCenter answers. The server now reads
  the host's events another way and says that the VM was powered off and deleted or removed from the inventory on
  that host, by whom and when; when the host keeps no such events, it still says the VM is gone.
- `GET /api/v1/sessions?type=` refused `config-backup` and `inventory-backup` with 422 invalid_argument, although the
  runs of those jobs have these types. It takes the type of every job now.
- An SMB repository whose folder an admin shares by hand keeps the group's write for the hosts, which abr-vmdk-tool
  refused: its configuration backups, `abr repo rescan` and the rebuild failed. The server now tells the tool that the
  group may write into that folder (`--group-write`, from abr-disk-tools with that option), and warns of it only when
  others may reach it. The folders of the backups in it, and other repositories, are as before.
- A vSphere backup counted the whole disk capacity as read, though a thin or thick disk only had its data read, and
  a vSphere restore counted the whole capacity as written. A backup now counts what abr-vmdk-tool read, and its live
  counter follows the data CBT says the disk holds; a restore counts the data its backups hold, and from S3 what it
  downloads. A Proxmox VE restore now records its read and written bytes too.
- An ESXi host that belongs to a vCenter cluster was registered on its own by `abr inventory add`, and `inventory
  test` passed it, since the host's own connection never shows its cluster. The server now asks the vCenter that
  manages the host, and refuses a clustered host with `esx_host_in_cluster` naming the cluster. A backup through such
  an inventory added earlier is refused before its snapshot when the host is in a cluster.
- A local repository whose folder let others in, such as one made with mode 755, took backups and passed `abr repo
  verify`, but refused its configuration backup, and `abr repo rescan` showed it with nothing to import. `repo add`,
  `repo edit`, `repo verify` and `repo rescan` now narrow such a folder to 750, what abr-vmdk-tool opens, and say so,
  and a configuration backup goes into a folder of its own whatever the mode. A folder the server may not change is
  warned of, and a folder an admin shares over SMB by hand keeps the group's write, with that warning. When the sessions
  of a repository cannot be listed, `repo rescan` says why, in `warnings`.
- A server that could not start, such as one whose MongoDB did not answer in time, exited with status 0 under the
  uvicorn of Debian, so systemd did not start it again.
- A MongoDB outage longer than the session lifetime signed every user out, and the CLI reported "not authenticated".
  A session is now renewed although the catalog cannot be written.
- vSphere inventories and manifests record `capacity_bytes`, the exact size of each disk, next to `capacity_gb`, as
  Hyper-V and Proxmox VE already do. A restore creates each disk at that size, not at the size rounded to two decimals
  of a GB, which could be up to 5 MB short, and a disk grown by less than the rounding now starts a new full backup.
  Records without `capacity_bytes` are compared at the two decimals they have, and restored at the size their disk
  backups hold: a disk whose size rounded down could not be restored, its backup holding more sectors than the disk
  created for it.
- A Proxmox VE backup or setup that could not install abr-pve-backup on a node reported only apt's last line, such as
  "Unable to fetch some archives, maybe run apt-get update", and always added that the node must reach its Debian
  repositories. It now says what went wrong: the node could not reach its package repositories, with each download
  that failed, its address and apt's reason; its package lists are out of date; another process held dpkg's lock,
  named; or its repositories do not offer a dependency, named. The repositories are mentioned only when they are the
  cause, and any other failure keeps every error of apt and dpkg.
- `doc/ProxmoxBackup.md` named no way to remove AltaStor from a Proxmox VE cluster. It now tells how to remove the
  inventory, the abr-pve-backup package, whose removal takes the "abr" storage out of the cluster's configuration with
  the last node that has the package (abr-pve-backup 1.0.17), and the user, the role and the node helper.
- A Proxmox VE backup into a repository its node could not reach, such as an SMB share or S3 endpoint blocked on the
  node's network, started vzdump, froze the guest and made fleecing images before it failed, and left a failed backup
  task in PVE; a restore stopped the VM it replaced, or created a new one, before it failed. The node now opens the
  repository first, through the node helper's `check-repository` (abr-pve-backup 1.0.16), and the session fails before
  anything changes, with the reason the node got, such as `Node pve1 cannot reach repository NAS: mounting
  //nas/backup failed: mount error(115): ...`.
- `abr inventory remove` printed only the removed inventory and dropped the server's warnings, such as the API token
  and SSH key of a Proxmox VE inventory that no node of its cluster let AltaStor remove; it now prints each warning as
  a "Warning:" line on standard error, naming what to remove by hand.
- A Proxmox VE backup that lost its SMB repository while writing failed with "writing '/run/abr/mnt/...' failed when
  it was closed: Resource temporarily unavailable", naming neither the share nor that it was lost; it now says that the
  node lost the repository share, names the share and the disks, and keeps the tool's error after it.
- A Proxmox VE restore to a storage that is not active on the node was refused as "does not have enough free space
  ... 0.00 GiB free"; it is now refused as not active on that node, naming the storage.
- `abr inventory add` and `abr inventory edit --password` of a Proxmox VE inventory refused for a node whose SSH port
  could not be reached answered with the API port in `details.port`; the details now give the service that failed,
  `ssh` or `api`, and its own port.
- A Proxmox VE rescan right after a VM was stopped or started kept its former power state in
  `abr inventory list-vms`, since PVE's cluster status lags by a few seconds; it now comes from the VM's own status,
  as backups and restores read it, and the guest agent of a VM that no longer runs is not asked for its address.
- A Proxmox VE rescan right after a VM was made a template recorded it as an ordinary VM, so `proxmox.template` of
  `GET /api/v1/inventories/vms/tree` was false and the Web UI did not mark it: PVE's cluster status lags here
  too. The template mark now comes from the VM's configuration, as its disks do.
- A verify of a repository saved the manifests it had not taken, but `POST /api/v1/repositories/{id}/verify` did not say
  so, and `abr repo verify` printed nothing about them; the answer now has `pending_manifests` and `migrated_manifests`,
  as a rescan's does.
- A run of a config-backup job that a repository refused ended as a success, in the job's last run and the session's
  `warnings` alike; the session now carries a `config_backup_failed` warning for each repository that did not take it.
- The first line of a restore session's log said "In-place recovery of" or "Out-of-place recovery of" the VM; it now says
  "restore", as the Web UI and the CLI do.
- `abr job create-replication` accepted a Proxmox VE backup job as the source, and every run of the job then failed
  "Replication to a proxmox-ve environment is not supported"; the job is now refused when it is made, as the Web UI
  refuses it.
- `abr inventory edit --password` of a Proxmox VE inventory exited 0 when the setup could not reach a node, showing
  only an unavailable status, and could leave the inventory with an API token the setup had already replaced; it now
  fails with the node and its error and leaves the inventory as it was, replacing the token only after every online
  node and the cluster's API have answered. A node whose sshd drops the connection for a while after failed logins
  (OpenSSH 10 `PerSourcePenalties`) is tried again for about a minute, so the repair after a removed key goes through.
- A restore to an inventory found unavailable was refused with "Target inventory is not reachable" alone; the refusal
  now gives the reason the inventory recorded, in its message and in `error.details.error`. For Proxmox VE that names
  the API token or the SSH key the cluster refused, with the fix: set the cluster up again with
  `abr inventory edit --password`. A refused token, and a refused key found by `abr inventory test`, did not say so.
- Retention and the deletion of part of a backup chain left the job and VM folders they emptied in a local or SMB
  repository; they now remove them, as deleting a whole chain already did.
- `abr repo share protect off`, `abr repo share del` and removing the package left the sessions written while the
  share was protected 770 and their files 660, so verify and restore refused them; they are now left 0750 and 0640.
- Removing a repository's host account (`abr repo edit --no-host-user`), `abr repo share protect off` and
  `abr repo share del` left its restore points shown as locked; they no longer show a lock state, and a host account
  given again locks every session again for it.
- `abr restore files size --seconds 0` left the limit out of the request and counted with the default one; it is now
  refused as `find --seconds 0` is.
- `abr restore files get --file` onto an existing file without `--force` used up one of the user's download links
  before it refused; it now refuses before it asks for a link.
- A Proxmox VE rescan kept a VM's former CPU count and memory in `abr inventory list-vms` when they were changed just
  before it, since PVE's cluster status lags by a few seconds; they now come from the VM's configuration.
- A Proxmox VE in-place restore asked for twice its disks' size free on their storage, as if the VM kept its disks
  during the restore; PVE removes them first, so the restore now needs room for them once.
- Retention could delete the expired restore points of a chain a restore was reading, and the restore lost its data
  midway.
  Retention now skips a chain while a restore session is queued or running for one of its points, and says so in its
  report; `abr backup delete` refuses such a chain with `409 backup_chain_in_use`, as it does during a replication.
- A synthetic full or a backup copy of a chain in which a disk was backed up in full within an incremental, such as a
  vCenter disk that was resized or had no CBT baseline, merged that disk's backups from before its full one, which a
  merge refuses.
  Each disk's chain now starts at its newest full backup, and a backup copy stores such a disk whole.
- A synthetic full of a chain in which a disk was added to or removed from the VM, such as a Proxmox VE VM given a new
  disk between two incrementals, was refused (`chain_cannot_be_merged`) until the next active full, scheduled ones
  included. It now holds the disks of the newest restore point, each merged from its own newest full, and leaves out a
  disk the VM no longer has; a backup copy of such a chain no longer copies the removed disk either.
- A Proxmox VE restore whose PVE task was killed outright left its kernel NBD device attached to an nbdkit that was
  gone, and the new VM locked `create`, which the session asked to remove by hand.
  The node helper now releases the devices of such a run and unlocks its VM, which the session then removes, and a
  device it cannot release is named with the command that does.
  Needs abr-pve-backup 1.0.9.
- A Proxmox VE backup whose vzdump task was killed after it allocated its fleecing images and before it recorded them
  in the VM's config made every later backup of the VM fail with `lvcreate ... vm-<vmid>-fleece-0 ... already exists`,
  also after the documented unlock and restart, and so did the first backup of a new VM that got the same VMID
  The run file now names the fleecing storage, and the provider frees the VM's images there that the VM's
  config neither records nor uses before vzdump allocates its own.
  Needs abr-pve-backup 1.0.13.
- A Proxmox VE backup stopped from AltaStor left its VM locked `backup` with its fleecing images, and the guest's file
  systems frozen when the stop came during the guest agent's freeze, so that every later backup of the VM failed with
  "VM is locked (backup)". PVE stops a task with SIGTERM and SIGKILL 5 s later, and vzdump takes the SIGTERM
  during a freeze for a failed freeze and goes on until the SIGKILL ends it before its clean-up.
  A stop now goes to the provider through the node helper, and the provider fails the backup at its next step, so that
  vzdump's own error path thaws the guest, removes the snapshot access and the fleecing images and unlocks the VM.
  The PVE task is stopped only while vzdump waits for its global lock, when the helper cannot pass the stop on, or when
  the provider has not ended the task 5 minutes after the stop, and never while the guest freezes.
  After a vzdump task that ended killed all the same, also by `kill -9` or a stop from the PVE web interface, the node
  helper repairs what it left on the VM: snapshot access, fleecing images, frozen guest, a VM started for the backup,
  and the lock; the session log says what it did, and the session names what stays with the command that clears it.
  Needs abr-pve-backup 1.0.14.
- A Proxmox VE backup in progress gave no `processed_bytes` or `transferred_bytes` until it ended.
  Its session now says what it has read and stored so far, as a VMware or Hyper-V one does: a disk in a full backup
  counts its percent of its size, a disk that is done the bytes the provider reported for it, and what is stored is
  measured in the session's folder when the backup server sees it (a local or SMB repository), every few seconds.
- The inventory tree had no `ip_address` for a Proxmox VE VM and no `cpu_model` for its node.
  A rescan now asks the QEMU guest agent of each running VM that turns it on for its address, and reads each node's
  CPU model. The agent needs the new privilege `VM.GuestAgent.Audit` of role `AltaStorBackup`: an inventory set up
  before shows no addresses until `abr inventory edit --password` sets the cluster up again.
- The "Backup job failed" message of a run whose failed VMs the job retries came about half an hour after the first
  failure, after the last attempt (3 more, 10 minutes apart, by default), and said nothing of the attempts, so it looked
  lost. It still comes once, after the last attempt, so a VM a retry backs up sends no failure; it now says
  how many attempts each VM had and that the job retries, and `doc/Notifications.md` says when it comes.
- A backup that failed before it started on something another attempt cannot fix was retried all the same, so a run
  refused for every VM sent its "Backup job failed" message only after the last retry, half an hour later, and a wrong
  password was tried four times. A VM whose hypervisor refused AltaStor's sign-in (vCenter's
  InvalidLogin, a Hyper-V host that rejects the credentials, a PVE API token refused with 401), whose stored password
  the server can no longer read, or whose repository folder refuses the service's writes (permission denied, operation
  not permitted, read-only) is no longer retried (`failure_kind` `refused`). Its run ends at once, and the message names
  such a VM "not retried" and says to fix the cause and run the job again.
- `GET /inventories/vms/tree` did not tell a Proxmox VE VM with a disk marked `backup=0`, a physical disk passed through
  by its path, or a template from an ordinary one, so neither the console nor a script could say what a job would leave
  out. A Proxmox VE VM node now carries `proxmox`: `template`, and per disk its storage, volume or device path,
  format, size, `backup` (false for a disk vzdump leaves out) and `passthrough`.
- A certificate that could not be parsed was refused with the cryptography library's own words in the message ("error
  parsing asn1 value: ParseError { kind: UnexpectedTag ... }", or a link to its FAQ), which the console showed under the
  Certificate field. `certificate_invalid` now says that the text between the BEGIN CERTIFICATE and END CERTIFICATE
  lines is not a valid certificate and to paste the file whole and unchanged; the library's reason goes to the server
  log.

## v26.11 (2026-11-27)

This release backs up and recovers Hyper-V VMs, copies restore points with backup copy jobs and keeps replica VMs up to
date with replication jobs.
VMware VMs are reached through the VDDK, with VMware's library or LibreVDDK, or over the vSphere SOAP API.
Users hold roles, what they do is audited, they may sign in with a second factor, and the server notifies them by
e-mail, Telegram, Slack, Discord or ntfy.

### Added

- VMware VMs are backed up and restored through the VDDK or over the vSphere SOAP API, chosen server-wide, per
  hypervisor and per backup job.
  `GET`/`PUT /api/v1/system/vsphere` (`api`, `vddk_library`, `apply_to_existing_hypervisors`) and
  `abr settings vsphere show|set`; `api` (vddk, soap or inherit; `transport` is its earlier name and still works) and
  `vddk_library` on `POST`/`PATCH /api/v1/inventories`; `--api`, `--vddk-lib`, `--reset-api` and `--reset-vddk-lib` on
  `abr inventory add|edit`; `--transport vddk|soap|inventory` on `abr job create|edit`.
  Restores and replications use the API of their target inventory, and an API the server cannot use is refused with the
  reason when it is chosen and when a session starts.
  Over SOAP a restore creates each disk new and thin from its whole chain in one run, a disk restore into an existing VM
  needs the VM powered off, and a backup needs vCenter: a standalone ESXi host is refused with the advice to use the
  VDDK.
  Each session records the API, the library, the file it resolves to and where each came from; session, job and
  inventory info show them.
  abr-vmdk-tool gets exactly one of `ABR_VMDK_TOOL_VDDK_LIB` and `ABR_VMDK_TOOL_VDDK_DIR`, or neither over SOAP,
  whatever the service's own environment has.
- The VDDK library file is chosen the same way, so VMware's VDDK or LibreVDDK, a free drop-in replacement for it, can be
  used.
  A library is `librevddk`, the LibreVDDK library of the `altastor-backup-librevddk` package
  (`/opt/altastor-backup/tools/librevddk/lib64/libvixDiskLib.so`), or the full path of a file the backup service can
  read that exports `VixDiskLib_InitEx`; anything else is refused with the reason (`invalid_vddk_library`).
  Unset, it is `lib64/libvixDiskLib.so` of the VDDK directory (`ABR_VMDK_TOOL_VDDK_DIR`, or the vddk folder next to
  abr-vmdk-tool), or LibreVDDK when that folder holds no VMware VDDK, as on a server upgraded from 26.09 after
  `apt autoremove`; a library chosen by its path or through `ABR_VMDK_TOOL_VDDK_DIR` is never replaced.
  `GET /api/v1/system/vsphere` lists the libraries found on the backup server (`detected_vddk_libraries`), and inventory
  info and `abr settings vsphere show` say why a library cannot be used (`vddk_library_problem`).
  A new server starts on the VDDK with LibreVDDK (`ABR_VSPHERE_API=vddk`, `ABR_VSPHERE_VDDK_LIB=librevddk` in
  defaults.env), and nothing asks for these at setup.
  A server that already has inventories, jobs or backups keeps the VDDK and the library of the VDDK directory, and a
  restart or an upgrade never changes the stored values.
  Needs abr-disk-tools a14e078 or later for a library file.
- Two-factor sign-in with an authenticator app such as Google Authenticator or Microsoft Authenticator (TOTP, RFC 6238),
  optional and per user, set up and managed in the Web UI.
  `POST /api/v1/auth/totp/setup|enable|disable` and `POST /api/v1/auth/totp/recovery-codes`; `totp_code` or
  `recovery_code` on `POST /api/v1/auth/login`, which answers `401 totp_required` without either.
  Setting it up again keeps the current secret working until the new one is confirmed, then replaces it.
  Ten one-time recovery codes, made again on request, which invalidates the earlier ones.
  A code is accepted `ABR_TOTP_VALID_WINDOW` 30-second steps either side of the server's time (1 by default) and only
  once; an expired or used one is refused with its own error.
  `abr auth login` asks for the code at a prompt that does not echo it and exits with code 5 when it is refused;
  recovery codes are for the Web UI only.
  An Administrator resets a user who lost their phone with `totp_reset` on `PATCH /api/v1/users/{id}`.
  Secrets are encrypted with the credential key and move with a catalog export; secrets, codes and recovery codes reach
  no log.
  New self-service functions `auth.totp_setup`, `auth.totp_enable`, `auth.totp_disable` and `auth.totp_recovery_codes`,
  new settings `ABR_TOTP_ISSUER` and `ABR_TOTP_VALID_WINDOW`, and new Python dependencies `pyotp` and `qrcode`.
  See `doc/TwoFactorSignIn.md`.
- Role-based access control.
  Every user holds one of five built-in roles (Administrator, Backup Administrator, Backup Operator, Restore Operator,
  Auditor), and every API operation and `abr` command runs one product function (`job.start`, `backup.delete`, ...) that
  the server checks against the user's role before it runs, for the Web UI, the CLI, `--output json` automation and the
  API alike.
  A denied request answers `403 permission_denied` with the function ID and role, and the CLI exits with code 7.
  The last enabled Administrator cannot be demoted, disabled or deleted.
  `abr user edit`, `abr user info`, `abr role list|info|functions`, `abr auth whoami`, `PATCH /api/v1/users/{id}`,
  `GET /api/v1/roles`, `GET /api/v1/functions` and `GET /api/v1/auth/me`.
  See `doc/RBAC.md`.
- Custom roles.
  An Administrator creates, clones (from a built-in or custom role), changes and deletes roles that allow an explicit
  list of functions, and gives them to users like the built-in ones; a change applies to the role's users on their next
  request.
  Nobody can grant, assign or take over more than their own role allows, nor change their own role, a built-in role
  can't be changed and a role users hold can't be deleted.
  `abr role create|clone|edit|delete`, `POST /api/v1/roles`, `PATCH|DELETE /api/v1/roles/{id}`, functions `role.create`,
  `role.edit`, `role.delete`.
- An audit log of every command and every user or role change, from every interface: time (UTC), user, the role they
  held, function, target, result (allowed, denied or failed) and the session the command started, with credentials
  masked.
  `abr audit list` and `GET /api/v1/audit`.
  The runs the server starts on its own (schedules, copies after a backup, replications after their source, scheduled
  verifies) are recorded as user `system` with interface `scheduler`, naming the trigger and the sessions.
- Hyper-V backup and recovery: full and incremental (resilient change tracking) backups of Hyper-V VMs, standalone or
  clustered, from application-consistent recovery checkpoints with a crash-consistent fallback, kept as reference points
  between backups; synthetic fulls and retention as for VMware; in-place and out-of-place recovery with target host,
  storage and virtual switch mapping.
  Disks are moved by abr-vhdx-tool (built in the `abr-disk-tools` repository) on the Hyper-V host, which the appliance
  deploys there (`ALTASTOR_VHDX_TOOL_PATH`, `ALTASTOR_HYPERV_TOOL_PATH`).
  The appliance reaches the hosts over WinRM, by HTTPS on port 5986 unless `--protocol http` is given to
  `abr inventory add|edit`.
  Hyper-V jobs need a repository the hosts can reach (S3, SMB or a shared local repository), and a job on another one is
  refused when it is created or edited (`hyperv_repository_unreachable`).
  A backup or restore rides out a short loss of the WinRM connection, the repository share or the S3 storage
  (`ALTASTOR_HYPERV_RECONNECT_SECONDS`, `ALTASTOR_HYPERV_STORAGE_ATTEMPTS`), and a disk that changed size makes the run
  a full backup.
  A VM restored in place is set back to the configuration of its restore point, network adapters included.
  See `doc/HyperVBackup.md`.
- SMB repositories (`abr repo add --type smb`): a share Hyper-V hosts reach, with the account the hosts open it with.
  Added without `--path`, it is a share the server mounts itself at `/run/altastor-backup-mounts/<id>`, through a root
  mounts broker that systemd starts per request (SMB 3.1.1 with encryption, the password never on a command line);
  `--username` and `--password` are required, and a share that does not mount is refused with the reason
  (`share_mount_failed`).
  With `--path` it is a share mounted by hand, which must be a mount of that share whose folders have mode 0750 or
  stricter (`repository_folder_mode`).
  A share that is not mounted makes the repository unavailable and nothing runs on it, and
  `POST /api/v1/repositories/test-smb` checks either kind without adding it.
  A new share, account or password is opened from a Hyper-V host before it is saved, and every Hyper-V backup writes a
  test file through the share before its checkpoint.
  They take over the SMB share local repositories used to carry; such local repositories become SMB repositories when
  the server starts or a catalog holding them is imported, and a local repository no longer takes `--server` or
  `--share`.
- Local repositories shared over SMB, so Hyper-V hosts can back up into them: `abr repo share show|add|del|check`,
  `GET /api/v1/repositories/shares`, `POST`/`DELETE /api/v1/repositories/{id}/share` and `POST .../share/check`.
  Each share is hidden and open only to an account of its own, whose password is stored encrypted.
  Samba is changed by a root shares broker that systemd starts per request, with no sudo rule; the shares live in
  `/etc/altastor-backup/samba-shares.conf` behind one include line in `smb.conf`, which the server puts back when it is
  lost.
  Removing the package closes the shares, and the next start of the server brings them back.
  A share is shown and checked by the address Hyper-V hosts are given for it, or by the name in
  `ABR_SHARES_SERVER_NAME`.
  A failed check names its cause (`409 repository_share_check_failed`), and a folder whose name holds `%`, which Samba
  reads as a macro, is not shared.
- Backup copy jobs copy the restore points of backup jobs or repositories into another repository:
  `abr job create-backup-copy` and `POST /api/v1/jobs/backup-copy`, changed with `abr job edit`.
  A periodic copy runs on a schedule, by hand or after another job (`--run-after-job`), an immediate one after each new
  restore point (`--mode immediate`); each VM has its own chain in the destination, with its own retention, Object Lock
  and key.
  VMware and Hyper-V restore points are copied between local, SMB and S3 repositories in any direction.
  A copy job can copy the restore points of another one, but never its own, also not through other jobs
  (`backup_copy_cycle`).
  A copy window (`--copy-window 'mon,tue 22:00-06:00'`) holds copies while it is closed and stops a running copy when it
  closes or is changed to leave the time outside it; the copy is queued again for the next opening.
  A synthetic full continues the copied chain, a VM that several source jobs back up is copied from one of them by a
  stated rule, and a job or repository a copy job reads cannot be deleted (`backup_copy_source_in_use`).
  Their sessions have the type `backup-copy` (`GET /api/v1/sessions?type=backup-copy`), and `abr restore list --job`
  lists the restore points of one job.
- Replication jobs keep a powered-off replica VM up to date from the restore points of a backup job:
  `abr job create-replication` and `POST /api/v1/jobs/replication`, with the target inventory, host, datastore, network
  mapping, replica name and an optional first restore point.
  A replication runs on a schedule, by hand or after its source backup, and its job is deleted with or without its
  replica.
  The first run restores the replica from backup data only; later runs write the new restore points under a snapshot or
  checkpoint of the job's own, or rebuild the disks after a new full, a disk change or a new encryption key.
  A replica that was powered on, holds a snapshot the job did not take or other disks is refused on that run and every
  later one; temporary errors are retried in the same session, and a stopped run puts the replica back.
  VMware with vCenter or a standalone ESXi host and Hyper-V, from local, SMB and S3 repositories.
- Backups verified on a job schedule: `--verify-schedule` and the `--verify-*` options of backup and backup copy jobs.
  Each run reads the newest restore point of every chain with every point it builds on back to its full, and every
  `--verify-whole-chain-every`-th run (4 by default) whole chains.
  A point whose data a verify finds damaged is marked corrupt with every point that builds on it, by
  `abr backup verify`, `abr repo verify`, the verify schedule and a synthetic full that reads damaged data; an intact
  check clears the marks.
  A corrupt point is refused for restore, the job's next run takes an active full (`DamagedChain`), and a chain whose
  newest point is healthy shows as available with its corrupt points counted.
- Backup jobs retry a VM whose backup failed: `--retry-count` (0-20) and `--retry-interval` (0-1440 minutes) on
  `abr job create|edit`.
  A new job retries 3 times, 10 minutes apart; a job from before does not until it is set.
  Each retry is a new session of that VM in the same run, and the run, its notification and job info report the last
  attempt of each VM.
- `abr backup delete` asks first in a terminal, naming the chain, the VM and its restore points; `--yes` skips the
  question and is required without a terminal.
- A recycle bin for deleted backups: `abr settings recycle-bin show|set --keep-days N` (0-365, 0 by default) and
  `GET`/`PUT /api/v1/system/recycle-bin` (function `system.recycle_bin`) keep a deleted chain for N days.
  Its points are listed as deleted with who deleted them, when and their purge date, and nothing restores, copies,
  verifies, replicates or retains them.
  `abr backup undelete` and `POST /api/v1/backups/{id}/undelete` (function `backup.undelete`) bring a chain back;
  deleting it again, or the purge date passing, deletes it for good.
- `--retention-min-fulls N` (0-100) on `abr job create|create-copy|edit`: retention never deletes the N newest full
  backups of a chain, with their incrementals, whatever their age.
  New jobs keep 2, so the first full after a pause longer than `--retention-days` keeps the chain from before the pause;
  jobs from before keep their value, and 0 deletes strictly by age.
- Retention is held back after the server clock jumps forward by more than `BACKUPSERVER_CLOCK_JUMP_HOURS` (24), also
  across a restart, while backups go on with a warning.
  `abr system clock show|confirm`, `GET /api/v1/system/clock` and `POST /api/v1/system/clock/confirm` (function
  `system.clock_confirm`) release it, and `abr system health` reports it.
- Each session and restore point records whether the backup is application-consistent or crash-consistent, and why
  (`consistency`, `consistency_reason`); a crash-consistent backup of a running VM ends with a warning.
  Job option `--on-quiesce-failure fail|crash-consistent`: `fail`, the VMware default, fails a backup whose guest cannot
  be quiesced, and `crash-consistent`, the Hyper-V default, takes the backup without quiescing.
- A VMware restore puts each disk back on the controller type, bus and slot it was backed up from, and gives the VM the
  boot order of its source; restore points made before keep the earlier layout and the session says so.
- A VMware VM restored in place keeps its VM object, moRef and snapshots: the restored disks are written next to the old
  ones and the VM is switched to them, under a snapshot that puts it back as it was if the restore fails.
  Its folder, MAC addresses, notes, tags, custom attributes, permissions and alarms stay, and its configuration is set
  back to the restore point.
- The inventory shows the IP address a running VM's guest reports, on vCenter and on Hyper-V.
- `abr user edit --new-name` and `--reset-password`, and `name` and `password` in `PATCH /api/v1/users/{id}`: an
  Administrator renames a user, who keeps their password, or gives them a new password, which ends their sessions.
- Hyper-V job option `--guest-consistency`.
- E-mail notifications through the organisation's SMTP server: a central notification service every component hands its
  notifications to, which sends them in the background, retries a delivery that can still succeed (three attempts) and
  records every outcome in a delivery history and the server log.
  STARTTLS, SSL/TLS or plain connections with certificate verification; sign-in with a user name and password, or none.
  Events: job failed, finished with warnings or succeeded (one e-mail per run, listing every VM), restore failed or
  finished, repository running out of space, server clock jump, and an installed HTTPS certificate about to expire.
  Settings are checked as a whole and refused with every problem by field; secrets are stored encrypted and never
  returned.
  A test e-mail reports why it was not sent (connection, TLS, sign-in, sender or recipients refused).
  `abr notification show|set|test|history|events list|events set`, `GET|PUT /api/v1/notifications/email`,
  `POST /api/v1/notifications/email/test`, `GET /api/v1/notifications/email/deliveries`,
  `GET /api/v1/notifications/events`, functions `notification.view`, `notification.edit`, `notification.test`.
  See `doc/Notifications.md`.
- Messaging platforms: Telegram, Slack, Discord and ntfy notifications, sent through Apprise (`/usr/bin/apprise` from
  the Debian package `apprise`, run as a program of its own; the server package needs `apprise (>= 1.9)`).
  Each is added when its settings are first saved and can be removed again (its history stays).
  Telegram: a bot token and up to ten chats, each sent to on its own, so a retry repeats none.
  Slack: an incoming webhook URL, posting as AltaStor.
  Discord: a channel webhook URL, long messages split.
  ntfy: a topic URL on ntfy.sh or a server of one's own, and an access token for a server with access control; failures
  go at high priority.
  Each has its own switch, events, test message and delivery history, with the e-mail's retries and restart handling.
  Secrets are stored encrypted and never returned; they reach Apprise in a private file, never on its command line, and
  Apprise loads no plugins, configuration or cache of its own.
  Apprise is asked whether it can read the settings before a platform is switched on.
  Microsoft Teams is not offered: Debian 13's Apprise 1.9.3 cannot read the workflow URLs Teams gives now.
  `abr notification platforms` and `abr notification telegram|slack|discord|ntfy show|set|test|history|remove`;
  `GET /api/v1/notifications/messaging`, `GET|PUT|DELETE /api/v1/notifications/{platform}`, `POST .../test`,
  `GET .../deliveries`, under `notification.view`, `notification.edit` and `notification.test`.
  `ABR_APPRISE` names another Apprise program.
- Notification events for a failed verify (`backup.verify_failed`) and for privileged actions, off by default:
  `backup.deleted`, `repository.removed`, `user.created`, `user.role_changed` and `repository.immutability_changed`.
  A privileged action is notified from its audit record, naming the user, their role, the interface and address, the
  object and the new role or setting; a refused action sends nothing.
- A web session signs out after a time without activity instead of at a fixed time: every request the user makes moves
  its expiry, and `ABR_WEB_SESSION_LIFETIME_SECONDS` (7200, 0 for none) ends it that long after sign-in whatever the
  activity.
  `POST /api/v1/auth/session/touch` renews it; CLI sessions keep their rules.
- `GET /api/v1/auth/me` reports the session's `expires_at` and `absolute_expires_at`; sent with `X-ABR-Refresh` it
  renews nothing, so the Web UI reads the expiry without moving it.
- `GET /api/v1/system/clock` and `/system/info` report the server's time zone (`timezone`, `utc_offset`).
- `abr job retention [--dry-run]` and `POST /api/v1/jobs/{id}/retention` apply (or preview) a job's retention across all
  of its chains and report, per chain, what was removed, what Object Lock still holds and what could not be removed.
- Per-disk and per-adapter restore placement: `restore start --disk-datastore` and `--nic-network` place a single disk
  or network adapter, which `--datastore-map` and `--network-map` cannot express when everything shares one source.
  Precedence is disk, then source datastore, then whole VM, and free space is checked against where each disk actually
  lands.
- `restore context` also lists disks and network adapters, so the exact names the mapping flags take are discoverable.
- CLI secrets can come from an environment variable (`ABR_PASSWORD`, `ABR_INVENTORY_PASSWORD`, `ABR_REPO_SECRET_KEY`,
  `ABR_ENCRYPTION_KEY`, ...) or an interactive prompt instead of only a command-line flag.
  Without a terminal the CLI reads a secret or a two-factor code once from standard input, with no prompt, and a missing
  password is refused with exit code 2 and how to give it.
- A job reports how its last run went across all of its VMs, and its soonest next run across all of its schedules; the
  incremental schedule keeps its own next-run field.

### Enhanced

- A restore hands a disk's whole chain, the full and its incrementals, to the disk tool in one run (`--source-names`),
  so each block is read and written once; a tool without the option restores one backup at a time.
- Object Lock holds every backup of a chain to the chain's own date (`--retention-till`), so an incremental written
  after midnight UTC is no longer released a day before its full.
  A lock is never shortened, a lock already longer than asked is not reported as failed, and a backup warns when the
  full of its chain stays held shorter than its newer backups.
- A delete that Object Lock holds back is remembered: the points wait for deletion, shown so in `abr backup list` and
  `abr backup info`, and the server removes them once their lock ends (`BACKUPSERVER_DELETE_RETRY_SECONDS`).
- The disks of a VMware VM are consolidated after the backup snapshot is removed when vCenter asks for it
  (`BACKUPSERVER_CONSOLIDATION_SETTLE_SECONDS`), and a consolidation that fails warns (`consolidation_needed`).
- `abr repo rescan` marks the restore points that build on a missing one `chain_broken`, and a restore of one is refused
  at once.
- A restore is refused before it starts when the given `--encryption-key` is not the key of its restore point
  (`409 encryption_key_mismatch`).
  `abr restore start --backup` says why no point of a chain can be restored, and warns when it passes over newer points
  (`newer_points_unavailable`).
- Refusals name what they did not find: the job, host, datastore or network, and the source network, disk or adapter a
  restore point does not carry, with the ones it does carry.
- `--reset-encryption` keeps a job's keys, so its earlier backups still restore without a key typed by hand;
  `abr job edit --set-encryption` takes a new key from `ABR_ENCRYPTION_KEY` or a prompt and rotates to it; a restore
  tries the key its restore point was written with first.
- `abr job edit --schedule none` (`"schedule": null`) takes a job back to manual runs, a schedule detail given without
  `--schedule` changes the regular schedule and keeps its type, `abr job create --disabled` works without a schedule,
  and `abr job create` waits for the inventory's first scan instead of failing after 30 s.
- A certificate installed without its intermediate CA certificates gets a `chain_incomplete` warning; when the server's
  key changes, the CLI accepts a certificate that a CA the machine trusts issued for the host; `tls_bootstrap --renew`
  no longer replaces an administrator's certificate unless `--force` is given.
- The support bundle carries the VDDK and LibreVDDK logs of `/var/log/altastor-backup/vddk` under `logs/vddk/`, with
  secrets redacted.
- The restore points of a chain in `GET /api/v1/backups` carry `copy_source`, as `GET /api/v1/restore/points` does, so a
  client that reads the chains can tell a copy a backup copy job made, and where it was copied from.
- A replication session in `GET /api/v1/sessions` carries `replication`: whether the run created, updated, rebuilt or
  found the replica up to date, the restore point it brought the replica to, the incrementals applied, the target host
  and the replica VM.
- A schedule's `timezone` in the job DTO is the zone it actually runs on: the server's zone for one saved without a zone
  or with an abbreviation of the server's zone, and UTC for a name the server does not know, instead of the stored name.
  The API reference describes it.
- Retention no longer tries to delete a restore point still under S3 Object Lock: it is reported as held, with the older
  points it depends on, instead of as a failure.
  Deleting a chain goes newest point first and stops at the first point the storage keeps, so an older point it depends
  on is not removed from under it, and restore points report when their Object Lock ends.
- A synthetic full records the hypervisor kind of the chain it merged instead of always reporting vCenter.
- A restore point is only offered, and only accepted, for restore to an inventory of the platform it came from.
- Logging: storage operations (with their bucket and path, never keys), Object Lock validation and application, Hyper-V
  connection, authentication and discovery outcomes, per-chain retention results, and a summary of every queued backup
  and restore session.
- A Hyper-V backup checks from the host that it can reach the repository before it takes a checkpoint, so an unreachable
  S3 endpoint, refused keys or a share the host cannot open fail the run without touching the VM.
  A failed abr-vhdx-tool run on the host reports the tool's own reason, not only its last line.
- One detail of a full backup schedule (e.g. `--active-full-time`) can be changed on its own, keeping the stored type
  and the rest of its fields.
- A restore runs against the inventory named by `--target-inventory`, not the one the restore point came from.
- `--network-map` also applies to the adapters `--nic-network` leaves out.
- A VM's independent disks are skipped with a warning instead of failing the whole backup.
- `repo verify` reads every restore point of each chain, not only the newest.
- `repo edit` refuses S3 credentials that cannot set Object Lock on an immutable repository.
- Clearer failures: a repository running out of space during a backup or synthetic full, a VM powered off, deleted,
  unregistered or moved in vCenter while it was backed up, and an ESXi data path that went silent (the backup is stopped
  and says so).
  A disk tool that ends without an error of its own is named with its signal or exit code, with a hint at the
  out-of-memory killer for SIGKILL, and a repository folder it cannot read with the read error instead of a missing
  folder.
- Restore points dated ahead of the server clock are reported together with the points that chain onto them; a job's
  last run ahead of the clock is logged once, marked in `job list` and shown as a warning in `job info`.
- An inventory rescan skips a VM deleted from vCenter mid-read instead of failing the whole rescan.
- The dashboard summary reports real times and recent backup size, and labels sessions by type.

### Changed

- A new local repository is shared over SMB right away, so Hyper-V hosts can back up into it
  (`POST /api/v1/repositories`, `abr repo add`); `"shared": false` (`--no-share`) adds it unshared, and when the share
  cannot be made it is added unshared with the reason in `share_error` and its warnings.
- The repository the server creates at its first start is now the **Initial Repo** (marked `initial`); a catalog that
  still has the Default Repo under that name gets the new one at startup.
  Its Hyper-V switch is gone with `GET`/`POST /api/v1/repositories/default` and `abr repo default`: it is shared like
  any other local repository (`abr repo share`).
- `default` on a repository now marks the default repository, where a new backup job stores unless another is named:
  `PATCH /api/v1/repositories/{id}` with `{"default": true}` or `false`, `abr repo edit --default|--no-default`, and a
  DEFAULT column in `abr repo list`.
  A backup job created without `repo_id` (`abr job create` without `--repository`) stores there, and is refused when no
  repository is the default.
- `abr user add` and `POST /api/v1/users` need a role (`--role`).
  Users from before roles existed become Administrators when the server starts, which is what they could do before.
- Inventory passwords, repository passwords, S3 secret keys and job encryption keys are stored encrypted with the
  credential key, and session tokens as digests.
  Values an earlier version stored in clear are encrypted at the first start, and a key the server cannot decrypt is
  never used.
- The server hands the disk tools their secrets (encryption keys, S3 secret keys, the vCenter password) on standard
  input with `--stdin-keys`, and the Hyper-V hosts as PowerShell secure strings, so none shows on a command line.
  Needs abr-vmdk-tool and abr-vhdx-tool from abr-disk-tools 3ee1dab or later.
- Secret settings are masked in the catalog-restore response.
- User, password and job input is validated strictly, and a boolean field of a request takes only true, false or null.
- A new job encryption key needs at least 12 characters of 3 kinds (lowercase and uppercase letters, digits, symbols)
  and no space at either end, as the Web UI asked; a key a job already has is taken as it is.
- A job description takes any Unicode text on one line; the job name stays Latin.
- A periodic synthetic full runs at most once a day, and a shorter `--synthetic-full-every` is refused
  (`invalid_schedule`).
- An S3 repository whose bucket and prefix equal, contain or lie inside another's on the same endpoint is refused
  (`409 repository_path_overlaps`).
- The CLI refuses an abbreviated option instead of completing it, so `--vm` no longer runs as `--vm-id`.
- `abr inventory edit --secure`, or a new address of an inventory that verifies certificates, is refused before it is
  saved when the endpoint's certificate is not trusted.
- A restored VMware VM is refused a datastore folder that already exists, which the refusal names.
- `abr job start --synthetic` is refused when the job's encryption changed since the VM's last restore point.
- The server and CLI log files start each line with the local time, milliseconds and the zone offset
  (`YYYY-MM-DDTHH:MM:SS.mmm±HH:MM`).
- Object Lock retention up to 36500 days is accepted, as the console promises.
- Network mappings are refused on in-place restore, and an unknown source adapter or network is reported as an invalid
  request.
- `system version` reports the version of the installed server package instead of a constant baked into the source.

### Fixed

- A job with a pending session can no longer be deleted: the refusal now counts the same queued, running and stopping
  sessions as the job's `active_session_count`.
- A server log line keeps its ID from one `GET /api/v1/system/logs` to the next once the log is larger than the 512 KiB
  read window, so a client can tell the lines it has from new ones.

- Cleanup after interrupted runs:
  - a backup killed with the server leaves no snapshot on the VM; the stranded one is removed when the server comes
    back;
  - a restore stopped at the very start destroys its half-made VM;
  - a failed restore destroys only the VM it created, never one merely matching by name;
  - the data mover's relocation block on a VM is lifted when a backup ends abnormally, with retries;
  - a vCenter or Hyper-V backup, backup copy or synthetic full that fails or is stopped before a VM's first restore
    point leaves no empty folder for the VM (or its job) in the repository;
  - a backup stopped right after its snapshot is created removes it, and a snapshot a backup cannot remove is named
    (`snapshot_left`) and removed by the next backup of the VM;
  - a restore point is marked as being deleted before its data is removed, so a crash never leaves it offered for
    restore;
  - a failed or stopped synthetic full removes everything it wrote, its manifest included.
- Schedules:
  - changing a full backup schedule replaces its weekday list instead of merging into the old one;
  - `--days` on a schedule that takes no weekdays is refused instead of silently doing nothing;
  - full backup schedule state flags are honoured on job create, and a job's switch and its schedule stay in step on
    edit;
  - a next run pushed into the future by a wrong clock, or into the past by the repeated DST hour, is corrected;
  - a job in the repeated DST hour runs once on the fall-back night, and the change of the UTC offset is no longer taken
    for a clock that was ahead;
  - `--active-full-days` and `--synthetic-full-days` on a full schedule that takes no weekdays are refused instead of
    ignored;
  - a manual start on a synthetic-full day runs the incremental before the synthetic full, as the scheduled run does;
  - a scheduled run of a VM gone from the inventory gets a failed session that says why, instead of being tried again on
    every poll.
- GFS: a later full of the same week, month or year no longer takes the mark from the full that has it, and a forced
  full (`abr job start --full` or `--synthetic`) takes the mark of a period in which the job made no other full.
- A VMware backup whose change tracking restarted on one disk backs up every disk in full, so no restore point marked
  full holds only changes.
- While the catalog database is down, a backup that cannot record its restore point fails (`catalog_unavailable`) and
  removes its data instead of completing without one, catalog calls fail fast so a write is refused within the CLI's
  timeout, and job writes answer `503 catalog_unavailable` instead of 500.
- An inventory rescan keeps a job on its VM by UUID, so a renamed VM keeps its job; a job moved to a same-named VM
  because its own is gone says so (`vm_reassigned`).
- Jobs, backup chains and restore points show the current names of their repository, inventory and job after a rename,
  and `abr backup list --repo` finds a chain by the new name.
- A new-VM restore into another inventory with no host chosen lands on a host of that inventory instead of failing with
  `host_not_found`.
- A VMware VM restored under a name with spaces gets a folder of its own instead of failing to open its disk.
- A running session is no longer marked failed while the server still runs it, such as between retries or in a long step
  without progress.
- A synthetic full merges each disk under the backup's timeout, scaled by the disk's capacity, instead of the flat tool
  timeout of 15 minutes.
- An imported chain is read from the folder it was imported from, keeps the type, time, VM and platform of its manifest,
  and an incremental goes on its imported parent.
- The CLI writes its token and trust files 0600 from the start, and makes a new configuration directory 0700.
- `abr auth login --print-token` no longer replaces the CLI's cached session.
- `abr system import` writes the recovered server configuration beside an existing file, 0600, with the secret settings
  left as comments to fill in, and names `/etc/altastor-backup/server.conf` as the file to merge it into.
- Dates such as `updated_at` carry their UTC zone in the API, so a browser outside UTC shows them right.
- `POST /api/v1/inventories` without a type or with an unknown one answers 422 instead of 500.
- A job saved from a browser that reports its zone by an old IANA name, as Chrome, Firefox and Node do for some zones,
  is accepted and kept by the zone's current name instead of being refused with "Unknown time zone": Debian 13 no longer
  has the old names unless `tzdata-legacy` is installed.
  A schedule or copy window already stored by an old name runs on that zone instead of on UTC.
- A session stopped while still queued gets an end time and a reason, shown for earlier ones too.
- A deletion counts as done when the data is already gone from storage, instead of failing on an artifact that no longer
  exists.
- A catalog import onto a fresh install succeeds, all or nothing.
- `--network-map` sources are compared exactly, the way the map is applied.
- No warning that a VM stays blocked from relocating when it is vCenter that holds the block.
- An unknown `--log-level` and `auth login` without a terminal give a usage error instead of a traceback.
- The API no longer logs a schema warning on every response.

## v26.09.2 (2026-10-15)

### Changed

- Backups are stored in folders named by job and VM ID, so a renamed VM keeps one chain and a synthetic full can still
  merge it.
  Existing jobs move on their next full backup, and a VM's previous backup is found by identity, not by name.
- A queued backup decides its type when it starts, not when it was queued.
  The next run of a damaged chain is an active full, and a manual synthetic full of a damaged chain is refused.

### Fixed

- A full backup of a VM that already had a snapshot read the VM's base disk instead of the disk of its own snapshot.
- An incremental could chain onto another job's backup of the same VM; it now continues from its own job's previous
  restore point, and refuses rather than take another job's backup when its own parent is gone.
- A backup or synthetic full is flushed to stable storage before it completes, so a power loss right after cannot leave
  a restore point with empty files.
  One that cannot be flushed fails and keeps nothing.
- A failed Object Lock extension is recorded as a session warning instead of crashing, and the retention pass still runs
  after it.
- Retention keeps a restore point its Object Lock still holds without errors or warnings, and removes it on the first
  pass after the lock expires.

## v26.09.1 (2026-10-02)

### Fixed

- A synthetic full did not carry the change ID of the newest backup it merged, forcing the next incremental to run as a
  full.
- A restored disk keeps its source provisioning: thin stays thin, and an eager-zeroed thick disk is recreated
  eager-zeroed instead of collapsing to lazy-zeroed thick.
- A synthetic full that fails or is cancelled also discards the disk it was merging at that moment, not just the ones
  already finished.
- Tasks left running when the server stopped are marked failed at startup, and the output they stranded is removed
  unless a restore point references it.

## v26.09 (2026-09-28)

### Added

- Support for backup and restore of VMware vCenter and ESXi 8–9+ VMs.
- Support for local file system and S3 backends for backup and restore workflows.
- CRC32C integrity validation for headers, index blocks and data blocks.
- zstd compression of backup data blocks, with configurable levels from 1 to 9.
- Data block encryption, improving protection for stored backup content.
- S3 Object Lock immutability for backup repositories, managed from the CLI.
  `--immutability-retention <job|minimum>` chooses whether the lock period runs to the end of the job's full-backup
  cycle or is only `--immutability-days` counted from each backup.
- Synthetic full backups: `job start --synthetic` builds a full by merging the chain already in the repository, and
  `--target-repo` puts the merged full in another repository.
- Jobs run three independent schedules: base incrementals, active full and synthetic full.
  When several fall due at once, active full wins over synthetic full and synthetic full over the incremental.
  Every job keeps at least one full schedule, so retention can always free the chain.
- HTTPS is served on port 443, with a plain-HTTP listener on port 80 that redirects browsers to it.
- Administrators can install their own HTTPS certificate and private key (CA-issued or self-signed, optionally
  passphrase-protected) through `PUT /api/v1/system/tls-certificate` or the web console.
  It is validated first and served without a restart; `GET` describes the current certificate and `DELETE` reverts to a
  generated self-signed one.
- `restore start --datastore-map <src=dst>` places disks from a given source datastore somewhere other than
  `--datastore`, for VMs spread over several datastores, and `--network-map` does the same for networks.
  Free space is checked per target against only the disks that land on it.
- `restore context` lists the source datastores and networks a restore point carries, with the target each falls back
  to.
- Restore points carry their encryption key, so a chain can be verified or restored after its job is gone, and every key
  a job has used is kept, so key rotation no longer orphans older restore points.
  `backup verify` and `restore start` take `--encryption-key` to override it.
  Turning encryption on requires an operator key.

### Enhanced

- Improved backup and restore reliability with corrected backup and restore logic and better handling of storage
  backends.
- Expanded CLI and web console capabilities, including support for S3-based operations and more polished backup
  management workflows.
- Better job and VM management with VM tree selection, dynamic progress reporting, repository search and delete actions.
- Operational improvements such as automatic rescan, cluster validation, serialized same-VM backups and CBT enablement
  for full backups.
- Usability and stability refinements, including cleaner JSON output, improved deletion handling and stricter input
  validation in the web console.
- Updated VDDK integration with support for the newer 9.1 toolchain.
- Repositories and inventories are validated against real storage and endpoints before they are registered; nothing is
  created when a check fails.
  Changing only the Object Lock period no longer round-trips to the bucket.
- An in-place restore keeps the VM's identity (SMBIOS UUID, vSphere instanceUuid), so licensing, tags, monitoring and
  existing backup chains keep matching it.
- A restore resolves its source from the catalog, so a deleted VM can still be restored.
- A synthetic full reports what it merged and which restore point it created, and is refused up front when the chain
  cannot supply it.
- A restore says how much space a datastore is short, instead of just refusing.
- The session log says which network each adapter was restored on, and when one could not be attached.
- vCenter objects are resolved in one call instead of one per object.
- A stopped backup discards what it wrote, and a stopped restore removes the VM or disk it created.

### Changed

- Split the product into separate repositories.
  This one now holds the Python core only: the BackupServer API (`python/srv`) and the `abr` CLI (`python/cli`).
- `scripts/check_deps.sh` now prepares only what the Python core needs: the virtualenv, the Python requirements and the
  local MongoDB bundle.
- `scripts/clear.sh` now removes what `check_deps.sh` actually creates (the virtualenv and the local MongoDB bundle)
  instead of MongoDB binaries in `/usr/bin` that were never installed there.
- `scripts/run_srv.sh` starts the server through `python -m python.srv.backup_server`, the same entry point the systemd
  unit uses, so it applies `defaults.env` and the pinned TLS cipher list rather than invoking `uvicorn` directly.
  It also defaults `MONGODB_URI` to the local instance, so a development run persists instead of silently running in
  memory.
- Point the server at a data mover built elsewhere with `ALTASTOR_DISK_TOOL_PATH`, and at a web console bundle built
  elsewhere with `ALTASTOR_WEB_ROOT`.
- The TLS renewal check only renews or regenerates the self-signed certificate the server created.
  It used to replace any certificate whose addresses didn't match the host's own (which is every CA-issued one) at
  startup and on the daily check.
- A certificate reload into the running server now fully switches over even when the key type changes (RSA to EC or
  back); before, the previous certificate stayed on offer to clients that preferred its key type.
- TLS certificates a browser would refuse are rejected at install time.
- Object Lock: backups in one chain share one expiry date per block generation, derived from the job's backup cycle and
  retention.
  `--immutability-days` is the minimum, not an addend, and a new generation starts once the remaining lock drops below
  the promised retention.
- A world-writable directory is refused as a local backup repository.
- API responses carry `Cache-Control: no-store`, and every endpoint has an explicit request and response schema in the
  published OpenAPI document.

### Fixed

- Network adapters on the same source network, or on different port groups of one distributed switch, were all restored
  to one target network.
  Backups and inventory scans now record each port group's own name, and every adapter keeps its own target.
- A day-list full schedule reports when it actually fires and no longer invents a time zone.
- A source with nothing allocated is counted as zero instead of guessed at.
- The support bundle reads `mongod.log` from the path `mongod.conf` declares, and reports a write failure as a single
  error line instead of a traceback.
