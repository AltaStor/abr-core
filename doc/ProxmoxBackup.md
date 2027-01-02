# Proxmox VE backup and recovery

How AltaStor backs up and restores Proxmox VE virtual machines, what it needs from the PVE side, and what to expect when
something goes wrong. Proxmox VE 9 is supported; containers are not.

## The data mover runs on the nodes

PVE backs up and restores VMs itself, through the backup provider API of `vzdump` and `qmrestore`. AltaStor plugs into
it with the **abr-pve-backup** package (the `abr-pve-backup` repository), which every node of the cluster carries:

- the AltaStor backup provider, a Perl module PVE loads for a storage of type `abr`;
- `abr-nbd-tool`, which reads a disk from QEMU's NBD export and writes it to the repository as an `.abr` backup, full
  or incremental from the disk's dirty bitmap;
- `nbdkit-abr-plugin`, which serves a disk's chain of backups to PVE during a restore, through a kernel NBD device.

The backup server never touches the disks. It starts each backup and restore as a PVE task through the PVE API, with
an API token of its own, and hands the provider what the task needs in a run file it writes to `/run/abr` on the node
through AltaStor's node helper over SSH: the repository and the backups to write or read. The secrets never go into a
file: the helper keeps them in memory and hands them once to the task, see [The node helper](#the-node-helper). The
provider runs only tasks the backup server started: a backup or restore on AltaStor's storage started from the PVE
web interface, a PVE backup job or the shell is refused.

**A storage per backup server.** Each backup server has a storage of its own in PVE, `abr-<id>`, after the 12 characters
its inventory's API token is named after, which the setup adds. PVE keeps a VM's dirty bitmaps per storage, so several
backup servers can back up the same VMs, each with incrementals of its own, and the run files of a server on the nodes
carry its storage's name. Servers of earlier versions shared one storage, `abr`, and took each other's vzdump runs for
their own, so their incrementals missed changes. Such a server moves to a storage of its own at its next backup or
restore of the cluster, through the node helper of abr-pve-backup 1.0.24, and says so in the session; the first backup
of each VM after that is a full (`IncrementalFallbackToFull`), and its session says that the previous backup went to the
shared storage. The shared `abr` stays for the servers not yet upgraded; once none uses it, `pvesm remove abr` on a node
removes it.
The backup server keeps the catalog, the manifests and the keys, merges chains, applies retention and verifies, as for
the other platforms.

The backup server carries its own copy of the package and installs it with `apt` on every node that lacks it or has an
older one, when the cluster is set up and before each backup or restore on a node, so its dependencies come from the
node's Debian repositories. `ALTASTOR_PVE_PACKAGE_PATH` names the package; unset, the server takes the newest
`abr-pve-backup_<version>_<arch>.deb` in `tools/abr-pve-backup/` whose `<arch>` is the node's Debian architecture, as
the node helper reports it, so packages of several architectures can lie side by side there. AltaStor builds the
package for amd64 only so far. A node of an architecture the backup server has no package for keeps a package installed
on it by hand, and is refused without one. With no package on the backup server, each node must have it installed already.

## What it needs

| From | What | Why |
| --- | --- | --- |
| Every node | PVE 9, the PVE API on TCP 8006 and SSH on TCP 22 from the backup server | Inventory and tasks through the API; run files, secrets, package installs and the one-time setup over SSH, through the node helper |
| The cluster | Root's password, once, when the inventory is added or set up again | The setup creates AltaStor's own credentials; the password is not kept |
| Every node | Its Debian repositories, or a mirror | `apt` installs the package's dependencies: nbdkit, nbd-client, cifs-utils, libnbd0 |
| The repository | **S3**, or an **SMB** repository, reachable from every node and from the backup server; a local repository the backup server shares over SMB works too | The nodes write and read the backups; the backup server keeps manifests, merges chains and applies retention. Both reach the same storage |
| The VM | A storage for VM disks on its node | vzdump keeps its fleecing images there while a backup runs |
| The nodes and the backup server | DNS for the names of nodes, repositories and S3 endpoints, where names are used | Both sides reach each other and the repository by name |
| The nodes and the backup server | A common time source (NTP) | A run file expires by the node's clock, `ALTASTOR_PVE_RUN_FILE_MINUTES` after the backup server wrote it; clocks far apart make runs fail as expired |

The nodes never connect to the backup server, and nothing new listens on them. Each node reaches the repository itself:
the S3 endpoint, or the SMB share on TCP 445.

The nodes sign in to an S3 repository with its access key and secret key. An SMB repository is mounted by the provider
for each process, see [SMB repositories](#smb-repositories).

## Adding a cluster

```bash
ABR_INVENTORY_PASSWORD=... abr inventory add --name "PVE-Cluster" --type proxmox-ve --address pve1.example.com --username root@pam
```

An inventory is the cluster of the node at `--address`, or that node alone when it is not in a cluster. A cluster is
added once: adding it again under another name, or adding one of its nodes, is refused. The setup runs over SSH with
root's password, on the node given, and:

1. writes AltaStor's node helper to `/etc/pve/priv/abr-node-helper`, from the package, and installs AltaStor's own SSH
   key for root in `/etc/pve/priv/authorized_keys`, which PVE shares with every node, as
   `from="<backup server address>",restrict,command="/usr/bin/perl -T /etc/pve/priv/abr-node-helper"` and marked
   `altastor-inventory:<inventory id>`: the key runs the helper and nothing else;
2. pins every node's SSH host keys and the API certificates the cluster trusts, read from `/etc/pve`: its root CA and
   any node certificate of its own;
3. creates the role `AltaStorBackup`, the PVE user `abr@pve` with that role on `/`, and an API token
   `abr@pve!altastor-<id>` for this inventory;
4. installs the package on every node that is up, and adds the storage `abr` of type `abr` for backups.

The role holds what backups, restores and the inventory need: `Datastore.AllocateSpace`, `Datastore.Audit`,
`Pool.Audit`, `SDN.Use`, `Sys.Audit`, `VM.Allocate`, `VM.Audit`, `VM.Backup`, `VM.Config.CPU`, `VM.Config.Disk`,
`VM.Config.HWType`,
`VM.Config.Memory`, `VM.Config.Network`, `VM.Config.Options`, `VM.GuestAgent.Audit` and `VM.PowerMgmt`. The CPU,
hardware and memory privileges let a failed in-place restore put the VM's settings back (see Recovery); an inventory
set up before has them after its next setup. `VM.GuestAgent.Audit` lets a rescan ask the QEMU guest agent of each
running VM that turns it on for the VM's address (its first IPv4 address, else IPv6); an inventory set up without it
shows no addresses until its next setup. `Pool.Audit` lets the inventory name the pool a VM is in; an inventory set up
before shows no pools until its next setup. `VM.Config.Disk` lets a rescan read the size of a VM's unused volumes,
which PVE lists only to it; an inventory set up before shows them without a size until its next setup. A rescan also
reads each node's CPU model.
The setup can run again: `abr inventory edit --password` sets the cluster up anew with the same key, and says what it
changed. A first setup that fails takes back what it made on the cluster, and left nothing of AltaStor
there that the cluster did not have before: the API token, the user `abr@pve` and the role `AltaStorBackup` when the
setup created them, the storage, the package with the dependencies apt brought in for it alone on every node that had no
package, the SSH key and the node helper. A package that was on a node before, and the user, the role and the helper of
an earlier setup, stay. The package also stays when the cluster has a storage `abr` from another setup, which every node
needs it for. What the take-back could not remove, such as a package on a node that cannot be reached or whose dpkg is
locked, is named in the error with the command that removes it. A setup again that cannot finish, for example because a
node cannot be reached over SSH, fails the edit with `inventory_unreachable`, naming the node and the error, and
leaves the inventory as it was: the API token is replaced only once every online node has answered, and the API of the
node at the inventory's address answers after their setup. An answer of another node does not count, since it says
nothing about that one. When the check of the new token fails after that, the edit fails too, but the old token is gone,
so the inventory is saved with the new one and shown as unavailable with the reason. Once the cause is fixed,
`abr inventory test` shows it as available again. A node whose sshd drops the connection before its SSH banner is tried
again every 5 seconds for about a minute: OpenSSH 10 holds back an address for a while after a few failed logins
(`PerSourcePenalties`), as when the key was removed and the server kept trying it. A refused `abr inventory add` or
`abr inventory edit` names in its details the service that failed, `ssh` or `api`, and its port (`details.service`,
`details.port`). A setup that reached the nodes and failed on one of them, such as an install apt could not finish
because dpkg's lock was held, is refused with `inventory_setup_failed` instead, without a service or port:
`details.node` names the node, `details.failure` what failed there (`package_install`, `package_missing`, or
`api_stopped` when the node's API service stopped in the install and does not start again) and `details.apt` apt's cause
(`lock`, `repositories`, `outdated`, `missing` or `other`).

Proxmox VE reloads its services after an install of the package. A service that gets another reload within moments, as
from the node's daily logrotate, ends, and systemd does not start it again: without `pveproxy` the node's API and web
console are down. The node helper starts the services again that ran before the install and ended, and the session or the
server's log says so. `pveproxy` or `pvedaemon` that does not start again fails the setup, backup or restore, with the
command that starts it. This needs abr-pve-backup 1.0.28.

Before it changes anything on the cluster, and before it signs in over SSH, the setup checks that the Proxmox VE API
answers on the API port of the address it was given, with an HTTPS request PVE answers without a token (`401` from
`pve-api-daemon`), and that the address answers over SSH: a port that is closed, or one where another service answers (a
plain HTTP or SSH service, another web server), is refused with what answered there, without a sign-in and with nothing
written to the nodes. So a closed API port is named even when the root password is wrong as well. In a cluster, add it
through a node whose API answers. A refusal for a port lists in `details.unreachable` each service and port that did not
answer: one, or both when neither SSH nor the API answers at the address
(`[{"service": "ssh", "port": 22}, {"service": "api", "port": 8006}]`), and the message names them too. Installing the
package takes a while on a node that does not have it yet; `abr inventory add` and `abr inventory edit` wait for the
whole setup, up to 15 minutes as `abr inventory rescan` does.

`abr inventory rescan` reads the cluster's nodes and certificates over SSH from a node the inventory has pinned before
it lists the VMs: a node that joined the cluster gets its address and host keys, a node that left is dropped, and a
renewed API certificate replaces the old one. No password is needed for that, since `/etc/pve` is the cluster's own
file system. A node that is not in a cluster is read the same way: the certificate it serves its API with in place of
the default one, `/etc/pve/nodes/<node>/pveproxy-ssl.pem`, is taken in by the next rescan. The rescan first replaces
a node helper in `/etc/pve/priv` that is older than the backup server's, as backups and restores do, since an older one
may tell less: a helper before abr-pve-backup 1.0.29 names no certificate of a node outside a cluster. A node that
joined is given the package before its first backup or restore. An inventory set up before
the node helper is moved onto it by the rescan: its key, which can still run any command, writes the helper and gives
itself the helper as its forced command.

After listing the VMs the rescan reaches the node helper with AltaStor's key on every node the cluster reports online,
as `abr inventory test` does. When a node refuses the key or cannot be reached over SSH, the rescan fails with
`inventory_rescan_failed`, as for a refused API token, names each such node and its error, and leaves the inventory
`unavailable` with that reason; for a refused key it says to set the cluster up again with
`abr inventory edit --password`, which puts the key back.

## The node helper

AltaStor's SSH key runs one program on the nodes, `abr-node-helper` (from the abr-pve-backup package), as the key's
forced command: whatever the backup server asks for, sshd runs the helper, which does only what it knows and refuses
the rest. There is no shell, no SFTP and no forwarding with the key. The helper lives in `/etc/pve/priv`, next to the
shared `authorized_keys`, so every node has it, also before the package is installed and on nodes that join later.

| Command | What it does |
| --- | --- |
| `version`, `package-status` | The helper's version, the installed package's, and whether the package is current |
| `install-package` | Installs the abr-pve-backup package that comes on its input, with `apt`; any other package is refused |
| `remove-package` | Takes back the package a failed first setup installed: purges it and the dependencies only it needed; refused while the cluster has a storage of type `abr` |
| `put-run`, `get-result`, `remove-run` | Writes a run file to `/run/abr`, reads a result file, removes a run's files; only names of runs |
| `clean-restore` | Releases what a restore's task left behind when it was killed: the NBD devices of the run, their nbdkit, and the lock `create` of the run's VM, once no task works on it |
| `hand-secrets` | Keeps a run's secrets in memory and hands them once to the PVE task the run file names |
| `check-repository` | Opens the repository a run will use, with its secrets, as the run would, and says whether the node reaches it and, when not, why |
| `nbd-devices` | How many kernel NBD devices the node has and how many are in use |
| `cluster-info` | The cluster's members, SSH host keys and API certificates from `/etc/pve`, and the node's public host keys |
| `remove-token`, `remove-key` | Removes the inventory's API token and its own `authorized_keys` line |
| `update-helper` | Replaces the helper with a newer one, which must start and answer before it takes the old one's place |

**Secrets.** The S3 secret key, the share's password and the encryption key never go into the run file. The backup
server streams them over its SSH connection to `hand-secrets`, which keeps them in locked memory and offers them on a
socket in `/run/abr`, root only. It gives them to a process only when it is the run's PVE task: root, on this node,
named after a task of the run's kind, VM and API token, and asking for the run's ID. It hands them over once. The offer
ends when the run file expires or is removed. When the backup server's connection ends, as by a restart, the offer
stands for as long as the run's task runs on the node, so a task that waits for the node's lock still gets its secrets.

**Updates.** One copy serves the whole cluster. Before each run the backup server compares its package's helper with
the one in `/etc/pve` and replaces an older one; a command already running keeps its old code. Replacing it needs the
cluster's quorum, like every write to `/etc/pve`. The previous helper stays as `abr-node-helper.previous`. If the
helper cannot be used, setting the cluster up again with `abr inventory edit --password` writes it anew.

A newer helper stays, since another backup server with a newer build may have put it there for its own sessions. The helper
and the package come from one build when their versions are the same. When they differ on a node, a backup or a restore
there warns of it in its session before the run, with code `helper_mismatch`, names both versions and goes on with the
helper as it is; a setup writes the same warning to the server's log. A backup server with the helper's build installs its
package on the node, and one with the package's build replaces an older helper.

**Logging.** Every request the helper grants or refuses is logged on the node: `journalctl -t abr-node-helper`.

**Limits.** Root on a node can read anything there, the secrets of a running backup included, since the tools need
them. Installing a package runs its scripts as root, and the helper checks only that a package is abr-pve-backup for
the node's architecture, not who built it: whoever holds the backup server's key can still have code run as root
through a crafted package. The key stays limited to the backup server's address.

`abr inventory remove` takes the API token and the SSH key back from the first node that answers. The user, the role,
the package and the storage stay, for other inventories and backup servers; [Removing AltaStor from a
cluster](#removing-altastor-from-a-cluster) tells how to remove them. When no node answers, the result names what to
remove by hand in `warnings`, and the CLI prints each as a "Warning:" line on standard error.

## Removing AltaStor from a cluster

1. `abr inventory remove --name <inventory>` takes this backup server's storage, API token and SSH key back. The
   inventories of other backup servers keep theirs.
2. `apt-get remove abr-pve-backup` on every node, or `apt-get purge`, which also removes the logs in `/var/log/abr`.
   The package's removal takes the storages of type abr, the shared "abr" and each server's own, out of
   `/etc/pve/storage.cfg` with the last node that has the package. A node that still has the package keeps them for the
   cluster, as does a node that does not answer, and the removal names them; `pvesm remove <name>` removes one by hand.
   While one stays, PVE on a node without the package warns `unsupported type 'abr'` on every command.
3. Once no backup server uses the cluster, as root on a node: `pveum user delete abr@pve`, `pveum role delete
   AltaStorBackup`, and `rm -f /etc/pve/priv/abr-node-helper /etc/pve/priv/abr-node-helper.previous`.

Removing the package from one node leaves the storage to the nodes that have it, and that node warns about it until
the package is installed there again, as a backup on the node does. A backup that installs the package again does not
add the storage once it is gone: `abr inventory edit --password` sets the cluster up again, and so does
`abr inventory add` after the inventory was removed.

## How a backup runs

1. The backup server finds the VM's node and configuration through the API, checks the node has the package, and decides
   for each disk whether PVE should keep its dirty bitmap (an incremental) or start a new one (a full).
2. It has the node open the repository through the node helper, as the run will. It writes the run file
   `/run/abr/backup-<vmid>.json` through the node helper, readable by root only and valid for
   `ALTASTOR_PVE_RUN_FILE_MINUTES`, has the helper offer the run's secrets to its task, and starts `vzdump` on the `abr`
   storage in snapshot mode with fleecing, on a storage for VM disks of the VM's own.
3. The provider backs up `ALTASTOR_PVE_PARALLEL_DISKS` disks at a time, each with `abr-nbd-tool` into the session's
   folder of the repository, and writes a result file the backup server reads at the end.
4. The backup server writes the manifest and registers the restore point; a failed or stopped run is discarded.

A repository the node cannot reach fails the session before vzdump starts, with the reason the node got, such as
`Node pve1 cannot reach repository NAS: mounting //nas/backup failed: mount error(115): could not connect to
192.0.2.7; Unable to find suitable address.`: the guest is not frozen, no fleecing image is made, and PVE records no
failed backup task. The node opens an S3 bucket with the repository's keys and mounts an SMB share read-only with the
hosts' account, without writing to either, and gives up after 90 seconds. For an SMB repository with a host account, the
backup server then opens the share as the host account itself and adds what it finds as `The cause: ...`: a password
the file server refuses (`the file server refuses the host account <account> (NT_STATUS_LOGON_FAILURE): give the
repository the account's current password with abr repo edit --host-password`), a share the account may not open, or,
for a backup, a session folder the account may not write into. A restore only reads the chain's folder, so it names only
the first two.

Before vzdump starts, the backup server also checks the room on the fleecing storage. PVE reserves the full size of
the VM's disks for the fleecing images on thick LVM, and on ZFS unless the storage is sparse, so a backup needs that
much free there. On other storages the images grow only with what the guest overwrites during the backup: with less room than the
VM's disks a backup starts with a warning, and below `ALTASTOR_PVE_FLEECING_MIN_FREE_MIB` it does not start.
The run file names the fleecing storage, and before vzdump creates the images of the run, the provider removes the VM's
images there that a killed vzdump left without recording them in the VM's config, which PVE itself never removes.

One vzdump runs at a time on a node: PVE holds a lock per node, so the backups of a job that land on one node wait for
each other. The task runs in PVE and does not depend on the backup server. Its UPID is kept with the session, so a
session the server lost by a restart follows the same task again when the server is back, and registers its backup. This
holds for a task that still waits for the node's lock too: the node helper keeps the run's secrets for it meanwhile. A
session that was being stopped when the server ended ends its task then. Before it follows the task, the session looks
for its manifest in the repository. When the manifest and the disk backups it names are there, as after the server was
restored from a snapshot or an image backup taken during the backup, the backup is finished: the session registers its
restore point from the manifest and does not follow the task, whose result file is gone from the node.

A backup waits for the node's lock at most `ALTASTOR_PVE_RUN_FILE_MINUTES` less 5 minutes, 55 minutes by default. A
PVE backup job, for example a nightly one to Proxmox Backup Server, holds the lock for all its VMs on the node, and so
does a backup of another backup server. Past that time vzdump gives up, before its run file expires, and the session
fails and names the vzdump task that held the lock; the job's retries back the VM up later. While it waits, the
session says so: "vzdump of VM 103 waits for the backup lock of node pve-02, which vzdump task <UPID> of root@pam
holds: Proxmox VE allows one VM backup at a time on a node. It goes on once that backup has ended, and gives up after 55
minutes", with "another backup" in place of the task when the node's tasks cannot be listed or none of them is found.
Once it has the lock, the session says how long it waited ("got the backup lock of node pve-02 after 3 min and goes
on"). A session followed again after a restart says the same while its task still waits, counting from the task's start,
and nothing of a wait that was over before the restart. ABR backups and PVE backup jobs of the same nodes are best
scheduled apart.

A backup is of the whole VM, with the disks [What a backup takes](#what-a-backup-takes) lists; disk-level backups are
refused.

A job keeps a VM by its VMID. When the VM is deleted and another one created under the same VMID, the job's backups
of it fail and name the new VM's SMBIOS uuid next to the one the job's last restore point recorded, rather than continue
the deleted VM's chain: back the new VM up with a job of its own. The deleted VM's restore points stay restorable. A VM
restored in place keeps its SMBIOS uuid, and its job goes on as before.

**Full and incremental.** The first backup is a full, the following ones incrementals, with active and synthetic full
backups on their own schedules, as for the other platforms. PVE keeps a disk's dirty bitmap only while the VM runs, so
one disk can be backed up in full within an incremental session:

- the TPM state is backed up in full every time, since PVE attaches it only for the backup;
- a disk whose bitmap PVE lost, after the VM was restarted or stopped, or migrated with its disks moved to another
  storage, is backed up in full, with a warning; when every disk was, the session is a full with the reason
  `IncrementalFallbackToFull`. A live migration, also by HA, that leaves the disks on shared storage keeps the bitmaps,
  and the next backup is an incremental;
- a backup whose vzdump run succeeded but which was not registered, for example because its result file was lost,
  moved the bitmaps on: the next backup is a full;
- a vzdump run whose end the backup server did not see, because its session lost the task (see below), may have moved
  the bitmaps on: the next backup of the VM asks PVE how it ended, and one that ended OK, still runs or is gone from the
  node's task history makes that backup a full, with a warning that names the run. So does a successful vzdump run of
  the VM by an AltaStor token that this server did not start, such as another backup server's;
- a disk added or resized since the previous backup starts a new bitmap.

Each disk's chain starts at its own newest full backup, so a synthetic full merges each disk from there, and a restore
reads each disk from there. A synthetic full holds the disks of the newest restore point: a disk added since the chain's
full is merged from the incremental that backed it up in full, and a disk removed from the VM is left out, as it is from
a backup copy of the chain. A disk that is missing from a restore point between its full and the newest one is refused
by name (`chain_cannot_be_merged`) until a backup of the whole disk starts it again. A chain lies in one folder of the
repository, `<job id>/<vm id>`: a planned full, active or synthetic, starts its chain there, and each incremental goes into
the folder of the restore point it continues, as the catalog records it, also when it turns into a full during the run
(`IncrementalFallbackToFull`). A chain an older server started in a folder named after the VM continues there until its
next planned full.

**Stopped VMs.** vzdump reads a stopped VM's disks in full every time. A stopped VM that has not run since its previous
backup gets a restore point without changes instead: an empty incremental of each disk, written by the backup server,
with no vzdump run. The backup server judges that the VM has not run when it was stopped at the previous backup and
still is, is on the same node, its configuration and firewall settings are unchanged, and the node's task history shows
only backups of it since. When any of these cannot be shown, the backup runs vzdump.
`abr job edit --unchanged-stopped-vm full` turns this off for a job.

**Bandwidth.** `abr job edit --bandwidth-limit <MiB/s>` caps how fast a backup reads, for the backup as a whole: with a
limit the disks are read one at a time, each at the whole limit, and the session says so ("reading at most 50 MiB/s, one
disk at a time"); a VM's EFI disk and TPM state do not take a share of it. 0 removes the limit, and the disks are read up
to `ALTASTOR_PVE_PARALLEL_DISKS` at a time again.

**Backups at once.** A backup runs vzdump and the data mover on the VM's node, and the backup server only follows it, so
Proxmox VE backups do not count against `MAX_CONCURRENT_BACKUPS`. Proxmox VE allows one VM backup at a time on a node,
so one runs at a time on each node, counted by the node that held the VM at the inventory's last scan; the backups of a
job whose VMs are spread over several nodes run side by side. Together with the backups of the other
platforms and backup copies they leave one of the `BACKUP_WORKER_COUNT` workers free for restores and other tasks. Two backups of the same VM never run at once, and a
backup copy counts against `MAX_CONCURRENT_BACKUPS`, since its data moves through the backup server.

A stop from AltaStor goes to the provider, which fails the backup at its next step: at once while it reads the disks,
and right after the thaw when the guest agent freezes the guest. vzdump's own error path then thaws the guest, removes
the snapshot access and the fleecing images, and unlocks the VM, and the session ends stopped. A stop of the PVE task
would not do: PVE sends SIGKILL 5 s after SIGTERM, and vzdump takes the SIGTERM during a freeze for a failed freeze and
goes on until the SIGKILL ends it before its clean-up. The backup server stops the task through PVE only while vzdump
still waits for its global lock, when the node helper cannot pass the stop on, or when the provider has not ended the
task 5 minutes after the stop, and never while the guest freezes. A vzdump task that ends killed all the same, by that
last resort, by `kill -9` or by a stop from the PVE web interface, leaves the VM locked `backup` with its snapshot
access and fleecing images, and a guest it froze may stay frozen; the node helper repairs that before the session ends
(needs abr-pve-backup 1.0.14), the session log says what it did, and the session names what stays with the command
that clears it.

**Following a task.** The backup server follows a backup's or a restore's PVE task through any node of the cluster.
When no node answers, or one answers with an error that says nothing about the task, it tries again, through the next
node, for up to 15 minutes: a node that cannot reach the task's node answers 595 or 596, a pveproxy that restarts 5xx,
and the token that `abr inventory edit --password` replaces 401 until the setup has stored the new one, which the
session then takes. Past that the session fails while the task may still run. A backup asks the provider to end its
run and records the run's end as unknown, which the next backup of the VM checks before it uses the bitmaps. A restore
asks PVE how its task stands: it leaves the VM to a task that still runs or ended OK and names the task, and removes a
new VM only when its task failed. A backup does not start while an AltaStor vzdump run of the same VM still runs on its
node, since that run's files have the names its own would get: it fails and names the task, and the job's retries back
the VM up later. Whether the run still runs is PVE's answer for the task itself: the node's task list can give a task as
running for up to 10 s after it has ended.

## What a backup takes

**Consistency.** vzdump backs up in snapshot mode: the guest goes on running while the backup reads a frozen view of
its disks, and fleecing images keep what the guest overwrites meanwhile. When the VM runs and the QEMU guest agent is
enabled in its options, PVE freezes the guest's file systems while it takes that view, so the backup is file-system
consistent, and application consistent where the guest's freeze hooks or VSS writers take part. PVE thaws the guest
also after a failed freeze. Without the agent the backup is crash consistent, as after a power loss; the backup of a
stopped VM is consistent as it is. A Windows guest with SQL Server or Exchange needs a setting of the agent, see
[SQL Server, Exchange and their own backups](#sql-server-exchange-and-their-own-backups).

Only the current state of the disks is backed up: no PVE snapshots of the VM and no memory state.

| Device | Backup | Restore |
| --- | --- | --- |
| A disk on a PVE storage (`scsi`, `virtio`, `sata`, `ide`) | Full or incremental | To the storage chosen for it |
| EFI disk (`efidisk0`) | Like a disk | Like a disk |
| TPM state (`tpmstate0`) | In full every time, since PVE attaches it only for the backup | Like a disk |
| A physical disk passed through by its path | Like a disk | A new VM gets it as a volume on the storage chosen, with a warning; an in-place restore leaves the VM's physical disk as it is |
| A disk whose line has no `size=` | Like a disk: its size is read from its storage, by the backup and by the inventory. When the storage tells none, the inventory shows the disk as 0 B and the backup fails naming the disk, the reason and `qm disk rescan --vmid <vmid>`; a device passed through without `size=` fails naming `qm set` with `size=` | Like a disk |
| A disk marked `backup=0` | Left out | PVE comments its line out in the restored configuration |
| CD-ROM drive or empty drive | Left out | The drive comes back as configured; its ISO must be on a storage of the target node |
| Unused volumes (`unused0`, ...) | Left out | PVE drops them from the restored configuration |
| PCI and USB devices (`hostpci`, `usb`) | Kept in the configuration | A VM on another node needs the same devices or mappings there to start |

`GET /api/v1/inventories/vms/tree` tells these disks apart before a job runs: a Proxmox VE VM node carries `proxmox`,
with `template` and, per disk, `name`, `storage`, `path` (the volume, or the device path of a physical disk), `format`,
`capacity_bytes`, `backup` (false for a disk marked `backup=0`) and `passthrough`. The web console marks such VMs in
the Inventory and the job form. `proxmox` also gives what a restore to another node needs and what the backup's
consistency depends on: `firmware` (`efi` for OVMF, `bios` for SeaBIOS), `machine` (`null` for PVE's default),
`guest_agent` (whether the configuration turns the QEMU guest agent on), `tags`, `pool`, `ha_state`, and per network
adapter `name`, `model`, `mac`, `bridge`, `vlan` (`null` without a tag), `connected` (false for `link_down=1`) and
`firewall`. The drives and volumes a backup leaves out are listed too, each with `backup` false: `cdrom_drives` with
`name`, `media` (the ISO volume, `none` for an empty drive, `cdrom` for the node's own drive) and `storage`, and
`unused_volumes` with `name`, `storage`, `path` and `capacity_bytes` (`null` when the token may not list the VM's
volumes, as with an inventory set up before the role got `VM.Config.Disk`). `abr inventory list-vms --output json` prints the same.

## SQL Server, Exchange and their own backups

In a Windows guest the QEMU guest agent freezes the file systems through VSS: the VSS writers, those of SQL Server and
Exchange among them, bring their files into a consistent state first, so the backup is application consistent. The agent
also tells the writers what kind of backup it is, and by default it says a **full** one, at every backup, incremental
ones included. That gets in the way of the backups the applications make themselves:

- **SQL Server's differential backups fail.** The VM backup takes the place of SQL Server's last full backup as their
  base, and `BACKUP DATABASE ... WITH DIFFERENTIAL` then ends with error 3035, "a current database backup does not
  exist", until SQL Server's next full backup.
- **SQL Server's log backups are not affected.** The VM backup does not truncate the log, and the log backups restore on
  top of SQL Server's own last full backup as before.
- **Exchange** truncates its transaction logs only after a full or incremental backup that is reported as successful,
  and the agent never reports that, so do not count on VM backups to keep these logs in check.

**Set the agent to copy backups** in every guest whose applications are backed up by a tool of their own. The writers
then prepare their files in the same way, but the VM backup does not count for the applications. In the guest, as an
administrator:

```powershell
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\QEMU Guest Agent VSS Provider' VssOption 5 -Type DWord
```

- 5 is a copy backup and 1 a full one, which is also what the agent takes without a value or with an unknown one.
- The agent reads the value at every freeze, so it holds from the next backup on, without a restart.
- It needs the agent of the VirtIO ISO 0.1.262 or later.
- **Check it after every update of the agent**: the installers of the agent up to 110.2.3 (VirtIO ISO 0.1.302) write 1
  again.
- It applies to every freeze by PVE, not only to AltaStor's: to the backups of PVE's own jobs, and to replications,
  clones and snapshots without RAM of the running VM.
- If SQL Server's differential backups already fail, make a full backup with its own tool after the change.

`msdb` shows how SQL Server saw the VM backups: they have `is_snapshot` 1, and `is_copy_only` 1 once the setting works.

```sql
SELECT database_name, backup_start_date, type, is_snapshot, is_copy_only
FROM msdb.dbo.backupset WHERE is_snapshot = 1 ORDER BY backup_start_date DESC
```

Keep the logs in check inside the guest, as you would without AltaStor: with log backups of the SQL Server databases,
and for Exchange with full or incremental backups by a tool that supports it, such as Windows Server Backup set to *VSS
full Backup*; or with the simple recovery model of SQL Server or the circular logging of Exchange, where losing the
changes since the last backup is acceptable. The value 1 is no way to do it: the agent tells the writers that the backup
is complete right after the thaw, before the disks are read, and also when the backup fails or is stopped later.

AltaStor does not change the setting, since it belongs to the guest. PVE can also leave the freeze out: `freeze-fs=0` in
the VM's guest agent options, which takes effect once the VM was stopped and started. The backups are then only crash
consistent, and each session warns of it.

## What a restore point holds

Per VM (`vm_config` in the manifest): the guest configuration PVE handed to the backup, with its `#qmdump#map` lines,
and the firewall configuration; the parsed configuration, the node, firmware, processors, memory and network adapters
(bridge, MAC address, VLAN, link state); the vzdump task's UPID, the configuration and firewall digests and the power
state the stopped-VM check compares; whether the cluster's HA manager looks after the VM.

Of a running guest also its network as the QEMU guest agent reports it (`guest_network`): the interfaces that have the
MAC address of one of the VM's adapters, with their names and addresses. The agent tells neither DHCP nor gateways nor
DNS servers. When there is nothing, `missing` says why: `vm_not_running`, `agent_off`, `not_permitted` (the token lacks
`VM.GuestAgent.Audit`), `no_answer` or `nothing_reported`. Restores to Proxmox VE do not use it.

Per disk: its configuration key (`scsi0`, `efidisk0`, `tpmstate0`), volume and storage, size, the bitmap asked for and
the one PVE granted, full or incremental, and where its backup is in the repository.

Per point: the cluster's name (`cluster_name`, shown as `vm.cluster` by `abr backup info`), none for a standalone node.

## Recovery

A Proxmox VE restore point is restored to a Proxmox VE inventory only. PVE restores the VM from the guest configuration
the backup recorded, through the provider: for each disk, `nbdkit-abr-plugin` serves the chain of backups that makes up
the disk at the restore point on `/dev/nbdN`, and PVE copies it to a new volume with `qemu-img`, on any storage type.
The backup server changes the guest configuration in the run file for the restore: the name of a new VM, the storage of
each disk, and the bridge and link state of each network adapter.

**As a new VM** (`abr restore start --new-name ... --target-host <node> --datastore <storage>`):

- the VM gets the cluster's next free VMID, new MAC addresses and a new SMBIOS uuid;
- `--datastore` names the storage for its disks, `--datastore-map` the storage for the disks of one source storage, and
  `--disk-datastore "scsi1=<storage>"` one disk by its configuration key, which wins over the mapping;
- `--network-map` moves the adapters of one source bridge to another, and `--nic-network "net1=<bridge>"` one adapter;
- the name must suit PVE: letters, digits and hyphens, in parts separated by dots, up to 63 characters.
- the name must be free in the cluster: PVE itself lets VMs share a name, but a restore as a new VM refuses a name
  that a VM or template of the cluster has, in any letter case. It asks the nodes themselves, so a VM made after the
  inventory's last rescan counts too; for a node that is offline it takes the names the cluster last reported.
  `abr restore start` asks them before it starts the session and is refused with 409 `target_vm_exists` (exit 4),
  as for a name the scan saw; when the cluster does not answer within 10 seconds the start goes by the scan, and the
  session asks again before it makes the VM and fails, naming the VM that has the name.

Before anything is written the restore checks that the node is in the cluster and online, that it has a free kernel
NBD device (the package gives each node 64, and a restore holds one while PVE copies a disk), that every target storage
holds VM disks on that node and is active, and that every mapped bridge exists there. PVE does not list a bridge on
which AltaStor's user (`abr@pve`) has no `SDN.Use`, so such a bridge is refused naming the right and its ACL path
(`/sdn/zones/localnetwork/<bridge>`), not as a bridge the node lacks; when an inventory scan already missed it, the
request is refused the same way instead of as a network not in the inventory. The node then opens the repository
as the restore will, and a repository it cannot reach fails the session before an in-place restore stops the VM or a
new VM is created. A restore that fails or is
stopped removes the VM it had created; when PVE has removed that VM itself, the session says so, and it asks to remove
by hand only what is really left on the node, the VM or the volumes it names. A restore task killed outright (the OOM
killer, `kill -9`) runs none of the provider's cleanup and leaves the kernel NBD devices it read from attached and the
VM locked `create`, which the inventory's token cannot remove; the node helper releases the devices of that run and
unlocks the VM first, the session log says so, and the session names a device it could not release with the
`nbd-client -d` command that does. When PVE cannot copy a disk (`copy failed`, `qemu-img convert ... failed`), the
backup server itself checks the backups of that restore point's chain, as `abr backup verify` does, and when
one fails its CRC32C check the session says the backup data is damaged, names the backup, the disk and the restore
point, and gives PVE's own message after it. Before that check the server asks the node whether it still reaches the
repository; when it does not, the session says the node lost the repository during the copy with the node's reason,
names the share, or the bucket with its endpoint or region, when that reason does not, says that the backup data is
whole when the check found it so, and gives PVE's message after it. When the S3 service refuses the key, or the file
server the host account, the session names that as a restore start does instead. When the node reaches the
repository again by then, or cannot be asked, the session goes by the first error `qemu-img` wrote to the task log and
names the disk that could not be read, the repository and the disk's nbdkit log on the node. A disk that could not be
written is named with its target storage and the error, also when the node lost the repository.

**In place** (`abr restore start --in-place --force`) restores over the VM itself, keeping its VMID, MAC addresses and
SMBIOS uuid, with each disk on the storage the VM keeps it on now. Each storage needs free room for the VM's disks on it
once, since PVE removes them before it writes the restored ones. The VM is turned off first. It is refused, with the VM
left as it is, when the node lacks a bridge one of the VM's network adapters was backed up on (the restored VM could not
start), while the VM is protected or locked, and when the VM with the backup's VMID is no longer named as it was at the
backup, unless it is the empty shell a failed in-place restore leaves (no name and no disks, and nothing else than its
memory, or the backup's SMBIOS uuid). PVE removes the VM's drives and replaces its whole configuration (name, CPU,
memory, network, options, hardware) with an empty one before it writes the restored ones. The server saves the
configuration before the restore, and when PVE's restore task fails it puts it back, all but the drives and the boot
order, each setting it can: the session says what was put back, names whatever was not with its value and PVE's reason
(a setting only root may set, or one the inventory's token has no privilege for: `abr inventory edit --password` gives
it the missing ones), and calls the VM "VM <VMID>, formerly <name>" when the name could not be put back. A VM PVE left
locked is named with `qm unlock <VMID>`. Restoring it again from an intact point brings the drives and the boot order
back, also over a shell an earlier failure left.

A VM that Proxmox VE replicates to another node (storage replication, `pvesr`) gets new disks without the snapshots its
replication goes on from, as with PVE's own restore over a VM. The session warns (`pve_replication_ends`) and names each
replication job and its target node: delete the job and create it again after the restore. Until then the replication
fails, and the other node keeps the copy from before the restore.

The free room of the target storages is also read from the node when the restore starts (in place, from the node the
VM runs on now), and the room check above takes the larger of that figure and the last scan's. On top of it, a restore
onto a thick LVM storage is refused, naming the storage, the node and every figure, when its disks cannot fit in what
the storage has free now plus, in place, what the VM's own volumes there free once PVE removes them. Other storages are
left to the check above; so is, in place, a storage where that freed room is not known (a VM with snapshots, a
cloud-init drive, an unused or sizeless volume of the VM there) and a VM whose configuration the node did not show.
Right before an in-place restore turns the VM off, or a new VM is created, the session makes this last check again
with the storages the disks land on then (in place, where the VM keeps each disk now) and fails without changing any VM
when one has filled up since the start. A node that does not tell its room within 10 seconds, or answers with an error,
leaves the restore to the scan figure as before, with a warning in the server log, and the session then skips its
check too.

`--power-on` starts the VM after the restore; a VM that does not start is restored all the same, with a warning. A
restore's task is followed by its UPID too, so a restore survives a restart of the backup server. Two restores of one
restore point on one node run one after the other. A restore is not limited in bandwidth: PVE applies its datacenter
restore limit to its own backups only.

## The cluster's configuration

The VM backups do not hold the cluster itself: its storages, users, HA, firewall and SDN settings, the nodes' network
and the keys that make them a cluster. An inventory-backup job keeps that configuration in the repositories, and after
a failure AltaStor writes a restore guide from it, for a lost node, a lost cluster, a file changed by mistake or a
damaged cluster database. [InventoryBackup.md](InventoryBackup.md) describes both.

## SMB repositories

The nodes reach an SMB repository with the kernel's SMB client; the tools see an ordinary folder and have no SMB code
of their own.

- **One mount per process.** The provider mounts the share for each `abr-nbd-tool` and `nbdkit` process, in a private
  mount namespace of that process. The node, PVE and other runs never see the mount, and the kernel drops it when the
  process ends, also after a crash or a stopped task, so no mount is left behind.
- **Own connection.** Each process opens its own SMB connection and session (`nosharesock`): a VM with four disks uses
  four connections while it is backed up.
- **Encrypted.** Every mount asks for SMB 3.1.1 with `seal`, SMB encryption.
- **Read-only for restores.** A restore only reads, but the mount covers the whole share, other VMs' backups included,
  so nbdkit gets it read-only.
- **Account and password.** The nodes use the repository's account, or its host account (`--host-user`) when it has
  one. A repository without an account is refused for PVE jobs. The password reaches `mount.cifs` through a pipe, never
  on a command line or in a file.
- **Access control.** The client's own permission checks are off (`noperm`), and every file shows as the node's root
  with modes 0700 and 0600 only to satisfy the tools' folder checks. Who may read or change the backups is decided by
  the share's ACLs for the account the nodes use, and by the private namespace on the node.
- **Locked sessions.** With a host account, or on a share of this server after `abr repo share protect on`, the nodes
  may write only into the session of the running backup, and each session is locked against them once its manifest is
  written (`LockedSessions.md`).

## Encryption keys

A job's encryption key is set with `abr job create` or `abr job edit --set-encryption`, from `ABR_ENCRYPTION_KEY` or a
prompt. The backup server keeps it with the job, encrypted at rest with the backup server's credential key, together with
every earlier key of the job, and each restore point records which key it was written with.

- **Backup.** For each run the key goes to the node helper over SSH and from there to the run's task, which hands it
  to `abr-nbd-tool` on standard input. It never reaches a file or a command line on the node, and leaves the node's
  memory when the run ends.
- **Changing the key.** A new key applies to the backups that follow. The next backup is an active full, with the
  reason `EncryptionKeyChanged`, so each chain is written with one key; earlier restore points keep theirs.
- **Restore.** A restore takes the key the restore point was written with from the job, and hands it to `nbdkit` the
  same way. `abr restore start --encryption-key` gives it by hand, for a point whose job is gone.
- **Losing the key.** Backups cannot be read without their key, and PVE has no copy. Keep the backup server's database and
  credential key backed up, or keep the job's keys elsewhere.

## Tested releases and storages

| What | Tested | Expected, not yet tested |
| --- | --- | --- |
| Proxmox VE | 9.2 | Later 9.x releases, once tested; PVE 8 is not supported |
| VM storages backed up and restored to | LVM-thin, directory storage with raw and qcow2 disks, ZFS, Ceph RBD, thick LVM on iSCSI (shared), ZFS over iSCSI | Other storages that hold VM disk images |
| Fleecing storages | LVM-thin, ZFS sparse and not sparse, directory storage, Ceph RBD, thick LVM on iSCSI, ZFS over iSCSI | |
| Repositories | S3 (MinIO), also with Object Lock, and SMB 3.1.1, both through the backup server | AWS S3 and other S3 services |

A storage type counts as supported once a restore to it has been tested. Restores write through PVE's own `qemu-img`,
so every storage that holds VM disk images is expected to work.

## Settings

| Setting | Default | What it does |
| --- | --- | --- |
| `ALTASTOR_PVE_PACKAGE_PATH` | empty | The abr-pve-backup package the backup server installs on the nodes of its architecture; empty takes the newest for each node's architecture in `tools/abr-pve-backup/` |
| `ALTASTOR_PVE_PARALLEL_DISKS` | 4 | How many disks of one VM the provider backs up at a time |
| `ALTASTOR_PVE_RUN_FILE_MINUTES` | 60 | How long a run file is valid after the backup server writes it |
| `ALTASTOR_PVE_FLEECING_MIN_FREE_MIB` | 1024 | The least free space a thin fleecing storage needs for a backup to start |
| `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` | 900 | How long a disk that is backed up or restored may make no progress before the run is stopped. A large disk gets the time in which 1% of it moves at 1 MB/s, if that is longer; all platforms use the setting |
| `ALTASTOR_S3_READ_THREADS`, `ALTASTOR_S3_READ_AHEAD` | 8, 16 | How nbdkit-abr-plugin on the node reads a restore's chains on an S3 repository: threads fetching and decoding at once, and stored blocks fetched ahead. The same settings serve the tools' restores, synthetic fulls and backup copies |

## Monitoring and logging

Every backup and restore is a session in *Activity* (and `abr session list` / `abr session log`), with its progress and
log: the node, its cluster and the package version, each disk with its bitmap and whether it was backed up in full or incrementally
and why, the PVE task's UPID and the lines of its log that matter, warnings and the cause of a failure. A backup into an
S3 repository with Object Lock says how long the lock holds it ("Object Lock (governance) holds this backup for 8
day(s), until <date>; it cannot be deleted before then"), as the server log does. The PVE task log
on the node holds the provider's own lines, starting with one that names the run's ID. Credentials and encryption keys
are never written to either; on the node they never reach a file, and live only in the node helper's memory until the
task takes them, and then in the processes that use them.

When one disk of a VM fails, the backup fails with the name of that disk and its cause. The disks running beside it are
stopped and those after it do not start; the session names each of them in a warning, such as "drive-scsi1 was not
backed up: not started, since drive-scsi0 failed" (needs abr-pve-backup 1.0.23).

A disk may take as long as it needs while its backup or its copy gets on. One without progress for 15 minutes, longer
for a disk of more than 88 GiB, is stopped, as when the share or the storage of the VM no longer answers: the backup or
restore fails with how far the disk got, and cleans up as after any other failure. At the end of a restored disk the
node may still write much of it from its memory, so that takes the disk's size at 10 MB/s before it counts as a hang.
For backups this needs abr-pve-backup 1.0.31.

## Troubleshooting

| Session says | Look at |
| --- | --- |
| `PVE VMs need an S3 or SMB repository` | Point the job at an S3 or SMB repository, or share the local repository over SMB (`abr repo share add`) |
| `S3 repository ... has no access key and secret key` | A repository of an earlier version that signed in with an AWS profile. Give it both keys with `abr repo edit --name <repo> --access-key <key> --secret-key` |
| `Node ... cannot reach repository ...` | The node could not open the repository, so the run did not start and the VM was left as it is; the rest of the message is what the node got, as the next two rows explain |
| `Node ... cannot use repository ...: The S3 server at ... does not know the access key ...`, or `The manifest of restore point ... cannot be read from repository ...:` with the same causes (or `rejected the request signature`, `denied the access key ...`, `S3 bucket ... does not exist`, `refused the region ...`) | The S3 storage answered and refused the repository's settings, as `abr repo verify` names it: the backup or restore stopped before it wrote or changed anything. A key disabled, deleted or rotated on the storage: give the repository the current key with `abr repo edit --name <repo> --access-key <key> --secret-key` |
| `S3 bucket ... is not accessible at endpoint ...: curlCode: 28` | The network between that node and the S3 endpoint: the node gave up after several attempts to connect |
| `mounting //server/share failed` | The share's account and password, and that every node reaches the share on TCP 445 |
| `mounting //server/share failed: mount error(13): Permission denied. The cause: the file server refuses the host account ...` | The host account's password was changed on the file server: give the repository the current one with `abr repo edit --name <repo> --host-password` |
| `unsupported type 'abr'` in the output of `pvesm` or `pvesh` on a node | The node has no abr-pve-backup package while the cluster has a storage of type abr: a backup on that node installs the package, or remove the package from every node, which removes the storage with the last of them |
| `storage 'abr' does not exist` | The cluster has no abr storage, as after abr-pve-backup was removed from every node: set it up again with `abr inventory edit --password` |
| `does not have the abr-pve-backup package, and this backup server has none` | Put the package on the backup server (`ALTASTOR_PVE_PACKAGE_PATH`), or install it on the node |
| `apt could not install abr-pve-backup ..., since the node could not reach its package repositories` | The node's network to its Debian repositories, or the proxy apt is set to use there: the message names each download that failed and apt's reason, such as `Unable to connect` or `Could not resolve` |
| `apt could not install abr-pve-backup ..., since the node's package lists are older than its repositories` | Run `apt-get update` on the node, then the session again |
| `apt could not install abr-pve-backup ..., since another process held dpkg's lock` | Another apt or dpkg command ran on the node for more than 5 minutes, such as an upgrade; the message names it. Run the session again once it has ended |
| `apt could not install abr-pve-backup ..., since the node's package repositories do not offer what it depends on` | The node's apt sources: nbdkit, nbd-client and cifs-utils come from Debian's main repository |
| `apt could not install abr-pve-backup` otherwise | The errors of apt and dpkg the message gives |
| `Node ... is not one AltaStor knows in this cluster` | Run `abr inventory rescan`, which reads the nodes that joined from the cluster |
| `The TLS certificate of the PVE API ... is not the one AltaStor trusts` | Run `abr inventory rescan`, which reads renewed certificates over SSH |
| `The node is up, but its API service has stopped`, or `A node that is up and refuses the connection has its API service stopped` | The node's API service, `pveproxy`, does not run, and its web console is down as well: start it on the node with `systemctl start pveproxy`, and see `journalctl -u pveproxy` for why it ended |
| `pveproxy on node ... stopped in the reload of Proxmox VE's services`, or `pvedaemon on node ...` | The service ended after the install of abr-pve-backup and did not start again: see its journal on the node, start it as the message says, and run the session or the setup again |
| `The check of the new API token failed` | The cluster is set up again and the inventory has the new token, but the API did not answer to it: once the cause the message gives is fixed, run `abr inventory test` |
| `The PVE API refused AltaStor's API token` | The token was removed or replaced in PVE: set the cluster up again with `abr inventory edit --password` |
| `<node> lost the repository share //<server>/<share> while writing scsi0: ...` | The node lost the SMB share while it wrote the backup (network, file server or share gone); the tool's own error follows. Check that the node reaches the file server on TCP 445 and run the backup again |
| `<node> lost the connection to the S3 storage <endpoint> (bucket <bucket>) while writing scsi0: ...` | The node lost its connection to the S3 endpoint while it wrote the backup (network or S3 service gone); the tool's error follows, without its advice to remove the partial backup by hand, since AltaStor removes what the run wrote. Check that the node reaches the endpoint and run the backup again. A partial backup that AltaStor could not remove is named after the error, with an `aws s3 rm` command for the repository's endpoint, or, under Object Lock, as kept until its retention expires; when the backup server could not reach the storage either, the message says so and gives the same command for once it answers |
| `... has no AltaStor node helper in /etc/pve/priv/abr-node-helper` | The cluster was set up before the backup server used the helper: run `abr inventory rescan`, or set the cluster up again with `abr inventory edit --password` |
| `The node helper on ... could not keep the secrets of ...` | See `journalctl -t abr-node-helper` on that node; `/run/abr` must be writable, and the run file must be there |
| `The SSH connection to <address> broke while running ...: the node closed the connection or stopped answering` | The node at that address did not answer over SSH for 15 seconds, or closed the connection: check the node and the network between it and the backup server on TCP 22, then run the session again |
| `presented SSH host key ..., which is not one of its own host keys` | The node's SSH host key changed outside the cluster's records; check the node, then set the cluster up again |
| `PVE no longer had the dirty bitmap of ...` | Expected after the VM was restarted or stopped, or migrated with its disks moved to another storage: those disks were backed up in full |
| `abr-nbd-tool made no progress for ... seconds`, or `PVE made no progress copying ...` | The disk stood still, so the run was stopped. Check that the repository answers, the network between it and the node, and the storage of the VM's disk on the node. When they are only slow, raise `BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS` |
| `lvcreate ... vm-<vmid>-fleece-0 ... already exists`, after `Block device drive-...-fleecing is in use` in the PVE task log | A vzdump task of the VM was killed outright (SIGKILL, out of memory) and left its fleecing images attached to the VM, which PVE's own clean-up does not detach for a backup provider. The backup server repairs that after the killed task with abr-pve-backup 1.0.14; on an older node, or when the session names what stays, unlock the VM (`qm unlock <vmid>`) and stop and start it; the next backup removes the images |
| `VM is locked (backup)` | A vzdump task of the VM was killed before its clean-up ran, by a stop from the PVE web interface, `kill -9` or the OOM killer, on a node with abr-pve-backup before 1.0.14 or where the session named what stays. On the node: `qm guest cmd <vmid> fsfreeze-status`, and `qm guest cmd <vmid> fsfreeze-thaw` when it says `frozen`; then `qm unlock <vmid>`, and stop and start the VM, which frees its fleecing images at the next backup |
| `... is locked (create) by PVE and has no disks while it is` | The VM is being restored in place, and PVE takes its disks away until the restored ones are written. Start the job again when the restore has ended. When no PVE task of the VM runs, a restore was cut short: run `qm unlock <vmid>` on the node, then restore the VM in place again |
| `what the vzdump task left on VM ... stays` | The node helper could not repair all a killed vzdump task left; each item names the command that clears it |
| `lvcreate ... vm-<vmid>-fleece-0 ... already exists`, without `is in use` in the PVE task log, or `left-over fleecing image ... was not removed` | A vzdump task of the VM was killed between allocating its fleecing images and recording them in the VM's config, so PVE never removes them; also left by a removed VM whose VMID came back. Each backup removes the VM's unrecorded images on its fleecing storage before vzdump starts; a node with abr-pve-backup before 1.0.13, an image the warning names, or images on a storage the job no longer uses need `pvesm free <storage>:vm-<vmid>-fleece-<n>` on the node, for each `vm-<vmid>-fleece-<n>` that `pvesm list <storage> --vmid <vmid>` shows and the VM's config does not name |
| `Fleecing storage ... has ... free` | Free room on that storage, or give the job another one |
| `All ... kernel NBD devices of node ... are in use` | Too many restores at once on that node, or other NBD users; run the restore when one has ended |
| `NBD device(s) ... on node ... are still attached` | A restore task was killed and the node helper could not release its device: run the `nbd-client -d` command the message gives, as root on the node. Until then LVM commands on the node may hang on the device |
| `cannot name a Proxmox VE VM` | Choose a name of letters, digits and hyphens, in parts separated by dots |
| `A VM named ... already exists in Proxmox VE (VM ... on node ...)` | Restore under another name with `--new-name`; the VM named stays as it is |
| `Storage ... does not hold VM disks on node ...` | Restore to a storage that holds VM disks on that node and is enabled there |
| `would land on bridge ..., which node ... does not have` | Map the adapter to a bridge of the target node with `--network-map` or `--nic-network`; an in-place restore takes no mapping, so add the bridge to the node or restore the VM as a new VM |
| `would land on bridge ..., which AltaStor may not use: its Proxmox VE user ... has no SDN.Use on ...` or `Bridge ... is not in inventory ... because AltaStor may not use it` | A PVE ACL takes the bridge away from `abr@pve`: give it `SDN.Use` on that path (for example by removing the ACL entry that restricts it), then rescan the inventory, or map the adapter to another bridge |
| `VM ... is not the VM this job backed up: its SMBIOS UUID is ...` | The job's VM was deleted and another created under its VMID; back the new VM up with a job of its own and remove it from this job |
| `... is locked (create) by PVE and has no name and no disks ...` | An in-place restore of the VM runs, or one was cut short and left the VM locked. Wait for the restore to end; when no PVE task of the VM runs, run `qm unlock <vmid>` on the node and restore the VM in place again |
| `In-place recovery replaces VM ..., which is now named ...` | The VMID belongs to another VM now; restore as a new VM, or rename the VM back if it is the same one |
| `node ... lost repository ... during the copy: ...`, after `the backup data is whole;` when the check on the backup server found it so | The node lost the repository while PVE copied a disk (network, file server or S3 service gone); the node's own reason is named, and the share, or the bucket with its endpoint or region, when that reason does not name it. Check that the node reaches the file server on TCP 445 or the S3 endpoint, then restore again |
| `node ... could not read disk ... from repository ... during the copy (Input/output error)`, with `but reaches it again now` when the repository was back by the check | Most likely the node lost the repository for some minutes (network, file server or S3 service) and PVE gave the copy up. The log the message names, `/var/log/abr/nbdkit-<vmid>-drive-<disk>-<time of the copy>.log` on that node, ends with the reason, such as `Connection timed out`. Restore again |
| `node ... could not write disk ... to storage ... (No space left on device)`, or another reason of that storage | The target storage, not the repository: free room on it or repair it, or restore to another one with `--datastore` |
| `the backup data is damaged: backup ... fails its CRC32C check` | The restore point's backup data is damaged on the repository; run `abr backup verify --id <chain>` to mark the damaged points, and restore from an earlier intact point |
| `PVE had removed the disks of ... before the restore failed` | Restore the VM again from the same restore point once the cause is fixed |
| `start backups of this storage from AltaStor`, `AltaStor restore points are restored from AltaStor` (PVE task log) | The backup or restore was started in PVE; start it from AltaStor |
