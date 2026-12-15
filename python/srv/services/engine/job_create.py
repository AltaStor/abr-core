# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    JOBS,
    RESOURCES_BY_HV,
    catalog_records,
)
from python.srv.core.storage_tool import STORAGE_LAYOUT_BY_ID
from python.srv.core.utils import utc_now
from python.srv.plugins.vcenter import disk_transport
from python.srv.services import backup_retries, config_backups
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.backup_copy import apply_copy_settings
from python.srv.services.engine import (
    common,
    inventory_admin,
    inventory_records,
    inventory_tree,
    job_records,
    job_views,
    replication_settings,
    repository_records,
    schedules,
    server_time,
)
from python.srv.services.engine.job_records import (
    DEFAULT_RETENTION_MIN_FULLS,
    DEFAULT_VERIFY_WHOLE_CHAIN_EVERY,
)
from python.srv.services.inventory_management import inventory_type_from_record


def _resolve_vm_selection(
    inventory_id: str,
    vm_tokens: list[str],
    *,
    auto_discover: bool = False,
) -> tuple[list[str], list[str]]:
    vms = inventory_records._resolve_inventory_vm_records(inventory_id)
    if not vms and auto_discover:
        # Lazily discover VMs the first time names need resolving so callers do
        # not have to run an explicit `inventory rescan` between `inventory add`
        # and `job create`. rescan_inventory is idempotent (it replaces the
        # discovered resource set, so no duplicate entries) and raises a
        # meaningful 502 `inventory_rescan_failed` if discovery itself fails,
        # which surfaces a real error instead of the misleading
        # "no discovered VMs" message below. discover_inventory_vms is
        # serialised per-inventory, so it coalesces with any in-flight
        # background scan from `inventory add` rather than scanning twice.
        vms = inventory_admin.discover_inventory_vms(inventory_id)
    if not vms:
        if auto_discover:
            message = "Inventory discovery returned no virtual machines."
        else:
            message = (
                "Inventory has no discovered VMs. After inventory add, run "
                "inventory rescan before using VM names in job create."
            )
        raise api_error(
            409,
            "inventory_not_scanned",
            message,
            inventory_id=inventory_id,
        )
    vm_ids = []
    vm_names = []
    for token in vm_tokens:
        lowered = token.lower()
        matches = [
            item
            for item in vms
            if str(item.get("external_id") or "") == token
            or str(item.get("name") or "").lower() == lowered
            or (
                isinstance(item.get("payload"), dict)
                and lowered in {
                    str(item["payload"].get(key) or "").lower()
                    for key in ("path", "inventory_path", "vm_path", "vmx_path")
                    if str(item["payload"].get(key) or "").strip()
                }
            )
        ]
        if not matches:
            raise api_error(404, "vm_not_found", "VM not found in inventory", inventory_id=inventory_id, vm=token)
        if len(matches) > 1:
            raise api_error(409, "ambiguous_vm", "Multiple VMs matched the provided selector", inventory_id=inventory_id, vm=token)
        vm_ids.append(str(matches[0].get("external_id")))
        vm_names.append(str(matches[0].get("name") or matches[0].get("external_id")))
    return vm_ids, vm_names


def _vm_state_warnings(inventory_id: str, vm_ids: list[str]) -> list[str]:
    from python.srv.plugins.vcenter.vcenter import vm_state_problem

    resources = RESOURCES_BY_HV.get(str(inventory_id)) or {}
    warnings = []
    for vm_id in vm_ids:
        resource = resources.get(("virtual_machine", str(vm_id))) or {}
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        problem = vm_state_problem(str(resource.get("name") or vm_id), payload.get("connection_state"))
        if problem:
            warnings.append(f"{problem}. Until then its backups fail")
    return warnings


