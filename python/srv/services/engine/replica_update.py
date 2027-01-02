# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import re
import time
from contextlib import nullcontext
from typing import Any

from python.srv.core.mongo_db_wrapper import HYPERVISORS, JOBS
from python.srv.core.utils import license_refusal_text, utc_now
from python.srv.plugins import build_hypervisor_plugin
from python.srv.plugins.hyperv import hyperv_replica
from python.srv.plugins.vcenter import vcenter_replica
from python.srv.plugins.vcenter.disk_transport import (
    VDDK,
    is_connection_failure,
    parameters_library,
    transport_problem,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    replica_changes,
    replica_config,
    replica_leftovers,
    replication_session,
    replication_settings,
)

logger = logging.getLogger(__name__)


def _size(value: float | None) -> str:
    size = float(value or 0)
    if size < 1024**3:
        return f"{size / 1024**2:.1f} MiB"
    return f"{size / 1024**3:.1f} GiB"


def _platform(inventory: dict[str, Any]) -> Any:
    kind = str(inventory.get("kind") or "")
    if kind == "vcenter":
        return vcenter_replica
    if kind == "hyper-v":
        return hyperv_replica
    raise replication_session.ReplicationValidationError(f"Replication to a {kind or 'unknown'} environment is not supported")


def _connect(inventory: dict[str, Any]) -> Any:
    node = build_hypervisor_plugin(inventory)
    try:
        node.connect()
    except Exception as exc:
        raise replication_session.ReplicationError(
            f"The target environment {inventory.get('name')} cannot be reached: {exc}"
        ) from exc
    return node


def _source_check(
    job: dict[str, Any], settings: dict[str, Any], progress_callback: replication_session.ProgressCallback = None
) -> list[dict[str, Any]]:
    from python.srv.services.engine import job_records

    source = JOBS.get(settings["source_job_id"])
    if not isinstance(source, dict):
        raise replication_session.ReplicationValidationError(
            f"Source backup job {settings['source_job_name']} no longer exists, so there is nothing to replicate from"
        )
    vm_ids = [str(vm_id) for vm_id in source.get("vm_ids") or []]
    if settings["source_vm_id"] not in vm_ids:
        reassigned = [
            entry
            for entry in source.get("vm_reassignments") or []
            if isinstance(entry, dict) and str(entry.get("previous_vm_id") or "") == settings["source_vm_id"]
        ]
        if reassigned:
            raise replication_session.ReplicationValidationError(
                f"Source backup job {source.get('name')} now backs up another VM ({reassigned[-1].get('vm_id')}) under "
                f"the name {reassigned[-1].get('vm_name') or settings['source_vm_name']}; this replica belongs to the old one. "
                "Create a new Replication Job"
            )
        raise replication_session.ReplicationValidationError(
            f"VM {settings['source_vm_name']} is no longer in source backup job {source.get('name')}"
        )
    points = replication_settings.source_points(settings["source_job_id"], settings["source_vm_id"])
    if not points:
        raise replication_session.ReplicationValidationError(
            f"Source backup job {source.get('name')} has no restore point of {settings['source_vm_name']} that can be "
            "replicated"
        )
    if not job_records.normalize_job_record(source).get("enabled"):
        replication_session.report_progress(
            progress_callback,
            2,
            f"Source backup job {source.get('name')} is disabled, so it takes no new backups; the replica stays at the "
            f"newest restore point it has ({points[-1].get('id')} of {points[-1].get('created_at')})",
            stage="prepare",
        )
    return points


def _chosen_point(points: list[dict[str, Any]], settings: dict[str, Any]) -> dict[str, Any]:
    wanted = settings["restore_point_id"]
    if not wanted:
        return points[-1]
    for point in points:
        if str(point.get("id") or "") == wanted:
            return point
    raise replication_session.ReplicationValidationError(
        f"Restore point {wanted}, which the replica is to be created from, is no longer available"
    )


