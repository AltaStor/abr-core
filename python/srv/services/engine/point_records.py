# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, catalog_records
from python.srv.core.utils import utc_now
from python.srv.services.api_errors import api_error
from python.srv.services.backup_mode import (
    restore_point_copied_at,
    restore_point_taken_at,
    starts_disk_chain,
)
from python.srv.services.engine import common, job_records, server_time
from python.srv.services.engine.constants import POINT_CORRUPT, POINTS_LEAVING

_GFS_FORCED_REASONS = {"ForceFull", "ForceSynthetic"}

CLOCK_SKEW_TOLERANCE = timedelta(seconds=60)

_BEING_DELETED: Counter[str] = Counter()
_BEING_DELETED_LOCK = threading.Lock()

CATALOG_USE_FIELDS = ("backup_chains", "restore_points", "used_bytes", "pending_manifests")


def _chain_id_for_point(job_id: str | None, vm_id: str | None, repository_id: str | None) -> str:
    return f"backup::{job_id or '-'}::{vm_id or '-'}::{repository_id or '-'}"


def _own_copy(value: Any) -> Any:
    return dict(value) if isinstance(value, dict) else list(value) if isinstance(value, list) else value


def _point_ids(point: dict[str, Any]) -> tuple[str, str, str]:
    """The job, the VM and the repository of a stored point, also of one an older version kept elsewhere in the record."""
    origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
    source = point.get("source") if isinstance(point.get("source"), dict) else {}
    placements = point.get("placements") if isinstance(point.get("placements"), list) else []
    placement = next((item for item in placements if isinstance(item, dict)), {})
    return (
        str(point.get("job_id") or origin.get("job_id") or ""),
        str(point.get("vm_id") or source.get("vm_external_id") or source.get("resource_external_id") or ""),
        str(point.get("repository_id") or placement.get("repository_id") or ""),
    )


def catalog_use_by_repository() -> dict[str, dict[str, int]]:
    """What the catalog holds in each repository, counted in one pass over the stored points."""
    chains: dict[str, set[str]] = defaultdict(set)
    use: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys(CATALOG_USE_FIELDS, 0))
    for record in catalog_records(BACKUPS):
        job_id, vm_id, repository_id = _point_ids(record)
        entry = use[repository_id]
        chains[repository_id].add(str(record.get("chain_id") or _chain_id_for_point(job_id, vm_id, repository_id)))
        entry["restore_points"] += 1
        entry["used_bytes"] += common._safe_int(record.get("size_bytes")) or 0
        entry["pending_manifests"] += bool(record.get("manifest_pending"))
    for repository_id, names in chains.items():
        use[repository_id]["backup_chains"] = len(names)
    return dict(use)


