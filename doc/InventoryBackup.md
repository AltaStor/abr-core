# Inventory backups: the configuration of a Proxmox VE cluster

A backup of the VMs does not bring a lost cluster back. The storage definitions, users and permissions, HA, firewall
and SDN settings, the network of each node and the keys that make the nodes a cluster are not in it. An **inventory
backup** holds them. An inventory-backup job takes one of an inventory on a schedule and stores it encrypted in the
repositories that hold the inventory's VM backups. After a failure, AltaStor writes a restore guide from the backup,
with the cluster's own names, addresses, disks and files, and the administrator follows it. AltaStor changes nothing
on the nodes itself.

Proxmox VE 9 is the first platform. The job, the format and the commands are the same for every platform that will
follow.

## What a backup holds

| Part | What | From |
| --- | --- | --- |
| Cluster | A consistent copy of the cluster database, `config.db` | A quorate node |
| Cluster | The files of `/etc/pve`, `priv/` included, as the cluster file system shows them | The same node |
| Cluster | `/etc/corosync/authkey` and `corosync.conf` | The same node |
| Node | A fixed list of files, each marked **restore** (copied back onto a new installation) or **reference** (kept for reading and for the guide) | Every node |
| Node | A report: versions, disks and what they hold, pools, volume groups, network cards and addresses, storages, the packages installed by hand, the local accounts | Every node |

The node's files include `/etc/hosts`, `/etc/hostid`, the SSH host keys, root's SSH files, the storage, kernel and
QDevice settings, the package sources, cron and systemd units, and the links that enable services. The network
settings, the pins of the network card names, `/etc/fstab`, the boot files, the ZFS pool cache and the LVM backups are
reference files: they belong to the old hardware and are never copied back as they are.

Not in it: the VMs' disks (the VM backups hold them), account passwords, `/etc/lvm/archive`, apt's credentials with the
subscription key, and anything a node does not list. A file over 1 MiB on a node, or 8 MiB in `/etc/pve`, is listed as
too large and left out.

The node helper reads the files for AltaStor over SSH, through the same forced command as the backups. It only reads:
it writes no file on the node, not even a temporary one, follows no link and logs no content. It never opens the
cluster database through SQLite: it reads `config.db` and its WAL as files and takes them only when two reads of the
database are equal, and the backup server makes the single-file copy and checks it. A node that does not answer is
named in the session and the backup is **partial**; without the cluster part there is no backup.

## Where it is kept

Each backup is one object in the folder `.abr-inventory` of each repository of the job (a key prefix in S3),
`.abr-inventory/abr-inventory-<inventory ID>-<UTC time>-job-<job ID>.abrm`, next to the VM backups of the inventory. The
disk tool makes the folder, at mode 750, with the first backup; the repository's own folder is left as it is, so a
folder that an administrator shares by hand keeps its mode. In an S3 repository with Object Lock the object is held as
the VM backups are. In each repository a job keeps the newest backups it made itself, 14 unless the job says otherwise,
so two jobs of one inventory in one repository never remove each other's. A backup that no job of this server storing
there made, such as one of a deleted job, one made before the catalog was rebuilt or one of another server, counts for
the job only while it is this server's only job of the inventory in that repository, and stays otherwise. One still on
hold stays until its hold ends. One that the repository refuses to delete for another reason, such as an access key
without `s3:DeleteObject`, stays too, and the run warns with the cause. To take the backups somewhere else by hand, copy
the folder: a server lists and opens what it finds there as soon as the repository is added.

The front of the object, the **envelope**, can be read without a password: the inventory's name, the platform and its
version, the cluster and node names, the parts, counts and sizes, and whether the backup is partial. It holds no node
addresses and no secrets. The archive behind it is encrypted with a key of its own (AES-256-GCM), which the job's
password opens, and, when the job has one, the recovery key.

## Setting up the job

```bash
abr job create-inventory-backup --name "PVE-config" --inventory "PVE-Lab"
abr job create-inventory-backup --name "PVE-config" --inventory "PVE-Lab" --repo "SMB-Main" --repo "S3-Offsite" \
    --keep 30 --recovery-key --schedule daily --time 01:30
```

Without `--repo` the backups go into the repositories of the inventory's backup jobs. Without `--schedule` the job
runs daily at 02:00. The password, at least 8 characters, comes from `ABR_INVENTORY_BACKUP_PASSWORD` or is asked for
twice. The server keeps it encrypted with its credential key and never shows it.

**Keep the password off the backup server as well.** A backup server lost with its catalog takes the job and its
password with it; the backups in the repositories then open only with the password or the recovery key.
`--recovery-key` prints a second secret, `abrk1-...`, once: keep it apart from the password, where a lost backup server
does not take it with it. The server keeps only its public half.

