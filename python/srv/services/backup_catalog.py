# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASK_LOCK,
    TASKS,
    catalog_entries,
    catalog_records,
    persist_backup,
    persist_job,
    persist_repository,
    persist_task,
)
from python.srv.core.server_defaults import env_int
from python.srv.core.storage_tool import (
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    join_s3_prefix,
    list_disk_tool_backups,
    remove_disk_tool_backup,
    remove_empty_parents,
    repository_cache_root,
    with_smb_type,
)
from python.srv.core.utils import utc_now
from python.srv.services import catalog_events, point_details, session_lock, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_retention,
    job_records,
    object_lock,
    point_records,
    session_records,
)

logger = logging.getLogger(__name__)


def _coerce_string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def _resolve_repository_ids(task: dict[str, Any]) -> list[str]:
    parameters = task.get("parameters")
    if isinstance(parameters, dict):
        ids = _coerce_string_list(parameters.get("repository_ids"))
        if not ids:
            single = parameters.get("repository_id")
            if isinstance(single, str) and single:
                ids = [single]
        if ids:
            return [repo_id for repo_id in ids if repo_id in REPOSITORIES]

    job_id = task.get("job_id")
    job = JOBS.get(str(job_id)) if isinstance(job_id, str) else None
    if isinstance(job, dict):
        normalized_job = job_records.normalize_job_record(job)
        repo_id = str(normalized_job.get("repo_id") or "")
        if repo_id and repo_id in REPOSITORIES:
            return [repo_id]
    metadata = job.get("metadata") if isinstance(job, dict) else None
    if isinstance(metadata, dict):
        ids = _coerce_string_list(metadata.get("repository_ids"))
        if ids:
            return [repo_id for repo_id in ids if repo_id in REPOSITORIES]

        names = _coerce_string_list(metadata.get("repo"))
        if not names:
            names = _coerce_string_list(metadata.get("repository_names"))
        resolved: list[str] = []
        lower_name_map = {
            str(repository.get("name", "")).lower(): repository_id
            for repository_id, repository in catalog_entries(REPOSITORIES)
        }
        for name in names:
            repo_id = lower_name_map.get(name.lower())
            if repo_id:
                resolved.append(repo_id)
        if resolved:
            return resolved

    return []


def _resolve_point_encryption_key(
    task: dict[str, Any], normalized_job: dict[str, Any] | None, result: dict[str, Any]
) -> str | None:
    if not result.get("encryption_enabled"):
        return None
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    key = str(parameters.get("encryption_key") or "").strip()
    if key:
        return key
    job_parameters = normalized_job.get("task_parameters") if isinstance(normalized_job, dict) else None
    if isinstance(job_parameters, dict):
        return str(job_parameters.get("encryption_key") or "").strip() or None
    return None


def _resolve_point_encryption_key_id(
    normalized_job: dict[str, Any] | None, key: str | None
) -> int | None:
    if not key:
        return None
    job_parameters = normalized_job.get("task_parameters") if isinstance(normalized_job, dict) else None
    if not isinstance(job_parameters, dict):
        return None
    for entry in job_parameters.get("encryption_keys") or []:
        if isinstance(entry, dict) and str(entry.get("key") or "") == key:
            try:
                return int(entry.get("key_id"))
            except (TypeError, ValueError):
                return None
    return None


