# Locked backup sessions in SMB repositories

Hyper-V hosts and Proxmox VE nodes write their backups into an SMB repository with an account of the repository. When
that account may change everything in the repository, an attacker who takes over one hypervisor can delete or
overwrite every backup in it.

With locked sessions the hypervisors get an account that may write only into the session of a running backup. Once
the backup is written, the backup server locks the session: the hypervisors keep Read, so restores and incrementals
work as before, and lose every right to change, delete, rename or re-permission what is there. The server's own
account, which never leaves the backup server, keeps full control for retention, synthetic fulls and imports.

## What the lock covers

A hypervisor compromised at some moment cannot damage any session that was locked before that moment.

It does not cover:

- the session being written while the hypervisor is already compromised, and failed sessions until the server
  discards them;
- files the hypervisor opened for writing while the session was open: Windows and Samba check access when a file is
  opened, so such a handle keeps working after the lock. Only a hypervisor compromised during that backup can hold one;
- reading: the hypervisors read every backup in the repository (encrypt the jobs to protect the data), can fill the
  share (use quotas) and can write junk into a session that is open;
- the backup server itself, the repository's own account, and administrators of the file server.

For those, keep a copy in an S3 repository with Object Lock in compliance mode.

## Two ways to turn it on

| | SMB repository on another server | Share of this server |
| --- | --- | --- |
| Turned on by | a host account: `abr repo add` or `abr repo edit` with `--host-user` and `--host-password` | `abr repo share protect on` |
| The hypervisors get | the host account | the share account `abr-smb-xxxxxxxx` |
| The server locks with | the repository's own account, over SMB with `smbcacls` | its service account, on the folder, with POSIX ACLs |
| The storage must | keep NT ACLs: Windows, Samba with `acl_xattr`, or a NAS that passes the repository check | keep POSIX ACLs: ext4, XFS, ZFS with `acltype=posixacl` |

A repository with one account works as before: the hypervisors use that account and nothing is locked. `abr repo info`
says in `session_lock` whether the sessions of a repository are locked, which account the hypervisors use, and how
many sessions are locked, waiting for their first lock, or failed.

## An SMB repository on another server

### The two accounts

| | Repository account (`--username`) | Host account (`--host-user`) |
| --- | --- | --- |
| Used by | the backup server only | Hyper-V hosts and Proxmox VE nodes, for backups, restores and replicas |
| Share permission | Full Control | Change |
| The repository's folder, inherited by everything below | Full Control | Read & execute |
| A session while its backup runs | owner, Full Control | Modify, given by the server |
| A locked session | owner, Full Control | Read & execute |

The two accounts must differ: names that may be one account, such as `CORP\abr` and `abr@corp.example.com`, are
refused. Neither may be an administrator or a Backup Operator on the file server, since their privileges pass over
every ACL with backup-intent opens. The repository check deletes a locked file with backup intent to catch such a host
account. Windows filters the privileges of local accounts out of network logons, so a local account in Backup
Operators cannot use them over SMB anyway; a domain account in that group is refused.

### Preparing the share

Windows file server, with domain accounts:

```powershell
New-Item -ItemType Directory -Path D:\AbrBackups
icacls D:\AbrBackups /inheritance:r /grant:r "BUILTIN\Administrators:(OI)(CI)F" "NT AUTHORITY\SYSTEM:(OI)(CI)F" `
    "CORP\abr-core:(OI)(CI)F" "CORP\abr-hosts:(OI)(CI)RX" "*S-1-3-4:(OI)(CI)RX"
New-SmbShare -Name AbrBackups -Path D:\AbrBackups -CachingMode None `
    -FullAccess "BUILTIN\Administrators", "CORP\abr-core" -ChangeAccess "CORP\abr-hosts"
```

The `S-1-3-4` entry (OWNER RIGHTS) makes owning a file give no extra rights; the server also takes ownership of every
item it locks, so a share that wrongly gives the host account Full stays safe.

Samba, or a NAS that runs it, must keep NT ACLs and a share ACL:

```ini
[AbrBackups]
    path = /srv/abr-backups
    read only = no
    vfs objects = acl_xattr
    map acl inherit = yes
```

```bash
sharesec AbrBackups -R '<core SID>:ALLOWED/0/FULL,<host SID>:ALLOWED/0/CHANGE'
smbcacls //files01/AbrBackups '' -A core.auth --sddl --set-security-info=4 \
    -S 'D:PARAI(A;OICI;FA;;;<core SID>)(A;OICI;0x1200a9;;;<host SID>)'
```

`pdbedit -v <account>` shows an account's SID. For another NAS, the repository check decides whether it can lock.

### Adding the repository

```bash
export ABR_REPO_PASSWORD=... ABR_REPO_HOST_PASSWORD=...
abr repo add --name NAS --type smb --address '\\files01\AbrBackups' \
    --username 'CORP\abr-core' --host-user 'CORP\abr-hosts'
```

