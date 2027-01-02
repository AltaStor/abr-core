# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
from typing import Any, Callable
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    REPOSITORIES,
    TASKS,
    catalog_records,
    persist_task,
)
from python.srv.core.utils import utc_now
from python.srv.plugins.pve.pve import (
    cluster_bridge_use_refused,
    cluster_vms_named,
    room_shortfalls,
    shortfall_text,
    storage_room,
    vm_name_problem,
)
from python.srv.plugins.vcenter import disk_transport
from python.srv.services import deleted_backups
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.backup_mode import (
    restore_point_copied_at,
    restore_point_taken_at,
)
from python.srv.services.engine import (
    backup_tree,
    chain_deletion,
    common,
    conversion_stages,
    cross_restore,
    encryption_keys,
    inventory_records,
    job_records,
    point_records,
    point_storage,
    repository_records,
    restore_listing,
    restore_request,
    restore_targets,
    session_records,
    vm_platforms,
)
from python.srv.services.engine.chain_deletion import _ACTIVE_SESSION_STATES
from python.srv.services.engine.common import MAX_NAME_LENGTH
from python.srv.services.engine.constants import (
    POINT_CHAIN_BROKEN,
    POINT_CORRUPT,
    POINT_DELETING,
)

LOGGER = logging.getLogger(__name__)
ROOM_READ_BUDGET_SECONDS = 10.0


_RESTORE_START_LOCK = threading.Lock()


def _target_inventory_unavailable(inventory: dict[str, Any]) -> ApiError:
    name = inventory.get("name") or inventory.get("id")
    recorded = inventory.get("status_error")
    reason = str(recorded if recorded is not None else inventory.get("last_scan_error") or "").strip()
    if not reason:
        return api_error(
            409,
            "target_inventory_unavailable",
            f'Target inventory {name} is not reachable; abr inventory rescan --name "{name}" checks it again and says why',
            inventory_id=inventory.get("id"),
        )
    return api_error(
        409,
        "target_inventory_unavailable",
        f"Target inventory {name} is not reachable: {reason}",
        inventory_id=inventory.get("id"),
        error=reason,
    )


def _read_proxmox(inventory: dict[str, Any], thread_name: str, read: Any) -> tuple[Any, str | None]:
    record = HYPERVISORS.get(str(inventory.get("id") or "")) or inventory
    answer: dict[str, Any] = {}

    def reader() -> None:
        try:
            answer["value"] = read(record)
        except Exception as exc:  # noqa: BLE001
            answer["error"] = exc

    thread = threading.Thread(target=reader, name=thread_name, daemon=True)
    thread.start()
    thread.join(ROOM_READ_BUDGET_SECONDS)
    if "value" in answer:
        return answer["value"], ""
    if "error" in answer:
        return None, str(answer["error"])
    return None, None


def _no_answer() -> str:
    return f"no answer within {ROOM_READ_BUDGET_SECONDS:.0f} s"


def _proxmox_storage_room(
    inventory: dict[str, Any], node: str, vm_id: str | None, *, answering: bool = True
) -> tuple[str, dict[str, dict[str, Any]], dict[str, str]] | None:
    if answering:
        room, error = _read_proxmox(inventory, "pve-storage-room", lambda record: storage_room(record, node, vm_id))
        if room is not None:
            return room
    else:
        error = "it gave no answer to the VM names just before"
    LOGGER.warning(
        "The free space of the storages on node %s could not be read from Proxmox VE (%s); the restore is checked "
        "against the inventory scan only",
        node,
        error or _no_answer(),
    )
    return None


def proxmox_bridge_use_refused(inventory_id: str, bridge: str) -> tuple[str, str] | None:
    inventory = HYPERVISORS.get(str(inventory_id or "")) or {}
    if str(inventory.get("kind") or "") != "proxmox-ve" or not bridge:
        return None
    refused, error = _read_proxmox(
        inventory, "pve-bridge-use", lambda record: cluster_bridge_use_refused(record, bridge)
    )
    if refused is None and error != "":
        LOGGER.warning(
            "AltaStor's permissions on bridge %s of Proxmox VE inventory %s could not be read (%s)",
            bridge,
            inventory.get("name") or inventory_id,
            error or _no_answer(),
        )
    return refused


