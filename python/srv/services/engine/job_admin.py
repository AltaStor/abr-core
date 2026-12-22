# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from python.srv.core.mongo_db_wrapper import (
    CATALOG_LOCK,
    HYPERVISORS,
    JOBS,
    catalog_entries,
    catalog_records,
    delete_job,
    update_job,
)
from python.srv.core.utils import utc_now
from python.srv.services import backup_retries, catalog_events, config_backups
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.backup_copy import (
    apply_copy_settings,
    ensure_job_not_used_by_copies,
)
from python.srv.services.engine import (
    common,
    inventory_records,
    inventory_tree,
    job_create,
    job_records,
    job_start,
    job_views,
    replica_update,
    replication_settings,
    repository_records,
    schedules,
    server_time,
    session_records,
)
from python.srv.services.engine.constants import (
    BACKUP_KEEPING_JOB_TYPES,
    COPY_JOB_FIELDS,
    COPY_SHARED_KEYS,
)
from python.srv.services.engine.job_records import (
    EXECUTION_SCHEDULE_FIELDS,
    VERIFY_SETTING_KEYS,
)

# Blocks of settings that also hold what runs and other requests save, such as earlier encryption keys and last results.
SETTINGS_A_RUN_ADDS_TO = frozenset({"task_parameters", "config_backup", "inventory_backup"})


def _retune_weekly_schedule(schedule: Any, days: list[str]) -> dict[str, Any] | None:
    if not isinstance(schedule, dict) or str(schedule.get("kind") or "") != "weekly":
        return schedule
    if not days:
        return None
    return dict(schedule, weekdays=list(days))


def _touches_full_backup_policy(payload: dict[str, Any]) -> bool:
    if payload.get("retention_days") is not None:
        return True
    for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key in payload:
            return True
        if payload.get(days_key) is not None:
            return True
        if payload.get(job_records._execution_schedule_state_key(schedule_key)) is not None:
            return True
    return False


def _base_schedule_is_enabled(job: dict[str, Any]) -> bool:
    schedule = job.get("schedule")
    return isinstance(schedule, dict) and bool(schedule.get("enabled", True))