Both passwords are stored encrypted and never shown; without the variables the command asks for them. An existing
repository gets its host account with `abr repo edit --name NAS --host-user 'CORP\abr-hosts'`, and the sessions it holds
already are then locked in the background. `abr repo edit --name NAS --no-host-user` removes the host account: the
hypervisors use the repository's account again, new sessions are not locked, and the restore points no longer show a
lock state: the sessions keep the ACL entries that limit the former host account, but the hosts no longer use it, so
nothing protects them. A host account given again, the same or another, locks every session again for it in the
background.

### The repository check

Before a host account is taken, the server proves on the share that sessions can be locked, all over SMB with both
accounts. It runs at `abr repo add`, at an `abr repo edit` that changes the share, an account or a password, in the
SMB connection test of the web UI, and in `abr repo verify`:

1. The repository account makes a folder `abr-lock-check-<hex>` in the repository's folder, with a job folder, a VM
   folder and a session in it, as backups lie, and opens the session for the host account.
2. The host account writes a file and a folder into the session. It must not be able to change the permissions of
   its own file, nor write into the repository's folder, the job folder or the VM folder.
3. The repository account locks the session. The host account must still read it, and be refused an overwrite, a
   delete, a rename, a new file, a permission change and a delete with backup intent.
4. The repository account deletes the probe folder, also after a failed check.

The check takes one to two seconds and about 30 calls. A share that fails is refused, with the first unmet
expectation and its fix, and nothing is stored:

| The check says | Fix |
| --- | --- |
| `the repository's account ... cannot make folders in ...` | Give the repository account share Full and Full Control on the folder |
| `the file server refuses the host account ...: check its password` | The host account's name and password |
| `the host account ... may not open ...: give it share permission Change` | The share permission of the host account |
| `cannot write into a session the repository's account opened for it` | Share Change for the host account, and NT ACLs on the file server (`acl_xattr` on Samba) |
| `may change the permissions of the files it writes, which only share permission Full allows` | Give the host account share Change, not Full |
| `can write into the repository's folder` or `into a folder the repository's account made` | Give the host account only Read & execute on the folder, inherited by everything below |
| `a session cannot be locked on ...: the file server does not keep NT ACLs as written` | The file server keeps no NT ACLs, or refuses the repository account the change of owner |
| `cannot read a locked session, so restores would fail` | Give the host account Read & execute on the folder |
| `could still ... in a locked session` | The file server does not apply the ACLs, or the host account gets more rights through a group |
| `deleted a locked file with backup intent` | Use a host account without backup or restore privileges on the file server |

A passed check keeps the SIDs of both accounts in the repository (`metadata.lock_sids`), so backups do not look them
up again while the names stay the same; `abr repo verify` renews them.

## A share of this server

Every local repository is shared over SMB for the hypervisors (`abr repo share add`). By default Samba serves the
share as the server's own service account, so the share account may change everything in it.

```bash
abr repo share protect on --name "Local-Repo-1"
```

moves the share to the protected mode. Samba then serves it as the share account itself, with `inherit owner = unix
only`, `inherit acls = yes`, masks 0660 and 0770 and `map archive = no`: everything the share account writes still
belongs to the service account, and POSIX ACLs decide what the share account may do.

- It gets Read & execute on the folder and everything in it, which locks every session already there. When the
  repository is the root of a file system of its own, that file system's `lost+found` is left out when it belongs to
  another account and the service account cannot open it, as in the listing of the repository: it holds no backups.
- It may pass through each folder above the repository that belongs to the service account and lets other accounts
  nothing, such as `/var/lib/altastor-backup` above the Initial Repo, since Samba opens the share as that account.
  Such a folder of another owner is refused with the `setfacl` command that opens it.
- For each Hyper-V or Proxmox VE backup the server makes the session folder setgid 2770, with ACL entries that let the
  share account write into it and into what it makes there. Once the hosts have written the backup, it limits the
  account to Read & execute on the session folder, which leaves it 2750, since the disk tool takes the manifest only
  into a folder of 750 or stricter. Once the manifest is written it limits the account to Read on every item and
  others to nothing, which leaves folders 2750 and files 0640, as the server's own tools want them. A session the
  server writes itself (a VMware backup, a backup copy, a synthetic full) is locked the same way.

`protect on` first checks that the file system keeps POSIX ACLs, and after the move runs the share check below; a share
that fails it is put back as it was. A `protect on` refused before the move, for example on a file that belongs to root,
takes back the entries it has given the account as well; the items it reached keep the narrower modes below.
`protect off` moves the share back and takes every entry of the share account off the folders, with a warning that the
account may change and delete every backup again, and the restore points no longer show a lock state until `protect on`
locks the sessions again. The folders are left no wider than 0750 and the files than 0640, so the backups written while
the share was protected still verify and restore. Both are refused while a session uses the repository.
`abr repo share show` has a PROTECTED column, `abr repo share del` (of a share protected or not), `abr repo remove` of a
shared repository and removing the package take the account's entries off the folder, everything in it and the folders
above it that belong to the service user before the account goes, leaving the same modes, and the server puts a
protected share back in its mode when it starts.