def _build_placements(task: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    finished_at = result.get("finished_at") or utc_now()
    disk_paths = [
        str(disk.get("destination_path"))
        for disk in result.get("disks", [])
        if isinstance(disk, dict) and disk.get("destination_path")
    ]
    base_placement = {
        "status": "available",
        "present": True,
        "created_at": finished_at,
        "manifest_path": result.get("manifest_path"),
        "backup_root": result.get("backup_root"),
        "disk_paths": disk_paths,
    }

    repository_ids = _resolve_repository_ids(task)
    if repository_ids:
        placements: list[dict[str, Any]] = []
        for repository_id in repository_ids:
            repository = REPOSITORIES.get(repository_id)
            if not isinstance(repository, dict):
                continue
            placement = dict(base_placement)
            placement.update(
                {
                    "repository_id": repository_id,
                    "repository_name": repository.get("name"),
                    "repository_type": repository.get("type"),
                    "location_hint": repository.get("path"),
                }
            )
            placements.append(placement)
        if placements:
            return placements

    if result.get("backup_root") or result.get("manifest_path") or disk_paths:
        placement = dict(base_placement)
        placement.update(
            {
                "repository_id": None,
                "repository_name": None,
                "repository_type": "filesystem-path",
                "location_hint": result.get("backup_root") or result.get("manifest_path"),
            }
        )
        return [placement]

    return []


def _resolve_size_bytes(result: dict[str, Any]) -> int | None:
    # `transferred_bytes` is what the engine actually wrote for THIS backup
    # (the whole disk for a full, only the changed blocks for an incremental
    # -- see run_vcenter_backup). `processed_bytes` is the read-side estimate,
    # used as a fallback when the write-side figure wasn't tracked (e.g. an
    # engine that predates this field). Without this, the catalog fell back to
    # scanning `artifact.disks[].destination_path`, which is blank for `.abr`
    # stores and left every point -- full or incremental -- showing the same
    # near-empty manifest-only size.
    for field_name in ("transferred_bytes", "processed_bytes"):
        raw = result.get(field_name)
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
    return None


# Public because the manifest-import path in engine/chain_import resolves the same two
# fields from the same payload shape, and this module already owns the rule.
def resolve_logical_size_bytes(result: dict[str, Any]) -> int | None:
    """The real, uncompressed size behind this backup, as abr-vmdk-tool counted
    it (`raw_data_size`, empty blocks excluded). None on an engine that doesn't
    report it -- the UI shows the stored size alone rather than guessing."""
    raw = result.get("logical_bytes")
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def resolve_compression_ratio(result: dict[str, Any]) -> float | None:
    """Stored / logical for this backup. Recomputed from the two sizes when the
    engine reported them but not the ratio, so an older manifest that carries
    only the byte counts still yields one."""
    raw = result.get("compression_ratio")
    if raw not in (None, ""):
        try:
            ratio = float(raw)
        except (TypeError, ValueError):
            ratio = None
        if ratio is not None and 0 < ratio <= 1:
            return round(ratio, 6)

    logical = resolve_logical_size_bytes(result)
    stored = _resolve_size_bytes(result)
    if logical and stored is not None and stored >= 0:
        return round(stored / logical, 6)
    return None


def _resolve_compression_level(result: dict[str, Any]) -> int | None:
    raw = result.get("compression_level")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _relock_hint(record: dict[str, Any]) -> str:
    name = str(record.get("repository_name") or "").strip()
    target = f'--name "{name}"' if name else f"--id {record.get('repository_id')}"
    return f"Run abr repo apply-immutability {target} to hold the stored backups again"


def _record_session_warning(
    task: dict[str, Any], message: str, *, component: str = "retention", **details: Any
) -> None:
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    warnings.append({"message": message, **{k: v for k, v in details.items() if v}})
    task["warnings"] = warnings
    session_records._append_task_log(task, level="warn", message=message, component=component)


def _report_clock_anomalies(task: dict[str, Any], chain_id: str, retention_days: int) -> None:
    for anomaly in chain_retention.chain_clock_anomalies(chain_id):
        point_id = str(anomaly.get("point_id") or "")
        if anomaly.get("kind") == "ahead_of_server_clock":
            message = (
                f"Restore point {point_id} is dated {anomaly.get('created_at')}, which is ahead of this "
                f"server's time ({anomaly.get('server_time')}). Retention is measured from that date, so "
                f"the point can outlive the job's retention of {retention_days} day(s) until the clock "
                "catches up. Check the clock on this server."
            )
        else:
            message = (
                f"Restore point {point_id} is dated {anomaly.get('created_at')}, earlier than the restore "
                f"point it chains onto ({anomaly.get('parent_point_id')}, dated "
                f"{anomaly.get('parent_created_at')}). The chain no longer follows the dates, which "
                "happens when the server clock was ahead while a backup was written."
            )
        logger.warning("%s", message)
        _record_session_warning(task, message, component="catalog", **anomaly)


class BackupNotRecorded(RuntimeError):
    def __init__(self, message: str, *, data_is_removed: bool = True) -> None:
        super().__init__(message)
        self.data_is_removed = data_is_removed


def _ensure_repository_is_there(task: dict[str, Any], result: dict[str, Any]) -> None:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    named = [*_coerce_string_list(parameters.get("repository_ids")), *_coerce_string_list(parameters.get("repository_id"))]
    if not named or any(repository_id in REPOSITORIES for repository_id in named):
        return
    written = result.get("repository_storage_path") or result.get("backup_root")
    raise BackupNotRecorded(
        f"Repository {parameters.get('repository_name') or named[0]} was removed while the backup ran, so the backup gets "
        f"no restore point. Its data stays in {written}. Add the repository again, then abr repo rebuild registers it",
        data_is_removed=False,
    )


def register_backup_from_completed_task(
    task: dict[str, Any], on_recorded: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any] | None:
    if task.get("task_type") != "backup" or task.get("status") != "completed":
        return None

    result = task.get("result")
    if not isinstance(result, dict) or result.get("nothing_copied"):
        return None

    if result.get("stop_requested_after_completion"):
        _record_session_warning(
            task,
            "Stop requested after the backup data was already complete; the backup was kept "
            "rather than discarded.",
            component="engine",
        )

    existing = next(
        (
            backup
            for backup in catalog_records(BACKUPS)
            if isinstance(backup.get("origin"), dict)
            and backup["origin"].get("task_id") == task.get("id")
        ),
        None,
    )
    if existing is not None:
        return existing

    hypervisor_id = str(task.get("hypervisor_id") or "")
    hypervisor = HYPERVISORS.get(hypervisor_id, {})
    resource_type = str(task.get("resource_type") or "")
    resource_external_id = str(task.get("resource_external_id") or "")
    resource = RESOURCES_BY_HV.get(hypervisor_id, {}).get((resource_type, resource_external_id), {})
    job_id = str(task.get("job_id") or "") or None
    job = JOBS.get(job_id) if job_id else None

    created_at = result.get("finished_at") or task.get("updated_at") or utc_now()
    _ensure_repository_is_there(task, result)
    placements = _build_placements(task, result)
    normalized_job = job_records.normalize_job_record(job) if isinstance(job, dict) else None
    repository_id = None
    repository_name = None
    if placements:
        repository_id = placements[0].get("repository_id")
        repository_name = placements[0].get("repository_name")
    if normalized_job is not None:
        repository_id = repository_id or normalized_job.get("repo_id")
        repository_name = repository_name or normalized_job.get("repo_name")
    repository_type = placements[0].get("repository_type") if placements else None
    execution_type = str(
        result.get("resolved_backup_type")
        or ("Incremental" if result.get("incremental") else "ActiveFull")
    )
    execution_reason = str(
        result.get("resolved_backup_reason")
        or ("StandardIncremental" if execution_type == "Incremental" else "FirstRun")
    )
    full_backup = execution_type in {"ActiveFull", "SyntheticFull"}
    parent_point_id = None
    segment_id = None
    if normalized_job is not None:
        prior_points = [
            point_records.normalize_backup_point(point)
            for point in catalog_records(BACKUPS)
            if str((point.get("origin") or {}).get("job_id") if isinstance(point.get("origin"), dict) else point.get("job_id") or "") == str(normalized_job.get("id") or "")
            and str((point.get("source") or {}).get("vm_external_id") if isinstance(point.get("source"), dict) else point.get("vm_id") or "") == resource_external_id
            and str((point.get("placements") or [{}])[0].get("repository_id") if isinstance(point.get("placements"), list) and point.get("placements") else point.get("repository_id") or "") == str(repository_id or "")
        ]
        prior_points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
        named = str(result.get("parent_point_id") or "")
        base = prior_points[-1] if prior_points else None
        if named:
            chain = point_records._points_for_job_vm_repo(
                str(normalized_job.get("id") or ""), resource_external_id, str(repository_id or "") or None
            )
            base = next((point for point in chain if point.get("id") == named), None)
        if named and not full_backup and base is None:
            raise BackupNotRecorded(
                f"The restore point {named} that this incremental backup was taken against was deleted while the backup "
                "ran. The backup holds only the changes since then and cannot be restored without it, so it is not kept"
            )
        if base is not None:
            parent_point_id = base.get("id")
            segment_id = str(base.get("segment_id") or base.get("id") or "")
    if full_backup:
        segment_id = None
        parent_point_id = None

    generation = result.get("immutability_generation") if isinstance(result.get("immutability_generation"), dict) else {}
    if not generation and repository_type == "s3" and immutability_is_enabled(
        extract_s3_config(REPOSITORIES.get(str(repository_id or ""), {})).get("immutability")
    ):
        logger.warning(
            "Backup %s went to an immutable repository but reported no block generation, so its Object Lock "
            "cannot be kept in step with the rest of the chain",
            task.get("id"),
        )
    point_encryption_key = _resolve_point_encryption_key(task, normalized_job, result)
    # The manifest the session wrote names the point, so the point takes the ID chosen for it
    chosen_id = str(result.get("point_id") or "")
    record = {
        "id": chosen_id if chosen_id and chosen_id not in BACKUPS else str(uuid4()),
        "status": "available",
        "backup_mode": result.get("backup_mode") or ("incremental" if result.get("incremental") else "full"),
        "size_bytes": _resolve_size_bytes(result),
        "logical_size_bytes": resolve_logical_size_bytes(result),
        "compression_ratio": resolve_compression_ratio(result),
        "compression_level": _resolve_compression_level(result),
        "encryption_enabled": bool(result.get("encryption_enabled")),
        "consistency": result.get("consistency"),
        "consistency_reason": result.get("consistency_reason"),
        "encryption_key": point_encryption_key,
        "encryption_key_id": _resolve_point_encryption_key_id(normalized_job, point_encryption_key),
        "execution_type": execution_type,
        "execution_reason": execution_reason,
        "full_backup": full_backup,
        "parent_point_id": parent_point_id,
        "segment_id": segment_id,
        "hypervisor_kind": result.get("hypervisor_kind") or hypervisor.get("kind"),
        "chain_id": (
            f"backup::{normalized_job.get('id') if normalized_job else job_id or '-'}::"
            f"{result.get('vm_external_id') or resource_external_id or '-'}::"
            f"{repository_id or '-'}"
        ),
        "job_id": normalized_job.get("id") if normalized_job else job_id,
        "job_name": normalized_job.get("name") if normalized_job else None,
        "vm_id": result.get("vm_external_id") or resource_external_id,
        "vm_name": result.get("vm_name") or resource.get("name"),
        "inventory_id": hypervisor_id,
        "inventory_name": hypervisor.get("name"),
        "repository_id": repository_id,
        "repository_name": repository_name,
        "repository_type": repository_type,
        "gfs_marks": {"weekly": False, "monthly": False, "yearly": False},
        "gfs_protected": False,
        "immutability_generation_started_at": generation.get("generation_started_at"),
        "immutability_expires_at": generation.get("expires_at"),
        "source": {
            "hypervisor_id": hypervisor_id,
            "hypervisor_name": hypervisor.get("name"),
            "resource_type": resource_type,
            "resource_external_id": resource_external_id,
            "resource_name": resource.get("name"),
            "vm_name": result.get("vm_name") or resource.get("name"),
            "vm_external_id": result.get("vm_external_id") or resource_external_id,
        },
        "origin": {
            "task_id": task.get("id"),
            "job_id": job_id,
            "job_name": (
                job.get("metadata", {}).get("name")
                if isinstance(job, dict) and isinstance(job.get("metadata"), dict)
                else None
            ),
            "created_at": created_at,
        },
        "artifact": {
            "manifest_path": result.get("manifest_path"),
            "backup_root": result.get("backup_root"),
            "session": result.get("session") or None,
            "disk_count": result.get("disk_count"),
            "disks": result.get("disks", []),
            "skipped_disks": result.get("skipped_disks", []),
        },
        "placements": placements,
        "created_at": created_at,
    }
    if isinstance(result.get("copy_source"), dict):
        record["copy_source"] = dict(result["copy_source"])
    # The catalog keeps what the session's manifest says of the point, in one shape for every hypervisor
    manifest = session_manifests.stored_manifest(record["id"]) if chosen_id == record["id"] else None
    record.update(point_details.record_fields(manifest or result))
    if manifest and manifest.get("parent_session"):
        record["artifact"]["parent_session"] = str(manifest["parent_session"])
    if isinstance(result.get("session_lock"), dict):
        record["session_lock"] = dict(result["session_lock"])
    if result.get("manifest_pending"):
        record["manifest_pending"] = True
        record["manifest_error"] = str(result.get("manifest_error") or "")
    normalized_record = point_records.normalize_backup_point(record)
    if not normalized_record.get("segment_id"):
        normalized_record["segment_id"] = normalized_record["id"]
    persist_backup(normalized_record)
    session_lock.request_lock_pass_for(normalized_record)
    if on_recorded is not None:
        on_recorded(normalized_record)
    catalog_events.point_registered(task, normalized_record)
    if generation.get("starts_new_generation") and generation.get("expires_at"):
        try:
            report = object_lock.extend_segment_object_lock(
                str(normalized_record.get("segment_id") or ""),
                expires_at=str(generation["expires_at"]),
                skip_point_ids={str(normalized_record.get("id") or "")},
            )
        except (OSError, ApiError) as exc:
            logger.exception(
                "Could not extend the Object Lock of segment %s to the new block generation",
                normalized_record.get("segment_id"),
            )
            _record_session_warning(
                task,
                "Object Lock could not be extended to the new block generation for the earlier restore points "
                f"of this chain ({exc}); they may lose protection before this backup, which depends on them. "
                f"{_relock_hint(normalized_record)}",
                reason=str(exc),
            )
        else:
            for failure in report["failures"]:
                reason = str(failure.get("message") or "unknown reason")
                logger.warning(
                    "Could not extend the Object Lock of restore point %s (%s) to the new block generation: %s",
                    failure.get("restore_point_id"),
                    failure.get("backup_name"),
                    reason,
                )
                _record_session_warning(
                    task,
                    "Object Lock could not be extended to the new block generation for restore point "
                    f"{failure.get('restore_point_id')} ({failure.get('backup_name')}: {reason}); the backup it "
                    "belongs to may lose protection before the newer backups that depend on it. "
                    f"{_relock_hint(normalized_record)}",
                    restore_point_id=failure.get("restore_point_id"),
                    backup_name=failure.get("backup_name"),
                    reason=reason,
                )
    if normalized_job is not None:
        retention_vm_id = str(normalized_record.get("vm_id") or "")
        retention_repository_id = str(normalized_record.get("repository_id") or "") or None
        try:
            _report_clock_anomalies(
                task,
                str(normalized_record.get("chain_id") or ""),
                int(normalized_job.get("retention_days") or 0),
            )
        except Exception:
            logger.exception(
                "Could not check the dates of chain %s against the server clock",
                normalized_record.get("chain_id"),
            )
        report = chain_retention.new_retention_report(normalized_job, retention_vm_id, retention_repository_id)
        try:
            failures = chain_retention.apply_retention_to_chain(
                normalized_job, vm_id=retention_vm_id, repository_id=retention_repository_id, report=report
            )
        except (OSError, ApiError) as exc:
            logger.exception(
                "Retention pass failed for job=%s vm=%s repository=%s",
                normalized_job.get("id"),
                retention_vm_id,
                retention_repository_id,
            )
            _record_session_warning(
                task,
                f"Retention pass failed for this job and no expired restore point was removed: {exc}",
                job_id=str(normalized_job.get("id") or ""),
                vm_id=retention_vm_id,
                repository_id=retention_repository_id,
            )
        else:
            if report.get("clock_blocked"):
                _record_session_warning(
                    task,
                    str(report["clock_blocked"]),
                    job_id=str(normalized_job.get("id") or ""),
                    vm_id=retention_vm_id,
                    repository_id=retention_repository_id,
                )
            if report["removed"]:
                session_records._append_task_log(
                    task,
                    level="info",
                    message=(
                        f"Retention removed {len(report['removed'])} restore point(s) older than "
                        f"{int(normalized_job.get('retention_days') or 0)} day(s): {', '.join(report['removed'])}"
                    ),
                    component="retention",
                )
            if report.get("skipped_reason"):
                session_records._append_task_log(
                    task,
                    level="info",
                    message=f"Retention skipped this chain: {report['skipped_reason']}",
                    component="retention",
                )
            for failure in failures:
                refusal = failure.pop("refusal", None)
                message = (
                    f"Retention could not remove expired restore point {failure.get('point_id')}: "
                    f"{str(refusal).rstrip('.')}. Part of its data may already be gone, so it stays marked for "
                    "deletion and cannot be restored; the server tries to delete it again every "
                    f"{env_int('BACKUPSERVER_DELETE_RETRY_SECONDS')} s"
                    if refusal
                    else f"Retention could not remove expired restore point {failure.get('point_id')}; it is kept "
                    "for retry"
                )
                _record_session_warning(task, message, **failure)
    return normalized_record


_MANIFEST_READ_ERRORS = (OSError, UnicodeDecodeError, json.JSONDecodeError)


def _load_backup_manifest_payload(record: dict[str, Any], artifact: dict[str, Any] | None = None) -> dict[str, Any]:
    """The manifest of a restore point as the catalog keeps it, for the work of a running server."""
    from python.srv.services import session_manifests

    return session_manifests.point_manifest(record)


def backfill_point_details() -> int:
    """Restore points recorded before the catalog kept the details of their manifests get them from the catalog's
    copy of the manifest. A point whose manifest the catalog does not hold gets them when it is next read."""
    from python.srv.core.mongo_db_wrapper import get_database

    lacking = [record for record in catalog_records(BACKUPS) if not isinstance(record.get("details"), dict)]
    if not lacking:
        return 0
    db = get_database()
    if db is not None:
        held = set(db.find_ids(session_manifests.MANIFESTS_COLLECTION, {}))
        lacking = [record for record in lacking if str(record.get("id") or "") in held]
    updated = 0
    for record in lacking:
        manifest = session_manifests.stored_manifest(str(record.get("id") or ""))
        fields = point_details.record_fields(manifest)
        if not fields:
            continue
        persist_backup({**record, **fields})
        updated += 1
    return updated


def backfill_point_sessions() -> int:
    """Restore points recorded before the catalog kept their session folder relative to the repository get it, so
    everything that looks for a session finds it also when the repository moves."""
    updated = 0
    for record in catalog_records(BACKUPS):
        artifact = record.get("artifact") if isinstance(record.get("artifact"), dict) else {}
        if artifact.get("session"):
            continue
        repository = REPOSITORIES.get(str(record.get("repository_id") or ""))
        if not isinstance(repository, dict):
            continue
        folder = session_manifests.point_storage_folder(record, repository)
        relative = session_manifests.relative_session(repository, folder)
        # A folder outside the repository, as an import takes it, has no session folder in it
        if not relative:
            continue
        persist_backup({**record, "artifact": {**artifact, "session": relative}})
        updated += 1
    return updated


def backfill_backup_encryption_keys() -> int:
    updated = 0
    for record in catalog_records(BACKUPS):
        if not record.get("encryption_enabled"):
            continue
        if str(record.get("encryption_key") or "").strip():
            continue
        job = JOBS.get(str(record.get("job_id") or "")) or {}
        parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
        key = str(parameters.get("encryption_key") or "").strip()
        if not key:
            continue
        enriched = dict(record)
        enriched["encryption_key"] = key
        persist_backup(enriched)
        updated += 1
    return updated


def backfill_job_encryption_keys() -> int:
    from python.srv.services.engine import job_records

    updated = 0
    for job in catalog_records(JOBS):
        parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else None
        if not isinstance(parameters, dict) or not parameters.get("encryption_enabled"):
            continue
        if job_records._normalized_encryption_keys(parameters.get("encryption_keys")):
            continue
        key = str(parameters.get("encryption_key") or "").strip()
        if not key:
            continue
        enriched = dict(job)
        enriched["task_parameters"] = {
            **parameters,
            "encryption_keys": [{"key_id": 0, "key": key}],
            "encryption_key_id": 0,
        }
        persist_job(enriched)
        updated += 1
    return updated


def backfill_smb_repository_types() -> int:
    """Local repositories that name an SMB share become SMB repositories,
    the type that carries a share now. Answers how many changed."""
    updated = 0
    for repository in catalog_records(REPOSITORIES):
        converted = dict(repository)
        if with_smb_type(converted):
            persist_repository(converted)
            updated += 1
    return updated


def backfill_backup_encryption_key_ids() -> int:
    updated = 0
    for record in catalog_records(BACKUPS):
        key = str(record.get("encryption_key") or "").strip()
        if not key or record.get("encryption_key_id") is not None:
            continue
        job = JOBS.get(str(record.get("job_id") or "")) or {}
        key_id = _resolve_point_encryption_key_id({"task_parameters": job.get("task_parameters")}, key)
        if key_id is None:
            continue
        enriched = dict(record)
        enriched["encryption_key_id"] = key_id
        persist_backup(enriched)
        updated += 1
    return updated


def backfill_backup_detail_fields() -> int:
    updated = 0
    for record in catalog_records(BACKUPS):
        if (
            "compression_level" in record
            and "encryption_enabled" in record
            and "compression_ratio" in record
        ):
            continue
        artifact = record.get("artifact") if isinstance(record.get("artifact"), dict) else {}
        try:
            payload = _load_backup_manifest_payload(record, artifact)
            enriched = dict(record)
            enriched["compression_level"] = _resolve_compression_level(payload)
            enriched["encryption_enabled"] = bool(payload.get("encryption_enabled"))
            # Stays None for a point written before the mover reported sizes;
            # the manifest simply has nothing to read them from.
            enriched["logical_size_bytes"] = resolve_logical_size_bytes(payload)
            enriched["compression_ratio"] = resolve_compression_ratio(payload)
            persist_backup(enriched)
            updated += 1
        except Exception:
            logger.exception("Skipping detail backfill for backup %s due to an unexpected error", record.get("id"))
    return updated


def _recorded_chain_folder(task: dict[str, Any], repository: dict[str, Any]) -> tuple[str, ...] | None:
    from python.srv.plugins.vcenter.vcenter_backup import (
        _default_backup_root,
        session_chain_folder,
    )

    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    recorded = Path(str(result.get("backup_root") or "").strip() or ".")
    if recorded.name != str(task.get("id") or "") or not recorded.parent.name:
        return None
    if is_s3_repository(repository):
        root = repository_cache_root(_default_backup_root(), repository)
    else:
        root = Path(str(repository.get("path") or "").strip() or ".")
    try:
        relative = recorded.parent.resolve().relative_to(root.resolve())
    except ValueError:
        relative = Path()
    if 1 <= len(relative.parts) <= 2:
        return relative.parts
    folder = session_chain_folder(recorded, task.get("job_id"))
    return folder.parts if folder is not None else None


def _interrupted_task_output_location(task: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    from python.srv.plugins.vcenter.vcenter_backup import (
        _chain_folder,
        bound_parent_point,
    )

    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository = REPOSITORIES.get(str(parameters.get("repository_id") or ""))
    if not isinstance(repository, dict):
        return None
    task_id = str(task.get("id") or "")
    if not task_id:
        return None
    vm_id = str(task.get("resource_external_id") or "")
    vm_name = str(parameters.get("vm_name") or "").strip()
    if not vm_name:
        for point in catalog_records(BACKUPS):
            if str(point.get("vm_id") or "") == vm_id and point.get("vm_name"):
                vm_name = str(point.get("vm_name"))
                break

    chain_parts = (
        _recorded_chain_folder(task, repository)
        or _chain_folder(task, vm_name or vm_id, vm_id, bound_parent_point(parameters)).parts
    )
    if is_s3_repository(repository):
        return repository, join_s3_prefix(extract_s3_config(repository).get("prefix"), *chain_parts, task_id)
    root = str(repository.get("path") or "").strip()
    if not root:
        return None
    return repository, str(Path(root).joinpath(*chain_parts) / task_id)


def _task_output_is_registered(task_id: str) -> bool:
    for point in catalog_records(BACKUPS):
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        if task_id in str(artifact.get("manifest_path") or "") or task_id in str(artifact.get("session") or ""):
            return True
        for disk in artifact.get("disks") or []:
            if isinstance(disk, dict) and task_id in str(disk.get("abr_path") or ""):
                return True
    return False


def _task_backup_snapshot(task: dict[str, Any]) -> tuple[str, str] | None:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    snapshot = result.get("backup_snapshot") if isinstance(result.get("backup_snapshot"), dict) else {}
    vm_name = str(snapshot.get("vm_name") or "").strip()
    snapshot_name = str(snapshot.get("name") or "").strip()
    if not vm_name or not snapshot_name:
        return None
    return vm_name, snapshot_name


def _task_snapshot_moref(task: dict[str, Any]) -> str:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    snapshot = result.get("backup_snapshot") if isinstance(result.get("backup_snapshot"), dict) else {}
    return str(snapshot.get("vm_moref") or "").strip()


def forget_task_backup_snapshot(task_id: str) -> None:
    _forget_in_result(task_id, "backup_snapshot")


def stranded_backup_snapshots(
    hypervisor_id: str,
    vm_name: str,
    exclude_task_id: str = "",
    vm_moref: str = "",
) -> list[tuple[str, str]]:
    """The snapshots that ended sessions left on a VM. Where a session noted the VM's MoRef, that decides and not the name,
    which another VM may have."""
    pending: list[tuple[str, str]] = []
    for record in catalog_records(TASKS):
        task_id = str(record.get("id") or "")
        if not task_id or task_id == exclude_task_id:
            continue
        if str(record.get("status") or "") == "running":
            continue
        if str(record.get("hypervisor_id") or "") != hypervisor_id:
            continue
        snapshot = _task_backup_snapshot(record)
        if snapshot is None:
            continue
        noted = _task_snapshot_moref(record)
        if (noted != vm_moref) if noted and vm_moref else (snapshot[0] != vm_name):
            continue
        pending.append((task_id, snapshot[1]))
    return pending


def _task_backup_reference(task: dict[str, Any]) -> tuple[str, str] | None:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    reference = result.get("backup_reference") if isinstance(result.get("backup_reference"), dict) else {}
    vm_id, reference_id = str(reference.get("vm_id") or "").strip(), str(reference.get("id") or "").strip()
    return (vm_id, reference_id) if vm_id and reference_id else None


def forget_task_backup_reference(task_id: str) -> None:
    """The reference point a session made is in the catalog with its restore point, or gone: the session lets go."""
    _forget_in_result(task_id, "backup_reference")


def stranded_backup_references(hypervisor_id: str, vm_id: str, exclude_task_id: str = "") -> list[tuple[str, str]]:
    """The reference points that ended sessions made on a VM and that no restore point records."""
    pending: list[tuple[str, str]] = []
    for record in catalog_records(TASKS):
        task_id = str(record.get("id") or "")
        if not task_id or task_id == exclude_task_id or str(record.get("status") or "") in _ACTIVE_TASK_STATES:
            continue
        if str(record.get("hypervisor_id") or "") != hypervisor_id:
            continue
        reference = _task_backup_reference(record)
        if reference is None or reference[0].lower() != vm_id.lower():
            continue
        if _task_output_is_registered(task_id):
            # The restore point records it; only the session's note of it was left behind.
            forget_task_backup_reference(task_id)
            continue
        pending.append((task_id, reference[1]))
    return pending


def left_session_data(job_id: str, exclude_task_id: str = "") -> list[tuple[str, dict[str, Any]]]:
    pending: list[tuple[str, dict[str, Any]]] = []
    if not job_id:
        return pending
    for record in catalog_records(TASKS):
        task_id = str(record.get("id") or "")
        if not task_id or task_id == exclude_task_id or str(record.get("job_id") or "") != job_id:
            continue
        if str(record.get("status") or "") in _ACTIVE_TASK_STATES:
            continue
        result = record.get("result") if isinstance(record.get("result"), dict) else {}
        entry = result.get("left_session_data")
        if isinstance(entry, dict) and str(entry.get("path") or "").strip():
            pending.append((task_id, dict(entry)))
    return pending


def forget_left_session_data(task_id: str) -> None:
    _forget_in_result(task_id, "left_session_data")


MANIFEST_BACKUP_NAME = "manifest"
MANIFEST_FILES = ("manifest.json", "manifest.abrm")
_ACTIVE_TASK_STATES = {"queued", "running", "stopping"}


def task_access_lock(task: dict[str, Any]) -> tuple[str, str] | None:
    lock = task.get("access_lock") if isinstance(task.get("access_lock"), dict) else {}
    vm_name = str(lock.get("vm_name") or "").strip()
    vm_moref = str(lock.get("vm_moref") or "").strip()
    if not vm_name and not vm_moref:
        return None
    return vm_name, vm_moref


def _update_finished_task(task_id: str, change: Any) -> None:
    with TASK_LOCK:
        record = TASKS.get(task_id)
        if not isinstance(record, dict):
            return
        updated = dict(record)
        change(updated)
        updated["updated_at"] = utc_now()
        persist_task(updated)


def _forget_in_result(task_id: str, key: str) -> None:
    """Take out of a session's result the note of something it left behind that is gone now."""
    with TASK_LOCK:
        record = TASKS.get(task_id)
        result = record.get("result") if isinstance(record, dict) else None
        if not isinstance(result, dict) or key not in result:
            return
        trimmed = {name: value for name, value in result.items() if name != key}
        persist_task({**record, "result": trimmed, "updated_at": utc_now()})


def forget_task_access_lock(task_id: str, *, released_message: str | None = None) -> None:
    def change(record: dict[str, Any]) -> None:
        record["access_lock"] = None
        if released_message:
            session_records._append_task_log(record, level="info", message=released_message, component="engine")

    _update_finished_task(task_id, change)


def _note_access_lock_retry(task_id: str, message: str) -> None:
    def change(record: dict[str, Any]) -> None:
        lock = dict(record.get("access_lock") or {})
        if lock.get("retry_noted"):
            return
        lock["retry_noted"] = True
        record["access_lock"] = lock
        session_records._append_task_log(record, level="warn", message=message, component="engine")
        warnings = record.get("warnings") if isinstance(record.get("warnings"), list) else []
        record["warnings"] = [*warnings, {"message": message, "vm_name": lock.get("vm_name")}]

    _update_finished_task(task_id, change)


def access_lock_failure_reason(host: str, exc: BaseException, endpoint: str = "vCenter") -> str:
    if isinstance(exc, OSError):
        return f"{endpoint} {host} cannot be reached ({exc})"
    return str(exc)


def vm_in_use_by_another_task(hypervisor_id: str, vm_name: str, exclude_task_id: str = "") -> bool:
    for record in catalog_records(TASKS):
        if str(record.get("id") or "") == exclude_task_id:
            continue
        if str(record.get("status") or "") not in {"running", "stopping"}:
            continue
        if str(record.get("hypervisor_id") or "") != hypervisor_id:
            continue
        parameters = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
        names = {
            str(parameters.get(key) or "").strip()
            for key in ("vm_name", "target_vm_name", "source_vm_name", "replica_name")
        }
        if vm_name in names:
            return True
    return False


def release_task_access_lock(task: dict[str, Any]) -> bool:
    lock = task_access_lock(task)
    if lock is None:
        return False
    vm_name, vm_moref = lock
    task_id = str(task.get("id") or "")
    hypervisor_id = str(task.get("hypervisor_id") or "")
    hypervisor = HYPERVISORS.get(hypervisor_id)
    if not isinstance(hypervisor, dict):
        logger.warning(
            "Task %s left VM %r blocked from relocation, but its hypervisor is no longer registered, "
            "so the block has to be lifted in vCenter by hand.",
            task_id,
            vm_name,
        )
        forget_task_access_lock(task_id)
        return False
    if vm_in_use_by_another_task(hypervisor_id, vm_name, exclude_task_id=task_id):
        return False
    from python.srv.plugins import build_hypervisor_plugin

    try:
        with build_hypervisor_plugin(hypervisor) as node:
            release = getattr(node, "release_access_lock", None)
            lifted = bool(release(vm_name, vm_moref or None)) if callable(release) else False
    except Exception as exc:
        recorded = task.get("access_lock") if isinstance(task.get("access_lock"), dict) else {}
        reason = access_lock_failure_reason(
            str((hypervisor.get("metadata") or {}).get("host") or ""), exc, str(recorded.get("endpoint") or "vCenter")
        )
        logger.warning(
            "Could not lift the relocation block that task %s left on VM %r (%s); retrying later.",
            task_id,
            vm_name,
            reason,
        )
        _note_access_lock_retry(
            task_id,
            f"Could not lift the block on relocating VM {vm_name} that this session's data mover left "
            f"in place, so Storage vMotion and DRS cannot move the VM yet: {reason}. The server keeps "
            "retrying.",
        )
        return False
    forget_task_access_lock(
        task_id,
        released_message=(
            f"Lifted the block on relocating VM {vm_name} that this session's data mover left in place; "
            "Storage vMotion and DRS can move the VM again."
            if lifted
            else None
        ),
    )
    if lifted:
        logger.info("Lifted the relocation block that task %s left on VM %r.", task_id, vm_name)
    return lifted


def release_pending_access_locks() -> int:
    lifted = 0
    for record in catalog_records(TASKS):
        if str(record.get("status") or "") in _ACTIVE_TASK_STATES or task_access_lock(record) is None:
            continue
        try:
            if release_task_access_lock(dict(record)):
                lifted += 1
        except Exception:
            logger.exception("Could not lift the relocation block task %s left behind", record.get("id"))
    return lifted


def _remove_interrupted_task_snapshot(task: dict[str, Any]) -> None:
    snapshot = _task_backup_snapshot(task)
    if snapshot is None:
        return
    vm_name, snapshot_name = snapshot
    task_id = str(task.get("id") or "")
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or ""))
    if not isinstance(hypervisor, dict):
        logger.warning(
            "Interrupted task %s left the snapshot %r on VM %r, but its hypervisor is no longer "
            "registered, so the snapshot has to be removed by hand.",
            task_id,
            snapshot_name,
            vm_name,
        )
        _note_snapshot_left(
            task_id,
            vm_name,
            snapshot_name,
            "its hypervisor is no longer registered, so remove the snapshot by hand",
        )
        return
    from python.srv.plugins import build_hypervisor_plugin

    try:
        with build_hypervisor_plugin(hypervisor) as node:
            vm_moref, use_vm = _task_snapshot_moref(task), getattr(node, "use_vm", None)
            if vm_moref and callable(use_vm):
                use_vm(vm_name, moref=vm_moref)
            wait_for_creation = getattr(node, "wait_for_snapshot_creation", None)
            if callable(wait_for_creation):
                wait_for_creation(vm_name)
            node.remove_snapshot(vm_name, snapshot_name)
            _consolidate_after_interrupted_task(node, task_id, vm_name)
    except Exception as exc:
        logger.warning(
            "Could not remove the snapshot %r that interrupted task %s left on VM %r (%s); "
            "the next backup of that VM will try again.",
            snapshot_name,
            task_id,
            vm_name,
            exc,
        )
        reason = str(exc).rstrip(". ") or type(exc).__name__
        _note_snapshot_left(task_id, vm_name, snapshot_name, f"{reason}. The next backup of this VM removes it")
        return
    forget_task_backup_snapshot(task_id)
    logger.info(
        "Removed the snapshot %r that interrupted task %s left on VM %r.",
        snapshot_name,
        task_id,
        vm_name,
    )


