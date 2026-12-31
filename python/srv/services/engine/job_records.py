# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    catalog_records,
    persist_job,
)
from python.srv.core.time_zones import load_zone
from python.srv.core.utils import utc_now
from python.srv.plugins.vcenter import disk_transport
from python.srv.plugins.vcenter.vcenter_backup import QUIESCE_FAILURE_ACTIONS
from python.srv.services import config_backups
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    common,
    replication_settings,
    schedules,
    server_time,
)
from python.srv.services.engine.constants import JOB_TYPES
from python.srv.services.inventory_management import inventory_type_from_record

DERIVED_FULL_SCHEDULE_TIME = "00:00"
DERIVED_FULL_SCHEDULE_TIMEZONE = "UTC"

MAX_RETENTION_DAYS = 3650
DEFAULT_RETENTION_MIN_FULLS = 2
MAX_RETENTION_MIN_FULLS = 100
MAX_GFS_COUNTS = {"weekly": 520, "monthly": 120, "yearly": 99}

MIN_WHOLE_RUN_MINUTES = 24 * 60
WHOLE_RUN_REASONS = {
    "synthetic_full_schedule": "A synthetic full rewrites the whole chain",
    "active_full_schedule": "An active full makes a whole new full backup",
    "verify_schedule": "A verify reads the backup chain",
}

MIN_ENCRYPTION_KEY_LENGTH = 12
MIN_ENCRYPTION_KEY_CLASSES = 3

# A Proxmox VE backup's bandwidth limit, in MiB/s: 0 is none, and 1 TiB/s is beyond any link.
MAX_BANDWIDTH_LIMIT_MIB = 1 << 20

TASK_PARAMETER_CHOICES = {
    "hyperv_consistency": ("application", "crash"),
    "pve_unchanged_stopped_vm": ("skip", "full"),
}

EXECUTION_SCHEDULE_FIELDS = (
    ("active_full_schedule", "active_full_days", "active_full_next_run_at"),
    ("synthetic_full_schedule", "synthetic_full_days", "synthetic_full_next_run_at"),
)
INVALID_SCHEDULES = "invalid_schedules"
DEFAULT_VERIFY_WHOLE_CHAIN_EVERY = 4
MAX_VERIFY_WHOLE_CHAIN_EVERY = 100
VERIFY_SETTING_KEYS = ("verify_schedule", "verify_enabled", "verify_whole_chain_every")


def _time_of_day_in_schedule_timezone(created_at: Any, schedule: dict[str, Any]) -> str:
    moment = server_time._parse_dt(created_at) if created_at else None
    if moment is None:
        return DERIVED_FULL_SCHEDULE_TIME
    return schedules._localize(moment, schedule).strftime("%H:%M")


def _schedule_from_legacy_days(
    days: list[str], base_schedule: Any, created_at: Any = None
) -> dict[str, Any] | None:
    if not days:
        return None
    base = base_schedule if isinstance(base_schedule, dict) else None
    if base is None:
        time_value, timezone_name = DERIVED_FULL_SCHEDULE_TIME, DERIVED_FULL_SCHEDULE_TIMEZONE
    else:
        time_value = str(base.get("time") or "") or _time_of_day_in_schedule_timezone(created_at, base)
        timezone_name = base.get("timezone") or DERIVED_FULL_SCHEDULE_TIMEZONE
    return schedules.normalize_schedule_payload(
        {
            "type": "weekly",
            "days": list(days),
            "time": time_value,
            "timezone": timezone_name,
            "enabled": True,
        }
    )


def _normalize_execution_schedule(
    raw: Any, legacy_days: list[str], base_schedule: Any, created_at: Any
) -> dict[str, Any] | None:
    if raw in (None, ""):
        return _schedule_from_legacy_days(legacy_days, base_schedule, created_at)
    return schedules.normalize_schedule_payload(raw)


