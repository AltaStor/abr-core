# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from python.srv.core.mongo_db_wrapper import BACKUPS, catalog_records
from python.srv.core.storage_tool import normalize_immutability_retention_scope

RequestedBackupMode = Literal["auto", "full"]
EffectiveBackupMode = Literal["full", "incremental"]


def restore_point_copied_at(point: dict[str, Any] | None) -> Any:
    copied = (point or {}).get("copy_source")
    if isinstance(copied, dict) and copied.get("created_at"):
        return (point or {}).get("created_at")
    return None


def restore_point_taken_at(point: dict[str, Any] | None) -> Any:
    copied = (point or {}).get("copy_source")
    if isinstance(copied, dict) and copied.get("created_at"):
        return copied.get("taken_at") or copied.get("created_at")
    return (point or {}).get("created_at")


def resolve_requested_backup_mode(parameters: dict[str, Any]) -> RequestedBackupMode:
    value = parameters.get("backup_mode_request")
    if value in (None, ""):
        return "auto"
    normalized = str(value).strip().lower()
    if normalized not in {"auto", "full"}:
        raise ValueError("parameters.backup_mode_request must be 'auto' or 'full'")
    return normalized  # type: ignore[return-value]


def _normalized_execution_type(parameters: dict[str, Any]) -> str | None:
    value = parameters.get("resolved_backup_type")
    if value in (None, ""):
        return None
    normalized = str(value).strip().lower()
    mapping = {
        "incremental": "incremental",
        "activefull": "full",
        "active_full": "full",
        "active-full": "full",
        "syntheticfull": "full",
        "synthetic_full": "full",
        "synthetic-full": "full",
    }
    return mapping.get(normalized, None)


def _points_of_task_chain(task: dict[str, Any]) -> list[dict[str, Any]]:
    job_id = str(task.get("job_id") or "").strip()
    hypervisor_id = str(task.get("hypervisor_id") or "").strip()
    resource_type = str(task.get("resource_type") or "").strip()
    resource_external_id = str(task.get("resource_external_id") or "").strip()
    points = []
    for backup in catalog_records(BACKUPS):
        if str(backup.get("status") or "") not in {"available", "completed", "healthy"}:
            continue
        origin = backup.get("origin") if isinstance(backup.get("origin"), dict) else {}
        source = backup.get("source") if isinstance(backup.get("source"), dict) else {}
        point_vm = str(backup.get("vm_id") or source.get("vm_external_id") or source.get("resource_external_id") or "")
        if job_id:
            matches = str(backup.get("job_id") or origin.get("job_id") or "").strip() == job_id and (
                not resource_external_id or point_vm.strip() == resource_external_id
            )
        else:
            matches = (
                not isinstance(backup.get("copy_source"), dict)
                and bool(hypervisor_id and resource_type and resource_external_id)
                and str(source.get("hypervisor_id") or "").strip() == hypervisor_id
                and str(source.get("resource_type") or "").strip() == resource_type
                and str(source.get("resource_external_id") or "").strip() == resource_external_id
            )
        if matches:
            points.append(backup)
    return points


def has_previous_successful_backup(task: dict[str, Any]) -> bool:
    return bool(_points_of_task_chain(task))


def _newest_point_of_chain(task: dict[str, Any]) -> dict[str, Any] | None:
    points = _points_of_task_chain(task)
    return max(points, key=lambda backup: str(backup.get("created_at") or "")) if points else None


def encryption_changed_since_last_backup(task: dict[str, Any], parameters: dict[str, Any]) -> bool:
    newest = _newest_point_of_chain(task)
    if newest is None:
        return False
    previous_enabled = bool(newest.get("encryption_enabled"))
    previous_key = str(newest.get("encryption_key") or "").strip()
    current_key = str(parameters.get("encryption_key") or "").strip()
    current_enabled = bool(parameters.get("encryption_enabled")) and bool(current_key)
    if previous_enabled != current_enabled:
        return True
    if not current_enabled:
        return False
    if not previous_key:
        return False
    return previous_key != current_key


def resolve_job_backup_mode(task: dict[str, Any], parameters: dict[str, Any]) -> EffectiveBackupMode | None:
    normalized_execution_type = _normalized_execution_type(parameters)
    if normalized_execution_type == "incremental":
        return "incremental"
    if normalized_execution_type == "full":
        return "full"

    if not task.get("job_id") and "backup_mode_request" not in parameters:
        return None

    requested_mode = resolve_requested_backup_mode(parameters)
    if not has_previous_successful_backup(task):
        return "full"
    if requested_mode == "full":
        return "full"
    if encryption_changed_since_last_backup(task, parameters):
        return "full"
    return "incremental"


def next_full_due_at(job: dict[str, Any] | None, *, now: datetime) -> datetime | None:
    schedule = (job or {}).get("active_full_schedule")
    if not isinstance(schedule, dict) or not bool(schedule.get("enabled", True)):
        return None
    from python.srv.services.engine import schedules

    try:
        due = schedules.schedule_next_run(schedule, after=now)
    except Exception:
        return None
    return due if due.tzinfo else due.replace(tzinfo=timezone.utc)


