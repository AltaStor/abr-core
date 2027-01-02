# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Back up a Hyper-V VM into a repository with abr-vhdx-tool.

The flow follows run_vcenter_backup step for step, in Hyper-V terms:

1. Check the VM can be checkpointed now (state, pending merges), and remove
   any recovery checkpoint an interrupted backup of it left behind.
2. Take a recovery checkpoint -- application consistent through the guest's
   VSS when it is running, crash consistent otherwise or as a fallback. The
   disks it refers to stay as they are from then on; the VM writes to new
   differencing disks.
3. Back each of the checkpoint's disks up with abr-vhdx-tool on the VM's node,
   which reads it through the Windows virtual disk service: in full, or, for
   an incremental, only what resilient change tracking (RCT) reports as
   changed since the RCT id the previous backup recorded for that disk. When
   RCT can no longer tell (a disk that was moved, merged or replaced), the run
   starts over as a full backup. A disk whose files Hyper-V moves during the
   run is read from its new place.
4. Turn the checkpoint into a reference point, which keeps the change tracking
   position the next incremental starts from; remove the reference point of
   the backup before; write the manifest.

A failed run removes the checkpoint and what it had written. The previous
backup's reference point stays, so the next incremental still has a position.
"""

from __future__ import annotations

import errno
import logging
import re
import shutil
import functools
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterable, NamedTuple

from ...core.mongo_db_wrapper import HYPERVISORS, REPOSITORIES, RESOURCES_BY_HV
from ...core.progress_limits import progress_timeout_seconds
from ...core.storage_tool import (
    FILE_ENDS_THERE,
    StorageToolError,
    condense_disk_tool_message,
    describe_bytes,
    disk_tool_immutability_args,
    ensure_private_directory,
    extract_s3_config,
    filesystem_free_bytes,
    is_s3_repository,
    make_durable,
    remove_disk_tool_backup,
    reported_index_digest,
    remove_empty_parents,
)
from ...core.server_defaults import env_int
from ...core.subprocess_util import ProcessCancelled
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...core.utils import utc_now
from ...services import session_lock, session_manifests
from ...services.backup_mode import (
    describe_backup_kind,
    encryption_changed_since_last_backup,
    resolve_job_backup_mode,
)
from ..vcenter.vcenter_backup import (
    VCenterBackupError,
    _compression_ratio,
    _discard_task_backups,
    _emit_progress,
    _record_backup_snapshot,
    _resolve_backup_storage_layout,
    bound_parent_point,
    _resolve_compression_level,
    _resolve_encryption_settings,
    _resolve_immutability_plan,
    _resolve_parent_disk_entry,
    _resolve_parent_manifest,
    _resolve_repository,
    removed_repository_message,
    _resolve_tool_timeout_seconds,
    _sanitize_name,
    _stop_message,
)
from . import disk_lanes, storage_move, vhdx_tool
from .hyperv import (
    QUIESCABLE_STATES,
    DiskToolStalledError,
    HyperVError,
    HyperVNode,
    HyperVUnreachableError,
    node_options,
    protocol_recorder,
    reconnect_seconds,
)

logger = logging.getLogger(__name__)

WORKER_MODE = "hyperv-abr-vhdx-tool"
HYPERVISOR_KIND = "hyper-v"

ProgressCallback = Callable[[dict[str, object]], None] | None

CONSISTENCY_CHOICES = ("application", "crash")
REPOSITORY_CHECK_TIMEOUT_SECONDS = 120


class HyperVBackupError(RuntimeError):
    pass


_WRITE_FAILED = re.compile(
    r"write error|no space left|not enough space|disk full|ENOSPC|failed to save data range"
    r"|writing \d+ bytes to '.*?' failed|writing '.*?' failed when it was closed|failed to create file '",
    re.IGNORECASE,
)
_NO_SPACE = re.compile(r"no space left|not enough space|disk full|ENOSPC", re.IGNORECASE)
_NETWORK_LOST = re.compile(
    r"network name is no longer available|network path was not found|semaphore timeout|unexpected network error"
    r"|network location cannot be reached|connection was forcibly closed|network connection was aborted"
    r"|cannot open the repository share .*\(error (?:51|53|54|59|64|121|1203|1222|1225|1231|1232|1236|1311)\)",
    re.IGNORECASE,
)
_READ_FAILED = re.compile(
    r"error reading file|failed to read from data file|failed to load data range|read error|reading \d+ bytes at \d+(?: of '.*?')? failed",
    re.IGNORECASE,
)
_DATA_DAMAGED = re.compile(
    r"CRC32C mismatch|ZSTD decompression error|(?:stored|decompressed) size mismatch"
    rf"|failed, after \d+ bytes: {FILE_ENDS_THERE}",
    re.IGNORECASE,
)
_DATA_CUT_SHORT = re.compile(rf"{FILE_ENDS_THERE}|failed to read from data file", re.IGNORECASE)
_TARGET_UNWRITTEN = re.compile(r"failed to write \d+ bytes at offset", re.IGNORECASE)
_KEY_REFUSED = re.compile(r"failed to decrypt backup chunk \d+", re.IGNORECASE)
_STORAGE_UNOPENED = re.compile(r"failed to initialize 'file' backup storage", re.IGNORECASE)
_RANGE_LOST = re.compile(r"failed to load data range", re.IGNORECASE)
_S3_NETWORK = re.compile(
    r"network error|couldn't connect|could not connect|failed to connect|connection refused|connection reset"
    r"|timed out|timeout was reached|could not resolve host",
    re.IGNORECASE,
)
_S3_ENDPOINT = re.compile(r"at endpoint (\S+?):?\s", re.IGNORECASE)
_FAILED_AT_OFFSET = re.compile(r"at offset (\d+)", re.IGNORECASE)
_TOOL_WRITE_COUNT = re.compile(r"\s*Write error, expected \d+ bytes, written \d+ bytes!;?", re.IGNORECASE)
NEARLY_FULL_BYTES = 64 * 1024 * 1024
STORAGE_PROBE_TIMEOUT_SECONDS = 60
STORAGE_PROBE_PAUSE_SECONDS = 5


def _repository_free_bytes(repository: dict[str, Any], folder: str | None = None) -> int | None:
    if is_s3_repository(repository):
        return None
    root = str(folder or repository.get("path") or "").strip()
    return filesystem_free_bytes(root) if root else None


def out_of_space_message(
    repository: dict[str, Any],
    free_bytes: int | None,
    *,
    free_at_start: int | None = None,
    needed_bytes: int | None = None,
    folder: str | None = None,
) -> str:
    name = str(repository.get("name") or repository.get("id") or "the destination")
    root = str(folder or repository.get("path") or "").strip()
    where = f"repository {name!r}" + (f" at {root}" if root else "")
    figures = [f"{describe_bytes(free_bytes)} free"] if free_bytes is not None else []
    if free_at_start is not None:
        figures.append(f"{describe_bytes(free_at_start)} free when this disk started")
    if needed_bytes:
        figures.append(f"the disk takes {describe_bytes(needed_bytes)} on the host before compression")
    free = f" ({'; '.join(figures)})" if figures else ""
    return f"The {where} ran out of space{free}. Free space in that filesystem, or point the job at another repository"


def out_of_space_detail(
    repository: dict[str, Any],
    tool_error: str,
    free_before: int | None,
    needed_bytes: int | None = None,
    folder: str | None = None,
) -> str | None:
    if not _WRITE_FAILED.search(tool_error or ""):
        return None
    free_now = _repository_free_bytes(repository, folder)
    if not _NO_SPACE.search(tool_error) and (free_now is None or free_now >= NEARLY_FULL_BYTES):
        return None
    return out_of_space_message(
        repository, free_now, free_at_start=free_before, needed_bytes=needed_bytes, folder=folder
    )


def filled_before_failing(tool_error: str, free_before: int | None) -> bool:
    offset = _FAILED_AT_OFFSET.search(tool_error or "")
    return free_before is not None and offset is not None and free_before <= int(offset.group(1))


def without_write_count(tool_error: str) -> str:
    return _TOOL_WRITE_COUNT.sub("", tool_error or "").strip(" ;")


class LostStorage(NamedTuple):
    what: str
    regain: str
    wait: str
    back: str
    comes_back: str
    peer: str


def s3_endpoint(repository: dict[str, Any], tool_error: str = "") -> str:
    named = _S3_ENDPOINT.search(tool_error or "")
    if named:
        return named.group(1).rstrip(".,;:")
    config = extract_s3_config(repository)
    if config.get("endpoint_url"):
        return str(config["endpoint_url"])
    return f"of bucket {config['bucket']}" if config.get("bucket") else "of the repository"


def s3_unreachable(repository: dict[str, Any], tool_error: str) -> bool:
    return is_s3_repository(repository) and bool(_S3_NETWORK.search(tool_error or ""))


def _lost_share(repository: dict[str, Any], storage_env: dict[str, str]) -> LostStorage | None:
    share = str(storage_env.get("ABR_SMB_SHARE") or vhdx_tool.windows_share(repository) or "")
    if not share:
        return None
    return LostStorage(f"the repository share {share}", "open", "open", "opened", "opens", "the file server")


def lost_storage(repository: dict[str, Any], storage_env: dict[str, str], tool_error: str) -> LostStorage | None:
    if is_s3_repository(repository):
        if not s3_unreachable(repository, tool_error):
            return None
        return LostStorage(
            f"the S3 storage {s3_endpoint(repository, tool_error)}", "reach", "answer", "answered", "answers", "the S3 storage"
        )
    if not (_WRITE_FAILED.search(tool_error or "") or _NETWORK_LOST.search(tool_error or "")):
        return None
    return _lost_share(repository, storage_env)


def lost_storage_reading(repository: dict[str, Any], storage_env: dict[str, str], tool_error: str) -> LostStorage | None:
    if is_s3_repository(repository):
        return lost_storage(repository, storage_env, tool_error)
    if not (_READ_FAILED.search(tool_error or "") or _NETWORK_LOST.search(tool_error or "")):
        return None
    return _lost_share(repository, storage_env)


def _named_in(rule: re.Pattern[str], lines: Iterable[str]) -> str:
    told = [condense_disk_tool_message(line) for line in lines]
    found = [line for line in told if rule.search(line)]
    others = [line for line in told if line not in found and not _RANGE_LOST.search(line)]
    if any(FILE_ENDS_THERE in line for line in found):
        others = [line for line in others if not _DATA_CUT_SHORT.search(line)]
    if not found or any(lost.search(line) for line in others for lost in (_READ_FAILED, _NETWORK_LOST, _S3_NETWORK)):
        return ""
    unwritten = [line.rstrip(".") for line in others if _WRITE_FAILED.search(line) or _TARGET_UNWRITTEN.search(line)]
    return "; ".join([found[0].rstrip("!"), *unwritten])


def damaged_data(lines: Iterable[str]) -> str:
    return _named_in(_DATA_DAMAGED, lines)


def refused_key(lines: Iterable[str]) -> str:
    return _named_in(_KEY_REFUSED, lines)


def _out_of_space_error(repository: dict[str, Any], exc: OSError) -> HyperVBackupError | None:
    if exc.errno != errno.ENOSPC:
        return None
    return HyperVBackupError(out_of_space_message(repository, _repository_free_bytes(repository)))


DISCARD_RETRY_PAUSE_SECONDS = 2


def remove_session_folder(folder: Path, seconds: int) -> str:
    deadline = time.monotonic() + max(0, seconds)
    while True:
        try:
            shutil.rmtree(folder)
            return ""
        except FileNotFoundError:
            return ""
        except OSError as exc:
            reason = f"{exc.strerror} ({exc.filename})" if exc.strerror and exc.filename else str(exc)
        if time.monotonic() >= deadline:
            return reason
        time.sleep(DISCARD_RETRY_PAUSE_SECONDS)


def _discard_session(
    repository: dict[str, Any],
    abr_path: str,
    written_backup_names: list[str],
    task_root: Path,
    destination_root: Path,
) -> tuple[list[str], str]:
    stranded = _discard_task_backups(repository, abr_path, written_backup_names, task_root, destination_root)
    if is_s3_repository(repository):
        return stranded, ""
    reason = remove_session_folder(task_root, env_int("ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS", minimum=0))
    if not reason:
        remove_empty_parents(task_root.parent, below=destination_root)
    return stranded, reason


def _left_data_message(task_root: Path, reason: str) -> str:
    return (
        f"What this session had written could not be removed from {task_root}: {reason}. "
        "The next backup of this job removes it"
    )


def _record_left_data(
    progress_callback: ProgressCallback, repository: dict[str, Any], task_root: Path, reason: str, *, warn: bool
) -> None:
    logger.error("Hyper-V backup left %s behind: %s", task_root, reason)
    if progress_callback is None:
        return
    payload: dict[str, object] = {
        "updated_at": utc_now(),
        "left_session_data": {"path": str(task_root), "repository_id": str(repository.get("id") or ""), "reason": reason},
    }
    if warn:
        payload.update({"message": _left_data_message(task_root, reason), "log_level": "warn"})
    else:
        payload["log_entry"] = False
    try:
        progress_callback(payload)
    except TaskStopRequested:
        pass


def _stopped(
    progress_callback: ProgressCallback,
    repository: dict[str, Any],
    abr_path: str,
    written_backup_names: list[str],
    task_root: Path,
    destination_root: Path,
) -> str:
    stranded, reason = _discard_session(repository, abr_path, written_backup_names, task_root, destination_root)
    message = _stop_message(stranded, abr_path, task_root)
    if not reason:
        return message
    _record_left_data(progress_callback, repository, task_root, reason, warn=False)
    return f"{message}. {_left_data_message(task_root, reason)}"


def _remove_left_session_data(
    task: dict[str, Any], repository: dict[str, Any], progress_callback: ProgressCallback
) -> None:
    from ...services.backup_catalog import forget_left_session_data, left_session_data

    if is_s3_repository(repository):
        return
    root = Path(str(repository.get("path") or "")).expanduser().resolve()
    try:
        pending = left_session_data(str(task.get("job_id") or ""), exclude_task_id=str(task.get("id") or ""))
    except Exception:
        logger.exception("Could not look up what earlier sessions of job %s left in its repository", task.get("job_id"))
        return
    for task_id, entry in pending:
        folder = Path(str(entry.get("path") or ""))
        if str(entry.get("repository_id") or "") != str(repository.get("id") or ""):
            continue
        if folder.name != task_id or root not in folder.resolve().parents:
            continue
        reason = remove_session_folder(folder, 0)
        if reason:
            _warn(
                progress_callback,
                "prepare",
                6,
                f"Could not remove what session {task_id} left in {folder}: {reason}. The next backup tries again",
                code="session_leftover_kept",
                vm_name=_task_vm_name(task),
            )
            continue
        remove_empty_parents(folder.parent, below=root)
        _emit(progress_callback, "prepare", 6, f"Removed what session {task_id} left in {folder} when it ended")
        forget_left_session_data(task_id)


def _make_task_root(repository: dict[str, Any], task_root: Path) -> None:
    """Make the session folder through this server's own mount, and in lock mode open it for the host account."""
    try:
        ensure_private_directory(task_root)
    except OSError as exc:
        error = _out_of_space_error(repository, exc)
        if error is None:
            raise
        raise error from exc
    try:
        session_lock.open_task_session(repository, task_root)
    except session_lock.SessionLockError as exc:
        raise HyperVBackupError(str(exc)) from exc


