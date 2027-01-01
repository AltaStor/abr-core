# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import traceback
from typing import Any, Callable

from ..core.mongo_db_wrapper import HYPERVISORS, TASK_LOCK, TASKS
from ..plugins import build_hypervisor_plugin
from .utils import utc_now

logger = logging.getLogger(__name__)


class TaskExecutionError(RuntimeError):
    pass


class TaskStopRequested(RuntimeError):
    pass


def cancel_requested(task_id: str) -> bool:
    with TASK_LOCK:
        task = TASKS.get(task_id)
        return bool(task and task.get("cancel_requested"))


def task_status(task_id: str) -> str | None:
    with TASK_LOCK:
        task = TASKS.get(task_id)
        return str(task.get("status") or "") if task else None


WORKER_MODES = {
    "vcenter": "vcenter-abr-vmdk-tool",
    "hyper-v": "hyperv-abr-vhdx-tool",
    "proxmox-ve": "pve-abr-nbd-tool",
}


def worker_mode_for_kind(hypervisor_kind: str) -> str:
    return WORKER_MODES.get(hypervisor_kind, "mock-backup-emulator")


def _task_resolved_execution_field(task: dict[str, Any], field_name: str) -> Any:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if field_name in parameters:
        return parameters.get(field_name)
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    return result.get(field_name)


def run_task(
    task: dict[str, Any],
    simulated_seconds: float = 1.5,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    task_id = task.get("id", "UNKNOWN")
    logger.debug("Executing run_task for task_id: %s", task_id)

    if task.get("status") != "queued":
        logger.error("Task '%s' rejected: status is '%s', not 'queued'.", task_id, task.get("status"))
        raise TaskExecutionError("Only queued tasks can be executed")

    from python.srv.services import backup_retries, config_backups
    from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
    from python.srv.services.backup_copy import (
        BackupCopyValidationError,
        is_backup_copy_task,
        run_backup_copy,
    )
    from python.srv.services.engine import conversion_choices, replica_update, replication_session
    from python.srv.services.synthetic_full import (
        SyntheticFullValidationError,
        is_synthetic_full_task,
        run_synthetic_full,
    )

    task_type = str(task.get("task_type"))
    hypervisor_id = str(task.get("hypervisor_id", ""))
    hypervisor = HYPERVISORS.get(hypervisor_id, {})
    hypervisor_kind = str(hypervisor.get("kind", ""))
    backup_copy = is_backup_copy_task(task)
    synthetic_full = task_type == "backup" and not backup_copy and is_synthetic_full_task(task)
    replication = replication_session.is_replication_task(task)
    config_backup = config_backups.is_config_backup_task(task)
    inventory_backup = inventory_backup_settings.is_inventory_backup_task(task)
    plugin = (
        None
        if synthetic_full or backup_copy or replication or config_backup or inventory_backup
        else build_hypervisor_plugin(hypervisor)
    )
    worker_mode = (
        "backup-copy"
        if backup_copy
        else "synthetic-full"
        if synthetic_full
        else "replication"
        if replication
        else config_backups.WORKER_MODE
        if config_backup
        else inventory_backup_settings.WORKER_MODE
        if inventory_backup
        else worker_mode_for_kind(hypervisor_kind)
    )

    logger.info("Task '%s': Type='%s', HypervisorKind='%s'", task_id, task_type, hypervisor_kind)

    try:
        if backup_copy:
            result = run_backup_copy(task, progress_callback=progress_callback)
        elif replication:
            result = replica_update.run_replication(task, progress_callback=progress_callback)
        elif config_backup:
            result = config_backups.run_config_backup(task, progress_callback=progress_callback)
        elif inventory_backup:
            from python.srv.services.inventory_backup import job as inventory_backup_job

            result = inventory_backup_job.run_inventory_backup(task, progress_callback=progress_callback)
        elif synthetic_full:
            result = run_synthetic_full(task, progress_callback=progress_callback)
        elif task_type == "backup":
            result = plugin.backup(task, progress_callback=progress_callback)
        elif task_type == "restore":
            restore = plugin.restore_converted if conversion_choices.is_conversion(task) else plugin.restore
            result = restore(task, progress_callback=progress_callback)
        else:
            logger.error("Task '%s' failed: Unsupported task type '%s'", task_id, task_type)
            raise TaskExecutionError(f"Unsupported task type: {task_type}")
    except TaskStopRequested as exc:
        logger.info("Execution of task '%s' stopped: %s", task_id, exc)
        return {
            "task_id": task["id"],
            "status": "stopped",
            "result": {
                "message": str(exc),
                "finished_at": utc_now(),
                "resolved_backup_type": _task_resolved_execution_field(task, "resolved_backup_type"),
                "resolved_backup_reason": _task_resolved_execution_field(task, "resolved_backup_reason"),
                "worker_mode": worker_mode,
                "stop_reason": getattr(exc, "reason", None),
            },
            "updated_at": utc_now(),
        }
    except Exception as exc:
        logger.error("Execution of task '%s' failed: %s", task_id, exc)
        return {
            "task_id": task["id"],
            "status": "failed",
            "result": {
                "message": str(exc),
                "error_type": type(exc).__name__,
                "failure_kind": (
                    "validation"
                    if isinstance(exc, (SyntheticFullValidationError, BackupCopyValidationError, replication_session.ReplicationValidationError))
                    else backup_retries.REFUSED
                    if backup_retries.refused_failure(exc)
                    else "runtime"
                ),
                "traceback": traceback.format_exc(),
                "finished_at": utc_now(),
                "resolved_backup_type": _task_resolved_execution_field(task, "resolved_backup_type"),
                "resolved_backup_reason": _task_resolved_execution_field(task, "resolved_backup_reason"),
                "worker_mode": worker_mode,
            },
            "updated_at": utc_now(),
        }

    result.setdefault("finished_at", utc_now())
    result.setdefault("worker_mode", worker_mode)

    logger.debug("Task '%s' execution completed inside run_task.", task_id)
    
    return {
        "task_id": task["id"],
        "status": "completed",
        "result": result,
        "updated_at": utc_now(),
    }