def _settle_interrupted_in_place(task: dict[str, Any]) -> None:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if str(task.get("task_type") or "") != "restore" or str(parameters.get("restore_mode") or "") != "in_place":
        return
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or ""))
    if not isinstance(hypervisor, dict) or hypervisor.get("kind") != "vcenter":
        return
    from python.srv.plugins.vcenter.vcenter_restore import recover_interrupted_in_place

    stored = TASKS.get(str(task.get("id") or ""))
    outcome = recover_interrupted_in_place(dict(stored) if isinstance(stored, dict) else task)
    if outcome:
        logger.info("In-place restore %s was interrupted by the server stop: %s", task.get("id"), outcome)


def _note_in_place_unsettled(task_id: str, exc: Exception) -> None:
    message = (
        f"What this interrupted in-place restore left could not be settled after the server restart "
        f"({str(exc).rstrip('. ') or type(exc).__name__}); the next in-place restore of this VM settles it first"
    )

    def change(record: dict[str, Any]) -> None:
        session_records._append_task_log(record, level="warn", message=message, component="engine")

    _update_finished_task(task_id, change)


def _note_snapshot_left(task_id: str, vm_name: str, snapshot_name: str, reason: str) -> None:
    message = f"Backup snapshot {snapshot_name} of VM {vm_name} could not be removed after the server restart: {reason}"

    def change(record: dict[str, Any]) -> None:
        warnings = record.get("warnings") if isinstance(record.get("warnings"), list) else []
        record["warnings"] = [
            *warnings,
            {"code": "snapshot_left", "message": message, "vm_name": vm_name, "snapshot_name": snapshot_name},
        ]
        session_records._append_task_log(record, level="warn", message=message, component="engine")

    _update_finished_task(task_id, change)