def _read_stored_schedule(
    job: dict[str, Any], key: str, raw: Any, read: Callable[[Any], dict[str, Any] | None]
) -> dict[str, Any] | None:
    """A schedule of a stored job. One that an older version accepted and today's rules refuse does not run.

    The job keeps it with the reason in invalid_schedules, where it is read again next time, until an edit replaces it."""
    refused = job.get(INVALID_SCHEDULES) if isinstance(job.get(INVALID_SCHEDULES), dict) else {}
    kept = refused.get(key) if isinstance(refused.get(key), dict) else {}
    value = raw or kept.get("value")
    job[INVALID_SCHEDULES] = {name: entry for name, entry in refused.items() if name != key}
    try:
        return read(value)
    except (ApiError, TypeError, ValueError) as exc:
        job[INVALID_SCHEDULES][key] = {"value": value, "message": str(getattr(exc, "message", "") or exc)}
        return None


def _stored_schedule_next_run(schedule: dict[str, Any] | None) -> str | None:
    try:
        return _execution_schedule_next_run(schedule)
    except ApiError:
        return None


def invalid_schedules_view(job: dict[str, Any]) -> list[dict[str, Any]] | None:
    refused = job.get(INVALID_SCHEDULES) if isinstance(job.get(INVALID_SCHEDULES), dict) else {}
    return [{"schedule": key, "message": entry.get("message"), "value": entry.get("value")} for key, entry in refused.items()] or None


def without_replaced_schedules(job: dict[str, Any], payload: dict[str, Any]) -> None:
    """Drop the refused schedules of an edited job that the edit gave anew or removed."""
    days_keys = {schedule_key: days_key for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS}
    refused = job.get(INVALID_SCHEDULES) if isinstance(job.get(INVALID_SCHEDULES), dict) else {}
    job[INVALID_SCHEDULES] = {
        key: entry
        for key, entry in refused.items()
        if key not in payload and payload.get(days_keys.get(key, "")) is None and not isinstance(job.get(key), dict)
    }


def stored_job_name(record: dict[str, Any]) -> str:
    """The name of a stored job, also of one that an older version kept in the metadata."""
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    return str(record.get("name") or metadata.get("name") or record.get("id") or "")


def as_queued(job: dict[str, Any], parameters: dict[str, Any]) -> dict[str, Any]:
    repository_id = str(parameters.get("source_repository_id") or parameters.get("repository_id") or "")
    if not repository_id or repository_id == str(job.get("repo_id") or ""):
        return job
    name = (REPOSITORIES.get(repository_id) or {}).get("name") or parameters.get("repository_name")
    return {**job, "repo_id": repository_id, "repo_name": name}


