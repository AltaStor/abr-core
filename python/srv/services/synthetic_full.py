# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from python.srv.core.mongo_db_wrapper import REPOSITORIES
from python.srv.core.storage_tool import (
    StorageToolError,
    chain_retention_till,
    chain_source_names,
    copy_disk_tool_chain,
    describe_bytes,
    ensure_private_directory,
    filesystem_free_bytes,
    is_abr_repository,
    make_durable,
    remove_disk_tool_backup,
    remove_empty_parents,
    s3_block_generation_days,
)
from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.core.utils import utc_now
from python.srv.services.backup_mode import (
    object_lock_expiry,
    object_lock_generation_plan,
)
from python.srv.services.share_mount import unmounted_share_message

logger = logging.getLogger(__name__)

FULL_EXECUTION_TYPES = frozenset({"ActiveFull", "SyntheticFull"})


class SyntheticFullError(RuntimeError):
    pass


class SyntheticFullValidationError(SyntheticFullError):
    pass


DAMAGED_DATA = re.compile(r"crc32c mismatch|\bis corrupt\b", re.IGNORECASE)


def damaged_chain_note(points: list[dict[str, Any]], session_id: str) -> str:
    from python.srv.core.task_executor import cancel_requested
    from python.srv.services.api_errors import ApiError
    from python.srv.services.engine import chain_verify, point_records

    point_ids = {str(point.get("id") or "") for point in points}
    chain_ids = {str(point.get("chain_id") or "") for point in point_records.normalized_backup_points() if str(point.get("id") or "") in point_ids}
    damaged: list[str] = []
    for chain_id in sorted(chain for chain in chain_ids if chain):
        try:
            report = chain_verify.verify_backup_chain(
                chain_id,
                point_ids=point_ids,
                session_id=session_id,
                found_by="synthetic full",
                should_cancel=lambda: cancel_requested(session_id),
            )
        except (ApiError, StorageToolError, OSError) as exc:
            logger.warning("Could not verify chain %s after its synthetic full read damaged data: %s", chain_id, exc)
            return f"The chain could not be verified afterwards ({exc}); check it with abr backup verify --id {chain_id}"
        damaged.extend(report["corrupt"]["damaged"])
        if report.get("canceled") and not damaged:
            return f"The session was stopped before the chain was verified; check it with abr backup verify --id {chain_id}"
    if not damaged:
        return "Verifying the chain afterwards found no damaged restore point"
    return (
        f"Verifying the chain found damaged data in restore point(s) {', '.join(damaged)}: they and the restore points "
        "that build on them are marked corrupt and are not offered for restore, and the job's next run takes an active full"
    )


def is_synthetic_full_task(task: dict[str, Any]) -> bool:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if bool(parameters.get("synthetic_full")):
        return True
    return str(parameters.get("resolved_backup_type") or "") == "SyntheticFull"


def _disk_identity(disk: dict[str, Any], position: int) -> str:
    for key in ("abr_backup_name", "uuid", "datastore_path"):
        value = str(disk.get(key) or "").strip()
        if value:
            return f"{key}:{value}"
    return f"index:{disk.get('index', position)}"


def _artifact_disks(point: dict[str, Any]) -> list[dict[str, Any]]:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    return [disk for disk in artifact.get("disks", []) if isinstance(disk, dict)]


def resolve_source_chain(job_id: str, vm_id: str, repository_id: str | None) -> list[dict[str, Any]]:
    from python.srv.services.engine import point_records

    points = point_records._points_for_job_vm_repo(job_id, vm_id, repository_id)
    segments = point_records._segment_points(points)
    return list(segments[-1]) if segments else []


