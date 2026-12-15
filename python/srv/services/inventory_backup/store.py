# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Keeping inventory backups in a repository: the object in its root, its Object Lock hold, and the newest N.

The object is written with the disk tool's meta_save from a file, so a large backup never goes through memory.
Next to abr-config-backup it is listed by list --metadata, which names it without .abrm.
In an S3 repository with Object Lock the object is held for the repository's retention, as its backups are, and a
refused hold fails the backup for that repository.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from python.srv.core.storage_tool import (
    StorageToolError,
    apply_repository_immutability,
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    list_repository_names,
    normalize_immutability_config,
    remove_disk_tool_backup,
    repository_root,
    save_metadata,
)

from .envelope import parse_object_name
from .job_settings import DEFAULT_KEEP
from .service import MadeBackup

logger = logging.getLogger(__name__)

SAVE_TIMEOUT_SECONDS = 900
LIST_TIMEOUT_SECONDS = 300
REMOVE_TIMEOUT_SECONDS = 300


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
    root = repository_root(repository)
    if is_s3_repository(repository):
        bucket = str(extract_s3_config(repository).get("bucket") or "")
        return f"s3://{bucket}/{root + '/' if root else ''}{name}.abrm"
    return f"{root.rstrip('/')}/{name}.abrm"


def object_lock(repository: dict[str, Any]) -> dict[str, Any] | None:
    """The Object Lock the repository holds its backups under, or None when it has none."""
    if not is_s3_repository(repository):
        return None
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    return config if immutability_is_enabled(config) else None


def stored_names(repository: dict[str, Any], inventory_id: str | None = None) -> list[tuple[str, str, str]]:
    """The inventory backups in the root of a repository as (name, inventory ID, compact time), newest first.

    Raises StorageToolError when the repository cannot be listed.
    """
    _, metadata = list_repository_names(
        repository, repository_root(repository), recursive=False, timeout=LIST_TIMEOUT_SECONDS
    )
    found = []
    for name in metadata:
        parsed = parse_object_name(name)
        if parsed is not None and (inventory_id is None or parsed[0] == inventory_id):
            found.append((name.removesuffix(".abrm"), parsed[0], parsed[1]))
    return sorted(found, key=lambda entry: (entry[2], entry[0]), reverse=True)


def store_backup(repository: dict[str, Any], made: MadeBackup, *, keep: int = DEFAULT_KEEP) -> Stored:
    """Write the object into the root of the repository, hold it, and remove what falls out of the newest keep.

    The caller makes the folder of a file repository one the disk tool takes, as the configuration backups do.

    Raises StoreError when the repository does not take the object or refuses its hold.
    A failure to list or to remove older backups is a warning: the new backup is stored.
    """
    keep = max(1, int(keep))
    root = repository_root(repository)
    label = f"repository {repository.get('name')}"
    try:
        save_metadata(repository, root, made.name, "", source=made.path, timeout=SAVE_TIMEOUT_SECONDS)
    except StorageToolError as exc:
        raise StoreError(f"The inventory backup could not be stored in {label}: {exc}") from exc
    lock = object_lock(repository)
    held_until = None
    if lock is not None:
        try:
            held = apply_repository_immutability(
                repository, root, made.name, retention_days=int(lock["retention_days"]), timeout=SAVE_TIMEOUT_SECONDS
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
    _apply_retention(repository, made, keep, stored)
    logger.info(
        "Stored the inventory backup %s in %s (%d bytes)%s",
        made.name,
        label,
        stored.size_bytes,
        f", held under Object Lock until {held_until}" if held_until else "",
    )
    return stored


def _apply_retention(repository: dict[str, Any], made: MadeBackup, keep: int, stored: Stored) -> None:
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
    locked = object_lock(repository) is not None
    new_time = parse_object_name(made.name)[1]
    # Only backups made before this one are removed: after a clock that ran wrong, a later time is not an older backup
    for name in [name for name in names[keep:] if name != made.name and parse_object_name(name)[1] < new_time]:
        try:
            remove_disk_tool_backup(repository, repository_root(repository), name, timeout=REMOVE_TIMEOUT_SECONDS)
        except StorageToolError as exc:
            if locked:
                # Object Lock refuses to delete what it still holds: a later run removes it when the hold ends
                stored.held.append(name)
            else:
                stored.warnings.append(f"The older backup {name} could not be removed: {exc}")
            continue
        stored.removed.append(name)
