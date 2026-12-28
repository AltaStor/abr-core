# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import HYPERVISORS
from python.srv.core.storage_tool import (
    SECRET_MASK,
    STORAGE_LAYOUT_BY_NAME,
    mask_credential_fields,
)
from python.srv.plugins.vcenter import disk_transport
from python.srv.plugins.vcenter.vcenter_backup import DEFAULT_COMPRESSION_LEVEL
from python.srv.services import backup_retries, config_backups
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.backup_copy import copy_job_view
from python.srv.services.engine import (
    common,
    inventory_admin,
    inventory_tree,
    job_records,
    job_start,
    replication_settings,
    schedules,
    server_time,
    session_records,
)
from python.srv.services.engine.point_records import CLOCK_SKEW_TOLERANCE
from python.srv.services.inventory_management import inventory_type_from_record

RUN_RESULTS_WORST_FIRST = ("running", "failed", "stopped", "warning", "success")


def _job_transport_view(job: dict[str, Any]) -> dict[str, Any]:
    if str(job.get("job_type") or "backup") == replication_settings.REPLICATION_JOB_TYPE:
        settings = job.get("replication") if isinstance(job.get("replication"), dict) else {}
        target = HYPERVISORS.get(str(settings.get("target_inventory_id") or ""))
        if isinstance(target, dict) and inventory_type_from_record(target) == "vsphere":
            access = disk_transport.resolve_access(target)
            return {
                "transport": disk_transport.FROM_INVENTORY,
                "effective_transport": access["api"],
                "api_source": access["api_source"],
            }
        return {}
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    if not isinstance(inventory, dict) or inventory_type_from_record(inventory) != "vsphere":
        return {}
    access = disk_transport.resolve_access(inventory, job)
    return {
        "transport": disk_transport.job_transport(job) or disk_transport.FROM_INVENTORY,
        "effective_transport": access["api"],
        "api_source": access["api_source"],
    }


