# Backing Up And Restoring Server`s State


## Prerequisites

- `abr` installed, pointed at a running server
- somewhere to store the export that isn't the server itself

## 1. Export the catalog

```bash
abr system export --file <path>
```

Prompts for a password twice - this encrypts the file and is
required on import.

For scheduled/scripted exports:

```bash
export ABR_EXPORT_PASSWORD='<password>'
abr system export --file <path>
```

### Inventory credentials

Inventory passwords are stored encrypted in the catalog database, with a key
kept at `/var/lib/altastor-backup/credentials.key` (`ABR_CREDENTIAL_KEY_FILE`).
The export above does not depend on that key: it carries the credentials inside
its own password-protected file, and the new host encrypts them again with its
own key on import.

The key matters only if you copy the raw database files instead of using
export/import. Copy the key file with them; without it the server starts and
logs, for each inventory, that its stored password cannot be decrypted. Such an
inventory does not try that password against vCenter; it reports the same
reason on every connection check, rescan or backup until its password is
entered again (`--password` reads `ABR_INVENTORY_PASSWORD` or prompts for it):

```bash
abr inventory edit --name <name> --password
```

A key file that is there but cannot be used (unreadable by the server's user,
empty, or not a key) is never replaced. The server still starts, logs the path
and the reason, leaves every stored credential as it is and refuses to store a
new password until the file is put back and the server restarted.

### Repository passwords and secret keys

The password of an SMB repository, the secret key of an S3 repository and the
password of a repository's own Samba share are stored encrypted with the same
key file, with the prefix `abr-enc:v1:`. An export carries them like the
inventory credentials. A catalog written by an earlier version keeps them in
plain text: the first start of this version encrypts each one and logs
`Encrypted the stored password or secret key of repository <name>.`; later
starts change nothing.

Without the key file the server logs, for each such repository, that its
password or secret key cannot be decrypted; enter it again with
`abr repo edit --name <name> --password` (SMB) or `--secret-key` (S3). While the
key file cannot be used, a changed password or secret key is not stored
(503 `credential_key_unavailable`), other edits of the repository are, and no
new share is made.

### Two-factor sign-in

The secrets of users with two-factor sign-in are stored encrypted with the same
key file, and an export carries them like the inventory credentials, so the same
authenticator apps and recovery codes work on the new host. If you copy the raw
database files without the key file, the server logs each such user and refuses
codes from their app until the key file is put back; their recovery codes still
work. See `TwoFactorSignIn.md`.

### Backup encryption keys

The keys of encrypted jobs are stored encrypted with the same key file: on the
job, on each restore point written with them, and on the sessions that used
them. Keys a server version before this change stored in clear are encrypted
the next time the server starts. The export above carries them inside its own
password-protected file, like the inventory credentials.

Here the key file matters more than for inventory passwords: if you copy the raw
database files without it, the server cannot read any stored encryption key.
The backups of those jobs are refused, and so is a restore that needs a stored
key, each naming the reason, until the key file is put back. A restore can
still be done by giving the key (`--encryption-key` reads `ABR_ENCRYPTION_KEY`
or prompts for it):

```bash
abr restore start --restore-point <id> --encryption-key ...
```

and new backups of a job start with a key given again:

```bash
abr job edit --name <job> --set-encryption --encryption-key
```

Without the key file, the export and anyone who knows the keys, encrypted
backups cannot be restored. Keep the key file with the database backups, or
export the catalog regularly.

While the key file is there but cannot be used, keys already stored are left as
they are, and a new key -- an encryption key given to a job or to a restore --
is refused rather than stored in clear.

Session tokens are stored only as SHA-256 digests, so they need no key. Server
versions before this change wrote inventory passwords and session tokens in
clear, and MongoDB's slow-query log may still hold copies from that time in
`/var/log/mongodb/mongod.log*`; remove or rotate those files after upgrading.
The same goes for backup encryption keys written by versions before they were
encrypted.

### Going back to an older version