def _lock_session(
    repository: dict[str, Any], task_root: Path, warnings: list[str], progress_callback: ProgressCallback, vm_name: str
) -> dict[str, Any] | None:
    """Lock a written session against the host account; a lock that fails keeps the backup with a warning."""
    state = session_lock.lock_task_session(repository, task_root)
    warning = session_lock.lock_warning(state)
    if warning:
        warnings.append(warning)
        _warn(progress_callback, "finalize", 96, warning, code="session_lock_failed", vm_name=vm_name)
    elif session_lock.lock_message(state):
        _emit(progress_callback, "finalize", 96, str(session_lock.lock_message(state)))
    return state


def lost_host(exc: BaseException) -> HyperVUnreachableError | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, HyperVUnreachableError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def lost_host_message(lost: HyperVUnreachableError, vm_name: str) -> str:
    over = f" ({lost.protocol.upper()}, port {', '.join(str(port) for port in lost.ports)})" if lost.protocol else ""
    detail = lost.detail or "it did not answer"
    return f"Cannot reach Hyper-V host {lost.host} over WinRM{over} while backing up {vm_name}: {detail}"


def _emit(progress_callback: ProgressCallback, stage: str, progress: int, message: str, **extra: object) -> None:
    _emit_progress(progress_callback, stage, progress, message, worker_mode=WORKER_MODE, **extra)


def _warn(
    progress_callback: ProgressCallback,
    stage: str,
    progress: int,
    message: str,
    *,
    code: str,
    vm_name: str,
    **extra: object,
) -> None:
    logger.warning("%s", message)
    _emit(progress_callback, stage, progress, message, log_level="warn", warning={"code": code, "message": message, "vm_name": vm_name}, **extra)


def _task_vm_name(task: dict[str, Any]) -> str:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    return str(parameters.get("vm_name") or task.get("resource_external_id") or "")


def _gib(value: int | float | None) -> str:
    return "unknown" if value is None else f"{float(value) / 1024**3:.2f} GiB"


def _get_hypervisor(task: dict[str, Any]) -> dict[str, Any]:
    hypervisor_id = str(task.get("hypervisor_id", ""))
    hypervisor = HYPERVISORS.get(hypervisor_id)
    if not hypervisor:
        raise HyperVBackupError(f"Hypervisor not found: {hypervisor_id}")
    if hypervisor.get("kind") != HYPERVISOR_KIND:
        raise HyperVBackupError(
            f"Hyper-V backup needs a Hyper-V inventory, got {hypervisor.get('kind')!r}"
        )
    return hypervisor