def _consolidate_after_interrupted_task(node: Any, task_id: str, vm_name: str) -> None:
    try:
        node.consolidate_disks(vm_name)
    except Exception as exc:
        logger.warning(
            "VM %r needs disk consolidation after the snapshot interrupted task %s left was removed, and "
            "consolidating it failed (%s).",
            vm_name,
            task_id,
            exc,
        )


def discard_unregistered_output(task: dict[str, Any]) -> bool:
    task_id = str(task.get("id") or "")
    if _task_output_is_registered(task_id):
        logger.info(
            "Task %s left output that a restore point already references, so it was kept.",
            task_id,
        )
        return False
    location = _interrupted_task_output_location(task)
    if location is None:
        return True
    repository, abr_path = location
    try:
        names = list_disk_tool_backups(repository, abr_path)
    except Exception:
        logger.warning(
            "Could not list what task %s left at %s; its partial output stays until it is removed by hand.",
            task_id,
            abr_path,
        )
        return False
    if is_s3_repository(repository):
        names = [*names, *_started_uploads(task, names)]
    else:
        names = [*names, *_unfinished_files(task, names, Path(abr_path))]
    removed_all = True
    for name in sorted(names):
        try:
            remove_disk_tool_backup(repository, abr_path, name, timeout=120)
            logger.info("Removed the partial backup %r that task %s left at %s.", name, task_id, abr_path)
        except Exception:
            removed_all = False
            logger.warning(
                "Could not remove the partial backup %r that task %s left at %s.",
                name,
                task_id,
                abr_path,
            )
    try:
        remove_disk_tool_backup(repository, abr_path, MANIFEST_BACKUP_NAME, timeout=120)
    except Exception:
        pass
    if not is_s3_repository(repository):
        folder = Path(abr_path)
        for leftover in MANIFEST_FILES:
            try:
                (folder / leftover).unlink(missing_ok=True)
            except OSError:
                removed_all = False
                logger.warning("Could not remove %s that task %s left at %s.", leftover, task_id, abr_path)
        try:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass
    return removed_all


