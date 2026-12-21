# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The removal of orphaned sessions from a repository: folders that hold disk backup data and no manifest, as an
interrupted backup leaves them. A rebuild lists them and never registers them, and only abr repo cleanup removes them.

Nothing is removed on a guess. A folder counts only when it is named as a session is, holds no manifest of either
kind, no restore point of the catalog refers to it, no queued or running session writes it and nothing in it changed
for a day. While another server writes into the repository nothing is removed at all.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    TASKS,
    catalog_entries,
    catalog_records,
)
from python.srv.core.storage_tool import (
    StorageToolError,
    is_abr_repository,
    is_s3_repository,
    list_repository_names,
    remove_disk_tool_backup,
    remove_empty_parents,
)
from python.srv.services import repository_catalog, session_manifests
from python.srv.services.api_errors import api_error
from python.srv.services.catalog_folder import server_label

logger = logging.getLogger(__name__)

# A folder this new may belong to a backup that is still being written
MINIMUM_AGE = timedelta(days=1)
# What the server itself writes into a session folder; a folder with anything else is left for the admin
_SESSION_SUFFIXES = (".abri", ".abrd", ".abrm", ".diagnostics.json", ".tmp")
_SESSION_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_FINISHED = {"completed", "completed_with_warnings", "failed", "stopped", "cancelled"}


def _is_session_path(relative: str) -> bool:
    """<job ID>/<VM ID>/<session> or <VM name>/<session>: never the repository itself or a folder above sessions."""
    parts = relative.split("/")
    return len(parts) in (2, 3) and ".." not in parts and bool(_SESSION_ID.match(parts[-1]))


