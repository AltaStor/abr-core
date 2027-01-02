# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import functools
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

from ...core.disk_sizes import exact_capacity_bytes
from ...core.mongo_db_wrapper import (
    BACKUPS,
    REPOSITORIES,
    TASKS,
    catalog_records,
)
from ...core.storage_tool import (
    StorageToolError,
    build_s3_location,
    chain_read_args,
    chain_source_names,
    disk_tool_reads_with_threads,
    disk_tool_restores_chains,
    disk_tool_takes_index_digests,
    disk_tool_storage_args,
    extract_s3_config,
    index_digest_args,
    is_s3_repository,
    read_storage_backup_info,
    redact_disk_tool_command,
)
from ...core.subprocess_util import ProcessCancelled, run_capped
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...core.utils import REFUSED_BY_LICENSE, cause_named, license_refusal_text, utc_now
from ...services import session_manifests
from .disk_transport import (
    SOAP,
    VDDK,
    describe_access,
    describe_tool_environment,
    parameters_library,
    tool_environment,
    transport_problem,
)

logger = logging.getLogger(__name__)
from . import disk_lanes, vcenter_inplace
from .vcenter import _fault_message
from .vcenter_backup import (
    VCenterBackupError,
    _access_lock_not_released,
    _build_vddk_args,
    _default_tool_path,
    _disk_tool_progress_reporter,
    _emit_progress,
    _endpoint_name,
    _format_vm_spec,
    _get_hypervisor,
    _get_resource,
    _get_vm_resource,
    _record_access_lock,
    _run_watched_disk_tool,
    _sanitize_name,
    _unexpected_data_mover_end,
    stop_check_for,
)
from .vcenter_disk_types import (
    DISK_PLACEMENT_FIELDS,
    EAGER_ZEROED_REQUESTS,
    VddkDiskType,
    describe_disk_placement,
    disk_type_name_from_code,
    normalize_disk_type_selection,
)
from .vcenter_hardware import nic_model_label
from .vcenter_identity import recorded_identity

_PLACEHOLDER_DISK_UUIDS = {"n/a", "none", "null", "unknown"}

ProgressCallback = Callable[[dict[str, object]], None] | None


def _resolve_restore_firmware(vm_config: dict[str, Any]) -> tuple[str | None, str]:
    raw_firmware = vm_config.get("firmware")
    normalized = str(raw_firmware or "").strip().lower()
    if not normalized:
        logger.warning(
            "Source firmware is missing from restore point metadata; falling back to default firmware 'bios'."
        )
        return None, "bios"
    if normalized not in {"bios", "efi"}:
        raise VCenterBackupError(
            f"Backup manifest contains unsupported firmware value: {raw_firmware!r}"
        )
    return normalized, normalized


def _parse_datastore_path(datastore_path: str) -> tuple[str, str, str]:
    if not datastore_path.startswith("[") or "]" not in datastore_path:
        raise VCenterBackupError(f"Unsupported datastore path format: {datastore_path}")
    datastore, relative_path = datastore_path.split("]", 1)
    datastore_name = datastore[1:].strip()
    relative_path = relative_path.strip()
    folder = str(Path(relative_path).parent)
    if folder == ".":
        folder = ""
    filename = Path(relative_path).name
    return datastore_name, folder, filename


VSPHERE_VM_NAME_LIMIT = 80

VSPHERE_DISK_FILE_NAME_LIMIT = 122

SNAPSHOT_DELTA_NAME_EXTRA = 16

RESTORED_DISK_FILE_NAME_LIMIT = VSPHERE_DISK_FILE_NAME_LIMIT - SNAPSHOT_DELTA_NAME_EXTRA


def _name_with_suffix(base: str, suffix: str, limit: int) -> str:
    room = max(limit - len(suffix), 0)
    return f"{base[:room]}{suffix}"


def _build_disk_file_name(index: int, source_name: str) -> str:
    source = Path(source_name)
    extension = source.suffix or ".vmdk"
    return _name_with_suffix(f"{index:02d}-{source.stem}", extension, RESTORED_DISK_FILE_NAME_LIMIT)


def _note_after_swap(progress_callback: ProgressCallback, *args: Any, **extra: Any) -> None:
    try:
        _emit_progress(progress_callback, *args, **extra)
    except TaskStopRequested:
        pass