An older server version cannot use the catalog of a newer one. After an upgrade
the stored encryption keys are encrypted, and an older server would hand the
encrypted value to the backup tool as the key: its restores of encrypted
backups fail, and its backups of encrypted jobs are written with the wrong key.
Do not start an older version on the upgraded catalog. To go back:

1. Export the catalog, before upgrading or on the newer version:
   `abr system export --file <path>`.
2. Install the older version with an empty catalog.
3. Import the export there: `abr system import --file <path>`.

The export carries the keys inside its own password-protected file, and the
older server stores them the way it expects. User passwords are the exception:
a version before the salted password hashes cannot check a password the newer
one stored (every password set or changed there, and that of every user who
signed in there). Such users cannot sign in on the older server. An
Administrator who still can gives them a new password with
`abr user edit --name <name> --reset-password`. When no Administrator can, as
is usual when the export was made on the newer version, stop the server,
remove the users (`mongosh backup_db --eval 'db.users.deleteMany({})'`) and
start it again with `ABR_BOOTSTRAP_ADMIN_PASSWORD` set: it creates the first
admin, who adds the other users. Restore points written after the
export are not in it: their files stay in the repository, but the older
server's catalog does not list them.

### Configuration backups in the repositories

The export can also go into a repository, where it survives the server:

```bash
abr system export --repo <name>
```

The server stores it in a folder of its own in the repository, through the disk
tool, as `.abr-catalog/<server ID>/config-<UTC time>`, and keeps the newest 14
made so. A config-backup job does this on a schedule, into one or more
repositories:

```bash
abr job create-config-backup --name Catalog --repo <name> --repo <other> --schedule daily --time 01:00
```

The names of a job's backups end with `-job-<job ID>`. In each repository the
job keeps the newest `--keep` it made itself, 14 by default, so a daily job goes
back two weeks and an hourly one 14 hours. Two jobs never remove each other's,
nor those made by hand.

In an S3 repository with Object Lock each backup is held for the repository's
retention, so it cannot be deleted before it ends; retention removes it then.
The job keeps the password encrypted with the credentials key. `abr system
config-backups --repo <name>` lists what a repository holds without the
password.

Several servers can keep their configuration backups in one repository. Each
has its own folder, and each backup names its server in plain text, by its ID
and host name. A server takes back its own; to take that of another server, name
it with `--from-server <server ID or host name>`. Only a server that holds no
restore point, as a new one that replaces a lost server, takes the backup of the
only other server without that.

### The catalog database

The server does not start without its catalog database. It waits up to
`ALTASTOR_DATABASE_WAIT_SECONDS` (120) for MongoDB at startup and then exits
with the reason. A server that had a catalog keeps its ID in
`catalog-identity.json` next to the credentials key; when the database it finds
is missing or empty, or holds the catalog of another server, it refuses to
start instead of starting over with an empty catalog, which would forget every
job, inventory and restore point.

A server that could not start exits with a failure, so systemd starts it
again after a delay. A MongoDB that was only late needs nothing more.

The server tells systemd the state of its catalog database, which any user can
read without signing in, as the appliance console does:

```bash
systemctl show -p StatusText --value altastor-backup-server
```

| Text | When |
| --- | --- |
| `Waiting for the catalog database` | the server starts, from its first moment, and waits for MongoDB |
| `The catalog database is unavailable` | it gave up waiting or lost MongoDB while starting and exits, or MongoDB stopped answering while it runs |
| `The catalog database is missing. Restore it` | it exits because the database is missing or empty, or holds the catalog of another server |
| `The catalog marker of the server cannot be read` | it exits because `catalog-identity.json` cannot be read |
| empty | the database answers |

A running server asks the database every 10 seconds and gives up on an answer
after 4 seconds, so a lost, hung or returned database shows within 15 seconds.
systemd clears the text when it starts the server again; the new server sends
its first text within a moment of its start. The texts are fixed and never
carry the database address. The service needs `NotifyAccess=main` for systemd
to take them; without `NOTIFY_SOCKET` (a server started by hand) nothing is
sent.

