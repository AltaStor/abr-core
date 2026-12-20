# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Keeping inventory backups in a repository: the object in its folder .abr-inventory, its Object Lock hold, and the
newest N each job made there.

The folder keeps the objects apart from the sessions and leaves the repository's own folder as it is.
The disk tool makes it, at mode 750, when the first backup is stored, and lists it with list --metadata, which names
the objects without .abrm.
The object is written with the disk tool's meta_save from a file, so a large backup never goes through memory.
In an S3 repository the folder is a key prefix, and with Object Lock the object is held for the repository's
retention, as its backups are; a refused hold fails the backup for that repository.
Retention leaves what Object Lock still holds for a later run; any other refusal to delete is a warning with its cause.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Collection

from python.srv.core.s3_diagnosis import describe_delete_failure, tool_detail
from python.srv.core.storage_tool import (
    StorageToolError,
    apply_repository_immutability,
    extract_s3_config,
    immutability_is_enabled,
    inventory_backup_folder,
    is_s3_repository,
    list_repository_names,
    normalize_immutability_config,
    remove_disk_tool_backup,
    save_metadata,
)

from .envelope import job_of_name, parse_object_name
from .job_settings import DEFAULT_KEEP
from .service import MadeBackup

logger = logging.getLogger(__name__)

SAVE_TIMEOUT_SECONDS = 900
LIST_TIMEOUT_SECONDS = 300
REMOVE_TIMEOUT_SECONDS = 300
# How storages word a delete that a hold refuses: MinIO says WORM, AWS names the object lock
_HOLD_WORDS = re.compile(r"WORM|object lock|locked|retention|legal hold", re.IGNORECASE)
# The hold starts when the object is stored, a while after the time in its name
HOLD_START_MARGIN = timedelta(days=1)


class StoreError(Exception):
    """The backup could not be kept in the repository; the message says what the repository refused."""


@dataclass
class Stored:
    """What became of one backup in one repository."""

    repository_id: str
    repository_name: str
    name: str
    location: str
    size_bytes: int
    object_lock: dict[str, Any] | None
    # Older backups of the inventory that retention removed, and the ones it had to leave
    removed: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "repository_id": self.repository_id,
            "repository_name": self.repository_name,
            "name": self.name,
            "location": self.location,
            "size_bytes": self.size_bytes,
            "object_lock": self.object_lock,
            "removed": list(self.removed),
            "held": list(self.held),
            "warnings": list(self.warnings),
        }


def location(repository: dict[str, Any], name: str) -> str:
    """Where an object is, for messages: a path in a file repository, an s3:// address in an S3 one."""
    if is_s3_repository(repository):
        bucket = str(extract_s3_config(repository).get("bucket") or "")
        return f"s3://{bucket}/{inventory_backup_folder(repository)}/{name}.abrm"
    return f"{inventory_backup_folder(repository)}/{name}.abrm"


def object_lock(repository: dict[str, Any]) -> dict[str, Any] | None:
    """The Object Lock the repository holds its backups under, or None when it has none."""
    if not is_s3_repository(repository):
        return None
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    return config if immutability_is_enabled(config) else None


def stored_names(repository: dict[str, Any], inventory_id: str | None = None) -> list[tuple[str, str, str]]:
    """The inventory backups of a repository as (name, inventory ID, compact time), newest first.

    Raises StorageToolError when the repository cannot be listed.
    """
    where = inventory_backup_folder(repository)
    if not is_s3_repository(repository) and not Path(where).is_dir():
        # The tool refuses a folder that is not there, which only means that no backup was stored yet
        return []
    _, metadata = list_repository_names(repository, where, recursive=False, timeout=LIST_TIMEOUT_SECONDS)
    found = []
    for name in metadata:
        parsed = parse_object_name(name)
        if parsed is not None and (inventory_id is None or parsed[0] == inventory_id):
            found.append((name.removesuffix(".abrm"), parsed[0], parsed[1]))
    return sorted(found, key=lambda entry: (entry[2], entry[0]), reverse=True)


