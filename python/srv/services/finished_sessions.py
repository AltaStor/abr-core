# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Backup sessions that an earlier run of the server left open, although the repository holds their finished backup.

A session writes its manifest once all its disk backups are stored, and its restore point enters the catalog after
that. The catalog holds such a session as running in two cases. The server stopped between the two steps. Or the
server was brought back from a copy taken during the backup, a snapshot or an image backup of its VM, while the
repository lies on other storage and kept what the backup wrote after the copy. In both the repository holds a whole
backup, so the session is completed and nothing is removed: its restore point is built from the manifest, as a
rebuild of the repository builds it.

A session folder without a manifest, or without a disk backup its manifest names, holds an unfinished backup, which
the clean-up of interrupted sessions removes. When the repository cannot be read, nothing tells the two apart, and
what the session wrote stays.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, catalog_records, persist_backup
from python.srv.core.storage_tool import (
    StorageToolError,
    condense_disk_tool_message,
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    list_disk_tool_backups,
    read_storage_backup_info,
)
from python.srv.core.utils import utc_now
from python.srv.services import backup_catalog, catalog_events, catalog_rebuild, session_lock, session_manifests
from python.srv.services.engine import job_records, point_records
from python.srv.services.engine.constants import POINT_CHAIN_BROKEN, POINT_MISSING, POINTS_LEAVING

logger = logging.getLogger(__name__)

# How the restore points registered here say they entered the catalog
RECOVERED_BY = "start"
# What a completed session's result takes from its manifest
_RESULT_KEYS = (
    "hypervisor_kind",
    "vm_name",
    "vm_external_id",
    "backup_mode",
    "resolved_backup_type",
    "resolved_backup_reason",
    "parent_point_id",
    "incremental",
    "consistency",
    "consistency_reason",
    "compression_level",
    "compression_ratio",
    "encryption_enabled",
    "processed_bytes",
    "transferred_bytes",
    "logical_bytes",
    "repository_id",
    "repository_type",
)


def install() -> None:
    """Answers for the sessions the server left open in this process: the server calls it when it starts."""
    catalog_events.on_session_left_open(take_finished)


def take_finished(task: dict[str, Any]) -> dict[str, Any] | None:
    """Registers the restore point of a session left open whose finished backup the repository holds.

    Answers the result the completed session reports, under result, and the restore point under point. None when the
    backup is not finished there, and the reason under unknown when the repository could not be read.
    """
    task_id = str(task.get("id") or "")
    if str(task.get("task_type") or "") != "backup" or not task_id or _registered_point(task_id) is not None:
        return None
    location = backup_catalog._interrupted_task_output_location(task)
    if location is None:
        return None
    repository, abr_path = location
    try:
        manifest = session_manifests.load_repository_manifest(repository, abr_path)
    except (session_manifests.ManifestNotFound, session_manifests.ManifestDamaged):
        return None
    except session_manifests.ManifestUnreadable as exc:
        return {"unknown": f"its manifest cannot be read: {_tool_said(exc.__cause__ or exc)}"}
    names = [str(disk.get("abr_backup_name") or "") for disk in manifest.get("disks") or [] if isinstance(disk, dict)]
    names = [name for name in names if name]
    # A manifest of 26.11 and earlier names no session: it does not prove that this session wrote it
    if str(manifest.get("task_id") or "") != task_id or not names:
        return None
    try:
        stored = list_disk_tool_backups(repository, abr_path)
    except StorageToolError as exc:
        return {"unknown": f"its disk backups cannot be listed: {_tool_said(exc)}"}
    missing = [name for name in names if name not in stored or _data_file_gone(repository, abr_path, name)]
    if missing:
        logger.info(
            "Session %s left a manifest in %s, but not the disk backup(s) %s it names: the backup is not finished.",
            task_id,
            abr_path,
            ", ".join(missing),
        )
        return None
    point = _register(task, repository, abr_path, manifest, names)
    return {"result": _session_result(manifest, point), "point": point}


def _tool_said(error: BaseException) -> str:
    return condense_disk_tool_message(error) or type(error).__name__


def _registered_point(task_id: str) -> dict[str, Any] | None:
    for point in catalog_records(BACKUPS):
        origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
        if str(origin.get("task_id") or "") == task_id:
            return point
    return None