def job_to_dto(job: dict[str, Any], *, open_sessions: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """The job as the API shows it. A list of jobs gives the open sessions of all jobs, to look for them only once."""
    normalized = job_records.normalize_job_record(job)
    if open_sessions is None:
        open_sessions = session_records.open_sessions_by_job()
    active_sessions = session_records.active_sessions_view(open_sessions.get(str(normalized["id"]), []))
    task_parameters = normalized.get("task_parameters") if isinstance(normalized.get("task_parameters"), dict) else {}
    compression_level = task_parameters.get("compression_level")
    if compression_level is None:
        compression_level = DEFAULT_COMPRESSION_LEVEL
    encryption_enabled = bool(task_parameters.get("encryption_enabled"))
    has_encryption_key = bool(str(task_parameters.get("encryption_key") or "").strip())
    encryption_keys = job_records._normalized_encryption_keys(task_parameters.get("encryption_keys"))
    current_key_id = task_parameters.get("encryption_key_id")
    task_parameters_view = mask_credential_fields(dict(task_parameters))
    if "encryption_keys" in task_parameters_view:
        task_parameters_view["encryption_keys"] = [
            {"key_id": entry["key_id"], "key": SECRET_MASK} for entry in encryption_keys
        ]
    return {
        "id": normalized["id"],
        "name": normalized["name"],
        "job_type": normalized["job_type"],
        "description": normalized.get("description") or None,
        "inventory": {
            "id": normalized.get("inventory_id") or None,
            "name": normalized.get("inventory_name") or None,
        },
        "storage_layout": str(normalized.get("storage_layout") or STORAGE_LAYOUT_BY_NAME),
        "vm_ids": list(normalized.get("vm_ids") or []),
        "vm_names": job_start._job_vm_current_names(normalized) if len(normalized.get("vm_ids") or []) == len(normalized.get("vm_names") or []) else list(normalized.get("vm_names") or []),
        "vm_count": int(normalized.get("vm_count") or 0),
        "vms": [
            {"id": vm_id or None, "name": vm_name or None}
            for vm_id, vm_name in zip(normalized.get("vm_ids") or [], job_start._job_vm_current_names(normalized))
        ],
        "repository": {
            "id": normalized.get("repo_id") or None,
            "name": normalized.get("repo_name") or None,
        },
        "source_job": (copy_job_view(normalized)["source_jobs"] or [None])[0] if normalized["job_type"] == "backup-copy" else None,
        "backup_copy": copy_job_view(normalized) if normalized["job_type"] == "backup-copy" else None,
        "retry": backup_retries.retry_view(normalized) if normalized["job_type"] == "backup" else None,
        "replication": replication_settings.replication_view(normalized) if normalized["job_type"] == replication_settings.REPLICATION_JOB_TYPE else None,
        "config_backup": config_backups.config_backup_view(normalized) if normalized["job_type"] == config_backups.JOB_TYPE else None,
        "inventory_backup": inventory_backup_settings.inventory_backup_view(normalized) if normalized["job_type"] == inventory_backup_settings.JOB_TYPE else None,
        "schedule": schedules._schedule_dto(normalized.get("schedule")),
        "schedule_summary": normalized.get("schedule_summary"),
        "enabled": bool(normalized.get("enabled")),
        "schedule_state": normalized.get("schedule_state"),
        "invalid_schedules": job_records.invalid_schedules_view(normalized),
        "last_scheduler_error": normalized.get("last_scheduler_error"),
        "retention_days": normalized.get("retention_days"),
        "retention_min_fulls": normalized.get("retention_min_fulls"),
        "gfs": normalized.get("gfs"),
        "active_full_days": normalized.get("active_full_days"),
        "synthetic_full_days": normalized.get("synthetic_full_days"),
        "active_full_schedule": schedules._schedule_dto(normalized.get("active_full_schedule")),
        "synthetic_full_schedule": schedules._schedule_dto(normalized.get("synthetic_full_schedule")),
        "active_full_next_run_at": normalized.get("active_full_next_run_at"),
        "synthetic_full_next_run_at": normalized.get("synthetic_full_next_run_at"),
        **job_records.verify_schedule_view(normalized),
        "compression_level": compression_level,
        "on_quiesce_failure": str(task_parameters.get("on_quiesce_failure") or inventory_tree.default_quiesce_failure(normalized)),
        **_job_transport_view(normalized),
        "encryption": {
            "enabled": encryption_enabled,
            "key_set": has_encryption_key,
            "key_id": current_key_id,
            "key_ids": [entry["key_id"] for entry in encryption_keys],
            "key_count": len(encryption_keys),
        },
        "task_parameters": task_parameters_view,
        "backup_options": task_parameters_view,
        "effective_execution_policy": job_records.job_effective_policy(normalized),
        "status": normalized.get("status"),
        "created_at": normalized.get("created_at"),
        "updated_at": normalized.get("updated_at"),
        "next_run_at": job_records._earliest_next_run(normalized),
        "next_incremental_run_at": normalized.get("next_incremental_run_at"),
        "last_run_at": normalized.get("last_run_at"),
        "clock_anomalies": job_clock_anomalies(normalized),
        "vm_reassignments": inventory_admin._job_vm_reassignments(normalized),
        "last_session_id": normalized.get("last_session_id"),
        "last_run": job_run_summary(normalized),
        "active_sessions": active_sessions,
        "active_session_count": len(active_sessions),
        "can_delete": not active_sessions,
        "delete_disabled_reason": "Job has queued or running sessions" if active_sessions else None,
    }


def _session_run_result(task: dict[str, Any]) -> str:
    state = common._session_state(task)
    if state == "failed":
        return "failed"
    if state in {"stopped", "canceled"}:
        return "stopped"
    if state == "completed":
        return "warning" if task.get("warnings") else "success"
    return "running"


def _worse(first: str, second: str) -> str:
    return min(first, second, key=RUN_RESULTS_WORST_FIRST.index)


def _run_sessions(run: dict[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    """The ID, the stored record and the result of each session of a run. A retried session counts with its retry."""
    session_ids = [str(session_id) for session_id in run.get("session_ids") or []]
    known = task_history.by_id(session_ids)
    sessions = [(session_id, known.get(session_id)) for session_id in session_ids]
    return [
        (session_id, task, "running" if backup_retries.retry_pending(task) else _session_run_result(task))
        for session_id, task in sessions
        if isinstance(task, dict) and not task.get("retried_by")
    ]


def job_last_result(job: dict[str, Any]) -> str | None:
    """The result job_run_summary gives for the last run, without building its sessions."""
    run = job.get("last_run")
    if not isinstance(run, dict) or not run.get("id"):
        return None
    results = [result for _session_id, _task, result in _run_sessions(run)]
    return min(results, key=RUN_RESULTS_WORST_FIRST.index) if results else "failed" if run.get("error") else None


def job_run_summary(job: dict[str, Any]) -> dict[str, Any] | None:
    run = job.get("last_run")
    if not isinstance(run, dict) or not run.get("id"):
        return None
    vms: dict[str, dict[str, Any]] = {}
    finished: list[str] = []
    for session_id, task, result in _run_sessions(run):
        session = session_records.session_to_dto(task, include_logs=False)
        vm_key = str(task.get("resource_external_id") or session_id)
        entry = vms.setdefault(
            vm_key,
            {"vm_id": session.get("vm_id"), "vm_name": session.get("vm_name"), "result": result, "session_ids": [], "message": None},
        )
        entry["session_ids"].append(session_id)
        entry["result"] = _worse(entry["result"], result)
        if result in {"failed", "stopped"} and not entry["message"]:
            errors = session.get("errors") or []
            entry["message"] = session.get("message") or (errors[0].get("message") if errors and isinstance(errors[0], dict) else None)
        if session.get("finished_at"):
            finished.append(str(session["finished_at"]))
    if not vms and run.get("error"):
        return {
            "id": run["id"],
            "trigger": run.get("trigger"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("started_at"),
            "result": "failed",
            "message": run["error"],
            "vm_count": 0,
            "succeeded": 0,
            **{name: 0 for name in ("warning", "failed", "stopped", "running")},
            "vms": [],
        }
    if not vms:
        return None
    counts = {name: sum(1 for vm in vms.values() if vm["result"] == name) for name in RUN_RESULTS_WORST_FIRST}
    result = "success"
    for vm in vms.values():
        result = _worse(result, vm["result"])
    return {
        "id": run["id"],
        "trigger": run.get("trigger"),
        "started_at": run.get("started_at"),
        "finished_at": max(finished) if result != "running" and finished else None,
        "result": result,
        "vm_count": len(vms),
        "succeeded": counts["success"] + counts["warning"],
        **{name: counts[name] for name in ("warning", "failed", "stopped", "running")},
        "vms": list(vms.values()),
    }


def job_clock_anomalies(job: dict[str, Any]) -> list[dict[str, Any]]:
    now = server_time._now_utc()
    anomalies: list[dict[str, Any]] = []
    raw_last_run = str(job.get("last_run_at") or "")
    try:
        last_run = server_time._parse_dt(raw_last_run) if raw_last_run else None
    except ValueError:
        last_run = None
    if last_run is not None and last_run - now > CLOCK_SKEW_TOLERANCE:
        anomalies.append(
            {
                "kind": "last_run_ahead_of_server_clock",
                "last_run_at": raw_last_run,
                "server_time": now.isoformat(),
                "message": (
                    f"The last run is dated {raw_last_run}, ahead of this server's time ({now.isoformat()}). "
                    "It was recorded while this server's clock was ahead, so the job shows a last run later "
                    "than its next run until the clock reaches that date. Check the clock on this server."
                ),
            }
        )
    return anomalies


def list_jobs() -> list[dict[str, Any]]:
    open_sessions = session_records.open_sessions_by_job()
    return [job_to_dto(job, open_sessions=open_sessions) for job in job_records.normalized_job_records()]