def _hidden_bridge_refusal(inventory_id: str, error: ApiError) -> ApiError:
    if error.code != "network_not_found" or not error.message.startswith("Target network not found"):
        return error
    network = str(error.details.get("network") or error.details.get("target_network_id") or "")
    bridge = network.split("::network::", 1)[-1]
    refused = proxmox_bridge_use_refused(inventory_id, bridge)
    if refused is None:
        return error
    user, acl_path = refused
    return api_error(
        404,
        "network_not_found",
        f"Bridge {bridge} is not in inventory {restore_targets._inventory_label(inventory_id)} because AltaStor may "
        f"not use it: its Proxmox VE user {user} has no SDN.Use on {acl_path}, so Proxmox VE does not list the bridge "
        f"to it. Give {user} SDN.Use on {acl_path} in Proxmox VE and rescan the inventory, or map the adapter to "
        "another bridge",
        inventory_id=inventory_id,
        network=bridge,
        user=user,
        acl_path=acl_path,
        missing_privilege="SDN.Use",
    )


def _ensure_proxmox_name_free(inventory: dict[str, Any], vm_name: str) -> bool:
    taken, error = _read_proxmox(inventory, "pve-vm-names", lambda record: cluster_vms_named(record, vm_name))
    if taken is None:
        LOGGER.warning(
            "The VM names of Proxmox VE inventory %s could not be read (%s); the restore checks name %s against the "
            "inventory scan now and against the cluster before it makes the VM",
            inventory.get("name") or inventory.get("id"),
            error or _no_answer(),
            vm_name,
        )
        return error is not None
    common._ensure(
        not taken,
        409,
        "target_vm_exists",
        "VM with target name already exists",
        inventory_id=inventory["id"],
        vm_name=vm_name,
        vms=taken,
    )
    return True