def edit_job_record(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    current = job_records.resolve_job(record_id=job_id)
    updated = common._json_clone(current)
    was_enabled = job_records._job_is_enabled(updated)
    changed = False
    if "enabled" in payload and payload["enabled"] is not None:
        runs = bool(payload["enabled"])
        updated["enabled"] = runs
        changed = True
        if payload.get("schedule") is None and job_records._schedule_runs(updated.get("schedule")) not in (None, runs):
            updated["schedule"] = dict(updated["schedule"], enabled=runs)
            updated["next_incremental_run_at"] = job_records._execution_schedule_next_run(updated["schedule"])
    if payload.get("name"):
        new_name = str(payload["name"])
        common._ensure(bool(new_name.strip()), 422, "invalid_job", "Job name must not be empty")
        common._ensure_ascii_name(new_name, field="Job name", code="invalid_job")
        for existing_id, existing in catalog_entries(JOBS):
            if existing_id == job_id:
                continue
            if str(existing.get("name") or "").lower() == new_name.lower():
                raise api_error(409, "job_name_exists", "Job name already exists", name=new_name)
        updated["name"] = new_name
        changed = True
    if "schedule" in payload and payload["schedule"] is None:
        updated["schedule"] = None
        updated["schedule_summary"] = None
        updated["next_incremental_run_at"] = None
        changed = True
    if "schedule" in payload and payload["schedule"] is not None:
        previously_ran = job_records._schedule_runs(updated.get("schedule"))
        updated["schedule"] = job_records._schedule_from_request(payload["schedule"])
        updated["next_incremental_run_at"] = schedules.schedule_next_run(updated["schedule"], after=server_time._now_utc()).isoformat() if bool(updated["schedule"].get("enabled", True)) else None
        if "enabled" not in payload and job_records._schedule_runs(updated["schedule"]) != previously_ran:
            updated["enabled"] = bool(updated["schedule"].get("enabled", True))
        changed = True
    if "retention_days" in payload and payload["retention_days"] is not None:
        updated["retention_days"] = job_records._validate_retention_days(payload["retention_days"])
        changed = True
    if payload.get("retention_min_fulls") is not None:
        updated["retention_min_fulls"] = job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        changed = True
    gfs_enabled_given = payload.get("gfs_enabled") is not None
    if gfs_enabled_given or any(key in payload for key in ("gfs_weekly", "gfs_monthly", "gfs_yearly")):
        current_gfs = updated.get("gfs") if isinstance(updated.get("gfs"), dict) else {}
        new_gfs = job_records._validate_gfs_counts(
            {
                "weekly": payload.get("gfs_weekly", current_gfs.get("weekly", 0)),
                "monthly": payload.get("gfs_monthly", current_gfs.get("monthly", 0)),
                "yearly": payload.get("gfs_yearly", current_gfs.get("yearly", 0)),
            }
        )
        # `gfs_enabled` toggles protection on/off independently of the counts
        # above — omit it to leave the job's current enabled state untouched.
        new_gfs["enabled"] = bool(payload["gfs_enabled"]) if gfs_enabled_given else job_records._coerce_gfs_enabled(current_gfs.get("enabled"))
        updated["gfs"] = new_gfs
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key not in payload:
            continue
        schedule_value = job_records._daily_schedule_from_request(payload[schedule_key], schedule_key)
        updated[schedule_key] = schedule_value
        updated[next_run_key] = job_records._execution_schedule_next_run(schedule_value)
        updated[days_key] = job_records._schedule_weekdays(schedule_value)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if days_key not in payload or payload[days_key] is None:
            continue
        days = schedules._normalize_day_list(payload[days_key])
        updated[days_key] = days
        retuned = _retune_weekly_schedule(updated.get(schedule_key), days)
        if retuned != updated.get(schedule_key):
            updated[schedule_key] = retuned
            updated[next_run_key] = job_records._execution_schedule_next_run(retuned)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        state = job_records._requested_execution_schedule_state(payload, schedule_key)
        if state is None:
            continue
        schedule_value = job_records._execution_schedule_with_state(
            schedule_key,
            updated.get(schedule_key),
            state,
            updated.get(days_key),
            updated.get("schedule"),
            updated.get("created_at"),
        )
        changed = True
        if schedule_value == updated.get(schedule_key):
            continue
        updated[schedule_key] = schedule_value
        updated[next_run_key] = job_records._execution_schedule_next_run(schedule_value)
    if "description" in payload:
        description = str(payload.get("description") or "").strip()
        common._ensure_description_text(description, field="Job description", code="invalid_job")
        updated["description"] = description
        changed = True
    if updated["job_type"] == config_backups.JOB_TYPE:
        foreign = sorted(
            key
            for key, value in payload.items()
            if value is not None and key not in config_backups.EDITABLE_FIELDS
        )
        common._ensure(
            not foreign,
            422,
            "invalid_job",
            f"{', '.join(foreign)} do not apply to config-backup job {updated.get('name')}: it takes a schedule, "
            "its repositories, its password and the number of backups to keep",
        )
        changed = config_backups.apply_config_backup_settings(updated, payload, creating=False) or changed
        return _finish_job_edit(current, updated, payload, changed, was_enabled)
    if updated["job_type"] == inventory_backup_settings.JOB_TYPE:
        from python.srv.services.inventory_backup import job as inventory_backup_job

        foreign = sorted(
            key
            for key, value in payload.items()
            if value is not None and key not in inventory_backup_settings.EDITABLE_FIELDS
        )
        common._ensure(
            not foreign,
            422,
            "invalid_job",
            f"{', '.join(foreign)} do not apply to inventory-backup job {updated.get('name')}: it takes a schedule, "
            "its repositories, its password, the number of backups to keep and the recovery key option",
        )
        settings_changed, new_recovery_key = inventory_backup_job.apply_inventory_backup_settings(
            updated, payload, creating=False
        )
        answer = _finish_job_edit(current, updated, payload, settings_changed or changed, was_enabled)
        if new_recovery_key:
            # Shown once: nothing keeps it but the administrator
            answer["new_recovery_key"] = new_recovery_key
        return answer
    if any(key in payload and (key == "verify_schedule" or payload[key] is not None) for key in VERIFY_SETTING_KEYS):
        common._ensure(
            updated["job_type"] in BACKUP_KEEPING_JOB_TYPES,
            422,
            "invalid_job",
            f"A verify schedule applies to backup and backup copy jobs, and {updated.get('name')} is a replication job",
        )
        updated.update(job_records.verify_settings_from_request(payload, updated, job_enabled=job_records._job_is_enabled(updated)))
        changed = True
    if "task_parameters" in payload and payload["task_parameters"] is not None:
        common._ensure(isinstance(payload["task_parameters"], dict), 422, "invalid_job", "task_parameters must be an object")
        stored_parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
        job_records._ensure_encryption_key_strength(payload["task_parameters"], job_records._known_encryption_keys(stored_parameters))
        merged = job_records._merge_task_parameters(stored_parameters, payload["task_parameters"])
        updated["task_parameters"] = job_records._validate_task_parameters(merged, previous=stored_parameters)
        changed = True
    retries = ("retry_count", "retry_interval_minutes")
    if updated["job_type"] == "backup" and any(payload.get(key) is not None for key in retries):
        updated["retry_count"], updated["retry_interval_minutes"] = backup_retries.settings_from_request(payload, current, creating=False)
        changed = True
    copy_only = [
        key for key in COPY_JOB_FIELDS if payload.get(key) is not None and not (updated["job_type"] == "backup" and key in retries)
    ]
    common._ensure(
        updated["job_type"] == "backup-copy" or not copy_only,
        422,
        "invalid_job",
        f"{', '.join(copy_only)} apply to backup copy jobs only, and {updated.get('name')} is a "
        f"{'replication' if updated['job_type'] == replication_settings.REPLICATION_JOB_TYPE else 'backup'} job",
    )
    replication_only = [
        key for key in replication_settings.SETTING_KEYS if key not in COPY_SHARED_KEYS and payload.get(key) is not None
    ]
    common._ensure(
        updated["job_type"] == replication_settings.REPLICATION_JOB_TYPE or not replication_only,
        422,
        "invalid_job",
        f"{', '.join(replication_only)} apply to replication jobs only, and {updated.get('name')} is a "
        f"{'backup copy' if updated['job_type'] == 'backup-copy' else 'backup'} job",
    )
    if updated["job_type"] == replication_settings.REPLICATION_JOB_TYPE:
        changed = replication_settings.apply_replication_settings(updated, payload, creating=False) or changed
        with CATALOG_LOCK:
            replication_settings.keep_run_state(updated)
            return _finish_job_edit(current, updated, payload, changed, was_enabled)
    backup_only = [key for key in ("inventory", "inventory_id") if payload.get(key) is not None]
    common._ensure(
        updated["job_type"] == "backup" or not backup_only,
        422,
        "invalid_job",
        f"{', '.join(backup_only)} apply to backup jobs only: backup copy job {updated.get('name')} reads the VMs of its sources",
    )
    vm_warnings: list[str] = []
    if updated["job_type"] == "backup":
        if "repo" in payload or "repo_id" in payload:
            repository = repository_records.resolve_repository(name=payload.get("repo"), record_id=payload.get("repo_id"))
            updated["repo_id"] = repository["id"]
            updated["repo_name"] = repository["name"]
            changed = True
        moved = False
        if "inventory" in payload or "inventory_id" in payload:
            inventory = inventory_records.resolve_inventory(name=payload.get("inventory"), record_id=payload.get("inventory_id"))
            moved = str(inventory["id"]) != str(current.get("inventory_id") or "")
            updated["inventory_id"] = inventory["id"]
            updated["inventory_name"] = inventory["name"]
            changed = True
        vms_given = "vms" in payload and payload["vms"] is not None
        if vms_given or moved:
            if vms_given:
                tokens = payload["vms"] if isinstance(payload["vms"], list) else common._split_csv(str(payload["vms"]))
                vm_ids, vm_names = job_create._resolve_vm_selection(str(updated["inventory_id"]), tokens, auto_discover=True)
            else:
                vm_ids, vm_names = _job_vms_in_inventory(updated, current)
            job_records._ensure_unique_vms(vm_ids, vm_names)
            replication_settings.ensure_source_job_free(
                current,
                removed_vm_ids=[str(vm_id) for vm_id in current.get("vm_ids") or [] if str(vm_id) not in vm_ids],
            )
            updated["vm_ids"] = vm_ids
            updated["vm_names"] = vm_names
            updated["vm_reassignments"] = []
            vm_warnings = job_create._vm_state_warnings(str(updated["inventory_id"]), vm_ids)
            changed = True
        if any(key in payload for key in ("repo", "repo_id", "inventory", "inventory_id")):
            inventory_tree._ensure_hosts_reach_repository(updated["inventory_id"], repository_records.resolve_repository(record_id=updated["repo_id"]))
    else:
        changed = apply_copy_settings(updated, payload, creating=False) or changed
    if _touches_full_backup_policy(payload):
        job_records._ensure_full_backup_schedule(updated)
    job_create._ensure_job_guest_consistency(updated, payload.get("task_parameters"), current.get("task_parameters"))
    edited = _finish_job_edit(current, updated, payload, changed, was_enabled)
    return {**edited, "warnings": vm_warnings} if vm_warnings else edited


def _job_vms_in_inventory(job: dict[str, Any], previous: dict[str, Any]) -> tuple[list[str], list[str]]:
    inventory_id = str(job["inventory_id"])
    ids = [str(vm_id) for vm_id in previous.get("vm_ids") or []]
    names = job_start._job_vm_current_names(previous)
    vm_ids: list[str] = []
    vm_names: list[str] = []
    missing: list[str] = []
    for index, vm_id in enumerate(ids):
        name = names[index] if index < len(names) else ""
        found = _same_vm(inventory_id, vm_id, name) if name else None
        if found is None:
            missing.append(name or vm_id)
            continue
        vm_ids.extend(found[0])
        vm_names.extend(found[1])
    common._ensure(
        not missing,
        422,
        "vm_not_in_inventory",
        f"Inventory {job.get('inventory_name')} has no single VM named {', '.join(missing)}, which job {job.get('name')} "
        "backs up: give the job's VMs in that inventory with --vm",
        inventory_id=inventory_id,
        vms=missing,
    )
    return vm_ids, vm_names


def _same_vm(inventory_id: str, vm_id: str, name: str) -> tuple[list[str], list[str]] | None:
    try:
        return job_create._resolve_vm_selection(inventory_id, [name], auto_discover=True)
    except ApiError as exc:
        if exc.code == "vm_not_found":
            return None
        if exc.code != "ambiguous_vm":
            raise
    try:
        found = job_create._resolve_vm_selection(inventory_id, [vm_id], auto_discover=True)
    except ApiError as exc:
        if exc.code in ("vm_not_found", "ambiguous_vm"):
            return None
        raise
    return found if found[1][0].lower() == name.lower() else None


def _confirm_recovered_job(updated: dict[str, Any], payload: dict[str, Any], was_enabled: bool) -> None:
    """Enabling a job recreated from the manifests confirms its settings, once it has what a run needs."""
    if not job_records.recovered_job_unconfirmed(updated):
        return
    recovered = dict(updated["recovered"])
    if payload.get("retention_days") is not None:
        recovered["retention_set"] = True
    updated["recovered"] = recovered
    if was_enabled or not job_records._job_is_enabled(updated):
        return
    name = updated.get("name")
    inventory = HYPERVISORS.get(str(updated.get("inventory_id") or ""))
    common._ensure(
        isinstance(inventory, dict) and str(inventory.get("status") or "") != "placeholder",
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {job_records._recovered_from(updated)}, and its inventory is not complete: give the "
        "inventory its address and credentials with abr inventory edit first",
        inventory_id=updated.get("inventory_id"),
    )
    common._ensure(
        bool(recovered.get("retention_set")),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated from the manifests of its sessions, so its retention is a default: give it with "
        "--retention-days when enabling it, so that retention keeps what it should",
    )
    parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
    common._ensure(
        not parameters.get("encryption_enabled") or bool(str(parameters.get("encryption_key") or "").strip()),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {job_records._recovered_from(updated)} and encrypts its backups: give it its current "
        "encryption key first",
    )
    recovered["confirmed"] = True
    recovered["confirmed_at"] = utc_now()
    updated["recovered"] = recovered


def _with_edit(stored: dict[str, Any], before: dict[str, Any], edited: dict[str, Any]) -> dict[str, Any]:
    """The stored record with what turned before into edited, and with everything else as it is stored now."""
    result = dict(stored)
    for key in before.keys() | edited.keys():
        if key not in edited:
            result.pop(key, None)
        elif key not in before or edited[key] != before[key]:
            nested = key in SETTINGS_A_RUN_ADDS_TO and all(isinstance(record.get(key), dict) for record in (stored, before, edited))
            result[key] = _with_edit(stored[key], before[key], edited[key]) if nested else edited[key]
    return result


def _finish_job_edit(
    current: dict[str, Any], updated: dict[str, Any], payload: dict[str, Any], changed: bool, was_enabled: bool
) -> dict[str, Any]:
    common._ensure(changed, 422, "invalid_job", "job edit requires at least one editable option")
    _confirm_recovered_job(updated, payload, was_enabled)
    job_records.without_replaced_schedules(updated, payload)
    if "vsphere_transport" in (payload.get("task_parameters") or {}) or payload.get("inventory") or payload.get("inventory_id"):
        job_create._ensure_job_transport(updated)
    updated["updated_at"] = utc_now()
    if updated.get("schedule"):
        updated["schedule_summary"] = schedules._render_schedule_summary(updated["schedule"])
        if not bool(updated["schedule"].get("enabled", True)):
            updated["next_incremental_run_at"] = None
    else:
        updated["next_incremental_run_at"] = None
    is_enabled = job_records._job_is_enabled(updated)
    if not is_enabled:
        updated["next_incremental_run_at"] = None
    if not is_enabled:
        updated["status"] = "disabled"
    elif job_records._job_has_a_schedule(updated):
        updated["status"] = "active"
    else:
        updated["status"] = "planned"
    if was_enabled and not is_enabled:
        for _schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = None
        updated["verify_next_run_at"] = None
    elif is_enabled and not was_enabled:
        for schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = job_records._execution_schedule_next_run(updated.get(schedule_key))
        updated["next_incremental_run_at"] = job_records._execution_schedule_next_run(updated.get("schedule"))
        updated["verify_next_run_at"] = job_records._execution_schedule_next_run(updated.get("verify_schedule"))
    before = common._json_clone(current)
    saved = update_job(
        str(updated["id"]),
        lambda stored: job_records.normalize_job_record(_with_edit(job_records.normalize_job_record(stored), before, updated)),
    )
    if saved is None:
        raise api_error(404, "job_not_found", f"Job {updated.get('name')} was removed while it was being edited", record_id=updated["id"])
    if payload.get("vms") is not None:
        # A VM taken out of a Hyper-V job keeps the reference point of its last backup, which no job needs now.
        catalog_events.protection_changed(str(saved.get("inventory_id") or ""))
    return job_views.job_to_dto(saved)


def delete_job_record(job_id: str, *, delete_replica: bool = False) -> dict[str, Any]:
    job = common._find_by_id(catalog_records(JOBS), job_id, label="Job")
    is_replication = str(job.get("job_type") or "") == replication_settings.REPLICATION_JOB_TYPE
    common._ensure(
        is_replication or not delete_replica,
        422,
        "invalid_job",
        f"--delete-replica applies to replication jobs only, and {job.get('name')} is not one",
    )
    # The same sessions the job's active_session_count counts, so the console's
    # disabled Delete and this refusal agree (a "pending" task is queued too).
    active = session_records._active_sessions_for_job(str(job.get("id") or job_id))
    if active:
        raise api_error(
            409,
            "job_has_active_sessions",
            "Job cannot be deleted while sessions are queued or running",
            session_id=active[0]["id"],
        )
    if str(job.get("job_type") or "backup") == "backup":
        replication_settings.ensure_source_job_free(job)
    ensure_job_not_used_by_copies(job)
    removed = replica_update.delete_replica(job_records.normalize_job_record(job)) if delete_replica else None
    session_records._keep_job_name_on_sessions(job)
    delete_job(job_id)
    # The VMs of a Hyper-V job keep the reference point of its last backup, which no job needs now.
    catalog_events.protection_changed(str(job.get("inventory_id") or job.get("hypervisor_id") or ""))
    result: dict[str, Any] = {"id": str(job.get("id") or job_id), "deleted": True}
    if removed is not None:
        result.update(removed)
        name = removed["replica_vm_name"]
        if removed["replica_deleted"]:
            result["message"] = f"Deleted the job and its replica {name}"
        elif name:
            result["message"] = f"Deleted the job; its replica {name} was not on the target any more"
        else:
            result["message"] = "Deleted the job; it had not created a replica yet"
        if removed.get("kept_vms"):
            result["message"] += (
                f". Kept {', '.join(removed['kept_vms'])}: it carries this job's mark but is a copy of the finished "
                "replica or is powered on, so it is not removed"
            )
        if removed["files_left"]:
            result["message"] += f". Could not delete {', '.join(removed['files_left'])}; remove them by hand"
    return result