def _started_uploads(task: dict[str, Any], listed: list[str]) -> list[str]:
    return [name for name in _recorded_disk_names(task) if name not in listed]


# What the disk tool leaves in a folder when it is killed: a part of the data, and the index under its temporary name
_UNFINISHED_ENDINGS = (".abrd", ".abri.tmp")


def _unfinished_files(task: dict[str, Any], listed: list[str], folder: Path) -> list[str]:
    """The disks the session began in a file repository and never finished. The tool lists a backup only once it is
    complete, so these are found by the names the session recorded, and only where their files are."""
    return [
        name
        for name in _recorded_disk_names(task)
        if name not in listed and any((folder / f"{name}{ending}").exists() for ending in _UNFINISHED_ENDINGS)
    ]


def _recorded_disk_names(task: dict[str, Any]) -> list[str]:
    if str(task.get("task_type") or "") != "backup":
        return []
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    written = result.get("written_backup_names") if isinstance(result.get("written_backup_names"), list) else []
    return [
        name
        for name in dict.fromkeys(str(name) for name in written)
        if name and "/" not in name and "\\" not in name and name not in (".", "..")
    ]


def _queue_again(record: dict[str, Any]) -> None:
    """Has the session follow its PVE task again. One that was being stopped keeps the request, and so ends the task."""
    updated = dict(record)
    updated["status"] = "queued"
    updated["updated_at"] = utc_now()
    if session_records.stops_with_server(record):
        updated.update(cancel_requested=False, cancel_reason=None)
    run = (updated.get("result") or {}).get("pve_run") or {}
    restore = str(record.get("task_type") or "") == "restore"
    kind = "restore" if restore else "vzdump"
    if _was_being_stopped(record):
        updated["cancel_requested"] = True
        task = f"{kind} task {run['upid']}" if run.get("upid") else f"its {kind} task"
        message = (
            f"The server stopped while the session was being stopped; it looks for {task} on node {run.get('node')} "
            "and ends it"
        )
    elif run.get("upid"):
        message = (
            f"The server stopped while {kind} task {run.get('upid')} ran on node {run.get('node')}; the session "
            "follows that task again and " + ("finishes the restore" if restore else "registers its backup")
        )
    else:
        message = (
            f"The server stopped while the session started its {kind} task on node {run.get('node')}; the session "
            "looks for that task and follows it, or starts again when it never started"
        )
    session_records._append_task_log(updated, level="warn", message=message)
    persist_task(updated)
    logger.warning("Task %s was following a PVE task when the server last stopped; it runs again.", record.get("id"))


