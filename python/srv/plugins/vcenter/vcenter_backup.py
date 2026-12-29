# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import re
import json
import logging
import random
import shutil
import signal
import time
import subprocess
import threading
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable

from ...core.disk_sizes import capacity_bytes, capacity_text, same_capacity
from ...core.subprocess_util import DataPathStalled, ProcessCancelled, describe_process_end, run_capped
from ...core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, catalog_records
from ...core.credential_encryption import is_encrypted, unreadable_encryption_key_message
from ...core.server_defaults import env_int
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...services import session_lock, session_manifests
from ...services.share_mount import ensure_share_mounted
from . import disk_lanes
from .host_cluster import EsxHostClusterUnknownError, direct_host_cluster
from .host_silence import HostSilence
from .disk_transport import (
    CONNECTION_FAILURES,
    SOAP,
    VDDK,
    describe_access,
    describe_tool_environment,
    is_connection_failure,
    parameters_library,
    tool_api_args,
    tool_environment,
    transport_problem,
)
from ...core.storage_tool import (
    condense_disk_tool_message,
    OUT_OF_MEMORY_HINT,
    StorageToolError,
    chain_retention_till,
    default_disk_tool_path,
    describe_bytes,
    disk_tool_immutability_args,
    disk_tool_storage_args,
    disk_tool_supports_retention_till,
    ensure_private_directory,
    remove_empty_parents,
    extract_s3_config,
    filesystem_free_bytes,
    is_s3_repository,
    join_s3_prefix,
    make_durable,
    parse_disk_tool_json,
    read_storage_backup_info,
    redact_disk_tool_command,
    remove_disk_tool_backup,
    reported_index_digest,
    repository_cache_root,
    run_disk_tool_process,
    s3_block_generation_days,
    with_immutability_retention_days,
    safe_path_component,
    STORAGE_LAYOUT_BY_ID,
    STORAGE_LAYOUT_BY_NAME,
)
from ...core.utils import REFUSED_BY_LICENSE, cause_named, utc_now
from ..hypervisor import QuiesceFailedError
from ...services.backup_mode import (
    encryption_changed_since_last_backup,
    object_lock_actual_retention_days,
    object_lock_expiry,
    object_lock_generation_plan,
    resolve_job_backup_mode,
)
from .vcenter_disk_types import DISK_PLACEMENT_FIELDS
from .vcenter_identity import recorded_identity

logger = logging.getLogger(__name__)


class VCenterBackupError(RuntimeError):
    pass


ProgressCallback = Callable[[dict[str, object]], None] | None

_SAFE_NAME_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")
_DELTA_STORE_MODES = frozenset({"incremental", "metadata-fallback"})


def _disk_placement_fields(*sources: dict[str, Any]) -> dict[str, Any]:
    return {
        field: next((source.get(field) for source in sources if source.get(field) is not None), None)
        for field in DISK_PLACEMENT_FIELDS
    }


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _default_tool_path() -> Path:
    return default_disk_tool_path()


def _default_backup_root() -> Path:
    configured = os.getenv("BACKUPSERVER_STORAGE_ROOT")
    if configured:
        return Path(configured).expanduser()
    return _repo_root() / "backups"


def _coerce_string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def _resolve_repository_ids(task: dict[str, Any]) -> list[str]:
    parameters = task.get("parameters")
    if isinstance(parameters, dict):
        ids = _coerce_string_list(parameters.get("repository_ids"))
        if not ids:
            single = parameters.get("repository_id")
            if isinstance(single, str) and single:
                ids = [single]
        if ids:
            return [repo_id for repo_id in ids if repo_id in REPOSITORIES]

    job_id = task.get("job_id")
    job = JOBS.get(str(job_id)) if isinstance(job_id, str) else None
    if isinstance(job, dict):
        repo_id = str(job.get("repo_id") or job.get("repository_id") or "")
        if repo_id and repo_id in REPOSITORIES:
            return [repo_id]
    metadata = job.get("metadata") if isinstance(job, dict) else None
    if isinstance(metadata, dict):
        ids = _coerce_string_list(metadata.get("repository_ids"))
        if ids:
            return [repo_id for repo_id in ids if repo_id in REPOSITORIES]

    return []


def _resolve_repository_backup_root(task: dict[str, Any]) -> Path | None:
    for repository_id in _resolve_repository_ids(task):
        repository = REPOSITORIES.get(repository_id)
        if not isinstance(repository, dict):
            continue
        if is_s3_repository(repository):
            continue
        path_value = repository.get("path")
        if not isinstance(path_value, str) or not path_value.strip():
            continue
        return Path(path_value).expanduser().resolve()
    return None


def _task_chain_id(task: dict[str, Any], repository_id: str) -> str:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    vm_id = str(parameters.get("vm_external_id") or task.get("resource_external_id") or "-")
    return f"backup::{task.get('job_id') or '-'}::{vm_id}::{repository_id or '-'}"


def _resolve_immutability_plan(task: dict[str, Any], repository: dict[str, Any]) -> dict[str, Any]:
    job_id = task.get("job_id")
    job = JOBS.get(str(job_id)) if isinstance(job_id, str) else None
    started_at = _parse_task_start(task)
    immutability = extract_s3_config(repository).get("immutability") or {}
    actual_days = object_lock_actual_retention_days(
        job if isinstance(job, dict) else None,
        immutability,
        block_generation_days=s3_block_generation_days(),
        now=started_at,
    )
    expiry = object_lock_expiry(
        job if isinstance(job, dict) else None,
        immutability,
        block_generation_days=s3_block_generation_days(),
        now=started_at,
    )
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    return object_lock_generation_plan(
        _task_chain_id(task, str(repository.get("id") or "")),
        actual_retention_days=actual_days,
        block_generation_days=s3_block_generation_days(),
        now=started_at,
        starts_segment=resolve_job_backup_mode(task, parameters) == "full",
        own_expiry=expiry,
    )


def _parse_task_start(task: dict[str, Any]) -> datetime:
    text = str(task.get("started_at") or "").strip()
    if text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _resolve_repository(task: dict[str, Any]) -> dict[str, Any] | None:
    for repository_id in _resolve_repository_ids(task):
        repository = REPOSITORIES.get(repository_id)
        if not isinstance(repository, dict):
            continue
        if not is_s3_repository(repository):
            return repository
        plan = _resolve_immutability_plan(task, repository)
        if int(plan.get("lock_days") or 0) < 1:
            return repository
        return with_immutability_retention_days(
            repository,
            int(plan["lock_days"]),
            retention_till=chain_retention_till(repository, plan.get("expires_at")),
        )
    return None


def _default_tool_timeout_seconds() -> int:
    return env_int("BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS")


# Snapshot open, transport negotiation and finalisation are size-independent, so
# a size-derived budget gets this added on top rather than starting from zero.
_TIMEOUT_FIXED_OVERHEAD_SECONDS = 300


def _sanitize_name(value: str) -> str:
    cleaned = _SAFE_NAME_PATTERN.sub("-", value.strip())
    cleaned = cleaned.strip(".-")
    return cleaned or "resource"


def _parse_tool_result(stdout: str | None) -> dict[str, Any]:
    """The `--json` result document abr-vmdk-tool ends its output with.

    Progress ("42%") is plain text on the lines before it, and run_capped keeps
    only a bounded tail of stdout -- but the document is the last thing
    written, so the tail always carries it whole. Anything other than a
    status=="ok" document reads as absent, which is what makes it safe to hand
    this the stdout of a run that failed and was retried: only the run that
    actually stored data reports sizes.

    Never raises. A tool build without `--json`, or output truncated
    mid-document, just means the caller keeps its own byte estimates.
    """
    if not stdout:
        return {}
    start = stdout.find("{")
    if start == -1:
        return {}
    try:
        payload = json.loads(stdout[start:])
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict) or str(payload.get("status") or "") != "ok":
        return {}
    return payload


def _tool_reported_size(result: dict[str, Any], field: str) -> int | None:
    raw = result.get(field)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = int(raw)
    return value if value >= 0 else None


def _accumulate_tool_sizes(totals: dict[str, Any], stdout: str | None) -> tuple[int | None, int | None]:
    """Fold one disk's reported sizes into the run totals.

    abr-vmdk-tool counts what it actually read off the disk (`raw_data_size`,
    skipping empty blocks, so well under the provisioned capacity) and what it
    wrote to the repository after compression (`stored_data_size`). Both beat
    anything this module can measure itself -- and unlike the directory scan
    they exist for an S3 repository, which writes nothing locally to size up.

    A disk that reports neither marks the totals incomplete rather than
    silently undercounting them, so the caller can tell "nothing to add" from
    "this run's figures can't be trusted".
    """
    result = _parse_tool_result(stdout)
    logical = _tool_reported_size(result, "raw_data_size")
    stored = _tool_reported_size(result, "stored_data_size")
    if logical is None or stored is None:
        totals["complete"] = False
    else:
        totals["logical"] += logical
        totals["stored"] += stored
    return logical, stored


DATA_FILE_SUFFIX = ".abrd"


def _data_files_bytes(folder: Path) -> int:
    total = 0
    try:
        for entry in folder.glob(f"*{DATA_FILE_SUFFIX}"):
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _data_found_floor(data_file: Path) -> int:
    try:
        stored = data_file.stat().st_size
    except OSError:
        return 0
    return max(stored - 4096, 0) * 100 // 101


def _compression_ratio(logical_bytes: Any, stored_bytes: Any) -> float | None:
    """Stored / logical, the ratio abr-vmdk-tool reports: 0.36 means the backup
    occupies 36% of the data it came from. Derived from byte totals rather than
    averaging the per-disk ratios, which would weight a 2GB disk the same as a
    2TB one."""
    try:
        logical = int(logical_bytes)
        stored = int(stored_bytes)
    except (TypeError, ValueError):
        return None
    if logical <= 0 or stored < 0:
        return None
    return round(stored / logical, 6)


def _dir_size_bytes(path: Path) -> int:
    """Best-effort recursive file-size sum, used to measure what a local .abr
    repository actually wrote for a task (abr-vmdk-tool has no byte-progress
    output of its own to parse). Never raises -- a read error just means the
    "transferred" figure is a slight undercount, not a failed backup."""
    total = 0
    try:
        for entry in path.rglob("*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _emit_progress(
    progress_callback: ProgressCallback,
    stage: str,
    progress: int,
    message: str,
    **extra: object,
) -> None:
    if progress_callback is None:
        return
    payload: dict[str, object] = {
        "stage": stage,
        "progress": progress,
        "message": message,
        "updated_at": utc_now(),
    }
    payload.update(extra)
    progress_callback(payload)


FORWARD_ONLY_FIELDS = ("progress", "processed_bytes", "transferred_bytes")


def _forward_only(progress_callback: ProgressCallback) -> ProgressCallback:
    if progress_callback is None:
        return None
    reached: dict[str, int] = {}

    def forward(payload: dict[str, object]) -> None:
        held = dict(payload)
        for field in FORWARD_ONLY_FIELDS:
            value = held.get(field)
            if not isinstance(value, int) or isinstance(value, bool):
                continue
            if value < reached.get(field, value):
                held[field] = reached[field]
            else:
                reached[field] = value
        progress_callback(held)

    return forward


QUIESCE_FAILURE_ACTIONS = ("fail", "crash_consistent")

_CRASH_CONSISTENT_CAUSES = {
    "toolsNotInstalled": ("tools_not_installed", "VMware Tools is not installed"),
    "toolsNotRunning": ("tools_not_running", "VMware Tools is not running"),
}


def _take_backup_snapshot(
    node: Any,
    task: dict[str, Any],
    vm_name: str,
    progress_callback: ProgressCallback,
    planned_name: str,
) -> tuple[str, dict[str, str | None]]:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    try:
        snapshot_name = node.create_backup_snapshot(vm_name, snapshot_name=planned_name)
    except QuiesceFailedError as exc:
        if str(parameters.get("on_quiesce_failure") or "fail") != "crash_consistent":
            raise VCenterBackupError(str(exc)) from exc
        message = (
            f"VMware Tools could not quiesce VM {vm_name}{': ' + exc.reason.rstrip(' .') if exc.reason else ''}. "
            "The job is set to take a crash-consistent backup when quiescing fails, so this backup is crash-consistent."
        )
        logger.warning("%s (task %s)", message, task.get("id"))
        _emit_progress(
            progress_callback,
            "snapshot",
            15,
            message,
            worker_mode="vcenter-abr-vmdk-tool",
            vm_name=vm_name,
            warning={"code": "quiesce_failed", "message": message, "vm_name": vm_name},
        )
        snapshot_name = node.create_backup_snapshot(vm_name, quiesce=False, snapshot_name=planned_name)
        return snapshot_name, {"consistency": "crash_consistent", "consistency_reason": "quiesce_failed"}
    try:
        state = node.snapshot_consistency(vm_name, snapshot_name)
    except Exception:
        logger.warning("Could not read whether the snapshot of VM %s was quiesced", vm_name, exc_info=True)
        return snapshot_name, {"consistency": None, "consistency_reason": None}
    if state.get("consistency") != "crash_consistent":
        return snapshot_name, {"consistency": state.get("consistency"), "consistency_reason": None}
    if state.get("power_state") == "poweredOff":
        message = f"VM {vm_name} is powered off: nothing runs in it to quiesce, so the backup is consistent"
        logger.info("%s (task %s)", message, task.get("id"))
        try:
            _emit_progress(progress_callback, "snapshot", 15, message, worker_mode="vcenter-abr-vmdk-tool", vm_name=vm_name)
        except TaskStopRequested:
            pass
        return snapshot_name, {"consistency": "crash_consistent", "consistency_reason": "vm_not_running"}
    reason, cause = _CRASH_CONSISTENT_CAUSES.get(
        str(state.get("tools_status") or ""), ("not_quiesced", "VMware Tools did not quiesce the guest")
    )
    message = f"{cause} in VM {vm_name}: the backup is crash-consistent"
    logger.warning("%s (task %s)", message, task.get("id"))
    try:
        _emit_progress(
            progress_callback,
            "snapshot",
            15,
            message,
            worker_mode="vcenter-abr-vmdk-tool",
            vm_name=vm_name,
            warning={"code": "crash_consistent", "message": message, "vm_name": vm_name},
        )
    except TaskStopRequested:
        pass
    return snapshot_name, {"consistency": "crash_consistent", "consistency_reason": reason}


def stop_check_for(task_id: str) -> Callable[[], None]:
    """What a VCenterNode asks while it waits for vCenter on behalf of this session."""

    def check() -> None:
        if cancel_requested(task_id):
            raise TaskStopRequested("Session stop requested")

    return check


def _lock_session(
    repository: dict[str, Any], task_root: Path, progress_callback: ProgressCallback, vm_name: str
) -> tuple[dict[str, Any] | None, bool]:
    state = session_lock.lock_task_session(repository, task_root)
    warning = session_lock.lock_warning(state)
    message = warning or session_lock.lock_message(state)
    if not message:
        return state, False
    extra: dict[str, object] = {}
    if warning:
        logger.warning("%s", warning)
        extra = {"log_level": "warn", "warning": {"code": "session_lock_failed", "message": warning, "vm_name": vm_name}}
    try:
        _emit_progress(progress_callback, "finalize", 91, message, worker_mode="vcenter-abr-vmdk-tool", **extra)
    except TaskStopRequested:
        return state, True
    return state, False


def _record_backup_snapshot(
    progress_callback: ProgressCallback,
    vm_name: str,
    snapshot_name: str | None,
    vm_moref: str = "",
) -> None:
    if progress_callback is None:
        return
    payload: dict[str, object] = {
        "updated_at": utc_now(),
        "log_entry": False,
        "backup_snapshot": (
            {"vm_name": vm_name, "name": snapshot_name, **({"vm_moref": vm_moref} if vm_moref else {})} if snapshot_name else None
        ),
    }
    try:
        progress_callback(payload)
    except TaskStopRequested:
        pass


def _record_access_lock(
    progress_callback: ProgressCallback,
    vm_name: str,
    vm_moref: str | None,
    **details: Any,
) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback(
            {
                "updated_at": utc_now(),
                "log_entry": False,
                "access_lock": {"vm_name": vm_name, "vm_moref": vm_moref, **details} if vm_moref else None,
            }
        )
    except TaskStopRequested:
        pass


def _report_access_lock(progress_callback: ProgressCallback, message: str, **extra: Any) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback(
            {
                "stage": "cleanup",
                "message": message,
                "updated_at": utc_now(),
                "worker_mode": "vcenter-abr-vmdk-tool",
                **extra,
            }
        )
    except TaskStopRequested:
        pass


def _endpoint_name(service_type: str) -> str:
    return "ESXi host" if service_type == "HostAgent" else "vCenter"


def _access_lock_not_released(
    task: dict[str, Any],
    progress_callback: ProgressCallback,
    vm_name: str,
    vm_moref: str,
    exc: BaseException,
    endpoint: str = "vCenter",
) -> None:
    from ...services.backup_catalog import access_lock_failure_reason

    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or "")) or {}
    host = str((hypervisor.get("metadata") or {}).get("host") or "")
    message = (
        f"Could not lift the block on relocating VM {vm_name} that the data mover set for this backup, "
        f"so Storage vMotion and DRS cannot move the VM yet: {access_lock_failure_reason(host, exc, endpoint)}. "
        "The server keeps retrying."
    )
    logger.warning("%s (task %s)", message, task.get("id"))
    _report_access_lock(progress_callback, message, warning={"message": message, "vm_name": vm_name})
    _record_access_lock(progress_callback, vm_name, vm_moref, retry_noted=True, endpoint=endpoint)


