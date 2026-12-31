# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    REPOSITORIES,
    TASKS,
    catalog_records,
    delete_backup,
    persist_backup,
    persist_task,
)
from python.srv.core.s3_diagnosis import describe_delete_failure, tool_detail
from python.srv.core.server_defaults import env_int
from python.srv.core.storage_tool import (
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
)
from python.srv.core.utils import utc_now
from python.srv.services import audit_service, catalog_events, clock_guard, deleted_backups, repository_disk
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    backup_tree,
    common,
    point_records,
    point_storage,
    replication_session,
    server_time,
    session_records,
)
from python.srv.services.engine.constants import (
    CHAIN_READER_TYPES,
    POINT_CHAIN_BROKEN,
    POINT_DELETING,
    POINT_MISSING,
    POINTS_LEAVING,
)

LOGGER = logging.getLogger(__name__)


_ACTIVE_SESSION_STATES = {"queued", "running", "stopping"}

_RECYCLE_BIN_LOCK = threading.RLock()


def _create_delete_session(backup_id: str, points: list[dict[str, Any]]) -> dict[str, Any]:
    latest = points[-1] if points else {}
    task = {
        "id": str(uuid4()),
        "job_id": None,
        "task_type": "delete",
        "hypervisor_id": None,
        "resource_type": "virtual_machine",
        "resource_external_id": latest.get("vm_id"),
        "status": "running",
        "parameters": {
            "backup_id": backup_id,
            "vm_name": str(latest.get("vm_name") or "").strip() or None,
            "repository_id": latest.get("repository_id"),
            "repository_name": latest.get("repository_name"),
        },
        "result": {"progress": 0},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    session_records._append_task_log(task, level="info", message=f"Started deletion of backup {backup_id}", component="session")
    persist_task(task)
    return task


def _run_delete_session(
    backup_id: str,
    task_id: str,
    *,
    segment_id: str | None,
    force: bool,
    permanently: bool = False,
    user: str | None = None,
    point_ids: set[str] | None = None,
) -> dict[str, Any]:
    try:
        report = delete_backup_chain(
            backup_id,
            segment_id=segment_id,
            force=force,
            progress_callback=lambda update: session_records._update_session_result(task_id, {**update, "log_entry": False}),
            permanently=permanently,
            user=user,
            point_ids=point_ids,
        )
    except ApiError as exc:
        session_records._update_session_result(
            task_id,
            {"progress": 100, "message": str(exc.message), "finished_at": utc_now()},
            status="failed",
        )
        raise
    except Exception as exc:
        LOGGER.exception("Deletion of backup '%s' failed", backup_id)
        session_records._update_session_result(
            task_id, {"progress": 100, "message": str(exc), "finished_at": utc_now()}, status="failed"
        )
        raise

    session_records._update_session_result(
        task_id,
        {
            "progress": 100,
            "message": report.get("message") or "Backup chain deleted",
            "finished_at": utc_now(),
            "delete": report,
        },
        status="completed" if report.get("deleted") else "failed",
    )
    return report


def _sessions_reading_chain(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The restore and file-level restore sessions that are active for a restore point of the chain these points
    make up: the chain must keep its data until they have finished."""
    point_ids = {str(point.get("id") or "") for point in points} - {""}
    return [
        task
        for task in catalog_records(TASKS)
        if isinstance(task, dict)
        and str(task.get("task_type") or "") in CHAIN_READER_TYPES
        and common._session_state(task) in _ACTIVE_SESSION_STATES
        and str((task.get("parameters") if isinstance(task.get("parameters"), dict) else {}).get("point_id") or "")
        in point_ids
    ]


def _segment_of(points: list[dict[str, Any]], segment_id: str | None) -> list[dict[str, Any]] | None:
    return next((segment for segment in point_records._segment_points(points) if segment[0]["id"] == segment_id), None)


def _ensure_chain_not_read(points: list[dict[str, Any]], backup_id: str, segment_id: str | None) -> None:
    what = "segment" if segment_id is not None else "chain"
    reading = replication_session.sessions_reading(str(points[0].get("job_id") or ""), str(points[0].get("vm_id") or ""))
    common._ensure(
        not reading,
        409,
        "backup_chain_in_use",
        f"Replication session {reading[0]['id'] if reading else ''} is reading the restore points of this backup "
        f"chain to update its replica; delete the {what} once that run has finished",
        backup_id=backup_id,
        session_id=reading[0]["id"] if reading else None,
    )
    restoring = _sessions_reading_chain(points)
    if restoring:
        reader = restoring[0]
        until = "that restore has finished" if reader.get("task_type") == "restore" else "that session is closed"
        raise api_error(
            409,
            "backup_chain_in_use",
            f"{CHAIN_READER_TYPES[str(reader.get('task_type'))]} {reader['id']} is reading the restore points of this "
            f"backup chain; delete the {what} once {until}",
            backup_id=backup_id,
            session_id=reader["id"],
        )
    session_records.ensure_nothing_builds_on(_segment_of(points, segment_id) or points, what=what, backup_id=backup_id)


def delete_backup_chain_request(
    backup_id: str, *, segment_id: str | None = None, force: bool = False, wait: bool = True, user: str | None = None
) -> dict[str, Any]:
    chains = point_records.grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    _ensure_chain_not_read(points, backup_id, segment_id)

    task = _create_delete_session(backup_id, points)
    task_id = str(task["id"])

    if wait:
        report = _run_delete_session(backup_id, task_id, segment_id=segment_id, force=force, user=user)
        return {**report, "session_id": task_id}

    thread = threading.Thread(
        target=_run_delete_session,
        args=(backup_id, task_id),
        kwargs={"segment_id": segment_id, "force": force, "user": user},
        name=f"delete-{task_id}",
        daemon=True,
    )
    thread.start()
    return {
        "id": backup_id,
        "session_id": task_id,
        "state": common._session_state(task),
        "deleted": False,
        "restore_point_count": len(points),
        "artifacts_removed": False,
    }


def _point_repository_holds_immutable_backups(point: dict[str, Any]) -> bool:
    repository_id = str(point.get("repository_id") or "")
    if not repository_id:
        return False
    try:
        repository = common.stored_record(REPOSITORIES, repository_id, label="Repository")
    except ApiError:
        return False
    if not is_s3_repository(repository):
        return False
    return immutability_is_enabled(extract_s3_config(repository).get("immutability"))


def _chain_leftover_sessions(job_id: str, vm_id: str, repository: dict[str, Any]) -> list[dict[str, Any]]:
    from python.srv.services.backup_catalog import (
        _interrupted_task_output_location,
        _task_output_is_registered,
    )

    leftovers: list[dict[str, Any]] = []
    for task in task_history.candidates_or_known({"job_id": job_id, "resource_external_id": vm_id, "task_type": "backup"}):
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        if (
            str(task.get("task_type") or "") != "backup"
            or str(task.get("job_id") or "") != job_id
            or str(task.get("resource_external_id") or "") != vm_id
            or str(parameters.get("repository_id") or "") != str(repository.get("id") or "")
            or str(task.get("status") or "") in _ACTIVE_SESSION_STATES
        ):
            continue
        if is_s3_repository(repository):
            if result.get("failure_kind") not in {"interrupted", "ended_by_import"}:
                continue
        else:
            location = _interrupted_task_output_location(task)
            if location is None or not Path(location[1]).exists():
                continue
        if not _task_output_is_registered(str(task.get("id") or "")):
            leftovers.append(task)
    return leftovers


def _remove_empty_chain_folders(folders: set[Path], repository: dict[str, Any]) -> None:
    roots = point_storage._repository_storage_roots(repository)
    for folder in sorted(folders, key=lambda item: len(item.parts), reverse=True):
        current = folder
        while any(root in current.parents for root in roots):
            try:
                if not current.is_dir() or any(current.iterdir()):
                    break
                current.rmdir()
            except OSError:
                break
            LOGGER.info("Removed the empty folder %s that the deleted backup chain left in the repository.", current)
            current = current.parent


def _remove_emptied_point_folders(points: list[dict[str, Any]]) -> None:
    folders: dict[str, set[Path]] = {}
    for point in points:
        chain_folder = point_storage._point_chain_parent_folder(point)
        if chain_folder is not None:
            folders.setdefault(str(point.get("repository_id") or ""), set()).add(chain_folder)

    for repository_id, chain_folders in folders.items():
        repository = REPOSITORIES.get(repository_id)
        if isinstance(repository, dict) and not is_s3_repository(repository):
            _remove_empty_chain_folders(chain_folders, repository)


def _discard_chain_leftovers(points: list[dict[str, Any]]) -> None:
    from python.srv.services.backup_catalog import (
        _interrupted_task_output_location,
        discard_unregistered_output,
    )

    first = points[0] if points else {}
    repository = REPOSITORIES.get(str(first.get("repository_id") or ""))
    job_id, vm_id = str(first.get("job_id") or ""), str(first.get("vm_id") or "")
    if not isinstance(repository, dict) or not job_id or not vm_id:
        return

    folders: set[Path] = set()
    for point in points:
        chain_folder = point_storage._point_chain_parent_folder(point)
        if chain_folder is not None:
            folders.add(chain_folder)

    for task in _chain_leftover_sessions(job_id, vm_id, repository):
        location = _interrupted_task_output_location(task)
        if location is not None and not is_s3_repository(repository):
            folders.add(Path(location[1]).resolve().parent)
        LOGGER.info(
            "Discarding what session %s left in the repository: no restore point of the deleted chain records it.",
            task.get("id"),
        )
        try:
            discard_unregistered_output(task)
        except Exception:
            LOGGER.warning("Could not discard what session %s left in the repository.", task.get("id"), exc_info=True)

    if not is_s3_repository(repository):
        _remove_empty_chain_folders(folders, repository)


def _mark_for_deletion(point_ids: list[str]) -> str | None:
    requested_at = utc_now()
    lock_dates: list[datetime] = []
    for point_id in point_ids:
        record = BACKUPS.get(point_id)
        if not isinstance(record, dict):
            continue
        marked = dict(record)
        marked["status"] = POINT_DELETING
        marked["deletion_requested_at"] = record.get("deletion_requested_at") or requested_at
        persist_backup(marked)
        expires_at = str(marked.get("immutability_expires_at") or "").strip()
        try:
            if expires_at:
                lock_dates.append(server_time._parse_dt(expires_at))
        except (TypeError, ValueError):
            continue
    return max(lock_dates).isoformat() if lock_dates else None


def _unmark_for_deletion(point: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        current = BACKUPS.get(str(point.get("id") or ""))
        if current is None or current.get("status") != POINT_DELETING:
            return
        persist_backup(
            {
                **current,
                "status": point.get("status") or "available",
                "deletion_requested_at": point.get("deletion_requested_at"),
            }
        )


def _refusal_cause(point: dict[str, Any], reason: str) -> str:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    if isinstance(repository, dict) and is_s3_repository(repository):
        return describe_delete_failure(extract_s3_config(repository), reason).message
    return tool_detail(reason) or "the storage gave no reason"


def _storage_refusal_message(
    backup_id: str, refusal: tuple[dict[str, Any], str], refused_points: list[str], kept_for_chain: list[str]
) -> str:
    point, reason = refusal
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    name = (repository or {}).get("name") or point.get("repository_name") or point.get("repository_id")
    cause = _refusal_cause(point, reason)
    held = len(refused_points) + len(kept_for_chain)
    return (
        f"Repository {name} could not delete the data of {len(refused_points)} restore point(s): {cause.rstrip('.')}. "
        f"Their data stays in the repository, and the {held} restore point(s) stay in the catalog marked for "
        "deletion: they cannot be restored or used by a job. The server tries to delete them again every "
        f"{env_int('BACKUPSERVER_DELETE_RETRY_SECONDS')} s; once the repository accepts the deletion, abr backup "
        f"delete --id {backup_id} run again deletes them at once."
    )


def _deleting_point_message(point: dict[str, Any]) -> str:
    requested = point.get("deletion_requested_at")
    if not str(point.get("immutability_expires_at") or "").strip():
        return (
            f"Restore point is being deleted: its removal started on {requested} and part of its data may already "
            "be gone; the server finishes removing it"
        )
    return (
        f"Restore point is waiting for deletion: abr backup delete asked for it on {requested}, and it is "
        f"removed once its Object Lock expires ({point.get('immutability_expires_at')})"
    )


def _deletion_due(point: dict[str, Any], now: datetime) -> bool:
    try:
        return server_time._parse_dt(str(point.get("immutability_expires_at") or "")) <= now
    except (TypeError, ValueError):
        return True


def sweep_deletions() -> None:
    try:
        purge_recycle_bin()
    except Exception:
        LOGGER.exception("Could not delete the restore points whose time in the recycle bin is up")
    retry_pending_deletions()


def retry_pending_deletions(now: datetime | None = None) -> int:
    current = now or server_time._now_utc()
    removed = 0
    for chain_id, points in point_records.grouped_backup_points().items():
        pending = [point for point in points if point.get("status") == POINT_DELETING]
        if not pending:
            continue
        unmounted = point_storage._point_repository_unmounted(pending[-1])
        if unmounted:
            LOGGER.warning("Restore point(s) of backup chain %s waiting for deletion are kept: %s", chain_id, unmounted)
            continue
        removed_here = 0
        held: list[str] = []
        gone: list[dict[str, Any]] = []
        for segment in point_records._segment_points(pending):
            for point in reversed(segment):
                point_id = str(point.get("id") or "")
                if not _deletion_due(point, current):
                    held.append(point_id)
                    break
                try:
                    removal = point_storage._delete_backup_artifacts_from_point(point)
                    if removal:
                        delete_backup(point_id)
                    elif isinstance(removal, point_storage.StorageRefusal) or _point_repository_holds_immutable_backups(
                        point
                    ):
                        held.append(point_id)
                        break
                    else:
                        point_storage._delete_local_point_cache(point)
                        delete_backup(point_id)
                except Exception:
                    LOGGER.exception("Could not remove restore point %s, which is waiting for deletion", point_id)
                    held.append(point_id)
                    break
                gone.append(point)
                removed_here += 1
        _remove_emptied_point_folders(gone)
        removed += removed_here
        if removed_here:
            LOGGER.info(
                "Removed %d restore point(s) of backup chain %s that were waiting for deletion",
                removed_here,
                chain_id,
            )
        refused = [point_id for point_id in held if _deletion_due(BACKUPS.get(point_id) or {}, current)]
        if refused:
            LOGGER.warning(
                "Restore point(s) %s of backup chain %s are waiting for deletion, but the storage still refuses to "
                "delete their data; they are tried again in %d s",
                ", ".join(refused),
                chain_id,
                env_int("BACKUPSERVER_DELETE_RETRY_SECONDS"),
            )
    return removed


def _move_to_recycle_bin(
    backup_id: str,
    points: list[dict[str, Any]],
    days: int,
    *,
    segment_id: str | None,
    gfs_overridden: bool,
    user: str | None,
    progress_callback: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    with _RECYCLE_BIN_LOCK:
        purge_after = deleted_backups.move_to_bin(points, days, user=user)
    LOGGER.info(
        "Moved %d restore point(s) of backup chain %s to the recycle bin; they are deleted for good after %s",
        len(points),
        backup_id,
        purge_after,
    )
    if progress_callback is not None:
        progress_callback({"progress": 100, "message": f"Moved {len(points)} restore point(s) to the recycle bin"})
    result: dict[str, Any] = {
        "id": backup_id,
        "deleted": True,
        "restore_point_count": len(points),
        "artifacts_removed": False,
        "recycle_bin": {"restore_points": len(points), "keep_days": days, "purge_after": purge_after},
        "message": (
            f"Moved {len(points)} restore point(s) to the recycle bin. Their data stays in the repository until "
            f"{purge_after}, when the server deletes it for good; until then they are not restored, copied, verified "
            f"or used by a job. abr backup undelete --id {backup_id} brings them back; abr backup delete --id "
            f"{backup_id} run again deletes them now."
        ),
    }
    if segment_id is not None:
        result["segment_id"] = segment_id
    if gfs_overridden:
        result["gfs_protection_overridden"] = True
    return result


def _undelete_conflicts(points: list[dict[str, Any]], binned: list[dict[str, Any]]) -> list[str]:
    ids = {str(point.get("id") or "") for point in binned}

    def misplaced(chosen: list[dict[str, Any]]) -> set[str]:
        found: set[str] = set()
        for segment in point_records._segment_points(chosen):
            members = {str(point.get("id") or "") for point in segment}
            found.update(
                str(point.get("id") or "")
                for point in segment
                if str(point.get("execution_type") or "") == "Incremental"
                and str(point.get("parent_point_id") or "")
                and str(point.get("parent_point_id") or "") not in members
            )
        return found

    live = [point for point in points if not deleted_backups.in_bin(point)]
    after = [point for point in points if not deleted_backups.in_bin(point) or str(point.get("id") or "") in ids]
    return sorted(misplaced(after) - misplaced(live) - ids)


def undelete_backup_chain(backup_id: str, *, segment_id: str | None = None) -> dict[str, Any]:
    with _RECYCLE_BIN_LOCK:
        points = point_records.grouped_backup_points().get(backup_id)
        if not points:
            raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
        binned = [point for point in points if deleted_backups.in_bin(point)]
        if segment_id is not None:
            binned = next(
                (segment for segment in point_records._segment_points(binned) if str(segment[0].get("id") or "") == segment_id), []
            )
        common._ensure(
            bool(binned),
            409,
            "backup_not_in_recycle_bin",
            (
                f"Restore point {segment_id} does not start a segment of backup chain {backup_id} in the recycle bin"
                if segment_id is not None
                else f"Backup chain {backup_id} has no restore point in the recycle bin: it was deleted for good, "
                "or it was never deleted"
            ),
            backup_id=backup_id,
            segment_id=segment_id,
        )
        conflicts = _undelete_conflicts(points, binned)
        common._ensure(
            not conflicts,
            409,
            "backup_undelete_conflict",
            f"Restore point(s) {', '.join(conflicts)} were taken after these restore points were deleted and build "
            "on older ones; bringing these back would put them into one segment with those, which retention and "
            "segment deletes then cut wrongly, so they stay in the recycle bin",
            backup_id=backup_id,
            restore_point_ids=conflicts,
        )
        brought = deleted_backups.bring_back(binned)
    LOGGER.info("Brought %d restore point(s) of backup chain %s back from the recycle bin", brought, backup_id)
    return {
        "id": backup_id,
        "undeleted_restore_points": brought,
        "message": (
            f"Brought {brought} restore point(s) back from the recycle bin: they can be restored again, and the job's "
            "retention counts them again"
        ),
        "backup": backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[backup_id]),
    }


def purge_recycle_bin(now: datetime | None = None) -> int:
    moment = now or server_time._now_utc()
    due: dict[str, set[str]] = {}
    for chain_id, points in point_records.grouped_backup_points().items():
        for point in points:
            if deleted_backups.purge_due(point, moment):
                due.setdefault(chain_id, set()).add(str(point.get("id") or ""))
    if not due:
        return 0
    block = clock_guard.retention_block()
    if block:
        LOGGER.warning("The recycle bin deleted nothing: %s", block)
        return 0
    purged = 0
    for chain_id, point_ids in due.items():
        with _RECYCLE_BIN_LOCK:
            current = {
                str(point.get("id") or "")
                for point in point_records.grouped_backup_points().get(chain_id) or []
                if deleted_backups.purge_due(point, moment)
            }
            ids = point_ids & current
            if not ids:
                continue
            chain_points = [point for point in point_records.grouped_backup_points()[chain_id] if point["id"] in ids]
            unmounted = point_storage._point_repository_unmounted(chain_points[-1])
            if unmounted:
                LOGGER.warning("Restore point(s) of backup chain %s due to leave the recycle bin are kept: %s", chain_id, unmounted)
                continue
            task = _create_delete_session(chain_id, chain_points)
            persist_task({**task, "trigger": "recycle_bin"})
            audit_service.record_server_start(
                function_id="backup.delete",
                target=audit_service.target_from_path({"backup_id": chain_id}),
                trigger="recycle_bin",
                session_ids=[task["id"]],
                details={"restore_point_ids": sorted(ids)},
            )
            try:
                report = _run_delete_session(
                    chain_id, str(task["id"]), segment_id=None, force=True, permanently=True, point_ids=ids
                )
            except Exception:
                LOGGER.exception("The recycle bin could not delete restore point(s) of backup chain %s", chain_id)
                continue
        if not report.get("deleted"):
            LOGGER.warning(
                "The recycle bin could not delete restore point(s) of backup chain %s for good yet: %s",
                chain_id,
                report.get("message"),
            )
            continue
        purged += len(ids)
        LOGGER.info(
            "The recycle bin deleted %d restore point(s) of backup chain %s for good: %s",
            len(ids),
            chain_id,
            report.get("message") or "their time in the recycle bin is up",
        )
    return purged


def _ensure_data_is_there(repository: dict[str, Any] | None, *, force: bool) -> str | None:
    """Refuse to delete restore points while their data cannot be reached, which would leave it behind.

    With force the restore points of a repository whose disk is gone leave the catalog alone; answers why the disk is
    taken for gone then."""
    lost = repository_disk.missing_disk_message(repository) if repository_disk.is_own_folder(repository) else None
    if lost is None:
        point_storage._ensure_share_mounted(repository)
        return None
    hint = "" if repository_disk.UNREADABLE in lost else ". To remove the restore points from the catalog alone, delete them with --force"
    common._ensure(
        force,
        409,
        "repository_disk_not_mounted",
        f"{lost}{hint}",
        repository=(repository or {}).get("name"),
        path=(repository or {}).get("path"),
    )
    return lost


def _unlinked_points_message(points: list[dict[str, Any]]) -> str:
    ids = ", ".join(str(point.get("id") or "") for point in points)
    repository_id = str(points[0].get("repository_id") or "")
    repository = REPOSITORIES.get(repository_id) or {}
    rescan = (
        f"abr repo rescan --name {repository['name']}" if repository.get("name") else f"abr repo rescan --id {repository_id}"
    )
    told = (
        f"Restore point {ids} of this backup is an incremental"
        if len(points) == 1
        else f"Restore points {ids} of this backup are incrementals"
    )
    return (
        f"{told} linked to no earlier restore point, which the catalog cannot explain: {rescan} marks the chain "
        "broken, and the backup can be deleted after that"
    )


def delete_backup_chain(
    backup_id: str,
    *,
    segment_id: str | None = None,
    force: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    permanently: bool = False,
    user: str | None = None,
    point_ids: set[str] | None = None,
) -> dict[str, Any]:
    chains = point_records.grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    if point_ids is not None:
        points = [point for point in points if str(point.get("id") or "") in point_ids]
        if not points:
            raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    elif segment_id is not None:
        # A segment is one full backup and the incrementals chained onto it —
        # the same grouping `apply_retention_to_chain` uses, keyed by the id of
        # the segment's oldest point (normally the full backup).
        segment = _segment_of(points, segment_id)
        if segment is None:
            raise api_error(
                404, "backup_segment_not_found", "Backup segment not found",
                backup_id=backup_id, segment_id=segment_id,
            )
        points = segment
    with point_records.held_for_deletion(points):
        _ensure_chain_not_read(points, backup_id, segment_id)
        return _delete_points(
            backup_id,
            points,
            segment_id=segment_id,
            whole_chain=segment_id is None and len(points) == len(chains[backup_id]),
            force=force,
            progress_callback=progress_callback,
            permanently=permanently,
            user=user,
            point_ids=point_ids,
        )


def _delete_points(
    backup_id: str,
    points: list[dict[str, Any]],
    *,
    segment_id: str | None,
    whole_chain: bool,
    force: bool,
    progress_callback: Callable[[dict[str, Any]], None] | None,
    permanently: bool,
    user: str | None,
    point_ids: set[str] | None,
) -> dict[str, Any]:
    in_use = [point for point in points if point.get("status") not in POINTS_LEAVING]
    gfs_protected_point_ids = [point["id"] for point in in_use if bool(point.get("gfs_protected"))]
    if gfs_protected_point_ids and not force:
        raise api_error(409, "gfs_protected_backup", "Backup delete would violate GFS protection", backup_id=backup_id)
    if gfs_protected_point_ids:
        LOGGER.warning(
            "Force-deleting GFS-protected backup chain: backup_id=%s segment_id=%s protected_points=%s",
            backup_id,
            segment_id,
            gfs_protected_point_ids,
        )
    inconsistent = [
        point
        for point in in_use
        if point["execution_type"] == "Incremental"
        and not point.get("parent_point_id")
        and point.get("status") not in {POINT_CHAIN_BROKEN, POINT_MISSING}
        and not point_records.starts_chain(point)
    ]
    if inconsistent:
        raise api_error(
            409,
            "inconsistent_backup_chain",
            _unlinked_points_message(inconsistent),
            restore_point_ids=[point["id"] for point in inconsistent],
        )
    keep_days = 0 if permanently else deleted_backups.keep_days()
    if keep_days and in_use:
        return _move_to_recycle_bin(
            backup_id,
            in_use,
            keep_days,
            segment_id=segment_id,
            gfs_overridden=bool(gfs_protected_point_ids),
            user=user,
            progress_callback=progress_callback,
        )
    lost_disks = [
        lost
        for repository_id in dict.fromkeys(str(point.get("repository_id") or "") for point in points)
        if (lost := _ensure_data_is_there(REPOSITORIES.get(repository_id), force=force and point_ids is None))
    ]

    artifacts_removed = True
    retained_points: list[str] = []
    refused_points: list[str] = []
    refusal: tuple[dict[str, Any], str] | None = None

    def _emit(progress: int, message: str) -> None:
        if progress_callback is not None:
            progress_callback({"progress": progress, "message": message})

    kept_for_chain: list[str] = []
    deleted_points: list[dict[str, Any]] = []
    total_points = len(points)
    _emit(0, f"Deleting {total_points} restore point(s)")
    position = 0
    for segment in point_records._segment_points(points):
        held_point_id: str | None = None
        for point in reversed(segment):
            position += 1
            _emit(
                int((position - 1) * 100 / total_points) if total_points else 100,
                f"Deleting restore point {position}/{total_points}",
            )
            point_id = str(point.get("id") or "")
            if held_point_id is not None:
                LOGGER.info(
                    "Keeping restore point %s: restore point %s, which needs it to restore, keeps its data in "
                    "the repository",
                    point_id,
                    held_point_id,
                )
                kept_for_chain.append(point_id)
                continue
            _mark_for_deletion([point_id])
            removal = point_storage._delete_backup_artifacts_from_point(point)
            if removal:
                delete_backup(point["id"])
                deleted_points.append(point)
                continue
            artifacts_removed = False
            if _point_repository_holds_immutable_backups(point):
                LOGGER.error(
                    "Object Lock refused the deletion of backup artifacts; keeping catalog entry for retry: "
                    "point=%s repository=%s",
                    point.get("id"),
                    point.get("repository_id"),
                )
                retained_points.append(point_id)
                held_point_id = point_id
                continue
            if isinstance(removal, point_storage.StorageRefusal):
                LOGGER.error(
                    "The storage refused to delete the data of restore point %s; keeping it in the catalog marked "
                    "for deletion: repository=%s: %s",
                    point_id,
                    point.get("repository_id"),
                    tool_detail(removal.reason),
                )
                refused_points.append(point_id)
                refusal = refusal or (point, removal.reason)
                held_point_id = point_id
                continue
            point_storage._delete_local_point_cache(point)
            delete_backup(point["id"])

    _remove_emptied_point_folders(deleted_points)
    if whole_chain:
        _discard_chain_leftovers(points)

    kept_points = len(retained_points) + len(refused_points) + len(kept_for_chain)
    pending_points = retained_points + refused_points + kept_for_chain
    # A Hyper-V VM may still hold the reference point of the newest backup that went with the chain.
    catalog_events.protection_changed(str(points[0].get("inventory_id") or ""))
    delete_after = _mark_for_deletion(pending_points) if retained_points or refused_points else None
    _emit(100, f"Deleted {total_points - kept_points} of {total_points} restore point(s)")
    immutable_points = len(retained_points)
    result = {
        "id": backup_id,
        "deleted": not kept_points,
        "restore_point_count": len(points),
        "artifacts_removed": artifacts_removed,
    }
    if segment_id is not None:
        result["segment_id"] = segment_id
    if gfs_protected_point_ids:
        result["gfs_protection_overridden"] = True
    if lost_disks and not kept_points:
        result["artifacts_removed"] = False
        result["message"] = f"Catalog entry removed; the data of these backups could not be deleted. {' '.join(lost_disks)}"
        return result
    if not artifacts_removed:
        if immutable_points:
            result["immutable_restore_points"] = immutable_points
            result["retained_restore_point_ids"] = retained_points
            result["delete_after"] = delete_after
        if immutable_points or refused_points:
            result["pending_deletion_restore_point_ids"] = pending_points
        if refused_points:
            result["refused_restore_point_ids"] = refused_points
        if kept_for_chain:
            result["kept_for_chain_restore_point_ids"] = kept_for_chain
        if refusal is not None and not immutable_points:
            result["message"] = _storage_refusal_message(backup_id, refusal, refused_points, kept_for_chain)
            return result
        result["message"] = (
            (
                f"{immutable_points} restore point(s) are still held under S3 Object Lock"
                + (f" until {delete_after}" if delete_after else "")
                + ", so the storage refused to delete their data. They are marked for deletion and removed "
                "automatically once the lock expires; until then they cannot be restored or used by a job."
                + (
                    f" {len(kept_for_chain)} older restore point(s) they need to restore are marked with them."
                    if kept_for_chain
                    else ""
                )
            )
            if immutable_points
            else (
                "Catalog entry removed. Some backup files were outside this repository's storage root "
                "(e.g. an imported/reference chain) and were left untouched to avoid deleting another "
                "repository's data."
            )
        )
    return result
