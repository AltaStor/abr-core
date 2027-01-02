# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Restore a Hyper-V VM from a restore point, in place or as a new VM.

Out of place (``restore_mode`` "new_vm"): the disks are written as VHDX files
on the chosen host and storage, and a new VM with the backup's hardware,
firmware and network adapters (on the mapped virtual switches) is built around
them with create_vm_shell / attach_existing_disk -- the same interface the
vCenter plugin restores through. The source VM is not touched.

In place ("in_place"): the VM itself is kept -- its id and cluster role --
and its disks are replaced. The restored disks are written next to the
current ones under new names; once all are written the VM is turned off, set
back to the configuration the backup recorded, network adapters included, and
pointed at the new files, and only then are the files it used before deleted.
A VM with checkpoints is refused: replacing a disk under a checkpoint chain
would break the chain.

Each disk is written by abr-vhdx-tool on the target node, straight from the
repository: ``restore --vhdx`` creates the VHDX from the full backup and
applies the incrementals up to the restore point onto it, in order. A dynamic
disk gets the block size of its source, and a fixed one is created as fixed.
With a tool from before it could do that, a fixed disk is restored as a
dynamic one and converted on the host afterwards.

Everything is checked against the host before the first byte moves: the
target storage exists on the host and has room, the mapped virtual switches
exist, the VM name is free (or, in place, the VM is there and has no
checkpoints). A failure afterwards removes what the restore created and, in
place, points the VM back at its original disks.
"""

from __future__ import annotations

import functools
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import PureWindowsPath
from typing import Any, Callable

from ...core.mongo_db_wrapper import BACKUPS, HYPERVISORS, REPOSITORIES, TASKS, catalog_records
from ...core.progress_limits import progress_timeout_seconds
from ...core.server_defaults import env_int
from ...core.storage_tool import chain_source_names, is_s3_repository
from ...core.subprocess_util import ProcessCancelled
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...core.utils import utc_now
from ...services.backup_mode import restore_point_copied_at, restore_point_taken_at
from ..vcenter.vcenter_backup import (
    VCenterBackupError,
    _emit_progress,
    _resolve_tool_timeout_seconds,
)
from ..vcenter.vcenter_restore import _resolve_abr_restore_layers
from . import disk_lanes, vhdx_tool
from .hyperv import (
    RECONNECT_PAUSE_SECONDS,
    DiskToolStalledError,
    HyperVError,
    HyperVNode,
    HyperVUnreachableError,
    _slot_sort_key,
    reconnect_seconds,
    recorded_adapter_settings,
    recorded_mac,
    recorded_vlan,
    vlan_text,
)
from .hyperv_backup import (
    WORKER_MODE,
    _storage_opens,
    _wait_for_storage,
    connection_settings,
    damaged_data,
    lost_storage_reading,
    open_node,
    refused_key,
    share_lost_unopened,
)

logger = logging.getLogger(__name__)

HYPERVISOR_KIND = "hyper-v"

ProgressCallback = Callable[[dict[str, object]], None] | None

# The steps, in percent, in which a session is told how far the creation of a fixed disk is.
ALLOCATION_REPORT_STEP = 25
CHECKPOINT_WAIT_SECONDS = 600
CHECKPOINT_POLL_SECONDS = 10
REMOVE_FILES_TRIES = 6
_CHAINED_DISKS = (".vhdx", ".avhdx", ".vhd", ".avhd")
_RESTORED_SUFFIX = re.compile(r"(-restored-\d{14}(-\d+)?)+$")
FALLBACK_LOADER = "\\EFI\\BOOT\\BOOTX64.EFI"
WINDOWS_LOADER = "\\EFI\\MICROSOFT\\BOOT\\BOOTMGFW.EFI"
_THIN_REQUESTS = {"thin", "dynamic", "thin-provisioned", "thin_provisioned"}
_THICK_REQUESTS = {"thick", "fixed", "thick_eager", "eager-zeroed", "thick_lazy", "eagerzeroedthick", "lazyzeroedthick"}


class HyperVRestoreError(RuntimeError):
    pass


def _emit(progress_callback: ProgressCallback, stage: str, progress: int, message: str, **extra: object) -> None:
    _emit_progress(progress_callback, stage, progress, message, worker_mode=WORKER_MODE, **extra)


def _warn(
    progress_callback: ProgressCallback, stage: str, progress: int, message: str, *, code: str = "", vm_name: str = ""
) -> None:
    logger.warning("%s", message)
    warning = {"warning": {"code": code, "message": message, "vm_name": vm_name}} if code else {}
    _emit(progress_callback, stage, progress, message, log_level="warn", **warning)


def _gib(value: int | float | None) -> str:
    return "unknown" if value is None else f"{float(value) / 1024**3:.2f} GiB"


def _load_manifest(parameters: dict[str, Any]) -> dict[str, Any]:
    from ...services import session_manifests

    point_id = str(parameters.get("point_id") or "")
    point = BACKUPS.get(point_id) if point_id else None
    point = point if isinstance(point, dict) else {"id": point_id, "repository_id": parameters.get("repository_id")}
    placement = {
        "repository_id": parameters.get("repository_id") or point.get("repository_id"),
        "manifest_path": str(parameters.get("manifest_path") or ""),
    }
    try:
        manifest = session_manifests.restore_manifest(point, placement=placement)
    except (session_manifests.ManifestNotFound, session_manifests.ManifestUnreadable) as exc:
        raise HyperVRestoreError(f"The manifest of restore point {point_id} cannot be read: {exc}") from exc
    if str(manifest.get("hypervisor_kind") or "") != HYPERVISOR_KIND:
        raise HyperVRestoreError(f"Restore point {point_id} was not written by a Hyper-V backup")
    return manifest


def _layout_note(item: dict[str, Any]) -> str:
    """What the session is told of the layout a restored disk is created with."""
    layout = item.get("layout") or []
    if "--fixed" in layout:
        return ", into a fixed VHDX that Windows fills with zeros first"
    if "--block-size" in layout:
        size = int(layout[layout.index("--block-size") + 1])
        return f", into a VHDX with the source's block size of {size // 2**20} MiB"
    return ""


def _provisioning(disk: dict[str, Any], requested: str | None) -> str:
    value = str(requested or "").strip().lower()
    if value in _THIN_REQUESTS:
        return "dynamic"
    if value in _THICK_REQUESTS:
        return "fixed"
    return "fixed" if str(disk.get("vhd_type") or "").lower() == "fixed" else "dynamic"


def _restore_layers(
    point: dict[str, Any] | None, disk: dict[str, Any], index: int, repository: dict[str, Any]
) -> list[dict[str, Any]]:
    """The backups that make up this disk at the restore point -- its full
    backup, then each incremental up to the point -- with what each holds."""
    if point is None:
        layers = [
            {"abr_path": str(disk.get("abr_path") or ""), "abr_backup_name": str(disk.get("abr_backup_name") or "")}
        ]
    else:
        layers = _resolve_abr_restore_layers(
            selected_point=point, selected_disk=disk, disk_index=int(disk.get("index") or index), repository=repository
        )
    if not layers or not all(layer["abr_path"] and layer["abr_backup_name"] for layer in layers):
        raise HyperVRestoreError(f"The restore point records no stored backup for disk {disk.get('slot') or index}")
    for layer in layers:
        layer["logical_bytes"] = _layer_logical_bytes(layer)
    if point is None:
        layers[-1]["logical_bytes"] = int(disk.get("logical_bytes") or 0)
    return layers


def restored_estimate(
    disk: dict[str, Any], layers: list[dict[str, Any]], *, later_allocated: int = 0, source_allocated: int = 0
) -> tuple[int, str]:
    recorded = int(disk.get("allocated_bytes") or 0)
    if recorded:
        return recorded, "what the disk took when this backup was made"
    if later_allocated:
        return later_allocated, "what the disk took at a later backup of it"
    if source_allocated:
        return source_allocated, "what the source VM's disk takes now"
    bounds = [sum(int(layer.get("logical_bytes") or 0) for layer in layers), int(disk.get("capacity_bytes") or 0)]
    return min([value for value in bounds if value] or [0]), "the data of the chain's backups, at most the disk's capacity"


def restored_bytes(disk: dict[str, Any], layers: list[dict[str, Any]], source_allocated: int = 0) -> int:
    return restored_estimate(disk, layers, source_allocated=source_allocated)[0]


def later_allocated_bytes(point: dict[str, Any] | None, disk: dict[str, Any]) -> int:
    if not isinstance(point, dict) or not point.get("vm_id"):
        return 0
    created = str(point.get("created_at") or "")
    later = sorted(
        (
            record
            for record in catalog_records(BACKUPS)
            if str(record.get("vm_id") or "") == str(point["vm_id"]) and str(record.get("created_at") or "") > created
        ),
        key=lambda record: str(record.get("created_at") or ""),
    )
    for record in later:
        artifact = record.get("artifact") if isinstance(record.get("artifact"), dict) else {}
        size = source_allocated_bytes(disk, [item for item in artifact.get("disks") or [] if isinstance(item, dict)])
        if size:
            return size
    return 0


def source_vm_disks(
    point: dict[str, Any] | None, source_vm_id: str, target_inventory_id: str, node: HyperVNode
) -> list[dict[str, Any]]:
    source_inventory_id = str((point or {}).get("inventory_id") or "")
    if not source_inventory_id or source_inventory_id == target_inventory_id:
        try:
            return node.get_vm_disks(source_vm_id)
        except HyperVError:
            return []
    hypervisor = HYPERVISORS.get(source_inventory_id) or {}
    if hypervisor.get("kind") != HYPERVISOR_KIND:
        return []
    found: list[dict[str, Any]] = []

    def ask() -> None:
        try:
            with open_node(connection_settings(hypervisor)) as source:
                found.extend(source.get_vm_disks(source_vm_id))
        except Exception:
            logger.info("Could not ask inventory %s for the disks of VM %s", hypervisor.get("name"), source_vm_id, exc_info=True)

    worker = threading.Thread(target=ask, name="source-vm-disks", daemon=True)
    worker.start()
    worker.join(env_int("ALTASTOR_HYPERV_SOURCE_SIZE_SECONDS"))
    return list(found) if not worker.is_alive() else []


def source_allocated_bytes(disk: dict[str, Any], source_disks: list[dict[str, Any]]) -> int:
    identifier = str(disk.get("uuid") or "").lower()
    for live in source_disks:
        live_identifier = str(live.get("uuid") or "").lower()
        if identifier and live_identifier:
            if live_identifier == identifier:
                return int(live.get("allocated_bytes") or 0)
        elif str(live.get("slot") or "") == _disk_slot(disk):
            return int(live.get("allocated_bytes") or 0)
    return 0


def _layer_logical_bytes(layer: dict[str, Any]) -> int:
    """What one backup of the disk holds, from the manifest it was recorded in."""
    from ...services import session_manifests

    point = BACKUPS.get(str(layer.get("point_id") or ""))
    manifest = session_manifests.point_manifest(point) if isinstance(point, dict) else {}
    for entry in manifest.get("disks") or []:
        if isinstance(entry, dict) and entry.get("abr_backup_name") == layer.get("abr_backup_name"):
            return int(entry.get("logical_bytes") or 0)
    return 0


def damaged_data_message(damage: str, point_id: str) -> str:
    chain_id = str((BACKUPS.get(point_id) or {}).get("chain_id") or "")
    return (
        f"the backup data is damaged: {damage}. "
        + (f"Run abr backup verify --id {chain_id} to mark the damaged restore points, and restore" if chain_id else "Restore")
        + " from an earlier restore point that is intact"
    )


def _restore_disk_layers(
    node: Any,
    node_name: str,
    runs: list[dict[str, Any]],
    target: str,
    *,
    repository: dict[str, Any],
    encryption_key: str,
    task_id: str,
    slot: str,
    vm_name: str,
    label: str,
    meter: disk_lanes.DisksProgress,
    index: int,
    progress_timeout: int,
    progress_callback: Any,
    layout: list[str] | None = None,
    halted: Callable[[], bool] = lambda: False,
) -> None:
    """Restore a disk from its runs, the first of which creates the target with the given layout.

    halted() turns true when another disk of the restore failed, and stops the run.
    """
    attempts = env_int("ALTASTOR_HYPERV_STORAGE_ATTEMPTS")
    attempt = 1
    while True:
        failure = None
        for position, layer in enumerate(runs):
            storage_args, storage_env = vhdx_tool.storage_invocation(repository, abr_path=layer["abr_path"])
            command = [
                "restore",
                "--json",
                *(
                    ["--source-names", ",".join(layer["source_names"])]
                    if layer.get("source_names")
                    else ["--name", layer["abr_backup_name"]]
                ),
                *vhdx_tool.index_digest_invocation(layer),
                *storage_args,
                *vhdx_tool.chain_read_invocation(repository),
                "--vhdx",
                target,
            ]
            if position:
                command.append("--force")
            else:
                command.extend(layout or [])
            if encryption_key:
                command.extend(["--key", encryption_key])
            report = meter.reporter(
                index,
                label if layer.get("source_names") else f"{label}, backup {position + 1}/{len(runs)}",
                start=position / len(runs),
                share=1 / len(runs),
            )
            try:
                run = node.run_disk_tool(
                    node_name,
                    command,
                    env=storage_env,
                    on_progress=lambda percent, report=report: report(percent, 0),
                    should_cancel=lambda: halted() or cancel_requested(task_id),
                    progress_timeout=progress_timeout,
                    on_notice=lambda message: _warn(progress_callback, "transfer", meter.position, message),
                    on_allocation=_allocation_reporter(progress_callback, meter, slot),
                )
            except DiskToolStalledError as exc:
                raise HyperVRestoreError(
                    f"Restoring disk {slot} from {layer['abr_backup_name']} failed: {exc}. "
                    + vhdx_tool.stalled_advice(node_name, str(repository.get("name") or repository.get("id") or ""))
                ) from exc
            result = run.get("result") or {}
            if run.get("exit_code") == 0 and result.get("status") in (None, "ok"):
                continue
            if vhdx_tool.ended_unexpectedly(run.get("result"), run.get("lines") or [], run.get("exit_code")):
                raise HyperVRestoreError(
                    vhdx_tool.unexpected_end_message(
                        node_name, run["exit_code"], run.get("lines") or [], f"restoring disk {slot} of {vm_name}"
                    )
                )
            detail = vhdx_tool.failure_message(result, run.get("lines") or [], run.get("exit_code"))
            told = [*(run.get("lines") or []), str(result.get("error") or "")]
            damage = damaged_data(told)
            if damage:
                logger.warning("Backup %s of disk %s has damaged data: %s", layer["abr_backup_name"], slot, detail)
                raise HyperVRestoreError(
                    f"Restoring disk {slot} from {layer['abr_backup_name']} failed: {damaged_data_message(damage, str(layer.get('point_id') or ''))}"
                )
            refused = refused_key(told)
            if refused:
                raise HyperVRestoreError(
                    f"Restoring disk {slot} from {layer['abr_backup_name']} failed: the backup data could not be decrypted: {refused}. "
                    "Give the encryption key this restore point was made with"
                )
            failure = (detail, layer, storage_args, storage_env)
            break
        if failure is None:
            break
        detail, layer, storage_args, storage_env = failure
        storage = lost_storage_reading(repository, storage_env, detail) or share_lost_unopened(
            node, node_name, repository, storage_args, storage_env, task_id, detail
        )
        if not storage:
            raise HyperVRestoreError(f"Restoring disk {slot} from {layer['abr_backup_name']} failed: {detail}")
        lost = f"{node_name} lost {storage.what} while reading disk {slot} from {layer['abr_backup_name']}"
        logger.warning("%s (attempt %d of %d): %s", lost, attempt, attempts, detail)
        waited = _wait_for_storage(
            node,
            node_name,
            storage_args,
            storage_env,
            task_id,
            lost,
            storage,
            lambda message: _warn(progress_callback, "transfer", meter.position, message),
            _storage_opens(node, node_name, storage_args, storage_env, task_id),
        )
        if isinstance(waited, str):
            raise HyperVRestoreError(
                f"Restoring disk {slot} from {layer['abr_backup_name']} failed: {lost}, and could not "
                f"{storage.regain} it again within {reconnect_seconds()} s{waited}. Check the network between "
                f"{node_name} and {storage.peer}"
            )
        if attempt >= attempts:
            raise HyperVRestoreError(
                f"Restoring disk {slot} from {layer['abr_backup_name']} failed: {lost}; it {storage.back} "
                f"again each time, but the disk could not be read on any of {attempts} attempts: {detail}"
            )
        node.remove_files(node_name, [target])
        attempt += 1
        again = f"it {storage.back} again after {waited} s" if waited else f"it {storage.comes_back} again"
        _warn(
            progress_callback,
            "transfer",
            meter.position,
            f"{lost}; {again}, so the disk is restored again from the start (attempt {attempt} of {attempts})",
        )


def _allocation_reporter(progress_callback: Any, meter: disk_lanes.DisksProgress, slot: str) -> Callable[[int], None]:
    """Tells the session how far Windows is with filling a new fixed disk with zeros, a quarter at a time."""
    told = {"percent": 0}

    def report(percent: int) -> None:
        if percent - told["percent"] < ALLOCATION_REPORT_STEP:
            return
        told["percent"] = percent
        message = f"Windows is filling the new fixed disk {slot} with zeros: {percent}% done"
        _emit(progress_callback, "transfer", meter.position, message)

    return report


def _restore_runs(layers: list[dict[str, Any]], repository: dict[str, Any]) -> list[dict[str, Any]]:
    names = [str(layer["abr_backup_name"]) for layer in layers]
    if len(layers) < 2 or any("," in name for name in names) or not vhdx_tool.restores_chains():
        return layers
    source_path, source_names = chain_source_names([str(layer["abr_path"]) for layer in layers], names)
    if not is_s3_repository(repository):
        if not source_path:
            return layers
        source_names = [name.replace("/", "\\") for name in source_names]
    return [
        {
            "abr_path": source_path,
            "abr_backup_name": f"{names[0]} and {len(layers) - 1} incremental(s) on it",
            "source_names": source_names,
            "index_digests": [layer.get("index_digest") for layer in layers],
            "point_id": layers[-1].get("point_id"),
        }
    ]


def _source_datastore(path: str) -> str:
    from python.srv.services.engine import vm_platforms

    datastore, _folder, _name = vm_platforms._parse_datastore_path_parts(path)
    return str(datastore or "")


def vm_base_folder(datastore: str) -> str:
    """Where a restored VM's folder goes on a target datastore: under
    Hyper-V on a drive, at the root of a Cluster Shared Volume or share."""
    root = datastore.rstrip("\\")
    if len(root) == 2 and root.endswith(":"):
        return f"{root}\\Hyper-V"
    return root


def vm_config_datastore(default_datastore: str, plan: list[dict[str, Any]]) -> str:
    return default_datastore or (str(plan[0]["datastore"]) if plan else "")


def storage_needs(plan: list[dict[str, Any]], config_datastore: str) -> dict[str, int]:
    needs: dict[str, int] = {}
    for item in plan:
        # A disk that is converted afterwards also needs room for the dynamic disk it is converted from.
        needs[item["datastore"]] = needs.get(item["datastore"], 0) + item["needed_bytes"] + (
            item["written_bytes"] if item["converted"] else 0
        )
    if config_datastore and config_datastore.lower() not in {name.lower() for name in needs}:
        needs[config_datastore] = 0
    return needs


def _disk_slot(disk: dict[str, Any]) -> str:
    return str(disk.get("slot") or disk.get("disk_label") or "")


def _disk_placements(parameters: dict[str, Any], manifest_disks: list[dict[str, Any]]) -> dict[str, str]:
    placements: dict[str, str] = {}
    entries = parameters.get("disk_datastore_map")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        position = entry.get("index")
        target = str(entry.get("target_datastore") or "").strip()
        if not isinstance(position, int) or isinstance(position, bool) or not target:
            continue
        if 1 <= position <= len(manifest_disks):
            placements[_disk_slot(manifest_disks[position - 1])] = target
    return placements


def _disk_file_name(disk: dict[str, Any], index: int, suffix: str = "") -> str:
    name = PureWindowsPath(str(disk.get("datastore_path") or "")).name or f"disk-{index}.vhdx"
    stem = PureWindowsPath(name).stem
    return f"{stem}{suffix}.vhdx"


def _adapter_targets(
    vm_config: dict[str, Any], parameters: dict[str, Any]
) -> list[dict[str, Any]]:
    """Each network adapter of the backup with the virtual switch it lands on."""
    adapters = [item for item in vm_config.get("network_adapters") or [] if isinstance(item, dict)]
    by_index = {
        int(entry.get("index")): str(entry.get("target_network") or "")
        for entry in parameters.get("network_adapter_map") or []
        if isinstance(entry, dict) and entry.get("index") is not None
    }
    by_name = parameters.get("network_map") if isinstance(parameters.get("network_map"), dict) else {}
    connect = parameters.get("connect_nics", True) is not False
    planned = []
    for index, adapter in enumerate(adapters):
        source = str(adapter.get("network") or "")
        target = by_index.get(index) or str(by_name.get(source) or "")
        planned.append(
            {
                **adapter,
                "source_network": source,
                "target_switch": target if connect else "",
            }
        )
    return planned


def run_hyperv_restore(
    task: dict[str, Any],
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    start_time = time.time()
    task_id = str(task.get("id") or "")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or "")) or {}
    if hypervisor.get("kind") != HYPERVISOR_KIND:
        raise HyperVRestoreError("A Hyper-V restore needs a Hyper-V target inventory")
    connection = connection_settings(hypervisor)
    manifest = _load_manifest(parameters)
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    manifest_disks = [disk for disk in manifest.get("disks") or [] if isinstance(disk, dict)]
    disks = sorted(manifest_disks, key=lambda disk: _slot_sort_key(_disk_slot(disk)))
    if not disks:
        raise HyperVRestoreError("The restore point records no disks to restore")
    repository = REPOSITORIES.get(str(parameters.get("repository_id") or "")) or {"type": "local", "id": ""}
    try:
        repository = vhdx_tool.for_hyperv_host(repository, connection["host"])
        vhdx_tool.ensure_hyperv_repository(repository)
        vhdx_tool.ensure_hosts_account(repository)
    except vhdx_tool.VhdxToolError as exc:
        raise HyperVRestoreError(str(exc)) from exc
    encryption_key = str(parameters.get("encryption_key") or "").strip()
    tool_timeout_seconds = _resolve_tool_timeout_seconds(parameters)

    mode = "in_place" if str(parameters.get("restore_mode") or "") == "in_place" else "new_vm"
    # A replica keeps to the replication job's own handling of its VM.
    replica_role = bool(parameters.get("replica_marker"))
    cluster_role = False
    point_id = str(parameters.get("point_id") or "")
    point = BACKUPS.get(point_id) if point_id else None
    point_created = str(restore_point_taken_at(point) or manifest.get("created_at") or "")
    point_copied = restore_point_copied_at(point)
    source_vm_name = str(manifest.get("vm_name") or parameters.get("source_vm_name") or "")
    source_vm_id = str(manifest.get("vm_external_id") or "")
    target_vm_name = str(parameters.get("target_vm_name") or source_vm_name)
    requested_host = str(parameters.get("target_host_name") or parameters.get("target_host") or "")
    default_datastore = str(parameters.get("target_datastore_name") or "")
    datastore_map = parameters.get("datastore_map") if isinstance(parameters.get("datastore_map"), dict) else {}
    disk_placements = _disk_placements(parameters, manifest_disks)
    power_on = bool(parameters.get("power_on"))
    mode_label = "In-place" if mode == "in_place" else "Out-of-place"
    adapters = _adapter_targets(vm_config, parameters)

    logger.info(
        "Hyper-V restore session %s started: %s recovery of %s (%s) from restore point %s (%s, repository %s) "
        "to inventory %s, host %s, VM name %s",
        task_id,
        mode_label.lower(),
        source_vm_name,
        source_vm_id,
        point_id,
        point_created,
        repository.get("name") or repository.get("id"),
        hypervisor.get("name"),
        requested_host,
        target_vm_name,
    )
    _emit(
        progress_callback,
        "prepare",
        3,
        f"{mode_label} recovery of {source_vm_name} from restore point {point_id} taken {point_created}"
        + (f" (copied {point_copied})" if point_copied else "")
        + (
            f" as new VM {target_vm_name} on {requested_host}"
            if mode == "new_vm"
            else f", replacing the disks of {source_vm_name} where it runs"
        ),
    )
    if mode == "new_vm":
        mapping_text = ", ".join(f"{source} -> {target}" for source, target in sorted(datastore_map.items())) or (
            f"all disks -> {default_datastore}"
        )
        _emit(progress_callback, "prepare", 4, f"Datastore mapping: {mapping_text}")
        if disk_placements:
            placement_text = ", ".join(f"{slot} -> {target}" for slot, target in sorted(disk_placements.items()))
            _emit(progress_callback, "prepare", 4, f"Disk placement: {placement_text}")
        network_text = ", ".join(
            f"{adapter.get('label')} ({adapter['source_network'] or 'not connected'}) -> "
            f"{adapter['target_switch'] or 'not connected'}"
            for adapter in adapters
        ) or "the VM has no network adapters"
        _emit(progress_callback, "prepare", 5, f"Network mapping: {network_text}")

    warnings: list[str] = []
    written_files: list[str] = []
    created_folders: list[str] = []
    created_vm_id: str | None = None
    swapped: list[dict[str, Any]] = []
    replaced: list[str] = []
    held = ""
    node: HyperVNode | None = None
    node_name = ""
    restored: list[dict[str, Any]] = []
    total_read = 0
    total_sent = 0
    target_vm_id = ""

    try:
        with open_node(connection) as node:
            # ---- validate the target ------------------------------------
            in_place_state: dict[str, Any] = {}
            live_disks: dict[str, dict[str, Any]] = {}
            current_config: dict[str, Any] | None = None
            if mode == "in_place":
                try:
                    in_place_state = node.locate_vm(source_vm_id)
                except HyperVError as exc:
                    raise HyperVRestoreError(
                        f"In-place recovery needs {source_vm_name} ({source_vm_id}) where it was backed up: {exc}"
                    ) from exc
                node_name = str(in_place_state.get("computer") or "")
                checkpoints = int(in_place_state.get("checkpoint_count") or 0)
                if checkpoints:
                    raise HyperVRestoreError(
                        _checkpoint_refusal(node, source_vm_name, source_vm_id, str(hypervisor.get("id") or ""), checkpoints)
                    )
                target_vm_id = source_vm_id
                target_vm_name = str(in_place_state.get("name") or source_vm_name)
                live_disks = {disk["slot"]: disk for disk in node.get_vm_disks(source_vm_id)}
                try:
                    current_config = node.get_vm_restore_metadata(source_vm_id)
                except HyperVError as exc:
                    logger.warning("Could not read the configuration of %s before the in-place restore: %s", target_vm_name, exc)
            else:
                try:
                    node_name = node.resolve_node(requested_host)
                except HyperVError as exc:
                    raise HyperVRestoreError(str(exc)) from exc
            resources = node.host_resources(node_name)
            _emit(
                progress_callback,
                "validate",
                7,
                f"Target host {node_name}: {len(resources['volumes'])} storage location(s), "
                f"{len(resources['switches'])} virtual switch(es)",
            )

            later_sizes = [
                0 if int(disk.get("allocated_bytes") or 0) else later_allocated_bytes(point, disk) for disk in disks
            ]
            source_disks = list(live_disks.values())
            if not source_disks and source_vm_id and not all(
                int(disk.get("allocated_bytes") or 0) or later for disk, later in zip(disks, later_sizes)
            ):
                source_disks = source_vm_disks(point, source_vm_id, str(hypervisor.get("id") or ""), node)

            plan = []
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            for index, disk in enumerate(disks, start=1):
                slot = str(disk.get("slot") or disk.get("disk_label") or "")
                provisioning = _provisioning(disk, parameters.get("disk_type"))
                layers = _restore_layers(point, disk, index, repository)
                if mode == "in_place":
                    current = live_disks.get(slot, {})
                    current_path = str(current.get("current_datastore_path") or "")
                    folder = str(PureWindowsPath(current_path or str(disk.get("datastore_path") or "")).parent)
                    stem = _RESTORED_SUFFIX.sub("", PureWindowsPath(_disk_file_name(disk, index)).stem)
                    target_path = f"{folder}\\{stem}-restored-{stamp}.vhdx"
                    target_datastore = _source_datastore(target_path)
                else:
                    source_datastore = _source_datastore(str(disk.get("datastore_path") or ""))
                    target_datastore = str(
                        disk_placements.get(slot)
                        or datastore_map.get(source_datastore)
                        or default_datastore
                        or source_datastore
                    )
                    folder = f"{vm_base_folder(target_datastore)}\\{target_vm_name}\\Virtual Hard Disks"
                    target_path = f"{folder}\\{_disk_file_name(disk, index, str(parameters.get('disk_name_suffix') or ''))}"
                    current_path = ""
                target_path = _path_of_its_own(target_path, {item["path"].lower() for item in plan})
                written, basis = restored_estimate(
                    disk,
                    layers,
                    later_allocated=later_sizes[index - 1],
                    source_allocated=source_allocated_bytes(disk, source_disks),
                )
                needed = int(disk.get("capacity_bytes") or 0) if provisioning == "fixed" else written
                layout, converted = vhdx_tool.created_disk_layout(provisioning, disk.get("block_size"))
                _emit(
                    progress_callback,
                    "validate",
                    7,
                    f"Disk {slot} needs {_gib(needed)} on {target_datastore} ("
                    + ("its full capacity, as a fixed VHDX" if provisioning == "fixed" else basis)
                    + ")",
                )
                plan.append(
                    {
                        "index": index,
                        "slot": slot,
                        "disk": disk,
                        "layers": layers,
                        "written_bytes": written,
                        "provisioning": provisioning,
                        "layout": layout,
                        "converted": converted,
                        "datastore": target_datastore,
                        "folder": folder,
                        "path": target_path,
                        "previous_path": current_path,
                        "needed_bytes": needed,
                    }
                )

            # Storage: every target location is on this host and has room.
            volumes = {str(item.get("name") or "").lower(): item for item in resources["volumes"]}
            needs = storage_needs(plan, vm_config_datastore(default_datastore, plan) if mode == "new_vm" else "")
            for datastore, needed in needs.items():
                volume = volumes.get(datastore.lower())
                if volume is None and datastore.startswith("\\\\"):
                    # An SMB share: the host does not report its free space.
                    _emit(progress_callback, "validate", 8, f"Storage location {datastore} is a share; its free space is not checked")
                    continue
                if volume is None:
                    raise HyperVRestoreError(
                        f"Storage location {datastore} does not exist on host {node_name}; it has "
                        + (", ".join(str(item.get("name")) for item in resources["volumes"]) or "none")
                    )
                free = int(volume.get("free") or 0)
                if free < needed:
                    raise HyperVRestoreError(
                        f"Storage location {datastore} on {node_name} has {_gib(free)} free, but the disks "
                        f"restored there need {_gib(needed)}"
                    )
                _emit(
                    progress_callback,
                    "validate",
                    8,
                    f"Storage location {datastore} on {node_name}: {_gib(free)} free, "
                    + (f"{_gib(needed)} needed" if needed else "the VM's configuration goes there"),
                )

            if mode == "in_place":
                switches = {str(item.get("name") or "") for item in resources["switches"]}
                missing = sorted(
                    {
                        str(adapter.get("network") or "")
                        for adapter in vm_config.get("network_adapters") or []
                        if isinstance(adapter, dict) and str(adapter.get("network") or "") not in switches | {""}
                    }
                )
                if missing:
                    raise HyperVRestoreError(
                        f"Virtual switch(es) {', '.join(missing)} the VM was connected to do not exist on {node_name}; "
                        "it has " + (", ".join(sorted(switches)) or "none")
                    )
            if mode == "new_vm":
                if target_vm_name.lower() in {name.lower() for name in resources["vm_names"]}:
                    raise HyperVRestoreError(f"A VM named {target_vm_name} already exists on {node_name}")
                switches = {str(item.get("name") or "") for item in resources["switches"]}
                missing = sorted({a["target_switch"] for a in adapters if a["target_switch"] and a["target_switch"] not in switches})
                if missing:
                    raise HyperVRestoreError(
                        f"Virtual switch(es) {', '.join(missing)} do not exist on {node_name}; it has "
                        + (", ".join(sorted(switches)) or "none")
                    )
                unconnected = [a.get("label") for a in adapters if not a["target_switch"]]
                if unconnected:
                    message = (
                        f"Network adapter(s) {', '.join(str(label) for label in unconnected)} will not be connected "
                        "to a virtual switch"
                    )
                    _warn(progress_callback, "validate", 9, message)
                    warnings.append(message)
                if vm_config.get("tpm_enabled"):
                    message = (
                        "The VM had a virtual TPM. The restored VM gets a new one, so secrets sealed to the old "
                        "TPM (BitLocker keys, for one) have to be recovered with their recovery keys"
                    )
                    _warn(progress_callback, "validate", 9, message)
                    warnings.append(message)
                asked_role = parameters.get("cluster_role")
                cluster_role, no_role = cluster_role_choice(
                    None if asked_role is None or replica_role else bool(asked_role),
                    bool(vm_config.get("clustered")) and not replica_role,
                    node.cluster_name,
                    [vm_base_folder(vm_config_datastore(default_datastore, plan)), *(item["path"] for item in plan)],
                )
                if asked_role and not cluster_role:
                    raise HyperVRestoreError(f"{target_vm_name} cannot be made highly available: {no_role}")
                if no_role:
                    where = "a Cluster Shared Volume" if node.cluster_name else "a node of a cluster"
                    message = (
                        f"{source_vm_name} was highly available, but {target_vm_name} will not be: {no_role}. "
                        f"Restore it to {where} to keep that"
                    )
                    _warn(progress_callback, "validate", 9, message)
                    warnings.append(message)

            existing, created_folders = node.create_folders(
                node_name, sorted({item["folder"] for item in plan}), [item["path"] for item in plan]
            )
            if existing:
                raise HyperVRestoreError(
                    f"{', '.join(existing)} already exist(s) on {node_name}; the restore does not overwrite files"
                )
            _emit(progress_callback, "validate", 10, "Target checks passed")

            # ---- restore the disks --------------------------------------
            tool_path = node.ensure_disk_tool(node_name)
            for notice in node.take_host_notices(node_name):
                _warn(progress_callback, "restore", 11, notice)
                warnings.append(notice)
            _emit(progress_callback, "restore", 11, f"abr-vhdx-tool is ready on {node_name} at {tool_path}")
            meter = disk_lanes.DisksProgress(functools.partial(_emit, progress_callback), base=12, span=70, count=len(plan))
            lanes = disk_lanes.parallel_disks(len(plan))
            if lanes > 1:
                _emit(progress_callback, "restore", 12, f"Restoring {lanes} of the {len(plan)} disks at a time")

            def restore_disk(connection: Any, item: dict[str, Any], halted: Callable[[], bool]) -> dict[str, Any]:
                disk = item["disk"]
                index = item["index"]
                slot = item["slot"]
                layers = item["layers"]
                target = item["path"][:-5] + ".dynamic.vhdx" if item["converted"] else item["path"]
                _emit(
                    progress_callback,
                    "restore",
                    meter.position,
                    f"Restoring disk {index}/{len(plan)} ({slot}) from repository {repository.get('name') or ''} "
                    f"to {target} on {node_name}: "
                    + ("full backup" if len(layers) == 1 else f"full backup and {len(layers) - 1} incremental(s)")
                    + _layout_note(item),
                    processed_bytes=meter.read_bytes,
                )
                written_files.append(target)
                runs = _restore_runs(layers, repository)
                _restore_disk_layers(
                    connection,
                    node_name,
                    runs,
                    target,
                    repository=repository,
                    encryption_key=encryption_key,
                    task_id=task_id,
                    slot=slot,
                    vm_name=target_vm_name,
                    label=f"Restoring disk {index}/{len(plan)}",
                    meter=meter,
                    index=index,
                    progress_timeout=progress_timeout_seconds(
                        tool_timeout_seconds, int(disk.get("capacity_bytes") or 0)
                    ),
                    progress_callback=progress_callback,
                    layout=item["layout"],
                    halted=halted,
                )
                if item["converted"]:
                    _emit(
                        progress_callback,
                        "transfer",
                        meter.position,
                        f"Converting disk {slot} to a fixed VHDX at {item['path']}",
                    )
                    connection.convert_disk(node_name, target, item["path"], "Fixed")
                    written_files.remove(target)
                    written_files.append(item["path"])
                position = meter.done(index, item["written_bytes"], item["written_bytes"])
                _emit(
                    progress_callback,
                    "transfer",
                    position,
                    f"Disk {index}/{len(plan)} ({slot}) restored to {item['path']} ({item['provisioning']}, "
                    f"about {_gib(item['written_bytes'])})",
                    processed_bytes=meter.read_bytes,
                    transferred_bytes=meter.sent_bytes,
                )
                return {
                    "slot": slot,
                    "path": item["path"],
                    "previous_path": item["previous_path"] or None,
                    "provisioning": item["provisioning"],
                    "capacity_bytes": int(disk.get("capacity_bytes") or 0),
                    "data_bytes": item["written_bytes"],
                    "datastore": item["datastore"],
                    "restored_from": [layer["abr_backup_name"] for layer in layers],
                }

            restored.extend(disk_lanes.run_in_lanes(node, plan, restore_disk, lanes=lanes))
            total_read, total_sent = meter.read_bytes, meter.sent_bytes

            # ---- build or update the VM -------------------------------------
            # A generation 2 "Drive" boot entry is a DVD drive as often as a
            # hard disk; only a disk this restore wrote can be booted from.
            restored_slots = {str(item["slot"]).upper(): str(item["slot"]) for item in plan}
            boot_slot = next(
                (
                    restored_slots[str(entry.get("device") or "").upper()]
                    for entry in vm_config.get("boot_order") or []
                    if isinstance(entry, dict)
                    and entry.get("boot_type") == "Drive"
                    and str(entry.get("device") or "").upper() in restored_slots
                ),
                plan[0]["slot"],
            )
            if mode == "new_vm":
                primary = vm_config_datastore(default_datastore, plan)
                _emit(
                    progress_callback,
                    "configure",
                    85,
                    f"Creating VM {target_vm_name} on {node_name} (generation {vm_config.get('generation')}, "
                    f"{vm_config.get('num_cpu')} vCPU, {vm_config.get('memory_mb')} MB)",
                )
                replica_marker = str(parameters.get("replica_marker") or "")
                shell_config = {
                    **vm_config,
                    "network_adapters": adapters,
                    "keep_mac_addresses": bool(parameters.get("preserve_mac_addresses")) and not replica_marker,
                }
                if replica_marker:
                    shell_config["notes"] = "\n".join(part for part in (str(vm_config.get("notes") or ""), replica_marker) if part)
                created = node.create_vm_shell(
                    vm_name=target_vm_name,
                    host_name=node_name,
                    datastore_name=vm_base_folder(primary),
                    config_metadata=shell_config,
                    disk_layout=[
                        {"controller_type": item["disk"].get("controller_type"), "controller_number": item["disk"].get("controller_number")}
                        for item in plan
                    ],
                )
                created_vm_id = str(created["vm_id"])
                target_vm_id = created_vm_id
                if replica_marker:
                    _emit(progress_callback, "configure", 86, f"Created VM {target_vm_name} on {node_name}", created_vm_id=created_vm_id)
                _complete_new_vm(node, created, target_vm_name, node_name, shell_config, warnings, progress_callback)
                for item in plan:
                    node.attach_existing_disk(created_vm_id, item["path"], item["slot"])
                node.set_boot_disk(created_vm_id, boot_slot, vm_config.get("boot_order") or [])
                loader_warning = _loader_file_warning(vm_config, target_vm_name)
                if loader_warning:
                    _warn(progress_callback, "configure", 87, loader_warning)
                    warnings.append(loader_warning)
            else:
                _emit(
                    progress_callback,
                    "configure",
                    85,
                    f"Turning off {target_vm_name} to replace its disks",
                )
                previous_state = node.power_off_vm(target_vm_id)
                logger.info("VM %s was %s before the in-place restore", target_vm_name, previous_state.get("previous_state"))
                changed, not_set = node.set_vm_hardware(target_vm_id, vm_config)
                if changed:
                    _emit(
                        progress_callback,
                        "configure",
                        86,
                        f"{target_vm_name} set back to the backup's " + ", ".join(_setting_change(item) for item in changed),
                    )
                for item in not_set:
                    message = _service_not_set(target_vm_name, node_name, item)
                    _warn(progress_callback, "configure", 86, message)
                    warnings.append(message)
                attached = node.get_vm_disks(target_vm_id)
                swapped = _drives_to_swap(plan, attached)
                rows = node.replace_vm_disks(target_vm_id, _slots_with_paths(swapped, "path"))
                message = _cluster_record_behind(rows, target_vm_name, target_vm_id)
                if message:
                    _warn(progress_callback, "configure", 89, message)
                    warnings.append(message)
                replaced, strange = _replaced_files(plan, attached, rows)
                if strange:
                    message = (
                        f"The disk file(s) {', '.join(strange)} that {target_vm_name} used before the change are not those it "
                        "had when the restore started. They stay; delete them by hand if nothing needs them"
                    )
                    _warn(progress_callback, "configure", 89, message, code="in_place_checkpoint_disks", vm_name=target_vm_name)
                    warnings.append(message)
                held = _checkpoint_names(node, target_vm_id)
                _emit(
                    progress_callback,
                    "configure",
                    90,
                    f"{target_vm_name} now uses the restored disks; "
                    + (
                        f"the disks it had stay while it has {held}"
                        if held
                        else f"removing {len(replaced)} replaced disk file(s)"
                    ),
                )
                # The swap is done: from here a failure must not point the VM
                # back at files that are being deleted.
                swapped = []
                written_files = []
                progress_callback = _past_undo(progress_callback)
                failed = [] if held else node.remove_files(node_name, replaced)
                if failed:
                    message = f"Could not delete the replaced disk file(s) {', '.join(failed)}; remove them by hand"
                    _warn(progress_callback, "configure", 91, message)
                    warnings.append(message)

            # The VM is complete; nothing below undoes it.
            created_vm_id = None
            written_files = []
            created_folders = []
            if mode == "new_vm" and cluster_role:
                _add_cluster_role(node, target_vm_id, target_vm_name, node.cluster_name, warnings, progress_callback)
            if mode == "in_place":
                _restore_adapters(
                    node,
                    target_vm_id,
                    target_vm_name,
                    vm_config,
                    warnings,
                    progress_callback,
                    keep_mac=bool(parameters.get("preserve_mac_addresses")),
                )
                boot_restored = _restore_boot_order(
                    node, target_vm_id, target_vm_name, vm_config, restored_slots, warnings, progress_callback
                )
                kept = _kept_as_they_are(current_config, vm_config, boot_restored)
                if kept:
                    message = (
                        f"{target_vm_name} keeps what an in-place restore does not change, and it differs from the "
                        "backup: " + "; ".join(kept)
                    )
                    _warn(progress_callback, "configure", 93, message)
                    warnings.append(message)
            power_state = "Off"
            if power_on:
                _emit(progress_callback, "finalize", 94, f"Starting {target_vm_name}")
                try:
                    power_state = str(node.power_on_vm(target_vm_id).get("state") or "Running")
                except HyperVError as exc:
                    message = f"{target_vm_name} is restored but did not start: {exc}"
                    _warn(progress_callback, "finalize", 95, message)
                    warnings.append(message)
            if held:
                message = _remove_when_released(
                    node, node_name, target_vm_id, target_vm_name, str(hypervisor.get("id") or ""), task_id, replaced, progress_callback
                )
                if message:
                    _warn(progress_callback, "finalize", 97, message, code="in_place_checkpoint_disks", vm_name=target_vm_name)
                    warnings.append(message)

        try:
            from python.srv.services.engine import inventory_admin

            inventory_admin.schedule_inventory_discovery(str(task["hypervisor_id"]), force=True)
        except Exception:
            logger.warning(
                "Failed to schedule the inventory rescan after restore session %s; run `abr inventory rescan` "
                "so the inventory shows %s",
                task_id,
                target_vm_name,
                exc_info=True,
            )
        duration = time.time() - start_time
        summary = (
            f"{mode_label} recovery of {source_vm_name} completed: {target_vm_name} on {node_name}, "
            f"{len(restored)} disk(s), about {_gib(total_read)}, in {duration:.1f}s"
            + (f", {len(warnings)} warning(s)" if warnings else "")
        )
        logger.info("Session %s: %s", task_id, summary)
        _emit(progress_callback, "finalize", 98, summary, processed_bytes=total_read, transferred_bytes=total_sent)
        return {
            "operation": "restore",
            "worker_mode": WORKER_MODE,
            "hypervisor_kind": HYPERVISOR_KIND,
            "restore_mode": mode,
            "restore_point_id": point_id,
            "restore_point_created_at": point_created,
            "identity_preserved": mode == "in_place",
            "source_vm_name": source_vm_name,
            "source_vm_id": source_vm_id,
            "target_vm_name": target_vm_name,
            "target_vm_id": target_vm_id,
            "target_host_name": node_name,
            "target_datastore_name": vm_config_datastore(default_datastore, plan) if mode == "new_vm" else (plan[0]["datastore"] if plan else default_datastore),
            "datastore_map": datastore_map or None,
            "disk_placements": disk_placements or None,
            "network_adapters": [
                {"label": a.get("label"), "source_network": a["source_network"], "target_switch": a["target_switch"]}
                for a in adapters
            ]
            if mode == "new_vm"
            else None,
            "disk_count": len(restored),
            "disks": restored,
            "vm_config": vm_config,
            "power_on": power_on,
            "power_state": power_state,
            "processed_bytes": total_read,
            "transferred_bytes": total_sent,
            "duration_seconds": round(duration, 3),
            "warnings": warnings,
            "finished_at": utc_now(),
        }
    except (ProcessCancelled, TaskStopRequested) as exc:
        logger.info("Hyper-V restore session %s stopped; undoing what it had created", task_id)
        left = _undo(
            connection, node_name, created_vm_id, swapped, written_files, created_folders, target_vm_id, progress_callback
        )
        raise TaskStopRequested(f"Session stop requested; {left or 'the restore was undone'}") from exc
    except Exception as exc:
        logger.exception(
            "Hyper-V restore session %s (%s recovery of %s from restore point %s) failed after %.1fs: %s",
            task_id,
            mode_label.lower(),
            source_vm_name,
            point_id,
            time.time() - start_time,
            exc,
        )
        left = _undo(
            connection, node_name, created_vm_id, swapped, written_files, created_folders, target_vm_id, progress_callback
        )
        if isinstance(exc, (HyperVError, vhdx_tool.VhdxToolError, VCenterBackupError)):
            raise HyperVRestoreError(f"{exc}. {left}" if left else str(exc)) from exc
        raise


def _undo(
    connection: dict[str, Any],
    node_name: str,
    created_vm_id: str | None,
    swapped: list[dict[str, Any]],
    written_files: list[str],
    created_folders: list[str],
    target_vm_id: str,
    progress_callback: ProgressCallback,
) -> str:
    """Leave the host as the restore found it, as far as that can be done."""
    left = {
        "vm": created_vm_id or "",
        "swapped": list(swapped),
        "files": list(written_files),
        "tool": list(written_files),
        "folders": sorted(created_folders, key=len, reverse=True),
        "problem": "",
    }
    if not (left["vm"] or left["swapped"] or left["files"] or left["folders"]):
        return ""
    window = reconnect_seconds()
    deadline = time.monotonic() + window
    waiting = False
    while True:
        try:
            with open_node(connection) as node:
                _undo_on(node, node_name, left, target_vm_id, progress_callback)
            return str(left["problem"])
        except HyperVUnreachableError as exc:
            if time.monotonic() >= deadline:
                message = (
                    f"Could not reach the Hyper-V host within {window} s to undo the failed restore ({exc}); "
                    f"left there: {_left_behind(left)}. Remove them by hand"
                )
                message = ". ".join(text for text in (left["problem"], message) if text)
                _undo_note(progress_callback, True, "cleanup", 98, message)
                return message
            if not waiting:
                waiting = True
                _undo_note(
                    progress_callback,
                    True,
                    "cleanup",
                    97,
                    f"The Hyper-V host does not answer ({exc}); trying to undo the restore again for up to {window} s",
                )
            time.sleep(RECONNECT_PAUSE_SECONDS)
        except Exception as exc:
            logger.warning("Undoing the failed Hyper-V restore failed: %s", exc)
            message = f"Undoing the failed restore failed: {exc}; left on the host: {_left_behind(left)}"
            message = ". ".join(text for text in (left["problem"], message) if text)
            _undo_note(progress_callback, True, "cleanup", 98, message)
            return message


def _past_undo(progress_callback: ProgressCallback) -> ProgressCallback:
    if progress_callback is None:
        return None

    def report(update: dict[str, object]) -> None:
        try:
            progress_callback(update)
        except TaskStopRequested:
            logger.info("A stop came after the VM was switched to the restored disks; the restore goes on to its end")

    return report


def _running_backup(hypervisor_id: str, vm_id: str) -> str:
    for task in catalog_records(TASKS):
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        if (
            str(task.get("task_type") or "") == "backup"
            and str(task.get("status") or "") in ("running", "stopping")
            and str(task.get("hypervisor_id") or "") == hypervisor_id
            and str(task.get("resource_external_id") or "").lower() == vm_id.lower()
            and not parameters.get("copy_job")
        ):
            return str(task.get("id") or "")
    return ""


def _checkpoint_refusal(node: HyperVNode, vm_name: str, vm_id: str, hypervisor_id: str, count: int) -> str:
    try:
        checkpoints = node.vm_checkpoints(vm_id)
    except HyperVUnreachableError:
        raise
    except HyperVError as exc:
        logger.warning("Could not read the checkpoints of %s: %s", vm_name, exc)
        checkpoints = []
    if checkpoints and all(checkpoint["recovery"] for checkpoint in checkpoints):
        session = _running_backup(hypervisor_id, vm_id)
        if session:
            return (
                f"{vm_name} has the checkpoint of a backup that is running (session {session}), and its disks cannot be "
                "replaced meanwhile. Do not delete the checkpoint: start the restore again once the backup has finished, "
                "or restore the VM as a new one"
            )
        return (
            f"{vm_name} has the checkpoint of a backup, and its disks cannot be replaced meanwhile. No backup of it runs on "
            "this server. If another backup product is at work, wait until it has finished; otherwise a backup left the "
            "checkpoint, and the next backup of the VM removes it if it was ours. Or restore the VM as a new one"
        )
    return (
        f"{vm_name} has {count} checkpoint(s); replacing its disks would break the checkpoint chain. Delete its "
        "checkpoints, or restore it as a new VM"
    )


def _path_of_its_own(path: str, taken: set[str]) -> str:
    stem, extension = path[:-5], path[-5:]
    number = 1
    while path.lower() in taken:
        number += 1
        path = f"{stem}-{number}{extension}"
    return path


def _replaced_files(
    plan: list[dict[str, Any]], attached: list[dict[str, Any]], rows: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    now = {str(disk["slot"]): disk for disk in attached}
    files: list[str] = []
    strange: list[str] = []
    for item in plan:
        had = str(item.get("previous_path") or "")
        disk = now.get(str(item["slot"])) or {}
        current = str(disk.get("current_datastore_path") or "")
        if not current:
            continue
        chain = [str(path) for path in disk.get("chain_paths") or []] or [current]
        depth = next((number for number, path in enumerate(chain) if had and path.lower() == had.lower()), None)
        if depth is None:
            strange.append(current)
        else:
            files.extend(chain[: depth + 1])
    known = {path.lower() for path in [*files, *strange, *(str(item["path"]) for item in plan)]}
    for row in rows:
        previous = str(row.get("previous_path") or "")
        if previous and previous.lower() not in known:
            (files if previous.lower().endswith((".avhdx", ".avhd")) else strange).append(previous)
    return list(dict.fromkeys(files)), list(dict.fromkeys(strange))


def _files_in_use(disks: list[dict[str, Any]]) -> set[str] | None:
    used: set[str] = set()
    for disk in disks:
        current = str(disk.get("current_datastore_path") or "")
        chain = [str(path) for path in disk.get("chain_paths") or []]
        if not chain and current.lower().endswith(_CHAINED_DISKS):
            return None
        used |= {path.lower() for path in [current, *chain] if path}
    return used


def _checkpoint_names(node: HyperVNode, vm_id: str) -> str:
    try:
        checkpoints = node.vm_checkpoints(vm_id)
    except HyperVUnreachableError:
        raise
    except HyperVError as exc:
        logger.warning("Could not read the checkpoints of VM %s: %s", vm_id, exc)
        return "checkpoints that could not be read"
    return ", ".join(
        "the checkpoint of a backup" if checkpoint["recovery"] else f"checkpoint {checkpoint['name']}" for checkpoint in checkpoints
    )


def _remove_when_released(
    node: HyperVNode,
    node_name: str,
    vm_id: str,
    vm_name: str,
    hypervisor_id: str,
    task_id: str,
    files: list[str],
    progress_callback: ProgressCallback,
) -> str:
    try:
        checkpoints = _wait_for_backup_checkpoint(node, vm_id, vm_name, hypervisor_id, task_id, files, progress_callback)
        attached = _files_in_use(node.get_vm_disks(vm_id))
        unknown = attached is None or any(checkpoint["recovery"] or not checkpoint["files_known"] for checkpoint in checkpoints)
        used = (attached or set()) | {path.lower() for checkpoint in checkpoints for path in checkpoint["files"]}
        kept = [path for path in files if unknown or path.lower() in used]
        doomed = [path for path in files if path not in kept]
        for attempt in range(REMOVE_FILES_TRIES):
            failed = node.remove_files(node_name, doomed)
            if not failed or attempt + 1 == REMOVE_FILES_TRIES:
                break
            time.sleep(CHECKPOINT_POLL_SECONDS)
    except HyperVError as exc:
        return (
            f"The disk file(s) {vm_name} had before the restore may be left on {node_name}: {', '.join(files)}. They could "
            f"not be deleted: {exc}. Delete them by hand once no checkpoint of the VM needs them"
        )
    parts = []
    if kept:
        names = ", ".join(checkpoint["name"] or checkpoint["id"] for checkpoint in checkpoints)
        why = (
            f"since checkpoint(s) {names}, taken during the restore, need them"
            if checkpoints
            else "since the disks the VM has now could not be read"
        )
        parts.append(
            f"The disk file(s) {vm_name} had before the restore stay on {node_name}, {why}: {', '.join(kept)}. Delete them "
            "by hand once nothing needs them"
        )
    if failed:
        parts.append(f"Could not delete the replaced disk file(s) {', '.join(failed)}; remove them by hand")
    if doomed and not failed:
        _emit(progress_callback, "finalize", 97, f"Removed {len(doomed)} replaced disk file(s)")
    return ". ".join(parts)


def _wait_for_backup_checkpoint(
    node: HyperVNode,
    vm_id: str,
    vm_name: str,
    hypervisor_id: str,
    task_id: str,
    files: list[str],
    progress_callback: ProgressCallback,
) -> list[dict[str, Any]]:
    wanted = {path.lower() for path in files}
    deadline = time.monotonic() + CHECKPOINT_WAIT_SECONDS
    unreachable_until: float | None = None
    told = False
    while True:
        try:
            checkpoints = node.vm_checkpoints(vm_id)
        except HyperVUnreachableError:
            unreachable_until = unreachable_until or time.monotonic() + reconnect_seconds()
            if time.monotonic() >= unreachable_until or cancel_requested(task_id):
                raise
            time.sleep(CHECKPOINT_POLL_SECONDS)
            continue
        unreachable_until = None
        waited_for = [
            checkpoint
            for checkpoint in checkpoints
            if checkpoint["recovery"] and (not checkpoint["files_known"] or wanted & {path.lower() for path in checkpoint["files"]})
        ]
        if not waited_for:
            return [checkpoint for checkpoint in checkpoints if not checkpoint["recovery"]]
        session = _running_backup(hypervisor_id, vm_id)
        if session:
            deadline = time.monotonic() + CHECKPOINT_WAIT_SECONDS
        if cancel_requested(task_id) or time.monotonic() >= deadline:
            return checkpoints
        if not told:
            told = True
            _emit(
                progress_callback,
                "finalize",
                96,
                f"{vm_name} is restored and can be used. The disks it had ({', '.join(files)}) are deleted once "
                + (f"backup session {session}" if session else "the backup that is running")
                + " has removed its checkpoint",
            )
        time.sleep(CHECKPOINT_POLL_SECONDS)


def _slots_with_paths(entries: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    slot_keys = ("controller_type", "controller_number", "controller_location")
    return [{**{key: entry.get(key) for key in slot_keys}, "path": entry.get(field) or ""} for entry in entries]


def _drives_to_swap(plan: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    attached = {disk["slot"]: str(disk.get("current_datastore_path") or "") for disk in current}
    return [{**item["disk"], "slot": item["slot"], "path": item["path"], "previous_path": attached.get(item["slot"], "")} for item in plan]


def _cluster_record_behind(rows: list[dict[str, Any]] | None, vm_name: str, vm_id: str) -> str:
    error = next((str(row["cluster_error"]) for row in rows or [] if row.get("cluster_error")), "")
    if not error:
        return ""
    return (
        f"The disks of {vm_name} are changed, but its record in the cluster could not be updated: {error}. Run "
        f"Update-ClusterVirtualMachineConfiguration -VMId {vm_id} on a node of the cluster"
    )


def _point_back(node: HyperVNode, left: dict[str, Any], vm_id: str, progress_callback: ProgressCallback) -> None:
    error = ""
    rows: list[dict[str, Any]] = []
    try:
        rows = node.replace_vm_disks(vm_id, _slots_with_paths(left["swapped"], "previous_path"), every_disk=True)
    except HyperVUnreachableError:
        raise
    except Exception as exc:
        error = f": {str(exc).rstrip('. ')}"
    try:
        attached = _files_in_use(node.get_vm_disks(vm_id))
        used = [path for path in left["files"] if attached is None or path.lower() in attached]
    except HyperVUnreachableError:
        raise
    except Exception as exc:
        error = error or f": its drives could not be read ({exc})"
        used = list(left["files"])
    originals = ", ".join(str(entry.get("previous_path")) for entry in left["swapped"] if entry.get("previous_path"))
    left["files"] = [path for path in left["files"] if path not in used]
    left["swapped"] = []
    if error or used:
        kept = f". The restored files {', '.join(used)} are kept, since the VM may use them" if used else ""
        left["problem"] = (
            f"Could not point the VM back at all its original disks{error}{kept}. Its original disks are {originals}; "
            "check the drives of the VM and attach the original ones by hand"
        )
        _undo_note(progress_callback, True, "cleanup", 97, left["problem"])
        return
    _undo_note(progress_callback, False, "cleanup", 97, "Pointed the VM back at its original disks")
    behind = _cluster_record_behind(rows, "the VM", vm_id)
    if behind:
        _undo_note(progress_callback, True, "cleanup", 97, behind)


def _undo_on(
    node: HyperVNode, node_name: str, left: dict[str, Any], target_vm_id: str, progress_callback: ProgressCallback
) -> None:
    if node_name:
        node_name = node.resolve_node(node_name)
    if left["vm"]:
        try:
            node.destroy_vm(left["vm"])
            _undo_note(progress_callback, False, "cleanup", 97, f"Removed the VM {left['vm']} the restore had created")
        except HyperVUnreachableError:
            raise
        except Exception as exc:
            _undo_note(progress_callback, True, "cleanup", 97, f"Could not remove the VM {left['vm']} the restore had created: {exc}")
        left["vm"] = ""
    if left["swapped"]:
        _point_back(node, left, target_vm_id, progress_callback)
    if left["tool"] and node_name:
        stopped = node.stop_disk_tool(node_name, left["tool"])
        if stopped:
            _undo_note(progress_callback, False, "cleanup", 98, f"Stopped {', '.join(stopped)}, still writing what the failed restore had started")
        left["tool"] = []
    if left["files"] and node_name:
        failed = node.remove_files(node_name, left["files"])
        if failed:
            _undo_note(progress_callback, True, "cleanup", 98, f"Could not remove {', '.join(failed)}; delete by hand")
        else:
            _undo_note(progress_callback, False, "cleanup", 98, f"Removed {len(left['files'])} partially restored file(s)")
        left["files"] = []
    if left["folders"] and node_name:
        kept = node.remove_empty_folders(node_name, left["folders"])
        if kept:
            _undo_note(progress_callback, True, "cleanup", 98, f"Kept {', '.join(kept)}: not empty; delete by hand")
        else:
            _undo_note(progress_callback, False, "cleanup", 98, f"Removed {len(left['folders'])} folder(s) the restore had created")
        left["folders"] = []


def _left_behind(left: dict[str, Any]) -> str:
    parts = []
    if left["vm"]:
        parts.append(f"the VM {left['vm']} the restore had created")
    if left["swapped"]:
        parts.append(
            "the VM may point at the restored disks "
            + ", ".join(str(entry.get("path") or "") for entry in left["swapped"])
            + "; attach its original disks "
            + ", ".join(str(entry.get("previous_path") or "") for entry in left["swapped"])
            + " before you remove those files"
        )
    pointed_at = {str(entry.get("path") or "").lower() for entry in left["swapped"]}
    files = [path for path in left["files"] if path.lower() not in pointed_at]
    if files:
        tool = " (abr-vhdx-tool may still be writing them)" if left["tool"] else ""
        parts.append(f"the file(s) {', '.join(files)}{tool}")
    if left["folders"]:
        parts.append(f"the folder(s) {', '.join(left['folders'])}")
    return "; ".join(parts) or "nothing"


def _setting_change(item: dict[str, Any]) -> str:
    setting = str(item.get("setting") or "")
    if setting == "notes":
        return "notes"
    return f"{setting} ({item.get('before') or 'none'} -> {item.get('after') or 'none'})"


def _service_not_set(vm_name: str, node_name: str, item: dict[str, Any]) -> str:
    name = str(item.get("name") or "")
    state = "on" if item.get("enabled") else "off"
    if item.get("error"):
        return (
            f"The integration service {name} of {vm_name} could not be turned {state} as the backup recorded: "
            f"{str(item['error']).strip().rstrip('.')}. Turn it {state} in the VM's settings"
        )
    return f"The backup's integration service {name} ({state}) is not set on {vm_name}: {node_name} has no such service"


def on_shared_storage(path: str) -> bool:
    """Whether every node of a cluster reaches a path: a Cluster Shared Volume or an SMB share."""
    text = str(path or "")
    return text.startswith("\\\\") or bool(re.match(r"^[A-Za-z]:\\ClusterStorage\\", text, re.IGNORECASE))


def cluster_role_choice(
    asked: bool | None, source_clustered: bool, cluster_name: str | None, paths: list[str]
) -> tuple[bool, str]:
    """Whether a VM restored as new gets a cluster role, and why it does not when that is worth saying.

    Unless the restore asks, it gets one when the source VM had one and the new VM can have one:
    its node is in a cluster and its configuration and disks are on storage every node reaches.
    """
    if asked is False:
        return False, ""
    local = [path for path in paths if not on_shared_storage(path)]
    if not cluster_name:
        reason = "its host is not a node of a cluster"
    elif local:
        verb = "is" if len(local) == 1 else "are"
        reason = f"{', '.join(local)} {verb} not on a Cluster Shared Volume or a share that every node reaches"
    else:
        return bool(asked) or source_clustered, ""
    return False, reason if asked or source_clustered else ""


def _add_cluster_role(
    node: HyperVNode,
    vm_id: str,
    vm_name: str,
    cluster: str | None,
    warnings: list[str],
    progress_callback: ProgressCallback,
) -> None:
    """Makes a restored VM highly available; a failure leaves it as it is, with a warning."""
    try:
        group = node.add_cluster_role(vm_id)
    except HyperVError as exc:
        message = (
            f"{vm_name} is restored, but could not be made highly available in cluster {cluster}: {exc}. "
            "Add its role in Failover Cluster Manager (Configure Role, Virtual Machine)"
        )
        _warn(progress_callback, "configure", 93, message)
        warnings.append(message)
        return
    _emit(
        progress_callback,
        "configure",
        93,
        f"{vm_name} is highly available in cluster {cluster}: role {group.get('group') or vm_name}"
        + (f" on {group['owner']}" if group.get("owner") else ""),
    )


def _complete_new_vm(
    node: HyperVNode,
    created: dict[str, Any],
    vm_name: str,
    node_name: str,
    config: dict[str, Any],
    warnings: list[str],
    progress_callback: ProgressCallback,
) -> None:
    """Gives a new VM the rest of the backup's settings, and says what it could not get.

    The processor's reserve, limit and weight, nested virtualization, the memory weight, the automatic start and
    stop actions, the checkpoint type and the integration services are set as an in-place restore sets them. The VM and its disks are in place
    by then, so what fails here is a warning, not a failed restore.
    """
    def warn(message: str) -> None:
        _warn(progress_callback, "configure", 86, message)
        warnings.append(message)

    vm_id = str(created["vm_id"])
    try:
        changed, not_set = node.set_vm_hardware(vm_id, config)
    except HyperVError as exc:
        warn(
            f"{vm_name} is created, but not all of the backup's processor, memory, start settings and integration services could be set: "
            f"{exc}"
        )
    else:
        if changed:
            _emit(
                progress_callback,
                "configure",
                86,
                f"{vm_name} set to the backup's " + ", ".join(_setting_change(item) for item in changed),
            )
        for item in not_set:
            warn(_service_not_set(vm_name, node_name, item))
    wanted, got = str(config.get("version") or ""), str(created.get("version") or "")
    if wanted and got and wanted != got and not created.get("version_kept"):
        warn(
            f"{vm_name} has configuration version {got}, the default of {node_name}: {node_name} cannot create the "
            f"backup's version {wanted}. A VM of a newer version does not run on a node of an older Windows"
        )
    for media in created.get("missing_media") or []:
        warn(f"The DVD drive {media['slot']} of {vm_name} is empty: {node_name} has no {media['path']}")
    for adapter in created.get("adapters") or []:
        _report_adapter_settings(adapter, vm_name, warnings, progress_callback, 86)


def _report_adapter_settings(
    row: dict[str, Any], vm_name: str, warnings: list[str], progress_callback: ProgressCallback, progress: int
) -> None:
    """Says which settings of a network adapter were set back, and warns of those the host refused."""
    label = row.get("label") or "network adapter"
    changed = [item for item in row.get("changed") or [] if isinstance(item, dict)]
    if changed:
        _emit(
            progress_callback,
            "configure",
            progress,
            f"Network adapter {label} of {vm_name} set to the backup's " + ", ".join(map(_setting_change, changed)),
        )
    for item in row.get("failed") or []:
        message = (
            f"Network adapter {label} of {vm_name} does not have the backup's {item.get('setting')} "
            f"({item.get('after')}): {item.get('reason')}"
        )
        _warn(progress_callback, "configure", progress, message)
        warnings.append(message)


def _restore_adapters(
    node: HyperVNode,
    vm_id: str,
    vm_name: str,
    vm_config: dict[str, Any],
    warnings: list[str],
    progress_callback: ProgressCallback,
    *,
    keep_mac: bool = False,
) -> None:
    recorded = vm_config.get("network_adapters")
    if not isinstance(recorded, list):
        message = f"The backup does not record the network adapters of {vm_name}, so they are left as they are"
        _warn(progress_callback, "configure", 92, message)
        warnings.append(message)
        return
    wanted = [
        {
            "label": str(adapter.get("label") or ""),
            "switch": str(adapter.get("network") or ""),
            "vlan": recorded_vlan(adapter),
            "settings": recorded_adapter_settings(adapter),
            "adapter_id": str(adapter.get("adapter_id") or ""),
            "mac": str(adapter.get("mac") or ""),
            # With the MAC addresses kept, an adapter the restore adds gets the recorded one as a static address.
            "dynamic_mac": adapter.get("dynamic_mac") is not False and not (keep_mac and recorded_mac(adapter)),
            "legacy": bool(adapter.get("legacy")),
        }
        for adapter in recorded
        if isinstance(adapter, dict)
    ]
    try:
        rows = node.restore_vm_adapters(vm_id, wanted)
    except HyperVError as exc:
        message = f"{vm_name} is restored, but its network adapters could not be set back to the backup's: {exc}"
        _warn(progress_callback, "configure", 92, message)
        warnings.append(message)
        return
    for row in rows:
        label = row.get("label") or "network adapter"
        status = row.get("status")
        if status == "removed":
            _emit(
                progress_callback,
                "configure",
                92,
                f"Network adapter {label} on {row.get('previous') or 'no switch'} removed from {vm_name}: the backup "
                "does not have it",
            )
        elif status == "created":
            static = next(
                (
                    item["mac"]
                    for item in wanted
                    if item["label"] == row.get("label") and not item["dynamic_mac"] and item["mac"].strip("0")
                ),
                "",
            )
            _emit(
                progress_callback,
                "configure",
                92,
                f"Network adapter {label} of {vm_name} recreated on {row.get('switch') or 'no switch'}"
                + (f" with its MAC address {static}" if static else "")
                + ", as in the backup",
            )
        elif status == "reconnected":
            _emit(
                progress_callback,
                "configure",
                92,
                f"Network adapter {label} of {vm_name} reconnected from {row.get('previous') or 'no switch'} "
                f"to {row.get('switch') or 'no switch'}, as in the backup",
            )
        previous_vlan = row.get("previous_vlan")
        # An adapter whose VLAN did not change has none here, which PowerShell writes as an empty object.
        if isinstance(previous_vlan, dict) and previous_vlan.get("mode"):
            now = next((item["vlan"] for item in wanted if item["label"] == row.get("label")), {})
            _emit(
                progress_callback,
                "configure",
                92,
                f"Network adapter {label} of {vm_name} set back from {vlan_text(previous_vlan)} "
                f"to {vlan_text(now)}, as in the backup",
            )
        _report_adapter_settings(row, vm_name, warnings, progress_callback, 92)


def _first_boot_entry(config: dict[str, Any]) -> dict[str, Any]:
    return next((entry for entry in config.get("boot_order") or [] if isinstance(entry, dict)), {})


def _loader_file_warning(vm_config: dict[str, Any], vm_name: str) -> str | None:
    first = _first_boot_entry(vm_config)
    if first.get("boot_type") != "File":
        return None
    path = str(first.get("device") or "")
    start = path.upper().find("\\EFI\\")
    loader = path[start:] if start >= 0 else path
    if loader.upper() in (FALLBACK_LOADER, WINDOWS_LOADER):
        return None
    return (
        f"{vm_name} may not boot: its source booted from the loader file {loader or 'named in its UEFI variables'} "
        "through an entry in its UEFI variables, which a new VM made from the backup does not get. It boots only if the "
        f"guest has the fallback loader {FALLBACK_LOADER} on its EFI partition; see the Hyper-V guide"
    )


def _boot_entry_text(entry: dict[str, Any]) -> str:
    kind = str(entry.get("boot_type") or "")
    device = str(entry.get("device") or "")
    return f"{kind} {device}".strip() or "nothing"


def _restore_boot_order(
    node: HyperVNode,
    vm_id: str,
    vm_name: str,
    vm_config: dict[str, Any],
    restored_slots: dict[str, str],
    warnings: list[str],
    progress_callback: ProgressCallback,
) -> bool:
    boot_order = [entry for entry in vm_config.get("boot_order") or [] if isinstance(entry, dict)]
    if not boot_order:
        return False
    first = boot_order[0]
    generation = int(vm_config.get("generation") or (2 if vm_config.get("firmware") == "efi" else 1))
    slot = ""
    if generation >= 2:
        if first.get("boot_type") != "Drive" or str(first.get("device") or "").upper() not in restored_slots:
            return False
        slot = restored_slots[str(first.get("device") or "").upper()]
    try:
        node.set_boot_disk(vm_id, slot, boot_order)
    except HyperVError as exc:
        message = f"{vm_name} is restored, but its boot order could not be set back to the backup's: {exc}"
        _warn(progress_callback, "configure", 93, message)
        warnings.append(message)
        return False
    return True


def _slot_paths(entries: Any) -> dict[str, str]:
    return {
        str(entry.get("slot") or "").upper(): str(entry.get("path") or "")
        for entry in entries or []
        if isinstance(entry, dict) and entry.get("slot")
    }


def _kept_as_they_are(
    current: dict[str, Any] | None, backup: dict[str, Any], boot_restored: bool
) -> list[str]:
    if not current:
        return ["the rest of its configuration, which could not be read to compare it with the backup"]
    kept: list[str] = []
    now_secure, then_secure = current.get("secure_boot_enabled"), backup.get("secure_boot_enabled")
    if now_secure is not None and then_secure is not None and bool(now_secure) != bool(then_secure):
        kept.append(f"Secure Boot is {'on' if now_secure else 'off'} (the backup: {'on' if then_secure else 'off'})")
    elif now_secure and then_secure:
        now_template = str(current.get("secure_boot_template") or "")
        then_template = str(backup.get("secure_boot_template") or "")
        if now_template and then_template and now_template != then_template:
            kept.append(f"the Secure Boot template is {now_template} (the backup: {then_template})")
    if "tpm_enabled" in backup and bool(current.get("tpm_enabled")) != bool(backup.get("tpm_enabled")):
        kept.append(
            f"the virtual TPM is {'on' if current.get('tpm_enabled') else 'off'} "
            f"(the backup: {'on' if backup.get('tpm_enabled') else 'off'})"
        )
    if "dvd_drives" in backup:
        now_dvd, then_dvd = _slot_paths(current.get("dvd_drives")), _slot_paths(backup.get("dvd_drives"))
        for slot in sorted(set(now_dvd) | set(then_dvd)):
            if slot not in then_dvd:
                kept.append(f"the DVD drive {slot} was added after the backup")
            elif slot not in now_dvd:
                kept.append(f"the DVD drive {slot} of the backup is gone")
            elif now_dvd[slot].lower() != then_dvd[slot].lower():
                kept.append(f"the DVD drive {slot} holds {now_dvd[slot] or 'no media'} (the backup: {then_dvd[slot] or 'no media'})")
    if "hard_drives" in backup:
        then_disks = _slot_paths(backup.get("hard_drives"))
        for slot, path in sorted(_slot_paths(current.get("hard_drives")).items()):
            if slot not in then_disks:
                kept.append(f"the hard disk {slot} ({path}) was attached after the backup")
    now_version, then_version = str(current.get("version") or ""), str(backup.get("version") or "")
    if now_version and then_version and now_version != then_version:
        kept.append(f"the configuration version is {now_version} (the backup: {then_version})")
    if not boot_restored:
        now_first, then_first = _first_boot_entry(current), _first_boot_entry(backup)
        if then_first and _boot_entry_text(now_first).lower() != _boot_entry_text(then_first).lower():
            kept.append(f"it boots first from {_boot_entry_text(now_first)} (the backup: {_boot_entry_text(then_first)})")
    return kept


def _undo_note(progress_callback: ProgressCallback, warn: bool, stage: str, progress: int, message: str) -> None:
    try:
        (_warn if warn else _emit)(progress_callback, stage, progress, message)
    except TaskStopRequested:
        pass