INTERRUPTED = "The server stopped while this task was running, so it was abandoned"
INTERRUPTED_STOPPING = "The server stopped while this session was being stopped, so it was ended at the next start"
OUTPUT_DISCARDED = "any partial output it had written was discarded"
INTERRUPTED_DISCARDED = f"{INTERRUPTED}; {OUTPUT_DISCARDED}"


def _was_being_stopped(task: dict[str, Any]) -> bool:
    """Whether a user had asked to stop the session. One that stopped with the server counts as interrupted."""
    return str(task.get("status") or "") == "stopping" and not session_records.stops_with_server(task)


def _interrupted(task: dict[str, Any]) -> str:
    """How the session ended, told from the record the server found at its start."""
    return INTERRUPTED_STOPPING if _was_being_stopped(task) else INTERRUPTED


def _hyperv_backup_inventory(task: dict[str, Any]) -> dict[str, Any] | None:
    if str(task.get("task_type") or "") != "backup":
        return None
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or ""))
    if isinstance(hypervisor, dict) and hypervisor.get("kind") == "hyper-v":
        return hypervisor
    return None


def _interrupted_message(task: dict[str, Any]) -> str:
    if _task_output_is_registered(str(task.get("id") or "")):
        return f"{_interrupted(task)}; {OUTPUT_DISCARDED}"
    if _hyperv_backup_inventory(task) is None and not _recorded_disk_names(task):
        return f"{_interrupted(task)}; {OUTPUT_DISCARDED}"
    return f"{_interrupted(task)}; what it had written is being removed"