def _referred_folders(repository: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The session folders and session IDs the catalog refers to, in this repository or from any other."""
    folders: set[str] = set()
    session_ids: set[str] = set()
    for point in catalog_records(BACKUPS):
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        session_ids.add(str((point.get("origin") or {}).get("task_id") or ""))
        if str(point.get("repository_id") or "") == str(repository.get("id") or ""):
            folders.add(session_manifests.point_session(point))
        for disk in artifact.get("disks") or []:
            if isinstance(disk, dict):
                folders.add(session_manifests.relative_session(repository, disk.get("abr_path")))
    for task_id, task in catalog_entries(TASKS):
        if str(task.get("status") or "").lower() not in _FINISHED:
            session_ids.add(str(task_id))
    return folders - {""}, session_ids - {""}


def _data_only_folders(root: Path) -> set[str]:
    """The folders of a file repository that hold disk data and no index or manifest, which no listing names."""
    found = set()
    for data in root.rglob("*.abrd"):
        folder = data.parent
        relative = folder.relative_to(root).as_posix()
        if not _is_session_path(relative) or relative.startswith("."):
            continue
        if not any(folder.glob("*.abri")) and not any(folder.glob("*.abrm")):
            found.add(relative)
    return found


def _folder_state(folder: Path) -> tuple[int, float, list[str]]:
    """The size of a session folder, when anything in it last changed, and what in it no server writes."""
    size, newest, foreign = 0, folder.stat().st_mtime, []
    for item in folder.iterdir():
        status = item.lstat()
        newest = max(newest, status.st_mtime)
        if item.is_file() and not item.is_symlink() and item.name.endswith(_SESSION_SUFFIXES):
            size += status.st_size
        else:
            foreign.append(item.name)
    return size, newest, foreign


def find_orphans(repository: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """The orphaned session folders of a repository, and those without a manifest that are kept, each with why."""
    from python.srv.services import catalog_rebuild
    from python.srv.services.engine import chain_import

    abr_path, label = chain_import._import_location(repository, "")
    backups, metadata = list_repository_names(repository, abr_path, recursive=True)
    others = repository_catalog.other_servers_using(repository, metadata)
    if others:
        other = others[0]
        raise api_error(
            409,
            "repository_used_by_another_server",
            f"Server {server_label(other['server_id'], other['server_name'])} wrote into repository "
            f"{repository.get('name')} within the last two days, and its running backups look like orphans from "
            "here: nothing is removed",
            server_id=other["server_id"],
            server_name=other["server_name"],
        )
    sessions = catalog_rebuild.found_sessions(abr_path, label, backups, metadata)
    s3 = is_s3_repository(repository)
    root = None if s3 else Path(str(repository.get("path") or ""))
    candidates = {relative: set(session.disk_names) for relative, session in sessions.items() if not session.has_manifest_object}
    if root is not None:
        for relative in _data_only_folders(root):
            candidates.setdefault(relative, set())
    referred, session_ids = _referred_folders(repository)
    orphans: list[dict[str, Any]] = []
    kept: list[dict[str, str]] = []
    for relative, disks in sorted(candidates.items()):
        if not _is_session_path(relative) or relative in referred or PurePosixPath(relative).name in session_ids:
            continue
        orphan: dict[str, Any] = {"session": relative, "disks": sorted(disks), "bytes": None}
        if root is not None:
            folder = root / relative
            if (folder / session_manifests.LEGACY_MANIFEST_FILE).is_file():
                continue
            try:
                size, newest, foreign = _folder_state(folder)
            except OSError as exc:
                kept.append({"session": relative, "reason": f"the folder cannot be read: {exc}"})
                continue
            if foreign:
                kept.append(
                    {"session": relative, "reason": f"it holds files no backup writes: {', '.join(sorted(foreign)[:3])}"}
                )
                continue
            if time.time() - newest < MINIMUM_AGE.total_seconds():
                kept.append({"session": relative, "reason": "it changed within the last day"})
                continue
            orphan["bytes"] = size
        orphans.append(orphan)
    return orphans, kept


def _remove(repository: dict[str, Any], orphan: dict[str, Any]) -> None:
    abr_path = session_manifests.storage_session(repository, orphan["session"])
    for name in orphan["disks"]:
        remove_disk_tool_backup(repository, abr_path, name, timeout=600)
    if not is_s3_repository(repository):
        # What is left is data without an index and the like, which the tool does not know as a backup
        folder = Path(abr_path)
        if folder.is_dir():
            shutil.rmtree(folder)
        remove_empty_parents(folder.parent, below=Path(str(repository.get("path") or "")))


def cleanup_orphans(repository: dict[str, Any], *, dry_run: bool, only: set[str] | None = None) -> dict[str, Any]:
    """Remove the orphaned sessions of a repository, or with dry_run name them. only restricts the removal to the
    sessions a dry run showed, so nothing that appeared since is removed."""
    if not is_abr_repository(repository):
        raise api_error(422, "invalid_repository", "This repository holds no sessions the server could clean up")
    try:
        orphans, kept = find_orphans(repository)
    except StorageToolError as exc:
        raise api_error(
            502,
            "repository_unreadable",
            f"The sessions of repository {repository.get('name')} cannot be listed: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    removed: list[str] = []
    failed: list[dict[str, str]] = []
    if not dry_run:
        for orphan in orphans:
            if only is not None and orphan["session"] not in only:
                continue
            try:
                _remove(repository, orphan)
            except (StorageToolError, OSError) as exc:
                failed.append({"session": orphan["session"], "message": str(exc)})
                continue
            removed.append(orphan["session"])
            logger.info("Removed the orphaned session %s of repository %s", orphan["session"], repository.get("name"))
    return {
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "dry_run": dry_run,
        "orphans": orphans,
        "orphan_count": len(orphans),
        "kept": kept,
        "removed": removed,
        "failed": failed,
    }


def cleanup_request(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services.engine import point_storage, repository_records

    if not payload.get("orphans"):
        raise api_error(422, "invalid_argument", "Name what to clean up: orphans")
    sessions = payload.get("sessions")
    if sessions is not None and not (isinstance(sessions, list) and all(isinstance(item, str) for item in sessions)):
        raise api_error(422, "invalid_argument", "sessions lists session folders relative to the repository")
    repository = repository_records.stored_repository(record_id=record_id)
    point_storage._ensure_share_mounted(repository)
    return cleanup_orphans(
        repository,
        dry_run=bool(payload.get("dry_run", True)),
        only=set(sessions) if sessions is not None else None,
    )
