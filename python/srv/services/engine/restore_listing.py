# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from collections import defaultdict
from typing import Any

from python.srv.services.api_errors import api_error
from python.srv.services.engine import (
    backup_tree,
    common,
    cross_restore,
    inventory_records,
    point_records,
    restore_request,
    restore_targets,
    vm_platforms,
)


def list_restore_points(
    *, vm: str | None = None, backup_id: str | None = None, inventory: str | None = None, job: str | None = None
) -> list[dict[str, Any]]:
    vm_selector = str(vm or "").strip()
    backup_selector = str(backup_id or "").strip()
    inventory_selector = str(inventory or "").strip()
    job_selector = str(job or "").strip()
    points = point_records.normalized_backup_points()
    if job_selector:
        points = [
            point
            for point in points
            if str(point.get("job_id") or "") == job_selector
            or str(point.get("job_name") or "").lower() == job_selector.lower()
        ]
    if vm_selector:
        points = [point for point in points if point_records._restore_point_matches_vm(point, vm_selector)]
    if backup_selector:
        points = [point for point in points if point_records._restore_point_matches_backup(point, backup_selector)]
    if inventory_selector:
        points = [point for point in points if point_records._restore_point_matches_inventory(point, inventory_selector)]
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [point_records.restore_point_to_dto(point) for point in points]


def _inventory_choices(inventories: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or ""),
            "type": str(item.get("type") or ""),
            "kind": str(item.get("kind") or ""),
            "status": str(item.get("status") or "unknown"),
        }
        for item in inventories
        if str(item.get("id") or "").strip()
    ]


def get_restore_context(restore_point_id: str, target_inventory_id: str | None = None) -> dict[str, Any]:
    """What a restore of the point can choose from: every inventory of its platform, or the one given, which can be
    of another platform and then comes with the choices for the conversion."""
    point = point_records._resolve_restore_source_point({"point_id": restore_point_id})
    manifest = restore_targets._load_restore_manifest_record(point)
    source_vm = restore_targets._build_restore_source_vm(point, manifest)
    every_inventory = inventory_records.list_inventory_records()
    same_platform = [item for item in every_inventory if vm_platforms._restore_target_kind_matches(point, item)]
    other_platforms = [item for item in every_inventory if item not in same_platform]
    inventories = same_platform
    conversion = None
    if target_inventory_id:
        target = inventory_records.resolve_inventory(record_id=target_inventory_id, id_option="target_inventory_id")
        inventories = [target]
        if not vm_platforms._restore_target_kind_matches(point, target):
            conversion = cross_restore.context(manifest, vm_platforms.inventory_platform(target))
            source_vm = {**source_vm, "disks": cross_restore.own_disks(manifest, source_vm["disks"])}
    target_inventories = _inventory_choices(inventories)

    source_network_names = [str(item.get("source_network") or "").strip() for item in source_vm.get("nics", []) if str(item.get("source_network") or "").strip()]
    hosts = []
    datastores = []
    networks = []
    existing_vms = []
    for inventory in target_inventories:
        inventory_id = str(inventory["id"])
        hosts.extend(restore_targets._build_restore_target_hosts(inventory_id))
        datastores.extend(restore_targets._build_restore_target_datastores(inventory_id))
        networks.extend(
            restore_targets._build_restore_target_networks(
                inventory_id,
                fallback_names=source_network_names if inventory_id == str(point.get("inventory_id") or "") else None,
            )
        )
        existing_vms.extend(restore_targets._build_restore_existing_vms(inventory_id))

    default_inventory_id = next(
        (
            inventory["id"]
            for inventory in target_inventories
            if inventory["id"] == str(point.get("inventory_id") or "")
        ),
        target_inventories[0]["id"] if target_inventories else None,
    )
    default_hosts = [item for item in hosts if item.get("inventory_id") == default_inventory_id]
    default_host_id = restore_targets._automatic_restore_host_id(default_hosts, source_vm.get("original_host"))
    default_datastores = [item for item in datastores if item.get("inventory_id") == default_inventory_id]
    default_datastore_id = next(
        (
            item["id"]
            for item in default_datastores
            if item.get("name") == source_vm.get("original_datastore") and (default_host_id is None or default_host_id in item.get("host_ids", []))
        ),
        next(
            (
                item["id"]
                for item in default_datastores
                if default_host_id is None or default_host_id in item.get("host_ids", [])
            ),
            default_datastores[0]["id"] if default_datastores else None,
        ),
    )
    # Only networks the default host can actually reach may be auto-paired —
    # pre-filling a port group that lives on another host's switch would hand the
    # user a mapping that fails at restore time.
    default_networks = [
        item
        for item in networks
        if item.get("inventory_id") == default_inventory_id
        and (default_host_id is None or restore_targets._restore_network_available_on_host(item, default_host_id))
    ]
    default_network_index = {str(item.get("name") or ""): str(item.get("id") or "") for item in default_networks}
    default_network_mappings = []
    for nic in source_vm.get("nics", []):
        source_network = str(nic.get("source_network") or "").strip()
        default_network_mappings.append(
            {
                "source_nic_id": nic.get("id"),
                "target_network_id": default_network_index.get(source_network) or None,
            }
        )

    source_datastore_names: list[str] = []
    for disk in source_vm.get("disks", []):
        if not isinstance(disk, dict):
            continue
        name = restore_request._source_disk_datastore(disk)
        if name and name not in source_datastore_names:
            source_datastore_names.append(name)
    default_datastore_mappings = [
        {"source_datastore": name, "target_datastore_id": default_datastore_id}
        for name in source_datastore_names
    ]

    source_firmware = str(source_vm.get("firmware") or "").strip().lower()
    supports_disk_provisioning = any(
        str(disk.get("provisioning") or "").strip()
        for disk in source_vm.get("disks", [])
    )
    # In-place restore replaces the still-live source VM (create a fully
    # verified replacement at its original host/datastore, then retire the
    # original and rename the replacement into place) — it only makes sense
    # when that original placement is actually known.
    supports_in_place_restore = (
        conversion is None and bool(source_vm.get("original_host")) and bool(source_vm.get("original_datastore"))
    )
    preserve_mac_problem = (
        restore_targets._preserve_mac_problem(point, manifest)
        if conversion is None
        else conversion.pop("preserve_mac_problem")
    )
    preserve_mac_default = conversion.pop("preserve_mac_addresses") if conversion is not None else False

    return {
        "restore_point": {
            "id": str(point.get("id") or ""),
            "backup_id": str(point.get("chain_id") or "") or None,
            "timestamp": point.get("created_at"),
            "type": point_records._restore_point_type(point),
            "health": backup_tree._normalize_backup_health(point.get("status")),
            "status": point.get("status"),
            "available": point_records._restore_point_is_available(point),
            "repository_id": point.get("repository_id"),
            "repository": point.get("repository_name"),
            "repository_type": point.get("repository_type"),
            "inventory_id": point.get("inventory_id"),
            "inventory": point.get("inventory_name"),
            "job_id": point.get("job_id"),
            "job_name": point.get("job_name"),
        },
        "source_vm": source_vm,
        "targets": {
            "inventories": target_inventories,
            "hosts": hosts,
            "datastores": datastores,
            "networks": networks,
            "folders": [],
            "resource_pools": [],
            "existing_vms": existing_vms,
            "other_platform_inventories": _inventory_choices(other_platforms),
        },
        "conversion": conversion,
        "defaults": {
            "restore_mode": "new_vm",
            "target_inventory_id": default_inventory_id,
            "target_host_id": default_host_id,
            "target_datastore_id": default_datastore_id,
            "target_vm_name": restore_targets._default_target_vm_name(default_inventory_id, str(source_vm.get("name") or ""), existing_vms),
            "power_on_after_restore": False,
            "preserve_mac_addresses": preserve_mac_default,
            "preserve_firmware": bool(source_firmware in {"bios", "efi"}),
            "connect_nics": True,
            "disk_provisioning": "original" if supports_disk_provisioning else None,
            "network_mappings": default_network_mappings,
            "datastore_mappings": default_datastore_mappings,
        },
        "capabilities": {
            "supports_in_place_restore": supports_in_place_restore,
            "supports_network_mapping": bool(source_vm.get("nics")),
            "supports_datastore_mapping": len(source_datastore_names) > 1,
            "supports_preserve_mac": preserve_mac_problem is None,
            "preserve_mac_unavailable_reason": preserve_mac_problem,
            "supports_power_on_after_restore": True,
            "supports_folder_selection": False,
            "supports_resource_pool_selection": False,
            "supports_connect_nics": True,
            "supports_disk_provisioning": supports_disk_provisioning,
        },
    }


