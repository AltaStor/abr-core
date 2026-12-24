# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    REPOSITORIES,
    TASKS,
    catalog_records,
    delete_backup,
    persist_backup,
)
from python.srv.core.storage_tool import (
    StorageToolError,
    is_file_repository,
    is_s3_repository,
    read_storage_backup_info,
)
from python.srv.core.utils import utc_now
from python.srv.services import clock_guard
from python.srv.services.api_errors import ApiError
from python.srv.services.backup_mode import restore_point_taken_at
from python.srv.services.engine import (
    chain_deletion,
    common,
    job_records,
    point_records,
    point_storage,
    replication_session,
    server_time,
)
from python.srv.services.engine.constants import (
    BACKUP_KEEPING_JOB_TYPES,
    CHAIN_READER_TYPES,
    POINT_CHAIN_BROKEN,
    POINT_MISSING,
    POINTS_LEAVING,
)
from python.srv.services.engine.point_records import CLOCK_SKEW_TOLERANCE

LOGGER = logging.getLogger(__name__)


_RETENTION_LOCK_REPORTED: set[str] = set()
_NO_BASE = "\0"


def _recovered_at(point: dict[str, Any]) -> str:
    recovered = point.get("recovered") if isinstance(point.get("recovered"), dict) else {}
    return str(recovered.get("at") or "")