def _consolidate_disks(
    node: Any,
    task: dict[str, Any],
    progress_callback: ProgressCallback,
    vm_name: str,
) -> None:
    try:
        consolidated = node.consolidate_disks(vm_name)
    except Exception as exc:
        message = (
            f"VM {vm_name} needs disk consolidation, which failed after the backup snapshot was removed: {exc}. "
            "Consolidate it in vSphere (Snapshots > Consolidate); until then it runs on delta disks."
        )
        logger.warning("%s (task %s)", message, task.get("id"))
        _report_access_lock(
            progress_callback,
            message,
            warning={"code": "consolidation_needed", "message": message, "vm_name": vm_name},
        )
        return
    if consolidated:
        _report_access_lock(
            progress_callback,
            f"Consolidated the disks of VM {vm_name}, which removing the backup snapshot left on delta disks",
        )


def _release_access_lock(
    node: Any,
    task: dict[str, Any],
    progress_callback: ProgressCallback,
    vm_name: str,
    vm_moref: str,
    endpoint: str = "vCenter",
) -> None:
    from ...services.backup_catalog import vm_in_use_by_another_task

    task_id = str(task.get("id") or "")
    if vm_in_use_by_another_task(str(task.get("hypervisor_id") or ""), vm_name, exclude_task_id=task_id):
        logger.info(
            "Leaving the relocation block on VM %s to the session that is still working on it (task %s).",
            vm_name,
            task_id,
        )
        return
    try:
        lifted = node.release_access_lock(vm_name, vm_moref or None)
    except Exception as exc:
        _access_lock_not_released(task, progress_callback, vm_name, vm_moref, exc, endpoint)
        return
    if lifted:
        _report_access_lock(
            progress_callback,
            f"Lifted the block on relocating VM {vm_name} that the data mover left in place when the disk "
            "transfer ended",
        )
    _record_access_lock(progress_callback, vm_name, None)


def _remove_stranded_backup_snapshots(
    node: Any,
    task: dict[str, Any],
    vm_name: str,
    vm_moref: str,
    progress_callback: ProgressCallback,
) -> None:
    from ...services.backup_catalog import forget_task_backup_snapshot, stranded_backup_snapshots

    try:
        pending = stranded_backup_snapshots(
            str(task.get("hypervisor_id") or ""),
            vm_name,
            exclude_task_id=str(task.get("id") or ""),
            vm_moref=vm_moref,
        )
    except Exception:
        logger.exception("Could not look up snapshots left by interrupted backups of VM %s", vm_name)
        return
    for task_id, snapshot_name in pending:
        _emit_progress(
            progress_callback,
            "snapshot",
            12,
            f"Removing snapshot {snapshot_name} left behind by an interrupted backup",
            worker_mode="vcenter-abr-vmdk-tool",
        )
        try:
            node.remove_snapshot(vm_name, snapshot_name)
        except Exception as exc:
            logger.warning(
                "Could not remove the snapshot %s that interrupted task %s left on VM %s: %s",
                snapshot_name,
                task_id,
                vm_name,
                exc,
            )
            continue
        _consolidate_disks(node, task, progress_callback, vm_name)
        forget_task_backup_snapshot(task_id)
        logger.info(
            "Removed the snapshot %s that interrupted task %s left on VM %s.",
            snapshot_name,
            task_id,
            vm_name,
        )


def _disk_tool_progress_reporter(
    progress_callback: ProgressCallback,
    *,
    base_progress: int,
    progress_span: int,
    message_prefix: str,
    base_read_bytes: int = 0,
    disk_total_bytes: int | Callable[[], int] = 0,
    measure_read: Callable[[], int] | None = None,
    measure_transferred: Callable[[], int] | None = None,
    base_sent_bytes: int = 0,
    disk_sent_bytes: int = 0,
    worker_mode: str = "vcenter-abr-vmdk-tool",
) -> Callable[[int, int], None]:
    """Relay the mover's own per-disk progress, with live byte counters.

    The console derives its transfer rate by diffing consecutive byte counts, so
    it can only show a rate as often as those counts move. Reporting bytes only
    once a whole disk finished meant a single-disk backup published exactly two
    samples -- 0 and the total -- and the UI's Guest Read Rate / Throughput sat
    at "-" for the entire run, then spiked once at the end.

    So convert the tool's percent into a byte count on every progress line
    (~1/s): ``base_read_bytes`` is what earlier disks already read, and
    ``disk_total_bytes`` what this disk reads in all, making processed_bytes a
    genuine interpolation of guest bytes read rather than a step function. It
    is a callable where only the tool itself can tell, once it runs.
    ``measure_read`` replaces that for a full backup, whose percent also runs
    over the empty blocks the tool reads and leaves out.
    ``measure_transferred`` re-measures what has actually landed in the
    repository, which is a real observation, not an estimate. A restore has no
    such local directory to stat -- it writes straight to a datastore over the
    wire -- so it interpolates the sent side too, via ``base_sent_bytes`` /
    ``disk_sent_bytes``. Measurement wins where it is available.
    """
    def _report(percent: int, block_index: int) -> None:
        mapped = min(base_progress + int(percent * progress_span / 100), base_progress + progress_span)
        counters: dict[str, object] = {}
        total_bytes = disk_total_bytes() if callable(disk_total_bytes) else disk_total_bytes
        if measure_read is not None:
            counters["processed_bytes"] = base_read_bytes + measure_read()
        elif total_bytes > 0:
            bounded = min(max(percent, 0), 100)
            counters["processed_bytes"] = base_read_bytes + int(total_bytes * bounded / 100)
        if measure_transferred is not None:
            try:
                counters["transferred_bytes"] = measure_transferred()
            except OSError:
                # A best-effort size probe; a read error just means this tick
                # carries no transferred figure, never a failed backup.
                pass
        elif disk_sent_bytes > 0:
            bounded = min(max(percent, 0), 100)
            counters["transferred_bytes"] = base_sent_bytes + int(disk_sent_bytes * bounded / 100)
        _emit_progress(
            progress_callback,
            "transfer",
            mapped,
            f"{message_prefix}: {percent}%",
            worker_mode=worker_mode,
            tool_block_index=block_index,
            log_entry=False,
            **counters,
        )

    return _report


def _get_hypervisor(task: dict[str, Any]) -> dict[str, Any]:
    hypervisor_id = str(task.get("hypervisor_id", ""))
    hypervisor = HYPERVISORS.get(hypervisor_id)
    if not hypervisor:
        raise VCenterBackupError(f"Hypervisor not found: {hypervisor_id}")
    if hypervisor.get("kind") != "vcenter":
        raise VCenterBackupError(
            f"Real VMware backup is only supported for vCenter hypervisors, got {hypervisor.get('kind')!r}"
        )
    return hypervisor


def _get_resource(task: dict[str, Any]) -> dict[str, Any]:
    hypervisor_id = str(task.get("hypervisor_id", ""))
    resource_type = str(task.get("resource_type", ""))
    resource_external_id = str(task.get("resource_external_id", ""))
    resource = RESOURCES_BY_HV.get(hypervisor_id, {}).get((resource_type, resource_external_id))
    if not resource:
        raise VCenterBackupError(
            f"{resource_type} {resource_external_id} is no longer in the inventory of this "
            "hypervisor, so it cannot be read from the source side. Run inventory rescan if the "
            "object is still there; if it has been deleted, this operation needs the object itself "
            "and cannot proceed"
        )
    return resource


def _get_vm_resource(hypervisor_id: str, vm_id: str) -> dict[str, Any]:
    resource = RESOURCES_BY_HV.get(hypervisor_id, {}).get(("virtual_machine", vm_id))
    if not resource:
        raise VCenterBackupError(
            f"Virtual machine {vm_id} is no longer in the inventory of this hypervisor. Run "
            "inventory rescan if it is still there; a disk-level restore rebuilds one disk of an "
            "existing machine and cannot proceed without it"
        )
    return resource


def _get_discovered_vm_disks(hypervisor_id: str, vm_id: str) -> list[dict[str, Any]]:
    resources = RESOURCES_BY_HV.get(hypervisor_id, {}).values()
    disks: list[dict[str, Any]] = []
    for resource in resources:
        if resource.get("resource_type") != "disk":
            continue
        payload = resource.get("payload", {})
        if not isinstance(payload, dict):
            continue
        if str(payload.get("vm_id", "")) != vm_id:
            continue
        disks.append(resource)
    disks.sort(key=lambda item: str(item.get("external_id", "")))
    return disks


def _resolve_backup_target(
    task: dict[str, Any],
) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    hypervisor_id = str(task["hypervisor_id"])
    resource = _get_resource(task)
    resource_type = str(resource.get("resource_type"))
    payload = resource.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}

    if resource_type == "virtual_machine":
        return resource, str(resource["name"]), []

    if resource_type == "disk":
        vm_id = str(payload.get("vm_id", ""))
        if not vm_id:
            raise VCenterBackupError("Disk resource is missing payload.vm_id")
        vm_resource = _get_vm_resource(hypervisor_id, vm_id)
        datastore_path = payload.get("datastore_path")
        if not datastore_path:
            raise VCenterBackupError("Disk resource is missing payload.datastore_path")
        return vm_resource, str(vm_resource["name"]), [resource]

    raise VCenterBackupError(
        f"Real VMware backup is not supported for resource type {resource_type!r}"
    )


def _build_disk_destination(
    destination_root: Path,
    vm_name: str,
    disk: dict[str, Any],
    index: int,
) -> Path:
    payload = disk.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    datastore_path = str(payload.get("datastore_path") or "")
    disk_name = Path(datastore_path).name if datastore_path else str(disk.get("name") or f"disk-{index}")
    base_name = _sanitize_name(Path(disk_name).stem or f"disk-{index}")
    return destination_root / f"{index:02d}-{base_name}.vmdk"


def _normalize_change_id_for_disk_tool(change_id: str) -> str:
    """Convert pyVmomi's space-separated CBT UUID bytes to the utility format."""
    normalized_ids: list[str] = []
    for value in str(change_id).split(","):
        value = value.strip()
        if not value:
            continue
        prefix, separator, suffix = value.partition("/")
        if any(char.isspace() for char in prefix):
            prefix = re.sub(r"\s+", ":", prefix.strip())
        normalized_ids.append(f"{prefix}{separator}{suffix}" if separator else prefix)
    return ",".join(normalized_ids)


def _resolve_utility_change_id_format(parameters: dict[str, Any]) -> str:
    raw_value = parameters.get("utility_change_id_format", "auto")
    value = str(raw_value).strip().lower()
    if value in {"auto", "raw", "colon"}:
        return value
    raise VCenterBackupError("parameters.utility_change_id_format must be one of: auto, raw, colon")


def _format_utility_change_id(change_id: str, *, service_type: str, format_mode: str) -> str:
    if format_mode == "raw":
        return change_id
    if format_mode == "colon":
        return _normalize_change_id_for_disk_tool(change_id)
    return change_id


def _redact_command_for_logging(command: list[str]) -> list[str]:
    return redact_disk_tool_command(command)


# VDDK's VixDiskLib_OpenEx sometimes rejects the very first open of a disk
# covered by a snapshot that vCenter/hostd has only just finished creating --
# NBD access for the new delta isn't always registered yet by the time our
# command runs a couple of seconds later (most visible on a VM whose disk was
# just created, e.g. right after a restore). A short, bounded retry clears
# this transient race without masking a genuinely persistent permission
# problem, which keeps failing past the retry budget below.
_TRANSIENT_DISK_ACCESS_RETRIES = 2
_TRANSIENT_DISK_ACCESS_RETRY_DELAY_SECONDS = 4.0
_OPEN_CONNECTION_LOST = re.compile(
    r"failed to open disk .*: (?:" + "|".join(re.escape(text) for text in CONNECTION_FAILURES["VIX_E_HOST_TCP_CONN_LOST"]) + ")",
    re.IGNORECASE,
)
_OPEN_CONNECTION_RETRIES = 2
_OPEN_CONNECTION_RETRY_SECONDS = 2.0


def _is_transient_disk_access_error(output: str) -> bool:
    lowered = output.lower()
    return "access rights" in lowered or "file_access_error" in lowered


def _backup_still_stored(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
) -> bool:
    try:
        read_storage_backup_info(repository, abr_path, backup_name, timeout=60)
    except StorageToolError:
        return False
    return True


def _discard_task_backups(
    repository: dict[str, Any] | None,
    abr_path: str | None,
    backup_names: list[str],
    task_root: Path,
    below: Path | None = None,
) -> list[str]:
    stranded: list[str] = []
    if isinstance(repository, dict):
        for backup_name in dict.fromkeys(name for name in backup_names if name):
            try:
                remove_disk_tool_backup(repository, abr_path, backup_name, timeout=120)
            except StorageToolError:
                if _backup_still_stored(repository, abr_path, backup_name):
                    stranded.append(backup_name)
    shutil.rmtree(task_root, ignore_errors=True)
    if below is not None:
        remove_empty_parents(task_root.parent, below=below)
    if stranded:
        logger.error(
            "Backup left %d disk image(s) behind in %s: %s. Object Lock keeps them until their "
            "retention expires; remove them once it does.",
            len(stranded),
            abr_path or task_root,
            ", ".join(stranded),
        )
    return stranded


def _stop_message(stranded: list[str], abr_path: str | None, task_root: Path) -> str:
    if not stranded:
        return "Session stop requested"
    return (
        f"Session stop requested. Object Lock kept {len(stranded)} unreferenced backup(s) in "
        f"{abr_path or task_root}: {', '.join(stranded)}. They belong to no restore point and "
        "can only be removed once their retention expires."
    )


def bound_parent_point(parameters: dict[str, Any]) -> dict[str, Any] | None:
    point_id = str(parameters.get("parent_point_id") or "")
    point = BACKUPS.get(point_id) if point_id else None
    return point if isinstance(point, dict) else None


def session_chain_folder(session: Path, job_id: Any) -> Path | None:
    chain = session.parent
    if not chain.name:
        return None
    job_folder = safe_path_component(job_id, fallback="job") if job_id else ""
    if job_folder and chain.parent.name == job_folder:
        return Path(job_folder) / chain.name
    return Path(chain.name)


def _point_chain_folder(point: dict[str, Any]) -> Path | None:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    # The session folder relative to the repository, else the absolute one a record outside it keeps
    session = str(artifact.get("session") or artifact.get("backup_root") or "").strip()
    manifest_path = str(artifact.get("manifest_path") or "").strip()
    if not session and manifest_path:
        session = str(Path(manifest_path).parent)
    if not session:
        return None
    return session_chain_folder(Path(session), point.get("job_id"))


def _chain_folder(
    task: dict[str, Any], vm_name: str, vm_external_id: str | None, parent: dict[str, Any] | None
) -> Path:
    folder = _point_chain_folder(parent) if parent is not None else None
    if folder is not None:
        return folder
    if task.get("job_id"):
        return Path(safe_path_component(task.get("job_id"), fallback="job")) / safe_path_component(
            vm_external_id or vm_name, fallback="vm"
        )
    return Path(safe_path_component(vm_name, fallback="vm"))


def chain_layout(task: dict[str, Any], task_root: Path) -> str:
    job_id = task.get("job_id")
    if job_id and task_root.parent.parent.name == safe_path_component(job_id, fallback="job"):
        return STORAGE_LAYOUT_BY_ID
    return STORAGE_LAYOUT_BY_NAME


def _resolve_backup_storage_layout(
    *,
    task: dict[str, Any],
    vm_name: str,
    parameters: dict[str, Any],
    repository: dict[str, Any] | None,
    vm_external_id: str | None = None,
    parent: dict[str, Any] | None = None,
    chain: Path | None = None,
) -> tuple[Path, Path, str | None]:
    configured_destination = parameters.get("destination_dir") or parameters.get("backup_root")
    ensure_share_mounted(repository)

    if is_s3_repository(repository):
        if configured_destination:
            destination_root = Path(str(configured_destination)).expanduser().resolve()
        else:
            destination_root = repository_cache_root(_default_backup_root(), repository).resolve()
        chain_folder = chain or _chain_folder(task, vm_name, vm_external_id, parent)
        task_root = destination_root / chain_folder / str(task["id"])
        abr_path = join_s3_prefix(
            extract_s3_config(repository).get("prefix"),
            *chain_folder.parts,
            str(task["id"]),
        )
        return destination_root, task_root, abr_path

    if configured_destination:
        destination_root = Path(str(configured_destination)).expanduser().resolve()
    else:
        destination_root = _resolve_repository_backup_root(task) or _default_backup_root()
    chain_folder = chain or _chain_folder(task, vm_name, vm_external_id, parent)
    task_root = destination_root / chain_folder / str(task["id"])
    # Local repositories now use the .abr file backend; the abr path is the
    # per-task filesystem directory the FileBackupManager writes into, and
    # it is passed to the tool as --folder.
    return destination_root, task_root, str(task_root)


DEFAULT_COMPRESSION_LEVEL = 3
ENCRYPTION_ALGORITHM_NONE = 0
ENCRYPTION_ALGORITHM_AES_256 = 1