If MongoDB does not start or reports damage, stop the server, copy
`/var/lib/mongodb` aside, run `mongod --repair` as the mongodb user and start
again. If the database cannot be brought back, start the server once with an
empty catalog and restore it from a configuration backup:

```bash
ALTASTOR_START_WITH_EMPTY_CATALOG=1   # in /etc/altastor-backup/server.conf, for one start
systemctl restart altastor-backup
abr repo add ...                      # the repository that holds the configuration backup
abr system import --repo <name>       # or --previous for the one before it, or --backup <name>
```

Remove the setting again afterwards. The server keeps its old server ID, and
after the import the repository record added to read the backup gives way to
the restored record of the same location. Then `abr repo rebuild --all` adds
the sessions taken after the configuration backup.

Without a configuration backup, or without its password, add the repositories
and rebuild the catalog from them:

```bash
abr repo rebuild --all --dry-run
abr repo rebuild --name <name> --adopt-server <server ID the dry run names>
```

Then complete the inventories with `abr inventory edit`, give the jobs the keys
of encrypted chains, and the schedules and retention that no job definitions
held, and enable them with `abr job edit --enabled`.

A local or SMB repository folder that the server cannot write into, such as a
share mounted read-only or one whose file server refuses writes to protect old
backups, is added when it holds backup sessions, with a warning, and marked
read-only (`metadata.read_only`): its sessions can be rebuilt, restored and
browsed, backups into it fail, and the server writes nothing into it, neither
`manifest.abrm` for sessions of 26.11 and earlier, nor the marker, nor the job
definitions. `abr repo verify`, and `abr repo edit` of its connection, keep it
available while it stays so; once the folder can be written again, `abr repo
verify` drops the mark and writes the marker and the missing manifests. A
folder that cannot be written and holds no sessions is refused, as before, and
a repository added writable whose folder later turns read-only fails `abr repo
verify`.

The disk tool reads a repository folder only when its group may not write into
it and others have no access to it (0750 or stricter). A writable folder of
another mode, such as the 0755 that 26.11 left, is narrowed by `abr repo add`;
a folder that cannot be written keeps its mode, so its sessions cannot be
listed and the add is refused, naming the mode and the command that narrows it
(`chmod g=rx,o= <folder>`, after `chgrp` to the service account's group when
the account reads the folder as another user). On a file system mounted
read-only, run it while the file system can be written and mount it read-only
again, or copy the repository into a folder the server can write and add the
copy.

### A server restored from a snapshot or an image backup

A backup server whose VM was brought back from a snapshot or an image backup
starts with the catalog of the moment the copy was taken. Its repositories on
other storage hold everything written since, so the catalog is older than they
are:

- A backup that ran when the copy was taken is `running` in the catalog. When
  it finished afterwards, its session folder holds the manifest and all its
  disk backups: the start registers its restore point from the manifest and
  completes the session, and removes nothing. The restore point says so in
  `recovered` (`by` is `start`). This holds for the backup that took the image
  the server was restored from, too. A session folder without a manifest holds
  an unfinished backup, which the start removes, as after a crash.
- When a repository cannot be read at that start, the server cannot tell the
  two apart: it removes nothing, and the session, `failed`, says that its backup
  could not be checked. `abr repo rebuild` registers it when it is finished.
- The sessions taken after the copy are not in the catalog.
  `abr repo rebuild --all` adds them.
- Restore points that retention removed after the copy are still in the
  catalog. `abr repo rescan` marks them missing.

Do not start the restored server beside the one it replaces: both have the
same server ID and take the same sessions for their own.

### What the server keeps in a repository

Besides the sessions, every repository holds under `.abr-catalog`:

- `repository`, the marker: the repository ID, name and type, and the server
  that added it last, with its host name. `abr repo add` writes it, and `abr
  repo verify` when it is missing. A repository added again takes its ID from it.