def _ensure_room(
    source_vm: dict[str, Any],
    datastores: dict[str, dict[str, Any]],
    disk_target_by_index: dict[int, str],
    datastore_placement: Any,
    target_datastore_name: str,
    restore_mode: str,
    disk_provisioning: str | None,
    *,
    proxmox: bool = False,
    live_room: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    placement: dict[str, str] = {}
    for target_name, target_datastore in datastores.items():
        landing = [
            disk
            for position, disk in enumerate(source_vm.get("disks") or [], start=1)
            if isinstance(disk, dict)
            and restore_request._restore_disk_target_name(disk, position, disk_target_by_index, datastore_placement, target_datastore_name) == target_name
        ]
        if not landing:
            continue
        name = str(target_datastore.get("name") or target_name)
        scanned = common._safe_int(target_datastore.get("free_bytes"))
        if live_room and name in live_room and scanned is not None:
            target_datastore = {**target_datastore, "free_bytes": max(scanned, int(live_room[name]["free"]))}
        restore_targets._ensure_restore_target_capacity(
            landing, target_datastore, restore_mode, disk_provisioning, original_removed_first=proxmox
        )
        placement.update({str(disk["label"]): name for disk in landing if disk.get("label")})
    return placement


def _ensure_no_shortfall(
    node: str,
    source_vm: dict[str, Any],
    restore_mode: str,
    room: dict[str, dict[str, Any]],
    drives: dict[str, str],
    placement: dict[str, str],
) -> dict[str, dict[str, Any]]:
    in_place = restore_mode == "in_place"
    disk_room = {
        str(disk["label"]): {"capacity_bytes": disk.get("capacity_bytes"), "data_bytes": disk.get("used_bytes")}
        for disk in source_vm.get("disks") or []
        if isinstance(disk, dict) and disk.get("label") and not str(disk.get("datastore_path") or "").startswith("/")
    }
    drive_storages = {
        drive: drives[drive] if in_place and drive in drives else placement.get(drive, "") for drive in disk_room
    }
    shortfalls = room_shortfalls(drive_storages, disk_room, room, in_place=in_place)
    if shortfalls:
        raise api_error(
            409,
            "insufficient_datastore_space",
            shortfall_text(shortfalls[0], node),
            datastore=shortfalls[0]["storage"],
            free_bytes=shortfalls[0]["free_bytes"],
            freed_bytes=shortfalls[0]["freed_bytes"],
            required_bytes=shortfalls[0]["required_bytes"],
        )
    return disk_room


def _skipped_newer_points(payload: dict[str, Any], point: dict[str, Any]) -> list[dict[str, Any]]:
    if str(payload.get("point_id") or payload.get("restore_point_id") or "").strip():
        return []
    backup_id = str(payload.get("backup") or payload.get("backup_id") or "").strip()
    newest_first = point_records._backup_points_newest_first(backup_id, str(payload.get("vm") or "").strip())
    ids = [str(item.get("id") or "") for item in newest_first]
    point_id = str(point.get("id") or "")
    return newest_first[: ids.index(point_id)] if point_id in ids else []


def _unavailable_reason(point: dict[str, Any]) -> str:
    status = str(point.get("status") or "")
    corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
    if status == POINT_CORRUPT and corruption.get("kind") == "dependent":
        return f"it builds on restore point {corruption.get('damaged_point_id')}, whose data is damaged"
    if status == POINT_CORRUPT:
        found = f"{corruption.get('found_by') or 'verification'} on {corruption.get('found_at')}" if corruption.get("found_at") else "verification"
        if corruption.get("foreign_files"):
            return f"{found} found a changed index, or the files of another backup, in its place"
        return f"{found} found its data damaged"
    if status == POINT_CHAIN_BROKEN and not point.get("missing_ancestor_id"):
        return "it is an incremental whose full backup is not in the repository"
    if status == POINT_CHAIN_BROKEN:
        return f"it builds on restore point {point.get('missing_ancestor_id')}, whose data is missing from the repository"
    if status == POINT_DELETING:
        return "it is being deleted"
    if status == deleted_backups.POINT_IN_BIN:
        return f"it is in the recycle bin until {point.get('purge_after')}"
    return f"its status is {status or 'unknown'}"


def newer_points_warning(skipped: list[dict[str, Any]], point: dict[str, Any]) -> dict[str, Any]:
    details = "; ".join(f"{item.get('id')} ({item.get('created_at')}): {_unavailable_reason(item)}" for item in skipped)
    return {
        "code": "newer_points_unavailable",
        "message": (
            f"Restoring restore point {point.get('id')} ({point.get('created_at')}), the newest of this backup that can "
            f"be restored; {len(skipped)} newer restore point(s) cannot be restored: {details}"
        ),
        "restore_point_ids": [str(item.get("id") or "") for item in skipped],
    }


def ensure_restore_point_available(point: dict[str, Any]) -> None:
    """Refuses a restore point whose data cannot be read, with the reason: a missing parent, a deletion, the recycle
    bin or corruption."""
    point_id = str(point.get("id") or "")
    missing_ancestor = str(point.get("missing_ancestor_id") or "") if point.get("status") == POINT_CHAIN_BROKEN else ""
    common._ensure(
        point_records._restore_point_is_available(point),
        409,
        "restore_point_unavailable",
        (
            f"Restore point is not available for restore: it builds on restore point {missing_ancestor}, whose data "
            "repo rescan found missing from the repository. Bring that data back and run repo rescan again, or "
            "restore an earlier point"
        )
        if missing_ancestor
        else "Restore point is not available for restore: it is an incremental whose full backup is not in the "
        "repository. Restore another point"
        if point.get("status") == POINT_CHAIN_BROKEN
        else chain_deletion._deleting_point_message(point)
        if point.get("status") == POINT_DELETING
        else deleted_backups.restore_refusal(point)
        if deleted_backups.in_bin(point)
        else backup_tree.corrupt_point_message(point)
        if point.get("status") == POINT_CORRUPT
        else "Restore point is not available for restore",
        point_id=point_id,
        status=point.get("status"),
        **({"missing_point_id": missing_ancestor} if missing_ancestor else {}),
    )
    restore_targets.ensure_own_disk_files(point)


def plan_restore_session(
    payload: dict[str, Any], inspect: Inspect | None = None
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """The task of a restore, its restore point and a summary of it. A restore to another platform that its report
    refuses, or whose warnings nobody accepted, raises the report."""
    task, point, summary, report = _plan(payload, inspect)
    if report is not None:
        cross_restore.ensure_allowed(report, accepted=payload["conversion"].get("accept_warnings") is True)
        task["parameters"]["conversion"]["accepted"] = [*report["warnings"], *report["not_carried"]]
    return task, point, summary


def check_conversion(payload: dict[str, Any], inspect: Inspect | None = None) -> dict[str, Any]:
    """The report of a restore to another platform, which starts nothing."""
    common._ensure(
        payload.get("conversion") is not None,
        422,
        "invalid_conversion",
        "Only a restore to another platform has a report: give the choices for it in conversion",
    )
    return _plan(payload, inspect)[3] or {}


def _other_platform_target(request: dict[str, Any], point: dict[str, Any], restore_mode: str) -> dict[str, Any]:
    """The target inventory of a request with a conversion."""
    common._ensure(
        restore_mode != "in_place", 422, "invalid_conversion", "A restore to another platform makes a new VM: it has no in-place form"
    )
    common._ensure(
        bool(request.get("target_inventory_id") or request.get("target_inventory_name")),
        422,
        "invalid_restore",
        "A restore to another platform requires the target inventory",
    )
    common._ensure(
        request.get("preserve_firmware") is not False,
        422,
        "invalid_conversion",
        "A restore to another platform keeps the firmware, BIOS or EFI: the guest's boot loader needs it",
    )
    inventory = _resolve_target_inventory(request, str(request.get("target_inventory_id") or "").strip())
    label = vm_platforms._inventory_platform_label(inventory)
    common._ensure(
        not vm_platforms._restore_target_kind_matches(point, inventory),
        422,
        "invalid_conversion",
        f"conversion is for a restore to another platform, and '{inventory.get('name')}' is {label} as the restore point is",
        inventory_id=inventory.get("id"),
    )
    return inventory


def _resolve_target_inventory(request: dict[str, Any], inventory_id: str) -> dict[str, Any]:
    return inventory_records.resolve_inventory(
        name=str(request.get("target_inventory_name") or "").strip() or None,
        record_id=inventory_id or None,
        name_option="--target-inventory",
        id_option="--target-inventory-id",
    )


def _landing_networks(
    assessment: cross_restore.Assessment, network_map: dict[str, str], adapter_map: list[dict[str, Any]]
) -> dict[int, str]:
    """The target network of each adapter by its position: its own choice, else the one of its source network."""
    chosen = {int(item["index"]): str(item["target_network"]) for item in adapter_map}
    adapters = assessment.vm.adapters if assessment.vm is not None else ()
    found = {position: chosen.get(position) or network_map.get(item.network, "") for position, item in enumerate(adapters)}
    return {position: network for position, network in found.items() if network}


# Reads the guest of a restore point for a restore to another platform. It is given by the caller, since it reads the
# repository with a worker. It answers the assessment with what it found, and the state of the session that reads.
Inspect = Callable[..., tuple[cross_restore.Assessment, dict[str, Any] | None]]


def _plan(
    payload: dict[str, Any], inspect: Inspect | None = None
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any] | None]:
    point = point_records._resolve_restore_source_point(payload)
    point_id = str(point.get("id") or "")
    ensure_restore_point_available(point)

    point_storage._ensure_share_mounted(REPOSITORIES.get(str(point.get("repository_id") or "")))
    request = restore_request._normalize_restore_request_payload(payload, point)
    restore_request._validate_restore_request_matches_point(request, point)

    conversion = request.get("conversion")
    other_target = (
        _other_platform_target(request, point, str(request["restore_mode"])) if conversion is not None else None
    )
    restore_context = restore_listing.get_restore_context(point_id, str(other_target["id"]) if other_target else None)
    manifest = restore_targets._load_restore_manifest_record(point)
    source_vm = restore_context.get("source_vm") if isinstance(restore_context.get("source_vm"), dict) else {}
    defaults = restore_context.get("defaults") if isinstance(restore_context.get("defaults"), dict) else {}
    capabilities = restore_context.get("capabilities") if isinstance(restore_context.get("capabilities"), dict) else {}

    restore_mode = str(request.get("restore_mode") or "new_vm")
    force = bool(request.get("force"))
    if restore_mode == "in_place":
        common._ensure(
            bool(capabilities.get("supports_in_place_restore")),
            422,
            "restore_mode_unsupported",
            "In-place VM restore is not currently supported by this backend",
        )
        common._ensure(force, 422, "force_required", "--force is required to authorize an in-place restore")
    else:
        common._ensure(not force, 422, "invalid_restore", "--force is only valid for in-place restore")

    common._ensure(
        not request.get("target_folder_id"),
        422,
        "restore_option_unsupported",
        "Folder selection is not currently supported by this backend",
    )
    common._ensure(
        not request.get("target_resource_pool_id"),
        422,
        "restore_option_unsupported",
        "Resource pool selection is not currently supported by this backend",
    )
    cluster_role = request.get("cluster_role")
    if cluster_role is not None:
        platform = vm_platforms.inventory_platform(other_target) if other_target else vm_platforms._point_inventory_type(point)
        common._ensure(
            platform == "hyper-v" and restore_mode != "in_place",
            422,
            "restore_option_unsupported",
            "cluster_role is for a Hyper-V VM restored as a new VM; an in-place restore keeps the VM's own role",
            point_id=point_id,
            option="cluster_role",
        )
    preserve_mac_addresses = bool(request.get("preserve_mac_addresses"))
    if preserve_mac_addresses and other_target is None:
        mac_problem = capabilities.get("preserve_mac_unavailable_reason") or (
            None if capabilities.get("supports_preserve_mac") else "Keeping the MAC addresses is not supported for this restore point"
        )
        common._ensure(mac_problem is None, 422, "restore_option_unsupported", str(mac_problem), point_id=point_id, option="preserve_mac_addresses")

    repo = None
    if request.get("repository_id") or request.get("repository_name"):
        repo = repository_records.resolve_repository(name=request.get("repository_name"), record_id=request.get("repository_id"))
        requested_repository_id = str(request.get("repository_id") or "").strip()
        if requested_repository_id and point_records._find_restore_point_placement(point, repo) is None:
            raise api_error(
                404,
                "repository_mismatch",
                "Restore point does not belong to the selected repository",
                point_id=point.get("id"),
                requested_repository_id=requested_repository_id,
                repository_id=point.get("repository_id"),
            )
    placement = point_records._select_restore_point_placement(point, repo)
    manifest_path = point_records._resolve_restore_manifest_path(point, placement)

    target_inventory_id = str(request.get("target_inventory_id") or "").strip()
    target_inventory_name = str(request.get("target_inventory_name") or "").strip() or None
    if not target_inventory_id and not target_inventory_name:
        target_inventory_id = str(defaults.get("target_inventory_id") or "").strip()
    common._ensure(bool(target_inventory_id or target_inventory_name), 422, "invalid_restore", "Restore target inventory is required")
    target_inventory = other_target or _resolve_target_inventory(request, target_inventory_id)
    source_label = vm_platforms._point_platform_label(point)
    common._ensure(
        other_target is not None or vm_platforms._restore_target_kind_matches(point, target_inventory),
        422,
        "restore_option_unsupported",
        f"A {source_label} restore point can only be restored to a {source_label} inventory without a conversion; "
        f"'{target_inventory.get('name')}' is {vm_platforms._inventory_platform_label(target_inventory)}",
        inventory_id=target_inventory.get("id"),
    )
    if str(target_inventory.get("status") or "unknown").strip().lower() == "unavailable":
        raise _target_inventory_unavailable(target_inventory)
    common._ensure(
        bool(restore_targets._inventory_host_records(str(target_inventory["id"]))),
        409,
        "inventory_not_scanned",
        "Target inventory does not expose any discovered hosts. Run inventory rescan first.",
        inventory_id=target_inventory["id"],
    )

    # In-place restore has no user-chosen placement — it always targets the
    # source VM's own current host, datastore and name, enforced here rather
    # than merely by omission from the wizard, since the API can be called
    # directly (CLI, scripts) bypassing any UI-level restriction.
    if restore_mode == "in_place":
        target_host = str(source_vm.get("original_host") or "").strip()
        common._ensure(
            bool(target_host),
            422,
            "invalid_restore",
            "In-place restore requires the source VM's original host to be known",
        )
    else:
        target_host = str(request.get("target_host_identifier") or "").strip()
        if not target_host:
            # No host chosen: a host of the TARGET environment. The context's
            # default is one of the restore point's own environment, which
            # another environment does not have (404 host_not_found).
            if str(defaults.get("target_inventory_id") or "") == str(target_inventory["id"]):
                target_host = str(defaults.get("target_host_id") or "").strip()
            else:
                target_host = str(
                    restore_targets._automatic_restore_host_id(
                        restore_targets._build_restore_target_hosts(str(target_inventory["id"])), source_vm.get("original_host")
                    )
                    or ""
                ).strip()
    common._ensure(bool(target_host), 422, "invalid_restore", "Restore target host is required")
    host = restore_targets._resolve_host(str(target_inventory["id"]), target_host)
    resolved_target_host_id = str(host.get("external_id") or host.get("name") or "").strip() or None
    resolved_target_host_name = str(host.get("name") or target_host).strip() or target_host

    if restore_mode == "in_place":
        target_datastore_identifier = str(source_vm.get("original_datastore") or "").strip()
        common._ensure(
            bool(target_datastore_identifier),
            422,
            "invalid_restore",
            "In-place restore requires the source VM's original datastore to be known",
        )
    else:
        target_datastore_identifier = str(
            request.get("target_datastore_identifier") or defaults.get("target_datastore_id") or ""
        ).strip()
    common._ensure(bool(target_datastore_identifier), 422, "invalid_restore", "Restore target datastore is required")
    datastore = restore_targets._resolve_restore_target_datastore(str(target_inventory["id"]), target_datastore_identifier, host=host)
    resolved_target_datastore_id = str(datastore.get("id") or "").strip() or None
    target_datastore_name = str(datastore.get("name") or "").strip()
    datastore_placement, placement_datastores = restore_request._resolve_restore_datastore_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        default_datastore=datastore,
        requested=request.get("datastore_map"),
        restore_mode=restore_mode,
    )
    disk_targets, disk_target_datastores = restore_request._resolve_restore_disk_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        requested=request.get("disk_datastore_map"),
        restore_mode=restore_mode,
    )
    disk_target_by_index = {int(item["index"]): str(item["target_datastore"]) for item in disk_targets}
    disk_provisioning = str(request.get("disk_provisioning") or "").strip() or None
    proxmox = str(target_inventory.get("kind") or "") == "proxmox-ve"
    cluster_answering = True
    disk_room: dict[str, dict[str, Any]] = {}
    if not proxmox:
        _ensure_room(
            source_vm,
            {**placement_datastores, **disk_target_datastores},
            disk_target_by_index,
            datastore_placement,
            target_datastore_name,
            restore_mode,
            disk_provisioning,
        )

    if restore_mode == "in_place":
        target_vm_name = str(source_vm.get("name") or point.get("vm_name") or "").strip()
    else:
        target_vm_name = str(request.get("target_vm_name") or defaults.get("target_vm_name") or point.get("vm_name") or "").strip()
    common._ensure(bool(target_vm_name), 422, "invalid_restore", "Restore target VM name is required")
    common._ensure_ascii_text(target_vm_name, field="Restore target VM name", code="invalid_restore", max_length=MAX_NAME_LENGTH)
    pve_name_problem = (
        vm_name_problem(target_vm_name)
        if restore_mode != "in_place" and str(target_inventory.get("kind") or "") == "proxmox-ve"
        else None
    )
    common._ensure(pve_name_problem is None, 422, "invalid_restore", str(pve_name_problem))
    if restore_mode == "in_place":
        common._ensure(
            inventory_records._inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            404,
            "in_place_source_vm_not_found",
            "Source VM not found at its original location for in-place restore",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )
    else:
        common._ensure(
            not inventory_records._inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            409,
            "target_vm_exists",
            "VM with target name already exists",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )
        if str(target_inventory.get("kind") or "") == "proxmox-ve":
            cluster_answering = _ensure_proxmox_name_free(target_inventory, target_vm_name)

    common._ensure(
        restore_mode != "in_place"
        or not (
            request.get("network_mappings")
            or restore_request._parse_restore_network_map(request.get("legacy_network_map"))
            or request.get("nic_network_map")
        ),
        422,
        "invalid_restore",
        "In-place restore keeps every network adapter on its own network and cannot take a network mapping",
    )
    try:
        requested_network_mappings = [
            *(request.get("network_mappings") if isinstance(request.get("network_mappings"), list) else []),
            *restore_request._resolve_restore_nic_network_mappings(
                source_vm,
                inventory_id=str(target_inventory["id"]),
                host=host,
                requested=request.get("nic_network_map"),
                other_platform=other_target is not None,
            ),
        ]
        network_map, network_adapter_map = restore_request._resolve_restore_network_selection(
            point=point,
            manifest=manifest,
            target_inventory_id=str(target_inventory["id"]),
            mappings=requested_network_mappings,
            legacy_network_map=request.get("legacy_network_map"),
            host=host,
            other_platform=other_target is not None,
        )
    except ApiError as exc:
        raise _hidden_bridge_refusal(str(target_inventory["id"]), exc) from None

    preserve_firmware_raw = request.get("preserve_firmware")
    if preserve_firmware_raw is None:
        preserve_firmware = bool(defaults.get("preserve_firmware"))
    else:
        preserve_firmware = bool(preserve_firmware_raw)
    source_firmware = str(source_vm.get("firmware") or "").strip().lower()
    if source_firmware == "efi" and not preserve_firmware:
        raise api_error(
            422,
            "firmware_preservation_required",
            "EFI restore points must preserve EFI firmware to avoid boot failure",
            restore_point_id=point_id,
        )
    requested_firmware = source_firmware if preserve_firmware and source_firmware in {"bios", "efi"} else None
    power_on = bool(request.get("power_on_after_restore"))

    assessment, report = None, None
    if other_target is not None:
        asked_mac = request.get("preserve_mac_choice")
        assessment = cross_restore.assess(
            manifest,
            vm_platforms.inventory_platform(target_inventory),
            conversion,
            keep_mac=None if asked_mac is None else bool(asked_mac),
            power_on=power_on,
            cluster_role=None if cluster_role is None else bool(cluster_role),
            vlans=restore_request._resolve_adapter_vlans(source_vm, conversion),
        )
        preserve_mac_addresses = assessment.choices.keep_mac
        requested_firmware = assessment.vm.firmware if assessment.vm is not None else requested_firmware
        landing_datastores = {
            str(disk.get("label")): restore_request._restore_disk_target_name(
                disk, position, disk_target_by_index, datastore_placement, target_datastore_name
            )
            for position, disk in enumerate(source_vm.get("disks") or [], start=1)
        }
        inspection = None
        if inspect is not None and assessment.needs_guest:
            key = str(payload.get("encryption_key") or "")
            assessment, inspection = inspect(
                assessment, point, placement=placement, manifest_path=manifest_path, encryption_key=key
            )
        report = cross_restore.report(
            assessment, _landing_networks(assessment, network_map, network_adapter_map), landing_datastores, inspection
        )

    scenario = "backup_copy" if repo is not None and str(repo.get("id") or "") != str(point.get("repository_id") or "") else "out_of_place"
    connect_nics = bool(request.get("connect_nics"))
    encryption_key = encryption_keys.restore_point_key(point, str(payload.get("encryption_key") or ""))
    transport_parameters = job_records.session_transport_parameters(target_inventory)
    if transport_parameters:
        problem = disk_transport.transport_problem(
            transport_parameters["vsphere_transport"], library=disk_transport.parameters_library(transport_parameters)
        )
        common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=transport_parameters["vsphere_transport"])

    if proxmox:
        live = _proxmox_storage_room(
            target_inventory,
            resolved_target_host_name,
            str(source_vm.get("id") or "") or None if restore_mode == "in_place" else None,
            answering=cluster_answering,
        )
        landing_storages = _ensure_room(
            source_vm,
            {**placement_datastores, **disk_target_datastores},
            disk_target_by_index,
            datastore_placement,
            target_datastore_name,
            restore_mode,
            disk_provisioning,
            proxmox=True,
            live_room=live[1] if live else None,
        )
        if live:
            disk_room = _ensure_no_shortfall(live[0], source_vm, restore_mode, live[1], live[2], landing_storages)

    task = {
        "id": str(uuid4()),
        "job_id": None,
        "task_type": "restore",
        "hypervisor_id": target_inventory["id"],
        "resource_type": "virtual_machine",
        "resource_external_id": point.get("vm_id") or point_id,
        "source_resource_available": bool(point.get("inventory_id")),
        "status": "queued",
        "parameters": {
            "point_id": point_id,
            "scenario": scenario,
            "restore_mode": restore_mode,
            "target_inventory_id": target_inventory["id"],
            "target_inventory_name": target_inventory["name"],
            "target_host": target_host,
            "target_host_id": resolved_target_host_id,
            "target_host_name": resolved_target_host_name,
            "target_datastore_id": resolved_target_datastore_id,
            "target_datastore_name": target_datastore_name,
            "datastore_map": datastore_placement or None,
            "disk_datastore_map": disk_targets or None,
            "target_vm_name": target_vm_name,
            # The VM the restore point was taken from -- kept alongside the
            # target so a restore session can name both ends (see
            # _session_vm_names); the point itself may be deleted later.
            "source_vm_name": str(point.get("vm_name") or "").strip() or None,
            "repository_id": (placement or {}).get("repository_id") if isinstance(placement, dict) else (repo["id"] if repo else point.get("repository_id")),
            "repository_name": (placement or {}).get("repository_name") if isinstance(placement, dict) else (repo["name"] if repo else point.get("repository_name")),
            "manifest_path": manifest_path,
            "backup_root": (placement or {}).get("backup_root") if isinstance(placement, dict) else point_records._restore_point_artifact(point).get("backup_root"),
            "network_map": network_map,
            "network_adapter_map": network_adapter_map or None,
            "force": force,
            "power_on": power_on,
            "connect_nics": connect_nics,
            "preserve_mac_addresses": preserve_mac_addresses,
            **({"cluster_role": bool(cluster_role)} if cluster_role is not None else {}),
            "firmware": requested_firmware,
            **({"conversion": cross_restore.task_parameters(assessment)} if assessment is not None else {}),
            **({"disk_type": disk_provisioning} if disk_provisioning else {}),
            **({"disk_room": disk_room} if disk_room else {}),
            **({"encryption_key": encryption_key} if encryption_key else {}),
            **job_records.session_transport_parameters(target_inventory),
        },
        "result": {
            "progress": 0,
            "scenario": scenario,
            **(
                {"conversion": {"stages": conversion_stages.planned(assessment.choices)}} if assessment is not None else {}
            ),
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    skipped = _skipped_newer_points(payload, point)
    if skipped:
        task["warnings"] = [newer_points_warning(skipped, point)]
    mode_label = "In-place" if restore_mode == "in_place" else "Out-of-place" if assessment is None else "Cross-platform"
    placement_text = ", ".join(f"{source} -> {target}" for source, target in sorted((datastore_placement or {}).items()))
    network_text = ", ".join(f"{source} -> {target}" for source, target in sorted((network_map or {}).items()))
    restore_summary = (
        f"{mode_label} restore of {point.get('vm_name') or point.get('vm_id')} from restore point {point_id} "
        f"({restore_point_taken_at(point)}, {point_records._restore_point_type(point)}"
        + (f", copied {restore_point_copied_at(point)}" if restore_point_copied_at(point) else "")
        + f") to {target_vm_name} on "
        f"{target_inventory['name']}/{resolved_target_host_name}, storage {target_datastore_name}"
        + (f", datastore mapping {placement_text}" if placement_text and restore_mode != "in_place" else "")
        + (f", network mapping {network_text}" if network_text and restore_mode != "in_place" else "")
        + (", power on afterwards" if power_on else "")
        + (f"; {cross_restore.summary(assessment)}" if assessment is not None else "")
    )
    return task, point, restore_summary, report


def _running_restore_onto_same_vm(task: dict[str, Any]) -> dict[str, Any] | None:
    """The queued or running restore that writes the VM the task is to write: the new VM of that name, or, in place,
    the VM itself, found by its ID or its name."""
    parameters = task["parameters"]
    in_place = parameters.get("restore_mode") == "in_place"
    name = str(parameters.get("target_vm_name") or "").casefold()
    vm_id = str(task.get("resource_external_id") or "")
    inventory_id = str(parameters.get("target_inventory_id") or "")
    for other in catalog_records(TASKS):
        other_parameters = other.get("parameters") if isinstance(other.get("parameters"), dict) else {}
        if (
            other.get("task_type") == "restore"
            and common._session_state(other) in _ACTIVE_SESSION_STATES
            and (other_parameters.get("restore_mode") == "in_place") == in_place
            and str(other_parameters.get("target_inventory_id") or "") == inventory_id
            and (
                str(other_parameters.get("target_vm_name") or "").casefold() == name
                or (in_place and str(other.get("resource_external_id") or "") == vm_id)
            )
        ):
            return other
    return None


def restore_start(payload: dict[str, Any], inspect: Inspect | None = None) -> dict[str, Any]:
    task, point, restore_summary = plan_restore_session(payload, inspect)
    parameters = task["parameters"]
    session_records._append_task_log(
        task, level="info", message=f"Queued restore session for restore point {parameters['point_id']}", component="session"
    )
    session_records._append_task_log(task, level="info", message=restore_summary, component="session")
    LOGGER.info("Restore session %s queued: %s", task["id"], restore_summary)
    for item in (parameters.get("conversion") or {}).get("accepted") or []:
        session_records._append_task_log(task, level="info", message=f"Accepted: {item['text']}", component="session")
    for warning in task.get("warnings") or []:
        session_records._append_task_log(task, level="warn", message=warning["message"], component="session")
        LOGGER.warning("Restore session %s: %s", task["id"], warning["message"])
    with _RESTORE_START_LOCK:
        running = _running_restore_onto_same_vm(task)
        in_place = parameters.get("restore_mode") == "in_place"
        common._ensure(
            running is None,
            409,
            "restore_target_busy",
            f"{'An in-place restore of' if in_place else 'A restore onto'} {parameters.get('target_vm_name')} is already "
            f"running (session {(running or {}).get('id')}): wait for it to end"
            f"{'' if in_place else ', or restore under another name'}",
            vm_name=parameters.get("target_vm_name"),
            session_id=(running or {}).get("id"),
        )
        persist_task(task)
    session = session_records.session_to_dto(task)
    return {
        **session,
        "status": "started",
        "restore_session_id": session.get("id"),
        "session_state": session.get("state"),
        "restore_point_id": parameters["point_id"],
        "backup_id": point.get("chain_id"),
        "source_inventory_id": point.get("inventory_id"),
        "source_inventory_name": point.get("inventory_name"),
        "source_vm_id": point.get("vm_id"),
        "source_vm_name": point.get("vm_name"),
        "target_inventory_id": parameters.get("target_inventory_id"),
        "target_inventory_name": parameters.get("target_inventory_name"),
        "target_host_id": parameters.get("target_host_id"),
        "target_host_name": parameters.get("target_host_name"),
        "target_datastore_id": parameters.get("target_datastore_id"),
        "datastore_name": parameters.get("target_datastore_name"),
        "new_name": parameters.get("target_vm_name"),
        "restore_mode": parameters.get("restore_mode"),
    }