def _create_replica(
    task: dict[str, Any],
    job: dict[str, Any],
    settings: dict[str, Any],
    point: dict[str, Any],
    node: Any,
    platform: Any,
    progress_callback: replication_session.ProgressCallback,
) -> dict[str, Any]:
    from python.srv.services.engine import restore_start

    job_id = str(job["id"])
    session_id = str(task["id"])
    try:
        planned, _point, summary = restore_start.plan_restore_session(replication_settings.restore_payload(settings, str(point["id"])))
    except ApiError as exc:
        raise replication_session.ReplicationValidationError(exc.message) from exc
    parameters = dict(planned["parameters"])
    parameters["replica_marker"] = replication_session.replica_marker(job_id, session_id)
    parameters["disk_name_suffix"] = f"-{replication_session.replica_tag(job_id)}-a"
    restore_task = {**planned, "id": session_id, "job_id": job_id, "parameters": parameters}
    replication_session.report_progress(
        progress_callback,
        5,
        f"Creating replica {settings['replica_name']} from restore point {point['id']} ({point.get('created_at')}, "
        f"{point.get('execution_type')}): {summary}",
        stage="create",
    )

    def forward(update: dict[str, Any]) -> None:
        created = str(update.get("created_vm_id") or "")
        if created:
            replication_session.save_replica(job_id, {"vm_id": created, "vm_name": settings["replica_name"], "created_by_session": session_id})
        if progress_callback is not None:
            progress_callback(update)

    replica_changes._touch(progress_callback)
    result = build_hypervisor_plugin(replica_changes._target(settings)).restore(restore_task, progress_callback=forward)
    vm_id = str(result.get("target_vm_id") or replication_settings.replica_of(replication_session.load_job(job_id)).get("vm_id") or "")
    state = platform.find_replica(node, vm_id) if vm_id else None
    if state is None:
        raise replication_session.ReplicationError(f"The replica {settings['replica_name']} was created but cannot be found on the target")
    replication_session.save_replica(
        job_id,
        {
            "vm_id": state["vm_id"],
            "vm_name": state["name"],
            "host": state["host"],
            "point_id": str(point["id"]),
            "point_created_at": str(point.get("created_at") or ""),
            "last_success_at": utc_now(),
            "created_by_session": session_id,
            "disks": replica_changes.replica_disks(state, replica_changes.manifest_disks(point), result.get("disks") or []),
            "fingerprint": state["fingerprint"],
            "start_marker": state.get("start_marker"),
        },
    )
    return {"restore": result, "state": state}


def run_replication(task: dict[str, Any], progress_callback: replication_session.ProgressCallback = None) -> dict[str, Any]:
    from python.srv.core.task_executor import cancel_requested

    started = time.time()
    retries, interval = retry_settings()
    attempt = 0
    while True:
        attempt += 1
        try:
            settings, outcome = _attempt(task, progress_callback, retrying=attempt > 1)
            break
        except Exception as exc:
            if attempt > retries or not is_temporary(exc) or cancel_requested(str(task.get("id") or "")):
                raise
            replication_session.report_progress(
                progress_callback,
                1,
                f"Attempt {attempt}/{retries + 1} failed with a temporary error: {exc}. "
                + (f"Retrying in {interval} minute(s)" if interval else "Retrying now")
                + "; the next attempt first cleans up whatever this one left",
                stage="retry",
                log_level="warn",
            )
            _wait_before_retry(str(task.get("id") or ""), interval, progress_callback)
    result = _result(task, settings, outcome, time.time() - started)
    if attempt > 1:
        result["message"] = f"{result['message']} (attempt {attempt}/{retries + 1})"
    result["attempts"] = attempt
    return result


def retry_settings() -> tuple[int, int]:
    from python.srv.core.server_defaults import env_int

    return env_int("ALTASTOR_REPLICA_RETRY_COUNT", minimum=0), env_int("ALTASTOR_REPLICA_RETRY_INTERVAL_MINUTES", minimum=0)


def _wait_before_retry(session_id: str, minutes: int, progress_callback: replication_session.ProgressCallback) -> None:
    from python.srv.core.task_executor import TaskStopRequested, cancel_requested

    deadline = time.monotonic() + minutes * 60
    next_beat = time.monotonic() + 60
    while time.monotonic() < deadline:
        if cancel_requested(session_id):
            raise TaskStopRequested("Session stop requested")
        if progress_callback is not None and time.monotonic() >= next_beat:
            progress_callback({"stage": "retry", "log_entry": False, "updated_at": utc_now()})
            next_beat = time.monotonic() + 60
        time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
    if cancel_requested(session_id):
        raise TaskStopRequested("Session stop requested")


TEMPORARY_MESSAGE = re.compile(
    r"ended unexpectedly|cannot be reached|refused connection|connection (?:was )?(?:reset|lost|refused|aborted|closed|timed out)"
    r"|NBD_ERR_NETWORK|timed out|could not connect|failed to connect|network is unreachable|no route to host|broken pipe"
    r"|temporarily unavailable|service unavailable|slow ?down|request ?timeout",
    re.IGNORECASE,
)