def _data_file_gone(repository: dict[str, Any], abr_path: str, name: str) -> bool:
    if is_s3_repository(repository):
        return False
    try:
        os.stat(f"{abr_path}/{name}.abrd")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _parent(manifest: dict[str, Any], repository: dict[str, Any]) -> dict[str, Any] | None:
    """The restore point an incremental session names as the one it builds on, when the catalog holds it and the
    session can build on it."""
    named = BACKUPS.get(str(manifest.get("parent_point_id") or ""))
    if not isinstance(named, dict) or named.get("status") in POINTS_LEAVING:
        return None
    parent = point_records.normalize_backup_point(named)
    if str(parent.get("repository_id") or "") != str(repository["id"]):
        return None
    if str(parent.get("vm_id") or "") != catalog_rebuild.manifest_vm_id(manifest):
        return None
    problem = catalog_rebuild.link_problem(manifest, str(manifest.get("created_at") or ""), parent)
    if problem is not None:
        logger.warning("Session %s cannot build on the restore point it names: %s", manifest.get("task_id"), problem)
        return None
    return parent


def _object_lock_end(repository: dict[str, Any], abr_path: str, names: list[str]) -> str | None:
    """Until when S3 holds the session's disk backups, so that their removal waits as it would have."""
    if not is_s3_repository(repository):
        return None
    if not immutability_is_enabled(extract_s3_config(repository).get("immutability")):
        return None
    ends: list[str] = []
    for name in names:
        try:
            info = read_storage_backup_info(repository, abr_path, name)
        except StorageToolError as exc:
            logger.warning("Could not read until when S3 holds disk backup %s in %s: %s", name, abr_path, exc)
            continue
        if isinstance(info, dict) and info.get("retention_till"):
            ends.append(str(info["retention_till"]))
    return min(ends).replace("Z", "+00:00") if ends else None


def _register(
    task: dict[str, Any], repository: dict[str, Any], abr_path: str, manifest: dict[str, Any], names: list[str]
) -> dict[str, Any]:
    task_id = str(task.get("id") or "")
    repository_id = str(repository["id"])
    point_id, how = catalog_rebuild.recovered_point_id(manifest, repository_id, task_id, set(BACKUPS))
    incremental = catalog_rebuild.manifest_execution_type(manifest) == "Incremental"
    parent = _parent(manifest, repository) if incremental else None
    point = catalog_rebuild.point_from_manifest(
        manifest,
        repository=repository,
        session_abr_path=abr_path,
        point_id=point_id,
        task_id=task_id,
        parent=parent,
        recovered={
            "by": RECOVERED_BY,
            "at": utc_now(),
            "repository_id": repository_id,
            "source": catalog_rebuild.SOURCE_MANIFEST,
            "point_id_from": how,
        },
    )
    if incremental and parent is None:
        point.update(status=POINT_CHAIN_BROKEN, segment_id=point["id"])
        if manifest.get("parent_point_id"):
            point["missing_ancestor_id"] = str(manifest["parent_point_id"])
    elif parent is not None:
        point["chain_id"] = parent.get("chain_id") or point["chain_id"]
        catalog_rebuild.place_details(point, repository)
        if parent.get("status") in (POINT_MISSING, POINT_CHAIN_BROKEN):
            point["status"] = POINT_CHAIN_BROKEN
            point["missing_ancestor_id"] = str(
                (parent.get("status") == POINT_CHAIN_BROKEN and parent.get("missing_ancestor_id")) or parent["id"]
            )
    job = JOBS.get(str(point.get("job_id") or ""))
    key = backup_catalog._resolve_point_encryption_key(
        task, job_records.normalize_job_record(job) if isinstance(job, dict) else None, manifest
    )
    if key:
        point["encryption_key"] = key
    lock_end = _object_lock_end(repository, abr_path, names)
    if lock_end:
        point["immutability_expires_at"] = lock_end
    session_manifests.store_manifest(point["id"], manifest)
    persist_backup(point)
    session_lock.request_lock_pass_for(point)
    logger.warning(
        "Session %s was left open, and %s holds its finished backup: registered restore point %s from its manifest.",
        task_id,
        abr_path,
        point["id"],
    )
    return point


def _session_result(manifest: dict[str, Any], point: dict[str, Any]) -> dict[str, Any]:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    result = {key: manifest[key] for key in _RESULT_KEYS if manifest.get(key) is not None}
    result.update(
        {
            "operation": "backup",
            "progress": 100,
            "point_id": point["id"],
            "restore_point_id": point["id"],
            "backup_id": point.get("chain_id"),
            "session": artifact.get("session") or "",
            "disk_count": artifact.get("disk_count"),
            "registered_from_manifest": True,
            "finished_at": str(point.get("created_at") or utc_now()),
        }
    )
    return result