`abr job start --name "PVE-config"` runs the job at once. `abr job edit` changes the repositories, the number kept, the
schedule, the password (`--set-password`) and the recovery key (`--new-recovery-key`, `--no-recovery-key`); a backup
keeps the password and recovery key it was made with.

## Rights

| Right | What it allows |
| --- | --- |
| `inventory_backup.view` | List the backups and read their envelopes |
| `inventory_backup.open` | Open a backup: verify it, list its files, download them, compare two backups, read a restore guide; create, change, run, stop or delete an inventory-backup job |

Only the Administrator holds them among the built-in roles. A backup holds the cluster's keys, so `inventory_backup.open`
is as strong as root on the cluster: give it as you would root's password.

## Reading a backup

```bash
abr inventory-backup list --inventory "PVE-Lab"
abr inventory-backup show --inventory "PVE-Lab"
abr inventory-backup verify --inventory "PVE-Lab"
abr inventory-backup files --inventory "PVE-Lab" --path cluster/pve
abr inventory-backup extract --inventory "PVE-Lab" --path nodes/pve1 --archive pve1.tar.gz
abr inventory-backup diff --inventory "PVE-Lab"
```

The backup server reads the backups in the repositories; no node is needed. Without `--password` it tries the
passwords of its own inventory-backup jobs of the inventory; when none of them opens the backup, the command says to
give the password with `--password`. A comparison shows the lines that changed in a text file,
and for a file that holds keys only that it changed. The files the nodes write anew all the time, their reports
`report.json` and `report.txt` and HA's `lrm_status` and `manager_status`, differ in every backup: they are named without
their lines, and `--path nodes/pve1/report.txt` shows them. **A download holds the cluster's keys in clear:** keep it where
only root reads it, and remove it when you are done.

## After a failure: the restore guides

```bash
abr inventory-backup guide node --node pve2 --inventory "PVE-Lab"
abr inventory-backup guide cluster --inventory "PVE-Lab"
abr inventory-backup guide file --inventory "PVE-Lab" --path cluster/pve/storage.cfg
abr inventory-backup guide database --node pve2 --inventory "PVE-Lab"
```

| Failure | The guide |
| --- | --- |
| `node`: one node is lost, the rest of the cluster runs | Removes the node from the cluster with the QDevice left in place, installs it again with its old name, address and version, puts its own files back from the downloaded archive, brings its pools and volume groups back, and joins it with `pvecm add` on every corosync link |
| `cluster`: every node is lost, or a single node without a cluster | Installs every node again, puts back its files, then the same database copy and corosync files on every node; without a usable database copy it makes the cluster again and copies the files of `/etc/pve` from the backup into it |
| `file`: a setting or a guest configuration was changed or deleted | Compares the file with the current one and puts it back through Proxmox's own commands where it has them; a file goes into `/etc/pve` only when nothing else will do |
| `database`: the cluster database of one node is damaged | Puts a copy taken from a healthy node in its place; the node gets the later changes from the cluster when it joins |

Each guide gives the facts the backup holds about the cluster and its nodes, warnings, and numbered steps that say
where each runs, why, and the commands to type. With `--output json` the same comes as data. A guide names up to 20
guests of a node or cluster; a longer list is counted, its ABR step lists their files with `abr inventory-backup files`,
and the data holds every guest. The rules the guides keep come from rehearsals on a cluster of two nodes with a QDevice:

- **Same name and address.** The cluster and AltaStor know a node by them; renaming is not covered.
- **Keep the QDevice.** `pvecm qdevice remove` is refused while a node is offline. The node's own QDevice files and the
  `corosync-qdevice` package bring its vote back. Only a cluster made again from the file tree starts without one: its
  guide removes the old QDevice files, with which `pvecm qdevice setup` refuses to run, and adds the QDevice after the
  reboot.
- **Host ID.** On a node with a ZFS root the new installation's root pool records its own host ID, and the old
  `/etc/hostid` put back before the first boot stops it in the initramfs, so the guide leaves the file out and imports
  the old data pools with `-f`, the old machine being off for good. On any other root file system `/etc/hostid` goes
  back and a ZFS data pool imports without `-f`. A ZFS installation takes every disk it finds: set the data disks to
  "do not use" in the installer.
- **One database copy on every node.** A node that comes back with a newer database leads the cluster and overwrites the
  restored one: keep the old nodes off or wiped until every node has the copy.