def _relink_named_parent(point: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> None:
    if point.get("parent_point_id") or point_records.starts_chain(point):
        return
    named = str(point.get("missing_ancestor_id") or "")
    parent = by_id.get(named)
    if parent is None or parent.get("status") in POINTS_LEAVING:
        return
    if any(str(parent.get(key) or "") != str(point.get(key) or "") for key in ("vm_id", "job_id")):
        return
    if str(parent.get("created_at") or "") >= str(point.get("created_at") or ""):
        return
    if _recovered_at(parent) <= _recovered_at(point):
        return
    old_segment = str(point.get("segment_id") or "")
    segment = str(parent.get("segment_id") or named)
    point["parent_point_id"] = named
    point["segment_id"] = segment
    persist_backup(point)
    for other in by_id.values():
        if old_segment and other is not point and str(other.get("segment_id") or "") == old_segment:
            other["segment_id"] = segment
            persist_backup(other)


def _missing_ancestor(point: dict[str, Any], by_id: dict[str, dict[str, Any]], gone: set[str], unknown: set[str]) -> str | None:
    seen: set[str] = set()
    last = point
    parent_id = str(point.get("parent_point_id") or "")
    while parent_id and parent_id in by_id and parent_id not in seen:
        if parent_id in gone:
            return parent_id
        if parent_id in unknown:
            return None
        seen.add(parent_id)
        last = by_id[parent_id]
        parent_id = str(last.get("parent_point_id") or "")
    if parent_id in by_id or point_records.starts_chain(last):
        return ""
    if parent_id:
        return "" if BACKUPS.get(parent_id) is not None else parent_id
    return str(last.get("missing_ancestor_id") or "") or _NO_BASE


def reconcile_repository_points(repository: dict[str, Any], *, only: set[str] | None = None) -> dict[str, int]:
    """Compare the restore points of a repository, or only the given ones, with the backups stored there."""
    repository_id = str(repository.get("id") or "")
    listings: dict[str, set[str] | None] = {}
    whole_listing: dict[str, set[str]] | None = None
    listed: dict[str, set[str]] = {}
    summary = {"checked": 0, "marked_missing": 0, "marked_chain_broken": 0, "restored": 0, "unreadable": 0}
    points = [
        point
        for point in (point_records.normalize_backup_point(record) for record in catalog_records(BACKUPS))
        if str(point.get("repository_id") or "") == repository_id
    ]
    gone: set[str] = set()
    unknown: set[str] = set()
    present: list[dict[str, Any]] = []
    for point in points:
        point_id = str(point.get("id") or "")
        status = str(point.get("status") or "available")
        if status in POINTS_LEAVING:
            continue
        if only is not None and point_id not in only:
            if status == POINT_MISSING:
                gone.add(point_id)
            continue
        locations = point_storage._point_artifact_locations(point)
        if not locations:
            if status == POINT_MISSING:
                gone.add(point_id)
            continue
        summary["checked"] += 1
        absent = False
        unreadable = False
        for abr_path, backup_name in locations:
            if only is None and whole_listing is None:
                whole_listing = point_storage.stored_backup_listing(repository)
            if abr_path not in listed:
                found = (whole_listing or {}).get(point_storage.listing_key(repository, abr_path))
                listed[abr_path] = (point_storage._whole_backup_names(repository, abr_path, found) if found else None) or set()
            if backup_name in listed[abr_path]:
                continue
            if abr_path not in listings:
                listings[abr_path] = point_storage._whole_backup_names(repository, abr_path)
            names = listings[abr_path]
            if names is None:
                unreadable = True
            elif backup_name not in names:
                absent = True
        if unreadable:
            summary["unreadable"] += 1
            unknown.add(point_id)
            continue
        if not absent:
            present.append(point)
            continue
        gone.add(point_id)
        if status != POINT_MISSING:
            point["status"] = POINT_MISSING
            point.pop("missing_ancestor_id", None)
            persist_backup(point)
            summary["marked_missing"] += 1
            LOGGER.warning(
                "Restore point has no stored data left; marking it missing: point=%s repository=%s",
                point_id,
                repository_id,
            )
    by_id = {str(point.get("id") or ""): point for point in points}
    for point in present:
        _relink_named_parent(point, by_id)
    for point in present:
        status = str(point.get("status") or "available")
        ancestor = _missing_ancestor(point, by_id, gone, unknown)
        if ancestor is None:
            continue
        if ancestor == _NO_BASE:
            if status == POINT_CHAIN_BROKEN and not point.get("missing_ancestor_id"):
                continue
            point["status"] = POINT_CHAIN_BROKEN
            point.pop("missing_ancestor_id", None)
            persist_backup(point)
            summary["marked_chain_broken"] += 1
            LOGGER.warning(
                "Restore point is an incremental linked to no earlier restore point; marking its chain broken: "
                "point=%s repository=%s",
                point.get("id"),
                repository_id,
            )
        elif ancestor:
            if status == POINT_CHAIN_BROKEN and point.get("missing_ancestor_id") == ancestor:
                continue
            point["status"] = POINT_CHAIN_BROKEN
            point["missing_ancestor_id"] = ancestor
            persist_backup(point)
            summary["marked_chain_broken"] += 1
            LOGGER.warning(
                "Restore point builds on a restore point with no stored data left; marking its chain broken: "
                "point=%s missing=%s repository=%s",
                point.get("id"),
                ancestor,
                repository_id,
            )
        elif status in {POINT_MISSING, POINT_CHAIN_BROKEN}:
            point["status"] = "available"
            point.pop("missing_ancestor_id", None)
            persist_backup(point)
            summary["restored"] += 1
    return summary


def ensure_points_mounted(points: list[dict[str, Any]]) -> None:
    repository_ids: set[str] = set()
    for point in points:
        if point.get("status") in POINTS_LEAVING:
            continue
        own = str(point.get("repository_id") or "")
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        disks = [disk for disk in artifact.get("disks") or [] if isinstance(disk, dict)]
        repository_ids.update({str(disk.get("repository_id") or own) for disk in disks} or {own})
    for repository_id in sorted(repository_id for repository_id in repository_ids if repository_id in REPOSITORIES):
        point_storage._ensure_share_mounted(REPOSITORIES[repository_id])


def _looks_lost(point: dict[str, Any]) -> bool:
    """Whether a file of a restore point is not where the catalog has it. Only a listing of its folder is sure."""
    locations = point_storage._point_artifact_locations(point)
    return any(not point_storage._backup_files_present(folder, name) for folder, name in locations)


def _newest_chain(job_id: str, vm_id: str, repository_id: str) -> list[dict[str, Any]]:
    """The restore point the next backup of a VM builds on, and the points that one builds on, down to its full backup."""
    points = point_records._points_for_job_vm_repo(job_id, vm_id, repository_id)
    by_id = {str(point.get("id") or ""): point for point in points}
    point = next((item for item in reversed(points) if point_records.is_usable_point(item)), None)
    chain: list[dict[str, Any]] = []
    while point is not None and point not in chain:
        chain.append(point)
        point = by_id.get(str(point.get("parent_point_id") or ""))
    return chain


def mark_lost_backups(job: dict[str, Any], vm_id: str) -> list[str]:
    """Mark the newest restore points of a VM whose files are gone, so that its next backup does not build on them.

    Looks from the newest usable point down to its full backup, and at older chains only when files are missing there.
    A repository that cannot be read now marks nothing: the backup itself says why."""
    job_id, repository_id = str(job.get("id") or ""), str(job.get("repo_id") or "")
    repository = REPOSITORIES.get(repository_id)
    if not isinstance(repository, dict) or not is_file_repository(repository):
        return []
    lost: list[str] = []
    chain = _newest_chain(job_id, vm_id, repository_id)
    try:
        if chain:
            point_storage._ensure_share_mounted(repository)
        while any(_looks_lost(point) for point in chain):
            reconcile_repository_points(repository, only={str(point.get("id") or "") for point in chain})
            found = [str(point.get("id") or "") for point in reversed(chain)]
            lost.extend(point_id for point_id in found if (BACKUPS.get(point_id) or {}).get("status") == POINT_MISSING)
            older = _newest_chain(job_id, vm_id, repository_id)
            if older[:1] and older[0].get("id") == chain[0].get("id"):
                break
            chain = older
    except (ApiError, OSError) as exc:
        LOGGER.warning("The last backups of VM %s in repository %s could not be looked for: %s", vm_id, repository.get("name"), exc)
    return lost


def _retention_dates(points: list[dict[str, Any]]) -> dict[str, datetime]:
    by_id = {str(point.get("id") or ""): point for point in points}
    descendants = point_records._descendant_ids(points)
    dates: dict[str, datetime] = {}
    for point_id, point in by_id.items():
        candidates = [server_time._parse_dt(restore_point_taken_at(point))]
        for child_id in descendants.get(point_id, set()):
            child = by_id.get(child_id)
            if child is not None:
                candidates.append(server_time._parse_dt(restore_point_taken_at(child)))
        dates[point_id] = min(candidates)
    return dates


def _keep_points_others_still_need(
    to_delete: list[dict[str, Any]],
    points: list[dict[str, Any]],
    *,
    job_id: str,
) -> list[dict[str, Any]]:
    delete_ids = {str(point.get("id") or "") for point in to_delete}
    if not delete_ids:
        return to_delete
    descendants = point_records._descendant_ids(points)
    needed = {
        point_id
        for point_id in delete_ids
        if any(child_id not in delete_ids for child_id in descendants.get(point_id, set()))
    }
    if not needed:
        return to_delete
    for point_id in sorted(needed):
        LOGGER.warning(
            "Retention kept expired restore point %s of job %s: a restore point that chains onto it is "
            "not expired. Its dates do not follow its chain, which happens when the server clock was "
            "ahead while it was written.",
            point_id,
            job_id,
        )
    return [point for point in to_delete if str(point.get("id") or "") not in needed]


def chain_clock_anomalies(chain_id: str) -> list[dict[str, Any]]:
    points = list(point_records.grouped_backup_points().get(str(chain_id or ""), []))
    if not points:
        return []
    now = server_time._now_utc()
    by_id = {str(point.get("id") or ""): point for point in points}
    anomalies: list[dict[str, Any]] = []
    for point in points:
        point_id = str(point.get("id") or "")
        created = server_time._parse_dt(point.get("created_at"))
        if created - now > CLOCK_SKEW_TOLERANCE:
            anomalies.append(
                {
                    "kind": "ahead_of_server_clock",
                    "point_id": point_id,
                    "created_at": str(point.get("created_at") or ""),
                    "server_time": now.isoformat(),
                }
            )
        parent = by_id.get(str(point.get("parent_point_id") or ""))
        if parent is None:
            continue
        parent_created = server_time._parse_dt(parent.get("created_at"))
        if parent_created - created > CLOCK_SKEW_TOLERANCE:
            anomalies.append(
                {
                    "kind": "older_than_its_parent",
                    "point_id": point_id,
                    "created_at": str(point.get("created_at") or ""),
                    "parent_point_id": str(parent.get("id") or ""),
                    "parent_created_at": str(parent.get("created_at") or ""),
                }
            )
    return anomalies


def _point_object_lock(point: dict[str, Any], now: datetime) -> tuple[str, str] | None:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict) or not is_s3_repository(repository):
        return None
    stored_expiry = str(point.get("immutability_expires_at") or "").strip()
    try:
        stored_until = server_time._parse_dt(stored_expiry) if stored_expiry else None
    except (TypeError, ValueError):
        stored_until = None
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    disk = next(
        (
            item
            for item in artifact.get("disks") or []
            if isinstance(item, dict) and item.get("abr_path") and item.get("abr_backup_name")
        ),
        None,
    )
    if disk is not None:
        try:
            info = read_storage_backup_info(repository, str(disk["abr_path"]), str(disk["abr_backup_name"]), timeout=60)
        except StorageToolError:
            LOGGER.debug("Could not read the Object Lock of restore point %s before retention", point.get("id"), exc_info=True)
        else:
            days_left = int(info.get("retention_days") or 0) if isinstance(info, dict) else 0
            if isinstance(info, dict) and str(info.get("immutability") or "none") != "none" and days_left > 0:
                if stored_until is not None and stored_until > now:
                    return stored_expiry, f"for {days_left} more day(s)"
                return (now + timedelta(days=days_left)).replace(microsecond=0).isoformat(), f"for {days_left} more day(s)"
            return None
    if stored_until is not None and stored_until > now:
        return stored_expiry, f"until {stored_expiry}"
    return None