def _build_vddk_args(
    *,
    vmdk_path: str,
    host: str,
    port: int,
    username: str,
    password: str,
    thumbprint: str,
    vm_spec: str | None,
    snapshot_moref: str | None = None,
    transport_mode: str | None = None,
    api: str | None = None,
) -> list[str]:
    """VMDK (VDDK) options shared by every abr-vmdk-tool disk command.

    Nothing here names the VDDK bundle: the launcher script puts it on the
    library search path before the tool starts, which is the only way it can
    be selected.

    The tool rejects --host without --vm, so callers must resolve a VM spec
    before they get here.
    """
    if not vm_spec and api != SOAP:
        raise VCenterBackupError(
            f"A VM spec is required to reach {vmdk_path} on {host}; "
            "abr-vmdk-tool cannot open a remote VMDK without --vm"
        )
    args = [
        "--vmdk",
        vmdk_path,
        "--host",
        host,
        "--user",
        username,
        "--password",
        password,
        "--port",
        str(port),
        *(["--vm", vm_spec] if vm_spec else []),
    ]
    if snapshot_moref:
        args.extend(["--snapshot", snapshot_moref])
    if thumbprint:
        args.extend(["--thumbprint", thumbprint])
    args.extend(tool_api_args(api))
    if transport_mode and api != SOAP:
        args.extend(["--transport", transport_mode])
    return args


def disk_path_for_tool(api: str | None, *, snapshot_path: str, base_path: str) -> str:
    if api == SOAP and base_path:
        return base_path
    return snapshot_path


def _build_backup_command(
    *,
    tool_path: Path,
    backup_name: str,
    repository: dict[str, Any],
    abr_path: str,
    datastore_path: str,
    host: str,
    port: int,
    username: str,
    password: str,
    thumbprint: str,
    vm_moref: str | None,
    snapshot_moref: str | None,
    transport_mode: str | None,
    api: str | None = None,
    change_id: str | None = None,
    compression_level: int = DEFAULT_COMPRESSION_LEVEL,
    encryption_key: str = "",
) -> list[str]:
    """A full backup, or an incremental one when change_id is given."""
    command = [
        str(tool_path),
        "backup",
        # Ends the run with a result document carrying the byte counts and
        # compression ratio the tool measured. Progress stays plain "NN%" lines
        # ahead of it, so the live reporter is unaffected.
        "--json",
        "--name",
        backup_name,
        *disk_tool_storage_args(
            repository, abr_path=abr_path, create_folder=not is_s3_repository(repository)
        ),
        *disk_tool_immutability_args(
            repository, takes_retention_till=lambda: disk_tool_supports_retention_till(tool_path)
        ),
        "--compression",
        str(compression_level),
    ]
    if change_id:
        command.extend(["--type", "incremental", "--change-id", change_id])
    if encryption_key:
        command.extend(["--key", encryption_key])
    command.extend(
        _build_vddk_args(
            vmdk_path=datastore_path,
            host=host,
            port=port,
            username=username,
            password=password,
            thumbprint=thumbprint,
            vm_spec=vm_moref,
            snapshot_moref=snapshot_moref,
            transport_mode=transport_mode,
            api=api,
        )
    )
    return command


def _resolve_compression_level(parameters: dict[str, Any]) -> int:
    raw_value = parameters.get("compression_level")
    if raw_value in (None, ""):
        return DEFAULT_COMPRESSION_LEVEL

    try:
        compression_level = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise VCenterBackupError("parameters.compression_level must be an integer between 0 and 9") from exc
    if not 0 <= compression_level <= 9:
        raise VCenterBackupError("parameters.compression_level must be an integer between 0 and 9")
    return compression_level


