# File-level restore

File-level restore (FLR) opens a restore point of a VM, shows its file systems, and downloads single files and
folders without restoring the VM. It works for restore points of vSphere, Hyper-V and Proxmox VE VMs in every
repository kind: local folders, SMB shares and S3. Restoring files into a VM comes later.

## How it works

A session is opened on one restore point. The server starts an FLR worker for it: one process per session, which
serves each disk of the point read-only through `nbdkit-abr-plugin` on a Unix socket and opens them with
libguestfs. The appliance finds partitions, LVM, md and LDM volumes and mounts ext4, xfs, btrfs, NTFS, FAT and exFAT
read-only; journal replays go to an overlay in the session's folder, never to the repository. Encrypted guest
volumes (LUKS, BitLocker), ReFS and Storage Spaces are listed with the reason they cannot be read.

The chains are read with the block cache of abr-backup-lib's chain decoder, so random access to a large point does
not decode the same chunks again. A session from S3 is usually ready in seconds; one with TCG (no KVM) is slower.

## Requirements

- nbdkit, Debian's `python3-guestfs` for `/usr/bin/python3`, and the plugin at `ALTASTOR_FLR_PLUGIN`. The server's
  package brings them, since it depends on `python3-guestfs` and `altastor-backup-nbdkit-plugin`. On a server set up
  by hand without them, opening a session answers `503 flr_not_installed` with what is missing.
- `/dev/kvm` for speed, which the service user reaches as a member of the `kvm` group. Without it the appliance runs
  emulated (TCG) and the session says so (`kvm: false`).
- No LVM or md settings on the server. libguestfs brings lvm2 and mdadm, but the disks reach only the appliance,
  never the server's kernel, and the worker activates guest volumes inside the appliance.
- About 1 GiB of memory per session with two disks: the appliance, qemu and the chunk cache.

## Sessions

A session is a record of type `file_browse` in the session catalog. The user who opened it owns it: only that user
and administrators see and use it, and for anyone else it does not exist (`404`). The session list
(`abr session list`) shows it like any other session.

| `file_browse.state` | Meaning |
|---|---|
| `starting` | The worker serves the disks and inspects them (`stage`: disks, launch, inspect, mount) |
| `ready` | The volumes are known and can be browsed |
| `closing` | The session is ending |
| `ended` | Closed by its user, after its idle time or lifetime, or with the server |
| `failed` | It did not open, or its worker ended |

While a session is open, it reads its restore point's chain as a restore does: retention keeps the chain, deleting
it is refused, and an SMB repository's share is neither moved nor unmounted. The session serves one request at a
time; while a download runs, other requests answer `409 flr_session_busy`.

`file_browse.busy` in the session says what holds it: `null` when it takes requests at once, else the download,
search or count that runs, with `request` (`download`, `find` or `size`), `started_at` and `user`. A download adds
`filename`, `format`, `items` and `bytes`, the bytes of the archive made so far; a search or a count adds its time
limit in `seconds`. Requests wait for a search or a count, and are refused during a download, whose `409` carries
`busy` in its details. A client may poll the session for it: reading the session does not count as a request for
its idle time. `busy` is in the answers under `/api/v1/restore/files` only.

Settings in `defaults.env`:

| Setting | Default | |
|---|---|---|
| `ALTASTOR_FLR_SESSIONS_PER_SERVER` | 4 | Open sessions on the server |
| `ALTASTOR_FLR_SESSIONS_PER_USER` | 2 | Open sessions of one user |
| `ALTASTOR_FLR_IDLE_MINUTES` | 30 | A session closes after this long without a request |
| `ALTASTOR_FLR_LIFETIME_HOURS` | 8 | A session closes after this long in any case |
| `ALTASTOR_FLR_DOWNLOAD_LINK_SECONDS` | 300 | How long a download link can be used |
| `ALTASTOR_FLR_OPEN_SECONDS` | 300 | How long opening may take |
| `ALTASTOR_FLR_GUESTFS_MEMORY_MIB` | 512 | The appliance's memory |
| `ALTASTOR_FLR_CACHE_SIZE`, `ALTASTOR_FLR_CACHE_CHUNKS` | 256M, 256 | Decoded chunks each session keeps, at most this size and this many |
| `ALTASTOR_FLR_DIR`, `ALTASTOR_FLR_GUESTFS_CACHE_DIR` | | The sessions' folders and the appliance cache |

When the server stops, its sessions end. At the next start, sessions left open are marked ended and their workers'
folders removed.

## API

Under `/api/v1/restore/files`. Every call needs a session token, except the download link.