def validate_chain(points: list[dict[str, Any]]) -> None:
    if not points:
        raise SyntheticFullValidationError(
            "No backup chain was found for this VM in this repository; run a full backup first"
        )
    head = points[0]
    head_type = str(head.get("execution_type") or "")
    if head_type not in FULL_EXECUTION_TYPES:
        raise SyntheticFullValidationError(
            f"The chain starts with a '{head_type or 'unknown'}' restore point; a synthetic full needs it to start with a full backup"
        )
    for point in points[1:]:
        point_type = str(point.get("execution_type") or "")
        if point_type != "Incremental":
            raise SyntheticFullValidationError(
                f"Restore point {point.get('id')} is '{point_type or 'unknown'}'; every backup after the full one must be incremental"
            )
    if len(points) < 2:
        raise SyntheticFullValidationError(
            "The chain holds only a full backup with no incrementals, so a synthetic full would copy it unchanged"
        )

    held = [_point_disks(point) for point in points]
    if any(identity.startswith("index:") for disks in held for identity in disks):
        for point, disks in zip(points[1:], held[1:]):
            if set(disks) != set(held[0]):
                raise SyntheticFullValidationError(
                    f"Restore point {point.get('id')} describes different disks than the full backup it chains onto"
                )
        return
    for identity, disk in held[-1].items():
        position = len(points) - 1
        while (
            position > 0
            and _same_disk(disk, held[position].get(identity))
            and not starts_disk_chain(held[position][identity])
        ):
            position -= 1
        earlier = held[position].get(identity)
        if earlier is None:
            raise SyntheticFullValidationError(
                f"Disk {_disk_name(disk, identity)} of restore point {points[-1].get('id')} is missing from restore "
                f"point {points[position].get('id')} and no later backup of it holds the whole disk, so its chain "
                "cannot be merged; the next active full starts it again"
            )
        if not _same_disk(disk, earlier):
            raise SyntheticFullValidationError(
                f"Disk {_disk_name(disk, identity)} of restore point {points[-1].get('id')} is another disk than the "
                f"one restore point {points[position].get('id')} holds under that name, and no later backup of it "
                "holds the whole disk, so its chain cannot be merged; the next active full starts it again"
            )


def _point_disks(point: dict[str, Any]) -> dict[str, dict[str, Any]]:
    disks = _artifact_disks(point)
    if not disks:
        raise SyntheticFullValidationError(f"Restore point {point.get('id')} records no backup artifacts to merge")
    return {_disk_identity(disk, position): disk for position, disk in enumerate(disks)}


def _disk_uuid(disk: dict[str, Any]) -> str:
    value = str(disk.get("uuid") or "").strip().lower()
    return "" if value in ("n/a", "none", "null", "unknown") else value


def _same_disk(newest: dict[str, Any], earlier: dict[str, Any] | None) -> bool:
    if earlier is None:
        return False
    first, second = _disk_uuid(newest), _disk_uuid(earlier)
    return not (first and second and first != second)


def _disk_name(disk: dict[str, Any], identity: str) -> str:
    return str(disk.get("disk_label") or disk.get("drive") or disk.get("abr_backup_name") or identity)


def merged_disk(position: int, total: int, template: dict[str, Any]) -> str:
    """How the session log names a disk it merges: its number and the VM's name for it (scsi0, Hard disk 1, a Hyper-V
    slot), as a full or an incremental names it, or its backup name when the restore point has no label."""
    label = _disk_name(template, "").strip()
    return f"disk {position + 1}/{total}" + (f" ({label})" if label else "")