def normalize_backup_point(record: dict[str, Any]) -> dict[str, Any]:
    """A stored restore point in the shape of this version, with the current names of its job, inventory and repository.

    The point and its blocks are the caller's to change. What lies deeper, such as an entry of the disks, belongs to
    the catalog: it is replaced, never changed. A full copy of every point would take most of the time of a list."""
    point = {key: _own_copy(value) for key, value in dict(record).items()}
    origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
    source = point.get("source") if isinstance(point.get("source"), dict) else {}
    placements = [_own_copy(item) for item in point["placements"]] if isinstance(point.get("placements"), list) else []
    placement = next((item for item in placements if isinstance(item, dict)), {})
    job_id, vm_id, repository_id = _point_ids(point)
    execution_type = str(point.get("execution_type") or point.get("resolved_backup_type") or point.get("backup_mode") or "")
    if execution_type.lower() == "incremental":
        execution_type = "Incremental"
    elif execution_type.lower() in {"full", "activefull", "active_full", "active-full"}:
        execution_type = "ActiveFull"
    elif execution_type.lower() in {"syntheticfull", "synthetic_full", "synthetic-full"}:
        execution_type = "SyntheticFull"
    execution_reason = str(point.get("execution_reason") or point.get("resolved_backup_reason") or "")
    full_backup = execution_type in {"ActiveFull", "SyntheticFull"} or bool(point.get("full_backup"))
    point["id"] = str(point.get("id") or uuid4())
    point["job_id"] = job_id or None
    point["job_name"] = common._current_name(JOBS, job_id) or str(point.get("job_name") or origin.get("job_name") or "")
    point["vm_id"] = vm_id or None
    point["vm_name"] = str(point.get("vm_name") or source.get("vm_name") or source.get("resource_name") or vm_id or "")
    point["inventory_id"] = str(point.get("inventory_id") or source.get("hypervisor_id") or "")
    point["inventory_name"] = common._current_name(HYPERVISORS, point["inventory_id"]) or str(
        point.get("inventory_name") or source.get("hypervisor_name") or ""
    )
    point["repository_id"] = repository_id or None
    point["repository_name"] = common._repository_name_for(repository_id) or str(
        point.get("repository_name") or placement.get("repository_name") or ""
    )
    for item in placements:
        if isinstance(item, dict):
            item["repository_name"] = common._repository_name_for(str(item.get("repository_id") or "")) or item.get("repository_name")
    point["repository_type"] = str(point.get("repository_type") or placement.get("repository_type") or "")
    point["execution_type"] = execution_type or ("ActiveFull" if full_backup else "Incremental")
    point["execution_reason"] = execution_reason or ("StandardIncremental" if point["execution_type"] == "Incremental" else "")
    point["full_backup"] = full_backup
    point["created_at"] = str(point.get("created_at") or origin.get("created_at") or utc_now())
    point["status"] = str(point.get("status") or "available")
    point["gfs_marks"] = point.get("gfs_marks") if isinstance(point.get("gfs_marks"), dict) else {"weekly": False, "monthly": False, "yearly": False}
    point["gfs_protected"] = bool(point.get("gfs_protected") or any(bool(value) for value in point["gfs_marks"].values()))
    point["parent_point_id"] = point.get("parent_point_id")
    point["segment_id"] = str(point.get("segment_id") or (point["id"] if point["full_backup"] else ""))
    point["chain_id"] = str(point.get("chain_id") or _chain_id_for_point(job_id or None, vm_id or None, repository_id or None))
    point["artifact"] = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    point["placements"] = placements
    return point


def normalized_backup_points() -> list[dict[str, Any]]:
    items = [normalize_backup_point(item) for item in catalog_records(BACKUPS)]
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return items


def grouped_backup_points() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in normalized_backup_points():
        grouped[str(point.get("chain_id") or "")].append(point)
    return grouped


def _points_for_job_vm_repo(job_id: str, vm_id: str, repository_id: str | None) -> list[dict[str, Any]]:
    chain_id = _chain_id_for_point(job_id, vm_id, repository_id)
    return [point for point in grouped_backup_points().get(chain_id, []) if not is_leaving(point)]


@contextmanager
def held_for_deletion(points: Iterable[dict[str, Any]]) -> Iterator[None]:
    ids = {str(point.get("id") or "") for point in points} - {""}
    with _BEING_DELETED_LOCK:
        _BEING_DELETED.update(ids)
    try:
        yield
    finally:
        with _BEING_DELETED_LOCK:
            _BEING_DELETED.subtract(ids)
            for point_id in ids:
                if not _BEING_DELETED[point_id]:
                    del _BEING_DELETED[point_id]


def being_deleted(point_id: Any) -> bool:
    with _BEING_DELETED_LOCK:
        return str(point_id or "") in _BEING_DELETED


def is_leaving(point: dict[str, Any]) -> bool:
    return point.get("status") in POINTS_LEAVING or being_deleted(point.get("id"))


def is_gone(point_id: Any) -> bool:
    point = BACKUPS.get(str(point_id or ""))
    return point is None or is_leaving(point)


def is_usable_point(point: dict[str, Any]) -> bool:
    """Whether a backup can build on a restore point."""
    return str(point.get("status") or "") in {"available", "completed", "healthy"}