def store_backup(
    repository: dict[str, Any], made: MadeBackup, *, keep: int = DEFAULT_KEEP, jobs: Collection[str] = ()
) -> Stored:
    """Write the object into the repository's folder of inventory backups, hold it, and remove what falls out of the
    newest keep that its job made there.

    The tool makes the folder when it is not there, so the caller makes sure that the share of an SMB repository is
    mounted, or the folder and the object would go onto the server's own disk under the mount point.

    Raises StoreError when the repository does not take the object or refuses its hold.
    A failure to list or to remove older backups is a warning: the new backup is stored.
    """
    keep = max(1, int(keep))
    where = inventory_backup_folder(repository)
    label = f"repository {repository.get('name')}"
    try:
        save_metadata(
            repository, where, made.name, "", source=made.path, timeout=SAVE_TIMEOUT_SECONDS, create_folder=True
        )
    except StorageToolError as exc:
        raise StoreError(f"The inventory backup could not be stored in {label}: {exc}") from exc
    lock = object_lock(repository)
    held_until = None
    if lock is not None:
        try:
            held = apply_repository_immutability(
                repository, where, made.name, retention_days=int(lock["retention_days"]), timeout=SAVE_TIMEOUT_SECONDS
            )
        except StorageToolError as exc:
            raise StoreError(
                f"The inventory backup was stored in {label} as {location(repository, made.name)}, but it could not "
                f"be put under the repository's Object Lock: {exc}"
            ) from exc
        held_until = str((held or {}).get("held_until") or "") or None
    stored = Stored(
        repository_id=str(repository.get("id") or ""),
        repository_name=str(repository.get("name") or ""),
        name=made.name,
        location=location(repository, made.name),
        size_bytes=made.path.stat().st_size,
        object_lock=(
            {"mode": lock["mode"], "retention_days": lock["retention_days"], "held_until": held_until} if lock else None
        ),
    )
    _apply_retention(repository, made, keep, stored, set(jobs))
    logger.info(
        "Stored the inventory backup %s in %s (%d bytes)%s",
        made.name,
        label,
        stored.size_bytes,
        f", held under Object Lock until {held_until}" if held_until else "",
    )
    return stored


def _apply_retention(repository: dict[str, Any], made: MadeBackup, keep: int, stored: Stored, jobs: set[str]) -> None:
    inventory_id = str(made.envelope.get("inventory_id") or "")
    try:
        names = [entry[0] for entry in stored_names(repository, inventory_id)]
    except StorageToolError as exc:
        stored.warnings.append(f"The older backups of this inventory cannot be listed, so none is removed: {exc}")
        return
    if made.name not in names:
        # The listing does not show what was just written, so it cannot be trusted to say what is old
        stored.warnings.append("The new backup is not in the repository's listing, so no older backup is removed")
        return
    own = job_of_name(made.name)
    alone = jobs <= {own}
    counted = [name for name in names if job_of_name(name) == own or (alone and job_of_name(name) not in jobs)]
    new_time = parse_object_name(made.name)[1]
    # Only backups made before this one are removed: after a clock that ran wrong, a later time is not an older backup
    for name in [name for name in counted[keep:] if name != made.name and parse_object_name(name)[1] < new_time]:
        try:
            remove_disk_tool_backup(
                repository, inventory_backup_folder(repository), name, timeout=REMOVE_TIMEOUT_SECONDS
            )
        except StorageToolError as exc:
            if _still_held(repository, name, str(exc)):
                # Object Lock refuses to delete what it still holds: a later run removes it when the hold ends
                stored.held.append(name)
            else:
                stored.warnings.append(
                    f"The older backup {name} could not be removed: {_refusal_cause(repository, exc)}"
                )
            continue
        stored.removed.append(name)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _still_held(repository: dict[str, Any], name: str, reason: str) -> bool:
    """Whether the repository refused to delete because Object Lock still holds the backup: the storage names a hold,
    or the backup is still within the hold the repository's lock gave it when it was stored.

    Only a repository with a lock, or an S3 one whose bucket may hold by its own default, has holds.
    A refusal outside the hold, such as one of an access key that may not delete, is not taken for one, or the
    backups would pile up without a word.
    """
    lock = object_lock(repository)
    if lock is None and not is_s3_repository(repository):
        return False
    if _HOLD_WORDS.search(reason):
        return True
    parsed = parse_object_name(name)
    if lock is None or parsed is None:
        return False
    made_at = datetime.strptime(parsed[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return _now() < made_at + timedelta(days=int(lock["retention_days"])) + HOLD_START_MARGIN


def _refusal_cause(repository: dict[str, Any], exc: StorageToolError) -> str:
    """Why a repository refused to delete, as abr repo verify words it for an S3 one."""
    if is_s3_repository(repository):
        return describe_delete_failure(extract_s3_config(repository), str(exc)).message
    return tool_detail(exc) or "the storage gave no reason"
