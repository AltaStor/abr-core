# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from typing import Any

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    catalog_records,
    load_system_state,
    persist_system_state,
)
from python.srv.core.share_accounts import missing_hosts_account
from python.srv.core.utils import utc_now
from python.srv.plugins.hyperv.vhdx_tool import VhdxToolError, ensure_hyperv_repository
from python.srv.services.api_errors import api_error
from python.srv.services.engine import (
    common,
    inventory_records,
    job_records,
    vm_platforms,
)
from python.srv.services.inventory_management import inventory_type_from_record

LOGGER = logging.getLogger(__name__)


HYPERV_QUIESCE_STATE = "hyperv_quiesce_failure"


def _normalize_inventory_tree_health(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value in {"ok", "healthy", "connected", "available", "online", "poweredon", "powered_on", "running"}:
        return "healthy"
    if value in {"warning", "degraded"}:
        return "warning"
    if value in {"error", "failed", "disconnected", "offline", "invalid", "unavailable"}:
        return "error"
    return "unknown"


def _aggregate_inventory_tree_health(values: Iterable[Any]) -> str:
    normalized = {_normalize_inventory_tree_health(value) for value in values}
    if "error" in normalized:
        return "warning" if len(normalized) > 1 else "error"
    if "warning" in normalized:
        return "warning"
    if "healthy" in normalized:
        return "healthy"
    return "unknown"


def _nullable_str(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _nullable_number(value: Any) -> int | float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number.is_integer():
        return int(number)
    return number


def _new_inventory_vm_tree_node(
    *,
    node_id: str,
    kind: str,
    label: str,
    inventory_id: str | None = None,
    inventory_name: str | None = None,
    datacenter_id: str | None = None,
    datacenter_name: str | None = None,
    cluster_id: str | None = None,
    cluster_name: str | None = None,
    host_id: str | None = None,
    host_name: str | None = None,
    vm_id: str | None = None,
    guest_os: str | None = None,
    cpu_count: int | float | None = None,
    memory_mb: int | float | None = None,
    power_state: str | None = None,
    ip_address: str | None = None,
    host_status: str | None = None,
    cpu_model: str | None = None,
    health: str | None = None,
    disk_capacity_bytes: int | None = None,
    connection_state: str | None = None,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "kind": kind,
        "label": label,
        "inventory_id": inventory_id,
        "inventory_name": inventory_name,
        "datacenter_id": datacenter_id,
        "datacenter_name": datacenter_name,
        "disk_capacity_bytes": disk_capacity_bytes,
        "cluster_id": cluster_id,
        "cluster_name": cluster_name,
        "host_id": host_id,
        "host_name": host_name,
        "vm_id": vm_id,
        "guest_os": guest_os,
        "cpu_count": cpu_count,
        "memory_mb": memory_mb,
        "power_state": power_state,
        "connection_state": connection_state,
        "ip_address": ip_address,
        "host_status": host_status,
        "cpu_model": cpu_model,
        "vm_count": 0,
        "health": health or "unknown",
        "children": [],
        "_child_index": {},
    }


def _ensure_inventory_vm_tree_child(parent: dict[str, Any], key: str, factory: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    child_index = parent.setdefault("_child_index", {})
    node = child_index.get(key)
    if node is None:
        node = factory()
        child_index[key] = node
        parent.setdefault("children", []).append(node)
    return node


def _finalize_inventory_vm_tree_node(node: dict[str, Any]) -> dict[str, Any]:
    children = [_finalize_inventory_vm_tree_node(child) for child in node.get("children", [])]
    children.sort(key=lambda child: (str(child.get("label") or "").lower(), str(child.get("id") or "")))
    node["children"] = children
    node.pop("_child_index", None)

    if node["kind"] == "vm":
        node["vm_count"] = 1
        node["health"] = _normalize_inventory_tree_health(node.get("power_state") or node.get("health"))
        return node

    node["vm_count"] = sum(int(child.get("vm_count") or 0) for child in children)
    if children:
        node["health"] = _aggregate_inventory_tree_health(child.get("health") for child in children)
    else:
        node["health"] = _normalize_inventory_tree_health(node.get("health"))
    return node


def _strip_inventory_vm_tree_internal_keys(node: dict[str, Any]) -> dict[str, Any]:
    node.pop("_child_index", None)
    node["children"] = [_strip_inventory_vm_tree_internal_keys(child) for child in node.get("children", [])]
    return node


def _resource_payload(resource: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(resource, dict):
        return {}
    payload = resource.get("payload")
    return payload if isinstance(payload, dict) else {}


def _resource_label(resource: dict[str, Any] | None, fallback: str | None = None) -> str | None:
    if not isinstance(resource, dict):
        return fallback
    return _nullable_str(resource.get("name") or resource.get("external_id")) or fallback


def _inventory_is_hyperv(inventory_id: Any) -> bool:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return isinstance(record, dict) and inventory_type_from_record(record) == "hyper-v"


def _inventory_is_proxmox(inventory_id: Any) -> bool:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return isinstance(record, dict) and inventory_type_from_record(record) == "proxmox-ve"


def _proxmox_vm_details(
    payload: dict[str, Any], disks: list[dict[str, Any]], nics: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """What a backup of a Proxmox VE VM takes and leaves (ABR-741): whether the VM is a template, and each disk with
    whether vzdump backs it up (a disk marked backup=0 is left out) and whether it is a physical disk passed through by
    its path, which a backup takes like a disk but an in-place restore leaves as it is (``pve_restore.is_passthrough``)."""
    return {
        "template": bool(payload.get("template")),
        "firmware": _nullable_str(payload.get("firmware")),
        "machine": _nullable_str(payload.get("machine")),
        "guest_agent": payload.get("guest_agent") if isinstance(payload.get("guest_agent"), bool) else None,
        "tags": [str(tag) for tag in payload.get("tags") or []],
        "pool": _nullable_str(payload.get("pool")),
        "ha_state": _nullable_str(payload.get("ha_state")),
        "network_adapters": [
            {
                "name": nic["name"],
                "model": _nullable_str(nic.get("model")),
                "mac": _nullable_str(nic.get("mac")),
                "bridge": _nullable_str(nic.get("network")),
                "vlan": _nullable_number(nic.get("vlan")),
                "connected": nic.get("connected") is not False,
                "firewall": bool(nic.get("firewall")),
            }
            for nic in sorted(nics or [], key=lambda nic: _pve_drive_order(str(nic.get("name") or "")))
        ],
        "disks": [
            {
                "name": disk["name"],
                "storage": _nullable_str(disk.get("storage")),
                "path": _nullable_str(disk.get("datastore_path")),
                "format": _nullable_str(disk.get("format")),
                "capacity_bytes": vm_platforms._capacity_bytes_from_disk_entry(disk),
                "backup": disk.get("backup") is not False,
                "passthrough": str(disk.get("datastore_path") or "").startswith("/"),
            }
            for disk in sorted(disks, key=lambda disk: _pve_drive_order(str(disk.get("name") or "")))
        ],
        "cdrom_drives": [
            {
                "name": str(drive.get("name") or ""),
                "media": _nullable_str(drive.get("media")),
                "storage": _nullable_str(drive.get("storage")),
                "backup": False,
            }
            for drive in payload.get("cdrom_drives") or []
            if isinstance(drive, dict)
        ],
        "unused_volumes": [
            {
                "name": str(volume.get("name") or ""),
                "storage": _nullable_str(volume.get("storage")),
                "path": _nullable_str(volume.get("path")),
                "capacity_bytes": _nullable_number(volume.get("capacity_bytes")),
                "backup": False,
            }
            for volume in payload.get("unused_volumes") or []
            if isinstance(volume, dict)
        ],
    }


def _pve_drive_order(name: str) -> tuple[int, str, int]:
    """scsi0, scsi1, ..., virtio0, sata0, ide0 and efidisk0/tpmstate0 last, as PVE lists them."""
    match = re.match(r"^([a-z]+?)(\d+)$", name)
    bus, number = (match.group(1), int(match.group(2))) if match else (name, 0)
    rank = {"scsi": 0, "virtio": 1, "sata": 2, "ide": 3}.get(bus, 4)
    return rank, bus, number


def default_quiesce_failure(job: dict[str, Any]) -> str:
    return "crash_consistent" if _inventory_is_hyperv(job.get("inventory_id")) else "fail"


def keep_hyperv_jobs_falling_back() -> list[str]:
    if load_system_state(HYPERV_QUIESCE_STATE) is not None:
        return []
    moved = []
    for job in catalog_records(JOBS):
        parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
        if str(job.get("job_type") or "backup") != "backup" or not _inventory_is_hyperv(job.get("inventory_id")):
            continue
        if str(parameters.get("on_quiesce_failure") or "") != "fail":
            continue
        job_records._persist_canonical_job({**job, "task_parameters": {**parameters, "on_quiesce_failure": "crash_consistent"}})
        moved.append(str(job.get("name") or job.get("id")))
    persist_system_state({"id": HYPERV_QUIESCE_STATE, "fallback_kept_at": utc_now(), "jobs": moved})
    if moved:
        LOGGER.info(
            "Set on_quiesce_failure to crash_consistent on %d Hyper-V job(s), which fell back to crash-consistent "
            "checkpoints before Hyper-V honoured the setting: %s",
            len(moved),
            ", ".join(moved),
        )
    return moved


def _ensure_hosts_reach_repository(inventory_id: Any, repository: dict[str, Any]) -> None:
    """Hyper-V hosts and Proxmox VE nodes write and read the backups themselves, through the repository's share and
    with an account of the repository's own."""
    inventory = HYPERVISORS.get(str(inventory_id or ""))
    kind = inventory_type_from_record(inventory) if isinstance(inventory, dict) else None
    if kind not in {"hyper-v", "proxmox-ve"}:
        return
    stored = REPOSITORIES.get(str(repository.get("id") or "")) or repository
    if kind == "hyper-v":
        try:
            ensure_hyperv_repository(stored)
        except VhdxToolError:
            switch = (
                f", or share {repository.get('name')} over SMB (abr repo share add --name \"{repository.get('name')}\")"
                if str(stored.get("type") or "").lower() == "local"
                else ""
            )
            raise api_error(
                422,
                "hyperv_repository_unreachable",
                f"Hyper-V VMs need an S3 or SMB repository: abr-vhdx-tool writes their disks from the Hyper-V host, "
                f"which cannot reach {repository.get('name')}, a folder of this backup server. Use an S3 repository, or "
                f"an SMB repository (abr repo add --type smb --path --server --share){switch}",
                repository=repository.get("name"),
                repository_id=repository.get("id"),
            ) from None
    missing = missing_hosts_account(stored)
    common._ensure(
        missing is None,
        422,
        "repository_without_account",
        str(missing),
        repository=repository.get("name"),
        repository_id=repository.get("id"),
    )


def _hyperv_vm_parts(
    resources: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """A Hyper-V inventory's discovered disks and network adapters, by VM id."""
    disks: dict[str, list[dict[str, Any]]] = {}
    nics: dict[str, list[dict[str, Any]]] = {}
    for resource in resources:
        kind = str(resource.get("resource_type") or "")
        if kind not in {"disk", "network_adapter"}:
            continue
        payload = _resource_payload(resource)
        target = disks if kind == "disk" else nics
        target.setdefault(str(payload.get("vm_id") or ""), []).append(
            {"name": str(resource.get("name") or ""), **payload}
        )
    return disks, nics


def _hyperv_vm_details(
    payload: dict[str, Any], disks: list[dict[str, Any]], nics: list[dict[str, Any]]
) -> dict[str, Any]:
    """What the console shows of a Hyper-V VM beyond the common fields: its
    configuration, and each disk and adapter as backup and recovery see them."""
    return {
        "generation": _nullable_number(payload.get("generation")),
        "configuration_version": _nullable_str(payload.get("version")),
        "firmware": _nullable_str(payload.get("firmware")),
        "checkpoint_count": int(payload.get("checkpoints") or 0),
        "clustered": bool(payload.get("clustered")),
        "owner_node": _nullable_str(payload.get("host_name")),
        "config_path": _nullable_str(payload.get("config_path")),
        "disks": sorted(
            (
                {
                    "name": disk["name"],
                    "controller": _nullable_str(disk.get("controller")),
                    "path": _nullable_str(disk.get("datastore_path")),
                    "format": _nullable_str(disk.get("source_disk_type_code")),
                    "type": _nullable_str(disk.get("source_disk_type_name")),
                    "capacity_bytes": vm_platforms._capacity_bytes_from_disk_entry(disk),
                    "file_bytes": _nullable_number(disk.get("file_bytes")),
                    "has_parent": bool(disk.get("parent_path")),
                }
                for disk in disks
            ),
            key=lambda disk: str(disk["controller"] or disk["name"]),
        ),
        "network_adapters": [
            {
                "name": nic["name"],
                "switch": _nullable_str(nic.get("network")),
                "mac": _nullable_str(nic.get("mac")),
                "connected": bool(nic.get("connected")),
            }
            for nic in nics
        ],
    }


def list_inventory_vm_tree() -> list[dict[str, Any]]:
    root = {"children": [], "_child_index": {}}
    inventories = inventory_records.list_inventory_records()

    for inventory in inventories:
        inventory_id = str(inventory.get("id") or "")
        if not inventory_id:
            continue
        inventory_name = str(inventory.get("name") or inventory_id)
        resources = list(RESOURCES_BY_HV.get(inventory_id, {}).values())
        clusters = {
            str(resource.get("external_id") or ""): resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "cluster"
        }
        hosts = {
            str(resource.get("external_id") or ""): resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "host"
        }
        hosts_by_name = {
            str(resource.get("name") or "").lower(): resource
            for resource in hosts.values()
            if str(resource.get("name") or "")
        }
        single_host = next(iter(hosts.values()), None) if len(hosts) == 1 else None

        # Sum discovered disk capacity per VM (vSphere reports real capacityInKB;
        # the generic/simulated discovery reports size_gb) so the tree can carry
        # each VM's real provisioned size instead of leaving it at 0.
        disk_capacity_by_vm: dict[str, int] = {}
        for resource in resources:
            if str(resource.get("resource_type") or "") != "disk":
                continue
            disk_payload = _resource_payload(resource)
            disk_vm_id = str(disk_payload.get("vm_id") or "")
            if not disk_vm_id:
                continue
            capacity = vm_platforms._capacity_bytes_from_disk_entry(disk_payload)
            if capacity is None:
                continue
            disk_capacity_by_vm[disk_vm_id] = disk_capacity_by_vm.get(disk_vm_id, 0) + capacity
        hyperv_parts = _hyperv_vm_parts(resources) if _inventory_is_hyperv(inventory_id) else None
        proxmox_parts = _hyperv_vm_parts(resources) if _inventory_is_proxmox(inventory_id) else None

        inventory_node = _ensure_inventory_vm_tree_child(
            root,
            f"inventory::{inventory_id}",
            lambda: _new_inventory_vm_tree_node(
                node_id=f"inventory::{inventory_id}",
                kind="inventory",
                label=inventory_name,
                inventory_id=inventory_id,
                inventory_name=inventory_name,
                health=str(inventory.get("status") or "unknown"),
            ),
        )

        vms = [
            resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "virtual_machine"
        ]
        vms.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))

        for vm in vms:
            payload = _resource_payload(vm)
            vm_id = str(vm.get("external_id") or vm.get("id") or "")
            vm_name = str(vm.get("name") or vm_id or "Virtual Machine")

            host_id = _nullable_str(payload.get("host_external_id") or payload.get("host_id"))
            host_name = _nullable_str(payload.get("host_name") or payload.get("host"))
            host_resource = (hosts.get(host_id or "") if host_id else None) or (hosts_by_name.get(host_name.lower()) if host_name else None)
            if host_resource is None and host_id is None and host_name is None:
                host_resource = single_host
            host_payload = _resource_payload(host_resource)
            host_id = _nullable_str(host_id or (host_resource or {}).get("external_id"))
            host_name = _resource_label(host_resource, host_name)

            cluster_id = _nullable_str(payload.get("cluster_external_id") or payload.get("cluster_id") or host_payload.get("cluster_external_id"))
            cluster_resource = clusters.get(cluster_id or "") if cluster_id else None
            cluster_name = _nullable_str(payload.get("cluster_name")) or _resource_label(cluster_resource, cluster_id)

            datacenter_name = _nullable_str(payload.get("datacenter_name") or payload.get("datacenter") or host_payload.get("datacenter"))
            datacenter_id = _nullable_str(payload.get("datacenter_id")) or datacenter_name

            parent = inventory_node
            if datacenter_id or datacenter_name:
                datacenter_key = f"datacenter::{inventory_id}::{datacenter_id or datacenter_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    datacenter_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=datacenter_key,
                        kind="datacenter",
                        label=datacenter_name or datacenter_id or "Unknown Datacenter",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                    ),
                )

            if cluster_id or cluster_name:
                cluster_key = f"cluster::{inventory_id}::{datacenter_id or datacenter_name or 'root'}::{cluster_id or cluster_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    cluster_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=cluster_key,
                        kind="cluster",
                        label=cluster_name or cluster_id or "Unknown Cluster",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                        cluster_id=cluster_id,
                        cluster_name=cluster_name,
                    ),
                )

            if host_id or host_name:
                host_key = f"host::{inventory_id}::{datacenter_id or datacenter_name or 'root'}::{cluster_id or cluster_name or 'root'}::{host_id or host_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    host_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=host_key,
                        kind="host",
                        # Prefer the host's DNS name for the label; host_name stays
                        # vCenter's own name (often the IP) because that is the
                        # identity restore resolves targets by.
                        label=_nullable_str(host_payload.get("dns_name")) or host_name or host_id or "Unknown Host",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                        cluster_id=cluster_id,
                        cluster_name=cluster_name,
                        host_id=host_id,
                        host_name=host_name,
                        host_status=_nullable_str(host_payload.get("status")),
                        cpu_model=_nullable_str(host_payload.get("cpu_model")),
                    ),
                )

            memory_mb = _nullable_number(payload.get("memory_mb"))
            if memory_mb is None and payload.get("memory_gb") is not None:
                memory_gb = _nullable_number(payload.get("memory_gb"))
                memory_mb = memory_gb * 1024 if memory_gb is not None else None

            power_state = _nullable_str(payload.get("power_state") or payload.get("state") or vm.get("status"))
            vm_node = _new_inventory_vm_tree_node(
                node_id=f"vm::{inventory_id}::{vm_id or vm_name}",
                kind="vm",
                label=vm_name,
                inventory_id=inventory_id,
                inventory_name=inventory_name,
                datacenter_id=datacenter_id,
                datacenter_name=datacenter_name,
                cluster_id=cluster_id,
                cluster_name=cluster_name,
                host_id=host_id,
                host_name=host_name,
                vm_id=vm_id or vm_name,
                guest_os=_nullable_str(payload.get("guest_os") or payload.get("guest_full_name")),
                cpu_count=_nullable_number(payload.get("num_cpu") or payload.get("cpu_count") or payload.get("vcpus")),
                memory_mb=memory_mb,
                power_state=power_state,
                ip_address=_nullable_str(payload.get("ip_address") or payload.get("ip")),
                health=power_state,
                disk_capacity_bytes=disk_capacity_by_vm.get(vm_id),
                connection_state=_nullable_str(payload.get("connection_state")),
            )
            if hyperv_parts is not None:
                vm_node["hyperv"] = _hyperv_vm_details(payload, *(part.get(vm_id, []) for part in hyperv_parts))
            if proxmox_parts is not None:
                vm_node["proxmox"] = _proxmox_vm_details(payload, *(part.get(vm_id, []) for part in proxmox_parts))
            parent.setdefault("children", []).append(vm_node)

    nodes = [_finalize_inventory_vm_tree_node(node) for node in root["children"]]
    nodes.sort(key=lambda node: (str(node.get("label") or "").lower(), str(node.get("id") or "")))
    return [_strip_inventory_vm_tree_internal_keys(node) for node in nodes]