def create_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    vm_tokens = payload.get("vms")
    repo_name = payload.get("repo")
    repo_id = payload.get("repo_id")
    inventory_name = payload.get("inventory")
    inventory_id = payload.get("inventory_id")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = job_records._validate_retention_days(payload["retention_days"]) if "retention_days" in payload else 14
    retention_min_fulls = (
        job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = job_records._validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = job_records._coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else None)
    active_full_days = schedules._normalize_day_list(payload.get("active_full_days") or common._split_csv(payload.get("active_full_days_csv")))
    synthetic_full_days = schedules._normalize_day_list(payload.get("synthetic_full_days") or common._split_csv(payload.get("synthetic_full_days_csv")))
    active_full_schedule = job_records._daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = job_records._daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not job_records._schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not job_records._schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = job_records._execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        job_records._requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = job_records._execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        job_records._requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else payload.get("backup_options")
    if task_parameters is None:
        task_parameters = {}
    common._ensure(isinstance(task_parameters, dict), 422, "invalid_job", "task_parameters must be an object")
    job_records._ensure_encryption_key_strength(task_parameters)
    task_parameters = job_records._validate_task_parameters(task_parameters)
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    job_records._ensure_full_backup_schedule(
        {
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    common._ensure(bool(vm_tokens), 422, "invalid_job", "Backup jobs require at least one VM")
    common._ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    repository = repository_records.resolve_repository(name=repo_name, record_id=repo_id) if (repo_name or repo_id) else repository_records._default_repository_for_job()
    tokens = vm_tokens if isinstance(vm_tokens, list) else common._split_csv(str(vm_tokens))
    if inventory_name or inventory_id:
        inventory = inventory_records.resolve_inventory(name=inventory_name, record_id=inventory_id)
    else:
        candidate_inventories = []
        for item in inventory_records.list_inventory_records():
            try:
                _resolve_vm_selection(str(item["id"]), tokens)
                candidate_inventories.append(item)
            except ApiError:
                continue
        common._ensure(
            len(candidate_inventories) == 1,
            422 if not candidate_inventories else 409,
            "inventory_required" if not candidate_inventories else "ambiguous_inventory",
            "Job create requires --inventory/--inventory-id unless VM names resolve uniquely to one inventory",
            vm_tokens=tokens,
        )
        inventory = candidate_inventories[0]
    inventory_tree._ensure_hosts_reach_repository(inventory["id"], repository)
    vm_ids, vm_names = _resolve_vm_selection(str(inventory["id"]), tokens, auto_discover=True)
    job_records._ensure_unique_vms(vm_ids, vm_names)
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup",
        "inventory_id": inventory["id"],
        "inventory_name": inventory["name"],
        "vm_ids": vm_ids,
        "vm_names": vm_names,
        "repo_id": repository["id"],
        "repo_name": repository["name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": job_records._execution_schedule_next_run(active_full_schedule) if base_is_enabled else None,
        "synthetic_full_next_run_at": job_records._execution_schedule_next_run(synthetic_full_schedule) if base_is_enabled else None,
        **job_records.verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    _ensure_job_transport(job)
    _ensure_job_guest_consistency(job, task_parameters)
    job["retry_count"], job["retry_interval_minutes"] = backup_retries.settings_from_request(payload, {}, creating=True)
    created = job_views.job_to_dto(job_records._persist_canonical_job(job))
    warnings = _vm_state_warnings(str(inventory["id"]), vm_ids)
    return {**created, "warnings": warnings} if warnings else created


def create_backup_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = job_records._validate_retention_days(payload["retention_days"]) if payload.get("retention_days") is not None else 14
    retention_min_fulls = (
        job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = job_records._validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = job_records._coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else payload.get("gfs_enabled"))
    active_full_days = schedules._normalize_day_list(payload.get("active_full_days") or ())
    synthetic_full_days = schedules._normalize_day_list(payload.get("synthetic_full_days") or ())
    active_full_schedule = job_records._daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = job_records._daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not job_records._schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not job_records._schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = job_records._execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        job_records._requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = job_records._execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        job_records._requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else {}
    job_records._ensure_encryption_key_strength(task_parameters)
    task_parameters = job_records._validate_task_parameters(task_parameters)
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    job_records._ensure_full_backup_schedule(
        {
            "job_type": "backup-copy",
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup-copy",
        "inventory_id": "",
        "inventory_name": "",
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": job_records._execution_schedule_next_run(active_full_schedule) if job_enabled else None,
        "synthetic_full_next_run_at": job_records._execution_schedule_next_run(synthetic_full_schedule) if job_enabled else None,
        **job_records.verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    apply_copy_settings(job, payload, creating=True)
    return job_views.job_to_dto(job_records._persist_canonical_job(job))


def create_replication_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": replication_settings.REPLICATION_JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
        "replica": {},
        "run_pending": False,
    }
    replication_settings.apply_replication_settings(job, payload, creating=True)
    return job_views.job_to_dto(job_records._persist_canonical_job(job))


def create_config_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    """A job that exports the catalog into the root of its repositories on its schedule, keeping two copies."""
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    schedule_runs = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else schedule_runs
    description = str(payload.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": config_backups.JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and schedule_runs else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    config_backups.apply_config_backup_settings(job, payload, creating=True)
    return job_views.job_to_dto(job_records._persist_canonical_job(job))


def create_inventory_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    """A job that backs up the configuration of one inventory into its repositories on its schedule, a day by default.

    A recovery key, when the job has one, is in the answer as new_recovery_key and nowhere else.
    """
    from python.srv.services.inventory_backup import job as inventory_backup_job

    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(
        raw_schedule if raw_schedule not in (None, "") else inventory_backup_settings.DEFAULT_SCHEDULE
    )
    schedule_runs = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = schedule_runs if payload.get("enabled", True) else False
    description = str(payload.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    inventory = inventory_backup_job.resolve_inventory(payload)
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": inventory_backup_settings.JOB_TYPE,
        "inventory_id": inventory["id"],
        "inventory_name": inventory.get("name"),
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and job_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    _, new_recovery_key = inventory_backup_job.apply_inventory_backup_settings(job, payload, creating=True)
    answer = job_views.job_to_dto(job_records._persist_canonical_job(job))
    if new_recovery_key:
        answer["new_recovery_key"] = new_recovery_key
    return answer


def create_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    source_job = job_records.resolve_job(
        name=payload.get("source") or payload.get("source_job"),
        record_id=payload.get("source_id") or payload.get("source_job_id"),
    )
    common._ensure(
        not config_backups.is_config_backup_job(source_job),
        422,
        "invalid_job",
        f"{source_job.get('name')} is a config-backup job, which is not copied: create another with "
        "abr job create-config-backup",
    )
    common._ensure(
        not inventory_backup_settings.is_inventory_backup_job(source_job),
        422,
        "invalid_job",
        f"{source_job.get('name')} is an inventory-backup job, which is not copied: it already stores its backups in "
        "every repository it names",
    )
    repository_selector_name = payload.get("repo") or payload.get("repository")
    repository_selector_id = payload.get("repo_id") or payload.get("repository_id")
    repository = repository_records.resolve_repository(name=repository_selector_name, record_id=repository_selector_id) if (repository_selector_name or repository_selector_id) else None
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else common._json_clone(source_job.get("schedule"))
    enabled_override = payload.get("enabled")
    if isinstance(schedule, dict) and enabled_override is not None:
        schedule["enabled"] = bool(enabled_override)
    job_enabled = bool(enabled_override) if enabled_override is not None else (
        bool(schedule.get("enabled", True)) if isinstance(schedule, dict) else True
    )
    if "retention_days" in payload:
        retention_days = job_records._validate_retention_days(payload["retention_days"])
    else:
        raw_retention_days = source_job.get("retention_days")
        retention_days = int(raw_retention_days) if raw_retention_days is not None else 14
    if payload.get("retention_min_fulls") is not None:
        retention_min_fulls = job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
    else:
        retention_min_fulls = job_records.stored_retention_min_fulls(source_job)
    description = str(payload.get("description") or source_job.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    common._ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    source_gfs = source_job.get("gfs") if isinstance(source_job.get("gfs"), dict) else {"weekly": 0, "monthly": 0, "yearly": 0, "enabled": True}
    source_task_parameters = source_job.get("task_parameters") if isinstance(source_job.get("task_parameters"), dict) else {}
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": source_job["job_type"],
        "inventory_id": source_job["inventory_id"],
        "inventory_name": source_job["inventory_name"],
        "vm_ids": list(source_job.get("vm_ids") or []),
        "vm_names": list(source_job.get("vm_names") or []),
        "source_job_id": source_job.get("source_job_id") or (source_job["id"] if source_job["job_type"] == "backup-copy" else ""),
        "source_job_name": source_job.get("source_job_name") or (source_job["name"] if source_job["job_type"] == "backup-copy" else ""),
        "repo_id": repository["id"] if repository is not None else source_job["repo_id"],
        "repo_name": repository["name"] if repository is not None else source_job["repo_name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": {
            "weekly": int(source_gfs.get("weekly") or 0),
            "monthly": int(source_gfs.get("monthly") or 0),
            "yearly": int(source_gfs.get("yearly") or 0),
            "enabled": job_records._coerce_gfs_enabled(source_gfs.get("enabled")),
        },
        "active_full_days": list(source_job.get("active_full_days") or []),
        "synthetic_full_days": list(source_job.get("synthetic_full_days") or []),
        "active_full_schedule": common._json_clone(source_job.get("active_full_schedule")),
        "synthetic_full_schedule": common._json_clone(source_job.get("synthetic_full_schedule")),
        "verify_schedule": common._json_clone(source_job.get("verify_schedule")),
        "verify_whole_chain_every": int(source_job.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY),
        **job_records.verify_settings_from_request(payload, source_job, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(source_task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    if not job["source_job_id"]:
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
    if source_job["job_type"] == "backup-copy":
        for key in (
            "copy_mode",
            "source_job_ids",
            "source_job_names",
            "source_repository_ids",
            "source_repository_names",
            "run_after_job_id",
            "run_after_job_name",
            "retry_count",
            "retry_interval_minutes",
        ):
            job[key] = common._json_clone(source_job.get(key))
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
        apply_copy_settings(job, {"repo_id": job["repo_id"]}, creating=False)
    return job_views.job_to_dto(job_records._persist_canonical_job(job))


def _ensure_job_transport(job: dict[str, Any]) -> None:
    override = disk_transport.job_transport(job)
    if override is None:
        return
    common._ensure(
        str(job.get("job_type") or "backup") == "backup",
        422,
        "invalid_job",
        f"transport applies to backup jobs; {job.get('name')} uses the transport of its target inventory",
    )
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    common._ensure(
        isinstance(inventory, dict) and inventory_type_from_record(inventory) == "vsphere",
        422,
        "invalid_job",
        f"transport applies to jobs of a vSphere inventory, and {job.get('inventory_name')} is not one",
    )
    access = disk_transport.resolve_access(inventory, job)
    library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
    problem = disk_transport.transport_problem(override, library=library)
    common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=override)


def _ensure_job_guest_consistency(job: dict[str, Any], requested: Any, stored: dict[str, Any] | None = None) -> None:
    asked = requested.get("hyperv_consistency") if isinstance(requested, dict) else None
    if asked is None or inventory_tree._inventory_is_hyperv(job.get("inventory_id")):
        return
    kept = (stored or {}).get("hyperv_consistency")
    if kept is not None and str(asked).strip().lower() == str(kept).strip().lower():
        return
    common._ensure(
        False,
        422,
        "invalid_job",
        f"guest consistency applies to jobs of a Hyper-V inventory, and {job.get('inventory_name') or job.get('name')} is not one",
    )