def _latest_successful_point(job_id: str, vm_id: str, repository_id: str | None) -> dict[str, Any] | None:
    points = [point for point in _points_for_job_vm_repo(job_id, vm_id, repository_id) if is_usable_point(point)]
    return points[-1] if points else None


def _encryption_differs_from_point(job: dict[str, Any], point: dict[str, Any]) -> bool:
    parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
    current_key = str(parameters.get("encryption_key") or "").strip()
    current_enabled = bool(parameters.get("encryption_enabled")) and bool(current_key)
    previous_enabled = bool(point.get("encryption_enabled"))
    previous_key = str(point.get("encryption_key") or "").strip()
    if current_enabled != previous_enabled:
        return True
    if not current_enabled:
        return False
    if not previous_key:
        return False
    return current_key != previous_key


def _point_manifest(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    return session_manifests.point_manifest(point)


def _chain_base_mismatches(job_id: str, vm_id: str, repository_id: str | None) -> list[str]:
    from python.srv.plugins.vcenter.vcenter_backup import (
        VCenterBackupError,
        _resolve_parent_disk_entry,
    )

    segments = _segment_points(_points_for_job_vm_repo(job_id, vm_id, repository_id))
    points = segments[-1] if segments else []
    by_id = {str(point.get("id") or ""): point for point in points}
    mismatched: list[str] = []
    for point in points:
        parent = by_id.get(str(point.get("parent_point_id") or ""))
        if parent is None or str(point.get("execution_type") or "") != "Incremental":
            continue
        parent_manifest = _point_manifest(parent)
        for disk in _point_manifest(point).get("disks") or []:
            if not isinstance(disk, dict):
                continue
            base = str(disk.get("previous_change_id") or "").strip()
            try:
                parent_disk = _resolve_parent_disk_entry(
                    parent_manifest,
                    datastore_path=str(disk.get("datastore_path") or ""),
                    uuid=str(disk.get("uuid") or ""),
                    index=int(disk.get("index") or 0),
                )
            except (VCenterBackupError, TypeError, ValueError):
                parent_disk = None
            expected = str((parent_disk or {}).get("change_id") or (parent_disk or {}).get("next_change_id") or "").strip()
            if base and base != "*" and expected and base != expected:
                mismatched.append(str(point.get("id") or ""))
                break
    return mismatched


def _chain_base_mismatch_message(points: list[str]) -> str:
    return (
        "This job's backup chain holds incremental backups that were taken on another job's backup of the same "
        f"VM (restore points {', '.join(points)}), so they can miss changes and restore stale or damaged data. "
        "This run is an active full that starts a clean chain."
    )


def damaged_chain_points(job_id: str, vm_id: str, repository_id: str | None) -> list[str]:
    points = _points_for_job_vm_repo(job_id, vm_id, repository_id)
    if not points or points[-1].get("status") != POINT_CORRUPT:
        return []
    damaged = [
        str(point.get("id") or "")
        for point in points
        if point.get("status") == POINT_CORRUPT and (point.get("corruption") or {}).get("kind") == "damaged"
    ]
    return damaged or [str(points[-1].get("id") or "")]


def _point_period_key(point: dict[str, Any], *, kind: str, zone: tzinfo) -> str:
    created = server_time._parse_dt(restore_point_taken_at(point)).astimezone(zone)
    if kind == "weekly":
        iso_year, iso_week, _ = created.isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"
    if kind == "monthly":
        return f"{created.year:04d}-{created.month:02d}"
    return f"{created.year:04d}"


def _gfs_forced(point: dict[str, Any]) -> bool:
    return str(point.get("execution_reason") or "") in _GFS_FORCED_REASONS


def _apply_gfs_marks(
    points: list[dict[str, Any]],
    gfs: dict[str, Any],
    *,
    kept_before: datetime | None = None,
    zone: tzinfo | None = None,
) -> None:
    """Mark the full backups the GFS policy keeps, one a period. A period keeps the point it marked before. Where none
    is marked, a restore point a rebuild brought back that is older than kept_before, the retention window, is
    preferred: the old catalog kept it on purpose."""
    enabled = job_records._coerce_gfs_enabled(gfs.get("enabled"))
    was_marked: dict[tuple[str, str], bool] = {}
    for point in points:
        marks = point.get("gfs_marks") if isinstance(point.get("gfs_marks"), dict) else {}
        for tier in ("weekly", "monthly", "yearly"):
            was_marked[(tier, str(point.get("id") or ""))] = bool(marks.get(tier))
        point["gfs_marks"] = {
            "weekly": bool(marks.get("weekly")),
            "monthly": bool(marks.get("monthly")),
            "yearly": bool(marks.get("yearly")),
        }
    full_points = [point for point in points if bool(point.get("full_backup"))]
    period_zone = zone or server_time._load_timezone(None)
    for key in ("weekly", "monthly", "yearly"):
        # A disabled policy suspends protection (counts stay configured for a later re-enable).
        count = int(gfs.get(key) or 0) if enabled else 0
        if count <= 0:
            for point in full_points:
                point["gfs_marks"][key] = False
            continue
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for point in full_points:
            grouped[_point_period_key(point, kind=key, zone=period_zone)].append(point)
        chosen = []
        for period_key, bucket in grouped.items():
            bucket.sort(key=lambda item: (str(restore_point_taken_at(item) or ""), str(item.get("id") or "")))
            candidates = [item for item in bucket if not _gfs_forced(item)] or bucket
            marked = [item for item in candidates if was_marked.get((key, str(item.get("id") or "")))]
            if not marked and kept_before is not None:
                marked = [
                    item
                    for item in reversed(candidates)
                    if item.get("recovered") and server_time._parse_dt(restore_point_taken_at(item)) < kept_before
                ][:1]
            chosen.append((period_key, marked or candidates[-1:]))
        chosen.sort(key=lambda item: item[0], reverse=True)
        keep_ids = {entry["id"] for _period_key, entries in chosen[:count] for entry in entries}
        for point in full_points:
            point["gfs_marks"][key] = point["id"] in keep_ids
    for point in points:
        point["gfs_protected"] = any(bool(value) for value in point["gfs_marks"].values())


def _points_by_parent(points: list[dict[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for point in points:
        parent_id = str(point.get("parent_point_id") or "")
        point_id = str(point.get("id") or "")
        if parent_id and point_id:
            children[parent_id].append(point_id)
    return children


def _descendant_ids(points: list[dict[str, Any]]) -> dict[str, set[str]]:
    children = _points_by_parent(points)
    descendants: dict[str, set[str]] = {}

    def collect(point_id: str) -> set[str]:
        known = descendants.get(point_id)
        if known is not None:
            return known
        descendants[point_id] = set()
        gathered: set[str] = set()
        for child_id in children.get(point_id, []):
            gathered.add(child_id)
            gathered |= collect(child_id)
        descendants[point_id] = gathered
        return gathered

    for point in points:
        collect(str(point.get("id") or ""))
    return descendants


def _segment_points(points: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    segments: list[list[dict[str, Any]]] = []
    current_segment: list[dict[str, Any]] = []
    for point in points:
        if point.get("full_backup") and current_segment:
            segments.append(current_segment)
            current_segment = []
        current_segment.append(point)
    if current_segment:
        segments.append(current_segment)
    return segments


def _restore_point_artifact(point: dict[str, Any]) -> dict[str, Any]:
    return point.get("artifact") if isinstance(point.get("artifact"), dict) else {}


def _restore_point_placements(point: dict[str, Any]) -> list[dict[str, Any]]:
    placements = point.get("placements") if isinstance(point.get("placements"), list) else []
    return [item for item in placements if isinstance(item, dict)]


def _find_restore_point_placement(point: dict[str, Any], repo: dict[str, Any] | None) -> dict[str, Any] | None:
    placements = _restore_point_placements(point)
    if repo is None:
        return placements[0] if placements else None

    repo_id = str(repo.get("id") or "")
    for placement in placements:
        if str(placement.get("repository_id") or "") == repo_id:
            return placement

    point_repo_id = str(point.get("repository_id") or "")
    point_repo_name = str(point.get("repository_name") or "")
    matches_point_repository = bool(repo_id) and repo_id == point_repo_id
    matches_point_name = bool(point_repo_name) and str(repo.get("name") or "").lower() == point_repo_name.lower()
    if matches_point_repository or matches_point_name:
        artifact = _restore_point_artifact(point)
        return {
            "repository_id": repo.get("id"),
            "repository_name": repo.get("name"),
            "manifest_path": artifact.get("manifest_path"),
            "backup_root": artifact.get("backup_root"),
        }
    return None


def _select_restore_point_placement(point: dict[str, Any], repo: dict[str, Any] | None) -> dict[str, Any] | None:
    placement = _find_restore_point_placement(point, repo)
    if placement is None and repo is not None:
        raise api_error(
            404,
            "restore_point_not_in_repository",
            "Restore point is not available in the selected repository",
            point_id=point.get("id"),
            repository_id=repo.get("id"),
        )
    return placement


def _resolve_restore_manifest_path(point: dict[str, Any], placement: dict[str, Any] | None) -> str:
    """The manifest.json a restore point of 26.11 or earlier recorded, for the sessions without manifest.abrm.

    Empty for a newer point: the restore reads its manifest.abrm through the disk tool.
    """
    artifact = _restore_point_artifact(point)
    candidates = []
    if isinstance(placement, dict):
        candidates.append(placement.get("manifest_path"))
    candidates.append(artifact.get("manifest_path"))
    for value in candidates:
        path_value = str(value or "").strip()
        if path_value:
            return path_value
    return ""


def _restore_point_is_available(point: dict[str, Any]) -> bool:
    return str(point.get("status") or "available").lower() in {"available", "completed", "healthy"}


def _restore_point_size_bytes(point: dict[str, Any]) -> int | None:
    for field_name in ("size_bytes", "data_size_bytes"):
        raw = point.get(field_name)
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass

    artifact = _restore_point_artifact(point)
    total = 0
    found_any = False
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        destination_path = str(disk.get("destination_path") or "").strip()
        if not destination_path:
            continue
        try:
            candidate = Path(destination_path)
            if candidate.is_file():
                total += candidate.stat().st_size
                found_any = True
        except OSError:
            continue
    manifest_path = str(artifact.get("manifest_path") or "").strip()
    if manifest_path:
        try:
            candidate = Path(manifest_path)
            if candidate.is_file():
                total += candidate.stat().st_size
                found_any = True
        except OSError:
            pass
    return total if found_any else None


def _restore_point_type(point: dict[str, Any]) -> str:
    return "full" if bool(point.get("full_backup")) or str(point.get("execution_type") or "") != "Incremental" else "incremental"


def starts_chain(point: dict[str, Any]) -> bool:
    if _restore_point_type(point) == "full":
        return True
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    disks = [disk for disk in artifact.get("disks") or [] if isinstance(disk, dict)]
    return bool(disks) and all(starts_disk_chain(disk) for disk in disks)


def restore_point_to_dto(point: dict[str, Any]) -> dict[str, Any]:
    return {
        "copy_source": point.get("copy_source") if isinstance(point.get("copy_source"), dict) else None,
        "id": point.get("id"),
        "restore_point_id": point.get("id"),
        "backup_id": point.get("chain_id"),
        "job_id": point.get("job_id"),
        "job_name": point.get("job_name"),
        "vm_id": point.get("vm_id"),
        "vm_name": point.get("vm_name"),
        "inventory_id": point.get("inventory_id"),
        "inventory_name": point.get("inventory_name"),
        "repository_id": point.get("repository_id"),
        "repository_name": point.get("repository_name"),
        "repository_type": point.get("repository_type"),
        "inventory": {
            "id": point.get("inventory_id"),
            "name": point.get("inventory_name"),
        },
        "repository": {
            "id": point.get("repository_id"),
            "name": point.get("repository_name"),
            "type": point.get("repository_type"),
        },
        "created_at": point.get("created_at"),
        "taken_at": restore_point_taken_at(point),
        "copied_at": restore_point_copied_at(point),
        "point_type": _restore_point_type(point),
        "execution_type": point.get("execution_type"),
        "execution_reason": point.get("execution_reason"),
        "size_bytes": _restore_point_size_bytes(point),
        "consistency_state": point.get("consistency_state") or point.get("consistency"),
        "consistency": point.get("consistency"),
        "consistency_reason": point.get("consistency_reason"),
        "status": point.get("status"),
        "available": _restore_point_is_available(point),
        "corruption": point.get("corruption") if point.get("status") == POINT_CORRUPT and isinstance(point.get("corruption"), dict) else None,
        "gfs_marks": point.get("gfs_marks"),
        "skipped_disks": _restore_point_artifact(point).get("skipped_disks") or [],
        "immutability_expires_at": point.get("immutability_expires_at"),
        "session_id": (point.get("origin") or {}).get("task_id") if isinstance(point.get("origin"), dict) else None,
        "session": _restore_point_artifact(point).get("session"),
        "server_id": point.get("server_id"),
        "job_type": point.get("job_type"),
        "manifest_pending": bool(point.get("manifest_pending")),
        "manifest_error": point.get("manifest_error") if point.get("manifest_pending") else None,
        "recovered": point.get("recovered") if isinstance(point.get("recovered"), dict) else None,
        "details": point.get("details") if isinstance(point.get("details"), dict) else None,
    }


def _restore_point_matches_vm(point: dict[str, Any], selector: str) -> bool:
    lowered = selector.lower()
    return str(point.get("vm_id") or "") == selector or str(point.get("vm_name") or "").lower() == lowered


def _restore_point_matches_backup(point: dict[str, Any], selector: str) -> bool:
    return str(point.get("chain_id") or "") == selector


def _restore_point_matches_inventory(point: dict[str, Any], selector: str) -> bool:
    lowered = selector.lower()
    return str(point.get("inventory_id") or "") == selector or str(point.get("inventory_name") or "").lower() == lowered


def _resolve_restore_source_point(payload: dict[str, Any]) -> dict[str, Any]:
    point_id = str(payload.get("point_id") or payload.get("restore_point_id") or "").strip()
    backup_id = str(payload.get("backup") or payload.get("backup_id") or "").strip()
    vm_selector = str(payload.get("vm") or "").strip()

    if point_id:
        points = {point["id"]: point for point in normalized_backup_points()}
        point = points.get(point_id)
        if point is None:
            raise api_error(404, "restore_point_not_found", "Restore point not found", point_id=point_id)
        return point

    common._ensure(bool(backup_id), 422, "invalid_restore", "restore start requires --point-id/--restore-point or --backup")
    matching = _backup_points_newest_first(backup_id, vm_selector)
    if not matching:
        raise api_error(
            404,
            "restore_point_not_found",
            "Restore point not found for the selected backup",
            backup_id=backup_id,
            vm=vm_selector or None,
        )
    available = [point for point in matching if _restore_point_is_available(point)]
    return available[0] if available else matching[0]


def _backup_points_newest_first(backup_id: str, vm_selector: str) -> list[dict[str, Any]]:
    matching = [point for point in normalized_backup_points() if _restore_point_matches_backup(point, backup_id)]
    if vm_selector:
        matching = [point for point in matching if _restore_point_matches_vm(point, vm_selector)]
    return sorted(matching, key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)


def _repository_latest_points(repository_id: str) -> list[dict[str, Any]]:
    latest_points: list[dict[str, Any]] = []

    for points in grouped_backup_points().values():
        if not points:
            continue

        latest = points[-1]
        if str(latest.get("repository_id") or "") == repository_id:
            latest_points.append(latest)

    return latest_points


def _repository_chain_points(repository_id: str) -> list[list[dict[str, Any]]]:
    chains: list[list[dict[str, Any]]] = []
    for points in grouped_backup_points().values():
        held = [point for point in points if str(point.get("repository_id") or "") == repository_id]
        if held:
            chains.append(held)
    return chains