def _note_interrupted_outcome(
    task_id: str,
    message: str | None = None,
    *,
    log: tuple[str, str] | None = None,
    left: dict[str, Any] | None = None,
) -> None:
    def change(record: dict[str, Any]) -> None:
        result = dict(record.get("result") if isinstance(record.get("result"), dict) else {})
        if message:
            result["message"] = message
        if left is not None:
            result["left_session_data"] = left
            warnings = record.get("warnings") if isinstance(record.get("warnings"), list) else []
            record["warnings"] = [*warnings, {"code": "session_data_left", "message": message, "path": left["path"]}]
        record["result"] = result
        if log is not None:
            session_records._append_task_log(record, level=log[0], message=log[1], component="engine")

    _update_finished_task(task_id, change)


def _end_session_tool(task_id: str, hypervisor: dict[str, Any]) -> tuple[list[str], list[str]]:
    from python.srv.plugins import build_hypervisor_plugin

    stopped: list[str] = []
    unreached: list[str] = []
    with build_hypervisor_plugin(hypervisor) as node:
        for name in node.nodes:
            try:
                stopped.extend(f"{item} on {name}" for item in node.stop_disk_tool(name, [task_id]))
            except Exception as exc:
                logger.warning("Could not look for abr-vhdx-tool of interrupted task %s on %s: %s", task_id, name, exc)
                unreached.append(f"{name} ({str(exc).rstrip('. ') or type(exc).__name__})")
    return stopped, unreached


SESSION_FOLDER_RETRY_PAUSE_SECONDS = 2


def _repository_root(repository: dict[str, Any]) -> Path:
    return Path(str(repository.get("path") or "")).expanduser().resolve()


def _inside_repository(repository: dict[str, Any], folder: Path) -> bool:
    return _repository_root(repository) in folder.resolve().parents


REPOSITORY_CATALOG_FOLDER = ".abr-catalog"


def _unreachable_repository(repository: dict[str, Any]) -> str:
    root = _repository_root(repository)
    if (root / REPOSITORY_CATALOG_FOLDER).is_dir():
        return ""
    return f"{root} has no {REPOSITORY_CATALOG_FOLDER} folder, so the repository's share may not be mounted there"


def _remove_session_folder(repository: dict[str, Any], folder: Path) -> str:
    root = _repository_root(repository)
    deadline = time.monotonic() + env_int("ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS", minimum=0)
    while True:
        try:
            shutil.rmtree(folder)
            break
        except FileNotFoundError:
            break
        except OSError as exc:
            reason = f"{exc.strerror} ({exc.filename})" if exc.strerror and exc.filename else str(exc)
        if time.monotonic() >= deadline:
            return reason
        time.sleep(SESSION_FOLDER_RETRY_PAUSE_SECONDS)
    remove_empty_parents(folder.parent, below=root)
    return ""


def _end_interrupted_hyperv_tool(task: dict[str, Any], hypervisor: dict[str, Any]) -> None:
    task_id = str(task.get("id") or "")
    try:
        stopped, unreached = _end_session_tool(task_id, hypervisor)
    except Exception as exc:
        logger.warning("Could not reach the Hyper-V hosts of interrupted task %s to end its abr-vhdx-tool: %s", task_id, exc)
        reason = str(exc).rstrip(". ") or type(exc).__name__
        _note_interrupted_outcome(
            task_id, log=("warn", f"Could not reach the Hyper-V hosts to end abr-vhdx-tool of this session: {reason}")
        )
        return
    if stopped:
        logger.info("Ended %s, which interrupted task %s had started", ", ".join(stopped), task_id)
        _note_interrupted_outcome(
            task_id, log=("info", f"Ended {', '.join(stopped)}, which was still writing the backup of this session")
        )
    for host in unreached:
        _note_interrupted_outcome(task_id, log=("warn", f"Could not look for abr-vhdx-tool of this session on {host}"))


def _note_output_outcome(task: dict[str, Any], discarded: bool) -> None:
    task_id = str(task.get("id") or "")
    if str(task.get("task_type") or "") != "backup" or _task_output_is_registered(task_id):
        return
    if discarded:
        if _recorded_disk_names(task):
            _note_interrupted_outcome(task_id, f"{_interrupted(task)}; {OUTPUT_DISCARDED}")
        return
    location = _interrupted_task_output_location(task)
    if location is None:
        return
    repository, abr_path = location
    if not _recorded_disk_names(task) and (is_s3_repository(repository) or not Path(abr_path).exists()):
        return
    message = f"{_interrupted(task)}; some of what it had written could not be removed from {_output_place(repository, abr_path)} (see the server log)"
    _note_interrupted_outcome(task_id, message, log=("warn", message))


def _output_place(repository: dict[str, Any], abr_path: str) -> str:
    if not is_s3_repository(repository):
        return abr_path
    return f"{abr_path} in bucket {extract_s3_config(repository).get('bucket')}"


def _settle_interrupted_hyperv_folder(task: dict[str, Any], discarded: bool) -> None:
    task_id = str(task.get("id") or "")
    interrupted = _interrupted(task)
    if _task_output_is_registered(task_id):
        return
    location = _interrupted_task_output_location(task)
    if location is None:
        _note_interrupted_outcome(
            task_id, f"{interrupted}; its repository is no longer registered, so what it had written was not removed"
        )
        return
    repository, abr_path = location
    if is_s3_repository(repository):
        if discarded:
            _note_interrupted_outcome(task_id, f"{interrupted}; {OUTPUT_DISCARDED}")
            return
        message = f"{interrupted}; some of what it had written could not be removed from {_output_place(repository, abr_path)} (see the server log)"
        _note_interrupted_outcome(task_id, message, log=("warn", message))
        return
    folder = Path(abr_path)
    reason = _unreachable_repository(repository)
    if not reason:
        if not _inside_repository(repository, folder):
            name = repository.get("name") or repository.get("id")
            message = f"{interrupted}; what it had written is in {folder}, outside repository {name}, and was not removed"
            _note_interrupted_outcome(task_id, message, log=("warn", message))
            return
        reason = _remove_session_folder(repository, folder)
    if not reason:
        logger.info("Removed what interrupted task %s had written in %s", task_id, folder)
        _note_interrupted_outcome(task_id, f"{interrupted}; {OUTPUT_DISCARDED}")
        return
    logger.warning("Interrupted task %s left %s behind: %s", task_id, folder, reason)
    if not str(task.get("job_id") or ""):
        message = f"{interrupted}; what it had written was left in {folder}: {reason}. Remove it by hand"
        _note_interrupted_outcome(task_id, message, log=("warn", message))
        return
    message = f"{interrupted}; what it had written was left in {folder}: {reason}. The next backup of this job removes it"
    _note_interrupted_outcome(
        task_id,
        message,
        log=("warn", message),
        left={"path": str(folder), "repository_id": str(repository.get("id") or ""), "reason": reason},
    )


_LEFT_OPEN_STATES = frozenset({"running", "stopping"})