### The share check

While a share is protected, `abr repo share check` (and `protect on`) runs a probe session instead of the plain write
test: the server makes `abr-lock-check-<hex>` with a job folder, a VM folder and a session, opens the session, writes a
file and a folder into it through the share as the share account, checks that the account may not write into the
repository's folder, the job folder or the VM folder and that what it wrote belongs to the service account, locks the
session, and the account must then read it and be refused an overwrite, a delete, a rename, a new file and the removal
of a folder.

| The check says | Fix |
| --- | --- |
| `cannot be protected: the file system of ... does not keep POSIX ACLs` | Keep the repository on ext4 or XFS, or set `acltype=posixacl` on its ZFS dataset |
| `may not pass through ..., which belongs to ...` | Run the `setfacl` command it names as root, or keep the repository below folders other accounts may pass |
| `cannot write into a session opened for it` | Samba must serve the share without `force user` and with `inherit acls = yes`: protect it again |
| `can write into the repository's folder ...: Samba still writes into the share as ... (force user)` | Samba did not take the protected mode: check `/etc/altastor-backup/samba-shares.conf` and protect it again |
| `what the share account writes belongs to ..., not to ...` | Samba must serve the share with `inherit owner = unix only` |
| `a session cannot be locked: ...` | An item of the repository belongs to another account: `chown -R` it back to the service account |

## How the server locks a session

For a repository on another server, right after the server makes the session folder it adds one ACL entry that gives
the host account Modify on the folder and everything made in it, sending the DACL alone. Once the manifest is written,
it walks the session, takes ownership of each item as the repository account, then limits every entry of the host
account on it to Read & execute, and reads everything back. The owner changes first because a file server with NFSv4
ACLs, such as Samba on ZFS in TrueNAS SCALE, keeps an entry it is given for an item's owner as the owner's entry, which
moves to the next owner; an item whose owner changes gets its DACL written again for that reason. Each item also gets an entry, ahead of all others, that
denies the host account every right to change it: an entry of a group the host account is in, such as Everyone or
Authenticated Users, would otherwise give it write on the session, whenever an administrator adds it to the
repository's folder. Entries of other accounts and groups stay as they are. The read-back refuses an item without that
entry ahead of every entry that gives write. Then the host account tries to write a file into each folder above the
session, up to the repository's folder: a group entry there would let it rename or delete the folders the backup is
found by, so the lock is recorded as failed, naming the folder, until the group gets no more than Read & execute
there. A lock costs four calls an item and one a folder above it, 150 to 200 ms an item on Samba 4.22 and Windows
Server 2025; a session holds two files a disk and the manifest files.

Sessions the server writes itself (VMware backups, backup copies, synthetic fulls) are never opened for the
hypervisors. A VMware backup locks its session once the manifest is written, as Hyper-V and Proxmox VE backups do.
For a backup copy or a synthetic full, or a session `abr backup import` takes in, the server wakes the background
pass as soon as it is recorded; the pass locks it and records it as locked.

`abr backup import` registers a chain where it lies. A session whose folder is outside the repository's folder, such
as one of another repository, is not locked: the lock would change files the repository's hosts never reach. Its
restore point is recorded `failed` with that reason, the background pass leaves it alone, and `abr repo info` counts
it apart. Copy the chain into the repository's folder and import it from there to have it locked.

`abr backup info` shows the SESSION LOCK of each restore point: `locked`, or `failed` with the reason. A lock that
fails keeps the backup, and the session ends with the warning `session_lock_failed`. The server tries every session
that is not locked again when it starts and every `ALTASTOR_SESSION_LOCK_RETRY_MINUTES` (15); the same pass locks the
sessions a repository held before it got its host account or its protection.

When the hypervisors cannot write into an open session, the backup fails and its error ends with the cause the server
finds by writing into the session as the host account: a password the file server refuses, a share the account may
not open, a session that is not open, or a share permission that only lets it read.

## Requirements and settings

- The backup server needs `smbclient`, `smbcacls` and `rpcclient` (package `smbclient`) for repositories on another
  server, and TCP 445 to the file server, which must offer SMB 3 encryption. Shares of this server need nothing more:
  the server writes the POSIX ACLs itself, without the `acl` package.
- `ALTASTOR_SMB_ACL_CALL_SECONDS` (60) limits each `smbcacls`, `rpcclient` and `smbclient` call.
- `ALTASTOR_SESSION_LOCK_RETRY_MINUTES` (15) is how often the background pass runs.
- The CLI waits up to 15 minutes for an `abr repo add` or `abr repo edit` that runs the repository check, and for
  `abr repo share protect`.