def disks_of_newest(points: list[dict[str, Any]], merges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {_disk_identity(disk, position): position for position, disk in enumerate(_artifact_disks(points[-1]))}
    return sorted((merge for merge in merges if merge["identity"] in order), key=lambda merge: order[merge["identity"]])


def starts_disk_chain(disk: dict[str, Any]) -> bool:
    """A disk backup that holds the whole disk, from which that disk's chain starts.

    One session can hold a full backup of one disk among incrementals of the others: vCenter backs up a disk added
    or resized since the previous backup in full, and Proxmox VE gives the TPM state a new dirty bitmap every time,
    and any disk whose bitmap a restart or migration lost.
    An entry without a store mode, from an older manifest, continues the chain as before.
    """
    mode = str(disk.get("store_mode") or "").strip().lower()
    return mode.startswith("full") or mode == "synthetic-full"


def build_disk_merges(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered: dict[str, list[dict[str, Any]]] = {}
    template: dict[str, dict[str, Any]] = {}
    for point in points:
        for position, disk in enumerate(_artifact_disks(point)):
            identity = _disk_identity(disk, position)
            ordered.setdefault(identity, []).append(disk)
            merged = dict(template.get(identity) or {})
            merged.update({key: value for key, value in disk.items() if value not in (None, "")})
            template[identity] = merged

    merges: list[dict[str, Any]] = []
    for identity, disks in ordered.items():
        # The merge accepts a full backup only as the first of a chain, and the layers before it are not needed.
        start = max((position for position, disk in enumerate(disks) if starts_disk_chain(disk)), default=0)
        disks = disks[start:]
        paths = [str(disk.get("abr_path") or "") for disk in disks]
        names = [str(disk.get("abr_backup_name") or "") for disk in disks]
        if not all(paths) or not all(names):
            raise SyntheticFullValidationError(
                f"Disk {identity} is missing stored backup locations, so its chain cannot be merged"
            )
        source_path, qualified = chain_source_names(paths, names)
        merges.append(
            {
                "identity": identity,
                "source_path": source_path,
                "source_names": qualified,
                "template": template[identity],
                "newest": disks[-1],
                "starts_full": starts_disk_chain(disks[0]),
            }
        )
    return merges


def _merged_change_id(newest_disk: dict[str, Any]) -> str:
    return str(newest_disk.get("change_id") or newest_disk.get("next_change_id") or "").strip()


def _discard_partial_merge(
    repository: dict[str, Any],
    destination_path: str | None,
    written: list[str],
    task_root: Path,
    in_flight: str | None = None,
    below: Path | None = None,
) -> None:
    names = list(written)
    if in_flight and in_flight not in names:
        names.append(in_flight)
    stranded: list[str] = []
    for backup_name in names:
        try:
            remove_disk_tool_backup(repository, destination_path, backup_name, timeout=120)
        except StorageToolError:
            if backup_name == in_flight and backup_name not in written:
                continue
            stranded.append(backup_name)
    if stranded:
        logger.error(
            "Synthetic full left %d merged disk(s) behind at %s: %s. Object Lock keeps them until their "
            "retention expires; remove them once it does.",
            len(stranded),
            destination_path or task_root,
            ", ".join(stranded),
        )
    for leftover in ("manifest.json", ".manifest.json.tmp"):
        try:
            (task_root / leftover).unlink(missing_ok=True)
        except OSError:
            logger.warning("Synthetic full could not remove %s", task_root / leftover, exc_info=True)
    try:
        if task_root.exists() and not any(task_root.iterdir()):
            task_root.rmdir()
    except OSError:
        pass
    if below is not None:
        remove_empty_parents(task_root.parent, below=below)


def _repository_storage_root(repository: dict[str, Any]) -> str:
    return str(repository.get("path") or "").strip()


def _free_bytes_at_start(repository: dict[str, Any]) -> int | None:
    from python.srv.core.storage_tool import is_s3_repository

    if is_s3_repository(repository):
        return None
    root = _repository_storage_root(repository)
    if not root:
        return None
    try:
        return filesystem_free_bytes(root)
    except Exception:
        return None


def _largest_point_bytes(points: list[dict[str, Any]]) -> int | None:
    largest = 0
    for point in points:
        try:
            largest = max(largest, int(point.get("size_bytes") or 0))
        except (TypeError, ValueError):
            continue
    return largest or None


def _no_room_detail(
    repository: dict[str, Any],
    points: list[dict[str, Any]],
    free_at_start: int | None,
    *,
    copy: bool = False,
) -> str | None:
    lost = _lost_share(repository)
    if lost:
        return lost
    if free_at_start is None:
        return None
    needed = _largest_point_bytes(points)
    if needed is None or free_at_start >= needed:
        return None
    return _ran_out_of_room_message(repository, needed=needed, free_at_start=free_at_start, copy=copy)


FREE_SPACE_HINT = "Free space in that filesystem, or merge into another repository"
COPY_FREE_SPACE_HINT = "Free space in that filesystem, or copy into another repository"


def _repository_label(repository: dict[str, Any]) -> str:
    name = str(repository.get("name") or repository.get("id") or "the destination")
    root = _repository_storage_root(repository)
    return f"repository {name!r}" + (f" at {root}" if root else "")


def _lost_share(repository: dict[str, Any]) -> str | None:
    from python.srv.services.repository_mounts import share_lost_message

    return share_lost_message(repository)


def _out_of_space_message(repository: dict[str, Any], free_bytes: int | None, *, copy: bool = False) -> str:
    lost = _lost_share(repository)
    if lost:
        return lost
    free = f" ({describe_bytes(free_bytes)} free)" if free_bytes is not None else ""
    return f"The {_repository_label(repository)} ran out of space{free}. {COPY_FREE_SPACE_HINT if copy else FREE_SPACE_HINT}"


def _ran_out_of_room_message(
    repository: dict[str, Any], *, needed: int, free_at_start: int, copy: bool = False
) -> str:
    what, when, hint = ("copy", "copy", COPY_FREE_SPACE_HINT) if copy else ("synthetic full", "merge", FREE_SPACE_HINT)
    return (
        f"The {_repository_label(repository)} ran out of space: this {what} needs about "
        f"{describe_bytes(needed)} and {describe_bytes(free_at_start)} were free when the {when} "
        f"started. {hint}"
    )


def _source_manifest(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    return session_manifests.point_manifest(point)


def _write_synthetic_manifest(
    task: dict[str, Any],
    repository: dict[str, Any],
    task_root: Path,
    destination_path: str | None,
    payload: dict[str, Any],
    written: list[str],
    parent: dict[str, Any] | None = None,
    retention_days: int | None = None,
    retention_till: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Store the manifest of a merged or copied session through the disk tool and in the catalog.

    Answers the manifest as stored, and what the session reports of it: manifest_pending when the repository did
    not take it.
    """
    from python.srv.core.storage_tool import is_s3_repository
    from python.srv.services import session_manifests

    if not is_s3_repository(repository):
        try:
            ensure_private_directory(task_root)
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            raise SyntheticFullError(
                _out_of_space_message(repository, _free_bytes_at_start(repository))
            ) from exc
    manifest = session_manifests.complete_manifest(
        payload,
        task=task,
        repository=repository,
        abr_path=str(destination_path or ""),
        point_id=session_manifests.new_point_id(task),
        parent=parent,
    )
    state = session_manifests.write_session_manifest(
        repository,
        str(destination_path or ""),
        manifest,
        written,
        retention_days=retention_days,
        retention_till=retention_till,
    )
    pending = session_manifests.pending_warning(state)
    if pending:
        logger.warning("Session %s: %s", task.get("id"), pending["message"])
    return manifest, state


def _hypervisor_kind(task: dict[str, Any], manifest: dict[str, Any]) -> str:
    from python.srv.core.mongo_db_wrapper import HYPERVISORS

    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or "")) or {}
    return str(
        task.get("hypervisor_kind")
        or manifest.get("hypervisor_kind")
        or hypervisor.get("kind")
        or "vcenter"
    )


def _nothing_to_merge(job: dict[str, Any] | None, parameters: dict[str, Any], points: list[dict[str, Any]]) -> bool:
    return (
        isinstance(job, dict)
        and str(job.get("job_type") or "") == "backup-copy"
        and len(points) == 1
        and str(points[0].get("execution_type") or "") in FULL_EXECUTION_TYPES
    )


def run_synthetic_full(
    task: dict[str, Any],
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    from python.srv.core.mongo_db_wrapper import JOBS
    from python.srv.core.storage_tool import extract_s3_config, is_s3_repository
    from python.srv.core.task_executor import cancel_requested, task_status
    from python.srv.plugins.vcenter.vcenter_backup import (
        _dir_size_bytes,
        _resolve_backup_storage_layout,
        _resolve_compression_level,
        _resolve_encryption_settings,
        _resolve_tool_timeout_seconds,
        chain_layout,
        disk_entry_timeout_seconds,
    )
    from python.srv.services.backup_copy import synthetic_copy_source
    from python.srv.services.engine import object_lock

    start_time = time.time()
    task_id = str(task.get("id") or "")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    job_id = str(task.get("job_id") or "")
    vm_id = str(task.get("resource_external_id") or "")
    required_task_id = str(parameters.get("requires_task_id") or "")
    if required_task_id:
        prerequisite = task_status(required_task_id)
        if prerequisite != "completed":
            raise SyntheticFullValidationError(
                "The backup that was to supply this run's newest changes finished as "
                f"'{prerequisite or 'unknown'}', so merging now would publish a restore point "
                "that is missing them"
            )

    repository_id = str(parameters.get("repository_id") or "")
    source_repository_id = str(parameters.get("source_repository_id") or "") or repository_id
    repository = REPOSITORIES.get(repository_id)
    source_repository = REPOSITORIES.get(source_repository_id)
    if not isinstance(repository, dict):
        raise SyntheticFullValidationError("The destination repository is no longer registered")
    if not isinstance(source_repository, dict):
        raise SyntheticFullValidationError("The repository holding the backup chain is no longer registered")
    for candidate in (repository, source_repository):
        if not is_abr_repository(candidate):
            raise SyntheticFullValidationError(
                f"Synthetic full backups need a local or s3 repository; '{candidate.get('type')}' cannot merge a chain"
            )
        unmounted = unmounted_share_message(candidate)
        if unmounted:
            raise SyntheticFullValidationError(unmounted)

    points = resolve_source_chain(job_id, vm_id, source_repository_id or None)
    if _nothing_to_merge(JOBS.get(job_id), parameters, points):
        vm_name = str(points[0].get("vm_name") or parameters.get("vm_name") or vm_id)
        return {
            "operation": "backup",
            "worker_mode": "synthetic-full",
            "nothing_copied": True,
            "message": (
                f"Nothing to merge for {vm_name}: its newest restore point in {repository.get('name')} "
                "is already a full backup"
            ),
            "vm_name": vm_name,
            "vm_external_id": vm_id,
        }
    validate_chain(points)
    from python.srv.services import session_manifests

    foreign = session_manifests.foreign_chain_files(points)
    if foreign:
        raise SyntheticFullValidationError("The chain cannot be merged: " + " ".join(foreign))
    merges = disks_of_newest(points, build_disk_merges(points))

    vm_name = str(points[-1].get("vm_name") or parameters.get("vm_name") or vm_id)
    destination_root, task_root, destination_path = _resolve_backup_storage_layout(
        task=task,
        vm_name=vm_name,
        parameters=parameters,
        repository=repository,
        vm_external_id=vm_id,
    )
    storage_layout = chain_layout(task, task_root)
    free_at_start = _free_bytes_at_start(repository)
    source_paths = {merge["source_path"] for merge in merges}
    if repository_id == source_repository_id and destination_path is not None and destination_path in source_paths:
        raise SyntheticFullValidationError(
            "The synthetic full would be written where the chain it reads from is stored"
        )

    compression_level = _resolve_compression_level(parameters)
    _encryption_enabled, encryption_key = _resolve_encryption_settings(parameters)
    timeout_seconds = _resolve_tool_timeout_seconds(parameters)
    job = JOBS.get(job_id) if job_id else None
    retention_days = None
    retention_till = None
    generation: dict[str, Any] | None = None
    if is_s3_repository(repository):
        immutability = extract_s3_config(repository).get("immutability") or {}
        started_at = datetime.now(timezone.utc)
        computed = object_lock.repository_actual_retention_days(job if isinstance(job, dict) else None, immutability)
        retention_days = computed or None
        if retention_days:
            generation = object_lock_generation_plan(
                f"backup::{job_id or '-'}::{vm_id or '-'}::{repository_id or '-'}",
                actual_retention_days=int(retention_days),
                block_generation_days=s3_block_generation_days(),
                now=started_at,
                starts_segment=True,
                own_expiry=object_lock_expiry(
                    job if isinstance(job, dict) else None,
                    immutability,
                    block_generation_days=s3_block_generation_days(),
                    now=started_at,
                ),
            )
            retention_days = int(generation["lock_days"])
            retention_till = chain_retention_till(repository, generation.get("expires_at"))

    total = len(merges)
    disk_outputs: list[dict[str, Any]] = []
    written_names: list[str] = []
    logical_total = 0
    stored_total = 0

    def _emit(progress: int, message: str, **extra: Any) -> None:
        if progress_callback is not None:
            progress_callback(
                {"progress": max(0, min(100, progress)), "message": message, "backup_root": str(task_root), **extra}
            )

    target_name = str(repository.get("name") or repository_id)
    source_name = str(source_repository.get("name") or source_repository_id)
    where = (
        f"in '{target_name}'"
        if source_name == target_name
        else f"from '{source_name}' into '{target_name}'"
    )
    source_clause = "" if source_name == target_name else f" from '{source_name}'"
    _emit(
        0,
        f"Merging {len(points)} restore point(s){source_clause} "
        f"into a synthetic full in '{target_name}'",
    )

    in_flight: str | None = None
    try:
        if not is_s3_repository(repository):
            try:
                ensure_private_directory(task_root.parent)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                raise SyntheticFullError(
                    _out_of_space_message(repository, _free_bytes_at_start(repository))
                ) from exc
        for position, merge in enumerate(merges):
            template = merge["template"]
            backup_name = str(template.get("abr_backup_name") or "")
            base = int(position * 100 / total)
            span = max(int(100 / total), 1)
            disk = merged_disk(position, total, template)
            _emit(base, f"Merging {disk}", written_backup_names=[*written_names, backup_name])
            in_flight = backup_name

            def _on_progress(percent: int, _block: int, base=base, span=span, disk=disk) -> None:
                _emit(base + int(percent * span / 100), f"Merging {disk}: {percent}%")

            try:
                result = copy_disk_tool_chain(
                    source_repository=source_repository,
                    source_abr_path=merge["source_path"],
                    source_names=merge["source_names"],
                    destination_repository=repository,
                    destination_abr_path=destination_path,
                    backup_name=backup_name,
                    compression_level=compression_level,
                    encryption_key=encryption_key,
                    source_encryption_key=encryption_key,
                    retention_days=retention_days,
                    retention_till=retention_till,
                    timeout=disk_entry_timeout_seconds(timeout_seconds, template),
                    on_progress=_on_progress,
                    should_cancel=lambda: cancel_requested(task_id),
                )
            except ProcessCancelled as exc:
                from python.srv.core.task_executor import TaskStopRequested

                raise TaskStopRequested("Synthetic full cancelled; the merged backup was discarded") from exc
            except StorageToolError as exc:
                detail = _no_room_detail(repository, points, free_at_start)
                if not detail and DAMAGED_DATA.search(str(exc)):
                    detail = f"{exc}. {damaged_chain_note(points, task_id)}"
                raise SyntheticFullError(f"Merging {disk} failed: {detail or exc}") from exc
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                raise SyntheticFullError(
                    f"Merging {disk} failed: " + _out_of_space_message(repository, _free_bytes_at_start(repository))
                ) from exc

            written_names.append(backup_name)
            in_flight = None

            logical = int(result.get("raw_data_size") or 0)
            stored = int(result.get("stored_data_size") or 0)
            logical_total += logical
            stored_total += stored
            entry = dict(template)
            entry.update(
                {
                    "abr_path": destination_path,
                    "abr_backup_name": backup_name,
                    "logical_bytes": logical,
                    "stored_bytes": stored,
                    "compression_ratio": (round(stored / logical, 6) if logical else None),
                    "store_mode": "synthetic-full",
                    "merged_from": result.get("merged_from") or len(merge["source_names"]),
                    "repository_id": repository_id,
                    "repository_type": str(repository.get("type") or "local"),
                    "storage_mode": "s3" if is_s3_repository(repository) else "local",
                    "destination_path": "",
                    "parent_path": "",
                    "change_id": _merged_change_id(merge["newest"]),
                    "previous_change_id": "",
                    "utility_change_id": "",
                }
            )
            disk_outputs.append(entry)

        repository_type = str(repository.get("type") or "local")
        if repository_type != "s3" and stored_total <= 0:
            stored_total = _dir_size_bytes(task_root)
        manifest_payload = _source_manifest(points[-1])
        if not manifest_payload:
            raise SyntheticFullError(
                f"The manifest of restore point {points[-1].get('id')} could not be read, so the merged backup "
                "would not be restorable"
            )
        manifest_payload.update(
            {
                "operation": "vm-backup",
                "backup_mode": "full",
                "resolved_backup_type": "SyntheticFull",
                "resolved_backup_reason": str(parameters.get("resolved_backup_reason") or "SyntheticFullWindow"),
                "parent_point_id": None,
                "storage_layout": storage_layout,
                "incremental": False,
                "differential": False,
                "synthetic_full": True,
                "merged_from": len(points),
                "merged_restore_point_ids": [str(point.get("id") or "") for point in points],
                "snapshot_name": "",
                "snapshot_moref": "",
                "disks": disk_outputs,
                "compression_level": compression_level,
                "encryption_enabled": bool(encryption_key),
                "repository_id": repository_id,
                "repository_type": repository_type,
                "storage_mode": "s3" if repository_type == "s3" else "local",
                "repository_storage_path": destination_path if repository_type == "s3" else str(task_root),
                "backup_root": str(task_root),
                "logical_bytes": logical_total,
                "transferred_bytes": stored_total,
                "created_at": utc_now(),
            }
        )
        manifest_payload, manifest_state = _write_synthetic_manifest(
            task,
            repository,
            task_root,
            destination_path,
            manifest_payload,
            written_names,
            retention_days=retention_days,
            retention_till=retention_till,
        )
        try:
            make_durable(task_root, up_to=destination_root)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise SyntheticFullError(
                    _out_of_space_message(repository, _free_bytes_at_start(repository))
                ) from exc
            raise SyntheticFullError(
                f"The synthetic full was written but could not be flushed to stable storage in {task_root}: {exc}. "
                "It is not kept, so a crash cannot leave a restore point with empty files."
            ) from exc
    except BaseException:
        _discard_partial_merge(
            repository, destination_path, written_names, task_root, in_flight=in_flight, below=destination_root
        )
        raise
    from python.srv.services import session_manifests

    pending = session_manifests.pending_warning(manifest_state)
    if pending and progress_callback is not None:
        progress_callback(
            {
                "progress": 99,
                "message": pending["message"],
                "backup_root": str(task_root),
                "log_level": "warn",
                "warning": {**pending, "vm_name": vm_name},
            }
        )
    _emit(
        100,
        f"Synthetic full written to '{target_name}' from {len(points)} restore point(s): "
        f"{logical_total} logical / {stored_total} stored byte(s)",
    )
    logger.info(
        "Synthetic full for task %s merged %d restore point(s) %s across %d disk(s), "
        "%d logical / %d stored byte(s), in %.2f seconds",
        task_id,
        len(points),
        where,
        total,
        logical_total,
        stored_total,
        time.time() - start_time,
    )
    return {
        "operation": "backup",
        "worker_mode": "synthetic-full",
        "hypervisor_kind": _hypervisor_kind(task, manifest_payload),
        "vm_name": vm_name,
        "vm_external_id": vm_id,
        "backup_mode": "full",
        "resolved_backup_type": "SyntheticFull",
        "resolved_backup_reason": str(parameters.get("resolved_backup_reason") or "SyntheticFullWindow"),
        "storage_layout": storage_layout,
        "incremental": False,
        "synthetic_full": True,
        "merged_restore_point_ids": [str(point.get("id") or "") for point in points],
        "merged_from": len(points),
        **({"copy_source": copied} if (copied := synthetic_copy_source(points)) else {}),
        "source_repository_id": source_repository_id,
        "immutability_generation": generation,
        "backup_root": str(task_root),
        "point_id": manifest_payload.get("point_id"),
        "session": manifest_payload.get("session") or "",
        **manifest_state,
        "vm_config": manifest_payload.get("vm_config"),
        "repository_id": repository_id,
        "repository_type": repository_type,
        "storage_mode": "s3" if repository_type == "s3" else "local",
        "repository_storage_path": destination_path if repository_type == "s3" else str(task_root),
        "disk_count": total,
        "disks": disk_outputs,
        "compression_level": compression_level,
        "encryption_enabled": bool(encryption_key),
        "consistency": manifest_payload.get("consistency"),
        "consistency_reason": manifest_payload.get("consistency_reason"),
        "logical_bytes": logical_total,
        "transferred_bytes": stored_total,
        "processed_bytes": logical_total,
        "finished_at": utc_now(),
    }
