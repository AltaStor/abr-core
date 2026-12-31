# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    persist_task,
    update_job,
)
from python.srv.core.utils import utc_now
from python.srv.plugins.vcenter import disk_transport
from python.srv.services import config_backups
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.api_errors import api_error
from python.srv.services.backup_copy import (
    create_copy_sessions,
    has_no_source_left,
    missing_copy_sources,
    no_source_left_message,
)
from python.srv.services.backup_mode import continues_chain_message, describe_backup_kind
from python.srv.services.engine import (
    chain_retention,
    common,
    inventory_tree,
    job_records,
    point_records,
    replication_session,
    replication_settings,
    repository_records,
    schedules,
    server_time,
    session_records,
)
from python.srv.services.inventory_management import inventory_type_from_record

LOGGER = logging.getLogger(__name__)

_START_LOCKS_GUARD = threading.Lock()
_START_LOCKS: dict[str, threading.Lock] = {}


def resolve_job_execution(
    job: dict[str, Any],
    *,
    vm_id: str,
    force_full: bool,
    force_synthetic: bool = False,
    now: datetime | None = None,
    scheduled_type: str | None = None,
) -> tuple[str, str]:
    current = now or server_time._now_utc()
    repository = repository_records.resolve_repository(record_id=str(job.get("repo_id") or "")) if job.get("repo_id") else {}
    if force_synthetic:
        common._ensure(
            repository_records.repository_supports_synthetic(repository),
            422,
            "invalid_job",
            f"Repository '{repository.get('name') or job.get('repo_name')}' cannot merge a backup chain, "
            "so a synthetic full cannot be run against it",
            repository_id=job.get("repo_id"),
        )
        damaged = point_records.damaged_chain_points(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
        common._ensure(
            not damaged,
            422,
            "chain_cannot_be_merged",
            f"Verification found damaged data in the chain of job {job.get('name')} for this VM (restore point "
            f"{', '.join(damaged)}), so a synthetic full cannot merge it. Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=vm_id,
        )
        previous = point_records._latest_successful_point(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
        common._ensure(
            previous is None or not point_records._encryption_differs_from_point(job, previous),
            422,
            "chain_cannot_be_merged",
            f"The encryption of job {job.get('name')} changed since its last backup of this VM (restore point "
            f"{(previous or {}).get('id')}), so a synthetic full cannot merge that chain: it was written with the "
            "earlier encryption setting. Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=vm_id,
        )
        return "SyntheticFull", "ForceSynthetic"
    if force_full:
        return "ActiveFull", "ForceFull"
    if point_records.damaged_chain_points(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None):
        return "ActiveFull", "DamagedChain"
    previous = point_records._latest_successful_point(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
    if previous is None:
        return "ActiveFull", "FirstRun"
    if point_records._encryption_differs_from_point(job, previous):
        return "ActiveFull", "EncryptionKeyChanged"
    if point_records._chain_base_mismatches(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None):
        return "ActiveFull", "ChainBaseMismatch"
    if scheduled_type == "ActiveFull":
        return "ActiveFull", "ActiveFullSchedule"
    if scheduled_type == "SyntheticFull":
        if repository and not repository_records.repository_supports_synthetic(repository):
            return "ActiveFull", "RepositorySyntheticUnsupportedEscalatedToActive"
        return "SyntheticFull", "SyntheticFullSchedule"
    if scheduled_type == "Incremental":
        return "Incremental", "StandardIncremental"
    active_match = schedules.schedule_today_matches_days(job, list(job.get("active_full_days") or []), now=current)
    synthetic_match = schedules.schedule_today_matches_days(job, list(job.get("synthetic_full_days") or []), now=current)
    if active_match and synthetic_match:
        return "ActiveFull", "ActiveOverridesSynthetic"
    if active_match:
        return "ActiveFull", "ActiveFullWindow"
    if synthetic_match:
        if repository and not repository_records.repository_supports_synthetic(repository):
            return "ActiveFull", "RepositorySyntheticUnsupportedEscalatedToActive"
        return "SyntheticFull", "SyntheticFullWindow"
    return "Incremental", "StandardIncremental"


def execution_phases(execution_type: str, execution_reason: str) -> list[tuple[str, str]]:
    if execution_type != "SyntheticFull" or execution_reason == "ForceSynthetic":
        return [(execution_type, execution_reason)]
    return [
        ("Incremental", "SyntheticFullSourceIncrement"),
        (execution_type, execution_reason),
    ]


def _note_lost_backups(task: dict[str, Any], job: dict[str, Any], vm_id: str) -> list[str]:
    """Mark restore points whose files are gone before this run builds on one of them, and say so in its session."""
    lost = chain_retention.mark_lost_backups(job, vm_id)
    if not lost:
        return lost
    message = (
        f"The files of restore point {', '.join(lost)} of this VM are not in repository {job.get('repo_name')} any more, "
        "so this run does not build on them. They are marked missing"
    )
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    task["warnings"] = [*warnings, {"code": "missing_backups", "message": message, "restore_point_ids": lost}]
    session_records._append_task_log(task, level="warn", message=message, component="session")
    LOGGER.warning("Backup session %s of job '%s', VM %s: %s", task.get("id"), job.get("name"), vm_id, message)
    session_records.save_claimed_task(task)
    return lost


def refresh_queued_backup_decision(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS or parameters.get("requires_task_id"):
        return task
    queued_type = str(parameters.get("resolved_backup_type") or "")
    queued_reason = str(parameters.get("resolved_backup_reason") or "")
    if queued_reason in {"ForceFull", "ForceSynthetic"}:
        return task
    job = job_records.as_queued(job_records.resolve_job(record_id=job_id), parameters)
    vm_id = str(task.get("resource_external_id") or "")
    damaged = point_records.damaged_chain_points(job_id, vm_id, str(job.get("repo_id") or "") or None)
    # A damaged chain is followed by a full backup, whatever is left of the older ones
    lost = [] if damaged else _note_lost_backups(task, job, vm_id)
    previous = point_records._latest_successful_point(job_id, vm_id, str(job.get("repo_id") or "") or None)
    has_point = previous is not None
    if parameters.get("copy_job"):
        if queued_reason != "FirstRun" or not has_point:
            return task
        execution_type, execution_reason = resolve_job_execution(job, vm_id=vm_id, force_full=False)
        if execution_type == "SyntheticFull":
            execution_type, execution_reason = "Incremental", "StandardIncremental"
        return _record_refreshed_decision(task, parameters, (queued_type, queued_reason), (execution_type, execution_reason))
    if queued_reason == "FirstRun" and has_point:
        execution_type, execution_reason = resolve_job_execution(job, vm_id=vm_id, force_full=False)
        if execution_type == "SyntheticFull":
            execution_type, execution_reason = "Incremental", "StandardIncremental"
    elif queued_type in {"Incremental", "SyntheticFull"} and not has_point:
        execution_type, execution_reason = "ActiveFull", "MissingBackups" if lost else "FirstRun"
    elif lost and queued_type == "Incremental" and previous and point_records._encryption_differs_from_point(job, previous):
        # An older backup is the base now, which may be from before a change of the key
        execution_type, execution_reason = "ActiveFull", "EncryptionKeyChanged"
    else:
        execution_type, execution_reason = queued_type, queued_reason
    if damaged and (execution_type != "ActiveFull" or execution_reason == "FirstRun"):
        execution_type, execution_reason = "ActiveFull", "DamagedChain"
    if damaged and execution_reason == "DamagedChain":
        warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
        if not any(isinstance(item, dict) and item.get("code") == "damaged_chain" for item in warnings):
            message = (
                f"Verification found damaged data in restore point {', '.join(damaged)} of this VM's chain, so this run "
                "takes an active full instead of building on it"
            )
            task["warnings"] = [*warnings, {"code": "damaged_chain", "message": message, "restore_point_ids": damaged}]
            session_records._append_task_log(task, level="warn", message=message, component="session")
            LOGGER.warning("Backup session %s of job '%s', VM %s: %s", task.get("id"), job.get("name"), vm_id, message)
            if (execution_type, execution_reason) == (queued_type, queued_reason):
                session_records.save_claimed_task(task)
    mismatched: list[str] = []
    if execution_type in {"Incremental", "SyntheticFull"} or execution_reason == "ChainBaseMismatch":
        mismatched = point_records._chain_base_mismatches(job_id, vm_id, str(job.get("repo_id") or "") or None)
        if mismatched:
            execution_type, execution_reason = "ActiveFull", "ChainBaseMismatch"
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    if mismatched and not any(isinstance(item, dict) and item.get("code") == "chain_base_mismatch" for item in warnings):
        message = point_records._chain_base_mismatch_message(mismatched)
        task["warnings"] = [*warnings, {"code": "chain_base_mismatch", "message": message, "restore_point_ids": mismatched}]
        session_records._append_task_log(task, level="warn", message=message, component="session")
        LOGGER.warning("Backup session %s of job '%s', VM %s: %s", task.get("id"), job.get("name"), vm_id, message)
        if (execution_type, execution_reason) == (queued_type, queued_reason):
            session_records.save_claimed_task(task)
    return _record_refreshed_decision(task, parameters, (queued_type, queued_reason), (execution_type, execution_reason))


def _record_refreshed_decision(
    task: dict[str, Any], parameters: dict[str, Any], queued: tuple[str, str], decided: tuple[str, str]
) -> dict[str, Any]:
    queued_type, queued_reason = queued
    execution_type, execution_reason = decided
    if decided == queued:
        return task
    parameters.update(
        {
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
            "backup_mode_request": "full" if execution_type in {"ActiveFull", "SyntheticFull"} else "auto",
            "incremental": execution_type == "Incremental",
            "synthetic_full": execution_type == "SyntheticFull",
            "active_full": execution_type == "ActiveFull",
        }
    )
    task["parameters"] = parameters
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    result.update({"resolved_backup_type": execution_type, "resolved_backup_reason": execution_reason})
    task["result"] = result
    session_records._append_task_log(
        task,
        level="info",
        message=(
            f"Decided when it started: {describe_backup_kind(execution_type, execution_reason)}. It was queued as: "
            f"{describe_backup_kind(queued_type, queued_reason)}, and the backup chain has changed since"
        ),
        component="session",
    )
    session_records.save_claimed_task(task)
    return task


def _vm_checked_by_plugin(task: dict[str, Any]) -> bool:
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or "")) or {}
    return inventory_type_from_record(hypervisor) == "proxmox-ve"


def bind_backup_parent(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS or parameters.get("copy_job"):
        return task
    binding: dict[str, Any] = {"parent_point_id": None, "parent_task_id": None, "parent_manifest_hint": None}
    previous = None
    if str(parameters.get("resolved_backup_type") or "") == "Incremental":
        job = job_records.as_queued(job_records.resolve_job(record_id=job_id), parameters)
        previous = point_records._latest_successful_point(
            job_id, str(task.get("resource_external_id") or ""), str(job.get("repo_id") or "") or None
        )
    if previous is not None:
        from python.srv.services import session_manifests

        origin = previous.get("origin") if isinstance(previous.get("origin"), dict) else {}
        artifact = previous.get("artifact") if isinstance(previous.get("artifact"), dict) else {}
        # The catalog keeps the parent's manifest from now on, recovered from the repository once if it lacks it
        session_manifests.point_manifest(previous)
        binding = {
            "parent_point_id": str(previous.get("id") or "") or None,
            "parent_task_id": str(origin.get("task_id") or "") or None,
            "parent_manifest_hint": str(artifact.get("manifest_path") or "") or None,
        }
    if all(parameters.get(key) == value for key, value in binding.items()):
        return task
    parameters.update(binding)
    task["parameters"] = parameters
    if previous is not None and not _vm_checked_by_plugin(task):
        session_records._append_task_log(
            task,
            level="info",
            message=continues_chain_message(binding["parent_point_id"], binding["parent_task_id"]),
            component="session",
        )
    session_records.save_claimed_task(task)
    if previous is not None and point_records.is_gone(binding["parent_point_id"]):
        return bind_backup_parent(refresh_queued_backup_decision(task))
    return task


def _create_backup_session(
    job: dict[str, Any],
    *,
    vm_id: str,
    vm_name: str,
    execution_type: str,
    execution_reason: str,
    target_repository: dict[str, Any] | None = None,
    run_id: str | None = None,
    requires_task_id: str | None = None,
) -> dict[str, Any]:
    task_parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
    parameters = dict(task_parameters)
    parameters.update(
        {
            "repository_id": (target_repository or {}).get("id") or job.get("repo_id"),
            "repository_name": (target_repository or {}).get("name") or job.get("repo_name"),
            "source_repository_id": job.get("repo_id") if target_repository else None,
            "vm_name": vm_name,
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
            "backup_mode_request": "full" if execution_type in {"ActiveFull", "SyntheticFull"} else "auto",
            "incremental": execution_type == "Incremental",
            "synthetic_full": execution_type == "SyntheticFull",
            "active_full": execution_type == "ActiveFull",
        }
    )
    for key in disk_transport.SESSION_KEYS:
        parameters.pop(key, None)
    parameters.update(job_records.session_transport_parameters(HYPERVISORS.get(str(job.get("inventory_id") or "")), job))
    if requires_task_id:
        parameters["requires_task_id"] = requires_task_id
    task = {
        "id": str(uuid4()),
        "job_id": job["id"],
        "task_type": "backup",
        "hypervisor_id": job.get("inventory_id"),
        "resource_type": "virtual_machine",
        "resource_external_id": vm_id,
        "status": "queued",
        "trigger": "manual",
        "run_id": run_id,
        "parameters": parameters,
        "result": {
            "progress": 0,
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    session_records._append_task_log(task, level="info", message=f"Queued backup session for {vm_name}", component="session")
    session_records._append_task_log(
        task,
        level="info",
        message=(
            f"Job {job.get('name')}: {describe_backup_kind(execution_type, execution_reason)} of {vm_name} from inventory "
            f"{job.get('inventory_name')} to repository {parameters.get('repository_name')}"
        ),
        component="session",
    )
    LOGGER.info(
        "Backup session %s queued: job %s, VM %s (%s) of inventory %s, %s (%s), repository %s",
        task["id"],
        job.get("name"),
        vm_name,
        vm_id,
        job.get("inventory_name"),
        execution_type,
        execution_reason,
        parameters.get("repository_name"),
    )
    persist_task(task)
    return session_records.session_to_dto(task)


def _ensure_chain_can_be_merged(job: dict[str, Any]) -> None:
    from python.srv.services.synthetic_full import (
        SyntheticFullValidationError,
        resolve_source_chain,
        validate_chain,
    )

    repository_id = str(job.get("repo_id") or "") or None
    for vm_id, vm_name in zip(job.get("vm_ids") or [], job.get("vm_names") or []):
        try:
            validate_chain(resolve_source_chain(str(job["id"]), str(vm_id), repository_id))
        except SyntheticFullValidationError as exc:
            raise api_error(
                422,
                "chain_cannot_be_merged",
                str(exc),
                job_id=str(job.get("id") or ""),
                vm_id=str(vm_id),
                vm_name=str(vm_name),
            ) from exc
        mismatched = point_records._chain_base_mismatches(str(job["id"]), str(vm_id), repository_id)
        common._ensure(
            not mismatched,
            422,
            "chain_cannot_be_merged",
            f"The backup chain of {vm_name} holds incremental backups that were taken on another job's backup of "
            f"the same VM (restore points {', '.join(mismatched)}), so a synthetic full would merge their gaps. "
            "Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=str(vm_id),
            vm_name=str(vm_name),
            restore_point_ids=mismatched,
        )


def _job_vm_current_names(job: dict[str, Any]) -> list[str]:
    discovered = RESOURCES_BY_HV.get(str(job.get("inventory_id") or ""), {})
    names: list[str] = []
    for vm_id, stored_name in zip(job.get("vm_ids") or [], job.get("vm_names") or []):
        resource = discovered.get(("virtual_machine", str(vm_id)))
        names.append(str((resource or {}).get("name") or stored_name))
    return names


def _start_lock(job_id: str) -> threading.Lock:
    with _START_LOCKS_GUARD:
        return _START_LOCKS.setdefault(job_id, threading.Lock())


def _ensure_not_running(job: dict[str, Any], kind: str) -> None:
    active = session_records._active_sessions_for_job(str(job["id"]))
    common._ensure(
        not active,
        409,
        "job_already_running",
        f"{kind} job {job.get('name')} already has a session queued or running (session "
        f"{active[0]['id'] if active else ''}); start it again once that ends",
        session_id=active[0]["id"] if active else None,
    )


def start_job_record(
    job_id: str,
    *,
    force_full: bool = False,
    force_synthetic: bool = False,
    target_repository_id: str | None = None,
) -> dict[str, Any]:
    # Two starts at the same moment would both find the job idle
    with _start_lock(str(job_records.resolve_job(record_id=job_id)["id"])):
        return _start_job(
            job_records.resolve_job(record_id=job_id),
            force_full=force_full,
            force_synthetic=force_synthetic,
            target_repository_id=target_repository_id,
        )


def _start_job(
    job: dict[str, Any],
    *,
    force_full: bool,
    force_synthetic: bool,
    target_repository_id: str | None,
) -> dict[str, Any]:
    common._ensure(
        not (force_full and force_synthetic),
        422,
        "invalid_job",
        "A run is either an active full or a synthetic full, not both",
    )
    common._ensure(
        not job_records.recovered_job_unconfirmed(job),
        409,
        "recovered_job_not_ready",
        f"Job {job.get('name')} was recreated {job_records._recovered_from(job)}: complete its inventory, give it its "
        "retention and enable it with abr job edit --enabled before it runs",
    )
    target_repository = None
    if target_repository_id:
        common._ensure(
            force_synthetic,
            422,
            "invalid_job",
            "A target repository is only used by a synthetic full",
        )
        target_repository = common.stored_record(REPOSITORIES, target_repository_id, label="Repository")
        inventory_tree._ensure_hosts_reach_repository(job.get("inventory_id"), target_repository)
        common._ensure(
            repository_records.repository_supports_synthetic(repository_records.normalize_repository_record(target_repository)),
            422,
            "invalid_job",
            f"Repository '{target_repository.get('name')}' cannot hold a merged backup",
            repository_id=target_repository_id,
        )
    if job["job_type"] == replication_settings.REPLICATION_JOB_TYPE:
        common._ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a replication job: it keeps no backups of its own, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        _ensure_not_running(job, "Replication")
    if job["job_type"] == config_backups.JOB_TYPE:
        common._ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a config-backup job: it exports the catalog, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        _ensure_not_running(job, "Config-backup")
    if job["job_type"] == inventory_backup_settings.JOB_TYPE:
        common._ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is an inventory-backup job: it saves the configuration of an inventory, so there is no "
            "active or synthetic full to start; abr job start runs it without options",
        )
        _ensure_not_running(job, "Inventory-backup")
    if job["job_type"] == "backup":
        _ensure_not_running(job, "Backup")
    if force_synthetic and job["job_type"] not in ("backup-copy", replication_settings.REPLICATION_JOB_TYPE):
        _ensure_chain_can_be_merged(job)
    if job["job_type"] == "backup-copy":
        _ensure_not_running(job, "Backup copy")
        missing = missing_copy_sources(job)
        common._ensure(
            not has_no_source_left(job, missing),
            409,
            "backup_copy_no_source",
            no_source_left_message(job, missing),
            missing_source_jobs=missing["source_jobs"],
            missing_source_repositories=missing["source_repositories"],
        )
    sessions = []
    run_id = str(uuid4())
    run_started_at = utc_now()
    if job["job_type"] == replication_settings.REPLICATION_JOB_TYPE:
        sessions.append(replication_session.create_replication_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == config_backups.JOB_TYPE:
        sessions.append(config_backups.create_config_backup_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == inventory_backup_settings.JOB_TYPE:
        from python.srv.services.inventory_backup import job as inventory_backup_job

        sessions.append(inventory_backup_job.create_inventory_backup_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == "backup-copy":
        sessions.extend(
            create_copy_sessions(
                job,
                trigger="manual",
                run_id=run_id,
                force_full=force_full,
                force_synthetic=force_synthetic,
                include_idle=True,
            )
        )
    else:
        for vm_id, vm_name in zip(job.get("vm_ids") or [], _job_vm_current_names(job)):
            execution_type, execution_reason = resolve_job_execution(
                job, vm_id=vm_id, force_full=force_full, force_synthetic=force_synthetic
            )
            requires_task_id = None
            for phase_type, phase_reason in execution_phases(execution_type, execution_reason):
                session = _create_backup_session(
                    job,
                    vm_id=vm_id,
                    vm_name=vm_name,
                    execution_type=phase_type,
                    execution_reason=phase_reason,
                    target_repository=target_repository,
                    run_id=run_id,
                    requires_task_id=requires_task_id,
                )
                sessions.append(session)
                requires_task_id = session["id"]
    # A manual "Run now"/"Run full backup" must push next_incremental_run_at forward the
    # same way the scheduler does after its own dispatch (_dispatch_due_jobs
    # in job_scheduler.py) — otherwise a job whose scheduled time has already
    # arrived (or was already due when triggered manually) keeps a stale,
    # now-past next_incremental_run_at, and the scheduler's next poll (every 5s) sees it
    # as still due and fires it again right behind the manual run, which
    # looks like the job running twice.
    run = {
        "last_run_at": utc_now(),
        "last_session_id": sessions[-1]["id"] if sessions else None,
        "last_run": job_records.job_run_record(run_id, trigger="manual", started_at=run_started_at, session_ids=[s["id"] for s in sessions]),
        "updated_at": utc_now(),
    }

    def record_run(stored: dict[str, Any]) -> dict[str, Any]:
        current = {**job_records.normalize_job_record(stored), **run}
        if job_records._schedule_runs(current.get("schedule")):
            next_run = schedules.schedule_next_run(current["schedule"], after=server_time._now_utc())
            current["next_incremental_run_at"] = next_run.isoformat()
        return job_records.normalize_job_record(current)

    update_job(str(job["id"]), record_run)
    return {
        "job": {"id": job["id"], "name": job["name"], "job_type": job["job_type"]},
        "items": sessions,
    }