def is_temporary(exc: BaseException) -> bool:
    from pypsrp.exceptions import WinRMTransportError
    from pyVmomi import vim, vmodl
    from requests import ConnectionError as RequestsConnectionError
    from requests import Timeout as RequestsTimeout

    from python.srv.core.subprocess_util import ProcessCancelled
    from python.srv.core.task_executor import TaskStopRequested
    from python.srv.plugins.hyperv.hyperv import HyperVUnreachableError

    network = (
        ConnectionError,
        TimeoutError,
        RequestsConnectionError,
        RequestsTimeout,
        WinRMTransportError,
        HyperVUnreachableError,
        vim.fault.HostConnectFault,
        vmodl.fault.HostCommunication,
    )
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (replication_session.ReplicationValidationError, TaskStopRequested, ProcessCancelled)):
            return False
        if isinstance(current, network) or TEMPORARY_MESSAGE.search(str(current)) or is_connection_failure(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def _attempt(
    task: dict[str, Any], progress_callback: replication_session.ProgressCallback, *, retrying: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    from python.srv.core.task_executor import TaskStopRequested

    job_id = str(task.get("job_id") or "")
    job = replication_session.load_job(job_id)
    settings = replication_settings.with_current_source_names(replication_settings.settings_of(job))
    inventory = replica_changes._target(settings)
    platform = _platform(inventory)
    if str(inventory.get("kind") or "") == "vcenter":
        parameters = task.get("parameters") or {}
        problem = transport_problem(str(parameters.get("vsphere_transport") or VDDK), library=parameters_library(parameters))
        if problem:
            raise replication_session.ReplicationError(problem)
    replication_session.report_progress(progress_callback, 1, f"Connecting to the target environment {settings['target_inventory_name']}", stage="prepare")
    node = _connect(inventory)
    try:
        with node.session_keepalive() if hasattr(node, "session_keepalive") else nullcontext():
            replica_leftovers.clean_first_run_leftovers(job, settings, node, platform, progress_callback)
            job = replication_session.load_job(job_id)
            points = _source_check(job, settings, progress_callback)
            if replication_settings.replica_of(job).get("vm_id"):
                outcome = replica_changes._update_replica(task, job, settings, points, node, platform, progress_callback, retrying=retrying)
            else:
                point = _chosen_point(points, settings)
                try:
                    created = _create_replica(task, job, settings, point, node, platform, progress_callback)
                except BaseException:
                    replica_leftovers.forget_unfinished_replica(job_id, node, platform)
                    raise
                restore = created["restore"]
                outcome = {
                    "mode": "create",
                    "state": created["state"],
                    "point": point,
                    "processed_bytes": int(restore.get("processed_bytes") or 0),
                    "written_bytes": int(restore.get("transferred_bytes") or 0),
                    "warnings": list(restore.get("warnings") or []),
                }
            outcome = _settle(job_id, settings, outcome, node, platform, progress_callback)
    except TaskStopRequested:
        raise
    except Exception as exc:
        host = str(replication_settings.replica_of(job).get("host") or settings["target_host_name"] or settings["target_host"])
        refusal = license_refusal_text(exc, host, "replication")
        if not refusal:
            raise
        raise replication_session.ReplicationError(refusal) from exc
    finally:
        try:
            node.disconnect()
        except Exception:
            logger.debug("Disconnecting from %s failed", inventory.get("name"), exc_info=True)
    return settings, outcome


def _settle(
    job_id: str, settings: dict[str, Any], outcome: dict[str, Any], node: Any, platform: Any, progress_callback: replication_session.ProgressCallback
) -> dict[str, Any]:
    settled = replica_config.settle_replica(
        job_id, settings, outcome["state"], outcome["point"], node, platform, progress_callback, creating=outcome["mode"] == "create"
    )
    state = settled["state"]
    replication_session.save_replica(
        job_id,
        {
            **replication_settings.replica_of(replication_session.load_job(job_id)),
            "vm_name": state["name"],
            "fingerprint": state["fingerprint"],
            "start_marker": state.get("start_marker"),
            "adapters": settled["adapters"],
            "config_warnings": settled["config_warnings"],
        },
        renamed_to=settled["renamed_to"],
    )
    return {**outcome, "state": state, "touched": settled["touched"]}


def _result(task: dict[str, Any], settings: dict[str, Any], outcome: dict[str, Any], duration: float) -> dict[str, Any]:
    state = outcome["state"]
    point = outcome["point"]
    mode = outcome["mode"]
    written = int(outcome.get("written_bytes") or 0)
    where = f"{settings['target_inventory_name']}/{state['host']}"
    source = f"{settings['source_vm_name']} (backup job {settings['source_job_name']})"
    if mode == "create":
        message = (
            f"Created replica {state['name']} on {where} from restore point {point['id']} ({point.get('created_at')}) "
            f"of {source}: {len(state['disks'])} disk(s), {_size(outcome.get('processed_bytes'))} read, "
            f"{_size(written)} written, in {duration:.0f}s"
        )
    elif mode == "rebuild":
        message = (
            f"Rebuilt the disks of replica {state['name']} on {where} from restore point {point['id']} "
            f"({point.get('created_at')}) of {source}: {len(state['disks'])} disk(s), {_size(written)} written, in "
            f"{duration:.0f}s"
        )
    elif mode == "up_to_date":
        message = (
            f"Replica is already up to date: {state['name']} on {where} is at restore point {point['id']} "
            f"({point.get('created_at')}), the newest of {source}"
        )
    else:
        applied = outcome.get("applied") or []
        message = (
            f"Updated replica {state['name']} on {where} to restore point {point['id']} ({point.get('created_at')}) of "
            f"{source} with {len(applied)} incremental(s): {_size(written)} written, in {duration:.0f}s"
        )
    logger.info("Session %s: %s", task.get("id"), message)
    return {
        "operation": "replication",
        "worker_mode": replication_session.WORKER_MODE,
        "mode": mode,
        "message": message,
        "source_job_id": settings["source_job_id"],
        "source_job_name": settings["source_job_name"],
        "source_vm_id": settings["source_vm_id"],
        "source_vm_name": settings["source_vm_name"],
        "restore_point_id": str(point["id"]),
        "restore_point_created_at": str(point.get("created_at") or ""),
        "applied_point_ids": list(outcome.get("applied") or []),
        "target_inventory_id": settings["target_inventory_id"],
        "target_inventory_name": settings["target_inventory_name"],
        "target_host_name": state["host"],
        "target_datastore_name": settings["target_datastore_name"] or settings["target_datastore"],
        "replica_vm_id": state["vm_id"],
        "replica_vm_name": state["name"],
        "disk_count": len(state["disks"]),
        "processed_bytes": int(outcome.get("processed_bytes") or 0),
        "transferred_bytes": written,
        "duration_seconds": round(duration, 3),
        "replica_touched": mode != "up_to_date" or bool(outcome.get("touched")),
        "warnings": list(outcome.get("warnings") or []),
        "finished_at": utc_now(),
    }


def delete_replica(job: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services.api_errors import api_error

    settings = replication_settings.settings_of(job)
    replica = replication_settings.replica_of(job)
    if not replica.get("vm_id"):
        return {"replica_deleted": False, "replica_vm_name": "", "removed_vms": [], "files_left": []}
    inventory = HYPERVISORS.get(settings["target_inventory_id"])
    if not isinstance(inventory, dict):
        raise api_error(
            409,
            "replica_not_deleted",
            f"Target environment {settings['target_inventory_name']} is no longer registered, so replica "
            f"{replica.get('vm_name')} cannot be deleted. Delete the job without --delete-replica and remove the VM by hand",
        )
    platform = _platform(inventory)
    try:
        node = _connect(inventory)
    except replication_session.ReplicationError as exc:
        raise api_error(
            503,
            "replica_not_deleted",
            f"{exc}, so replica {replica.get('vm_name')} cannot be deleted. Try again, or delete the job without "
            "--delete-replica to keep the VM",
        ) from exc
    try:
        return replica_leftovers.remove_replica_vms(job, node, platform)
    except replication_session.ReplicationError as exc:
        raise api_error(409, "replica_not_deleted", str(exc), vm_name=replica.get("vm_name")) from exc
    except Exception as exc:
        logger.exception("Deleting replica %s failed", replica.get("vm_name"))
        raise api_error(
            502,
            "replica_not_deleted",
            f"Replica {replica.get('vm_name')} could not be deleted ({exc}); the job is kept. Try again, or delete the "
            "job without --delete-replica",
        ) from exc
    finally:
        try:
            node.disconnect()
        except Exception:
            logger.debug("Disconnecting from %s failed", inventory.get("name"), exc_info=True)