def restore_vm_list(*, inventory_name: str | None = None) -> list[dict[str, Any]]:
    points = point_records.normalized_backup_points()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in points:
        grouped[str(point.get("vm_id") or point.get("vm_name") or "")].append(point)
    items = []
    for vm_id, bucket in grouped.items():
        bucket.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
        latest = bucket[-1]
        items.append(
            {
                "vm_id": vm_id,
                "vm_name": latest.get("vm_name"),
                "inventory": {
                    "id": latest.get("inventory_id"),
                    "name": latest.get("inventory_name"),
                },
                "restore_available": True,
                "latest_restore_point": {
                    "id": latest.get("id"),
                    "created_at": latest.get("created_at"),
                    "repository": {
                        "id": latest.get("repository_id"),
                        "name": latest.get("repository_name"),
                    },
                },
            }
        )
    if inventory_name:
        lowered = inventory_name.lower()
        items = [item for item in items if isinstance(item.get("inventory"), dict) and str(item["inventory"].get("name") or "").lower() == lowered]
    items.sort(key=lambda item: (str(item["latest_restore_point"]["created_at"]), str(item["vm_id"])), reverse=True)
    return items


def restore_point_list(vm_id: str) -> list[dict[str, Any]]:
    common._ensure(bool(vm_id), 422, "invalid_restore", "restore point list requires --vm-id")
    points = [point for point in point_records.normalized_backup_points() if str(point.get("vm_id") or "") == vm_id]
    if not points:
        raise api_error(404, "restore_points_not_found", "Restore points not found for VM", vm_id=vm_id)
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [point_records.restore_point_to_dto(point) for point in points]