- **Without a database copy.** The cluster guide creates the cluster again, lets the other nodes join, and then copies
  every file of the backup's `/etc/pve` tree into it: the storages, the users with their passwords and tokens, the HA
  resources, the firewall, SDN, the jobs and the guest configurations. `corosync.conf` stays the new cluster's own, with
  every node's old ID, votes and links, and the files Proxmox VE writes itself, `cluster-id` and HA's status among
  them, are left out. `/etc/pve` takes no file without quorum, so the guide checks the quorum before the copy and
  compares the files after it. HA is stopped before the copy: a node that runs an HA guest waits in its shutdown, or is
  reset by its watchdog, when the reboot of another node takes the quorum away.
- **SDN after a new installation.** Proxmox VE writes a node's vnets when the SDN configuration is applied, and at a
  boot only when it changed, so a node installed again has none, also after it joined the cluster. The node guide
  reloads the node's network after the join, and the cluster guide applies the configuration once the nodes are up.
- **Corosync links by their numbers.** `pvecm add` refuses a node that does not name exactly the links the cluster has,
  and without a link option it takes the address of the node's name, which need not be on the corosync network. The
  guides name every link with its own number, also a single one and in a cluster that lacks link 0 or skips a number,
  and give the node its old ID and votes. Downloads go to the address of the node's name, not to a corosync link.
- **A database copy from a healthy node.** Copying the live `config.db` by hand can catch it half written, and stopping
  `pve-cluster` on a node that runs HA guests can get it fenced. The inventory-backup job takes a safe copy.
- **SSH keys on a node with a damaged database.** Proxmox VE keeps root's `authorized_keys` in `/etc/pve`, which is empty
  while `pve-cluster` is down, so the node refuses root's SSH keys. The guide copies the database there with root's
  password; without one, use the node's console.
- **SSH host keys change twice.** A new installation has host keys of its own, and the node's old ones come back with
  its files and are in use from its reboot on. SSH on your machine therefore refuses the node twice, before the download
  is copied to it and after the reboot. The guides say so at both steps; `ssh-keygen -R` with the node's address removes
  the key that no longer applies. The cluster and AltaStor keep the old key throughout.
- **HA guests of a lost node.** HA moves them, with their configurations, to another node when it fences theirs. The
  guide disables in HA those whose disks were on the lost node's own storage, moves their configurations back once the
  node is in the cluster, and gives them their old HA state after ABR has restored their disks. It leaves alone the
  guests on shared storage and those with storage replication, which can run on the other node.
- **HA guests of a lost cluster.** HA starts its guests as soon as the nodes are up. The start of a guest whose disks
  are gone fails, and within a minute HA holds it in the error state, in which it refuses every start, also after a
  restore. The cluster guide disables in HA the guests that had disks on a node's own storage, replicated or not,
  which clears that state, and starts them again after ABR has restored their disks.
- **Package sources of the new installation.** The old `/etc/apt` is copied over the new one, so the guide first removes
  the sources the old node did not have. Without that, `apt update` fails with 401 Unauthorized for the enterprise
  repositories on a node without a subscription.
- **The AltaStor package before any storage edit.** On a node without it, the next change of `storage.cfg` drops the
  `abr` storage for the whole cluster. The guides set the cluster up again with `abr inventory edit --password`, which
  installs it on every node.

Rehearse the guides on nested nodes before you need them, and again after an upgrade of Proxmox VE.

## When the backup server is lost

Rebuild the catalog from the repositories, as [ServerStateRecovery.md](ServerStateRecovery.md) describes. An inventory
the rebuild recreates as a placeholder takes its name, cluster and nodes from the envelope of its newest inventory
backup. The new server has no job passwords: give the password or the recovery key with `--password` to read the
backups and the guides.
They are listed and read as soon as the repository is added, before any rebuild.
A rebuild brings back the jobs that restore points refer to, so not the inventory-backup job: create it again once the
inventory has its credentials.

## Troubleshooting

| What you see | Why, and what to do |
| --- | --- |
| The backup is partial: a node is offline or gave no part | The other parts are in it. Run the job again once the node is back |
| No node reported a quorum | The cluster part comes from a node that was not quorate and may hold an old state |
| The database could not be copied, or recovered | The file tree is in the backup and is what a restore without the database copy starts from |
| N files differ between the database copy and the file tree | The cluster changed while it was read; the next run takes a new copy. The `lrm_status` file of each node, which Proxmox rewrites every ten seconds, is not compared |
| The node helper is too old to collect the configuration | AltaStor updates the helper before each run; when that is refused, set the cluster up again with `abr inventory edit --password` |
| A file is too large | It is listed in the session and left out; move large files out of the listed folders |
| 422 `wrong_password` or `password_required` | Give the password the backup was made with, or its recovery key |