def _resolve_backup_target(task: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    hypervisor_id = str(task.get("hypervisor_id") or "")
    resource_type = str(task.get("resource_type") or "")
    external_id = str(task.get("resource_external_id") or "")
    resources = RESOURCES_BY_HV.get(hypervisor_id, {})
    resource = resources.get((resource_type, external_id))
    if not resource:
        raise HyperVBackupError(
            f"{resource_type} {external_id} is no longer in the inventory of this Hyper-V host. Run "
            "inventory rescan if it is still there; if it has been deleted, it cannot be backed up"
        )
    if resource_type == "virtual_machine":
        return resource, []
    if resource_type == "disk":
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        vm_id = str(payload.get("vm_id") or "")
        vm_resource = resources.get(("virtual_machine", vm_id))
        if not vm_resource:
            raise HyperVBackupError(
                f"The VM of disk {external_id} is no longer in the inventory; run inventory rescan"
            )
        return vm_resource, [resource]
    raise HyperVBackupError(f"Hyper-V backup does not support resource type {resource_type!r}")


def _choice(parameters: dict[str, Any], key: str, allowed: tuple[str, ...], default: str) -> str:
    value = str(parameters.get(key) or default).strip().lower()
    if value not in allowed:
        raise HyperVBackupError(f"parameters.{key} must be one of: {', '.join(allowed)}")
    return value


def _flag(parameters: dict[str, Any], key: str, default: bool) -> bool:
    value = parameters.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def connection_settings(hypervisor: dict[str, Any]) -> dict[str, Any]:
    metadata = hypervisor.get("metadata") if isinstance(hypervisor.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    host = str(metadata.get("host") or "")
    username = str(credentials.get("username") or "")
    password = str(credentials.get("password") or "")
    if not host or not username or not password:
        raise HyperVBackupError("Saved Hyper-V registration is missing host or credentials")
    return {
        "host": host,
        "user": username,
        "password": password,
        "hypervisor_id": str(hypervisor.get("id") or ""),
        **node_options(metadata),
    }


def open_node(connection: dict[str, Any]) -> HyperVNode:
    return HyperVNode(
        connection["host"],
        connection["user"],
        connection["password"],
        port=connection["port"],
        verify_ssl=connection["verify_ssl"],
        protocol=connection.get("protocol"),
        on_protocol_detected=protocol_recorder(str(connection.get("hypervisor_id") or "")),
        kerberos_names=connection.get("kerberos_names"),
    )


def _remove_stranded_checkpoints(
    node: HyperVNode, task: dict[str, Any], vm_id: str, progress_callback: ProgressCallback
) -> None:
    from ...services.backup_catalog import forget_task_backup_snapshot, stranded_backup_snapshots

    try:
        pending = stranded_backup_snapshots(
            str(task.get("hypervisor_id") or ""), vm_id, exclude_task_id=str(task.get("id") or "")
        )
    except Exception:
        logger.exception("Could not look up checkpoints left by interrupted backups of VM %s", vm_id)
        return
    for task_id, checkpoint_id in pending:
        _emit(
            progress_callback,
            "snapshot",
            12,
            f"Removing recovery checkpoint {checkpoint_id} left behind by interrupted session {task_id}",
        )
        try:
            node.remove_snapshot(vm_id, checkpoint_id)
        except Exception as exc:
            _warn(
                progress_callback,
                "snapshot",
                12,
                f"Could not remove recovery checkpoint {checkpoint_id} left by interrupted session {task_id}: {exc}",
                code="checkpoint_left",
                vm_name=_task_vm_name(task),
            )
            continue
        forget_task_backup_snapshot(task_id)


def checkpoint_room(
    disks: list[dict[str, Any]], vm_name: str, node: str, floor: int, percent: int
) -> tuple[str | None, list[str]]:
    """Whether the volumes of a running VM's disks have room for a backup: why it cannot start, and warnings.

    While a backup holds its recovery checkpoint the guest writes to new files beside the disks, and they are merged
    back at the end. A volume that fills in that time stops every VM on it.
    A volume that does not tell its free space is not checked.
    """
    volumes: dict[str, dict[str, Any]] = {}
    for disk in disks:
        if not disk.get("known") or not disk.get("volume"):
            continue
        entry = volumes.setdefault(
            str(disk["volume"]).lower(), {"volume": disk["volume"], "free": disk["free"], "size": 0, "slots": []}
        )
        entry["free"] = min(int(entry["free"]), int(disk["free"]))
        entry["size"] += int(disk.get("size") or 0)
        entry["slots"].append(str(disk.get("slot") or ""))
    refusals: list[str] = []
    warnings: list[str] = []
    for entry in volumes.values():
        size, free = int(entry["size"]), int(entry["free"])
        if size <= 0:
            continue
        where = f"Volume {entry['volume']} on {node}, which holds disk(s) {', '.join(entry['slots'])} of {vm_name},"
        if free < min(floor, size):
            refusals.append(
                f"{where} has only {_gib(free)} free: too little for what the guest writes there while the backup "
                "holds its checkpoint"
            )
        elif free * 100 < size * percent:
            warnings.append(
                f"{where} has {_gib(free)} free, less than {percent}% of the size of those disks ({_gib(size)}). The "
                "guest writes to new files there while the backup holds its checkpoint: if the volume fills, the VMs "
                "on it stop"
            )
    if refusals:
        return "; ".join(refusals) + ". Free room on the volume, or move the VM's disks, and run the backup again", warnings
    return None, warnings


def _check_checkpoint_room(
    node: HyperVNode, vm_id: str, vm_name: str, source_node: str, warnings: list[str], progress_callback: ProgressCallback
) -> None:
    try:
        disks = node.disk_volumes(vm_id)
    except HyperVError as exc:
        logger.warning("Could not read the free space of the volumes of VM %s on %s: %s", vm_name, source_node, exc)
        return
    refusal, low = checkpoint_room(
        disks,
        vm_name,
        source_node,
        env_int("ALTASTOR_HYPERV_CHECKPOINT_MIN_FREE_MIB", minimum=0) << 20,
        env_int("ALTASTOR_HYPERV_CHECKPOINT_WARN_PERCENT", minimum=0),
    )
    if refusal:
        raise HyperVBackupError(refusal)
    for message in low:
        _warn(progress_callback, "prepare", 13, message, code="checkpoint_room_low", vm_name=vm_name)
        warnings.append(message)


def _requested(disks: list[dict[str, Any]], requested_disks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not requested_disks:
        return disks
    slots = set()
    paths = set()
    for resource in requested_disks:
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        if payload.get("controller"):
            slots.add(str(payload["controller"]).lower())
        if payload.get("datastore_path"):
            paths.add(str(payload["datastore_path"]).lower())
    chosen = [
        disk
        for disk in disks
        if disk["slot"].lower() in slots
        or disk["checkpoint_path"].lower() in paths
        or any(path.lower() in paths for path in disk["chain_paths"])
    ]
    if not chosen:
        raise HyperVBackupError("The requested disk is no longer attached to the VM; run inventory rescan")
    return chosen


def _backup_name(index: int, disk: dict[str, Any]) -> str:
    """Stable from one backup of a disk to the next: a synthetic full pairs a
    disk's backups along the chain by this name."""
    stem = PureWindowsPath(disk["datastore_path"]).stem if disk["datastore_path"] else f"disk-{index}"
    return f"{index:02d}-{_sanitize_name(stem or f'disk-{index}')}.vhdx"


def _storage_mode(repository: dict[str, Any]) -> str:
    return "s3" if is_s3_repository(repository) else "local"


def _repository_label(repository: dict[str, Any], abr_path: str) -> str:
    name = str(repository.get("name") or repository.get("id") or "repository")
    if not is_s3_repository(repository):
        return f"{name} (folder {abr_path}, shared to the hosts as {vhdx_tool.windows_share(repository)})"
    bucket = str(extract_s3_config(repository).get("bucket") or "")
    return f"{name} (S3 bucket {bucket}, path {abr_path})"


def _previous_manifest(
    *, parameters: dict[str, Any], vm_name: str, vm_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        return _resolve_parent_manifest(parameters=parameters, vm_name=vm_name, vm_external_id=vm_id)
    except VCenterBackupError:
        return None, None


def _change_ids(
    disks: list[dict[str, Any]], parent: dict[str, Any] | None
) -> tuple[dict[str, str], list[str], list[tuple[str, int, int]]]:
    """Each disk's RCT id from the previous backup, the disks that have
    none to chain onto, and the disks whose size changed since."""
    found: dict[str, str] = {}
    missing: list[str] = []
    resized: list[tuple[str, int, int]] = []
    for index, disk in enumerate(disks, start=1):
        entry = None
        if parent is not None:
            try:
                entry = _resolve_parent_disk_entry(
                    parent, datastore_path=disk["datastore_path"], uuid=disk["uuid"], index=index
                )
            except VCenterBackupError:
                entry = None
        change_id = str((entry or {}).get("change_id") or "").strip()
        recorded = int((entry or {}).get("capacity_bytes") or 0)
        current = int(disk.get("capacity_bytes") or 0)
        if change_id and recorded and current and recorded != current:
            resized.append((disk["slot"], recorded, current))
        elif change_id:
            found[disk["slot"]] = change_id
        else:
            missing.append(disk["slot"])
    return found, missing, resized


def run_hyperv_backup(
    task: dict[str, Any],
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    start_time = time.time()
    hypervisor = _get_hypervisor(task)
    connection = connection_settings(hypervisor)
    vm_resource, requested_disks = _resolve_backup_target(task)
    vm_id = str(vm_resource.get("external_id") or "")
    vm_name = str(vm_resource.get("name") or vm_id)
    vm_payload = vm_resource.get("payload") if isinstance(vm_resource.get("payload"), dict) else {}
    task_id = str(task.get("id") or "")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}

    consistency = _choice(parameters, "hyperv_consistency", CONSISTENCY_CHOICES, "application")
    on_quiesce_failure = str(parameters.get("on_quiesce_failure") or "").strip().lower().replace("-", "_")
    if on_quiesce_failure in ("fail", "crash_consistent"):
        consistency_fallback = on_quiesce_failure == "crash_consistent"
    else:
        consistency_fallback = _flag(parameters, "hyperv_consistency_fallback", True)
    try:
        compression_level = _resolve_compression_level(parameters)
        encryption_algorithm, encryption_key = _resolve_encryption_settings(parameters)
        tool_timeout_seconds = _resolve_tool_timeout_seconds(parameters)
    except VCenterBackupError as exc:
        raise HyperVBackupError(str(exc)) from exc
    existing_result = task.get("result") if isinstance(task.get("result"), dict) else {}
    resolved_backup_type = str(
        parameters.get("resolved_backup_type") or existing_result.get("resolved_backup_type") or "ActiveFull"
    )
    resolved_backup_reason = str(
        parameters.get("resolved_backup_reason") or existing_result.get("resolved_backup_reason") or "FirstRun"
    )
    job_mode = resolve_job_backup_mode(task, parameters)
    incremental = job_mode == "incremental" if job_mode is not None else resolved_backup_type == "Incremental"
    if encryption_changed_since_last_backup(task, parameters):
        incremental = False
        resolved_backup_type, resolved_backup_reason = "ActiveFull", "EncryptionKeyChanged"

    repository = _resolve_repository(task)
    if repository is None:
        raise HyperVBackupError(removed_repository_message(task))
    try:
        repository = vhdx_tool.for_hyperv_host(repository, connection["host"])
        vhdx_tool.ensure_hyperv_repository(repository)
        vhdx_tool.ensure_hosts_account(repository)
    except vhdx_tool.VhdxToolError as exc:
        raise HyperVBackupError(str(exc)) from exc
    destination_root, task_root, abr_path = _resolve_backup_storage_layout(
        task=task,
        vm_name=vm_name,
        parameters=parameters,
        repository=repository,
        vm_external_id=vm_id,
        parent=bound_parent_point(parameters) if incremental else None,
    )
    _make_task_root(repository, task_root)
    _remove_left_session_data(task, repository, progress_callback)
    storage_args, storage_env = vhdx_tool.storage_invocation(repository, abr_path=abr_path)
    repository_label = _repository_label(repository, str(abr_path))
    inventory_name = str(hypervisor.get("name") or task.get("hypervisor_id") or "")
    previous_point, previous = _previous_manifest(parameters=parameters, vm_name=vm_name, vm_id=vm_id)
    warnings: list[str] = []

    def _fall_back_to_full(code: str, message: str) -> None:
        nonlocal incremental, resolved_backup_type, resolved_backup_reason
        _warn(progress_callback, "prepare", 22, message, code=code, vm_name=vm_name)
        warnings.append(message)
        incremental = False
        resolved_backup_type, resolved_backup_reason = "ActiveFull", "IncrementalFallbackToFull"

    logger.info(
        "Hyper-V backup session %s started: VM %s (%s) of inventory %s, host %s, %s (%s), to %s",
        task_id,
        vm_name,
        vm_id,
        inventory_name,
        vm_payload.get("host_name") or connection["host"],
        resolved_backup_type,
        resolved_backup_reason,
        repository_label,
    )
    _emit(
        progress_callback,
        "prepare",
        5,
        f"Hyper-V backup of {vm_name} ({vm_id}) from inventory {inventory_name}: "
        f"{describe_backup_kind('Incremental' if incremental else 'ActiveFull', resolved_backup_reason)} "
        f"to {repository_label}",
        vm_name=vm_name,
        backup_root=str(task_root),
    )

    checkpoint_id: str | None = None
    files: storage_move.CheckpointFiles | None = None
    new_reference = ""
    written_backup_names: list[str] = []
    stop_requested_after_completion = False
    disk_outputs: list[dict[str, Any]] = []

    try:
        with open_node(connection) as node:
            try:
                state = node.ensure_vm_host_connected(vm_id, hint=str(vm_payload.get("host_name") or "") or None)
            except HyperVError as exc:
                raise HyperVBackupError(str(exc)) from exc
            vm_name = str(state.get("name") or vm_name)
            source_node = str(state.get("computer") or "")
            service_type = f"Hyper-V {node.get_service_type().lower()}"
            _emit(
                progress_callback,
                "prepare",
                8,
                f"VM {vm_name} is {state.get('state')} on {source_node} (configuration version {state.get('version')})",
            )
            _remove_stranded_checkpoints(node, task, vm_id, progress_callback)
            _remove_stranded_references(node, task, vm_id, progress_callback)
            tool_path = node.ensure_disk_tool(source_node)
            for notice in node.take_host_notices(source_node):
                _warn(progress_callback, "prepare", 10, notice, code="host_work_folder", vm_name=vm_name)
                warnings.append(notice)
            _emit(progress_callback, "prepare", 10, f"abr-vhdx-tool is ready on {source_node} at {tool_path}")
            _check_repository_access(
                node,
                source_node,
                storage_args,
                storage_env,
                repository_label,
                task_id,
                progress_callback,
                repository,
                session=task_root,
            )

            # Only a running guest writes while the checkpoint is held.
            if str(state.get("state") or "") in QUIESCABLE_STATES:
                _check_checkpoint_room(node, vm_id, vm_name, source_node, warnings, progress_callback)

            # A checkpoint can only be application consistent when there is
            # a running guest to quiesce.
            achieved = consistency
            consistency_reason: str | None = None
            if str(state.get("state") or "") not in QUIESCABLE_STATES:
                achieved = "crash"
                if consistency == "application":
                    consistency_reason = "vm_not_running"
            _emit(
                progress_callback,
                "snapshot",
                15,
                f"Creating {achieved}-consistent recovery checkpoint of {vm_name} on {source_node}",
            )
            try:
                checkpoint = node.create_recovery_checkpoint(vm_id, achieved)
            except HyperVError as exc:
                if achieved == "application" and on_quiesce_failure == "fail":
                    raise HyperVBackupError(
                        f"Application-consistent checkpoint of {vm_name} failed ({exc}). The job is set to fail when the "
                        "guest cannot be quiesced (--on-quiesce-failure fail), so no backup is taken. Check the Backup "
                        "(volume shadow copy) integration service in the guest, or set --on-quiesce-failure "
                        "crash-consistent to take a crash-consistent backup instead"
                    ) from exc
                if achieved != "application" or not consistency_fallback:
                    raise HyperVBackupError(f"Hyper-V could not checkpoint {vm_name}: {exc}") from exc
                message = (
                    f"Application-consistent checkpoint of {vm_name} failed ({exc}); taking a crash-consistent "
                    "one instead. Check the Backup (volume shadow copy) integration service in the guest"
                )
                _warn(progress_callback, "snapshot", 15, message, code="crash_consistent", vm_name=vm_name)
                warnings.append(message)
                achieved = "crash"
                consistency_reason = "vss_failed"
                try:
                    checkpoint = node.create_recovery_checkpoint(vm_id, "crash")
                except HyperVError as retry_exc:
                    raise HyperVBackupError(f"Hyper-V could not checkpoint {vm_name}: {retry_exc}") from retry_exc
            checkpoint_id = str(checkpoint["checkpoint_id"])
            _record_backup_snapshot(progress_callback, vm_id, checkpoint_id)
            source_node = str(checkpoint.get("computer") or source_node)
            _emit(
                progress_callback,
                "snapshot",
                18,
                f"Recovery checkpoint {checkpoint_id} created ({achieved} consistent)",
            )

            all_disks = node.checkpoint_disks(vm_id, checkpoint_id)
            excluded = [disk for disk in all_disks if not disk["supported"]]
            for disk in excluded:
                message = (
                    f"Skipping disk {disk['slot']} of {vm_name} ({disk['checkpoint_path'] or 'no file'}): "
                    f"{disk['unsupported_reason']}"
                )
                _warn(progress_callback, "prepare", 20, message, code="disk_skipped", vm_name=vm_name)
                warnings.append(message)
            disks = _requested([disk for disk in all_disks if disk["supported"]], requested_disks)
            if not disks:
                raise HyperVBackupError(
                    f"VM {vm_name} has no disk this backup can read"
                    + (f" ({'; '.join(d['unsupported_reason'] for d in excluded)})" if excluded else "")
                )
            files = storage_move.CheckpointFiles(vm_id, checkpoint_id, source_node, disks)
            vm_config = node.get_vm_restore_metadata(vm_id)

            change_ids: dict[str, str] = {}
            if incremental:
                if previous is None:
                    _fall_back_to_full("no_previous_backup", f"No earlier backup of {vm_name} to chain onto; taking a full backup")
                else:
                    change_ids, without, resized = _change_ids(disks, previous)
                    # Only the disks without a position start over; the others go on incrementally.
                    # A session in which every disk starts over is a full backup.
                    every_disk = len(without) + len(resized) == len(disks)
                    outcome = (
                        "taking a full backup"
                        if every_disk
                        else "backing these up in full and the other disks incrementally"
                    )
                    reasons = []
                    if resized:
                        sizes = ", ".join(
                            f"{slot} ({_gib(before)} -> {_gib(after)})" for slot, before, after in resized
                        )
                        reasons.append(
                            (
                                "disk_size_changed",
                                f"Disk(s) {sizes} of {vm_name} changed size since the previous backup, and an "
                                f"incremental cannot carry a size change; {outcome}",
                            )
                        )
                    if without:
                        reasons.append(
                            (
                                "change_tracking_missing",
                                f"Disk(s) {', '.join(without)} of {vm_name} have no change tracking position from the "
                                "previous backup (a disk added since, a VHD disk, or a VM of configuration version "
                                f"below 8.0); {outcome}",
                            )
                        )
                    for code, message in reasons:
                        if every_disk:
                            _fall_back_to_full(code, message)
                        else:
                            _warn(progress_callback, "prepare", 22, message, code=code, vm_name=vm_name)
                            warnings.append(message)
            _emit(
                progress_callback,
                "prepare",
                22,
                f"Backing up {len(disks)} disk(s) of {vm_name}: "
                + ", ".join(f"{disk['slot']} {disk['checkpoint_path']} ({_gib(disk['capacity_bytes'])})" for disk in disks),
            )

            # ---- transfer ---------------------------------------------------
            disk_outputs = _back_up_disks(
                node,
                source_node,
                disks,
                task_id=task_id,
                vm_name=vm_name,
                incremental=incremental,
                change_ids=change_ids,
                storage_args=storage_args,
                storage_env=storage_env,
                repository=repository,
                abr_path=str(abr_path),
                repository_label=repository_label,
                compression_level=compression_level,
                encryption_key=encryption_key,
                tool_timeout_seconds=tool_timeout_seconds,
                written_backup_names=written_backup_names,
                progress_callback=progress_callback,
                warnings=warnings,
                files=files,
            )
            if incremental and all(disk.get("store_mode") == "full" for disk in disk_outputs):
                # Every disk started over, so the session holds a full backup of the VM.
                incremental = False
                resolved_backup_type, resolved_backup_reason = "ActiveFull", "IncrementalFallbackToFull"

            total_read_bytes = sum(int(disk.get("logical_bytes") or 0) for disk in disk_outputs)
            total_transferred_bytes = sum(int(disk.get("stored_bytes") or 0) for disk in disk_outputs)

            # ---- reference point --------------------------------------------
            reference_point_id = ""
            checkpoint_left = False
            try:
                _emit(
                    progress_callback,
                    "finalize",
                    88,
                    f"Turning recovery checkpoint {checkpoint_id} of {vm_name} into a reference point",
                    processed_bytes=total_read_bytes,
                    transferred_bytes=total_transferred_bytes,
                )
            except TaskStopRequested:
                stop_requested_after_completion = True
            try:
                reference = _turn_into_reference_point(node, vm_id, vm_name, checkpoint_id, task_id, progress_callback)
                reference_point_id = str(reference.get("reference_point_id") or "")
                files.moved_to(reference.get("disks") or [])
            except (HyperVError, storage_move.StillMovingError) as exc:
                checkpoint_left, message = _give_up_reference_point(node, files, vm_id, vm_name, checkpoint_id, exc)
                code = "checkpoint_left" if checkpoint_left else "reference_point_failed"
                _warn(progress_callback, "finalize", 89, message, code=code, vm_name=vm_name)
                warnings.append(message)
            checkpoint_id = None
            if not checkpoint_left:
                _record_backup_snapshot(progress_callback, vm_id, None)
            old_files = _old_files_message(node, files, vm_name)
            if old_files:
                warnings.append(old_files)
                try:
                    _warn(progress_callback, "finalize", 89, old_files, code="old_disk_files_left", vm_name=vm_name)
                except TaskStopRequested:
                    stop_requested_after_completion = True
            # The new reference point is the session's until its restore point is in the catalog: a session that
            # fails from here on removes it, and one the server lost is cleaned up by the next backup of the VM.
            # The reference points of the job's earlier backups go once the new restore point is registered.
            new_reference = reference_point_id
            _record_backup_reference(progress_callback, vm_id, reference_point_id or None)

            # ---- manifest ---------------------------------------------------
            excluded_disks = [
                {"slot": disk["slot"], "path": disk["checkpoint_path"], "reason": disk["unsupported_reason"]}
                for disk in excluded
            ]
            compression_ratio = _compression_ratio(total_read_bytes, total_transferred_bytes)
            hyperv_details = {
                "checkpoint_id": str(checkpoint.get("checkpoint_id") or ""),
                "consistency_requested": consistency,
                "consistency": achieved,
                "consistency_reason": consistency_reason,
                "source_node": source_node,
                "cluster_name": node.cluster_name,
                "excluded_disks": excluded_disks,
                "reference_point_id": reference_point_id,
            }
            backup_mode = "incremental" if incremental else "full"
            base_point_id = (
                str(parameters.get("parent_point_id") or "") or None if incremental and previous is not None else None
            )
            manifest_payload = {
                "format_version": 1,
                "operation": "vm-backup",
                "backup_mode": backup_mode,
                "resolved_backup_type": "Incremental" if incremental else "ActiveFull" if resolved_backup_type == "Incremental" else resolved_backup_type,
                "resolved_backup_reason": resolved_backup_reason,
                "parent_point_id": base_point_id,
                "hypervisor_kind": HYPERVISOR_KIND,
                "hypervisor_id": str(task.get("hypervisor_id") or ""),
                "job_id": str(task.get("job_id") or ""),
                "vm_name": vm_name,
                "vm_external_id": vm_id,
                "vm_config": vm_config,
                "compression_level": compression_level,
                "encryption_enabled": bool(encryption_algorithm),
                "encryption_algorithm": encryption_algorithm,
                "service_type": service_type,
                "incremental": incremental,
                "differential": False,
                "cbt_enabled": all(disk.get("change_id") for disk in disk_outputs),
                "snapshot_name": hyperv_details["checkpoint_id"],
                "snapshot_moref": "",
                **hyperv_details,
                "disks": disk_outputs,
                "repository_id": str(repository.get("id") or ""),
                "repository_type": _storage_mode(repository),
                "storage_mode": _storage_mode(repository),
                "repository_storage_path": abr_path,
                "backup_root": str(task_root),
                "processed_bytes": total_read_bytes,
                "transferred_bytes": total_transferred_bytes,
                "logical_bytes": total_read_bytes,
                "compression_ratio": compression_ratio,
                "warnings": warnings,
                "created_at": utc_now(),
            }
            resolved_backup_type = manifest_payload["resolved_backup_type"]
            manifest_payload = session_manifests.complete_manifest(
                manifest_payload,
                task=task,
                repository=repository,
                abr_path=abr_path,
                point_id=session_manifests.new_point_id(task),
                parent=previous_point if incremental else None,
            )
            session_lock.close_task_session(repository, task_root)
            manifest_state = session_manifests.write_session_manifest(
                repository, abr_path, manifest_payload, written_backup_names
            )
            try:
                make_durable(task_root, up_to=destination_root)
            except OSError as exc:
                error = _out_of_space_error(repository, exc)
                if error is not None:
                    raise error from exc
                raise HyperVBackupError(
                    f"The backup of {vm_name} was written but could not be flushed to stable storage in "
                    f"{task_root}: {exc}. It is not kept, so a crash cannot leave a restore point with empty files."
                ) from exc
            pending = session_manifests.pending_warning(manifest_state)
            if pending:
                warnings.append(pending["message"])
                try:
                    _warn(progress_callback, "finalize", 91, pending["message"], code="manifest_pending", vm_name=vm_name)
                except TaskStopRequested:
                    stop_requested_after_completion = True
            session_lock_state = _lock_session(repository, task_root, warnings, progress_callback, vm_name)

        if not stop_requested_after_completion and cancel_requested(task_id):
            stop_requested_after_completion = True
        duration = time.time() - start_time
        immutability_generation = (
            _resolve_immutability_plan(task, REPOSITORIES[str(repository.get("id") or "")])
            if str(repository.get("id") or "") in REPOSITORIES
            else None
        )
        if immutability_generation and immutability_generation.get("lock_days"):
            logger.info(
                "Hyper-V backup session %s: Object Lock holds its data for %s day(s), until %s",
                task_id,
                immutability_generation.get("lock_days"),
                immutability_generation.get("expires_at"),
            )
            lock_mode = str((extract_s3_config(repository).get("immutability") or {}).get("mode") or "")
            _emit(
                progress_callback,
                "finalize",
                97,
                f"Object Lock ({lock_mode}) holds this backup for {immutability_generation.get('lock_days')} "
                f"day(s), until {immutability_generation.get('expires_at')}; it cannot be deleted before then",
            )
        summary = (
            f"Hyper-V backup of {vm_name} completed: {backup_mode} backup of {len(disk_outputs)} disk(s), "
            f"read {_gib(total_read_bytes)}, stored {_gib(total_transferred_bytes)}"
            + (f" (compression ratio {compression_ratio})" if compression_ratio is not None else "")
            + f" in {duration:.1f}s"
            + (f", {len(warnings)} warning(s)" if warnings else "")
        )
        logger.info("Session %s: %s", task_id, summary)
        _emit(progress_callback, "finalize", 98, summary)
        return {
            "operation": "backup",
            "worker_mode": WORKER_MODE,
            "hypervisor_kind": HYPERVISOR_KIND,
            "vm_name": vm_name,
            "vm_external_id": vm_id,
            "backup_mode": backup_mode,
            "resolved_backup_type": resolved_backup_type,
            "resolved_backup_reason": resolved_backup_reason,
            "parent_point_id": base_point_id,
            "incremental": incremental,
            "differential": False,
            "snapshot_removed": not checkpoint_left,
            "stop_requested_after_completion": stop_requested_after_completion,
            **hyperv_details,
            "backup_root": str(task_root),
            "point_id": manifest_payload.get("point_id"),
            "session": manifest_payload.get("session") or "",
            **manifest_state,
            "repository_id": str(repository.get("id") or ""),
            "repository_type": _storage_mode(repository),
            "storage_mode": _storage_mode(repository),
            "repository_storage_path": abr_path,
            "immutability_generation": immutability_generation,
            "session_lock": session_lock_state,
            "vm_config": vm_config,
            "disk_count": len(disk_outputs),
            "disks": disk_outputs,
            "compression_level": compression_level,
            "encryption_enabled": bool(encryption_algorithm),
            "encryption_algorithm": encryption_algorithm,
            "service_type": service_type,
            "processed_bytes": total_read_bytes,
            "transferred_bytes": total_transferred_bytes,
            "logical_bytes": total_read_bytes,
            "compression_ratio": compression_ratio,
            "duration_seconds": round(duration, 3),
            "warnings": warnings,
            "finished_at": utc_now(),
        }
    except ProcessCancelled as exc:
        logger.info("Hyper-V backup session %s of VM %s stopped; discarding what it had written.", task_id, vm_name)
        _drop_new_reference(connection, vm_id, vm_name, new_reference, progress_callback)
        message = _stopped(progress_callback, repository, abr_path, written_backup_names, task_root, destination_root)
        raise TaskStopRequested(message) from exc
    except TaskStopRequested:
        logger.info("Hyper-V backup session %s of VM %s stopped; discarding what it had written.", task_id, vm_name)
        _drop_new_reference(connection, vm_id, vm_name, new_reference, progress_callback)
        message = _stopped(progress_callback, repository, abr_path, written_backup_names, task_root, destination_root)
        raise TaskStopRequested(message) from None
    except Exception as exc:
        logger.exception(
            "Hyper-V backup session %s of VM %s (%s) failed after %.1fs: %s",
            task_id,
            vm_name,
            vm_id,
            time.time() - start_time,
            exc,
        )
        _drop_new_reference(connection, vm_id, vm_name, new_reference, progress_callback)
        _stranded, reason = _discard_session(repository, abr_path, written_backup_names, task_root, destination_root)
        if reason:
            _record_left_data(progress_callback, repository, task_root, reason, warn=True)
        lost = lost_host(exc)
        if lost is not None and str(exc) == str(lost):
            raise HyperVBackupError(lost_host_message(lost, vm_name)) from exc
        if isinstance(exc, (HyperVError, vhdx_tool.VhdxToolError)):
            raise HyperVBackupError(str(exc)) from exc
        raise
    finally:
        if checkpoint_id:
            _cleanup_checkpoint(connection, vm_id, vm_name, checkpoint_id, progress_callback, files)


def _check_repository_access(
    node: HyperVNode,
    source_node: str,
    storage_args: list[str],
    storage_env: dict[str, str],
    repository_label: str,
    task_id: str,
    progress_callback: ProgressCallback,
    repository: dict[str, Any] | None = None,
    *,
    session: Path | None = None,
) -> None:
    def refused(message: str) -> HyperVBackupError:
        """In lock mode the tool's own words do not say why: find it out by writing into the session as the host."""
        problem = session_lock.host_access_problem(repository, session) if session is not None else None
        return HyperVBackupError(f"{message}. The cause: {problem}" if problem else message)

    def tool(args: list[str]) -> tuple[bool, str]:
        run = node.run_disk_tool(
            source_node,
            args,
            env=storage_env,
            should_cancel=lambda: cancel_requested(task_id),
            timeout=REPOSITORY_CHECK_TIMEOUT_SECONDS,
        )
        result = run.get("result") or {}
        if run.get("exit_code") != 0 or result.get("status") not in (None, "ok"):
            return False, vhdx_tool.failure_message(result, run.get("lines") or [], run.get("exit_code"))
        return True, ""

    reached, detail = tool(["info", "--json", *storage_args])
    if not reached and isinstance(repository, dict) and s3_unreachable(repository, detail):
        logger.warning("%s cannot reach the S3 storage of repository %s: %s", source_node, repository_label, detail)
        raise HyperVBackupError(
            f"{source_node} cannot reach repository {repository_label}: the S3 storage {s3_endpoint(repository, detail)} "
            f"did not answer (a network error). Check the network between {source_node} and the S3 storage"
        )
    if not reached:
        raise refused(f"{source_node} cannot reach repository {repository_label}: {detail}")
    if isinstance(repository, dict) and not is_s3_repository(repository):
        source = f"{node.ensure_host_bundle(source_node)}\\{WRITE_CHECK_SOURCE}"
        written, detail = tool(["meta_save", "--json", "--name", WRITE_CHECK_NAME, *storage_args, "--source", source])
        if not written:
            raise refused(_cannot_write_message(repository, storage_env, source_node, repository_label, detail))
        removed, detail = tool(["remove", "--json", "--force", "--name", WRITE_CHECK_NAME, *storage_args])
        if not removed:
            logger.warning("Could not remove the write check %s from %s: %s", WRITE_CHECK_NAME, repository_label, detail)
    _emit(progress_callback, "prepare", 12, f"Repository {repository_label} is reachable and writable from {source_node}")


WRITE_CHECK_NAME = "abr-write-check"
WRITE_CHECK_SOURCE = "scripts\\tool_info.ps1"


def _cannot_write_message(
    repository: dict[str, Any], storage_env: dict[str, str], source_node: str, repository_label: str, detail: str
) -> str:
    free = _repository_free_bytes(repository)
    if free is not None and free < NEARLY_FULL_BYTES:
        return f"{source_node} cannot write to repository {repository_label}: {out_of_space_message(repository, free)}"
    share = str(storage_env.get("ABR_SMB_SHARE") or vhdx_tool.windows_share(repository) or repository.get("path") or "")
    account = str(storage_env.get("ABR_SMB_USER") or "")
    return (
        f"{source_node} can read repository {repository_label} but cannot write to it: the account {account} has no "
        f"write access to {share}. Give it write access to the share, or set an account that has it ({detail})"
    )


def _storage_opens(
    node: HyperVNode, source_node: str, storage_args: list[str], storage_env: dict[str, str], task_id: str
) -> str:
    try:
        run = node.run_disk_tool(
            source_node,
            ["info", "--json", *storage_args],
            env=storage_env,
            should_cancel=lambda: cancel_requested(task_id),
            timeout=STORAGE_PROBE_TIMEOUT_SECONDS,
        )
    except HyperVError as exc:
        return str(exc)
    result = run.get("result") or {}
    if run.get("exit_code") == 0 and result.get("status") in (None, "ok"):
        return ""
    return vhdx_tool.failure_message(result, run.get("lines") or [], run.get("exit_code"))


def share_lost_unopened(
    node: HyperVNode,
    source_node: str,
    repository: dict[str, Any],
    storage_args: list[str],
    storage_env: dict[str, str],
    task_id: str,
    tool_error: str,
) -> LostStorage | None:
    if is_s3_repository(repository) or not _STORAGE_UNOPENED.search(tool_error or ""):
        return None
    if _STORAGE_UNOPENED.search(_storage_opens(node, source_node, storage_args, storage_env, task_id)):
        return None
    return _lost_share(repository, storage_env)


def _wait_for_storage(
    node: HyperVNode,
    source_node: str,
    storage_args: list[str],
    storage_env: dict[str, str],
    task_id: str,
    lost: str,
    storage: LostStorage,
    notice: Callable[[str], None],
    reason: str,
) -> int | str:
    window = reconnect_seconds()
    started = time.monotonic()
    if not reason:
        return 0
    logger.warning("%s cannot %s %s yet: %s", source_node, storage.regain, storage.what, reason)
    notice(f"{lost}; waiting up to {window} s for it to {storage.wait} again")
    while time.monotonic() - started < window:
        if cancel_requested(task_id):
            raise ProcessCancelled("cancellation requested")
        time.sleep(STORAGE_PROBE_PAUSE_SECONDS)
        reason = _storage_opens(node, source_node, storage_args, storage_env, task_id)
        if not reason:
            return int(time.monotonic() - started)
    logger.warning("%s could not %s %s again within %d s: %s", source_node, storage.regain, storage.what, window, reason)
    return f" ({reason.rstrip('.')})" if storage.regain == "open" else ""


def _remove_partial_disk(repository: dict[str, Any], abr_path: str, backup_name: str) -> None:
    try:
        remove_disk_tool_backup(repository, abr_path, backup_name, timeout=REPOSITORY_CHECK_TIMEOUT_SECONDS)
    except StorageToolError as exc:
        logger.warning("Could not remove the partly written %s from %s before writing it again: %s", backup_name, abr_path, exc)


def _back_up_disks(
    node: HyperVNode,
    source_node: str,
    disks: list[dict[str, Any]],
    *,
    task_id: str,
    vm_name: str,
    incremental: bool,
    change_ids: dict[str, str],
    storage_args: list[str],
    storage_env: dict[str, str],
    repository: dict[str, Any],
    abr_path: str,
    repository_label: str,
    compression_level: int,
    encryption_key: str,
    tool_timeout_seconds: int,
    written_backup_names: list[str],
    progress_callback: ProgressCallback,
    warnings: list[str] | None = None,
    files: storage_move.CheckpointFiles | None = None,
) -> list[dict[str, Any]]:
    """Back the disks up with abr-vhdx-tool on the VM's node, ALTASTOR_HYPERV_PARALLEL_DISKS at a time.

    A disk whose position resilient change tracking no longer knows is backed up in full, by itself.
    The tool refuses such an incremental before it writes anything, so the disk starts over at once.
    A disk that files finds in another place than before is read from there.
    When a disk fails, the disks still running are stopped.
    """
    meter = disk_lanes.DisksProgress(functools.partial(_emit, progress_callback), base=25, span=60, count=len(disks))
    lanes = disk_lanes.parallel_disks(len(disks))
    if lanes > 1:
        _emit(progress_callback, "transfer", 25, f"Backing up {lanes} of the {len(disks)} disks of {vm_name} at a time")

    def back_up(connection: HyperVNode, item: tuple[int, dict[str, Any]], halted: Callable[[], bool]) -> dict[str, Any]:
        index, disk = item
        disk_started = time.time()
        slot = disk["slot"]
        backup_name = _backup_name(index, disk)
        change_id = change_ids.get(slot, "") if incremental else ""

        def command(change_id: str) -> list[str]:
            args = [
                "backup",
                "--json",
                "--name",
                backup_name,
                *storage_args,
                *disk_tool_immutability_args(repository, takes_retention_till=vhdx_tool.supports_retention_till),
                "--compression",
                str(compression_level),
                "--vhdx",
                disk["checkpoint_path"],
            ]
            if change_id:
                args.extend(["--type", "incremental", "--change-id", change_id])
            if encryption_key:
                args.extend(["--key", encryption_key])
            return args

        def reporter(change_id: str) -> Callable[[int, int], None]:
            # An incremental reads only what changed, so its percentage tells no bytes.
            size = 0 if change_id else int(disk["capacity_bytes"] or 0)
            return meter.reporter(index, f"Backing up disk {index}/{len(disks)}", disk_bytes=size)

        def notice(message: str, code: str) -> None:
            _warn(progress_callback, "transfer", meter.position, message, code=code, vm_name=vm_name)

        def has_moved() -> bool:
            nonlocal disk
            now = files.locate(connection, slot) if files is not None else disk
            if now["checkpoint_path"] == disk["checkpoint_path"]:
                return False
            disk = now
            message = f"Hyper-V has moved disk {slot} of {vm_name} to {disk['checkpoint_path']}; it is read from there"
            _emit(progress_callback, "transfer", meter.position, message)
            return True

        if index > lanes:
            # The first disks start as soon as their paths are known. The others wait, and may have moved meanwhile.
            has_moved()
        args = command(change_id)
        kind = f"incremental since {change_id}" if change_id else "full"
        written_backup_names.append(backup_name)
        _emit(
            progress_callback,
            "transfer",
            meter.position,
            f"Backing up disk {index}/{len(disks)} ({slot}, {disk['checkpoint_path']}) on {source_node}: {kind}, "
            f"as {backup_name} in {repository_label}",
            current_disk=disk["checkpoint_path"],
            processed_bytes=meter.read_bytes,
            written_backup_names=list(written_backup_names),
        )
        report = reporter(change_id)
        attempts = env_int("ALTASTOR_HYPERV_STORAGE_ATTEMPTS")
        attempt = 1
        while True:
            free_before = _repository_free_bytes(repository, abr_path)
            try:
                run = connection.run_disk_tool(
                    source_node,
                    args,
                    env=storage_env,
                    on_progress=lambda percent: report(percent, 0),
                    should_cancel=lambda: halted() or cancel_requested(task_id),
                    progress_timeout=progress_timeout_seconds(
                        tool_timeout_seconds, int(disk["capacity_bytes"] or 0)
                    ),
                    on_notice=lambda message: notice(message, "disk_tool_notice"),
                )
            except DiskToolStalledError as exc:
                raise HyperVBackupError(
                    f"Backing up disk {slot} of {vm_name} failed: {exc}. "
                    + vhdx_tool.stalled_advice(source_node, repository_label)
                ) from exc
            result = run.get("result") or {}
            if run.get("exit_code") == 0 and result.get("status") in (None, "ok"):
                break
            lines = run.get("lines") or []
            if vhdx_tool.ended_unexpectedly(run.get("result"), lines, run.get("exit_code")):
                raise HyperVBackupError(
                    vhdx_tool.unexpected_end_message(
                        source_node, run["exit_code"], lines, f"backing up disk {slot} of {vm_name}"
                    )
                )
            detail = vhdx_tool.failure_message(result, lines, run.get("exit_code"))
            if has_moved():
                logger.warning("Disk %s of %s starts over, since it moved before this failure: %s", slot, vm_name, detail)
                _remove_partial_disk(repository, abr_path, backup_name)
                args = command(change_id)
                continue
            if change_id and vhdx_tool.change_tracking_lost(result, lines, run.get("exit_code")):
                message = (
                    f"Resilient change tracking of {vm_name} no longer knows the previous backup's position of disk "
                    f"{slot} ({detail}); backing that disk up in full"
                )
                notice(message, "change_tracking_reset")
                if warnings is not None:
                    warnings.append(message)
                change_id = ""
                args = command(change_id)
                report = reporter(change_id)
                continue
            needed = None if change_id else int(disk.get("allocated_bytes") or 0) or None
            no_room = out_of_space_detail(repository, detail, free_before, needed, abr_path)
            if no_room:
                logger.warning("Backing up disk %s of %s failed on a full repository: %s", slot, vm_name, detail)
                raise HyperVBackupError(f"Backing up disk {slot} of {vm_name} failed: {no_room}")
            storage = lost_storage(repository, storage_env, detail) or share_lost_unopened(
                connection, source_node, repository, storage_args, storage_env, task_id, detail
            )
            if not storage:
                raise HyperVBackupError(f"Backing up disk {slot} of {vm_name} failed: {without_write_count(detail)}")
            logger.warning(
                "%s lost %s while writing disk %s of %s (attempt %d of %d): %s",
                source_node, storage.what, slot, vm_name, attempt, attempts, detail,
            )
            reason = _storage_opens(connection, source_node, storage_args, storage_env, task_id)
            if not reason and filled_before_failing(detail, free_before):
                raise HyperVBackupError(
                    f"Backing up disk {slot} of {vm_name} failed: "
                    + out_of_space_message(
                        repository, None, free_at_start=free_before, needed_bytes=needed, folder=abr_path
                    )
                )
            lost = f"{source_node} lost {storage.what} while writing disk {slot} of {vm_name}"
            waited = _wait_for_storage(
                connection,
                source_node,
                storage_args,
                storage_env,
                task_id,
                lost,
                storage,
                lambda message: notice(message, "storage_lost"),
                reason,
            )
            if isinstance(waited, str):
                raise HyperVBackupError(
                    f"Backing up disk {slot} of {vm_name} failed: {lost}, and could not {storage.regain} it again "
                    f"within {reconnect_seconds()} s{waited}. Check the network between {source_node} and {storage.peer}"
                )
            if attempt >= attempts:
                raise HyperVBackupError(
                    f"Backing up disk {slot} of {vm_name} failed: {lost}; it {storage.back} again each time, but "
                    f"the disk could not be written on any of {attempts} attempts"
                )
            _remove_partial_disk(repository, abr_path, backup_name)
            if has_moved():
                args = command(change_id)
            attempt += 1
            again = f"it {storage.back} again after {waited} s" if waited else f"it {storage.comes_back} again"
            notice(
                f"{lost}; {again}, so the disk is backed up again from the start (attempt {attempt} of {attempts})",
                "disk_retried",
            )
        logical = int(result.get("raw_data_size") or 0)
        stored = int(result.get("stored_data_size") or 0)
        position = meter.done(index, logical, stored)
        rct_id = str(result.get("rct_id") or "")
        output = {
            "index": index,
            "disk_label": slot,
            "slot": slot,
            "controller_type": disk["controller_type"],
            "controller_number": disk["controller_number"],
            "controller_location": disk["controller_location"],
            "datastore_path": disk["datastore_path"],
            "checkpoint_path": disk["checkpoint_path"],
            "chain_paths": disk["chain_paths"],
            "uuid": disk["uuid"] or None,
            "capacity_bytes": disk["capacity_bytes"],
            "capacity_gb": disk["capacity_gb"],
            "allocated_bytes": int(disk.get("allocated_bytes") or 0),
            "logical_sector_size": int(result.get("sector_size") or disk["logical_sector_size"]),
            "physical_sector_size": int(result.get("physical_sector_size") or disk["physical_sector_size"]),
            "block_size": disk["block_size"],
            "vhd_format": disk["vhd_format"],
            "vhd_type": disk["vhd_type"],
            "source_disk_type_code": disk["source_disk_type_code"],
            "source_disk_type_name": disk["source_disk_type_name"],
            "source_disk_eager_zeroed": disk["source_disk_eager_zeroed"],
            "change_id": rct_id,
            "previous_change_id": change_id,
            "store_mode": "incremental" if change_id else "full",
            "logical_bytes": logical,
            "stored_bytes": stored,
            "compression_ratio": _compression_ratio(logical, stored),
            "destination_path": "",
            "parent_path": "",
            "storage_mode": _storage_mode(repository),
            "repository_type": _storage_mode(repository),
            "repository_id": str(repository.get("id") or ""),
            "abr_path": abr_path,
            "abr_backup_name": backup_name,
            **reported_index_digest(result),
        }
        _emit(
            progress_callback,
            "transfer",
            position,
            f"Disk {index}/{len(disks)} ({slot}) backed up: {_gib(logical)} read, {_gib(stored)} stored in "
            f"{time.time() - disk_started:.1f}s" + (f"; RCT id {rct_id}" if rct_id else "; no change tracking"),
            processed_bytes=meter.read_bytes,
            transferred_bytes=meter.sent_bytes,
        )
        return output

    return disk_lanes.run_in_lanes(node, list(enumerate(disks, start=1)), back_up, lanes=lanes)


def _turn_into_reference_point(
    node: HyperVNode, vm_id: str, vm_name: str, checkpoint_id: str, task_id: str, progress_callback: ProgressCallback
) -> dict[str, Any]:
    window = env_int("ALTASTOR_HYPERV_MOVE_WAIT_SECONDS", minimum=0)
    waiting = (
        f"Hyper-V is moving {vm_name} or its storage and leaves its checkpoints alone meanwhile; waiting up to "
        f"{window} s for the move to end"
    )
    return storage_move.change_checkpoint(
        node,
        vm_id,
        lambda: node.convert_to_reference_point(vm_id, checkpoint_id),
        window=window,
        on_wait=lambda: _emit(progress_callback, "finalize", 88, waiting),
        should_cancel=lambda: cancel_requested(task_id),
    )


def _give_up_reference_point(
    node: HyperVNode,
    files: storage_move.CheckpointFiles,
    vm_id: str,
    vm_name: str,
    checkpoint_id: str,
    refusal: Exception,
) -> tuple[bool, str]:
    """Removes a checkpoint that Hyper-V did not turn into a reference point, or leaves it to the next backup of the VM.
    Returns whether it is left, and the warning of the session.

    The finished backup and the change tracking positions of its disks are good either way: Hyper-V tells what changed
    since a position without a reference point too, and a disk whose position it refuses is backed up in full.
    """
    failed = f"Recovery checkpoint {checkpoint_id} of {vm_name} could not be turned into a reference point ({refusal})"
    left = f"the next backup of {vm_name} removes it, and can still be incremental"
    if isinstance(refusal, storage_move.StillMovingError):
        # Hyper-V refuses to remove the checkpoint too as long as it moves the VM or its storage.
        return True, f"{failed}; {left}"
    files.look_again(node)
    try:
        node.remove_snapshot(vm_id, checkpoint_id)
    except HyperVError as exc:
        return True, f"{failed}, and could not be removed either ({exc}); {left}"
    return False, f"{failed} and is removed instead; the next backup of {vm_name} can still be incremental"


def _old_files_message(node: HyperVNode, files: storage_move.CheckpointFiles, vm_name: str) -> str:
    """Names the files that a move of the VM's storage could not delete because the backup had them open, if any."""
    try:
        old = files.left_behind(node)
    except HyperVError as exc:
        logger.warning(
            "Could not look for old disk files of %s on %s after its storage moved: %s", vm_name, files.source_node, exc
        )
        return ""
    if not old:
        return ""
    return (
        f"The storage of {vm_name} was moved while this backup read its disks, so Hyper-V could not delete the old "
        f"files, and {files.source_node} still has them in {storage_move.by_folder(old)}. {vm_name} no longer uses them; "
        "delete them once you are sure that no other VM does"
    )


def _record_backup_reference(progress_callback: ProgressCallback, vm_id: str, reference_point_id: str | None) -> None:
    """Keeps the reference point a session made with the session, until its restore point is registered."""
    if progress_callback is None:
        return
    reference = {"vm_id": vm_id, "id": reference_point_id} if reference_point_id else None
    try:
        progress_callback({"updated_at": utc_now(), "log_entry": False, "backup_reference": reference})
    except TaskStopRequested:
        pass


def _drop_new_reference(
    connection: dict[str, Any], vm_id: str, vm_name: str, reference_point_id: str, progress_callback: ProgressCallback
) -> None:
    """Removes the reference point of a session that ends without a restore point, so the VM keeps the one that the
    job's last registered backup relies on as its newest; the next backup of the VM tries again when this fails."""
    if not reference_point_id:
        return
    try:
        with open_node(connection) as node:
            node.remove_reference_point(vm_id, reference_point_id)
    except Exception as exc:
        logger.warning(
            "Reference point %s of VM %s, made by a session that ended without a restore point, could not be "
            "removed (%s); the next backup of the VM removes it",
            reference_point_id,
            vm_name,
            exc,
        )
        return
    _record_backup_reference(progress_callback, vm_id, None)
    try:
        message = f"Removed reference point {reference_point_id} of {vm_name}: this session keeps no restore point"
        _emit(progress_callback, "cleanup", 96, message)
    except TaskStopRequested:
        pass


def _remove_stranded_references(
    node: HyperVNode, task: dict[str, Any], vm_id: str, progress_callback: ProgressCallback
) -> None:
    """Removes the reference points that earlier sessions made on the VM and that no restore point records."""
    from ...services.backup_catalog import forget_task_backup_reference, stranded_backup_references

    try:
        pending = stranded_backup_references(
            str(task.get("hypervisor_id") or ""), vm_id, exclude_task_id=str(task.get("id") or "")
        )
    except Exception:
        logger.exception("Could not look up reference points left by interrupted backups of VM %s", vm_id)
        return
    for task_id, reference_point_id in pending:
        _emit(
            progress_callback,
            "snapshot",
            12,
            f"Removing reference point {reference_point_id} of session {task_id}, which keeps no restore point",
        )
        try:
            node.remove_reference_point(vm_id, reference_point_id)
        except Exception as exc:
            _warn(
                progress_callback,
                "snapshot",
                12,
                f"Could not remove reference point {reference_point_id} of session {task_id}: {exc}",
                code="reference_point_left",
                vm_name=_task_vm_name(task),
            )
            continue
        forget_task_backup_reference(task_id)


def _cleanup_checkpoint(
    connection: dict[str, Any],
    vm_id: str,
    vm_name: str,
    checkpoint_id: str,
    progress_callback: ProgressCallback,
    files: storage_move.CheckpointFiles | None = None,
) -> None:
    try:
        try:
            _emit(progress_callback, "cleanup", 96, f"Removing recovery checkpoint {checkpoint_id} of {vm_name}")
        except TaskStopRequested:
            pass
        with open_node(connection) as node:
            if files is not None:
                files.look_again(node)
            node.remove_snapshot(vm_id, checkpoint_id)
            _record_backup_snapshot(progress_callback, vm_id, None)
            old_files = _old_files_message(node, files, vm_name) if files is not None else ""
        if old_files:
            try:
                _warn(progress_callback, "cleanup", 96, old_files, code="old_disk_files_left", vm_name=vm_name)
            except TaskStopRequested:
                pass
    except Exception as exc:
        logger.warning("Recovery checkpoint %s of VM %s could not be removed: %s", checkpoint_id, vm_name, exc)
        try:
            _emit(
                progress_callback,
                "cleanup",
                96,
                f"Recovery checkpoint {checkpoint_id} of {vm_name} could not be removed: {exc}. "
                "The next backup of this VM removes it",
                log_level="warn",
            )
        except TaskStopRequested:
            pass