| Call | Does | Function |
|---|---|---|
| `POST /sessions` | Opens a restore point: `restore_point_id`, optionally `repository` or `repository_id` of a backup copy, and `encryption_key`. Answers at once with the session in state `starting` | `restore.files_browse` |
| `GET /sessions` | The caller's sessions, every user's for an administrator; `ended=true` adds ended ones | `restore.files_browse` |
| `GET /sessions/{id}` | State, the operating systems and the volumes: ID, device, type, label, size, mount point or drive letter, state and the reason a volume cannot be read | `restore.files_browse` |
| `GET /sessions/{id}/entries` | One page of a folder: `volume`, `path`, `cursor`, `limit` (up to 1,000), sorted by name | `restore.files_browse` |
| `GET /sessions/{id}/entry` | One file or folder, with extended attributes and POSIX ACLs | `restore.files_browse` |
| `POST /sessions/{id}/find` | Search below a folder by name or glob, bounded by `limit` (1,000; up to 10,000) and `seconds` (60; up to 600) | `restore.files_browse` |
| `POST /sessions/{id}/size` | Files, folders and bytes of a selection, bounded by `seconds` | `restore.files_browse` |
| `POST /sessions/{id}/downloads` | A selection (`items`: volume and path, up to 10,000), `format` and `compression`: answers with a one-time link | `restore.files_download` |
| `GET /downloads/{token}` | The archive, streamed as the worker makes it | `restore.files_download` |
| `DELETE /sessions/{id}` | Closes the session | `restore.files_browse` |

A volume is named by its ID in the session (`v1`, `v2` ...) and a path from the volume's root with forward slashes.

### Downloads

A download is one `tar.gz` (a pax tar compressed with gzip) or `zip` of the selection, made while it is sent: nothing
is staged on the server. tar.gz keeps owners, modes, times, extended attributes, POSIX ACLs and hard links; zip keeps
times. Without a format, a selection that is all on Windows drives comes as zip and anything else as tar.gz. zip cannot
hold links, devices or pipes: they are left out, and the session log lists them.

A file's path in the archive is its path in the guest: below its volume's mount point, below `C/` for a drive letter,
and below `volumes/LABEL/` for a volume that has neither. No path leads out of the folder the archive is unpacked in,
whatever mount points, labels and file names the machine has: each dot of a part `.` or `..`, also between
backslashes, becomes `_`, and so does a slash or backslash at the start or the colon of a drive letter there.
`/../etc/x` is `__/etc/x` in the archive. The targets of symbolic links stay as the guest has them.
A link in the place of files of another selected volume is left out of a tar.gz, and the session log lists it. A
volume mounted at `/var/run/disk`, with `/var/run` a link to `/run`, gets a folder `var/run/disk` in the archive; and a
link that the root volume holds below `/srv`, where another volume is mounted, does not replace a file of that volume.

Both formats compress at the fastest level, so that compressing does not hold the download back; `compression: store`
makes a zip without compression. A tar.gz is sent as `application/gzip` and without a `Content-Encoding`, so a client
saves it as it is. The bytes that the session's `busy` counts are those of the compressed archive.

`POST /sessions/{id}/downloads` answers with `url`, `filename` and `expires_at`. The link serves once, within
`ALTASTOR_FLR_DOWNLOAD_LINK_SECONDS`, and needs no session token, so that a browser can start the download with a
plain GET. When it is used, the user who asked for it must still be enabled and allowed `restore.files_download`;
a request that sends a session token must be that user's. A link that is unknown, used or expired answers
`404 link_not_found`. A user holds at most 16 unused links.

A selection that cannot be read answers with an error before the download starts (`404 flr_path_not_found`,
`409 flr_volume_unreadable` ...). A download that breaks off after it started, because a disk cannot be read, ends
the connection without completing the response, so a client never takes a cut archive for a whole one. When the
client goes away, the worker stops writing and the session serves the next request.

## Rights and audit

The functions go to the built-in roles that restore VMs: Administrator, Backup Administrator and Restore Operator.
`restore.files_restore` is reserved for restores into VMs, which come later. See [RBAC.md](./RBAC.md).

Every request is audited like any other, with the VM's name in its target. Opening a session records the restore
point and the session started, and is recorded even when the request says it is a background refresh. Listing,
details and search record the volume, the path and the pattern. A download records two entries: one when the link
is asked for (`details.step: link`) and one when it is used (`details.step: download`), each with the restore point,
the format, the number of paths and the first ten. The session log keeps every path of every download, its end, and
what a zip left out.

## CLI

`abr restore files open | sessions | volumes | ls | find | size | get | close`; see
[AltaStorCLI.md](./AltaStorCLI.md#file-level-restore-commands). The CLI names paths as the guest does
(`/etc/hosts`, `C:/Users`), or by volume ID (`v3:/data`) for a volume the guest does not mount.