def new_retention_report(job: dict[str, Any], vm_id: str, repository_id: str | None) -> dict[str, Any]:
    return {
        "job_id": str(job.get("id") or ""),
        "vm_id": vm_id,
        "vm_name": None,
        "repository_id": repository_id,
        "points": 0,
        "removed": [],
        "held": [],
        "failed": [],
        "kept_for_chain": [],
        "kept_min_fulls": [],
        "pending_deletion": [],
        "skipped_reason": None,
        "clock_blocked": None,
    }


def _store_gfs_marks(point: dict[str, Any]) -> None:
    marks = {"gfs_marks": point.get("gfs_marks"), "gfs_protected": point.get("gfs_protected")}
    with CATALOG_LOCK:
        current = BACKUPS.get(str(point.get("id") or ""))
        if current is None or all(current.get(key) == value for key, value in marks.items()):
            return
        persist_backup({**current, **marks})


def apply_retention_to_chain(
    job: dict[str, Any],
    *,
    vm_id: str,
    repository_id: str | None,
    report: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Remove the restore points of one chain that the job's retention lets go.

    A segment (a full and the incrementals on it) only goes once every point in
    it has expired and none is kept by GFS, newest point first, so what is left
    always restores. A point whose data is still under Object Lock is not even
    tried: it is reported as held, and so are the older points it depends on.

    ``report``, when given, is filled with what happened (or, with
    ``dry_run``, what would happen) point by point.
    """
    failures: list[dict[str, Any]] = []
    if report is None:
        report = new_retention_report(job, vm_id, repository_id)
    points = point_records._points_for_job_vm_repo(str(job["id"]), vm_id, repository_id)
    report["points"] = len(points)
    if not points:
        return failures
    report["vm_name"] = points[-1].get("vm_name")
    if job_records.recovered_job_unconfirmed(job):
        report["skipped_reason"] = (
            f"the job was recreated {job_records._recovered_from(job)} and its retention is not confirmed yet; its "
            "restore points are kept until an admin enables it"
        )
        return failures
    reading = replication_session.sessions_reading(str(job["id"]), vm_id)
    if reading:
        report["skipped_reason"] = (
            f"replication session {reading[0]['id']} is reading this chain; its expired restore points go once that "
            "run has finished"
        )
        return failures
    restoring = chain_deletion._sessions_reading_chain(points)
    if restoring:
        reader = restoring[0]
        until = "that restore has finished" if reader.get("task_type") == "restore" else "that session is closed"
        report["skipped_reason"] = (
            f"{CHAIN_READER_TYPES[str(reader.get('task_type'))].lower()} {reader['id']} is reading this chain; its "
            f"expired restore points go once {until}"
        )
        return failures
    unmounted = point_storage._point_repository_unmounted(points[-1])
    if unmounted:
        report["skipped_reason"] = unmounted
        report["repository_unavailable"] = unmounted
        LOGGER.warning(
            "Retention deleted nothing for job %s, VM %s in repository %s: %s",
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            unmounted,
        )
        return failures
    clock_block = clock_guard.retention_block()
    report["clock_blocked"] = clock_block
    if clock_block and not dry_run:
        report["skipped_reason"] = clock_block
        LOGGER.warning(
            "Retention deleted nothing for job %s, VM %s in repository %s: %s",
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            clock_block,
        )
        return failures
    now = server_time._now_utc()
    retention_days = int(job.get("retention_days") or 0)
    cutoff = now - timedelta(days=retention_days)
    schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
    point_records._apply_gfs_marks(
        points,
        dict(job.get("gfs") or {}),
        kept_before=cutoff,
        zone=server_time._load_timezone(schedule.get("timezone")),
    )
    retention_dates = _retention_dates(points)

    def expired(point: dict[str, Any]) -> bool:
        return retention_dates[str(point.get("id") or "")] < cutoff

    def keep(point: dict[str, Any]) -> None:
        if not dry_run:
            _store_gfs_marks(point)

    to_delete: list[dict[str, Any]] = []
    for segment in point_records._segment_points(points):
        full_point = segment[0]
        other_points = segment[1:]
        expired_flags = [expired(point) for point in segment]
        all_expired = all(expired_flags)
        if full_point.get("gfs_protected"):
            if other_points and all(expired(point) and not point.get("gfs_protected") for point in other_points):
                to_delete.extend(other_points)
            continue
        if all_expired and not any(point.get("gfs_protected") for point in segment):
            to_delete.extend(segment)
    min_fulls = job_records.stored_retention_min_fulls(job)
    newest_segments = point_records._segment_points(points)[-min_fulls:] if min_fulls > 0 else []
    newest_fulls = {point["id"] for segment in newest_segments for point in segment}
    floor_kept = [point for point in to_delete if point["id"] in newest_fulls]
    if floor_kept:
        report["kept_min_fulls"] = [str(point.get("id") or "") for point in floor_kept]
        to_delete = [point for point in to_delete if point["id"] not in newest_fulls]
        LOGGER.info(
            "Retention keeps %d expired restore point(s) of job %s, VM %s, repository %s: they belong to the "
            "newest %d full backup(s) of the chain, which the job keeps whatever their age (retention-min-fulls)",
            len(floor_kept),
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            min_fulls,
        )
    to_delete = _keep_points_others_still_need(to_delete, points, job_id=str(job.get("id") or ""))
    if not to_delete:
        for point in points:
            keep(point)
        return failures
    delete_ids = {point["id"] for point in to_delete}
    removed_points: list[dict[str, Any]] = []
    for segment in point_records._segment_points(points):
        segment_to_delete = [point for point in segment if point["id"] in delete_ids]
        if not segment_to_delete:
            for point in segment:
                keep(point)
            continue

        blocked = False
        for point in reversed(segment_to_delete):
            point_id = str(point.get("id") or "")
            if blocked:
                report["kept_for_chain"].append(point_id)
                keep(point)
                continue
            held = _point_object_lock(point, now)
            if held:
                until, remaining = held
                if point_id not in _RETENTION_LOCK_REPORTED:
                    _RETENTION_LOCK_REPORTED.add(point_id)
                    LOGGER.info(
                        "Retention keeps expired restore point %s of job %s while Object Lock holds it %s; "
                        "it is removed on the first pass after the lock expires",
                        point_id,
                        job.get("id"),
                        remaining,
                    )
                report["held"].append({"point_id": point_id, "until": until})
                keep(point)
                blocked = True
                continue
            if dry_run:
                report["removed"].append(point_id)
                continue
            chain_deletion._mark_for_deletion([point_id])
            removal = point_storage._delete_backup_artifacts_from_point(point)
            if removal:
                delete_backup(point["id"])
                removed_points.append(point)
                _RETENTION_LOCK_REPORTED.discard(point_id)
                report["removed"].append(point_id)
                LOGGER.info(
                    "Retention removed restore point %s (%s, created %s) of job %s, VM %s, repository %s: "
                    "it and the points that chain onto it are older than the job's retention of %d day(s) "
                    "(cutoff %s, server time %s)",
                    point_id,
                    point.get("execution_type") or "unknown",
                    point.get("created_at"),
                    job.get("id"),
                    report.get("vm_name") or vm_id,
                    repository_id,
                    retention_days,
                    cutoff.isoformat(timespec="seconds"),
                    now.isoformat(timespec="seconds"),
                )
            else:
                LOGGER.error(
                    "Retention failed to delete backup artifacts; keeping catalog entry for retry: "
                    "point=%s job=%s vm=%s repository=%s",
                    point.get("id"),
                    job.get("id"),
                    vm_id,
                    repository_id,
                )
                failure = {
                    "point_id": point_id,
                    "job_id": str(job.get("id") or ""),
                    "vm_id": vm_id,
                    "repository_id": repository_id,
                }
                report["failed"].append(point_id)
                if isinstance(removal, point_storage.StorageRefusal):
                    failure["refusal"] = chain_deletion._refusal_cause(point, removal.reason)
                    report["pending_deletion"].append(point_id)
                else:
                    chain_deletion._unmark_for_deletion(point)
                failures.append(failure)
                keep(point)
                blocked = True
        for point in segment:
            if point["id"] not in delete_ids:
                keep(point)
    chain_deletion._remove_emptied_point_folders(removed_points)
    LOGGER.info(
        "Retention%s for job %s, %s VM %s (%s) in repository %s: %d restore point(s), %s %d, "
        "held by Object Lock %d, kept for their chain %d, failed %d",
        " preview" if dry_run else "",
        job.get("id"),
        str(points[-1].get("hypervisor_kind") or "unknown") if points else "unknown",
        report.get("vm_name") or vm_id,
        vm_id,
        repository_id,
        len(points),
        "would remove" if dry_run else "removed",
        len(report["removed"]),
        len(report["held"]),
        len(report["kept_for_chain"]),
        len(report["failed"]),
    )
    return failures


def _job_chains(job_id: str) -> list[tuple[str, str | None]]:
    chains: dict[tuple[str, str | None], None] = {}
    for point in point_records.normalized_backup_points():
        if str(point.get("job_id") or "") != job_id:
            continue
        chains[(str(point.get("vm_id") or ""), point.get("repository_id") or None)] = None
    return list(chains)


def run_job_retention(job_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Apply (or preview) a backup job's retention to every chain it wrote.

    Retention also runs after each backup, for that backup's own chain; this
    covers all of them at once, including VMs that have since left the job.
    A chain with a backup of the same VM in flight is skipped, so that the
    point the running backup chains onto cannot go from under it.
    """
    job = job_records.resolve_job(record_id=job_id)
    common._ensure(
        job.get("job_type") in BACKUP_KEEPING_JOB_TYPES,
        422,
        "invalid_job",
        "Retention applies to backup and backup copy jobs; a replication job keeps no restore points of its own",
    )
    busy_vms = {
        str(task.get("resource_external_id") or "")
        for task in catalog_records(TASKS)
        if str(task.get("job_id") or "") == str(job["id"])
        and common._session_state(task) in {"queued", "running", "stopping"}
    }
    chains = []
    for vm_id, repository_id in _job_chains(str(job["id"])):
        report = new_retention_report(job, vm_id, repository_id)
        if vm_id in busy_vms:
            report["skipped_reason"] = "a backup of this VM is running"
            report["points"] = len(point_records._points_for_job_vm_repo(str(job["id"]), vm_id, repository_id))
        else:
            apply_retention_to_chain(job, vm_id=vm_id, repository_id=repository_id, report=report, dry_run=dry_run)
        report["repository_name"] = common._repository_name_for(str(repository_id or "")) if repository_id else None
        report["kept"] = report["points"] - len(report["removed"])
        chains.append(report)
    summary = {
        "chains": len(chains),
        "points": sum(item["points"] for item in chains),
        "removed": sum(len(item["removed"]) for item in chains),
        "held": sum(len(item["held"]) for item in chains),
        "kept_min_fulls": sum(len(item["kept_min_fulls"]) for item in chains),
        "failed": sum(len(item["failed"]) for item in chains),
        "skipped": sum(1 for item in chains if item["skipped_reason"]),
        "unavailable": sum(1 for item in chains if item.get("repository_unavailable")),
    }
    return {
        "job_id": str(job["id"]),
        "job_name": str(job.get("name") or ""),
        "dry_run": bool(dry_run),
        "clock_blocked": clock_guard.retention_block(),
        "retention_days": int(job.get("retention_days") or 0),
        "retention_min_fulls": job_records.stored_retention_min_fulls(job),
        "gfs": dict(job.get("gfs") or {}),
        "summary": summary,
        "chains": chains,
        "ran_at": utc_now(),
    }