- `<server ID>/jobs-<UTC time>`, the job definitions: jobs, inventories,
  repositories, and the GFS marks and recycle bin states of restore points, as
  plain JSON. They are written after backups, at most every 15 minutes, and
  once a day; a last write dated later than the server's clock, as after the
  clock was set back, counts as long ago, so they are written at the next check,
  and documents dated later than the clock are read after the others. The
  newest 14 are kept; under Object Lock an older one also stays until its hold
  ends and goes at the first write after it. `abr repo show-jobs` shows them. They
  hold no key, credential or user name, but whoever can read the repository can
  read the server's host name, the job and VM names, the schedules and the
  inventory addresses.
- `<server ID>/config-<UTC time>-job-<job ID>`, the configuration backups, and
  `<server ID>/config-<UTC time>` those made by hand: the encrypted catalog
  export, with the server, the time and the counts in plain text.

A location another server wrote into within the last two days needs `--force`
in `abr repo add`, and `abr repo verify` warns of every such server. The names of
these objects tell which servers write there, also after one was added with
`--force` and the marker names that one. A server of 26.11 and earlier writes
none of them and is not seen. Servers with the same server ID cannot be told
apart: do not run a clone of a server, or a server restored from a configuration
backup beside the one it replaces.

In an S3 repository with Object Lock the sessions, their manifests, each
document of job definitions and each configuration backup are held for the
repository's retention; the marker
is not held, as `abr repo add` writes it again whenever a server adds the
location. A lock keeps every version as it was written: no held version can be
deleted or overwritten in place, and the earlier versions stay in the bucket.
It does not stop whoever has the repository's S3 key from writing a newer
version of an object, a new marker or a newer document of job definitions, and
the server reads the newest. That is why the marker and the job definitions are
taken no further than the manifests confirm them:

- `abr repo add` takes the repository ID the manifests of the location's
  sessions name. The marker's ID is taken only when a manifest names it too, or
  when the manifests name none; when they name others and not the marker's, the
  repository gets a new ID. A changed or missing marker alone does not change
  the repository ID.
- A rebuild registers the restore points, their IDs, jobs, VMs and chains from
  the manifests, or from the configuration backup with `--use-config-backup`,
  never from the marker or the job definitions.
- What only the job definitions hold comes back as a proposal for the admin: a
  job is disabled until `abr job edit --enabled`, so its schedule and retention
  do nothing before the admin has checked them, and a point the definitions put
  in the recycle bin is kept at least 7 more days, so it can still be undeleted.
  The rebuild report gives the server and the time of the newest document it
  read, under `job_definitions`.
- Another server that wrote lately, by the marker or by the names of its
  objects, makes `abr repo add` refuse the location until `--force`.

In its folder `.abr-inventory` a repository also holds the inventory backups
of the inventory-backup jobs, `abr-inventory-<inventory ID>-<UTC time>-job-<job ID>`: the
configuration of a Proxmox VE cluster, encrypted with the job's password, with
an envelope in front that names the inventory, the cluster and the nodes
([InventoryBackup.md](InventoryBackup.md)).

### Manifests

Each backup session's manifest is stored in its session folder as
`manifest.abrm`, written only by the disk tool, and a copy is kept in the
catalog database. Backups, copies and synthetic fulls read the catalog's copy;
restores read the repository: `manifest.abrm`, or the `manifest.json` of a
session written by 26.11 or earlier when it has no `manifest.abrm`; a restore
from the point's own repository takes the catalog's copy and logs it when the
repository's is damaged or differs from it.
`abr backup verify` and `abr repo verify` compare the two and write a damaged,
missing or changed `manifest.abrm` again from the catalog's copy. What
`abr repo rebuild` or `abr backup import` added to the copy of a point it
recovered, a disk's exact size or the VM's name and id, is no difference. A
repository that does not take a manifest when its session ends leaves the
point marked `manifest_pending`, and the session completes with the warning
`manifest_pending` and the repository's reason, on vSphere, Hyper-V and
Proxmox VE and for a synthetic full or a backup copy; `abr repo verify` and
`abr repo rescan` save it from the catalog's copy, and the dashboard names the
repository until then.