def _coerce_bool_parameter(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError(f"parameters.{field} must be a boolean")


def _resolve_encryption_settings(parameters: dict[str, Any]) -> tuple[int, str]:
    enabled = _coerce_bool_parameter(parameters.get("encryption_enabled", False), field="encryption_enabled")
    if not enabled:
        return ENCRYPTION_ALGORITHM_NONE, ""

    key = str(parameters.get("encryption_key") or "").strip()
    if not key:
        raise VCenterBackupError("parameters.encryption_key is required when parameters.encryption_enabled is true")
    if is_encrypted(key):
        raise VCenterBackupError(unreadable_encryption_key_message("of this job"))
    return ENCRYPTION_ALGORITHM_AES_256, key


def _resolve_tool_timeout_seconds(parameters: dict[str, Any]) -> int:
    raw_value = parameters.get("tool_timeout_seconds")
    if raw_value in (None, ""):
        return _default_tool_timeout_seconds()

    try:
        timeout_seconds = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise VCenterBackupError("parameters.tool_timeout_seconds must be a positive integer") from exc
    if timeout_seconds <= 0:
        raise VCenterBackupError("parameters.tool_timeout_seconds must be a positive integer")
    return timeout_seconds


def _disk_timeout_seconds(base_timeout_seconds: int, capacity_gb: Any) -> int:
    """Grow a per-disk timeout to fit the disk actually being moved.

    The configured timeout is a flat wall-clock cap, so it silently encodes an
    assumption about disk size: at the shipped 900s default, anything that takes
    longer than 15 minutes is killed mid-transfer no matter how healthy it is.
    A 94GB disk over nbdssl needs well past that, and failed with "Backup tool
    timed out after 900 seconds" after moving data the whole time.

    So treat the configured value as a FLOOR and scale it by the disk's own
    capacity, using a deliberately pessimistic throughput floor
    (BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS): well under what any real transport
    sustains, so a healthy transfer of any size finishes inside the window,
    while a genuinely hung tool is still reaped rather than running forever.

    Unknown capacity falls back to the configured timeout unchanged -- guessing
    a size would be worse than the operator's explicit setting.
    """
    try:
        gb = float(capacity_gb)
    except (TypeError, ValueError):
        return base_timeout_seconds
    if gb <= 0:
        return base_timeout_seconds
    floor_mbps = max(1, env_int("BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS"))
    needed_seconds = int((gb * 1024) / floor_mbps) + _TIMEOUT_FIXED_OVERHEAD_SECONDS
    return max(base_timeout_seconds, needed_seconds)


def _shared_timeout_seconds(base_timeout_seconds: int, capacity_gb: Any) -> int:
    try:
        shared_gb = float(capacity_gb) * disk_lanes.disks_at_once()
    except (TypeError, ValueError):
        return base_timeout_seconds
    return _disk_timeout_seconds(base_timeout_seconds, shared_gb)


SOAP_INCREMENTAL_NOTE = (
    "Over the vSphere SOAP API an incremental reads through the whole disk to reach its changed blocks, so it "
    "takes about as long as a full and has the same time budget; VDDK reads only the changed blocks"
)


def tool_timeout_error(exc: subprocess.TimeoutExpired, *, failure: str, timeout_seconds: int) -> VCenterBackupError:
    output = []
    for part in (exc.stdout, exc.stderr):
        text = part.decode(errors="replace") if isinstance(part, bytes) else part
        if isinstance(text, str) and text.strip():
            output.append(text.strip())
    logger.error("%s: the backup tool timed out after %s seconds. output=%s", failure, timeout_seconds, output)
    message = (
        f"{failure}: the backup tool did not finish in {timeout_seconds} seconds and was stopped. Data kept "
        "arriving all that time, so the read is slower than this budget; raise parameters.tool_timeout_seconds "
        "(or lower BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS)"
    )
    if output:
        message = f"{message}. Tool output: {chr(10).join(output)}"
    return VCenterBackupError(message)


def disk_entry_timeout_seconds(base_timeout_seconds: int, disk: dict[str, Any]) -> int:
    capacity_gb: Any = disk.get("capacity_gb")
    if capacity_gb in (None, ""):
        try:
            capacity_gb = int(disk.get("capacity_bytes") or 0) / 1024**3
        except (TypeError, ValueError):
            capacity_gb = None
    return _disk_timeout_seconds(base_timeout_seconds, capacity_gb)


def _format_vm_spec(vm_moref: str | None, service_type: str) -> str | None:
    if not vm_moref:
        return None
    if "=" in vm_moref:
        return vm_moref
    if service_type in {"VirtualCenter", "HostAgent"}:
        return f"moref={vm_moref}"
    return None


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise VCenterBackupError(f"Backup manifest not found: {manifest_path}") from exc
    except json.JSONDecodeError as exc:
        raise VCenterBackupError(f"Backup manifest is not valid JSON: {manifest_path}") from exc
    if not isinstance(payload, dict):
        raise VCenterBackupError(f"Backup manifest must contain an object: {manifest_path}")
    return payload


def _resolve_parent_manifest(
    *,
    parameters: dict[str, Any],
    vm_name: str,
    vm_external_id: str,
    differential: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The restore point a changed-block backup continues, and its manifest as the catalog keeps it.

    A session given the manifest.json of its parent outright, as a backup started by hand from older sessions is,
    has no restore point to name.
    """
    from ...services import session_manifests

    explicit = parameters.get("parent_manifest_path")
    if explicit not in (None, ""):
        manifest_path = Path(str(explicit)).expanduser().resolve()
        return None, _load_manifest(manifest_path)

    point = bound_parent_point(parameters)
    walked: set[str] = set()
    while differential and isinstance(point, dict) and not point.get("full_backup"):
        walked.add(str(point.get("id") or ""))
        upper = str(point.get("parent_point_id") or "")
        point = BACKUPS.get(upper) if upper not in walked else None
    if not isinstance(point, dict):
        kind = "Differential" if differential else "Incremental"
        parent = "full backup" if differential else "backup"
        raise VCenterBackupError(
            f"{kind} backup of {vm_name} found no previous {parent} manifest of this job's VM in the catalog to "
            "continue from. Run a full backup of the job (abr job start --full) to start a new chain."
        )
    manifest = session_manifests.point_manifest(point)
    if not manifest or str(manifest.get("vm_external_id") or "") != vm_external_id:
        origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
        raise VCenterBackupError(
            f"Incremental backup of {vm_name} cannot read the manifest of its previous backup, restore point "
            f"{point.get('id') or '?'} (session {origin.get('task_id') or '?'}), so it has nothing of this job's own "
            "to continue from. Run a full backup of the job (abr job start --full) to start a new chain."
        )
    return point, manifest


_DIRECT_HOST_ACCESS_REFUSED = re.compile(r"not supported on remote objects", re.IGNORECASE)


def _direct_host_access_refused_message(datastore_path: str, host: str) -> str:
    return f"Disk backup failed for {datastore_path}: backups through a direct ESXi connection ({host}) are not supported yet."


_WRITE_FAILURE = re.compile(r"write error|no space left|not enough space|disk full|ENOSPC", re.IGNORECASE)
_NO_SPACE = re.compile(r"no space left|not enough space|disk full|ENOSPC", re.IGNORECASE)
_CONNECTION_LOST = re.compile(r"refused connection|connection (?:was )?(?:reset|lost|timed out)|NBD_ERR_NETWORK", re.IGNORECASE)
_TOOL_REPORTED_FAILURE = re.compile(
    r"error|fail|refused|denied|cannot|unable|not found|invalid|no space|not enough space|disk full|ENOSPC|NBD_ERR",
    re.IGNORECASE,
)
DATA_MOVER = "abr-vmdk-tool"


def _repository_free_bytes(repository: dict[str, Any] | None) -> int | None:
    if not isinstance(repository, dict) or is_s3_repository(repository):
        return None
    root = str(repository.get("path") or "").strip()
    return filesystem_free_bytes(root) if root else None


def _vm_changes_during_backup(
    host: str,
    username: str,
    password: str,
    port: int,
    verify_ssl: bool,
    vm_name: str,
    vm_moref: str,
    since: Any,
    silence: HostSilence | None = None,
) -> tuple[list[tuple[str, str, Any]], str]:
    if since is None:
        return [], "in vCenter"
    from .vcenter import VCenterNode

    try:
        with VCenterNode(host, username, password, port=port, verify_ssl=verify_ssl, silence=silence) as node:
            place = f"on ESXi host {host}" if node.get_service_type() == "HostAgent" else "in vCenter"
            return node.vm_changes_since(vm_name, vm_moref or None, since), place
    except Exception:
        logger.warning("Could not check what happened to VM %s during the failed backup", vm_name, exc_info=True)
        return [], "in vCenter"


_VM_TAKEN_AWAY = {
    "deleted",
    "removed from the inventory",
    "removed from vCenter",
    "moved to another host or datastore",
    "deleted or removed from the inventory",
}


def _vm_changes_message(
    vm_name: str, changes: list[tuple[str, str, Any]], failure: Exception, place: str = "in vCenter"
) -> str:
    def by(user: str, when: Any) -> str:
        return (f" by {user}" if user else "") + (f" at {when.strftime('%H:%M:%S')} UTC" if when is not None else "")

    users = {user for _action, user, _when in changes}
    if len(users) == 1:
        first = changes[0]
        described = ", then ".join(action for action, _user, _when in changes) + f" {place}" + by(first[1], first[2])
    else:
        described = ", then ".join(f"{action}{by(user, when)}" for action, user, when in changes) + f" {place}"
    if any(action in _VM_TAKEN_AWAY for action, _user, _when in changes):
        consequence = (
            "its disks could not be read" if str(failure).startswith("Disk backup failed") else "the backup could not finish"
        )
        return f"VM '{vm_name}' was {described} while this backup ran, so {consequence}."
    return f"VM '{vm_name}' was {described} while this backup ran. {failure}"


def _unexpected_data_mover_end(completed: Any) -> str | None:
    returncode = int(completed.returncode)
    output = (completed.stderr or completed.stdout or "").strip()
    if returncode > 0 and _TOOL_REPORTED_FAILURE.search(output):
        return None
    last_line = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
    message = f"the data mover ended unexpectedly: {describe_process_end(DATA_MOVER, returncode)}"
    if returncode == -signal.SIGKILL:
        message += f" ({OUT_OF_MEMORY_HINT})"
    return message + (f". Its last output: {last_line}" if last_line else ". It printed nothing")


def _disk_tool_failure(completed: Any, repository: dict[str, Any] | None, **context: Any) -> str:
    unexpected = _unexpected_data_mover_end(completed)
    if unexpected is not None:
        return unexpected
    output = (completed.stderr or completed.stdout or "").strip()
    return _disk_failure_message(repository, output or f"exit code {completed.returncode}", **context)


def _disk_failure_message(
    repository: dict[str, Any] | None,
    tool_error: str,
    *,
    needed_bytes: int | None,
    needed_is_disk_size: bool,
    free_before: int | None,
    data_host: str | None = None,
) -> str:
    if _CONNECTION_LOST.search(tool_error or "") or is_connection_failure(tool_error):
        detail = next(
            (line.strip()[len("Error:"):].strip() for line in reversed(tool_error.splitlines()) if line.strip().startswith("Error:")),
            tool_error.strip().splitlines()[-1].strip(),
        )
        return f"Lost the connection to {f'ESXi host {data_host}' if data_host else 'the ESXi host'} ({detail})"
    if not isinstance(repository, dict) or not _WRITE_FAILURE.search(tool_error or ""):
        return tool_error
    short_before = bool(needed_bytes) and free_before is not None and free_before < int(needed_bytes or 0)
    if not (short_before or _NO_SPACE.search(tool_error)):
        return tool_error
    from ...services.repository_mounts import share_lost_message

    lost = share_lost_message(repository)
    if lost:
        return lost
    name = str(repository.get("name") or repository.get("id") or "the destination")
    root = str(repository.get("path") or "").strip()
    label = f"repository {name!r}" + (f" at {root}" if root else "")
    if needed_bytes and free_before is not None:
        needed = (
            f"up to {describe_bytes(int(needed_bytes))} (the size of the disk)"
            if needed_is_disk_size
            else f"about {describe_bytes(int(needed_bytes))} of changed data"
        )
        amounts = f": this disk needs {needed} and {describe_bytes(free_before)} were free before it was written"
    else:
        free_now = _repository_free_bytes(repository)
        amounts = f" ({describe_bytes(free_now)} free)" if free_now is not None else ""
    return (
        f"The {label} ran out of space{amounts}. "
        "Free space in that filesystem, or point the job at another repository"
    )


def _license_refusal(exc: BaseException, esxi_host: str) -> VCenterBackupError | None:
    fault = cause_named(exc, REFUSED_BY_LICENSE)
    if fault is None:
        return None
    said = " ".join(str(getattr(fault, "msg", "") or "").split()).rstrip(".")
    return VCenterBackupError(
        f"The license of ESXi host {esxi_host} does not allow backups: a license that includes them is needed"
        + (f" (VMware says: {said})" if said else "")
    )


def _cleanup_message(exc: BaseException) -> str:
    if type(exc).__module__.startswith("pyVmomi"):
        reason = _cbt_fault_text(exc)
    else:
        reason = next((line.strip() for line in str(exc).splitlines() if line.strip()), "")
    if not reason:
        return "The backup failed; cleaning up before the session ends"
    return f"The backup failed ({reason.rstrip('.')}); cleaning up before the session ends"


_ACCESS_LOCK_WARNING = "Warning: clearing an access lock left behind by an earlier run\n"


def _disk_place(command: list[str], datastore_path: str) -> tuple[str, str]:
    host = command[command.index("--host") + 1] if "--host" in command[:-1] else ""
    return host, datastore_path.partition("]")[0].lstrip("[").strip()


def _lost_connection_at_open(completed: Any) -> bool:
    if completed.returncode == 0:
        return False
    return any(isinstance(text, str) and _OPEN_CONNECTION_LOST.search(text) for text in (completed.stderr, completed.stdout))


def _wait_unless_stopped(seconds: float, stopped: Callable[[], bool]) -> None:
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        if stopped():
            raise ProcessCancelled("cancellation requested")
        time.sleep(min(left, 0.5))


def _run_watched_disk_tool(
    command: list[str],
    *,
    data_host: str | None,
    disk_label: str,
    datastore_path: str,
    progress_callback: ProgressCallback,
    activity: str = "backing up",
    run: str = "backup",
    runner: Callable[..., Any] | None = None,
    shared_vm: disk_lanes.SharedVm | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_totals: Callable[[int, int], None] | None = None,
    **kwargs: Any,
):
    """Runs the data mover and gives up on it when no data moves for BACKUPSERVER_DATA_PATH_STALL_SECONDS."""
    limit = env_int("BACKUPSERVER_DATA_PATH_STALL_SECONDS")
    host_text = f"ESXi host {data_host}" if data_host else "the ESXi host"
    stopped = should_cancel or (lambda: False)

    def on_wait(reason: str) -> None:
        if progress_callback is not None:
            progress_callback(
                {
                    "stage": "transfer",
                    "message": f"{disk_label[:1].upper()}{disk_label[1:]} waits for its turn: {reason}",
                    "updated_at": utc_now(),
                    "worker_mode": "vcenter-abr-vmdk-tool",
                }
            )

    def on_stall(idle_seconds: float) -> None:
        if progress_callback is None:
            return
        progress_callback(
            {
                "stage": "transfer",
                "message": (
                    f"No data {'from' if run == 'backup' else 'to'} {host_text} for {int(idle_seconds)}s while "
                    f"{activity} {disk_label}; "
                    f"waiting up to {limit}s for the connection to come back"
                ),
                "updated_at": utc_now(),
                "worker_mode": "vcenter-abr-vmdk-tool",
            }
        )

    def run_tool(opened: Callable[[], None]) -> Any:
        def report(percent: int, block_index: int) -> None:
            opened()
            if on_progress is not None:
                on_progress(percent, block_index)

        def report_totals(total_bytes: int, ranges: int) -> None:
            opened()
            if on_totals is not None:
                on_totals(total_bytes, ranges)

        completed = run_disk_tool_process(
            runner or run_capped,
            command,
            stall_seconds=limit,
            on_stall=on_stall,
            should_cancel=should_cancel,
            on_progress=report,
            on_totals=report_totals,
            **kwargs,
        )
        if shared_vm is not None and isinstance(completed.stderr, str):
            completed.stderr = completed.stderr.replace(_ACCESS_LOCK_WARNING, "")
        return completed

    def run_once() -> Any:
        if shared_vm is None:
            return run_tool(lambda: None)
        with shared_vm.run(stopped) as opened:
            return run_tool(opened)

    try:
        with disk_lanes.DISK_SLOTS.taken(
            _disk_place(command, datastore_path),
            stopped,
            on_wait,
            restore=None if run == "backup" else shared_vm or object(),
        ):
            completed = run_once()
            for attempt in range(1, _OPEN_CONNECTION_RETRIES + 1):
                if not _lost_connection_at_open(completed):
                    break
                logger.warning(
                    "The connection to %s was lost while %s (%s) was opened; opening it again (%d of %d)",
                    host_text,
                    disk_label,
                    datastore_path,
                    attempt,
                    _OPEN_CONNECTION_RETRIES,
                )
                _wait_unless_stopped(_OPEN_CONNECTION_RETRY_SECONDS * attempt * random.uniform(0.5, 1.0), stopped)
                completed = run_once()
            return completed
    except DataPathStalled as exc:
        logger.error(
            "Data path to %s lost while %s %s (%s): no data for %ds; stopped the data mover. %s",
            host_text,
            activity,
            disk_label,
            datastore_path,
            int(exc.idle_seconds),
            (exc.stderr or exc.stdout or "").strip() if isinstance(exc.stderr or exc.stdout, str) else "",
        )
        if run != "backup":
            raise VCenterBackupError(
                f"No data moved for {int(exc.idle_seconds)}s while {activity} {disk_label} ({datastore_path}), so the "
                f"{run} was stopped. Check the network between the backup server and {host_text}, and the repository"
            ) from exc
        raise VCenterBackupError(
            f"Lost the connection to {host_text} while backing up {disk_label} ({datastore_path}): no data "
            f"reached the backup server for {int(exc.idle_seconds)}s, so the backup was stopped. Check the "
            "network between the backup server and the host"
        ) from exc


def _is_cbt_invalid_fault(exc: BaseException) -> bool:
    if getattr(exc, "invalidProperty", None) == "changeId":
        return True
    for message in getattr(exc, "faultMessage", None) or []:
        key = str(getattr(message, "key", "") or "").lower()

        if "cbt" in key:
            return True
        
    return False


def _refused_change_id(stdout: str | None) -> str | None:
    try:
        document = parse_disk_tool_json(stdout or "")
    except StorageToolError:
        return None
    if document.get("error_code") != "change_id_refused":
        return None
    return str(document.get("error") or "").strip() or "vCenter refused the change ID"


def _cbt_fault_text(exc: BaseException) -> str:
    for message in getattr(exc, "faultMessage", None) or []:
        text = str(getattr(message, "message", "") or "").strip()
        if text:
            return text
    return str(getattr(exc, "msg", "") or "").strip() or type(exc).__name__


def _resolve_parent_disk_entry(
    parent_manifest: dict[str, Any],
    *,
    datastore_path: str,
    uuid: str,
    index: int,
) -> dict[str, Any] | None:
    disks = parent_manifest.get("disks")
    if not isinstance(disks, list):
        raise VCenterBackupError("Parent backup manifest is missing the disks list")

    if uuid:
        for entry in disks:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("uuid") or "") == uuid:
                return entry

    if datastore_path:
        for entry in disks:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("datastore_path") or "") == datastore_path:
                return entry

    for entry in disks:
        if not isinstance(entry, dict):
            continue
        if int(entry.get("index") or 0) == index:
            return entry

    return None


def _disk_size(payload: dict[str, Any], disk: dict[str, Any]) -> dict[str, Any]:
    """The size fields of a disk to back up, from its payload, else from the disk entry itself."""
    size = {"capacity_gb": payload.get("capacity_gb") or disk.get("capacity_gb")}
    exact = payload.get("capacity_bytes") or disk.get("capacity_bytes")
    if exact:
        size["capacity_bytes"] = exact
    return size


def _vm_config_changed_since_parent(
    disks: list[dict[str, Any]], parent_manifest: dict[str, Any]
) -> tuple[bool, str]:
    parent_disks = parent_manifest.get("disks")
    if not isinstance(parent_disks, list):
        return False, ""

    for index, disk in enumerate(disks, start=1):
        payload = disk.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        datastore_path = str(payload.get("datastore_path") or disk.get("datastore_path") or "")
        uuid = str(payload.get("uuid") or disk.get("uuid") or "")
        try:
            parent_disk = _resolve_parent_disk_entry(
                parent_manifest, datastore_path=datastore_path, uuid=uuid, index=index
            )
        except VCenterBackupError:
            return False, ""
        if parent_disk is None:
            return True, f"disk {datastore_path or uuid or index} was added to the VM since the parent backup"

        current_size = _disk_size(payload, disk)
        if not same_capacity(parent_disk, current_size):
            return (
                True,
                f"disk {datastore_path or uuid or index} capacity changed from "
                f"{capacity_text(parent_disk)} to {capacity_text(current_size)} since the parent backup",
            )

    return False, ""


def _disks_without_cbt_baseline(
    node: Any,
    vm_name: str,
    snapshot_name: str,
    disks: list[dict[str, Any]],
    parent_manifest: dict[str, Any],
    change_entries: tuple[dict[str, Any], dict[str, Any], dict[int, Any]],
) -> list[str]:
    change_id_by_uuid, change_id_by_datastore_path, change_id_by_index = change_entries
    problems: list[str] = []
    for index, disk in enumerate(disks, start=1):
        payload = disk.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        datastore_path = str(payload.get("datastore_path") or disk.get("datastore_path") or "")
        uuid = str(payload.get("uuid") or disk.get("uuid") or "")
        label = datastore_path or uuid or str(index)

        parent_disk = _resolve_parent_disk_entry(parent_manifest, datastore_path=datastore_path, uuid=uuid, index=index)
        if parent_disk is None:
            problems.append(f"disk {label} is not in the parent backup")
            continue
        parent_change_id = str(parent_disk.get("change_id") or parent_disk.get("next_change_id") or "")
        if not parent_change_id:
            problems.append(f"the parent backup records no CBT change ID for disk {label}")
            continue

        change_entry = (
            change_id_by_uuid.get(uuid)
            or change_id_by_datastore_path.get(datastore_path)
            or change_id_by_index.get(index)
        )
        disk_key = int(change_entry.get("key") or 0) if change_entry is not None else 0
        if not disk_key:
            problems.append(f"the snapshot does not report disk {label}")
            continue

        try:
            node.check_change_id(vm_name, snapshot_name, disk_key, parent_change_id)
        except Exception as exc:
            if not _is_cbt_invalid_fault(exc):
                raise
            problems.append(f"CBT cannot tell what changed on disk {label} since the parent backup ({_cbt_fault_text(exc)})")

    return problems


def _resolve_incremental_flag(parameters: dict[str, Any]) -> bool:
    value = parameters.get("incremental", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError("parameters.incremental must be a boolean")


def _resolve_differential_flag(parameters: dict[str, Any]) -> bool:
    value = parameters.get("differential", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError("parameters.differential must be a boolean")


def _resolve_query_changed_areas_only_flag(parameters: dict[str, Any]) -> bool:
    value = parameters.get("query_changed_areas_only", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError("parameters.query_changed_areas_only must be a boolean")


def _resolve_incremental_fallback_full_flag(parameters: dict[str, Any]) -> bool:
    value = parameters.get("incremental_fallback_full", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError("parameters.incremental_fallback_full must be a boolean")


def _resolve_incremental_fallback_metadata_flag(parameters: dict[str, Any]) -> bool:
    value = parameters.get("incremental_fallback_metadata", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    raise VCenterBackupError("parameters.incremental_fallback_metadata must be a boolean")


def _is_missing_parent_manifest_error(message: str) -> bool:
    normalized = message.strip().lower()
    return "previous" in normalized and "manifest" in normalized


_INDEPENDENT_DISK_REASON = (
    "independent disks are not part of a VM snapshot, so they cannot be backed up in a consistent state"
)


def _split_independent_disks(
    disks: list[dict[str, Any]],
    live_by_uuid: dict[str, dict[str, Any]],
    live_by_path: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    kept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for disk in disks:
        payload = disk.get("payload") if isinstance(disk.get("payload"), dict) else {}
        uuid = str(payload.get("uuid") or "")
        datastore_path = str(payload.get("datastore_path") or "")
        live_disk = (
            (live_by_uuid.get(uuid) if uuid else None)
            or (live_by_path.get(datastore_path) if datastore_path else None)
            or {}
        )
        disk_mode = str(live_disk.get("disk_mode") or "")
        if not disk_mode.startswith("independent"):
            kept.append(disk)
            continue
        skipped.append(
            {
                "disk_label": str(live_disk.get("disk_label") or disk.get("name") or "disk"),
                "datastore_path": datastore_path or str(live_disk.get("datastore_path") or ""),
                "uuid": uuid or live_disk.get("uuid"),
                "capacity_gb": live_disk.get("capacity_gb"),
                "capacity_bytes": live_disk.get("capacity_bytes"),
                "disk_mode": disk_mode,
                "reason": _INDEPENDENT_DISK_REASON,
            }
        )
    return kept, skipped


def _skipped_disk_message(vm_name: str, skipped_disk: dict[str, Any]) -> str:
    return (
        f"Skipped disk {skipped_disk['datastore_path']} of {vm_name}: it is in "
        f"{skipped_disk['disk_mode']} mode, and {_INDEPENDENT_DISK_REASON}. The other disks are "
        "backed up and this restore point does not contain this disk. To back it up, switch the "
        "disk to dependent mode in the VM settings."
    )


def _all_disks_independent_message(vm_name: str, skipped_disks: list[dict[str, Any]]) -> str:
    paths = ", ".join(f"{disk['datastore_path']} ({disk['disk_mode']})" for disk in skipped_disks)
    return (
        f"Cannot back up {vm_name}: every disk of this VM is independent: {paths}. "
        f"{_INDEPENDENT_DISK_REASON[0].upper()}{_INDEPENDENT_DISK_REASON[1:]}. To back the VM up, "
        "switch its disks to dependent mode in the VM settings."
    )


class _RestartAsFull(Exception):
    pass


def run_vcenter_backup(
    task: dict[str, Any],
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    start_time = time.time()
    progress_callback = _forward_only(progress_callback)

    try:
        from .vcenter import VCenterNode
    except ModuleNotFoundError as exc:
        logger.error("Missing dependency: %s. Please install required packages.", exc)
        if exc.name in {"pyVim", "pyVmomi"}:
            raise VCenterBackupError(
                "vCenter backup support requires pyVmomi/pyVim to be installed"
            ) from exc
        raise

    hypervisor = _get_hypervisor(task)
    vm_resource, vm_name, requested_disks = _resolve_backup_target(task)
    vm_id = str(vm_resource.get("external_id", ""))
    vm_identity = recorded_identity(vm_resource)
    logger.info(
        "Starting vCenter backup task %s for VM %s (hypervisor=%s)",
        task.get("id"),
        vm_name,
        task.get("hypervisor_id"),
    )
    parameters = task.get("parameters", {})
    if not isinstance(parameters, dict):
        parameters = {}

    metadata = hypervisor.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    credentials = metadata.get("credentials", {})
    if not isinstance(credentials, dict):
        credentials = {}

    host = str(metadata.get("host") or "")
    port = int(metadata.get("port", 443))
    verify_ssl = bool(metadata.get("verify_ssl", False))
    username = str(credentials.get("username") or "")
    password = str(credentials.get("password") or "")
    if not host or not username or not password:
        raise VCenterBackupError("Saved vCenter registration is missing host or credentials")

    repository = _resolve_repository(task)
    repository_type = str(repository.get("type") or "").strip().lower() if isinstance(repository, dict) else ""
    transport_mode_value = parameters.get("transport_mode")
    if transport_mode_value is None or transport_mode_value == "":
        transport_mode = "nbdssl"
    else:
        requested_transport_mode = str(transport_mode_value).strip()
        transport_mode = None if requested_transport_mode.lower() in {"auto", "none", "omit"} else requested_transport_mode
    vsphere_transport = str(parameters.get("vsphere_transport") or VDDK)
    # Every abr-vmdk-tool that reads a disk gets exactly one of ABR_VMDK_TOOL_VDDK_LIB and ABR_VMDK_TOOL_VDDK_DIR
    # (or neither over SOAP), as the session recorded them when it was created.
    tool_env = tool_environment(parameters)
    tool_timeout_seconds = _resolve_tool_timeout_seconds(parameters)
    # Live "transferred" probe for the per-disk progress reporter. Only a local
    # repository has a directory whose size IS what has landed so far; an S3
    # repository streams straight to the bucket, leaving nothing local to
    # measure, so it reports no live transferred figure rather than a wrong one
    # (the same condition guards the post-disk measurement below).
    measure_transferred: Callable[[], int] | None = (
        None if repository_type == "s3" else lambda: _data_files_bytes(task_root)
    )

    def measure_found(backup_name: str) -> Callable[[], int] | None:
        if repository_type == "s3":
            return None
        return lambda: _data_found_floor(task_root / f"{backup_name}{DATA_FILE_SUFFIX}")

    compression_level = _resolve_compression_level(parameters)
    encryption_algorithm, encryption_key = _resolve_encryption_settings(parameters)
    incremental = _resolve_incremental_flag(parameters)
    differential = _resolve_differential_flag(parameters)
    resolved_job_backup_mode = resolve_job_backup_mode(task, parameters)
    encryption_rotated = encryption_changed_since_last_backup(task, parameters)
    if resolved_job_backup_mode is not None and not differential:
        incremental = resolved_job_backup_mode == "incremental"
    changed_block_backup = incremental or differential
    query_changed_areas_only = _resolve_query_changed_areas_only_flag(parameters)
    incremental_fallback_full = _resolve_incremental_fallback_full_flag(parameters)
    incremental_fallback_metadata = _resolve_incremental_fallback_metadata_flag(parameters)
    utility_change_id_format = _resolve_utility_change_id_format(parameters)
    if incremental and differential:
        raise VCenterBackupError("parameters.incremental and parameters.differential cannot both be true")
    if query_changed_areas_only and not changed_block_backup:
        raise VCenterBackupError(
            "parameters.query_changed_areas_only requires parameters.incremental=true or parameters.differential=true"
        )
    if incremental_fallback_full and not changed_block_backup:
        raise VCenterBackupError(
            "parameters.incremental_fallback_full requires parameters.incremental=true or parameters.differential=true"
        )
    if incremental_fallback_full and query_changed_areas_only:
        raise VCenterBackupError("parameters.incremental_fallback_full cannot be combined with parameters.query_changed_areas_only")
    if incremental_fallback_metadata and not changed_block_backup:
        raise VCenterBackupError(
            "parameters.incremental_fallback_metadata requires parameters.incremental=true or parameters.differential=true"
        )
    if incremental_fallback_metadata and query_changed_areas_only:
        raise VCenterBackupError("parameters.incremental_fallback_metadata cannot be combined with parameters.query_changed_areas_only")

    destination_root, task_root, repository_abr_path = _resolve_backup_storage_layout(
        task=task,
        vm_name=vm_name,
        parameters=parameters,
        repository=repository,
        vm_external_id=vm_id,
        parent=bound_parent_point(parameters) if changed_block_backup else None,
    )
    storage_layout = chain_layout(task, task_root)
    ensure_private_directory(task_root)
    # Every repository now uses the .abr format. When no repository record is
    # configured, treat it as a local-file repo rooted at the task directory so
    # the abr command builders have a concrete context to work with.
    if repository is None:
        repository = {"type": "local", "id": ""}
        repository_type = "local"

    tool_path = Path(str(parameters.get("tool_path") or _default_tool_path())).expanduser()
    logger.debug(
        "Backup tool path=%s host=%s port=%s verify_ssl=%s",
        tool_path,
        host,
        port,
        verify_ssl,
    )
    if not query_changed_areas_only and not tool_path.exists():
        raise VCenterBackupError(f"Backup tool not found: {tool_path}")
    if not query_changed_areas_only:
        transport_issue = transport_problem(vsphere_transport, tool_path, library=parameters_library(parameters))
        if transport_issue:
            raise VCenterBackupError(transport_issue)
        logger.info(
            "Backup of %s (task %s) reads its disks over %s; abr-vmdk-tool gets %s",
            vm_name,
            task.get("id"),
            vsphere_transport,
            describe_tool_environment(parameters),
        )

    logger.info(
        "Preparing VMware backup for VM %s (task=%s) using destination %s",
        vm_name,
        task.get("id"),
        task_root,
    )
    _emit_progress(
        progress_callback,
        "prepare",
        5,
        f"Preparing VMware backup for {vm_name}",
        worker_mode="vcenter-abr-vmdk-tool",
        vm_name=vm_name,
        backup_root=str(task_root),
    )
    _emit_progress(
        progress_callback,
        "prepare",
        5,
        describe_access(parameters, verb="read"),
        worker_mode="vcenter-abr-vmdk-tool",
        vsphere_transport=vsphere_transport,
    )

    snapshot_name: str | None = None
    snapshot_consistency: dict[str, str | None] = {"consistency": None, "consistency_reason": None}
    snapshot_moref: str | None = None
    vm_moref: str | None = None
    thumbprint = ""
    service_type = ""
    data_host: str | None = None
    cbt_enabled = False
    incremental_full_fallback_used = False
    incremental_metadata_fallback_used = False
    vm_config_changed_full_required = False
    vm_config_change_reason = ""
    task_id = str(task.get("id") or "")
    written_backup_names: list[str] = []
    stop_requested_after_completion = False
    snapshot_unfinished = False
    outcome: dict[str, Any] = {}
    access_lock_moref: str | None = None
    watch_since: Any = None
    watch_moref = ""
    session_moref = ""
    silence = HostSilence()

    try:
        # The data mover carries the disk over its own VDDK connection, so this
        # SOAP session is idle for the whole transfer -- long past vCenter's
        # session timeout on a large VM, which is what left snapshot removal
        # below failing with "The session is not authenticated". Keep it warm
        # for as long as we hold the node.
        with VCenterNode(
            host, username, password, port=port, verify_ssl=verify_ssl, stop_check=stop_check_for(task_id), silence=silence
        ) as node, node.session_keepalive():
            service_type = node.get_service_type()
            is_virtual_center = service_type == "VirtualCenter"
            if vsphere_transport == SOAP and not is_virtual_center and not query_changed_areas_only:
                raise VCenterBackupError(
                    f"{host} is an ESXi host without vCenter, which cannot export the backup snapshot that a backup over "
                    "the vSphere SOAP API reads: back up this VM over the VDDK (job edit --transport vddk) or through "
                    "the vCenter that manages the host. Restores to this host over SOAP work"
                )
            logger.info(
                "Connected to vCenter host %s service_type=%s for VM %s",
                host,
                service_type,
                vm_name,
            )
            # A standalone ESXi host that has since been joined to a cluster can
            # no longer be backed up directly (its VMs may be moved off-host by
            # DRS/vMotion mid-job). Refuse before taking a snapshot so we never
            # leave an orphaned snapshot behind. Only direct host connections are
            # affected; a vCenter is the supported path for clustered hosts.
            if service_type == "HostAgent":
                try:
                    cluster_name = direct_host_cluster(
                        node, hypervisor, connect=VCenterNode, inventories=catalog_records(HYPERVISORS)
                    )
                except EsxHostClusterUnknownError as exc:
                    logger.warning("Task %s: %s", task_id, exc)
                    cluster_name = None
                if cluster_name:
                    raise VCenterBackupError(
                        f"Cannot run backup: ESXi host {host} now belongs to "
                        f"cluster '{cluster_name}'. A clustered host must be "
                        "backed up through its managing vCenter; re-register the "
                        "vCenter and retarget this job."
                    )
            try:
                session_moref = node.use_vm(vm_name, **vm_identity)
            except ValueError as exc:
                raise VCenterBackupError(str(exc)) from exc
            # A VM whose ESXi host has dropped its connection to vCenter can't
            # take a snapshot -- vCenter rejects it with a raw
            # vim.fault.HostNotConnected before a task even starts. Check this
            # up front so the job fails with an actionable message instead of
            # that fault's unreadable str() dump.
            try:
                node.ensure_vm_host_connected(vm_name)
            except RuntimeError as exc:
                raise VCenterBackupError(str(exc)) from exc
            data_host = node.vm_host_name(vm_name)
            # CBT must be enabled BEFORE the snapshot that anchors a backup chain,
            # for EVERY backup including fulls. Enabling it only for incrementals
            # (the old behavior) meant an ActiveFull was captured with CBT off, so
            # its snapshot carried no valid changeId. The first incremental then
            # enabled CBT for the first time -- too late -- and every subsequent
            # incremental queried QueryChangedDiskAreas against a changeId the
            # freshly-initialized CBT generation did not recognize, failing with
            # "Nonmatching change UUID" (vim.fault.FileFault). Ensuring CBT on the
            # full anchors the chain on a valid CBT baseline so incrementals chain
            # correctly.
            _remove_stranded_backup_snapshots(node, task, vm_name, session_moref, progress_callback)
            _emit_progress(
                progress_callback,
                "cbt",
                10,
                f"Ensuring CBT is enabled for {vm_name}",
                worker_mode="vcenter-abr-vmdk-tool",
            )
            cbt_enabled = node.ensure_cbt_enabled(vm_name)
            _emit_progress(
                progress_callback,
                "snapshot",
                15,
                f"Creating backup snapshot for {vm_name}",
                worker_mode="vcenter-abr-vmdk-tool",
            )
            try:
                watch_since = node.server_time()
            except Exception:
                logger.debug("Could not read the vCenter time at the start of backup %s", task.get("id"), exc_info=True)
            planned_snapshot = node.new_backup_snapshot_name()
            _record_backup_snapshot(progress_callback, vm_name, planned_snapshot, session_moref)
            try:
                snapshot_name, snapshot_consistency = _take_backup_snapshot(
                    node, task, vm_name, progress_callback, planned_snapshot
                )
            except (TaskStopRequested, OSError, HTTPException):
                # The session was stopped or lost its connection, and vCenter may still be making the snapshot: the
                # cleanup waits for it and removes it
                snapshot_name, snapshot_unfinished = planned_snapshot, True
                raise
            except Exception:
                _record_backup_snapshot(progress_callback, vm_name, None)
                raise
            if snapshot_name != planned_snapshot:
                _record_backup_snapshot(progress_callback, vm_name, snapshot_name, session_moref)
            backup_params = node.get_backup_parameters(vm_name, snapshot_name)
            vm_moref = str(backup_params.get("vm_moref") or "")
            watch_moref = vm_moref
            snapshot_moref = str(backup_params.get("snapshot_moref") or "")
            if not vm_moref or not snapshot_moref:
                raise VCenterBackupError("vCenter did not return VM or snapshot MoRef values")
            _record_access_lock(progress_callback, vm_name, vm_moref, endpoint=_endpoint_name(service_type))
            access_lock_moref = vm_moref

            thumbprint = node.get_thumbprint()
            live_disks = node.get_vm_disks(vm_name)
            logger.debug(
                "VM %s has %d live disk(s) from vCenter",
                vm_name,
                len(live_disks),
            )
            live_disk_paths = {
                str(disk.get("datastore_path") or ""): str(
                    disk.get("current_datastore_path") or disk.get("datastore_path") or ""
                )
                for disk in live_disks
            }
            live_base_paths = {
                str(disk.get("uuid") or ""): str(disk.get("datastore_path") or "")
                for disk in live_disks
                if disk.get("uuid") and disk.get("datastore_path")
            }

            disks = requested_disks or _get_discovered_vm_disks(str(task["hypervisor_id"]), vm_id)
            if not disks:
                disks = [
                    {
                        "name": str(disk.get("disk_label") or "disk"),
                        "payload": {
                            "datastore_path": disk.get("datastore_path"),
                            "uuid": disk.get("uuid"),
                            "capacity_gb": disk.get("capacity_gb"),
                            "capacity_bytes": disk.get("capacity_bytes"),
                            "source_disk_type_code": disk.get("source_disk_type_code"),
                            "source_disk_type_name": disk.get("source_disk_type_name"),
                            "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                            **_disk_placement_fields(disk),
                        },
                    }
                    for disk in live_disks
                    if disk.get("datastore_path")
                ]
            elif not requested_disks:
                known_uuids = {str((d.get("payload") or {}).get("uuid") or "") for d in disks} - {""}
                known_paths = {str((d.get("payload") or {}).get("datastore_path") or "") for d in disks} - {""}
                newly_seen_disks = [
                    {
                        "name": str(disk.get("disk_label") or "disk"),
                        "payload": {
                            "datastore_path": disk.get("datastore_path"),
                            "uuid": disk.get("uuid"),
                            "capacity_gb": disk.get("capacity_gb"),
                            "capacity_bytes": disk.get("capacity_bytes"),
                            "source_disk_type_code": disk.get("source_disk_type_code"),
                            "source_disk_type_name": disk.get("source_disk_type_name"),
                            "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                            **_disk_placement_fields(disk),
                        },
                    }
                    for disk in live_disks
                    if disk.get("datastore_path")
                    and str(disk.get("datastore_path")) not in known_paths
                    and str(disk.get("uuid") or "") not in known_uuids
                ]
                if newly_seen_disks:
                    logger.warning(
                        "VM %s has %d live disk(s) not present in the last discovered inventory "
                        "scan (task %s); including them in this backup. Run `abr inventory rescan` "
                        "to refresh the catalog.",
                        vm_name,
                        len(newly_seen_disks),
                        task.get("id"),
                    )
                    _emit_progress(
                        progress_callback,
                        "prepare",
                        20,
                        f"VM configuration change detected for {vm_name}: {len(newly_seen_disks)} "
                        "disk(s) added since the last inventory scan; including them in this backup",
                        worker_mode="vcenter-abr-vmdk-tool",
                        vm_name=vm_name,
                    )
                    disks = [*disks, *newly_seen_disks]

            live_by_uuid = {
                str(live_disk.get("uuid")): live_disk
                for live_disk in live_disks
                if live_disk.get("uuid")
            }
            live_by_path = {
                str(live_disk.get("datastore_path")): live_disk
                for live_disk in live_disks
                if live_disk.get("datastore_path")
            }
            refreshed_disks: list[dict[str, Any]] = []
            removed_disks: list[dict[str, Any]] = []
            for disk in disks:
                payload = disk.get("payload")
                if not isinstance(payload, dict):
                    refreshed_disks.append(disk)
                    continue
                uuid = str(payload.get("uuid") or "")
                datastore_path = str(payload.get("datastore_path") or "")
                live_disk = (live_by_uuid.get(uuid) if uuid else None) or (
                    live_by_path.get(datastore_path) if datastore_path else None
                )
                if live_disk is None:
                    if uuid or datastore_path:
                        removed_disks.append(disk)
                    else:
                        refreshed_disks.append(disk)
                    continue

                updates: dict[str, Any] = {}

                live_capacity_gb = live_disk.get("capacity_gb")
                cached_capacity_gb = payload.get("capacity_gb")
                if live_capacity_gb is not None:
                    try:
                        stale = cached_capacity_gb in (None, "") or float(cached_capacity_gb) != float(live_capacity_gb)
                    except (TypeError, ValueError):
                        stale = True
                    if stale:
                        if cached_capacity_gb not in (None, ""):
                            logger.warning(
                                "VM %s disk %s capacity changed from %sGB (last inventory scan) to "
                                "%sGB (live, task %s); using the live value for this backup. Run "
                                "`abr inventory rescan` to refresh the catalog.",
                                vm_name,
                                datastore_path or uuid,
                                cached_capacity_gb,
                                live_capacity_gb,
                                task.get("id"),
                            )
                        updates["capacity_gb"] = live_capacity_gb
                live_capacity_bytes = live_disk.get("capacity_bytes")
                if live_capacity_bytes and payload.get("capacity_bytes") != live_capacity_bytes:
                    updates["capacity_bytes"] = live_capacity_bytes

                live_uuid = str(live_disk.get("uuid") or "").strip()
                if live_uuid and live_uuid != uuid:
                    logger.debug(
                        "VM %s disk %s: using live disk UUID %s for this backup (catalog had %r)",
                        vm_name,
                        datastore_path or "unknown",
                        live_uuid,
                        uuid or None,
                    )
                    updates["uuid"] = live_uuid

                live_placement = _disk_placement_fields(live_disk)
                if any(payload.get(field) != value for field, value in live_placement.items()):
                    updates.update(live_placement)

                if not updates:
                    refreshed_disks.append(disk)
                    continue
                refreshed_disk = dict(disk)
                refreshed_disk["payload"] = {**payload, **updates}
                refreshed_disks.append(refreshed_disk)
            disks = refreshed_disks

            if removed_disks:
                removed_labels = [
                    str((d.get("payload") or {}).get("datastore_path") or d.get("name") or "disk")
                    for d in removed_disks
                ]
                logger.warning(
                    "VM %s no longer has %d disk(s) from the last discovered inventory scan "
                    "(task %s); excluding them from this backup: %s. Run `abr inventory rescan` "
                    "to refresh the catalog.",
                    vm_name,
                    len(removed_disks),
                    task.get("id"),
                    ", ".join(removed_labels),
                )
                _emit_progress(
                    progress_callback,
                    "prepare",
                    20,
                    f"VM configuration change detected for {vm_name}: {len(removed_disks)} "
                    "disk(s) removed since the last inventory scan; excluding them from this backup",
                    worker_mode="vcenter-abr-vmdk-tool",
                    vm_name=vm_name,
                )

            disks, skipped_disks = _split_independent_disks(disks, live_by_uuid, live_by_path)
            if skipped_disks and not disks:
                raise VCenterBackupError(_all_disks_independent_message(vm_name, skipped_disks))
            for skipped_disk in skipped_disks:
                message = _skipped_disk_message(vm_name, skipped_disk)
                logger.warning("%s (task %s)", message, task.get("id"))
                _emit_progress(
                    progress_callback,
                    "prepare",
                    20,
                    message,
                    worker_mode="vcenter-abr-vmdk-tool",
                    vm_name=vm_name,
                    warning={
                        "message": message,
                        "datastore_path": skipped_disk["datastore_path"],
                        "disk_mode": skipped_disk["disk_mode"],
                    },
                )

            if not disks:
                raise VCenterBackupError(f"No disks found to back up for VM {vm_name!r}")

            vm_config = node.get_vm_restore_metadata(vm_name)

            disk_outputs: list[dict[str, Any]] = []
            # Best-effort byte counters surfaced to the Activity page's Read/Sent
            # columns. There is no byte-progress channel from abr-vmdk-tool itself:
            # "read" is approximated from CBT changed-block size (incremental) or
            # disk capacity (full), and "transferred" from the actual bytes written
            # into the local .abr repository directory (S3 has no cheap equivalent,
            # so it falls back to the read estimate).
            read_by_disk: dict[int, int] = {}
            # What abr-vmdk-tool itself counted, summed over the disks it
            # stored. "complete" drops the moment one disk doesn't report, so
            # a partial total never gets published as if it were the whole run.
            tool_sizes: dict[str, Any] = {"logical": 0, "stored": 0, "complete": True}
            tool_sizes_lock = threading.Lock()

            def count_tool_sizes(stdout: str | None) -> tuple[int | None, int | None]:
                with tool_sizes_lock:
                    return _accumulate_tool_sizes(tool_sizes, stdout)

            def stored_so_far() -> int:
                stored = int(tool_sizes["stored"] or 0)
                return stored if repository_type == "s3" else max(_data_files_bytes(task_root), stored)

            def disks_progress() -> disk_lanes.DisksProgress:
                return disk_lanes.DisksProgress(
                    progress_callback, base=25, end=85, count=len(disks), summed=("processed_bytes",)
                )

            shared_vm = (
                disk_lanes.SharedVm(
                    hold=lambda: node.block_relocation(str(vm_moref or "")),
                    release=lambda: node.release_access_lock(vm_name, vm_moref),
                )
                if vsphere_transport != SOAP
                else None
            )

            def move_disks(
                work: Callable[[tuple[int, dict[str, Any]], Callable[[], bool]], dict[str, Any]],
            ) -> list[dict[str, Any]]:
                lanes = 1 if query_changed_areas_only else disk_lanes.parallel_disks(len(disks))
                if lanes > 1:
                    _emit_progress(
                        progress_callback,
                        "transfer",
                        25,
                        f"Backing up {lanes} of the {len(disks)} disks of {vm_name} at a time",
                        worker_mode="vcenter-abr-vmdk-tool",
                    )
                try:
                    return disk_lanes.run_in_lanes(list(enumerate(disks, start=1)), work, lanes=lanes)
                finally:
                    if shared_vm is not None:
                        shared_vm.settle()

            snapshot_change_ids = node.get_snapshot_change_ids(vm_name, snapshot_name)
            change_id_by_datastore_path = {
                str(entry.get("datastore_path") or ""): entry
                for entry in snapshot_change_ids
                if entry.get("datastore_path")
            }
            change_id_by_uuid = {
                str(entry.get("uuid") or ""): entry
                for entry in snapshot_change_ids
                if entry.get("uuid")
            }
            change_id_by_index = {
                index: entry
                for index, entry in enumerate(snapshot_change_ids, start=1)
            }
            use_changed_block_backup = changed_block_backup
            parent_point: dict[str, Any] | None = None
            parent_manifest: dict[str, Any] | None = None
            if use_changed_block_backup:
                try:
                    parent_point, parent_manifest = _resolve_parent_manifest(
                        parameters=parameters,
                        vm_name=vm_name,
                        vm_external_id=str(vm_resource["external_id"]),
                        differential=differential,
                    )
                except VCenterBackupError as exc:
                    if not incremental_fallback_full or not _is_missing_parent_manifest_error(str(exc)):
                        raise
                    use_changed_block_backup = False
                    incremental_full_fallback_used = True
                    logger.warning(
                        "No previous manifest found for task %s VM %s; falling back to full backup.",
                        task.get("id"),
                        vm_name,
                    )
                    _emit_progress(
                        progress_callback,
                        "transfer",
                        20,
                        f"No previous manifest found for {vm_name}; falling back to full backup",
                        worker_mode="vcenter-abr-vmdk-tool",
                        vm_name=vm_name,
                    )

            if use_changed_block_backup and not query_changed_areas_only and parent_manifest is not None:
                vm_config_changed_full_required, vm_config_change_reason = _vm_config_changed_since_parent(
                    disks, parent_manifest
                )
                if vm_config_changed_full_required:
                    use_changed_block_backup = False
                    incremental = False
                    differential = False
                    logger.warning(
                        "VM configuration change detected for %s (task %s): %s; performing a full "
                        "backup of the entire VM instead of an incremental to keep the backup chain "
                        "consistent.",
                        vm_name,
                        task.get("id"),
                        vm_config_change_reason,
                    )
                    _emit_progress(
                        progress_callback,
                        "transfer",
                        20,
                        f"VM configuration changed for {vm_name}: {vm_config_change_reason}; "
                        "performing a full backup of the entire VM",
                        worker_mode="vcenter-abr-vmdk-tool",
                        vm_name=vm_name,
                        vm_config_changed=True,
                    )

            if use_changed_block_backup and not query_changed_areas_only and parent_manifest is not None:
                cbt_problems = _disks_without_cbt_baseline(
                    node,
                    vm_name,
                    snapshot_name,
                    disks,
                    parent_manifest,
                    (change_id_by_uuid, change_id_by_datastore_path, change_id_by_index),
                )
                if cbt_problems:
                    use_changed_block_backup = False
                    incremental = False
                    differential = False
                    incremental_full_fallback_used = True
                    full_backup_reason = "; ".join(cbt_problems)
                    logger.warning(
                        "No incremental is possible for %s (task %s): %s; backing up every disk in full "
                        "so the restore point holds the whole VM.",
                        vm_name,
                        task.get("id"),
                        full_backup_reason,
                    )
                    _emit_progress(
                        progress_callback,
                        "transfer",
                        20,
                        f"No incremental is possible for {vm_name}: {full_backup_reason}; "
                        "backing up every disk in full",
                        worker_mode="vcenter-abr-vmdk-tool",
                        vm_name=vm_name,
                    )

            restart_as_full_reason = ""
            if use_changed_block_backup and vsphere_transport == SOAP and not query_changed_areas_only:
                _emit_progress(
                    progress_callback,
                    "transfer",
                    20,
                    SOAP_INCREMENTAL_NOTE,
                    worker_mode="vcenter-abr-vmdk-tool",
                    vm_name=vm_name,
                )
            if use_changed_block_backup:
                meter = disks_progress()

                def back_up_changes(item: tuple[int, dict[str, Any]], halted: Callable[[], bool]) -> dict[str, Any]:
                    nonlocal incremental_full_fallback_used, incremental_metadata_fallback_used
                    index, disk = item
                    free_before_disk = _repository_free_bytes(repository)
                    payload = disk.get("payload", {})
                    if not isinstance(payload, dict):
                        payload = {}
                    datastore_path = str(payload.get("datastore_path") or disk.get("datastore_path") or "")
                    uuid = str(payload.get("uuid") or disk.get("uuid") or "")
                    change_entry = (
                        change_id_by_uuid.get(uuid)
                        or change_id_by_datastore_path.get(datastore_path)
                        or change_id_by_index.get(index)
                    )
                    change_id = str(change_entry.get("change_id") or "") if change_entry is not None else ""
                    parent_disk = _resolve_parent_disk_entry(
                        parent_manifest or {},
                        datastore_path=datastore_path,
                        uuid=uuid,
                        index=index,
                    )
                    new_disk_detected = parent_disk is None
                    parent_disk = parent_disk or {}
                    parent_change_id = str(
                        parent_disk.get("change_id")
                        or parent_disk.get("next_change_id")
                        or ""
                    )
                    query_change_id = parent_change_id
                    missing_cbt_change_id = not query_change_id or new_disk_detected
                    current_size = _disk_size(payload, disk)
                    capacity_changed = not same_capacity(parent_disk, current_size)

                    if capacity_changed:
                        missing_cbt_change_id = True

                    if new_disk_detected and query_changed_areas_only:
                        raise VCenterBackupError(
                            f"Disk {datastore_path or uuid or index} was added to the VM after the "
                            "parent backup; a full copy is required to establish a baseline before "
                            "changed areas can be queried"
                        )
                    if missing_cbt_change_id and query_changed_areas_only:
                        if capacity_changed:
                            raise VCenterBackupError(
                                f"Disk {datastore_path or uuid or index} capacity changed from "
                                f"{capacity_text(parent_disk)} to {capacity_text(current_size)} since the parent "
                                "backup; a full copy is required to re-baseline before changed areas "
                                "can be queried"
                            )
                        if not change_id:
                            raise VCenterBackupError(
                                f"Snapshot did not return a CBT change ID for disk {datastore_path or uuid or index}"
                            )
                        raise VCenterBackupError(
                            f"The parent backup records no CBT change ID for disk "
                            f"{datastore_path or uuid or index}, so changed areas cannot be queried; a full "
                            "copy is required to re-baseline"
                        )
                    parent_destination_path = str(parent_disk.get("destination_path") or "").strip()
                    parent_path = (
                        Path(parent_destination_path).expanduser().resolve()
                        if parent_destination_path
                        else Path()
                    )
                    # .abr incrementals chain by backup name + changeId, so there
                    # is no parent .vmdk file to validate on disk.
                    disk_key = int(change_entry.get("key") or 0) if change_entry is not None else 0
                    snapshot_datastore_path = (
                        str(change_entry.get("datastore_path") or "")
                        if change_entry is not None
                        else ""
                    )
                    utility_datastore_path = disk_path_for_tool(
                        vsphere_transport,
                        snapshot_path=snapshot_datastore_path or datastore_path,
                        base_path=live_base_paths.get(uuid) or datastore_path,
                    )
                    if query_changed_areas_only and not disk_key:
                        raise VCenterBackupError(
                            f"Snapshot did not return a disk key for disk {datastore_path or uuid or index}"
                        )
                    changed: dict[str, int] = {}
                    if query_changed_areas_only:
                        changed_areas = node.query_changed_disk_areas(
                            vm_name,
                            snapshot_name,
                            disk_key,
                            query_change_id,
                        )
                        changed = {
                            "changed_area_count": len(changed_areas),
                            "changed_bytes": sum(int(area.get("length", 0) or 0) for area in changed_areas),
                        }
                    # How much changed is known only once the tool runs, so an
                    # incremental gets the budget of the whole disk.
                    disk_capacity_gb = payload.get("capacity_gb") or disk.get("capacity_gb")
                    full_disk_bytes = capacity_bytes(_disk_size(payload, disk))
                    full_data_bytes = full_disk_bytes
                    disk_timeout_seconds = _shared_timeout_seconds(tool_timeout_seconds, disk_capacity_gb)
                    disk_resource = {
                        "name": disk.get("name") or disk.get("disk_label") or f"disk-{index}",
                        "payload": {"datastore_path": datastore_path},
                    }
                    final_destination_path = _build_disk_destination(task_root, vm_name, disk_resource, index)
                    final_destination_path.parent.mkdir(parents=True, exist_ok=True)
                    disk_backup_name = final_destination_path.name
                    written_backup_names.append(disk_backup_name)
                    progress = min(25 + int((index - 1) * 60 / max(len(disks), 1)), 85)
                    progress_span = max(1, min(25 + int(index * 60 / max(len(disks), 1)), 85) - progress)
                    disk_progress = meter.disk(index, progress)
                    _emit_progress(
                        disk_progress,
                        "transfer",
                        progress,
                        (
                            f"Collected changed areas for disk {index}/{len(disks)} from {datastore_path}"
                            if query_changed_areas_only
                            else f"Storing changed blocks for disk {index}/{len(disks)} from {datastore_path}"
                        ),
                        worker_mode="vcenter-abr-vmdk-tool",
                        current_disk=datastore_path,
                        written_backup_names=list(written_backup_names),
                        processed_bytes=0,
                        **changed,
                    )

                    def report_changed(total_bytes: int, ranges: int) -> None:
                        changed.update(changed_area_count=ranges, changed_bytes=total_bytes)
                        _emit_progress(
                            disk_progress,
                            "transfer",
                            progress,
                            f"Storing changed blocks for disk {index}/{len(disks)}: 0%",
                            worker_mode="vcenter-abr-vmdk-tool",
                            log_entry=False,
                            **changed,
                        )

                    command: list[str] = []
                    utility_change_id = _format_utility_change_id(
                        query_change_id,
                        service_type=service_type,
                        format_mode=utility_change_id_format,
                    )
                    disk_store_mode = "query-only" if query_changed_areas_only else "incremental"
                    fallback_error = ""
                    # stdout of the run that stored this disk. Every attempt
                    # overwrites it; _parse_tool_result ignores all but the
                    # status=="ok" one, so retries and fallbacks sort themselves
                    # out without tracking which branch won.
                    disk_tool_stdout = ""
                    if not query_changed_areas_only:
                        if repository_abr_path is None:
                            raise VCenterBackupError("Repository context is missing for incremental backup")

                        if missing_cbt_change_id:
                            if new_disk_detected:
                                logger.warning(
                                    "VM configuration change detected for %s: disk %s is not present "
                                    "in the parent backup manifest (task %s), so it was added to the "
                                    "VM since the last backup. Storing a full copy of this disk to "
                                    "include it and re-baseline the backup chain.",
                                    vm_name,
                                    datastore_path,
                                    task.get("id"),
                                )
                            elif capacity_changed:
                                logger.warning(
                                    "Disk %s capacity changed from %s to %s since the parent "
                                    "backup (task %s, VM %s); the existing CBT baseline no longer "
                                    "describes this disk. Storing a full copy instead of a delta "
                                    "that could never be restored at the current size.",
                                    datastore_path,
                                    capacity_text(parent_disk),
                                    capacity_text(current_size),
                                    task.get("id"),
                                    vm_name,
                                )
                            else:
                                logger.warning(
                                    "No CBT change ID available for disk %s (task %s, VM %s); "
                                    "no incremental baseline exists (e.g. the VM has stayed "
                                    "powered off since CBT was enabled). Storing a full copy "
                                    "of the disk instead.",
                                    datastore_path,
                                    task.get("id"),
                                    vm_name,
                                )
                            _emit_progress(
                                disk_progress,
                                "transfer",
                                progress,
                                (
                                    f"New disk detected since the parent backup; storing a full "
                                    f"copy of disk {index}/{len(disks)} ({datastore_path}) to include it"
                                    if new_disk_detected
                                    else f"Disk {index}/{len(disks)} capacity changed since the parent "
                                    f"backup; storing a full copy for {datastore_path}"
                                    if capacity_changed
                                    else f"No CBT baseline for disk {index}/{len(disks)}; "
                                    f"storing a full copy for {datastore_path}"
                                ),
                                worker_mode="vcenter-abr-vmdk-tool",
                                current_disk=datastore_path,
                                new_disk_detected=new_disk_detected,
                            )
                            no_cbt_command = _build_backup_command(
                                tool_path=tool_path,
                                backup_name=disk_backup_name,
                                repository=repository,
                                abr_path=repository_abr_path,
                                datastore_path=utility_datastore_path,
                                host=host,
                                port=port,
                                username=username,
                                password=password,
                                thumbprint=thumbprint,
                                vm_moref=_format_vm_spec(vm_moref, service_type),
                                snapshot_moref=snapshot_moref,
                                transport_mode=transport_mode if is_virtual_center else None,
                                compression_level=compression_level,
                                encryption_key=encryption_key,
                                api=vsphere_transport,
                            )
                            command = no_cbt_command
                            logger.info(
                                "Full disk command preview for task %s (no-CBT-baseline fallback): %s",
                                task.get("id"),
                                _redact_command_for_logging(no_cbt_command),
                            )
                            try:
                                completed = _run_watched_disk_tool(
                                    no_cbt_command,
                                    env=tool_env,
                                    data_host=data_host,
                                    disk_label=f"disk {index}/{len(disks)}",
                                    datastore_path=datastore_path,
                                    progress_callback=disk_progress,
                                    check=False,
                                    capture_output=True,
                                    text=True,
                                    should_cancel=lambda: halted() or cancel_requested(task_id),
                                    shared_vm=shared_vm,
                                    timeout=disk_timeout_seconds,
                                    on_progress=_disk_tool_progress_reporter(
                                        disk_progress,
                                        base_progress=progress,
                                        progress_span=progress_span,
                                        message_prefix=f"Storing changed blocks for disk {index}/{len(disks)}",
                                        measure_read=measure_found(disk_backup_name),
                                        measure_transferred=measure_transferred,
                                    ),
                                )
                            except subprocess.TimeoutExpired as exc:
                                raise tool_timeout_error(
                                    exc,
                                    failure=(
                                        f"Full disk backup failed for {datastore_path} while recovering from a "
                                        "missing CBT change ID"
                                    ),
                                    timeout_seconds=disk_timeout_seconds,
                                ) from exc
                            disk_tool_stdout = completed.stdout or ""
                            if completed.returncode != 0:
                                raise VCenterBackupError(
                                    f"Full disk backup failed for {datastore_path} while "
                                    "recovering from a missing CBT change ID: "
                                    + _disk_tool_failure(
                                        completed,
                                        repository,
                                        needed_bytes=full_disk_bytes,
                                        needed_is_disk_size=True,
                                        free_before=free_before_disk,
                                        data_host=data_host,
                                    )
                                )
                            disk_store_mode = (
                                "full-new-disk"
                                if new_disk_detected
                                else "full-capacity-changed" if capacity_changed else "full-no-cbt-baseline"
                            )
                            incremental_full_fallback_used = True
                        else:
                            command = _build_backup_command(
                                tool_path=tool_path,
                                backup_name=disk_backup_name,
                                repository=repository,
                                abr_path=repository_abr_path,
                                datastore_path=utility_datastore_path,
                                change_id=utility_change_id,
                                host=host,
                                port=port,
                                username=username,
                                password=password,
                                thumbprint=thumbprint,
                                vm_moref=_format_vm_spec(vm_moref, service_type),
                                snapshot_moref=snapshot_moref,
                                transport_mode=transport_mode if is_virtual_center else None,
                                compression_level=compression_level,
                                encryption_key=encryption_key,
                                api=vsphere_transport,
                            )
                            logger.info(
                                "Incremental disk command parameters for task %s: datastore_path=%s utility_datastore_path=%s parent_path=%s change_id=%s utility_change_id=%s utility_change_id_format=%s service_type=%s snapshot_moref=%s vm_moref=%s",
                                task.get("id"),
                                datastore_path,
                                utility_datastore_path,
                                parent_path,
                                query_change_id,
                                utility_change_id,
                                utility_change_id_format,
                                service_type,
                                snapshot_moref,
                                _format_vm_spec(vm_moref, service_type),
                            )
                            logger.info(
                                "Incremental disk command preview for task %s: %s",
                                task.get("id"),
                                _redact_command_for_logging(command),
                            )
                            try:
                                completed = _run_watched_disk_tool(
                                    command,
                                    env=tool_env,
                                    data_host=data_host,
                                    disk_label=f"disk {index}/{len(disks)}",
                                    datastore_path=datastore_path,
                                    progress_callback=disk_progress,
                                    check=False,
                                    capture_output=True,
                                    text=True,
                                    should_cancel=lambda: halted() or cancel_requested(task_id),
                                    shared_vm=shared_vm,
                                    timeout=disk_timeout_seconds,
                                    on_progress=_disk_tool_progress_reporter(
                                        disk_progress,
                                        base_progress=progress,
                                        progress_span=progress_span,
                                        message_prefix=f"Storing changed blocks for disk {index}/{len(disks)}",
                                        disk_total_bytes=lambda: changed.get("changed_bytes", 0),
                                        measure_transferred=measure_transferred,
                                    ),
                                    on_totals=report_changed,
                                )
                            except subprocess.TimeoutExpired as exc:
                                raise tool_timeout_error(
                                    exc,
                                    failure=f"Incremental disk backup failed for {datastore_path}",
                                    timeout_seconds=disk_timeout_seconds,
                                ) from exc
                            disk_tool_stdout = completed.stdout or ""
                            if completed.returncode != 0:
                                # What the failed run was given and answered goes to the server log, never into
                                # the repository
                                logger.error(
                                    "Incremental utility failed for task %s disk %s (key %s, utility path %s, VM "
                                    "%s, snapshot %s, change ID %s as %s %s, %s), "
                                    "exit code %s: %s",
                                    task.get("id"),
                                    datastore_path,
                                    disk_key,
                                    utility_datastore_path,
                                    _format_vm_spec(vm_moref, service_type),
                                    snapshot_moref,
                                    query_change_id,
                                    utility_change_id_format,
                                    utility_change_id,
                                    "{changed_area_count} changed area(s) of {changed_bytes} byte(s)".format(**changed)
                                    if changed
                                    else "changed areas not known",
                                    completed.returncode,
                                    condense_disk_tool_message(completed.stderr or completed.stdout) or "no output",
                                )
                                logger.debug(
                                    "Failed incremental utility command of task %s disk %s: %s",
                                    task.get("id"),
                                    datastore_path,
                                    " ".join(_redact_command_for_logging(command)),
                                )
                                refusal = _refused_change_id(completed.stdout)
                                if refusal is not None:
                                    raise _RestartAsFull(
                                        f"CBT cannot tell what changed on disk {datastore_path} since the parent "
                                        f"backup ({refusal})"
                                    )
                                if not incremental_fallback_full and not incremental_fallback_metadata:
                                    raise VCenterBackupError(
                                        f"Incremental disk backup failed for {datastore_path}: "
                                        + _disk_tool_failure(
                                            completed,
                                            repository,
                                            needed_bytes=changed.get("changed_bytes"),
                                            needed_is_disk_size=False,
                                            free_before=free_before_disk,
                                            data_host=data_host,
                                        )
                                    )

                                if incremental_fallback_full:
                                    raise _RestartAsFull(
                                        f"the incremental of disk {datastore_path} failed: "
                                        + _disk_tool_failure(
                                            completed,
                                            repository,
                                            needed_bytes=changed.get("changed_bytes"),
                                            needed_is_disk_size=False,
                                            free_before=free_before_disk,
                                            data_host=data_host,
                                        )
                                    )

                                if not incremental_full_fallback_used:
                                    if not incremental_fallback_metadata:
                                        raise VCenterBackupError(
                                            "Incremental disk backup failed for "
                                            f"{datastore_path}: "
                                            + _disk_tool_failure(
                                                completed,
                                                repository,
                                                needed_bytes=changed.get("changed_bytes"),
                                                needed_is_disk_size=False,
                                                free_before=free_before_disk,
                                                data_host=data_host,
                                            )
                                            + ". Full fallback also failed: "
                                            + (fallback_error or "not attempted")
                                        )
                                    incremental_metadata_fallback_used = True
                                    disk_store_mode = "metadata-fallback"
                                    logger.warning(
                                        "Incremental utility failed for task %s disk %s; completing with metadata fallback only. full_fallback_error=%s",
                                        task.get("id"),
                                        datastore_path,
                                        fallback_error,
                                    )
                    tool_result = _parse_tool_result(disk_tool_stdout)
                    if disk_store_mode == "incremental":
                        for field, reported in (("changed_area_count", "ranges_read"), ("changed_bytes", "bytes_read")):
                            size = _tool_reported_size(tool_result, reported)
                            if size is not None:
                                changed[field] = size
                    changed_area_count = changed.get("changed_area_count", 0)
                    changed_bytes = changed.get("changed_bytes", 0)
                    disk_read_bytes = changed_bytes
                    logger.info(
                        "Incremental changed areas for task %s disk %s: previous_change_id=%s current_change_id=%s disk_key=%s area_count=%d changed_bytes=%d",
                        task.get("id"),
                        datastore_path,
                        query_change_id,
                        change_id,
                        disk_key,
                        changed_area_count,
                        changed_bytes,
                    )
                    disk_logical_bytes, disk_stored_bytes = count_tool_sizes(disk_tool_stdout)
                    if disk_store_mode.startswith("full-"):
                        disk_read_bytes = disk_logical_bytes if disk_logical_bytes is not None else full_data_bytes
                    read_by_disk[index] = disk_read_bytes
                    output = {
                        "index": index,
                        "disk_label": disk.get("name") or disk.get("disk_label"),
                        "datastore_path": datastore_path,
                        "uuid": uuid or None,
                        "logical_bytes": disk_logical_bytes,
                        "stored_bytes": disk_stored_bytes,
                        "compression_ratio": _compression_ratio(disk_logical_bytes, disk_stored_bytes),
                        **_disk_size(payload, disk),
                        "source_disk_type_code": (
                            payload.get("source_disk_type_code")
                            if payload.get("source_disk_type_code") is not None
                            else disk.get("source_disk_type_code")
                        ),
                        "source_disk_type_name": (
                            payload.get("source_disk_type_name")
                            or disk.get("source_disk_type_name")
                        ),
                        "source_disk_eager_zeroed": (
                            payload.get("source_disk_eager_zeroed")
                            if payload.get("source_disk_eager_zeroed") is not None
                            else disk.get("source_disk_eager_zeroed")
                        ),
                        **_disk_placement_fields(payload, disk),
                        "change_id": change_id,
                        "previous_change_id": query_change_id,
                        "utility_change_id": utility_change_id,
                        "utility_change_id_format": utility_change_id_format,
                        "utility_datastore_path": utility_datastore_path,
                        "store_mode": disk_store_mode,
                        "incremental_fallback_full": incremental_fallback_full,
                        "incremental_fallback_metadata": incremental_fallback_metadata,
                        "fallback_error": fallback_error,
                        "disk_key": disk_key,
                        "snapshot_datastore_path": (
                            str(change_entry.get("datastore_path") or "")
                            if change_entry is not None
                            else ""
                        ),
                        # .abr backups chain by backup name; there is no parent
                        # .vmdk nor a single destination file to record.
                        "parent_path": "",
                        "destination_path": "",
                        "parent_session": session_manifests.point_session(parent_point) if parent_point else "",
                        "storage_mode": "s3" if repository_type == "s3" else "local",
                        "repository_type": repository_type or "local",
                        "repository_id": str(repository.get("id") or "") if isinstance(repository, dict) else "",
                        "abr_path": (
                            repository_abr_path if disk_store_mode != "metadata-fallback" else ""
                        ),
                        "abr_backup_name": (
                            disk_backup_name if disk_store_mode != "metadata-fallback" else ""
                        ),
                        **reported_index_digest(tool_result),
                        "query_changed_areas_only": query_changed_areas_only,
                        "changed_area_count": changed_area_count,
                        "changed_bytes": changed_bytes,
                    }
                    _emit_progress(
                        disk_progress,
                        "transfer",
                        progress + progress_span,
                        f"Stored disk {index}/{len(disks)} to repository",
                        worker_mode="vcenter-abr-vmdk-tool",
                        processed_bytes=read_by_disk[index],
                        transferred_bytes=stored_so_far(),
                    )
                    return output

                try:
                    disk_outputs = move_disks(back_up_changes)
                except _RestartAsFull as exc:
                    restart_as_full_reason = str(exc)

            if restart_as_full_reason:
                stranded = _discard_task_backups(repository, repository_abr_path, written_backup_names, task_root)
                if stranded:
                    raise VCenterBackupError(
                        f"{restart_as_full_reason}; a full backup could not be taken instead because the disks "
                        f"this run had already stored could not be removed: {', '.join(stranded)}"
                    )
                ensure_private_directory(task_root)
                written_backup_names.clear()
                read_by_disk.clear()
                tool_sizes.update({"logical": 0, "stored": 0, "complete": True})
                use_changed_block_backup = False
                incremental = False
                differential = False
                incremental_full_fallback_used = True
                logger.warning(
                    "%s (task %s, VM %s); discarded what this run had stored and backing up every disk in "
                    "full instead, so the restore point holds the whole VM.",
                    restart_as_full_reason,
                    task.get("id"),
                    vm_name,
                )
                _emit_progress(
                    progress_callback,
                    "transfer",
                    25,
                    f"{restart_as_full_reason}; backing up every disk of {vm_name} in full instead",
                    worker_mode="vcenter-abr-vmdk-tool",
                    vm_name=vm_name,
                )

            if not use_changed_block_backup:
                meter = disks_progress()

                def back_up_disk(item: tuple[int, dict[str, Any]], halted: Callable[[], bool]) -> dict[str, Any]:
                    index, disk = item
                    disk_start_time = time.time()
                    free_before_disk = _repository_free_bytes(repository)
                    payload = disk.get("payload", {})
                    if not isinstance(payload, dict):
                        payload = {}
                    datastore_path = str(payload.get("datastore_path") or disk.get("datastore_path") or "")
                    if not datastore_path:
                        raise VCenterBackupError(f"Disk entry is missing datastore_path: {disk}")
                    formatted_vm_moref = _format_vm_spec(vm_moref, service_type)
                    uuid = str(payload.get("uuid") or disk.get("uuid") or "")
                    snapshot_entry = (
                        change_id_by_uuid.get(uuid)
                        or change_id_by_datastore_path.get(datastore_path)
                        or change_id_by_index.get(index)
                    )
                    transfer_datastore_path = disk_path_for_tool(
                        vsphere_transport,
                        snapshot_path=str((snapshot_entry or {}).get("datastore_path") or "") or datastore_path,
                        base_path=live_base_paths.get(uuid) or datastore_path,
                    )
                    live_snapshot_datastore_path = live_disk_paths.get(datastore_path, datastore_path)
                    if not is_virtual_center and not formatted_vm_moref:
                        transfer_datastore_path = live_snapshot_datastore_path

                    disk_resource = {
                        "name": disk.get("name") or disk.get("disk_label") or f"disk-{index}",
                        "payload": {"datastore_path": datastore_path},
                    }
                    final_destination_path = _build_disk_destination(task_root, vm_name, disk_resource, index)
                    final_destination_path.parent.mkdir(parents=True, exist_ok=True)
                    disk_backup_name = final_destination_path.name
                    written_backup_names.append(disk_backup_name)
                    logger.info(
                        "Backing up disk %d/%d from %s as .abr backup %s",
                        index,
                        len(disks),
                        transfer_datastore_path,
                        disk_backup_name,
                    )
                    disk_capacity_gb = payload.get("capacity_gb") or disk.get("capacity_gb")
                    disk_total_bytes = capacity_bytes(_disk_size(payload, disk))
                    # A full backup moves the whole disk, so its budget scales
                    # with capacity -- a flat 900s killed a healthy 94GB transfer
                    # mid-flight.
                    disk_timeout_seconds = _shared_timeout_seconds(tool_timeout_seconds, disk_capacity_gb)
                    progress = min(25 + int((index - 1) * 60 / max(len(disks), 1)), 85)
                    progress_span = max(1, min(25 + int(index * 60 / max(len(disks), 1)), 85) - progress)
                    disk_progress = meter.disk(index, progress)
                    _emit_progress(
                        disk_progress,
                        "transfer",
                        progress,
                        f"Backing up disk {index}/{len(disks)} from {transfer_datastore_path}",
                        worker_mode="vcenter-abr-vmdk-tool",
                        current_disk=transfer_datastore_path,
                        written_backup_names=list(written_backup_names),
                        processed_bytes=0,
                    )

                    if repository_abr_path is None:
                        raise VCenterBackupError("Repository context is missing for full backup")
                    command = _build_backup_command(
                        tool_path=tool_path,
                        backup_name=disk_backup_name,
                        repository=repository,
                        abr_path=repository_abr_path,
                        datastore_path=transfer_datastore_path,
                        host=host,
                        port=port,
                        username=username,
                        password=password,
                        thumbprint=thumbprint,
                        vm_moref=formatted_vm_moref,
                        snapshot_moref=snapshot_moref,
                        transport_mode=transport_mode if is_virtual_center else None,
                        compression_level=compression_level,
                        encryption_key=encryption_key,
                        api=vsphere_transport,
                    )
                    logger.info(
                        "Full disk command parameters for task %s: datastore_path=%s live_snapshot_datastore_path=%s transfer_datastore_path=%s service_type=%s is_virtual_center=%s snapshot_moref=%s raw_vm_moref=%s formatted_vm_moref=%s host=%s port=%s transport_mode=%s tool_path=%s destination_path=%s timeout_seconds=%s",
                        task.get("id"),
                        datastore_path,
                        live_snapshot_datastore_path,
                        transfer_datastore_path,
                        service_type,
                        is_virtual_center,
                        snapshot_moref,
                        vm_moref,
                        formatted_vm_moref,
                        host,
                        port,
                        transport_mode if is_virtual_center else None,
                        tool_path,
                        disk_backup_name,
                        tool_timeout_seconds,
                    )
                    logger.info(
                        "Full disk command preview for task %s: %s",
                        task.get("id"),
                        _redact_command_for_logging(command),
                    )
                    try:
                        completed = _run_watched_disk_tool(
                            command,
                            env=tool_env,
                            data_host=data_host,
                            disk_label=f"disk {index}/{len(disks)}",
                            datastore_path=datastore_path,
                            progress_callback=disk_progress,
                            check=False,
                            capture_output=True,
                            text=True,
                            should_cancel=lambda: halted() or cancel_requested(task_id),
                            shared_vm=shared_vm,
                            timeout=disk_timeout_seconds,
                            on_progress=_disk_tool_progress_reporter(
                                disk_progress,
                                base_progress=progress,
                                progress_span=progress_span,
                                message_prefix=f"Backing up disk {index}/{len(disks)}",
                                measure_read=measure_found(disk_backup_name),
                                measure_transferred=measure_transferred,
                            ),
                        )
                    except subprocess.TimeoutExpired as exc:
                        stdout = exc.stdout if isinstance(exc.stdout, str) else (
                            exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else ""
                        )
                        stderr = exc.stderr if isinstance(exc.stderr, str) else (
                            exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else ""
                        )
                        tool_output = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
                        timeout_context = (
                            f"Backup tool timed out after {disk_timeout_seconds} seconds for {transfer_datastore_path}"
                        )
                        logger.error("%s. stdout=%s stderr=%s", timeout_context, stdout, stderr)
                        if tool_output:
                            timeout_context = f"{timeout_context}. Tool output: {tool_output}"
                        raise VCenterBackupError(
                            f"{timeout_context}. That budget already scales with this disk's capacity; "
                            "raise parameters.tool_timeout_seconds (or lower "
                            "BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS) if the transport is slower than expected."
                        ) from exc

                    logger.debug(
                        "Backup tool exit=%s for disk %d, stdout=%s stderr=%s",
                        completed.returncode,
                        index,
                        completed.stdout,
                        completed.stderr,
                    )
                    tool_output = "\n".join(
                        part.strip()
                        for part in (completed.stdout or "", completed.stderr or "")
                        if part and part.strip()
                    )
                    retry_budget = _TRANSIENT_DISK_ACCESS_RETRIES
                    while (
                        completed.returncode != 0
                        and retry_budget > 0
                        and _is_transient_disk_access_error(tool_output)
                    ):
                        retry_budget -= 1
                        logger.warning(
                            "Disk open for %s hit a transient storage-access error right after "
                            "snapshot creation; retrying in %.0fs (%d attempt(s) left). %s",
                            transfer_datastore_path,
                            _TRANSIENT_DISK_ACCESS_RETRY_DELAY_SECONDS,
                            retry_budget,
                            tool_output,
                        )
                        time.sleep(_TRANSIENT_DISK_ACCESS_RETRY_DELAY_SECONDS)
                        completed = _run_watched_disk_tool(
                            command,
                            env=tool_env,
                            data_host=data_host,
                            disk_label=f"disk {index}/{len(disks)}",
                            datastore_path=datastore_path,
                            progress_callback=disk_progress,
                            check=False,
                            capture_output=True,
                            text=True,
                            should_cancel=lambda: halted() or cancel_requested(task_id),
                            shared_vm=shared_vm,
                            timeout=disk_timeout_seconds,
                            on_progress=_disk_tool_progress_reporter(
                                disk_progress,
                                base_progress=progress,
                                progress_span=progress_span,
                                message_prefix=f"Backing up disk {index}/{len(disks)}",
                                measure_read=measure_found(disk_backup_name),
                                measure_transferred=measure_transferred,
                            ),
                        )
                        tool_output = "\n".join(
                            part.strip()
                            for part in (completed.stdout or "", completed.stderr or "")
                            if part and part.strip()
                        )
                    direct_host_refused = (
                        completed.returncode != 0
                        and not is_virtual_center
                        and bool(_DIRECT_HOST_ACCESS_REFUSED.search(tool_output))
                    )
                    if completed.returncode != 0:
                        failure = _disk_tool_failure(
                            completed,
                            repository,
                            needed_bytes=disk_total_bytes,
                            needed_is_disk_size=True,
                            free_before=free_before_disk,
                            data_host=data_host,
                        )
                        logger.error(
                            "Disk backup failed for %s: %s (%s)",
                            datastore_path,
                            failure,
                            describe_process_end(DATA_MOVER, completed.returncode),
                        )
                        if direct_host_refused:
                            raise VCenterBackupError(_direct_host_access_refused_message(datastore_path, host))
                        raise VCenterBackupError(f"Disk backup failed for {datastore_path}: {failure}")

                    disk_duration = time.time() - disk_start_time
                    logger.info("Successfully backed up disk %d in %.2f seconds.", index, disk_duration)

                    disk_logical_bytes, disk_stored_bytes = count_tool_sizes(completed.stdout)
                    read_by_disk[index] = disk_logical_bytes if disk_logical_bytes is not None else disk_total_bytes
                    output = {
                        "index": index,
                        "disk_label": disk.get("name") or disk.get("disk_label"),
                        "datastore_path": datastore_path,
                        "transfer_datastore_path": transfer_datastore_path,
                        "logical_bytes": disk_logical_bytes,
                        "stored_bytes": disk_stored_bytes,
                        "compression_ratio": _compression_ratio(disk_logical_bytes, disk_stored_bytes),
                        "uuid": payload.get("uuid") or disk.get("uuid"),
                        **_disk_size(payload, disk),
                        "source_disk_type_code": (
                            payload.get("source_disk_type_code")
                            if payload.get("source_disk_type_code") is not None
                            else disk.get("source_disk_type_code")
                        ),
                        "source_disk_type_name": (
                            payload.get("source_disk_type_name")
                            or disk.get("source_disk_type_name")
                        ),
                        "source_disk_eager_zeroed": (
                            payload.get("source_disk_eager_zeroed")
                            if payload.get("source_disk_eager_zeroed") is not None
                            else disk.get("source_disk_eager_zeroed")
                        ),
                        **_disk_placement_fields(payload, disk),
                        "change_id": str(
                            (
                                change_id_by_uuid.get(str(payload.get("uuid") or disk.get("uuid") or ""))
                                or change_id_by_datastore_path.get(datastore_path)
                                or {}
                            ).get("change_id")
                            or ""
                        ),
                        "destination_path": "",
                        "storage_mode": "s3" if repository_type == "s3" else "local",
                        "repository_type": repository_type or "local",
                        "repository_id": str(repository.get("id") or "") if isinstance(repository, dict) else "",
                        "abr_path": repository_abr_path,
                        "abr_backup_name": disk_backup_name,
                        **reported_index_digest(_parse_tool_result(completed.stdout)),
                    }
                    _emit_progress(
                        disk_progress,
                        "transfer",
                        progress + progress_span,
                        f"Stored disk {index}/{len(disks)} to repository",
                        worker_mode="vcenter-abr-vmdk-tool",
                        processed_bytes=read_by_disk[index],
                        transferred_bytes=stored_so_far(),
                    )
                    return output

                disk_outputs = move_disks(back_up_disk)

            total_read_bytes = sum(read_by_disk.values())
            total_transferred_bytes = stored_so_far()
            # S3 repositories stream straight to the bucket, so there is no local
            # directory to measure -- fall back to the read-side estimate.
            if repository_type == "s3":
                total_transferred_bytes = total_read_bytes
            # The tool's own counts supersede both of those whenever every disk
            # reported them: they are exact, they exclude the empty blocks the
            # capacity-based estimate counts, and they are the only figures an
            # S3 repository has at all. total_logical_bytes is the real data
            # size behind this backup -- what a restore would write back --
            # against which the stored size gives the compression ratio.
            total_logical_bytes: int | None = None
            if tool_sizes["complete"]:
                total_logical_bytes = int(tool_sizes["logical"])
                total_transferred_bytes = int(tool_sizes["stored"])
            backup_compression_ratio = _compression_ratio(
                total_logical_bytes, total_transferred_bytes
            )
            backup_mode = (
                "incremental-full-fallback"
                if incremental_full_fallback_used
                else "incremental-metadata-fallback" if incremental_metadata_fallback_used
                else "differential" if differential
                else "incremental" if incremental else "full"
            )
            existing_result = task.get("result") if isinstance(task.get("result"), dict) else {}
            resolved_backup_type = str(
                parameters.get("resolved_backup_type")
                or existing_result.get("resolved_backup_type")
                or ("Incremental" if incremental else "ActiveFull")
            )
            resolved_backup_reason = str(
                parameters.get("resolved_backup_reason")
                or existing_result.get("resolved_backup_reason")
                or ("StandardIncremental" if incremental else "FirstRun")
            )
            if incremental_full_fallback_used:
                # The backup tool had no working incremental (.abr) path and fell
                # back to a full legacy VMDK copy -- every byte of the disk was
                # actually written, regardless of what the scheduler originally
                # intended. The catalog must reflect reality here, or the
                # resulting restore point keeps the scheduler's "Incremental"
                # label while being full-sized on disk.
                resolved_backup_type = "ActiveFull"
                resolved_backup_reason = "IncrementalFallbackToFull"
            if vm_config_changed_full_required:
                resolved_backup_type = "ActiveFull"
                resolved_backup_reason = "VmConfigurationChanged"
            if encryption_rotated and not incremental:
                resolved_backup_type = "ActiveFull"
                resolved_backup_reason = "EncryptionKeyChanged"
            if resolved_backup_type != "Incremental":
                partial_disks = [
                    str(output.get("disk_label") or output.get("datastore_path") or output.get("index"))
                    for output in disk_outputs
                    if str(output.get("store_mode") or "") in _DELTA_STORE_MODES
                ]
                if partial_disks:
                    raise VCenterBackupError(
                        f"The {resolved_backup_type} restore point of {vm_name} would hold only the changes since "
                        f"the previous backup for {', '.join(partial_disks)}, so it could not be restored on its "
                        "own; the backup is failed instead of being recorded as a full backup"
                    )
            base_point_id = (
                str(parameters.get("parent_point_id") or "") or None
                if parent_manifest is not None and resolved_backup_type == "Incremental"
                else None
            )
            manifest_payload = {
                "format_version": 1,
                "operation": "vm-backup",
                "backup_mode": backup_mode,
                "resolved_backup_type": resolved_backup_type,
                "resolved_backup_reason": resolved_backup_reason,
                "parent_point_id": base_point_id,
                "hypervisor_kind": "vcenter",
                "hypervisor_id": str(task["hypervisor_id"]),
                "vm_name": vm_name,
                "vm_external_id": vm_resource["external_id"],
                "vm_config": vm_config,
                "transport_mode": transport_mode if vsphere_transport != SOAP else None,
                "vsphere_transport": vsphere_transport,
                "compression_level": compression_level,
                "encryption_enabled": bool(encryption_algorithm),
                "encryption_algorithm": encryption_algorithm,
                "service_type": service_type,
                "incremental": incremental,
                "differential": differential,
                "query_changed_areas_only": query_changed_areas_only,
                "incremental_fallback_full": incremental_fallback_full,
                "incremental_fallback_metadata": incremental_fallback_metadata,
                "incremental_full_fallback_used": incremental_full_fallback_used,
                "incremental_metadata_fallback_used": incremental_metadata_fallback_used,
                "vm_config_changed_full_required": vm_config_changed_full_required,
                "vm_config_change_reason": vm_config_change_reason,
                "cbt_enabled": cbt_enabled,
                "consistency": snapshot_consistency["consistency"],
                "consistency_reason": snapshot_consistency["consistency_reason"],
                "snapshot_name": snapshot_name,
                "snapshot_moref": snapshot_moref,
                "disks": disk_outputs,
                "skipped_disks": skipped_disks,
                "storage_layout": storage_layout,
                "job_id": str(task.get("job_id") or ""),
                "job_name": str((JOBS.get(str(task.get("job_id") or "")) or {}).get("name") or ""),
                "repository_id": str(repository.get("id") or "") if isinstance(repository, dict) else "",
                "repository_type": repository_type or "local",
                "storage_mode": "s3" if repository_type == "s3" else "local",
                "repository_storage_path": repository_abr_path if repository_type == "s3" else str(task_root),
                "backup_root": str(task_root),
                "processed_bytes": total_read_bytes,
                "transferred_bytes": total_transferred_bytes,
                "logical_bytes": total_logical_bytes,
                "compression_ratio": backup_compression_ratio,
                "created_at": utc_now(),
            }
            manifest_payload = session_manifests.complete_manifest(
                manifest_payload,
                task=task,
                repository=repository,
                abr_path=repository_abr_path,
                point_id=session_manifests.new_point_id(task),
                parent=parent_point if base_point_id else None,
            )
            manifest_state = session_manifests.write_session_manifest(
                repository, repository_abr_path, manifest_payload, written_backup_names, tool_path=tool_path
            )
            try:
                make_durable(task_root, up_to=destination_root)
            except OSError as exc:
                raise VCenterBackupError(
                    f"The backup of {vm_name} was written but could not be flushed to stable storage in "
                    f"{task_root}: {exc}. It is not kept, so a crash cannot leave a restore point with empty files."
                ) from exc
            pending = session_manifests.pending_warning(manifest_state)
            if pending:
                logger.warning("Backup session %s: %s", task.get("id"), pending["message"])
                try:
                    _emit_progress(
                        progress_callback,
                        "finalize",
                        91,
                        pending["message"],
                        worker_mode="vcenter-abr-vmdk-tool",
                        log_level="warn",
                        warning={**pending, "vm_name": vm_name},
                    )
                except TaskStopRequested:
                    stop_requested_after_completion = True
            session_lock_state, stopped = _lock_session(repository, task_root, progress_callback, vm_name)
            stop_requested_after_completion = stop_requested_after_completion or stopped

            try:
                _emit_progress(
                    progress_callback,
                    "finalize",
                    92,
                    f"Removing snapshot {snapshot_name}",
                    worker_mode="vcenter-abr-vmdk-tool",
                    processed_bytes=total_read_bytes,
                    transferred_bytes=total_transferred_bytes,
                )
            except TaskStopRequested:
                stop_requested_after_completion = True
                logger.info(
                    "Stop requested for backup task %s after its data was already complete; "
                    "keeping the backup instead of discarding it.",
                    task.get("id"),
                )
            # The backup is stored with its manifest. What is left only tidies up the VM, so its failure must not reach
            # the handlers below, which discard the backup.
            node.stop_check = None
            try:
                node.remove_snapshot(vm_name, snapshot_name)
            except Exception as exc:
                logger.warning(
                    "Backup task %s is complete, but its snapshot %s of VM %s could not be removed: %s. "
                    "Trying once more with a new session.",
                    task.get("id"),
                    snapshot_name,
                    vm_name,
                    exc,
                )
            else:
                logger.info(
                    "Backup snapshot %s removed for VM %s",
                    snapshot_name,
                    vm_name,
                )
                snapshot_name = None
                _record_backup_snapshot(progress_callback, vm_name, None)
                _release_access_lock(node, task, progress_callback, vm_name, access_lock_moref, _endpoint_name(service_type))
                access_lock_moref = None
                _consolidate_disks(node, task, progress_callback, vm_name)

        if not stop_requested_after_completion and cancel_requested(task_id):
            stop_requested_after_completion = True
            logger.info(
                "Stop requested for backup task %s after its data was already complete; "
                "keeping the backup instead of discarding it.",
                task.get("id"),
            )

        total_duration = time.time() - start_time
        logger.info(
            "Backup completed for VM %s with %d disk(s) in %.2f seconds.",
            vm_name,
            len(disk_outputs),
            total_duration
        )
        outcome = {
            "operation": "backup",
            "worker_mode": "vcenter-abr-vmdk-tool",
            "hypervisor_kind": "vcenter",
            "vm_name": vm_name,
            "vm_external_id": vm_resource["external_id"],
            "backup_mode": backup_mode,
            "resolved_backup_type": resolved_backup_type,
            "resolved_backup_reason": resolved_backup_reason,
            "parent_point_id": base_point_id,
            "incremental": incremental,
            "differential": differential,
            "query_changed_areas_only": query_changed_areas_only,
            "incremental_fallback_full": incremental_fallback_full,
            "incremental_fallback_metadata": incremental_fallback_metadata,
            "incremental_full_fallback_used": incremental_full_fallback_used,
            "incremental_metadata_fallback_used": incremental_metadata_fallback_used,
            "vm_config_changed_full_required": vm_config_changed_full_required,
            "vm_config_change_reason": vm_config_change_reason,
            "cbt_enabled": cbt_enabled,
            "consistency": snapshot_consistency["consistency"],
            "consistency_reason": snapshot_consistency["consistency_reason"],
            "snapshot_removed": snapshot_name is None,
            "stop_requested_after_completion": stop_requested_after_completion,
            "backup_root": str(task_root),
            "session_lock": session_lock_state,
            "point_id": manifest_payload.get("point_id"),
            "session": manifest_payload.get("session") or "",
            **manifest_state,
            "repository_id": str(repository.get("id") or "") if isinstance(repository, dict) else "",
            "repository_type": repository_type or "local",
            "storage_mode": "s3" if repository_type == "s3" else "local",
            "repository_storage_path": repository_abr_path if repository_type == "s3" else str(task_root),
            "immutability_generation": (
                _resolve_immutability_plan(task, REPOSITORIES[str(repository.get("id") or "")])
                if repository_type == "s3" and str(repository.get("id") or "") in REPOSITORIES
                else None
            ),
            "vm_config": vm_config,
            "disk_count": len(disk_outputs),
            "disks": disk_outputs,
            "skipped_disks": skipped_disks,
            "storage_layout": storage_layout,
            "transport_mode": transport_mode if vsphere_transport != SOAP else None,
            "vsphere_transport": vsphere_transport,
            "compression_level": compression_level,
            "encryption_enabled": bool(encryption_algorithm),
            "encryption_algorithm": encryption_algorithm,
            "service_type": service_type,
            "processed_bytes": total_read_bytes,
            "transferred_bytes": total_transferred_bytes,
            "logical_bytes": total_logical_bytes,
            "compression_ratio": backup_compression_ratio,
            "finished_at": utc_now(),
        }
        return outcome
    except ProcessCancelled as exc:
        logger.info(
            "Backup task %s stopped; discarding the backup data it had written.", task.get("id")
        )
        stranded = _discard_task_backups(
            repository, repository_abr_path, written_backup_names, task_root, destination_root
        )
        raise TaskStopRequested(
            _stop_message(stranded, repository_abr_path, task_root)
        ) from exc
    except TaskStopRequested:
        logger.info(
            "Backup task %s stopped; discarding the backup data it had written.", task.get("id")
        )
        stranded = _discard_task_backups(
            repository, repository_abr_path, written_backup_names, task_root, destination_root
        )
        raise TaskStopRequested(_stop_message(stranded, repository_abr_path, task_root)) from None
    except Exception as exc:
        logger.exception("Task %s failed critically during vCenter interaction: %s", task.get("id"), exc)
        refusal = _license_refusal(exc, data_host if data_host and service_type == "VirtualCenter" else host)
        if progress_callback is not None:
            try:
                progress_callback(
                    {
                        "stage": "cleanup",
                        "message": _cleanup_message(refusal or exc),
                        "updated_at": utc_now(),
                        "worker_mode": "vcenter-abr-vmdk-tool",
                    }
                )
            except Exception:
                logger.debug("Could not announce the cleanup of task %s", task.get("id"), exc_info=True)
        _discard_task_backups(repository, repository_abr_path, written_backup_names, task_root, destination_root)
        if refusal is not None:
            raise refusal from exc
        changes, place = _vm_changes_during_backup(
            host, username, password, port, verify_ssl, vm_name, watch_moref, watch_since, silence
        )
        if changes:
            raise VCenterBackupError(_vm_changes_message(vm_name, changes, exc, place)) from exc
        raise
    finally:
        if snapshot_name:
            try:
                try:
                    _emit_progress(
                        progress_callback,
                        "cleanup",
                        96,
                        f"Removing snapshot {snapshot_name}",
                        worker_mode="vcenter-abr-vmdk-tool",
                    )
                except TaskStopRequested:
                    pass
                with VCenterNode(host, username, password, port=port, verify_ssl=verify_ssl, silence=silence) as node:
                    node.use_vm(vm_name, **{**vm_identity, "moref": session_moref})
                    if snapshot_unfinished:
                        node.wait_for_snapshot_creation(vm_name)
                    node.remove_snapshot(vm_name, snapshot_name)
                    outcome["snapshot_removed"] = True
                    _consolidate_disks(node, task, progress_callback, vm_name)
                logger.info(
                    "Backup snapshot %s removed for VM %s",
                    snapshot_name,
                    vm_name,
                )
                _record_backup_snapshot(progress_callback, vm_name, None)
            except Exception as exc:
                reason = str(exc).rstrip(". ") or type(exc).__name__
                message = (
                    f"Backup snapshot {snapshot_name} of VM {vm_name} could not be removed: {reason}. "
                    "The next backup of this VM removes it"
                )
                logger.warning("%s (task %s)", message, task.get("id"))
                try:
                    _emit_progress(
                        progress_callback,
                        "cleanup",
                        96,
                        message,
                        worker_mode="vcenter-abr-vmdk-tool",
                        warning={"code": "snapshot_left", "message": message, "vm_name": vm_name, "snapshot_name": snapshot_name},
                    )
                except TaskStopRequested:
                    pass
        if access_lock_moref:
            try:
                with VCenterNode(host, username, password, port=port, verify_ssl=verify_ssl, silence=silence) as node:
                    _release_access_lock(node, task, progress_callback, vm_name, access_lock_moref, _endpoint_name(service_type))
            except Exception as exc:
                _access_lock_not_released(task, progress_callback, vm_name, access_lock_moref, exc, _endpoint_name(service_type))