def days_to_next_full(job: dict[str, Any] | None, *, now: datetime) -> int | None:
    due = next_full_due_at(job, now=now)
    if due is None:
        return None
    return max(int(-(-((due - now).total_seconds() / 86400) // 1)), 1)


def _ceil_days(span: timedelta) -> int:
    return max(int(-(-(span.total_seconds() / 86400) // 1)), 1)


def object_lock_expiry(
    job: dict[str, Any] | None,
    immutability: dict[str, Any],
    *,
    block_generation_days: int,
    now: datetime,
) -> datetime | None:
    configured = int(immutability.get("retention_days") or 0)
    if configured < 1:
        return None
    if normalize_immutability_retention_scope(immutability.get("retention_scope")) != "job_retention":
        return now + timedelta(days=configured)
    retention = int((job or {}).get("retention_days") or 0)
    due = next_full_due_at(job, now=now)
    if due is None:
        due = now + timedelta(days=max(int(block_generation_days), 0))
    return due + timedelta(days=max(retention, configured))


def object_lock_actual_retention_days(
    job: dict[str, Any] | None,
    immutability: dict[str, Any],
    *,
    block_generation_days: int,
    now: datetime | None = None,
) -> int:
    moment = now or datetime.now(timezone.utc)
    expiry = object_lock_expiry(
        job, immutability, block_generation_days=block_generation_days, now=moment
    )
    if expiry is None:
        return 0
    return _ceil_days(expiry - moment)


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _chain_generation(chain_id: str) -> tuple[datetime | None, datetime | None]:
    newest: dict[str, Any] | None = None
    newest_created = ""
    for record in catalog_records(BACKUPS):
        if str(record.get("chain_id") or "") != chain_id:
            continue
        created = str(record.get("created_at") or "")
        if newest is None or created > newest_created:
            newest, newest_created = record, created
    if newest is None:
        return None, None
    return (
        _parse_timestamp(newest.get("immutability_generation_started_at")),
        _parse_timestamp(newest.get("immutability_expires_at")),
    )


def object_lock_generation_plan(
    chain_id: str,
    *,
    actual_retention_days: int,
    block_generation_days: int,
    now: datetime,
    starts_segment: bool = False,
    own_expiry: datetime | None = None,
) -> dict[str, Any]:
    if own_expiry is None:
        own_expiry = now + timedelta(days=int(actual_retention_days))
    if int(actual_retention_days) < 1:
        return {"lock_days": 0, "generation_started_at": None, "expires_at": None, "starts_new_generation": False}

    started, expires = (None, None) if starts_segment else _chain_generation(chain_id)
    if started is not None and expires is not None and expires >= own_expiry:
        return {
            "lock_days": _ceil_days(expires - now),
            "generation_started_at": started.isoformat(),
            "expires_at": expires.isoformat(),
            "starts_new_generation": False,
        }

    return {
        "lock_days": _ceil_days(own_expiry - now),
        "generation_started_at": now.isoformat(),
        "expires_at": own_expiry.isoformat(),
        "starts_new_generation": True,
    }


def continues_chain_message(parent_point_id: Any, parent_task_id: Any) -> str:
    return f"Continues this job's backup chain from restore point {parent_point_id} (session {parent_task_id})"


def starts_disk_chain(disk: dict[str, Any]) -> bool:
    """A disk backup that holds the whole disk, from which that disk's chain starts.

    One session can hold a full backup of one disk among incrementals of the others: vCenter backs up a disk added
    or resized since the previous backup in full, and Proxmox VE gives the TPM state a new dirty bitmap every time,
    and any disk whose bitmap a restart or migration lost.
    An entry without a store mode, from an older manifest, continues the chain as before.
    """
    mode = str(disk.get("store_mode") or "").strip().lower()
    return mode.startswith("full") or mode == "synthetic-full"


_BACKUP_KINDS = {"ActiveFull": "full backup", "SyntheticFull": "synthetic full backup", "Incremental": "incremental backup"}
# Why a run is what it is, for the session log. The standard cases need no words.
_BACKUP_REASONS = {
    "FirstRun": "the first of this VM by the job",
    "ForceFull": "asked for at the start",
    "ForceSynthetic": "asked for at the start",
    "ActiveFullSchedule": "on schedule",
    "SyntheticFullSchedule": "on schedule",
    "ActiveFullWindow": "due today",
    "SyntheticFullWindow": "due today",
    "ActiveOverridesSynthetic": "due today, and takes the place of the synthetic full of the same day",
    "RepositorySyntheticUnsupportedEscalatedToActive": "the repository cannot merge a synthetic full",
    "SyntheticFullSourceIncrement": "the newest changes for the synthetic full that follows",
    "EncryptionKeyChanged": "the encryption of the job has changed",
    "IncrementalFallbackToFull": "an incremental was not possible",
    "VmConfigurationChanged": "the configuration of the VM has changed",
    "ChainBaseMismatch": "the chain holds incrementals taken on another job's backup",
    "DamagedChain": "the chain has damaged data",
    "MissingBackups": "the files of the earlier backups are gone",
    "SourceNewChain": "the source has started a new chain",
}


def describe_backup_kind(execution_type: str, execution_reason: str) -> str:
    """What a run takes and why, in words: the API keeps the names (resolved_backup_type, resolved_backup_reason)."""
    kind = _BACKUP_KINDS.get(execution_type, "backup")
    reason = _BACKUP_REASONS.get(execution_reason)
    return f"{kind} ({reason})" if reason else kind