def normalize_job_record(record: dict[str, Any]) -> dict[str, Any]:
    item = common._json_clone(record)
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    item["name"] = stored_job_name(item)
    raw_job_type = str(item.get("job_type") or "backup")
    if raw_job_type == "backup" and (metadata.get("copy_job") or item.get("source_job_id") or metadata.get("source_job_id")):
        raw_job_type = "backup-copy"
    item["job_type"] = raw_job_type if raw_job_type in JOB_TYPES else "backup"
    item["inventory_id"] = str(item.get("inventory_id") or item.get("hypervisor_id") or metadata.get("inventory_id") or item.get("source_inventory_id") or "")
    item["inventory_name"] = str(item.get("inventory_name") or metadata.get("inventory_name") or "")
    item["inventory_name"] = common._current_name(HYPERVISORS, item["inventory_id"]) or item["inventory_name"]
    item["vm_ids"] = [
        str(value)
        for value in (
            item.get("vm_ids")
            or metadata.get("vm_ids")
            or metadata.get("vm_external_ids")
            or ([metadata.get("vm_external_id")] if metadata.get("vm_external_id") else [])
        )
        if str(value or "").strip()
    ]
    item["vm_names"] = [
        str(value)
        for value in (
            item.get("vm_names")
            or metadata.get("vm_names")
            or metadata.get("vm")
            or ([metadata.get("vm_name")] if metadata.get("vm_name") else [])
        )
        if str(value or "").strip()
    ]
    item["repo_id"] = str(item.get("repo_id") or metadata.get("repo_id") or metadata.get("repository_id") or (common._split_csv(str(metadata.get("repository_ids") or ""))[0] if isinstance(metadata.get("repository_ids"), str) else (metadata.get("repository_ids") or [None])[0]) or "")
    item["repo_name"] = str(item.get("repo_name") or metadata.get("repo_name") or metadata.get("repository_name") or (common._split_csv(str(metadata.get("repo") or ""))[0] if isinstance(metadata.get("repo"), str) else (metadata.get("repo") or [None])[0]) or "")
    item["repo_name"] = common._repository_name_for(item["repo_id"]) or item["repo_name"]
    item["source_job_id"] = str(item.get("source_job_id") or metadata.get("source_job_id") or "")
    item["source_job_name"] = str(item.get("source_job_name") or metadata.get("source_job_name") or "")
    if item["job_type"] == "backup-copy":
        item["copy_mode"] = str(item.get("copy_mode") or "periodic")
        item["source_job_ids"] = [str(value) for value in item.get("source_job_ids") or [] if str(value or "").strip()] or (
            [item["source_job_id"]] if item["source_job_id"] else []
        )
        item["source_job_names"] = [str(value or "") for value in item.get("source_job_names") or []] or (
            [item["source_job_name"]] if item["source_job_name"] else []
        )
        item["source_repository_ids"] = [str(value) for value in item.get("source_repository_ids") or [] if str(value or "").strip()]
        item["source_repository_names"] = [str(value or "") for value in item.get("source_repository_names") or []]
        item["run_after_job_id"] = str(item.get("run_after_job_id") or "")
        item["run_after_job_name"] = str(item.get("run_after_job_name") or "")
        item["retry_count"] = item.get("retry_count")
        item["retry_interval_minutes"] = item.get("retry_interval_minutes")
        item["copy_window"] = [rule for rule in item.get("copy_window") or [] if isinstance(rule, dict)]
    if item["job_type"] == replication_settings.REPLICATION_JOB_TYPE:
        replication_settings.normalize_replication_fields(item)
    if item["job_type"] == config_backups.JOB_TYPE:
        config_backups.normalize_config_backup_fields(item)
    if item["job_type"] == inventory_backup_settings.JOB_TYPE:
        inventory_backup_settings.normalize_inventory_backup_fields(
            item, lambda value: str((REPOSITORIES.get(value) or {}).get("name") or "")
        )
    raw_schedule = item.get("schedule") if isinstance(item.get("schedule"), dict) else None
    if raw_schedule is None and isinstance(metadata.get("schedule"), dict):
        raw_schedule = metadata.get("schedule")
    item["schedule"] = _read_stored_schedule(item, "schedule", raw_schedule, schedules.normalize_schedule_payload)
    item["schedule_summary"] = item.get("schedule_summary") or schedules._render_schedule_summary(item["schedule"])
    item["retention_days"] = int(item.get("retention_days") or metadata.get("retention_days") or 14)
    item["retention_min_fulls"] = stored_retention_min_fulls(item)
    gfs = item.get("gfs") if isinstance(item.get("gfs"), dict) else {}
    if not gfs and isinstance(item.get("gfs_policy"), dict):
        gfs = item["gfs_policy"]
    item["gfs"] = {
        "weekly": int(gfs.get("weekly") or 0),
        "monthly": int(gfs.get("monthly") or 0),
        "yearly": int(gfs.get("yearly") or 0),
        "enabled": _coerce_gfs_enabled(gfs.get("enabled")),
    }
    item["active_full_days"] = schedules._normalize_day_list(item.get("active_full_days") or metadata.get("active_full_days") or ())
    item["synthetic_full_days"] = schedules._normalize_day_list(item.get("synthetic_full_days") or metadata.get("synthetic_full_days") or ())
    runs = _job_is_enabled(item)
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        item[schedule_key] = _read_stored_schedule(
            item,
            schedule_key,
            item.get(schedule_key) or metadata.get(schedule_key),
            lambda raw, days=item[days_key]: _normalize_execution_schedule(raw, days, item["schedule"], item.get("created_at")),
        )
        if not runs:
            item[next_run_key] = None
        elif not item.get(next_run_key):
            item[next_run_key] = _stored_schedule_next_run(item[schedule_key])
    raw_verify = item.get("verify_schedule") if isinstance(item.get("verify_schedule"), dict) else None
    item["verify_schedule"] = _read_stored_schedule(item, "verify_schedule", raw_verify, schedules.normalize_schedule_payload)
    item["verify_whole_chain_every"] = int(item.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY)
    if not runs or not _schedule_runs(item["verify_schedule"]):
        item["verify_next_run_at"] = None
    elif not item.get("verify_next_run_at"):
        item["verify_next_run_at"] = _stored_schedule_next_run(item["verify_schedule"])
    item["description"] = str(item.get("description") or metadata.get("description") or "")
    task_parameters = item.get("task_parameters")
    if not isinstance(task_parameters, dict):
        task_parameters = metadata.get("task_parameters") if isinstance(metadata.get("task_parameters"), dict) else {}
    item["task_parameters"] = dict(task_parameters)
    item["enabled"] = _job_is_enabled(item)
    invalid = bool(item[INVALID_SCHEDULES])
    if not invalid:
        item.pop(INVALID_SCHEDULES)
    item["schedule_state"] = "disabled" if not item["enabled"] else "invalid" if invalid else "enabled" if item["schedule"] else "manual"
    item["vm_count"] = len(item["vm_ids"]) or len(item["vm_names"])
    if not item["enabled"]:
        item["status"] = "disabled"
    elif _job_has_a_schedule(item):
        item["status"] = "active"
    else:
        item["status"] = str(item.get("status") or "planned")
    item["created_at"] = str(item.get("created_at") or utc_now())
    item["updated_at"] = str(item.get("updated_at") or item["created_at"])
    stored_incremental = item.get("next_incremental_run_at") if "next_incremental_run_at" in item else item.get("next_run_at")
    item.pop("next_run_at", None)
    item["next_incremental_run_at"] = stored_incremental if item["enabled"] else None
    item["last_run_at"] = item.get("last_run_at") or item.get("last_scheduled_at")
    item["last_session_id"] = item.get("last_session_id") or item.get("last_task_id")
    return item