def _remove_vm_left_by_failed_creation(node: Any, failure: Exception, progress_callback: ProgressCallback) -> None:
    name, host = failure.created_vm_name, failure.created_host_name
    outcome = node.remove_vm_left_by_failed_creation(failure)
    state = outcome.get("state")
    if state == "none":
        return
    if state == "removed":
        message = f"vCenter reported the creation of VM {name} as failed but created it on {host} after all; that VM was removed"
        logger.warning("%s (moRef=%s)", message, outcome.get("moref"))
        _note_after_swap(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")
        return
    if state == "foreign":
        message = f"A VM named {name} appeared on {host} after its creation failed, but this restore did not make it; it is left as it is"
    else:
        reason = outcome.get("problem") or "it was not ready to be removed in time"
        message = (
            f"vCenter reported the creation of VM {name} as failed but created it on {host} after all, and it could not "
            f"be removed ({reason}); remove it by hand"
        )
    logger.warning("%s (moRef=%s)", message, outcome.get("moref"))
    _note_after_swap(
        progress_callback,
        "prepare",
        5,
        message,
        worker_mode="vcenter-abr-vmdk-tool",
        warning={"code": "restore_vm_left", "message": message, "vm_name": name},
    )


def _cleanup_failure(node: Any, exc: Exception) -> str:
    if isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
        return f"the connection to {node.host} failed: {exc.strerror or exc}"
    return _fault_message(exc) or type(exc).__name__


def _warn_left_over(progress_callback: ProgressCallback, code: str, vm_name: str, message: str) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback({"message": message, "updated_at": utc_now(), "warning": {"code": code, "message": message, "vm_name": vm_name}})
    except TaskStopRequested:
        pass


def _lift_relocation_block(
    node: Any, task: dict[str, Any], vm_name: str, vm_moref: str, endpoint: str, progress_callback: ProgressCallback, *, set_for: str | None
) -> None:
    try:
        node.release_access_lock(vm_name, vm_moref)
    except TaskStopRequested:
        return
    except Exception as exc:
        if set_for:
            _access_lock_not_released(task, progress_callback, vm_name, vm_moref, exc, endpoint, set_for)
        else:
            logger.warning("Could not lift the block on relocating VM %s (task %s): %s", vm_name, task.get("id"), exc)
        return
    _record_access_lock(progress_callback, vm_name, None)


def _remove_created_vm(
    node: Any, vm_name: str, vm_moref: str, host_name: str, progress_callback: ProgressCallback, *, for_replication: bool
) -> None:
    try:
        node.destroy_vm(vm_name, vm_moref=vm_moref)
    except Exception as exc:
        logger.exception("Failed to destroy VM %s during restore cleanup.", vm_name)
        remedy = "the next attempt or run of the replication job removes it" if for_replication else "remove it by hand"
        _warn_left_over(
            progress_callback,
            "restore_vm_left",
            vm_name,
            f"VM {vm_name} the restore created on {host_name} could not be removed ({_cleanup_failure(node, exc)}); {remedy}",
        )
        return
    _record_access_lock(progress_callback, vm_name, None)


def _remove_new_disks(node: Any, vm_name: str, paths: list[str], progress_callback: ProgressCallback) -> None:
    left: list[str] = []
    for number, path in enumerate(paths):
        try:
            left += vcenter_inplace.delete_disks(node, [path])
        except Exception:
            logger.exception("Failed to delete the disk file %s during restore cleanup.", path)
            left += paths[number:]
            break
    if left:
        message = f"In-place restore of {vm_name}: the new disk file(s) {', '.join(left)} could not be removed and may be left; delete them by hand"
        logger.warning("%s", message)
        _warn_left_over(progress_callback, "in_place_cleanup_incomplete", vm_name, message)


def _finish_in_place(
    progress_callback: ProgressCallback,
    vm_name: str,
    kept_disks: list[dict[str, Any]],
    point_id: str,
    outcome: dict[str, Any],
) -> None:
    def warn(progress: int, message: str, code: str) -> None:
        logger.warning("%s", message)
        _note_after_swap(
            progress_callback, "finalize", progress, message, worker_mode="vcenter-abr-vmdk-tool", warning={"code": code, "message": message, "vm_name": vm_name}
        )

    for problem in outcome["problems"]:
        warn(87, f"In-place restore of {vm_name}: {problem}", "in_place_cleanup_incomplete")
    if outcome["changes"]:
        _note_after_swap(
            progress_callback, "finalize", 88, f"{vm_name} set back to restore point {point_id}: {'; '.join(outcome['changes'])}", worker_mode="vcenter-abr-vmdk-tool"
        )
    for note in outcome["notes"]:
        warn(89, note, "in_place_config_kept")
    if outcome["held"]:
        warn(89, outcome["held"], "in_place_snapshot_disks")
    for disk in kept_disks:
        warn(89, f"{disk['label']} of {vm_name} ({disk['path']}) is not in restore point {point_id}; it stays attached as it is", "in_place_disk_kept")


def _in_place_leftover(record: dict[str, Any], current_id: str, vm_id: str, vm_name: str) -> bool:
    parameters = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    return (
        str(record.get("id") or "") != current_id
        and str(record.get("task_type") or "") == "restore"
        and str(parameters.get("restore_mode") or "") == "in_place"
        and str(record.get("status") or "") not in ("queued", "running")
        and bool(result.get("swap_plan") or result.get("staging_vm_id"))
        and (str(result.get("in_place_vm_id") or "") == vm_id or str(parameters.get("target_vm_name") or "") == vm_name)
    )


def _settle_leftover(node: Any, record: dict[str, Any]) -> str | None:
    from ...services.backup_catalog import _update_finished_task

    parameters = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    staging_name = _build_staging_vm_name(str(parameters.get("target_vm_name") or ""), str(record.get("id") or ""))
    outcome, settled, completed = vcenter_inplace.recover(node, result, staging_name)
    if completed:
        outcome = f"{outcome}. {_complete_after_interruption(node, parameters, result)}"

    def change(stored: dict[str, Any]) -> None:
        if settled:
            stored_result = dict(stored.get("result") or {})
            stored_result["swap_plan"] = {}
            stored_result["staging_vm_id"] = ""
            stored["result"] = stored_result
        if outcome:
            from python.srv.services.engine import session_records

            session_records._append_task_log(stored, level="info", message=f"After the interruption: {outcome}", component="engine")

    _update_finished_task(str(record.get("id") or ""), change)
    return outcome


def _complete_after_interruption(node: Any, parameters: dict[str, Any], result: dict[str, Any]) -> str:
    plan = result.get("swap_plan") if isinstance(result.get("swap_plan"), dict) else {}
    vm_id, vm_name = str(plan.get("vm_id") or ""), str(plan.get("name") or parameters.get("target_vm_name") or "")
    point_id = str(parameters.get("point_id") or "")
    parts = []
    try:
        point = _backup_point_by_id(str(parameters.get("point_id") or "")) if parameters.get("point_id") else None
        vm_config = _load_session_manifest(parameters, point, None, "The interrupted restore").get("vm_config") or {}
        wanted = {**vm_config, "keep_mac_addresses": bool(parameters.get("preserve_mac_addresses"))}
        changes, notes = vcenter_inplace.settle_config(node, vm_id, vm_name, wanted, point_id)
        tpm_changes, tpm_notes = vcenter_inplace.add_missing_tpm(node, vm_id, vm_name, wanted)
        changes, notes = [*changes, *tpm_changes], [*notes, *tpm_notes]
        parts.append(f"{vm_name} set back to restore point {point_id}: {'; '.join(changes)}" if changes else f"{vm_name} already matched restore point {point_id}")
        parts.extend(notes)
    except Exception as exc:
        logger.exception("Setting the configuration of %s back after the interruption failed", vm_name)
        parts.append(f"its configuration could not be set back to restore point {point_id}: {exc}")
    if parameters.get("power_on"):
        try:
            node.power_on_vm(vm_name, vm_moref=vm_id)
            parts.append(f"{vm_name} was powered on")
        except vcenter_inplace.VSPHERE_FAILURES as exc:
            parts.append(f"{vm_name} could not be powered on: {exc}")
    else:
        parts.append(f"{vm_name} stays powered off")
    return "; ".join(parts)


def _recover_earlier_in_place(node: Any, task: dict[str, Any], progress_callback: ProgressCallback) -> None:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    vm_id = str(task.get("resource_external_id") or "")
    vm_name = str(parameters.get("target_vm_name") or "")
    for record in catalog_records(TASKS):
        if not isinstance(record, dict) or not _in_place_leftover(record, str(task.get("id") or ""), vm_id, vm_name):
            continue
        outcome = _settle_leftover(node, record)
        if outcome:
            _emit_progress(
                progress_callback,
                "prepare",
                5,
                f"An earlier in-place restore of {vm_name} (session {record.get('id')}) was interrupted: {outcome}",
                worker_mode="vcenter-abr-vmdk-tool",
            )


def recover_interrupted_in_place(task: dict[str, Any]) -> str | None:
    from .vcenter import VCenterNode

    hypervisor = _get_hypervisor(task)
    metadata = hypervisor.get("metadata") if isinstance(hypervisor.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    with VCenterNode(
        str(metadata.get("host") or ""),
        str(credentials.get("username") or ""),
        str(credentials.get("password") or ""),
        port=int(metadata.get("port") or 443),
        verify_ssl=bool(metadata.get("verify_ssl", False)),
    ) as node:
        return _settle_leftover(node, task)


def _build_staging_vm_name(target_vm_name: str, task_id: str) -> str:
    return _name_with_suffix(
        target_vm_name, f"-restoring-{task_id[:8]}", VSPHERE_VM_NAME_LIMIT
    )


def _build_restore_target_path(original_datastore_path: str, task_id: str) -> str:
    datastore_name, folder, filename = _parse_datastore_path(original_datastore_path)
    source_path = Path(filename)
    extension = source_path.suffix or ".vmdk"
    restored_name = _name_with_suffix(
        source_path.stem,
        f"-restored-{task_id[:8]}{extension}",
        RESTORED_DISK_FILE_NAME_LIMIT,
    )
    relative = f"{folder}/{restored_name}" if folder else restored_name
    return f"[{datastore_name}] {relative}"


def _build_new_vm_disk_target_path(
    datastore_name: str,
    vm_name: str,
    source_path: str,
    index: int,
) -> str:
    source_name = Path(source_path).name or f"disk-{index}.vmdk"
    safe_vm_name = _sanitize_name(vm_name)
    return f"[{datastore_name}] {safe_vm_name}/{index:02d}-{source_name}"


def _disk_target_datastore_name(
    disk: dict[str, Any],
    datastore_map: dict[str, Any] | None,
    default_name: str,
    disk_targets: dict[int, str] | None = None,
    index: int | None = None,
) -> str:
    if isinstance(disk_targets, dict) and index is not None:
        override = str(disk_targets.get(index) or "").strip()
        if override:
            return override
    if not isinstance(datastore_map, dict) or not datastore_map:
        return default_name
    datastore_path = str(disk.get("datastore_path") or "").strip()
    if not datastore_path:
        return default_name
    try:
        source_name, _folder, _filename = _parse_datastore_path(datastore_path)
    except VCenterBackupError:
        return default_name
    return str(datastore_map.get(source_name) or default_name).strip() or default_name


def _build_disk_layout(
    disk_entries: list[dict[str, Any]],
    datastore_map: dict[str, Any] | None = None,
    default_datastore_name: str = "",
    provisioning: list[dict[str, Any]] | None = None,
    disk_targets: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    layout: list[dict[str, Any]] = []
    for index, disk in enumerate(disk_entries, start=1):
        source_path = str(disk.get("datastore_path") or disk.get("destination_path") or "")
        source_name = Path(source_path).name or f"disk-{index}.vmdk"
        disk_provisioning = (
            provisioning[index - 1]
            if provisioning is not None and len(provisioning) >= index
            else {}
        )
        layout.append(
            {
                "label": str(disk.get("disk_label") or f"Hard disk {index}"),
                "capacity_gb": _disk_capacity_gb(disk),
                "file_name": _build_disk_file_name(index, source_name),
                "disk_uuid": disk.get("uuid"),
                "datastore_name": _disk_target_datastore_name(disk, datastore_map, default_datastore_name, disk_targets, index),
                "thin_provisioned": disk_provisioning.get("thin_provisioned"),
                "eager_zeroed": bool(disk_provisioning.get("eager_zeroed")),
            }
        )
    return layout


def _disk_capacity_gb(disk_entry: dict[str, Any]) -> float:
    """The size a disk is created with: the backup's own, since the data mover refuses a disk of any other size."""
    exact = exact_capacity_bytes(disk_entry)
    if exact:
        # Disks are sized in KiB, so a size between two is rounded up
        return (exact + 1023) // 1024 / (1024 * 1024)
    try:
        capacity_gb = float(disk_entry.get("capacity_gb") or 0)
    except (TypeError, ValueError):
        capacity_gb = 0.0
    return capacity_gb if capacity_gb > 0 else 1.0


def _fill_exact_capacity(disk: dict[str, Any], layers: list[dict[str, Any]], repository: dict[str, Any] | None) -> None:
    """Give a disk of an older record the size its backup holds, before a disk is created for it.

    capacity_gb rounds the size, so a disk created from it can be too small for the backup.
    """
    if exact_capacity_bytes(disk) or not layers or repository is None:
        return
    layer = layers[-1]
    try:
        info = read_storage_backup_info(repository, str(layer["abr_path"]), str(layer["abr_backup_name"]))
        size = int(info.get("sectors") or 0) * int(info.get("sector_size") or 0)
    except (StorageToolError, TypeError, ValueError) as exc:
        logger.warning("Could not read the size of %s, taking the rounded one of the record: %s", layer["source"], exc)
        return
    if size:
        disk["capacity_bytes"] = size


def _abr_backup_files_size_bytes(abr_path: str, abr_backup_name: str) -> int:
    """Best-effort on-disk size of one local .abr backup's files (written
    directly under the repository folder as <name>.abri/.abrd/.abrm -- see
    storage_tool_common_args). Used to approximate bytes READ from the
    repository during restore; S3 has no cheap equivalent, so callers fall
    back to the target disk's capacity there instead (mirroring the backup
    side's fallback in run_vcenter_backup). Never raises."""
    total = 0
    try:
        for entry in Path(abr_path).glob(f"{abr_backup_name}.*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _load_manifest(path_value: str) -> dict[str, Any]:
    path = Path(path_value).expanduser()
    if not path.exists():
        raise VCenterBackupError(f"Backup manifest not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise VCenterBackupError(f"Backup manifest is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise VCenterBackupError(f"Backup manifest must contain a JSON object: {path}")
    return payload


def _load_point_manifest(point: dict[str, Any], *, repository: dict[str, Any] | None = None, legacy_path: str = "") -> dict[str, Any]:
    """The manifest of a restore point as the repository it is restored from holds it."""
    from ...services import session_manifests

    placement = {"manifest_path": legacy_path} if legacy_path else None
    try:
        return session_manifests.restore_manifest(
            point, placement=placement, repository=repository if repository and repository.get("id") else None
        )
    except (session_manifests.ManifestNotFound, session_manifests.ManifestUnreadable) as exc:
        raise VCenterBackupError(f"The manifest of restore point {point.get('id')} cannot be read: {exc}") from exc


def _load_session_manifest(
    parameters: dict[str, Any], selected_point: dict[str, Any] | None, repository: dict[str, Any] | None, label: str
) -> dict[str, Any]:
    """The manifest a restore session works from: its restore point's, or a manifest.json named outright."""
    legacy_path = str(parameters.get("manifest_path") or "").strip()
    if selected_point is not None:
        return _load_point_manifest(selected_point, repository=repository, legacy_path=legacy_path)
    if legacy_path:
        return _load_manifest(legacy_path)
    raise VCenterBackupError(f"{label} names no restore point (parameters.point_id) to restore from")


def _derive_manifest_datastore_name(disk_entries: list[dict[str, Any]]) -> str:
    for disk in disk_entries:
        datastore_path = str(disk.get("datastore_path") or "").strip()
        if datastore_path:
            datastore_name, _, _ = _parse_datastore_path(datastore_path)
            if datastore_name:
                return datastore_name
    return ""


def _restore_source_resource(task: dict[str, Any]) -> dict[str, Any]:
    resource_type = str(task.get("resource_type") or "")
    if resource_type != "virtual_machine":
        return _get_resource(task)
    try:
        return _get_resource(task)
    except VCenterBackupError:
        return {
            "resource_type": resource_type,
            "external_id": task.get("resource_external_id"),
            "name": None,
        }


def _resolve_manifest_disk_entry_for_resource(
    manifest: dict[str, Any],
    *,
    resource_payload: dict[str, Any],
) -> dict[str, Any]:
    disks = manifest.get("disks")
    if not isinstance(disks, list) or not disks:
        raise VCenterBackupError("Backup manifest does not contain any disks")

    uuid = str(resource_payload.get("uuid") or "").strip()
    if uuid:
        for entry in disks:
            if isinstance(entry, dict) and str(entry.get("uuid") or "").strip() == uuid:
                return entry

    datastore_path = str(resource_payload.get("datastore_path") or "").strip()
    if datastore_path:
        for entry in disks:
            if isinstance(entry, dict) and str(entry.get("datastore_path") or "").strip() == datastore_path:
                return entry

    if len(disks) == 1 and isinstance(disks[0], dict):
        return disks[0]

    raise VCenterBackupError(
        "Backup manifest does not contain a matching disk entry for the selected disk resource"
    )


def _resolve_task_repository(task: dict[str, Any]) -> dict[str, Any] | None:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository_id = str(parameters.get("repository_id") or "").strip()
    if repository_id and repository_id in REPOSITORIES:
        repository = REPOSITORIES.get(repository_id)
        if isinstance(repository, dict):
            return repository
    return None


def _backup_point_by_id(point_id: str) -> dict[str, Any] | None:
    point = BACKUPS.get(point_id)
    if isinstance(point, dict):
        return point
    return next(
        (
            candidate
            for candidate in catalog_records(BACKUPS)
            if isinstance(candidate, dict) and str(candidate.get("id") or "") == point_id
        ),
        None,
    )


def _disk_storage_mode(disk_entry: dict[str, Any], repository: dict[str, Any] | None) -> str:
    mode = str(disk_entry.get("storage_mode") or "").strip().lower()
    if mode:
        return mode
    repository_type = str((repository or {}).get("type") or "").strip().lower()
    return "s3" if repository_type == "s3" else "local"


def _resolve_point_chain(selected_point: dict[str, Any]) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    current = selected_point
    seen: set[str] = set()
    while isinstance(current, dict):
        point_id = str(current.get("id") or "").strip()
        if not point_id:
            raise VCenterBackupError("Backup chain contains a point without an id")
        if point_id in seen:
            raise VCenterBackupError(f"Backup chain contains a cycle at restore point {point_id}")
        seen.add(point_id)
        chain.append(current)
        parent_id = str(current.get("parent_point_id") or "").strip()
        if not parent_id:
            break
        parent = _backup_point_by_id(parent_id)
        if parent is None:
            raise VCenterBackupError(
                f"Backup chain is incomplete: missing parent restore point {parent_id} for {point_id}"
            )
        current = parent
    chain.reverse()
    return chain


def _manifest_path_for_point(point: dict[str, Any]) -> str:
    """The manifest.json a restore point of 26.11 or earlier recorded, or nothing for a newer one."""
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    return str(artifact.get("manifest_path") or "").strip()


def _load_manifest_for_point(point: dict[str, Any], repository: dict[str, Any] | None = None) -> dict[str, Any]:
    return _load_point_manifest(point, repository=repository)


def _manifests_read_already(
    parameters: dict[str, Any], selected_point: dict[str, Any] | None, manifest: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    if selected_point is None:
        return {}
    given_path = str(parameters.get("manifest_path") or "").strip()
    if given_path and given_path != _manifest_path_for_point(selected_point):
        return {}
    return {str(selected_point.get("id") or "").strip(): manifest}


def _resolve_chain_disk_entry(
    manifest: dict[str, Any],
    *,
    selected_disk: dict[str, Any],
    disk_index: int,
) -> dict[str, Any] | None:
    """Find this disk's entry in an older manifest along the restore chain.

    Returns ``None`` (rather than raising) when the manifest simply predates
    the disk -- e.g. a disk added to the VM partway through the backup
    chain, present in the newer full backup but absent from earlier points.
    The caller treats that as "this point doesn't contribute to this disk's
    restore" rather than a corrupt chain.
    """
    disks = manifest.get("disks")
    if not isinstance(disks, list) or not disks:
        return None

    selected_uuid = str(selected_disk.get("uuid") or "").strip()
    if selected_uuid and selected_uuid.lower() not in _PLACEHOLDER_DISK_UUIDS:
        for entry in disks:
            if isinstance(entry, dict) and str(entry.get("uuid") or "").strip() == selected_uuid:
                return entry

    selected_datastore_path = str(selected_disk.get("datastore_path") or "").strip()
    if selected_datastore_path:
        for entry in disks:
            if isinstance(entry, dict) and str(entry.get("datastore_path") or "").strip() == selected_datastore_path:
                return entry

    for entry in disks:
        if isinstance(entry, dict) and int(entry.get("index") or 0) == disk_index:
            return entry

    if len(disks) == 1 and isinstance(disks[0], dict):
        return disks[0]

    return None


def _resolve_abr_restore_layers(
    *,
    selected_point: dict[str, Any],
    selected_disk: dict[str, Any],
    disk_index: int,
    repository: dict[str, Any] | None,
    manifests: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve the full -> incremental chain of .abr layers to replay.

    Works for both local-file and S3 repositories; the mover applies each layer
    in order onto the same restore target. manifests holds the manifests read so
    far, by restore point ID: those it lacks are read and added, so the disks of
    one restore share them.
    """
    manifests = {} if manifests is None else manifests
    repository_type = str((repository or {}).get("type") or "").strip().lower()
    layers: list[dict[str, Any]] = []
    base: dict[str, Any] = {}
    for point in _resolve_point_chain(selected_point):
        point_id = str(point.get("id") or "").strip()
        if point_id not in manifests:
            manifests[point_id] = _load_manifest_for_point(point, repository)
        manifest = manifests[point_id]
        disk_entry = _resolve_chain_disk_entry(
            manifest,
            selected_disk=selected_disk,
            disk_index=disk_index,
        )
        if disk_entry is None:
            continue
        store_mode = str(disk_entry.get("store_mode") or "").strip().lower()
        if bool(disk_entry.get("query_changed_areas_only")) or store_mode in {"query-only", "metadata-fallback"}:
            raise VCenterBackupError(
                f"Restore point {point.get('id')} only contains metadata for disk index {disk_index} and cannot be replayed"
            )

        abr_path = session_manifests.relocated_disk_folder(
            manifest, point, str(disk_entry.get("abr_path") or "").strip(), repository
        )
        abr_backup_name = str(disk_entry.get("abr_backup_name") or "").strip()
        if not abr_path or not abr_backup_name:
            raise VCenterBackupError(
                f"Restore point {point.get('id')} is missing .abr artifact metadata for disk index {disk_index}"
            )

        if repository_type == "s3":
            source = build_s3_location(
                str(extract_s3_config(repository).get("bucket") or ""),
                f"{abr_path}/{abr_backup_name}",
            )
        else:
            source = f"{abr_path}/{abr_backup_name}"

        if store_mode != "incremental":
            layers = []
            base = {"point": point, "store_mode": store_mode}

        layers.append(
            {
                "point_id": str(point.get("id") or ""),
                "manifest_path": _manifest_path_for_point(point),
                "abr_path": abr_path,
                "abr_backup_name": abr_backup_name,
                "store_mode": "incremental" if store_mode == "incremental" else "full",
                "source": source,
                "logical_bytes": disk_entry.get("logical_bytes"),
                "stored_bytes": disk_entry.get("stored_bytes"),
                "index_digest": session_manifests.recorded_index_digest(manifest, disk_entry),
            }
        )
    if layers and (layers[0]["store_mode"] == "incremental" or _incremental_without_mode(base)):
        name = str(selected_disk.get("disk_label") or "").strip() or f"disk {disk_index}"
        raise VCenterBackupError(
            f"The chain of restore point {selected_point.get('id')} holds no full backup of disk {name} to start from"
        )
    return layers


def _incremental_without_mode(base: dict[str, Any]) -> bool:
    point = base.get("point") if isinstance(base.get("point"), dict) else {}
    if base.get("store_mode") or not point or point.get("full_backup"):
        return False
    return str(point.get("execution_type") or "") == "Incremental" and not point.get("parent_point_id")


def layers_bytes(abr_layers: list[dict[str, Any]], field: str, default: int) -> int:
    sizes = [layer.get(field) for layer in abr_layers]
    if not sizes or any(isinstance(size, bool) or not isinstance(size, int) or size < 0 for size in sizes):
        return default
    return sum(sizes)


def layer_digests(layer: dict[str, Any]) -> list[str | None]:
    """The digests of the indexes a run restores from: those of its chain, or of its one backup."""
    return layer.get("index_digests") or [layer.get("index_digest")]


def _abr_restore_runs(
    abr_layers: list[dict[str, Any]], *, tool_path: Path, repository: dict[str, Any] | None
) -> list[dict[str, Any]]:
    names = [str(layer["abr_backup_name"]) for layer in abr_layers]
    if len(abr_layers) < 2 or any("," in name for name in names) or not disk_tool_restores_chains(tool_path):
        return abr_layers
    source_path, source_names = chain_source_names([str(layer["abr_path"]) for layer in abr_layers], names)
    if not source_path and not is_s3_repository(repository or {}):
        return abr_layers
    return [
        {
            "abr_path": source_path,
            "abr_backup_name": "",
            "source_names": source_names,
            "index_digests": [layer.get("index_digest") for layer in abr_layers],
            "store_mode": abr_layers[0]["store_mode"],
            "source": f"{abr_layers[0]['source']} and {len(abr_layers) - 1} incremental(s) on it",
        }
    ]


def _build_abr_restore_command(
    *,
    tool_path: Path,
    repository: dict[str, Any],
    abr_path: str,
    backup_name: str,
    remote_datastore_path: str,
    host: str,
    port: int,
    username: str,
    password: str,
    thumbprint: str,
    vm_moref: str | None,
    transport_mode: str | None,
    encryption_key: str = "",
    force: bool = False,
    source_names: list[str] | None = None,
    index_digests: list[str | None] | None = None,
    api: str | None = None,
    cluster: str | None = None,
) -> list[str]:
    command = [
        str(tool_path),
        "restore",
        *(["--source-names", ",".join(source_names)] if source_names else ["--name", backup_name]),
        *index_digest_args(index_digests, supported=disk_tool_takes_index_digests(tool_path)),
        *disk_tool_storage_args(repository, abr_path=abr_path),
        *chain_read_args(repository, supported=disk_tool_reads_with_threads(tool_path)),
    ]
    if force:
        command.append("--force")
    if encryption_key:
        command.extend(["--key", encryption_key])
    command.extend(
        _build_vddk_args(
            vmdk_path=remote_datastore_path,
            host=host,
            port=port,
            username=username,
            password=password,
            thumbprint=thumbprint,
            vm_spec=vm_moref,
            transport_mode=transport_mode,
            api=api,
        )
    )
    if api == SOAP and cluster:
        command.extend(["--cluster", cluster])
    return command


def _soap_chain_refusal(index: int, layers: list[dict[str, Any]]) -> str:
    return (
        f"Disk {index} cannot be restored over the vSphere SOAP API: SOAP writes a whole disk in one run of its "
        f"chain, and the {len(layers)} backups of this disk cannot be handed to abr-vmdk-tool as one chain "
        "(they are in different places, or this abr-vmdk-tool has no --source-names). Use the VDDK transport "
        "for this restore"
    )


def _restore_failure(target: Any, source: Any, completed: Any) -> str:
    output = (completed.stderr or completed.stdout or "").strip()
    detail = _unexpected_data_mover_end(completed) or output or f"exit code {completed.returncode}"
    return f".abr disk restore failed to {target} from {source}: {detail}"


def _run_restore_layer(command: list[str], **kwargs: Any):
    try:
        return _run_watched_disk_tool(command, **{"activity": "restoring", "run": "restore", "runner": run_capped, **kwargs})
    except ProcessCancelled as exc:
        raise TaskStopRequested("Session stop requested") from exc


def _redact_restore_command(command: list[str]) -> list[str]:
    return redact_disk_tool_command(command)


def _normalize_restore_disk_type(value: Any, field_name: str) -> str | int:
    try:
        return normalize_disk_type_selection(value)
    except ValueError as exc:
        raise VCenterBackupError(f"{field_name} {exc}") from exc


def _resolve_source_disk_type_code(disk_entry: dict[str, Any], field_name: str) -> int:
    source_code = disk_entry.get("source_disk_type_code")
    if source_code in (None, ""):
        raise VCenterBackupError(f"{field_name} requires stored source_disk_type_code metadata")
    return _normalize_restore_disk_type(source_code, field_name)  # type: ignore[return-value]


def _requested_disk_type(parameters: dict[str, Any], disk_index: int | None) -> Any:
    """The disk type asked for this disk, or for all; None keeps the source's."""
    has_global_choice = "disk_type" in parameters and parameters.get("disk_type") not in (None, "")
    requested = parameters.get("disk_type") if has_global_choice else None
    disk_types = parameters.get("disk_types")
    if disk_index is not None and isinstance(disk_types, dict):
        override = disk_types.get(str(disk_index))
        if override is not None:
            requested = override
    return requested


def _resolve_requested_disk_type(
    *,
    parameters: dict[str, Any],
    disk_entry: dict[str, Any],
    disk_index: int | None = None,
) -> tuple[str | int, int]:
    requested = _requested_disk_type(parameters, disk_index)
    if requested is None:
        return "original", _resolve_source_disk_type_code(disk_entry, "default disk type")

    normalized = _normalize_restore_disk_type(requested, "parameters.disk_type")
    if normalized == "original":
        return normalized, _resolve_source_disk_type_code(disk_entry, "parameters.disk_type='original'")
    return normalized, normalized


def _resolve_disk_provisioning(
    *,
    parameters: dict[str, Any],
    disk_entry: dict[str, Any],
    disk_index: int | None = None,
) -> dict[str, Any]:
    requested, resolved_code = _resolve_requested_disk_type(
        parameters=parameters,
        disk_entry=disk_entry,
        disk_index=disk_index,
    )
    thin = resolved_code == VddkDiskType.VMFS_THIN
    if requested == "original":
        eager_zeroed = not thin and bool(disk_entry.get("source_disk_eager_zeroed"))
    else:
        eager_zeroed = str(_requested_disk_type(parameters, disk_index)).strip().lower() in EAGER_ZEROED_REQUESTS
    return {
        "requested": requested,
        "code": resolved_code,
        "thin_provisioned": thin,
        "eager_zeroed": eager_zeroed,
    }


def _disk_type_details(
    requested: str | int,
    resolved_code: int,
    eager_zeroed: bool = False,
) -> dict[str, Any]:
    return {
        "requested_disk_type": requested,
        "resolved_disk_type_code": resolved_code,
        "resolved_disk_type_name": disk_type_name_from_code(resolved_code),
        "resolved_disk_eager_zeroed": eager_zeroed,
    }


def _disk_placements(disk_entries: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    placements = [
        {
            "label": str(disk.get("disk_label") or f"Hard disk {index}"),
            **{field: disk.get(field) for field in DISK_PLACEMENT_FIELDS},
        }
        for index, disk in enumerate(disk_entries, start=1)
    ]
    if not placements or any(placement.get("controller_type") in (None, "") for placement in placements):
        return None
    return placements


def _report_disk_placements(
    progress_callback: ProgressCallback,
    placements: list[dict[str, Any]] | None,
    disk_controllers: Any,
) -> None:
    if placements is None:
        controllers = ", ".join(str(item) for item in disk_controllers or []) or "one SCSI controller"
        messages = [
            (
                "The restore point does not record which controller and slot each disk was on "
                f"(it was made before that was recorded): the disks go on {controllers} in disk order"
            )
        ]
    else:
        messages = [
            f"{placement['label']} placed on {describe_disk_placement(placement)}, as it was backed up"
            for placement in placements
        ]
    for message in messages:
        logger.info("%s", message)
        _emit_progress(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")


UNRECORDED_HARDWARE = {
    "model": ("the network adapter models (they are restored as VMXNET3)", "the network adapter models (an added adapter is VMXNET3)"),
    "mac": ("the MAC addresses (the adapters get new ones)", "the MAC addresses (an added adapter gets a new one)"),
    "cores_per_socket": ("the cores per socket (the VM gets the target's default; on vSphere 8 it chooses them itself)", "the cores per socket (the VM keeps its own)"),
    "tpm_enabled": ("whether the VM had a vTPM (it is restored without one)", "whether the VM had a vTPM (the VM keeps what it has)"),
    "cdrom_drives": (
        "the CD/DVD drives, video card, remote console limit, latency sensitivity, CPU and memory hot plug and the adapters' guest control (the VM gets vCenter's defaults)",
        "the CD/DVD drives, video card, remote console limit, latency sensitivity, CPU and memory hot plug and the adapters' guest control (the VM keeps its own)",
    ),
}


def _unrecorded_hardware(vm_config: dict[str, Any], in_place: bool) -> list[str]:
    adapters = [adapter for adapter in vm_config.get("network_adapters") or [] if isinstance(adapter, dict)]
    missing = [key for key in ("model", "mac") if adapters and not any(key in adapter for adapter in adapters)]
    missing += [key for key in ("cores_per_socket", "tpm_enabled", "cdrom_drives") if key not in vm_config]
    return [UNRECORDED_HARDWARE[key][1 if in_place else 0] for key in missing]


def _report_hardware(
    progress_callback: ProgressCallback, vm_config: dict[str, Any], created_vm: dict[str, Any], *, in_place: bool = False
) -> list[str]:
    warnings = []
    missing = _unrecorded_hardware(vm_config, in_place)
    if missing:
        message = f"The restore point does not record {'; '.join(missing)}: it was made before they were recorded"
        logger.info("%s", message)
        _emit_progress(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")
    if in_place:
        return warnings
    cores = created_vm.get("cores_per_socket")
    if cores and vm_config.get("cores_per_socket"):
        message = f"{vm_config.get('num_cpu')} vCPU at {cores} cores per socket, as it was backed up"
        logger.info("%s", message)
        _emit_progress(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")
    for drive in created_vm.get("cdrom_drives") or []:
        message = f"{drive.get('label')} on {drive.get('controller')}, empty: the backup holds no media"
        logger.info("%s", message)
        _emit_progress(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")
    for note in created_vm.get("hardware_notes") or []:
        message = str(note.get("message") or "")
        if not message:
            continue
        logger.warning("%s", message)
        warnings.append(message)
        _emit_progress(
            progress_callback,
            "prepare",
            5,
            message,
            worker_mode="vcenter-abr-vmdk-tool",
            warning={"code": str(note.get("code") or "restore_hardware"), "message": message},
        )
    return warnings


def _report_boot_order(progress_callback: ProgressCallback, report: list[dict[str, Any]]) -> None:
    restored = [str(item.get("device")) for item in report if item.get("restored")]
    messages = [f"Boot order restored: {', '.join(restored)}"] if restored else []
    messages.extend(
        f"{item.get('device')} was left out of the boot order: {item.get('reason')}"
        for item in report
        if not item.get("restored")
    )
    for message in messages:
        logger.info("%s", message)
        _note_after_swap(progress_callback, "finalize", 84, message, worker_mode="vcenter-abr-vmdk-tool")


def _warn_restored_vm(
    progress_callback: ProgressCallback, task: dict[str, Any], vm_name: str, code: str, message: str
) -> None:
    logger.warning("%s (task %s)", message, task.get("id"))
    _note_after_swap(
        progress_callback,
        "finalize",
        92,
        message,
        worker_mode="vcenter-abr-vmdk-tool",
        warning={"code": code, "message": message, "vm_name": vm_name},
    )


def _report_network_adapters(
    progress_callback: ProgressCallback,
    adapters: Any,
    host_name: str,
) -> list[dict[str, Any]]:
    """Say which network each adapter of the new VM ended up on.

    Written to the server log and, through the progress feed, to the session
    log. Before this nothing in a restore named a NIC's network, so a restored
    VM whose adapters all came up on one network left no trace of why.
    """
    reported = [adapter for adapter in adapters if isinstance(adapter, dict)] if isinstance(adapters, list) else []
    for position, adapter in enumerate(reported, start=1):
        label = str(adapter.get("label") or f"Network adapter {position}")
        network = str(adapter.get("network") or "").strip()
        source_network = str(adapter.get("source_network") or "").strip()
        if not adapter.get("attached", True):
            message = (
                f"{label} was not restored: network {network} was not found on host {host_name}"
                if network
                else f"{label} was not restored: the restore point recorded no network for it"
            )
            logger.warning("%s", message)
        else:
            model = f" as {nic_model_label(adapter.get('model'))}" if adapter.get("model") else ""
            message = f"{label} restored{model} on network {network}"
            if source_network and source_network != network:
                message += f" (mapped from source network {source_network})"
            if adapter.get("mac"):
                message += f", MAC address {adapter.get('mac')} kept"
            if not adapter.get("connected", True):
                message += ", disconnected"
            logger.info("%s", message)
        _emit_progress(progress_callback, "prepare", 5, message, worker_mode="vcenter-abr-vmdk-tool")
    return reported


def _restored_adapters(vm_config: dict[str, Any], parameters: dict[str, Any], *, in_place: bool) -> list[dict[str, Any]] | None:
    network_map = parameters.get("network_map")
    # The target of each adapter, by its position in the manifest's
    # network_adapters. network_map is keyed by source network NAME, so it
    # cannot send two adapters on one source network to different targets;
    # a per-adapter entry wins over it, and network_map covers the rest.
    adapter_targets: dict[int, str] = {}
    adapter_map = parameters.get("network_adapter_map")
    for entry in adapter_map if isinstance(adapter_map, list) else []:
        if not isinstance(entry, dict):
            continue
        position = entry.get("index")
        target_network = str(entry.get("target_network") or "").strip()
        if isinstance(position, int) and not isinstance(position, bool) and target_network:
            adapter_targets[position] = target_network
    connect_nics = in_place or parameters.get("connect_nics", True) is not False
    if not (isinstance(network_map, dict) or adapter_targets or not connect_nics):
        return None
    remapped_adapters: list[dict[str, Any]] = []
    for position, adapter in enumerate(vm_config.get("network_adapters", []) or []):
        if not isinstance(adapter, dict):
            continue
        adapter_copy = dict(adapter)
        source_network = str(adapter_copy.get("network") or "")
        if position in adapter_targets:
            adapter_copy["network"] = adapter_targets[position]
        elif isinstance(network_map, dict) and source_network and source_network in network_map:
            adapter_copy["network"] = str(network_map[source_network])
        if adapter_copy.get("network") != adapter.get("network"):
            adapter_copy["source_network"] = source_network or None
        if not connect_nics:
            adapter_copy["connected"] = False
        remapped_adapters.append(adapter_copy)
    return remapped_adapters


def _naming_the_license(restore: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    @functools.wraps(restore)
    def run(task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
        try:
            return restore(task, progress_callback)
        except TaskStopRequested:
            raise
        except Exception as exc:
            parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
            if parameters.get("replica_marker") or cause_named(exc, REFUSED_BY_LICENSE) is None:
                raise
            host = str(parameters.get("target_host_name") or _get_hypervisor(task)["metadata"]["host"])
            raise VCenterBackupError(license_refusal_text(exc, host, "restores")) from exc

    return run


@_naming_the_license
def run_vcenter_restore(
    task: dict[str, Any],
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    start_time = time.time()

    try:
        from .vcenter import VCenterNode
    except ModuleNotFoundError as exc:
        logger.error("Missing dependency for restore: %s", exc)
        if exc.name in {"pyVim", "pyVmomi"}:
            raise VCenterBackupError(
                "vCenter restore support requires pyVmomi/pyVim to be installed"
            ) from exc
        raise

    hypervisor = _get_hypervisor(task)
    resource = _restore_source_resource(task)

    logger.info(
        "Starting vCenter restore task %s for hypervisor=%s resource=%s/%s",
        task.get("id"),
        task.get("hypervisor_id"),
        resource.get("resource_type"),
        resource.get("external_id"),
    )

    parameters = task.get("parameters", {})
    if not isinstance(parameters, dict):
        parameters = {}
    encryption_key = str(parameters.get("encryption_key") or "").strip()
    task_id = str(task.get("id") or "")
    selected_point_id = str(parameters.get("point_id") or "").strip()
    selected_point = _backup_point_by_id(selected_point_id) if selected_point_id else None
    repository = _resolve_task_repository(task)
    repository_type = str((repository or {}).get("type") or "").strip().lower()
    # Every repository now uses the .abr format. With no repository record,
    # treat it as local-file; abr_path in each manifest is an absolute path so
    # the file backend can locate the data. S3-backed disks still require an
    # explicit S3 repository (guarded below).
    if repository is None:
        repository = {"type": "local", "id": ""}
        repository_type = "local"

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

    tool_path = Path(str(parameters.get("tool_path") or _default_tool_path())).expanduser()
    logger.debug(
        "Restoring with host=%s port=%s verify_ssl=%s tool=%s",
        host,
        port,
        verify_ssl,
        tool_path,
    )
    if not tool_path.exists():
        raise VCenterBackupError(f"Restore tool not found: {tool_path}")

    transport_mode_value = parameters.get("transport_mode")
    if transport_mode_value is None or transport_mode_value == "":
        transport_mode = "nbdssl"
    else:
        requested_transport_mode = str(transport_mode_value).strip()
        transport_mode = None if requested_transport_mode.lower() in {"auto", "none", "omit"} else requested_transport_mode
    vsphere_transport = str(parameters.get("vsphere_transport") or VDDK)
    over_soap = vsphere_transport == SOAP
    transport_issue = transport_problem(vsphere_transport, tool_path, library=parameters_library(parameters))
    if transport_issue:
        raise VCenterBackupError(transport_issue)
    # Every abr-vmdk-tool that writes a disk gets exactly one of ABR_VMDK_TOOL_VDDK_LIB and ABR_VMDK_TOOL_VDDK_DIR
    # (or neither over SOAP), as the session recorded them when it was created.
    tool_env = tool_environment(parameters)
    logger.info(
        "Restore (task %s) writes its disks over %s; abr-vmdk-tool gets %s",
        task.get("id"),
        vsphere_transport,
        describe_tool_environment(parameters),
    )
    _emit_progress(
        progress_callback,
        "prepare",
        5,
        describe_access(parameters, verb="written"),
        worker_mode="vcenter-abr-vmdk-tool",
        vsphere_transport=vsphere_transport,
    )

    resource_type = str(resource.get("resource_type") or "")
    if resource_type == "virtual_machine":
        is_instant_recovery = bool(parameters.get("instant_recovery"))
        is_in_place = str(parameters.get("restore_mode") or "").strip().lower() == "in_place"
        if is_in_place and is_instant_recovery:
            raise VCenterBackupError("restore_mode 'in_place' is not compatible with instant_recovery")
        recovery_label = "In-place VM restore" if is_in_place else ("Instant VM recovery" if is_instant_recovery else "VM restore")
        restore_mode = "in-place" if is_in_place else ("instant-vm" if is_instant_recovery else "new-vm")

        manifest_path_value = parameters.get("manifest_path")
        manifest = _load_session_manifest(parameters, selected_point, repository, recovery_label)
        vm_config = manifest.get("vm_config", {})
        if not isinstance(vm_config, dict):
            raise VCenterBackupError("Backup manifest is missing vm_config")
        vm_config = dict(vm_config)
        source_firmware, requested_firmware = _resolve_restore_firmware(vm_config)
        firmware_override = str(parameters.get("firmware") or "").strip().lower()
        if firmware_override:
            if firmware_override not in {"bios", "efi"}:
                raise VCenterBackupError(f"Unsupported restore firmware override: {firmware_override!r}")
            requested_firmware = firmware_override
        vm_config["firmware"] = requested_firmware
        disk_entries = manifest.get("disks", [])
        if not isinstance(disk_entries, list) or not disk_entries:
            raise VCenterBackupError("Backup manifest does not contain any disks")

        network_map = parameters.get("network_map")
        restored_adapters = _restored_adapters(vm_config, parameters, in_place=is_in_place)
        if restored_adapters is not None:
            vm_config["network_adapters"] = restored_adapters

        source_vm_name = str(manifest.get("vm_name") or resource.get("name") or "")
        logger.debug(
            "Loaded VM restore manifest of restore point %s for VM %s with %d disk entries",
            selected_point_id or manifest_path_value,
            source_vm_name,
            len(disk_entries),
        )
        logger.info(
            "Loaded restore firmware metadata for VM %s: source firmware=%s requested firmware=%s",
            source_vm_name,
            source_firmware or "missing",
            requested_firmware,
        )
        default_target_vm_name = f"{source_vm_name}-ir" if is_instant_recovery else f"{source_vm_name}-restored"
        target_vm_name = str(parameters.get("target_vm_name") or default_target_vm_name).strip()
        target_host_name = str(parameters.get("target_host_name") or vm_config.get("source_host") or "").strip()
        target_datastore_name = str(
            parameters.get("target_datastore_name") or _derive_manifest_datastore_name(disk_entries)
        ).strip()
        datastore_map = parameters.get("datastore_map") if isinstance(parameters.get("datastore_map"), dict) else {}
        disk_targets: dict[int, str] = {}
        for entry in parameters.get("disk_datastore_map") if isinstance(parameters.get("disk_datastore_map"), list) else []:
            if not isinstance(entry, dict):
                continue
            position = entry.get("index")
            target_datastore = str(entry.get("target_datastore") or "").strip()
            if isinstance(position, int) and not isinstance(position, bool) and target_datastore:
                disk_targets[position] = target_datastore
        logger.info(
            "Preparing %s from %s to target VM %s on host %s datastore %s",
            recovery_label.lower(),
            source_vm_name,
            target_vm_name,
            target_host_name,
            target_datastore_name,
        )
        if not target_vm_name or not target_host_name or not target_datastore_name:
            raise VCenterBackupError(
                f"{recovery_label} requires target_vm_name, target_host_name, and target_datastore_name"
            )

        create_vm_name = _build_staging_vm_name(target_vm_name, task_id) if is_in_place else target_vm_name

        _emit_progress(
            progress_callback,
            "prepare",
            5,
            f"Preparing {recovery_label} for {target_vm_name}",
            worker_mode="vcenter-abr-vmdk-tool",
            source_vm_name=source_vm_name,
            target_vm_name=target_vm_name,
            target_host_name=target_host_name,
            target_datastore_name=target_datastore_name,
        )

        with VCenterNode(
            host, username, password, port=port, verify_ssl=verify_ssl, stop_check=stop_check_for(task_id)
        ) as node, node.session_keepalive():
            # From the sign-in to the creation of the VM a stop request ends no wait, see below
            node.stop_check = None
            service_type = node.get_service_type()
            is_virtual_center = service_type == "VirtualCenter"
            original: dict[str, Any] = {}
            in_place_disks: list[dict[str, Any]] = []
            kept_disks: list[dict[str, Any]] = []
            swapping = False
            vm_complete = False
            swap_plan: dict[str, Any] = {}
            if is_in_place:
                _recover_earlier_in_place(node, task, progress_callback)
                original = vcenter_inplace.describe_vm(
                    vcenter_inplace.find_original(
                        node,
                        vm_id=str(task.get("resource_external_id") or ""),
                        instance_uuid=str(vm_config.get("instance_uuid") or ""),
                        name=target_vm_name,
                    )
                )
                refused = vcenter_inplace.refusal(original)
                if refused:
                    raise VCenterBackupError(refused)
                in_place_disks, kept_disks = vcenter_inplace.plan_disks(original, disk_entries, task_id)
                target_vm_name = original["name"]
                target_host_name = original["host"] or target_host_name
                target_datastore_name = original["home_datastore"]
                create_vm_name = _build_staging_vm_name(target_vm_name, task_id)
                _emit_progress(
                    progress_callback,
                    "prepare",
                    6,
                    f"VM {target_vm_name} ({original['vm_id']}) on {target_host_name} is restored in place: its "
                    f"{len(in_place_disks)} disk(s) are written next to the current ones through a temporary VM "
                    f"{create_vm_name}, and the VM keeps running until they are complete",
                    worker_mode="vcenter-abr-vmdk-tool",
                    in_place_vm_id=original["vm_id"],
                    in_place_new_paths=[disk["new_path"] for disk in in_place_disks],
                )
                if original["snapshots"]:
                    _emit_progress(
                        progress_callback,
                        "prepare",
                        6,
                        f"VM {target_vm_name} has snapshot(s) {', '.join(original['snapshots'])}; they are kept, with the disks the "
                        "VM has now",
                        worker_mode="vcenter-abr-vmdk-tool",
                    )
            disk_provisioning: list[dict[str, Any]] = []
            disk_layers: list[list[dict[str, Any]]] = []
            chain_manifests = _manifests_read_already(parameters, selected_point, manifest)
            for index, disk in enumerate(disk_entries, start=1):
                if not isinstance(disk, dict):
                    raise VCenterBackupError("Backup manifest contains an invalid disk entry")
                if _disk_storage_mode(disk, repository) == "s3" and repository_type != "s3":
                    raise VCenterBackupError("Restore point requires an S3 repository selection")
                if selected_point is None:
                    raise VCenterBackupError("Restore session is missing point_id for .abr restore")
                layers = _resolve_abr_restore_layers(
                    selected_point=selected_point,
                    selected_disk=disk,
                    disk_index=index,
                    repository=repository,
                    manifests=chain_manifests,
                )
                if not layers:
                    raise VCenterBackupError(f"No .abr restore layers resolved for disk index {index}")
                disk_layers.append(layers)
                _fill_exact_capacity(disk, layers, repository)
                disk_provisioning.append(
                    _resolve_disk_provisioning(
                        parameters=parameters,
                        disk_entry=disk,
                        disk_index=index,
                    )
                )

            disk_layout = (
                _build_disk_layout(
                    disk_entries,
                    datastore_map,
                    target_datastore_name,
                    provisioning=disk_provisioning,
                    disk_targets=disk_targets,
                )
                if (is_virtual_center and not is_in_place) or over_soap
                else None
            )
            if is_in_place and disk_layout is not None:
                for layout_entry, planned_disk in zip(disk_layout, in_place_disks, strict=True):
                    layout_entry["path"] = planned_disk["new_path"]
                    layout_entry["datastore_name"] = planned_disk["datastore"]
            disk_placements = _disk_placements(disk_entries)
            replica_marker = str(parameters.get("replica_marker") or "")
            try:
                created_vm: dict[str, Any] = node.create_vm_shell(
                    vm_name=create_vm_name,
                    host_name=target_host_name,
                    datastore_name=target_datastore_name,
                    config_metadata=(
                        {**vm_config, "network_adapters": []}
                        if is_in_place
                        else {**vm_config, "annotation": replica_marker} if replica_marker else vm_config
                    ),
                    disk_layout=disk_layout,
                    disk_placements=disk_placements,
                    keep_mac_addresses=bool(parameters.get("preserve_mac_addresses")) and not replica_marker,
                    add_tpm=not (is_in_place or replica_marker),
                    **({"create_disks": False} if over_soap else {}),
                )
            except Exception as exc:
                if getattr(exc, "created_vm_name", None):
                    _remove_vm_left_by_failed_creation(node, exc, progress_callback)
                raise
            # A stop request from here on also ends the waits for vCenter. Before, it would leave behind a VM whose
            # creation vCenter goes on with.
            node.stop_check = stop_check_for(task_id)
            soap_cluster = node.compute_resource_name(target_host_name) if over_soap else None
            thick_kept_thin: list[int] = []
            try:
                if replica_marker or is_in_place:
                    _emit_progress(
                        progress_callback,
                        "prepare",
                        7,
                        f"Created {'the temporary ' if is_in_place else ''}VM {create_vm_name} on {target_host_name}",
                        worker_mode="vcenter-abr-vmdk-tool",
                        created_vm_id=str(created_vm.get("vm_moref") or ""),
                        **({"staging_vm_id": str(created_vm.get("vm_moref") or "")} if is_in_place else {}),
                    )
                logger.info(
                    "Created VM shell %s on host %s datastore %s with resulting firmware %s, "
                    "disk controllers %s, Secure Boot requested=%s",
                    create_vm_name,
                    target_host_name,
                    target_datastore_name,
                    created_vm.get("restored_firmware") or "unknown",
                    ", ".join(created_vm.get("disk_controllers") or []) or "unknown",
                    created_vm.get("requested_secure_boot"),
                )
                if disk_entries:
                    _report_disk_placements(progress_callback, disk_placements, created_vm.get("disk_controllers"))
                restored_network_adapters = _report_network_adapters(
                    progress_callback, created_vm.get("network_adapters"), target_host_name
                )
                _report_hardware(progress_callback, vm_config, created_vm, in_place=is_in_place)
                boot_order_report: list[dict[str, Any]] | None = None
                thumbprint = node.get_thumbprint()
                created_disk_paths = created_vm.get("disk_paths", [])
                if not isinstance(created_disk_paths, list):
                    created_disk_paths = []

                disk_targets_ready: list[tuple[str, dict[str, Any] | None]] = []
                for index, disk in enumerate(disk_entries, start=1):
                    source_datastore_path = str(disk.get("datastore_path") or "")
                    disk_datastore_name = _disk_target_datastore_name(disk, datastore_map, target_datastore_name, disk_targets, index)
                    restore_target = (
                        str(created_disk_paths[index - 1])
                        if (is_virtual_center or over_soap) and len(created_disk_paths) >= index
                        else _build_new_vm_disk_target_path(
                            disk_datastore_name,
                            create_vm_name,
                            source_datastore_path or f"disk-{index}.vmdk",
                            index,
                        )
                    )
                    if is_in_place and not over_soap:
                        restore_target = in_place_disks[index - 1]["new_path"]
                        disk_datastore_name = in_place_disks[index - 1]["datastore"]
                    provisioning = disk_provisioning[index - 1]
                    attachment: dict[str, Any] | None = None
                    if over_soap and not provisioning["thin_provisioned"]:
                        thick_kept_thin.append(index)
                    if (not is_virtual_center or is_in_place) and not over_soap:
                        node.create_managed_disk(
                            datastore_name=disk_datastore_name,
                            disk_path=restore_target,
                            capacity_gb=_disk_capacity_gb(disk),
                            disk_type_code=provisioning["code"],
                            eager_zeroed=provisioning["eager_zeroed"],
                        )
                        if is_in_place:
                            node.set_disk_uuid(restore_target, disk.get("uuid"), vm_name=create_vm_name)
                        attachment = node.attach_existing_disk(
                            create_vm_name,
                            restore_target,
                            disk_label=str(disk.get("disk_label") or f"Hard disk {index}"),
                            disk_uuid=disk.get("uuid"),
                            thin_provisioned=provisioning["thin_provisioned"],
                            eager_zeroed=provisioning["eager_zeroed"],
                            placement=disk_placements[index - 1] if disk_placements else None,
                        )
                    disk_targets_ready.append((restore_target, attachment))

                # Best-effort byte counters surfaced to the Activity page's Read/Sent
                # columns, mirroring run_vcenter_backup's approach in reverse: READ is
                # the .abr layer files' actual size in the repository (or, for S3 where
                # that's not cheap to measure, the target capacity estimate), and SENT
                # is the full decompressed size written to the datastore.
                moved_bytes: dict[int, tuple[int, int]] = {}
                meter = disk_lanes.DisksProgress(
                    progress_callback,
                    base=20,
                    end=80,
                    count=len(disk_entries),
                    summed=("processed_bytes", "transferred_bytes"),
                )
                shared_vm = (
                    disk_lanes.SharedVm(hold=lambda: node.block_relocation(str(created_vm.get("vm_moref") or "")))
                    if not over_soap
                    else None
                )

                def restore_disk(item: tuple[int, dict[str, Any]], halted: Callable[[], bool]) -> dict[str, Any]:
                    index, disk = item
                    abr_layers = disk_layers[index - 1]
                    disk_start_time = time.time()
                    disk_capacity_gb = _disk_capacity_gb(disk)
                    disk_sent_bytes = int(disk_capacity_gb * 1024**3)
                    disk_read_bytes = 0
                    if abr_layers:
                        disk_sent_bytes = layers_bytes(abr_layers, "logical_bytes", disk_sent_bytes)
                        if repository_type != "s3":
                            disk_read_bytes = sum(
                                _abr_backup_files_size_bytes(str(layer["abr_path"]), str(layer["abr_backup_name"]))
                                for layer in abr_layers
                            )
                        else:
                            disk_read_bytes = layers_bytes(abr_layers, "stored_bytes", int(disk_capacity_gb * 1024**3))

                    restore_target, attachment = disk_targets_ready[index - 1]
                    provisioning = disk_provisioning[index - 1]
                    requested_disk_type = provisioning["requested"]
                    resolved_disk_type_code = provisioning["code"]
                    logger.info(
                        "Restoring VM disk %d/%d from %s to %s",
                        index,
                        len(disk_entries),
                        abr_layers[-1]["source"] if abr_layers else "(none)",
                        restore_target,
                    )
                    progress = min(20 + int((index - 1) * 55 / max(len(disk_entries), 1)), 80)
                    progress_span = max(1, min(20 + int(index * 55 / max(len(disk_entries), 1)), 80) - progress)
                    disk_progress = meter.disk(index, progress)
                    _emit_progress(
                        disk_progress,
                        "transfer",
                        progress,
                        f"Restoring disk {index}/{len(disk_entries)} to {restore_target}",
                        worker_mode="vcenter-abr-vmdk-tool",
                        current_disk=restore_target,
                        processed_bytes=0,
                        transferred_bytes=0,
                    )
                    if abr_layers:
                        restore_runs = _abr_restore_runs(abr_layers, tool_path=tool_path, repository=repository)
                        if over_soap and len(restore_runs) > 1:
                            raise VCenterBackupError(_soap_chain_refusal(index, abr_layers))
                        layer_count = len(restore_runs)
                        for layer_index, layer in enumerate(restore_runs, start=1):
                            # A disk's .abr chain restores as several sequential
                            # subprocess runs (one per full/incremental layer),
                            # each reporting its own independent 0-100%. Map
                            # every layer onto its own slice of the disk's
                            # [progress, progress+progress_span) band instead of
                            # the whole band — otherwise each new layer's tool
                            # process restarts at 0% and gets remapped back to
                            # the start of the same band the previous layer just
                            # finished, so the bar visibly snaps backward every
                            # time a layer completes and the next one begins.
                            layer_base = progress + int((layer_index - 1) * progress_span / layer_count)
                            layer_span = max(
                                1,
                                progress + int(layer_index * progress_span / layer_count) - layer_base,
                            )
                            # Split this disk's byte budget across its layers the
                            # same way its progress band is split, so the counters
                            # and the bar advance together instead of each layer
                            # replaying the whole disk's bytes from the start.
                            layer_read_base = int((layer_index - 1) * disk_read_bytes / layer_count)
                            layer_read_bytes = int(layer_index * disk_read_bytes / layer_count) - layer_read_base
                            layer_sent_base = int((layer_index - 1) * disk_sent_bytes / layer_count)
                            layer_sent_bytes = int(layer_index * disk_sent_bytes / layer_count) - layer_sent_base
                            command = _build_abr_restore_command(
                                tool_path=tool_path,
                                repository=repository,
                                abr_path=str(layer["abr_path"]),
                                backup_name=str(layer["abr_backup_name"]),
                                remote_datastore_path=restore_target,
                                host=host,
                                port=port,
                                username=username,
                                password=password,
                                thumbprint=thumbprint,
                                vm_moref=_format_vm_spec(str(created_vm["vm_moref"]), service_type),
                                transport_mode=transport_mode if is_virtual_center else None,
                                encryption_key=encryption_key,
                                force=str(layer.get("store_mode") or "").strip().lower() != "full",
                                source_names=layer.get("source_names"),
                                index_digests=layer_digests(layer),
                                api=vsphere_transport,
                                cluster=soap_cluster,
                            )
                            logger.info(
                                ".abr restore command preview for task %s disk %d/%d layer %d/%d: %s",
                                task.get("id"),
                                index,
                                len(disk_entries),
                                layer_index,
                                layer_count,
                                _redact_restore_command(command),
                            )
                            completed = _run_restore_layer(
                                command,
                                data_host=target_host_name,
                                repository=repository,
                                disk_label=f"disk {index}/{len(disk_entries)}",
                                datastore_path=restore_target,
                                progress_callback=disk_progress,
                                env=tool_env,
                                check=False,
                                capture_output=True,
                                text=True,
                                should_cancel=lambda: halted() or cancel_requested(task_id),
                                shared_vm=shared_vm,
                                on_progress=_disk_tool_progress_reporter(
                                    disk_progress,
                                    base_progress=layer_base,
                                    progress_span=layer_span,
                                    message_prefix=f"Restoring disk {index}/{len(disk_entries)}",
                                    base_read_bytes=layer_read_base,
                                    disk_total_bytes=layer_read_bytes,
                                    base_sent_bytes=layer_sent_base,
                                    disk_sent_bytes=layer_sent_bytes,
                                ),
                            )
                            if completed.returncode != 0:
                                stderr = (completed.stderr or completed.stdout or "").strip()
                                logger.error(
                                    ".abr disk restore command failed for %s layer %s: %s",
                                    restore_target,
                                    layer.get("source"),
                                    stderr or f"exit code {completed.returncode}",
                                )
                                raise VCenterBackupError(_restore_failure(restore_target, layer.get("source"), completed))
                    else:
                        raise VCenterBackupError(
                            f"No .abr restore layers resolved for disk index {index}"
                        )
                    if over_soap:
                        attachment = node.adopt_restored_disk(
                            create_vm_name, created_vm["planned_disks"][index - 1], vm_moref=str(created_vm.get("vm_moref") or "")
                        )
                    disk_duration = time.time() - disk_start_time
                    logger.info("Successfully restored disk %d in %.2f seconds.", index, disk_duration)
                    moved_bytes[index] = (disk_read_bytes, disk_sent_bytes)
                    report_end = _emit_progress if over_soap else _note_after_swap
                    report_end(
                        disk_progress,
                        "transfer",
                        progress + progress_span,
                        (
                            f"Disk {index}/{len(disk_entries)} attached to {attachment['controller']} unit {attachment['unit']}"
                            if over_soap
                            else f"Restored disk {index}/{len(disk_entries)} to {restore_target}"
                        ),
                        worker_mode="vcenter-abr-vmdk-tool",
                        processed_bytes=disk_read_bytes,
                        transferred_bytes=disk_sent_bytes,
                    )
                    return {
                        "index": index,
                        "source_backup_path": abr_layers[-1]["source"],
                        "storage_mode": _disk_storage_mode(disk, repository),
                        "restore_layers": abr_layers,
                        "restored_datastore_path": restore_target,
                        "backup_mode": manifest.get("backup_mode"),
                        "source_disk_type_code": disk.get("source_disk_type_code"),
                        "source_disk_type_name": disk.get("source_disk_type_name"),
                        "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                        "attachment": attachment,
                        **_disk_type_details(
                            requested_disk_type,
                            resolved_disk_type_code,
                            provisioning["eager_zeroed"],
                        ),
                    }

                lanes = 1 if over_soap else disk_lanes.parallel_disks(len(disk_entries))
                if lanes > 1:
                    _emit_progress(
                        progress_callback,
                        "transfer",
                        20,
                        f"Restoring {lanes} of the {len(disk_entries)} disks of {target_vm_name} at a time",
                        worker_mode="vcenter-abr-vmdk-tool",
                    )
                blocked_moref = str(created_vm.get("vm_moref") or "") if shared_vm is not None else ""
                endpoint = _endpoint_name(service_type)
                if blocked_moref:
                    _record_access_lock(progress_callback, create_vm_name, blocked_moref, endpoint=endpoint)
                restored_disks = disk_lanes.run_in_lanes(
                    list(enumerate(disk_entries, start=1)), restore_disk, lanes=lanes
                )
                if blocked_moref:
                    temporary = is_in_place or bool(parameters.get("temporary_vm"))
                    set_for = None if temporary else "replication" if replica_marker else "restore"
                    _lift_relocation_block(
                        node, task, create_vm_name, blocked_moref, endpoint, progress_callback, set_for=set_for
                    )
                total_read_bytes = sum(read for read, _sent in moved_bytes.values())
                total_sent_bytes = sum(sent for _read, sent in moved_bytes.values())

                # Every disk of a new VM is written, so nothing below may destroy it: what still fails is a warning, and a
                # stop request leaves the VM as it is
                vm_complete = not is_in_place
                node.stop_check = None
                note = _note_after_swap if vm_complete else _emit_progress

                if thick_kept_thin:
                    message = (
                        f"Over the vSphere SOAP API restored disks are thin: disk(s) {', '.join(str(i) for i in thick_kept_thin)} "
                        "asked for thick provisioning and stay thin"
                    )
                    logger.warning("%s (task %s)", message, task.get("id"))
                    note(
                        progress_callback,
                        "transfer",
                        80,
                        message,
                        worker_mode="vcenter-abr-vmdk-tool",
                        warning={"code": "soap_thin_disks", "message": message, "disks": thick_kept_thin},
                    )
                source_boot_order = vm_config.get("boot_order")
                if isinstance(source_boot_order, list) and source_boot_order and not is_in_place:
                    try:
                        boot_order_report = node.apply_boot_order(
                            create_vm_name,
                            source_boot_order,
                            network_adapters=created_vm.get("network_adapters"),
                            vm_moref=str(created_vm.get("vm_moref") or ""),
                        )
                    except Exception as exc:
                        _warn_restored_vm(
                            progress_callback,
                            task,
                            target_vm_name,
                            "boot_order_not_restored",
                            f"{target_vm_name} is restored but its boot order could not be set: {exc}",
                        )
                    else:
                        _report_boot_order(progress_callback, boot_order_report)

                if is_in_place:
                    swap_plan = {
                        "vm_id": original["vm_id"],
                        "name": target_vm_name,
                        "was_powered_on": original["powered_on"],
                        "staging_vm_id": str(created_vm.get("vm_moref") or ""),
                        "staging_name": create_vm_name,
                        "guard_snapshot": f"{vcenter_inplace.GUARD_PREFIX}{task_id[:8]}",
                        "old_bases": [disk["old_base"] for disk in in_place_disks if disk.get("old_base")],
                        "disks": in_place_disks,
                    }
                    try:
                        _emit_progress(
                            progress_callback,
                            "finalize",
                            84,
                            f"All {len(in_place_disks)} disk(s) of {target_vm_name} are written; replacing its disks with them",
                            worker_mode="vcenter-abr-vmdk-tool",
                            swap_plan=swap_plan,
                        )
                    except TaskStopRequested:
                        _note_after_swap(progress_callback, "finalize", 84, "", swap_plan={}, log_entry=False)
                        raise
                    swapping = True
                    outcome = vcenter_inplace.switch(
                        node,
                        swap_plan,
                        {**vm_config, "keep_mac_addresses": bool(parameters.get("preserve_mac_addresses"))},
                        selected_point_id,
                        lambda progress, message, level: _note_after_swap(
                            progress_callback, "finalize", progress, message, worker_mode="vcenter-abr-vmdk-tool", log_level=level
                        ),
                        lambda plan: _note_after_swap(progress_callback, "finalize", 86, "", swap_plan=dict(plan), log_entry=False),
                    )
                    _note_after_swap(progress_callback, "finalize", 87, "", swap_plan={}, staging_vm_id="", access_lock=None, log_entry=False)
                    _finish_in_place(progress_callback, target_vm_name, kept_disks, selected_point_id, outcome)
                    try:
                        from python.srv.services.engine import inventory_admin

                        inventory_admin.schedule_inventory_discovery(str(task["hypervisor_id"]), force=True)
                    except Exception:
                        logger.warning("Failed to schedule post-restore inventory rescan for hypervisor %s", task.get("hypervisor_id"), exc_info=True)

                power_state: dict[str, Any] | None = None
                if vm_complete and cancel_requested(task_id):
                    _warn_restored_vm(
                        progress_callback,
                        task,
                        target_vm_name,
                        "stopped_after_completion",
                        f"Stop requested after every disk of {target_vm_name} was written: the VM was kept"
                        + (" and not powered on" if parameters.get("power_on") else ""),
                    )
                elif bool(parameters.get("power_on")):
                    note(
                        progress_callback,
                        "finalize",
                        90,
                        f"Powering on recovered VM {target_vm_name}",
                        worker_mode="vcenter-abr-vmdk-tool",
                        target_vm_name=target_vm_name,
                    )
                    try:
                        power_state = node.power_on_vm(
                            target_vm_name,
                            vm_moref=original["vm_id"] if is_in_place else str(created_vm.get("vm_moref") or ""),
                        )
                    except Exception as exc:
                        if not vm_complete:
                            raise
                        _warn_restored_vm(
                            progress_callback,
                            task,
                            target_vm_name,
                            "power_on_failed",
                            f"{target_vm_name} is restored but did not start: {exc}",
                        )
            except Exception as exc:
                node.stop_check = None
                if is_in_place and swapping:
                    if swap_plan.get("undone"):
                        _note_after_swap(progress_callback, "finalize", 86, "", swap_plan={}, staging_vm_id="", log_entry=False)
                    raise
                if vm_complete:
                    raise
                outcome = "stopped" if isinstance(exc, TaskStopRequested) else "failed"
                created_moref = str(created_vm.get("vm_moref") or "")
                if not created_moref:
                    logger.error(
                        "Restore %s for VM shell %s, but the restore holds no moRef for the VM it created; "
                        "nothing is destroyed, because a VM found by that name need not be this restore's.",
                        outcome,
                        create_vm_name,
                    )
                    raise
                logger.warning(
                    "Restore %s for VM shell %s; destroying the VM it created (moRef=%s) and cleaning up.",
                    outcome,
                    create_vm_name,
                    created_moref,
                )
                _remove_created_vm(
                    node, create_vm_name, created_moref, target_host_name, progress_callback, for_replication=bool(replica_marker)
                )
                if is_in_place:
                    _remove_new_disks(node, target_vm_name, [disk["new_path"] for disk in in_place_disks], progress_callback)
                raise

        total_duration = time.time() - start_time
        logger.info(
            "%s completed for %s with %d restored disk(s) in %.2f seconds.",
            recovery_label,
            target_vm_name,
            len(restored_disks),
            total_duration,
        )
        return {
            "operation": "restore",
            "worker_mode": "vcenter-abr-vmdk-tool",
            "hypervisor_kind": "vcenter",
            "restore_mode": restore_mode,
            "identity_preserved": is_in_place,
            "placement_preserved": True if is_in_place else None,
            "source_vm_name": source_vm_name,
            "target_vm_name": target_vm_name,
            "target_host_name": target_host_name,
            "target_datastore_name": target_datastore_name,
            "cache_datastore_name": parameters.get("cache_datastore_name") if is_instant_recovery else None,
            "reason": parameters.get("reason"),
            "manifest_path": str(Path(str(manifest_path_value)).expanduser().resolve()) if manifest_path_value else None,
            "vm_config": vm_config,
            "source_firmware": source_firmware,
            "requested_firmware": requested_firmware,
            "restored_firmware": created_vm.get("restored_firmware"),
            "requested_scsi_controller_type": created_vm.get("requested_scsi_controller_type"),
            "disk_controllers": created_vm.get("disk_controllers"),
            "requested_secure_boot": created_vm.get("requested_secure_boot"),
            "disk_count": len(restored_disks),
            "disks": restored_disks,
            "disk_type": parameters.get("disk_type"),
            "disk_types": parameters.get("disk_types") if isinstance(parameters.get("disk_types"), dict) else None,
            "network_map": network_map if isinstance(network_map, dict) else None,
            "network_adapters": restored_network_adapters,
            "boot_order": boot_order_report,
            "transport_mode": transport_mode if vsphere_transport != SOAP else None,
            "vsphere_transport": vsphere_transport,
            "service_type": service_type,
            "power_on": bool(parameters.get("power_on")),
            "power_state": power_state,
            "processed_bytes": total_read_bytes,
            "transferred_bytes": total_sent_bytes,
            "finished_at": utc_now(),
            **({"target_vm_id": str(created_vm.get("vm_moref") or "")} if parameters.get("replica_marker") else {}),
            **({"target_vm_id": original["vm_id"], "kept_disks": [disk["path"] for disk in kept_disks]} if is_in_place else {}),
        }

    if resource_type != "disk":
        raise VCenterBackupError("vCenter restore currently supports disk resources only")

    payload = resource.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    vm_id = str(payload.get("vm_id") or "")
    original_datastore_path = str(payload.get("datastore_path") or "")
    if not vm_id or not original_datastore_path:
        raise VCenterBackupError("Selected disk resource is missing vm_id or datastore_path")

    vm_resource = _get_vm_resource(str(task["hypervisor_id"]), vm_id)
    vm_name = str(vm_resource.get("name") or "")
    if not vm_name:
        raise VCenterBackupError(f"Virtual machine name not found for {vm_id}")

    manifest_path_value = parameters.get("manifest_path")
    manifest_disk_entry: dict[str, Any] | None = None
    source_manifest_path = ""
    abr_layers: list[dict[str, Any]] = []
    if manifest_path_value or selected_point is not None:
        manifest = _load_session_manifest(parameters, selected_point, repository, "Disk restore")
        manifest_disk_entry = _resolve_manifest_disk_entry_for_resource(
            manifest,
            resource_payload=payload,
        )
        if _disk_storage_mode(manifest_disk_entry, repository) == "s3" and repository_type != "s3":
            raise VCenterBackupError("Restore point requires an S3 repository selection")
        if selected_point is None:
            raise VCenterBackupError("Restore session is missing point_id for .abr restore")
        abr_layers = _resolve_abr_restore_layers(
            selected_point=selected_point,
            selected_disk=manifest_disk_entry,
            disk_index=int(manifest_disk_entry.get("index") or 1),
            repository=repository,
            manifests=_manifests_read_already(parameters, selected_point, manifest),
        )
        if not abr_layers:
            raise VCenterBackupError(f"No .abr restore layers resolved for disk {original_datastore_path}")
        _fill_exact_capacity(manifest_disk_entry, abr_layers, repository)
        source_manifest_path = str(Path(str(manifest_path_value)).expanduser().resolve()) if manifest_path_value else ""
    else:
        # abr-vmdk-tool restores .abr backups only; there is no clone command
        # to push a bare VMDK at a datastore.
        raise VCenterBackupError(
            "Disk restore requires a restore point (parameters.point_id); restoring from a plain "
            "parameters.backup_path VMDK is no longer supported"
        )

    disk_type_source = manifest_disk_entry if manifest_disk_entry is not None else payload
    disk_provisioning = _resolve_disk_provisioning(
        parameters=parameters,
        disk_entry=disk_type_source,
    )
    requested_disk_type = disk_provisioning["requested"]
    resolved_disk_type_code = disk_provisioning["code"]
    logger.debug(
        "Resolved disk restore types: requested=%s resolved=%s eager_zeroed=%s",
        requested_disk_type,
        resolved_disk_type_code,
        disk_provisioning["eager_zeroed"],
    )

    attach_to_vm = bool(parameters.get("attach_to_vm", True))
    restored_datastore_path = str(
        parameters.get("restored_datastore_path")
        or _build_restore_target_path(original_datastore_path, str(task["id"]))
    )

    logger.info(
        "Preparing disk restore for VM %s to datastore path %s",
        vm_name,
        restored_datastore_path,
    )
    _emit_progress(
        progress_callback,
        "prepare",
        5,
        f"Preparing VMware disk restore for {vm_name}",
        worker_mode="vcenter-abr-vmdk-tool",
        vm_name=vm_name,
        backup_path=str(abr_layers[-1]["source"]),
        restore_target=restored_datastore_path,
    )

    stop_check = stop_check_for(str(task.get("id") or ""))
    with VCenterNode(
        host, username, password, port=port, verify_ssl=verify_ssl, stop_check=stop_check
    ) as node, node.session_keepalive():
        disk_start_time = time.time()
        service_type = node.get_service_type()
        is_virtual_center = service_type == "VirtualCenter"
        try:
            vm_moref = node.use_vm(vm_name, **recorded_identity(vm_resource))
        except ValueError as exc:
            raise VCenterBackupError(str(exc)) from exc
        vm = node._get_vm(vm_name)
        vm_host_name = str(getattr(getattr(getattr(vm, "runtime", None), "host", None), "name", "") or "")
        thumbprint = node.get_thumbprint()
        logger.debug("Found VM %s with MoRef %s", vm_name, vm_moref)

        restore_target_datastore_name, _, _ = _parse_datastore_path(restored_datastore_path)
        capacity_gb = _disk_capacity_gb(disk_type_source)
        soap_cluster = None
        if over_soap:
            if attach_to_vm and str(getattr(vm.runtime, "powerState", "")) != "poweredOff":
                raise VCenterBackupError(
                    f"VM {vm_name} is running: over the vSphere SOAP API a disk is restored into a powered-off VM only. "
                    "Power it off, restore the disk unattached, or use the VDDK transport"
                )
            soap_cluster = node.compute_resource_name(vm_host_name)
        else:
            node.create_managed_disk(
                datastore_name=restore_target_datastore_name,
                disk_path=restored_datastore_path,
                capacity_gb=capacity_gb,
                disk_type_code=resolved_disk_type_code,
                eager_zeroed=disk_provisioning["eager_zeroed"],
            )

        try:
            attachment: dict[str, Any] | None = None
            # The VM spec stays set even for a detached restore: abr-vmdk-tool
            # needs --vm to open a VMDK through a host.
            restore_vm_spec = _format_vm_spec(vm_moref, service_type)
            if over_soap and not attach_to_vm:
                restore_vm_spec = None
            if attach_to_vm and not over_soap:
                attachment = node.attach_existing_disk(
                    vm_name,
                    restored_datastore_path,
                    disk_uuid=(manifest_disk_entry or {}).get("uuid"),
                    thin_provisioned=disk_provisioning["thin_provisioned"],
                    eager_zeroed=disk_provisioning["eager_zeroed"],
                )

            # Best-effort byte counters (see the full-VM restore path above for the
            # same approach): READ is the .abr layer files' actual repository size
            # (or the capacity estimate for S3 / a direct backup_path clone), SENT
            # is the full decompressed size written to the datastore.
            sent_bytes = int(capacity_gb * 1024**3)
            if abr_layers:
                sent_bytes = layers_bytes(abr_layers, "logical_bytes", sent_bytes)
                if repository_type != "s3":
                    read_bytes = sum(
                        _abr_backup_files_size_bytes(str(layer["abr_path"]), str(layer["abr_backup_name"]))
                        for layer in abr_layers
                    )
                else:
                    read_bytes = layers_bytes(abr_layers, "stored_bytes", int(capacity_gb * 1024**3))
            else:
                read_bytes = sent_bytes

            _emit_progress(
                progress_callback,
                "transfer",
                30,
                f"Restoring backup VMDK to {restored_datastore_path}",
                worker_mode="vcenter-abr-vmdk-tool",
                current_disk=restored_datastore_path,
                # Nothing has moved yet -- the per-layer reporter below interpolates
                # up to read_bytes/sent_bytes as the transfer runs. Reporting the
                # finished figures here left the console with no delta to derive a
                # rate from, so a disk restore showed no throughput.
                processed_bytes=0,
                transferred_bytes=0,
            )

            if abr_layers:
                # Same fix as the full-VM restore path above: a multi-layer .abr
                # chain runs as several sequential subprocesses, each reporting
                # its own independent 0-100% — give each layer its own slice of
                # the [30, 80) band instead of remapping every layer onto the
                # whole band, which snaps the bar back to 30% each time a layer
                # finishes and the next one starts.
                restore_runs = _abr_restore_runs(abr_layers, tool_path=tool_path, repository=repository)
                if over_soap and len(restore_runs) > 1:
                    raise VCenterBackupError(_soap_chain_refusal(1, abr_layers))
                layer_count = len(restore_runs)
                for layer_index, layer in enumerate(restore_runs, start=1):
                    layer_base = 30 + int((layer_index - 1) * 50 / layer_count)
                    layer_span = max(1, 30 + int(layer_index * 50 / layer_count) - layer_base)
                    # Byte budget split across layers the same way the progress band
                    # is, so counters and bar advance together.
                    layer_read_base = int((layer_index - 1) * read_bytes / layer_count)
                    layer_read_bytes = int(layer_index * read_bytes / layer_count) - layer_read_base
                    layer_sent_base = int((layer_index - 1) * sent_bytes / layer_count)
                    layer_sent_bytes = int(layer_index * sent_bytes / layer_count) - layer_sent_base
                    command = _build_abr_restore_command(
                        tool_path=tool_path,
                        repository=repository,
                        abr_path=str(layer["abr_path"]),
                        backup_name=str(layer["abr_backup_name"]),
                        remote_datastore_path=restored_datastore_path,
                        host=host,
                        port=port,
                        username=username,
                        password=password,
                        thumbprint=thumbprint,
                        vm_moref=restore_vm_spec,
                        transport_mode=transport_mode if is_virtual_center else None,
                        encryption_key=encryption_key,
                        force=str(layer.get("store_mode") or "").strip().lower() != "full",
                        source_names=layer.get("source_names"),
                        index_digests=layer_digests(layer),
                        api=vsphere_transport,
                        cluster=soap_cluster,
                    )
                    logger.info(
                        ".abr disk restore command preview for task %s layer %d/%d: %s",
                        task.get("id"),
                        layer_index,
                        layer_count,
                        _redact_restore_command(command),
                    )
                    completed = _run_restore_layer(
                        command,
                        data_host=vm_host_name,
                        repository=repository,
                        disk_label="the disk",
                        datastore_path=restored_datastore_path,
                        progress_callback=progress_callback,
                        env=tool_env,
                        check=False,
                        capture_output=True,
                        text=True,
                        should_cancel=lambda: cancel_requested(task_id),
                        on_progress=_disk_tool_progress_reporter(
                            progress_callback,
                            base_progress=layer_base,
                            progress_span=layer_span,
                            message_prefix=f"Restoring backup VMDK to {restored_datastore_path}",
                            base_read_bytes=layer_read_base,
                            disk_total_bytes=layer_read_bytes,
                            base_sent_bytes=layer_sent_base,
                            disk_sent_bytes=layer_sent_bytes,
                        ),
                    )
                    if completed.returncode != 0:
                        stderr = (completed.stderr or completed.stdout or "").strip()
                        logger.error(
                            ".abr disk restore command failed for %s layer %s: %s",
                            restored_datastore_path,
                            layer.get("source"),
                            stderr or f"exit code {completed.returncode}",
                        )
                        raise VCenterBackupError(_restore_failure(restored_datastore_path, layer.get("source"), completed))
            else:
                raise VCenterBackupError(
                    f"No .abr restore layers resolved for {restored_datastore_path}"
                )
            disk_duration = time.time() - disk_start_time
            logger.info("Disk cloning to %s completed in %.2f seconds.", restored_datastore_path, disk_duration)
            if over_soap and attach_to_vm:
                node.detach_disk(vm_name, restored_datastore_path)
                node.set_disk_uuid(restored_datastore_path, (manifest_disk_entry or {}).get("uuid"), vm_name=vm_name)
                attachment = node.attach_existing_disk(vm_name, restored_datastore_path, thin_provisioned=True)
            if over_soap and not disk_provisioning["thin_provisioned"]:
                message = "Over the vSphere SOAP API restored disks are thin: this disk asked for thick provisioning and stays thin"
                logger.warning("%s (task %s)", message, task.get("id"))
                _emit_progress(
                    progress_callback,
                    "attach",
                    80,
                    message,
                    worker_mode="vcenter-abr-vmdk-tool",
                    warning={"code": "soap_thin_disks", "message": message, "disks": [1]},
                )

            if attach_to_vm:
                logger.info("Attached restored disk %s to VM %s before clone", restored_datastore_path, vm_name)
                _emit_progress(
                    progress_callback,
                    "attach",
                    80,
                    f"Attached restored disk to {vm_name}",
                    worker_mode="vcenter-abr-vmdk-tool",
                    current_disk=restored_datastore_path,
                    processed_bytes=read_bytes,
                    transferred_bytes=sent_bytes,
                )
        except Exception:
            logger.warning(
                "Disk restore to %s did not finish; detaching and deleting the disk it created.",
                restored_datastore_path,
            )
            try:
                node.detach_disk(vm_name, restored_datastore_path)
                node.delete_managed_disk(restored_datastore_path)
            except Exception:
                logger.exception(
                    "Failed to remove the restored disk %s during cleanup.",
                    restored_datastore_path,
                )
            raise

        total_duration = time.time() - start_time
        logger.info(
            "Disk restore completed for VM %s attached=%s in %.2f seconds.",
            vm_name,
            attach_to_vm,
            total_duration
        )

        return {
            "operation": "restore",
            "worker_mode": "vcenter-abr-vmdk-tool",
            "hypervisor_kind": "vcenter",
            "vm_name": vm_name,
            "vm_external_id": vm_id,
            "source_backup_path": str(abr_layers[-1]["source"]),
            "storage_mode": _disk_storage_mode(disk_type_source, repository),
            "restore_layers": abr_layers if abr_layers else None,
            "manifest_path": source_manifest_path or None,
            "original_datastore_path": original_datastore_path,
            "restored_datastore_path": restored_datastore_path,
            "attached_to_vm": attach_to_vm,
            "attachment": attachment,
            "source_disk_type_code": disk_type_source.get("source_disk_type_code"),
            "source_disk_type_name": disk_type_source.get("source_disk_type_name"),
            **_disk_type_details(
                requested_disk_type,
                resolved_disk_type_code,
                disk_provisioning["eager_zeroed"],
            ),
            "disk_type": requested_disk_type,
            "transport_mode": transport_mode if vsphere_transport != SOAP else None,
            "vsphere_transport": vsphere_transport,
            "service_type": service_type,
            "processed_bytes": read_bytes,
            "transferred_bytes": sent_bytes,
            "finished_at": utc_now(),
        }