The server gives the sessions written by 26.11 or earlier their
`manifest.abrm` after the upgrade: the disk tool reads their `manifest.json`,
which stays where it is, and for an S3 session the bucket never took, the copy
the server kept. The pass runs a minute after the start, once a day, soon after
a rebuild or an import, and with `abr repo verify` and `abr repo rescan`, which
name the sessions it could not give one.

Restore points record their session folder relative to the repository, so they
are found also when the repository moves; points recorded before get it at
startup.

The catalog keeps the useful part of each manifest with its restore point, in
the same shape for vSphere, Hyper-V and Proxmox VE: `details` with the VM (its
UUID, guest OS, firmware, CPUs, memory, host, cluster and network adapters),
the backup (type, consistency, change tracking, snapshot, transport), the
encryption, the sizes and the disks (name, backup name, store mode, identity,
controller, capacity, sector sizes, change ID), and what only one platform
has under `platform`; the point also records `server_id`, `job_type` and its
parent's session folder. `abr backup info --output json` and the API show them. Points
recorded before get them from the catalog's copy of their manifest at the next
start, or when their manifest is next read.

### Rebuilding the catalog from a repository

`abr repo rebuild` registers the sessions of a repository that the catalog
does not hold, as after the loss of the database, the restore of an older
configuration backup, or a repository moved from another server:

```bash
abr repo rebuild --name <name> --dry-run   # what it would register
abr repo rebuild --name <name>
abr repo rebuild --name <name> --use-config-backup   # with a configuration backup of the repository
abr repo rebuild --all
```

`--all` goes through every repository. One that cannot be read, such as a
repository whose folder is gone or whose share is not mounted, is named with
its error, the others are still rebuilt, and the command ends with a non-zero
exit code.

It lists the whole repository with one call of the disk tool and reads the
manifests of the new sessions with another (`meta_load --recursive`). A third
(`info --recursive`) gives the exact size of the disks of older sessions, whose
manifests only round it, and in an S3 repository with Object Lock until when
each point is held. When only a few sessions of a repository are new, or with a
disk tool without `--recursive`, the manifests are read one a call, a few at a
time (`ALTASTOR_REBUILD_READ_THREADS`, 4). A repository at the mount point of
a disk of its own, whose `lost+found` the server cannot open (ext4 makes it for
root), is listed and read folder by folder without `lost+found`; any other
folder it cannot open still stops the rebuild. The rebuild writes nothing into
the repository, and a second run registers only what is still missing.

- Every restore point keeps the ID, job ID and session ID its manifest names.
  A session written by 26.11 or earlier, whose manifest names no point ID, gets
  one derived from the repository and the session, the same in every run.
- Chains are built by job and VM, not by folder. An incremental links to the
  restore point its manifest names, else to the session it names as its parent,
  else to the newest earlier session of its job and VM, and each link is
  checked: the parent is older, holds every disk the session continues with the
  same capacity, and for Proxmox VE was taken of the guest with the same SMBIOS
  UUID. A session without a checked parent is registered with a broken chain.
  The capacity is compared to the byte, and at the two decimals of a GB when a
  record has no exact one.
- A session with a disk backup missing is registered as missing, and the
  incrementals on it with a broken chain. In a file repository a disk backup
  whose index is left without its data file (.abrd) counts as missing. A
  folder without a manifest, or with one the tool cannot read, is listed and
  not registered.
- Each point gets its backup session back under its own ID, marked as
  recovered, so session lists and reports show it.
- A job or inventory the points refer to and the catalog lacks comes back from
  the newest job definitions that name it: the job with its schedules, retention
  and GFS policy, the inventory with its address. The restore points those list
  get their GFS marks and recycle bin states back, and a point in the bin is
  kept at least 7 more days, so it can still be undeleted.