def normalized_job_records() -> list[dict[str, Any]]:
    items = [normalize_job_record(record) for record in catalog_records(JOBS)]
    items.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))
    return items


def _persist_canonical_job(job: dict[str, Any]) -> dict[str, Any]:
    canonical = normalize_job_record(job)
    persist_job(canonical)
    return canonical


def resolve_job(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    return normalize_job_record(common.resolve_selector(normalized_job_records(), name=name, record_id=record_id, label="Job"))


def stored_retention_min_fulls(job: dict[str, Any]) -> int:
    value = job.get("retention_min_fulls")
    return int(value) if value not in (None, "") else 0


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _validate_retention_days(value: Any) -> int:
    days = _whole_number(value)
    common._ensure(days is not None, 422, "invalid_job", "retention-days must be a whole number", retention_days=value)
    common._ensure(days > 0, 422, "invalid_job", "retention-days must be greater than 0", retention_days=value)
    common._ensure(
        days <= MAX_RETENTION_DAYS,
        422,
        "invalid_job",
        f"retention-days must be at most {MAX_RETENTION_DAYS}",
        retention_days=value,
    )
    return days


def _validate_retention_min_fulls(value: Any) -> int:
    count = _whole_number(value)
    common._ensure(
        count is not None and 0 <= count <= MAX_RETENTION_MIN_FULLS,
        422,
        "invalid_job",
        f"retention-min-fulls must be a whole number from 0 to {MAX_RETENTION_MIN_FULLS}",
        retention_min_fulls=value,
    )
    return count


def _validate_gfs_counts(gfs: dict[str, Any]) -> dict[str, int]:
    result = {}
    for key in ("weekly", "monthly", "yearly"):
        value = gfs.get(key)
        count = 0 if value is None else _whole_number(value)
        common._ensure(count is not None, 422, "invalid_job", "GFS counts must be integers", field=key)
        common._ensure(count >= 0, 422, "invalid_job", "GFS counts must be >= 0", field=key)
        common._ensure(
            count <= MAX_GFS_COUNTS[key],
            422,
            "invalid_job",
            f"GFS {key} count must be at most {MAX_GFS_COUNTS[key]}",
            field=key,
        )
        result[key] = count
    return result


def _ensure_known_timezone(schedule: dict[str, Any] | None) -> dict[str, Any] | None:
    name = str((schedule or {}).get("timezone") or "").strip()
    if not name:
        return schedule
    try:
        zone = load_zone(name)
    except (ZoneInfoNotFoundError, ValueError):
        pass
    else:
        # Kept by its current name: "Europe/Kiev" from a browser is stored as
        # "Europe/Kyiv", which every appliance knows.
        schedule["timezone"] = zone.key
        return schedule
    common._ensure(
        name.upper() in server_time._server_timezone_aliases(),
        422,
        "invalid_job",
        f"Unknown time zone {name!r}: use an IANA time zone name such as Europe/Kyiv or UTC",
        timezone=name,
    )
    return schedule


def _schedule_from_request(raw: Any) -> dict[str, Any] | None:
    return _ensure_known_timezone(schedules.normalize_schedule_payload(raw))


def _daily_schedule_from_request(raw: Any, key: str) -> dict[str, Any] | None:
    schedule = _schedule_from_request(raw)
    if isinstance(schedule, dict) and schedule.get("kind") == "periodic":
        common._ensure(
            int(schedule.get("interval_minutes") or 0) >= MIN_WHOLE_RUN_MINUTES,
            422,
            "invalid_schedule",
            f"{WHOLE_RUN_REASONS[key]}, so it runs at most once a day: every must be at least 1d, not {schedule.get('every')}",
            every=schedule.get("every"),
        )
    return schedule


def _ensure_unique_vms(vm_ids: list[str], vm_names: list[str]) -> None:
    seen: set[str] = set()
    for vm_id, vm_name in zip(vm_ids, vm_names):
        common._ensure(
            vm_id not in seen,
            422,
            "invalid_job",
            f"VM {vm_name} is listed more than once",
            vm=vm_name,
        )
        seen.add(vm_id)


def _coerce_gfs_enabled(value: Any, *, default: bool = True) -> bool:
    """`enabled` suspends GFS protection without discarding the configured counts."""
    return default if value is None else bool(value)


def _encryption_key_classes(key: str) -> int:
    return sum(
        (
            any(character.islower() for character in key),
            any(character.isupper() for character in key),
            any(character.isdigit() for character in key),
            any(not character.isalnum() for character in key),
        )
    )


def _known_encryption_keys(task_parameters: Any) -> set[str]:
    stored = task_parameters if isinstance(task_parameters, dict) else {}
    keys = {str(entry.get("key") or "") for entry in stored.get("encryption_keys") or [] if isinstance(entry, dict)}
    keys.add(str(stored.get("encryption_key") or ""))
    return {key.strip() for key in keys if key.strip()}


def _ensure_encryption_key_strength(task_parameters: Any, known: set[str] | None = None) -> None:
    if not isinstance(task_parameters, dict):
        return
    key = task_parameters.get("encryption_key")
    if not isinstance(key, str) or not key.strip() or key.strip() in (known or set()):
        return
    common._ensure(
        key == key.strip(),
        422,
        "invalid_job",
        "Encryption key must not start or end with a space: the key would be stored without it.",
    )
    common._ensure(
        len(key) >= MIN_ENCRYPTION_KEY_LENGTH and _encryption_key_classes(key) >= MIN_ENCRYPTION_KEY_CLASSES,
        422,
        "invalid_job",
        f"Encryption key must be at least {MIN_ENCRYPTION_KEY_LENGTH} characters and mix at least "
        f"{MIN_ENCRYPTION_KEY_CLASSES} of: lowercase letters, uppercase letters, digits, symbols.",
    )


def _normalized_encryption_keys(raw: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        try:
            key_id = int(item.get("key_id"))
        except (TypeError, ValueError):
            continue
        if key_id < 0 or key_id in seen:
            continue
        seen.add(key_id)
        entries.append({"key_id": key_id, "key": key})
    entries.sort(key=lambda entry: entry["key_id"])
    return entries


def _record_encryption_key(keys: list[dict[str, Any]], key: str) -> tuple[list[dict[str, Any]], int]:
    for entry in keys:
        if entry["key"] == key:
            return keys, int(entry["key_id"])
    next_id = max((int(entry["key_id"]) for entry in keys), default=-1) + 1
    return [*keys, {"key_id": next_id, "key": key}], next_id


def _validate_task_parameters(params: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    result = dict(params)
    for key, allowed in TASK_PARAMETER_CHOICES.items():
        if result.get(key) is None:
            continue
        value = str(result[key]).strip().lower()
        common._ensure(
            value in allowed,
            422,
            "invalid_job",
            f"task_parameters.{key} must be one of: {', '.join(allowed)}",
        )
        result[key] = value
    if "compression_level" in result and result["compression_level"] is not None:
        level = _whole_number(result["compression_level"])
        common._ensure(
            level is not None and 0 <= level <= 9,
            422,
            "invalid_job",
            "task_parameters.compression_level must be an integer between 0 and 9",
        )
        result["compression_level"] = level
    if result.get("pve_bandwidth_limit") is not None:
        limit = _whole_number(result["pve_bandwidth_limit"])
        common._ensure(
            limit is not None and 0 <= limit <= MAX_BANDWIDTH_LIMIT_MIB,
            422,
            "invalid_job",
            "task_parameters.pve_bandwidth_limit must be a whole number of MiB/s between 0 and "
            f"{MAX_BANDWIDTH_LIMIT_MIB}",
        )
        result["pve_bandwidth_limit"] = limit or None

    if "vsphere_transport" in result:
        try:
            transport = disk_transport.parse_transport(result["vsphere_transport"], inventory_allowed=True)
        except ValueError as exc:
            raise api_error(422, "invalid_job", f"task_parameters.vsphere_{exc}") from exc
        if transport is None:
            result.pop("vsphere_transport")
        else:
            result["vsphere_transport"] = transport

    if "on_quiesce_failure" in result and result["on_quiesce_failure"] is not None:
        action = str(result["on_quiesce_failure"]).strip().lower().replace("-", "_")
        common._ensure(
            action in QUIESCE_FAILURE_ACTIONS,
            422,
            "invalid_job",
            f"task_parameters.on_quiesce_failure must be one of: {', '.join(QUIESCE_FAILURE_ACTIONS)}",
        )
        result["on_quiesce_failure"] = action

    if result.get("encryption_enabled"):
        key = result.get("encryption_key")
        known = _normalized_encryption_keys(
            result.get("encryption_keys")
            or (previous or {}).get("encryption_keys")
        )
        if not known:
            carried = str((previous or {}).get("encryption_key") or "").strip()
            if carried:
                known = [{"key_id": 0, "key": carried}]
        common._ensure(
            (isinstance(key, str) and bool(key.strip())) or bool(known),
            422,
            "encryption_key_required",
            "Turning encryption on requires an encryption key: supply one with --encryption-key",
        )
        if isinstance(key, str) and key.strip():
            result["encryption_key"] = key.strip()
        else:
            result["encryption_key"] = str(known[-1]["key"])
        known, current_id = _record_encryption_key(known, str(result["encryption_key"]))
        result["encryption_keys"] = known
        result["encryption_key_id"] = current_id
    else:
        kept = _normalized_encryption_keys(result.get("encryption_keys") or (previous or {}).get("encryption_keys"))
        if kept:
            result["encryption_keys"] = kept
        else:
            result.pop("encryption_keys", None)
        result.pop("encryption_key_id", None)
    return result


def _merge_task_parameters(current: dict[str, Any] | None, updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(current or {})
    for key, value in updates.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def job_effective_policy(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "first_run": {"type": "ActiveFull", "reason": "FirstRun"},
        "manual_force_full": {"type": "ActiveFull", "reason": "ForceFull"},
        "active_full_days": list(job.get("active_full_days") or []),
        "synthetic_full_days": list(job.get("synthetic_full_days") or []),
        "active_full_schedule": schedules._schedule_dto(job.get("active_full_schedule")),
        "synthetic_full_schedule": schedules._schedule_dto(job.get("synthetic_full_schedule")),
        "active_overrides_synthetic": True,
        "synthetic_requires_repository_support": True,
        "default": {"type": "Incremental", "reason": "StandardIncremental"},
    }


def stored_slot_next_run(job: dict[str, Any], next_run_key: str) -> Any:
    if next_run_key in job:
        return job.get(next_run_key)
    if next_run_key == "next_incremental_run_at":
        return job.get("next_run_at")
    return None


def _earliest_next_run(job: dict[str, Any]) -> str | None:
    earliest: tuple[datetime, str] | None = None
    for key in ("next_incremental_run_at", "active_full_next_run_at", "synthetic_full_next_run_at"):
        value = job.get(key)
        if not value:
            continue
        try:
            moment = server_time._parse_dt(value)
        except (TypeError, ValueError):
            continue
        if earliest is None or moment < earliest[0]:
            earliest = (moment, str(value))
    return earliest[1] if earliest else None


def job_run_record(run_id: str, *, trigger: str, started_at: str, session_ids: list[str]) -> dict[str, Any] | None:
    if not session_ids:
        return None
    return {"id": run_id, "trigger": trigger, "started_at": started_at, "session_ids": list(session_ids)}


def verify_settings_from_request(
    payload: dict[str, Any], current: dict[str, Any] | None = None, *, job_enabled: bool = True
) -> dict[str, Any]:
    stored = current or {}
    updates: dict[str, Any] = {}
    schedule = stored.get("verify_schedule") if isinstance(stored.get("verify_schedule"), dict) else None
    if "verify_schedule" in payload:
        raw = payload["verify_schedule"]
        if raw is None or (isinstance(raw, str) and raw.strip().lower() in {"", "none", "off"}):
            schedule = None
        else:
            schedule = _daily_schedule_from_request(raw, "verify_schedule")
            common._ensure(
                str((schedule or {}).get("kind") or "") != "weekly" or bool(_schedule_weekdays(schedule)),
                422,
                "invalid_job",
                "A weekly verify schedule needs at least one day (--verify-days)",
            )
        updates["verify_schedule"] = schedule
    if payload.get("verify_enabled") is not None:
        common._ensure(
            isinstance(schedule, dict),
            422,
            "invalid_job",
            "There is no verify schedule to switch on or off; set one with --verify-schedule",
        )
        schedule = dict(schedule, enabled=bool(payload["verify_enabled"]))
        updates["verify_schedule"] = schedule
    if payload.get("verify_whole_chain_every") is not None:
        every = _whole_number(payload["verify_whole_chain_every"])
        common._ensure(
            every is not None and 1 <= every <= MAX_VERIFY_WHOLE_CHAIN_EVERY,
            422,
            "invalid_job",
            f"verify-whole-chain-every must be a whole number from 1 to {MAX_VERIFY_WHOLE_CHAIN_EVERY}",
            verify_whole_chain_every=payload["verify_whole_chain_every"],
        )
        updates["verify_whole_chain_every"] = every
    if "verify_schedule" in updates:
        updates["verify_next_run_at"] = _execution_schedule_next_run(schedule) if job_enabled else None
    return updates


def verify_schedule_view(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "verify_schedule": schedules._schedule_dto(job.get("verify_schedule")),
        "verify_whole_chain_every": int(job.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY),
        "verify_next_run_at": job.get("verify_next_run_at"),
        "last_verify": job.get("last_verify") if isinstance(job.get("last_verify"), dict) else None,
    }


def _execution_schedule_next_run(schedule: dict[str, Any] | None) -> str | None:
    if not isinstance(schedule, dict) or not bool(schedule.get("enabled", True)):
        return None
    return schedules.schedule_next_run(schedule, after=server_time._now_utc()).isoformat()


def _execution_schedule_state_key(schedule_key: str) -> str:
    return schedule_key.removesuffix("_schedule") + "_enabled"


def _requested_execution_schedule_state(payload: dict[str, Any], schedule_key: str) -> bool | None:
    value = payload.get(_execution_schedule_state_key(schedule_key))
    return None if value is None else bool(value)


def _execution_schedule_with_state(
    schedule_key: str,
    schedule: Any,
    state: bool | None,
    legacy_days: Any,
    base_schedule: Any,
    created_at: Any,
) -> Any:
    if state is None:
        return schedule
    if isinstance(schedule, dict):
        return dict(schedule, enabled=state)
    derived = _schedule_from_legacy_days(schedules._normalize_day_list(legacy_days), base_schedule, created_at)
    field = _execution_schedule_state_key(schedule_key)
    common._ensure(
        isinstance(derived, dict),
        422,
        "invalid_job",
        f"{field} switches the job's {schedule_key.removesuffix('_schedule').replace('_', ' ')} schedule on or off, "
        f"and the job has none: give {schedule_key} to create one",
        field=field,
    )
    return dict(derived, enabled=state)


def _has_full_backup_schedule(schedule: Any, legacy_days: Any) -> bool:
    if isinstance(schedule, dict):
        return bool(schedule.get("enabled", True))
    return bool(legacy_days)


def _ensure_full_backup_schedule(job: dict[str, Any]) -> None:
    enabled = any(
        _has_full_backup_schedule(job.get(schedule_key), job.get(days_key))
        for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS
    )
    kind = "backup copy" if job.get("job_type") == "backup-copy" else "backup"
    common._ensure(
        enabled,
        422,
        "invalid_job",
        f"A {kind} job requires at least one full backup schedule so that retention can free the chain: "
        "set an active full or a synthetic full schedule",
    )


def _schedule_weekdays(schedule: Any) -> list[str]:
    if not isinstance(schedule, dict) or str(schedule.get("kind") or "") != "weekly":
        return []
    return schedules._normalize_day_list(schedule.get("weekdays") or [])


def _schedule_runs(schedule: Any) -> bool | None:
    if not isinstance(schedule, dict):
        return None
    return bool(schedule.get("enabled", True))


def _job_has_a_schedule(job: dict[str, Any]) -> bool:
    if isinstance(job.get("schedule"), dict):
        return True
    return any(
        isinstance(job.get(schedule_key), dict)
        for schedule_key, _days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS
    )


def _job_is_enabled(job: dict[str, Any]) -> bool:
    stored = job.get("enabled")
    if isinstance(stored, bool):
        return stored
    schedule = job.get("schedule")
    if isinstance(schedule, dict):
        return bool(schedule.get("enabled", True))
    return True


def session_transport_parameters(inventory: dict[str, Any] | None, job: dict[str, Any] | None = None) -> dict[str, str]:
    """The transport, VDDK library and where each comes from, as the session records them when it is created."""
    if not isinstance(inventory, dict) or inventory_type_from_record(inventory) != "vsphere":
        return {}
    return disk_transport.session_parameters(inventory, job)


def recovered_job_unconfirmed(job: dict[str, Any] | None) -> bool:
    """A job a rebuild or an import recreated from the manifests or the job definitions, whose settings no admin has
    confirmed yet: it stays disabled and its retention deletes nothing until it is enabled."""
    recovered = job.get("recovered") if isinstance(job, dict) else None
    return (
        isinstance(recovered, dict)
        and recovered.get("source") in {"manifest", "job-definitions"}
        and not recovered.get("confirmed")
    )


def _recovered_from(job: dict[str, Any]) -> str:
    """Where a recovered job's settings came from, for the refusals that name it."""
    if (job.get("recovered") or {}).get("source") == "job-definitions":
        return "from the job definitions of a repository"
    return "from the manifests of its sessions"