def link_recorded_points() -> int:
    recorded = {
        str(point["origin"]["task_id"]): point
        for point in catalog_records(BACKUPS)
        if isinstance(point.get("origin"), dict) and point["origin"].get("task_id")
    }
    linked = 0
    without_point = {
        "task_type": "backup",
        "status": "completed",
        "result.restore_point_id": {"$in": [None, ""]},
        "result.recovered": {"$ne": True},
    }
    fields = {"id": 1, "result.recovered": 1}
    listed = [str(record.get("id") or "") for record in task_history.candidates(without_point, fields)]
    for record in (TASKS.get(task_id) or {} for task_id in listed if task_id in recorded):
        point = recorded.get(str(record.get("id") or ""))
        status = str(record.get("status") or "")
        result = dict(record.get("result") if isinstance(record.get("result"), dict) else {})
        if point is None or record.get("task_type") != "backup" or result.get("restore_point_id") or result.get("recovered"):
            continue
        if status != "completed" and status not in _LEFT_OPEN_STATES:
            continue
        updated = {**record, "result": result, "updated_at": utc_now()}
        result.update(restore_point_id=point.get("id"), backup_id=point.get("chain_id"))
        if status != "completed":
            updated["status"] = "completed"
            result.update(progress=100, finished_at=result.get("finished_at") or point.get("created_at") or utc_now())
            session_records._append_task_log(
                updated,
                level="info",
                message="The server stopped right after the restore point of this backup was recorded; the session was "
                "completed at the next start",
            )
        persist_task(updated)
        logger.warning("Linked backup session %s, left %s, to its restore point %s", record.get("id"), status, point.get("id"))
        linked += 1
    return linked


def fail_interrupted_tasks() -> int:
    """Ends the sessions an earlier run of the server left open: a running one as failed, one that was being stopped
    as stopped. What they left on the VMs and in the repositories is cleaned up in the background."""
    left_open = [record for record in catalog_records(TASKS) if str(record.get("status") or "") in _LEFT_OPEN_STATES]
    interrupted: list[dict[str, Any]] = []
    for record in left_open:
        if session_records.follows_platform_task(record):
            try:
                _queue_again(record)
            except Exception:
                logger.exception("Could not queue task %s again; it is abandoned instead", record.get("id"))
            else:
                continue
        interrupted.append(record)
    for record in interrupted:
        task_id = str(record.get("id") or "")
        stopping = _was_being_stopped(record)
        updated = dict(record)
        updated["status"] = "stopped" if stopping else "failed"
        result = dict(updated.get("result") if isinstance(updated.get("result"), dict) else {})
        result["message"] = _interrupted_message(record)
        result["failure_kind"] = "interrupted"
        result["finished_at"] = utc_now()
        updated["result"] = result
        updated["updated_at"] = utc_now()
        try:
            session_records._append_task_log(
                updated,
                level="warn" if stopping else "error",
                message=(
                    "The server stopped while this session was being stopped; it was ended at the next start"
                    if stopping
                    else "The server stopped while this task was running; the task was abandoned"
                ),
            )
        except Exception:
            logger.exception("Could not write the interruption log line for task %s", task_id)
        persist_task(updated)
        logger.warning(
            "Task %s was still %s when the server last stopped; marked as %s.",
            task_id,
            "being stopped" if stopping else "running",
            updated["status"],
        )
    if interrupted:
        _start_interrupted_task_sweep([dict(record) for record in interrupted])
    return len(interrupted)


def _start_interrupted_task_sweep(tasks: list[dict[str, Any]]) -> None:
    threading.Thread(
        target=_sweep_interrupted_tasks,
        args=(tasks,),
        name="interrupted-task-sweep",
        daemon=True,
    ).start()


def finished_backup_message(reported: dict[str, Any]) -> str:
    """What a session says that was left open and is completed with the finished backup the repository holds."""
    return (
        "The server stopped while this backup ran, and the repository holds its finished backup: restore point "
        f"{reported.get('point_id')} was registered from the manifest of the session, and nothing was removed"
    )


def unchecked_backup_message(repository: dict[str, Any], abr_path: str, reason: str) -> str:
    """What a session says that was left open while the repository could not tell whether its backup is finished."""
    return (
        f"whether the backup of this session is finished in {_output_place(repository, abr_path)} could not be checked "
        f"({reason.rstrip('. ') or 'unknown error'}), so what it had written was left there. A rebuild of the "
        "repository registers it when it is finished"
    )


def _complete_finished_backup(task_id: str, reported: dict[str, Any], point: dict[str, Any] | None) -> None:
    message = finished_backup_message(reported)
    with TASK_LOCK:
        stored = TASKS.get(task_id)
        if not isinstance(stored, dict):
            return
        record = dict(stored)
        result = dict(record.get("result") if isinstance(record.get("result"), dict) else {})
        result.pop("failure_kind", None)
        result.update(reported, message=message)
        record.update(status="completed", result=result, updated_at=utc_now())
        session_records._append_task_log(record, level="info", message=message, component="catalog")
        persist_task(dict(record))
    if point is None:
        return
    # What follows a registration may add to the session, as it does when a backup registers its own point
    said = (len(record.get("logs") or []), len(record.get("warnings") or []))
    catalog_events.point_registered(record, point)
    if said != (len(record.get("logs") or []), len(record.get("warnings") or [])):
        _update_finished_task(
            task_id, lambda current: current.update(logs=record["logs"], warnings=record.get("warnings") or [])
        )


def _settle_finished_backup(task: dict[str, Any]) -> bool:
    """Asks the repository about a backup session left open, before anything it wrote is removed.

    A session whose finished backup the repository holds is completed with the restore point registered for it.
    Answers whether what the session wrote has to stay because the repository could not tell.
    """
    if str(task.get("task_type") or "") != "backup":
        return False
    answer = catalog_events.session_left_open(task)
    if answer is None:
        return False
    task_id = str(task.get("id") or "")
    if isinstance(answer.get("result"), dict):
        point = answer.get("point")
        _complete_finished_backup(task_id, answer["result"], point if isinstance(point, dict) else None)
        return False
    location = _interrupted_task_output_location(task)
    if location is None:
        return True
    message = f"{_interrupted(task)}; {unchecked_backup_message(*location, str(answer.get('unknown') or ''))}"
    logger.warning("Task %s: %s", task_id, message)
    _note_interrupted_outcome(task_id, message, log=("warn", message))
    return True


def _sweep_interrupted_tasks(tasks: list[dict[str, Any]]) -> None:
    for task in tasks:
        unchecked = False
        try:
            unchecked = _settle_finished_backup(task)
        except Exception:
            logger.exception("Could not look for the finished backup of interrupted task %s", task.get("id"))
        hyperv = _hyperv_backup_inventory(task)
        if hyperv is not None and not _task_output_is_registered(str(task.get("id") or "")):
            try:
                _end_interrupted_hyperv_tool(task, hyperv)
            except Exception:
                logger.exception("Could not end abr-vhdx-tool of interrupted task %s", task.get("id"))
        try:
            _remove_interrupted_task_snapshot(task)
        except Exception:
            logger.exception(
                "Could not remove the snapshot interrupted task %s left behind", task.get("id")
            )
        try:
            _settle_interrupted_in_place(task)
        except Exception as exc:
            logger.exception("Could not settle the in-place restore interrupted task %s left behind", task.get("id"))
            _note_in_place_unsettled(str(task.get("id") or ""), exc)
        discarded = False
        try:
            discarded = False if unchecked else discard_unregistered_output(task)
        except Exception:
            logger.exception(
                "Could not discard what interrupted task %s left behind", task.get("id")
            )
        if hyperv is None and not unchecked:
            try:
                _note_output_outcome(task, discarded)
            except Exception:
                logger.exception("Could not record what interrupted task %s left behind", task.get("id"))
        if hyperv is not None and not unchecked:
            try:
                _settle_interrupted_hyperv_folder(task, discarded)
            except Exception as exc:
                logger.exception("Could not remove the session folder interrupted task %s left behind", task.get("id"))
                reason = str(exc).rstrip(". ") or type(exc).__name__
                _note_interrupted_outcome(
                    str(task.get("id") or ""), f"{_interrupted(task)}; what it had written could not be removed ({reason})"
                )
        try:
            release_task_access_lock(task)
        except Exception:
            logger.exception(
                "Could not lift the relocation block interrupted task %s left behind", task.get("id")
            )
