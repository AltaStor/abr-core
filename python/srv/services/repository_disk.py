# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Whether the disk of a repository is there, or only the folder it is to be mounted at.

A repository in a folder of this server usually lies on a disk of its own. When that disk is not mounted, its folder
is gone or empty, and whatever is written there lands on the system disk, below the mount point.

The server remembers where the file system that holds the repository is mounted. When the folder lies on a file system
mounted higher up later, the disk is missing, unless the newest backups are there, as after a move to another disk.
A folder at the right place is the repository when its marker or one of its backups is in it. One without any of them is
a missing disk or another one: an incremental written there would build on backups that are not there."""

from __future__ import annotations

import errno
import heapq
import logging
import os
from pathlib import Path
from typing import Any

from python.srv.core.mongo_db_wrapper import BACKUPS, CATALOG_LOCK, REPOSITORIES, catalog_records, persist_repository
from python.srv.core.storage_tool import is_file_repository
from python.srv.services import share_mount
from python.srv.services.api_errors import ApiError
from python.srv.services.catalog_folder import CATALOG_FOLDER, MARKER_NAME

logger = logging.getLogger(__name__)

# Where the file system of the repository is mounted, in the metadata of its record
MOUNT_POINT = "mount_point"
NEWEST_POINTS = 5
NOT_THERE = {errno.ENOENT, errno.ENOTDIR}
UNREADABLE = "cannot be opened"


def _metadata(repository: dict[str, Any]) -> dict[str, Any]:
    return dict(repository["metadata"]) if isinstance(repository.get("metadata"), dict) else {}


def _path(repository: dict[str, Any]) -> Path:
    return Path(str(repository.get("path") or "").strip()).expanduser()


def _is_checked(repository: dict[str, Any]) -> bool:
    """Whether the repository is a folder of this server. The mount of a share the server mounts itself is watched on
    its own."""
    return bool(
        is_file_repository(repository)
        and str(repository.get("path") or "").strip()
        and not _metadata(repository).get("managed_mount")
    )


def is_own_folder(repository: dict[str, Any] | None) -> bool:
    """Whether a repository is a folder on a disk of this server, one it shares itself included."""
    if not isinstance(repository, dict):
        return False
    return str(repository.get("type") or "").lower() == "local" or bool(_metadata(repository).get("support_hyperv"))


def _file_system(path: Path, mountinfo: Path | None = None) -> share_mount.Mount | None:
    """The mounted file system that holds a folder. An automatic mount point that waits for its disk is none."""
    mounts = [mount for mount in share_mount.read_mounts(mountinfo) if mount.fstype != "autofs"]
    return share_mount.mount_holding(path.resolve(), mounts)


def mount_point_of(path: str | Path, mountinfo: Path | None = None) -> str | None:
    """Where the file system that holds a folder is mounted, or None when that cannot be read."""
    try:
        holding = _file_system(Path(path).expanduser(), mountinfo)
    except OSError as exc:
        logger.warning("What is mounted at %s cannot be read: %s", path, exc)
        return None
    return str(holding.point) if holding else None


def _backup_folders(repository: dict[str, Any], path: Path, *, newest: int | None = None) -> list[Path]:
    """The folders of the restore points in a repository, one for each point, or those of the newest ones. Points
    already known to be gone say nothing."""
    roots = {path, path.resolve()}
    repository_id = str(repository.get("id") or "")
    points = [
        point
        for point in catalog_records(BACKUPS)
        if str(point.get("repository_id") or "") == repository_id and str(point.get("status") or "") != "missing"
    ]
    if newest is not None:
        points = heapq.nlargest(newest, points, key=lambda item: str(item.get("created_at") or ""))
    folders = []
    for point in points:
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        for disk in artifact.get("disks") or []:
            folder = Path(str((disk or {}).get("abr_path") or ""))
            if roots & {folder, *folder.parents}:
                folders.append(folder)
                break
    return folders


def _advice(name: str) -> str:
    return (
        "Mount the disk, then try again. If the disk was replaced for good, take the folder as it is with: "
        f'abr repo edit --name "{name}" --new-disk'
    )


def _cannot_open(path: Path, name: str, exc: OSError) -> str:
    opened = f"The folder {path} of repository {name} {UNREADABLE} ({exc.strerror or exc})"
    if exc.errno in (errno.EACCES, errno.EPERM):
        return f"{opened}: the backup service may not read it. Give the folder back to the service user (mode 750), then try again"
    if exc.errno == errno.EIO:
        return f"{opened}. Check the disk it lies on, then try again"
    return f"{opened}. {_advice(name)}"


def missing_disk_message(repository: dict[str, Any], mountinfo: Path | None = None) -> str | None:
    """Why the folder of a repository is not the repository now, or None when it is or when nothing speaks against it."""
    if not _is_checked(repository):
        return None
    path = _path(repository)
    name = str(repository.get("name") or repository.get("id") or "")
    # Looking for the marker walks into the folder, which makes an automatic mount happen before the mounts are read
    unreadable: OSError | None = None
    try:
        marked = (path / CATALOG_FOLDER / f"{MARKER_NAME}.abrm").exists()
    except OSError as exc:
        marked, unreadable = False, exc
    try:
        holding = _file_system(path, mountinfo)
    except OSError as exc:
        logger.warning("What is mounted at the folder %s of repository %s cannot be read: %s", path, name, exc)
        holding = None
    if holding is not None and holding.fstype in share_mount.SMB_FILESYSTEMS:
        return None
    try:
        path.stat()
        if unreadable is not None:
            raise unreadable
    except OSError as exc:
        if exc.errno in NOT_THERE:
            return f"The folder {path} of repository {name} does not exist, so its disk may not be mounted. {_advice(name)}"
        return _cannot_open(path, name, exc)
    if holding is None:
        return None
    known = str(_metadata(repository).get(MOUNT_POINT) or "")
    moved_up = bool(known) and Path(known) not in (holding.point, *holding.point.parents)
    if marked and not moved_up:
        return None
    # A few old backups may be left under the mount point, from a time before the disk was mounted there
    folders = _backup_folders(repository, path, newest=NEWEST_POINTS if moved_up else None)
    try:
        found = any(folder.exists() for folder in folders)
    except OSError as exc:
        return _cannot_open(path, name, exc)
    if found or (not folders and (marked or not moved_up)):
        return None
    if moved_up:
        return (
            f"The disk of repository {name} is not mounted at {known}: its folder is on the file system at "
            f"{holding.point} now. {_advice(name)}"
        )
    return (
        f"The folder {path} of repository {name} holds none of its backups, so its disk may not be mounted, or another one "
        f"is. {_advice(name)}"
    )


def remember_mount(repository: dict[str, Any]) -> None:
    """Keep where the disk of a repository is mounted, once it was found there."""
    if not _is_checked(repository):
        return
    repository_id = str(repository.get("id") or "")
    path = str(repository.get("path") or "")
    found = mount_point_of(path)
    if found is None or found == _metadata(repository).get(MOUNT_POINT) or not os.path.isdir(path):
        return
    with CATALOG_LOCK:
        stored = REPOSITORIES.get(repository_id)
        if not isinstance(stored, dict) or str(stored.get("path") or "") != path:
            return
        try:
            persist_repository({**stored, "metadata": {**_metadata(stored), MOUNT_POINT: found}})
        except ApiError as exc:
            # The next session keeps it
            logger.warning("Where repository %s is mounted could not be saved: %s", stored.get("name"), exc.message)