- What the definitions do not name comes back from the manifests: the inventory
  without address, the job with the name, VMs, compression and encryption of
  its sessions and no schedule. When the repository holds an inventory backup
  of the inventory, the envelope of the newest one gives it its name, cluster
  and nodes, without a password ([InventoryBackup.md](InventoryBackup.md)).
- Either way the job is disabled. Retention deletes none of its restore points,
  and it does not start, until an admin enables it with `abr job edit --enabled`;
  that needs the inventory completed with `abr inventory edit`, the key of an
  encrypted job, and for a job no definitions named a full backup schedule and
  `--retention-days`.
- With `--use-config-backup` the password of a configuration backup of the
  repository is asked for, or taken from `ABR_EXPORT_PASSWORD`. It is the newest
  one of this server, or the one `--previous`, `--backup <name>` and
  `--from-server <server>` name, as for `abr system import`. The restore points, sessions, jobs and inventories it
  recorded for the session folders still in the repository then come back from
  it as they were, with their keys, GFS marks and credentials, without reading
  their manifests, and only the sessions taken after it are read. Jobs from it
  come back disabled. Users, roles and server settings are restored by
  `abr system import --repo` only. Like that command it needs the
  `system.import` permission, a dry run included.
- Sessions written by another server are skipped. A server that holds no
  restore points yet goes on as the server that wrote them: the one that wrote
  the configuration backup, or the one `--adopt-server <server ID>` names.
- The sessions may name another repository ID, such as the one the repository
  had on the lost server; they are registered under the ID of the repository
  record being rebuilt.

Without a configuration backup the keys of encrypted chains come back from you:
`abr backup key add --id <chain>` or `abr job key add --name <job>` tries the
keys on each restore point and keeps the one that opens it. An encrypted job
also needs the key of its next backups (`abr job edit --set-encryption`). A
Proxmox VE inventory gets its API token again when `abr inventory edit` gives it
root's password. The rebuild report names the repositories that had a host
account or a protected share, which you give again.

`abr repo cleanup --name <name> --orphans` removes what interrupted backups
left: session folders with disk data and no manifest.

`abr repo rescan` names the sessions the catalog does not hold and suggests the
rebuild. `abr backup import --path` registers the sessions of one folder the
same way, also those another server wrote.

## 2. Provision the replacement host

Install `abr` and a running server on the replacement host. Catalog is
empty at this point.

## 3. Import the catalog

```bash
abr system import --file <path>
abr system import --repo <name>   # a configuration backup of a repository
```

Prompts for the password from step 1.

- The users in the export replace those of the same name on this server, such
  as the `admin` the fresh install created. Their sessions end, so log in again
  with the password the user had on the exported server. Users the export does
  not name are kept.
- An export that cannot be imported whole (two different users of the same
  name, or a credential key this server cannot use) is refused before anything
  is written.
- A session that ran or waited when the export was taken never comes back as
  running. One this server has is left as it is; any other is recorded as
  ended: failed, canceled when it had not started, stopped when it was being
  stopped, and completed when it is the config-backup session that wrote the
  configuration backup being imported. It is not retried, and what it wrote
  stays in its repository until its chain is deleted.

- Recovered server configuration (if any) is written to a file next to the
  export (`<export>-default.env`, readable only by its owner; when that name is
  taken, `<export>-default-2.env` and so on, so an existing file is never
  overwritten), not applied automatically - paths/ports can differ on the new
  host. Review and merge into `/etc/altastor-backup/server.conf` by hand.
  Secret settings, such as the bootstrap admin password, are not exported:
  they are left as comments to fill in by hand.

## 4. Re-verify repositories

```bash
abr repo list
abr repo verify --name <name>   # for each repository
```

Restore points already show up in `abr restore list` right after import -
`verify` is what confirms the physical storage is actually reachable from
the new host before you rely on it.

## 5. Confirm a restore works

```bash
abr restore list
abr restore start --point-id <id> --target-inventory <name> --target-host <host> --datastore <name> --new-name <name>
```