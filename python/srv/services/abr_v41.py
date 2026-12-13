# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import importlib
import logging
import re
import sys
import threading
import types
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    CATALOG_LOCK,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
    catalog_entries,
    catalog_records,
    delete_hypervisor,
    delete_job,
    delete_repository,
    load_system_state,
    persist_hypervisor,
    persist_repository,
    persist_system_state,
    persist_task,
    refuse_unstorable_repository_secrets,
    replace_resources_for_hypervisor,
    update_hypervisor_fields,
)
from python.srv.core.storage_tool import (
    STORAGE_LAYOUT_BY_ID,
    STORAGE_LAYOUT_BY_NAME,
    extract_s3_config,
    immutability_is_enabled,
    is_abr_repository,
    is_file_repository,
    SECRET_MASK,
    mask_credential_fields,
    normalize_immutability_config,
)
from python.srv.core.share_accounts import missing_hosts_account
from python.srv.core.utils import utc_now
from python.srv.services import config_backups, repository_catalog
from python.srv.services.inventory_management import (
    INVENTORY_KIND_BY_TYPE,
    EsxHostInClusterError,
    HyperVAlreadyRegisteredError,
    InventoryProviderRegistry,
    apply_inventory_updates,
    InventoryUnreachableError,
    assert_hyperv_identity_is_new,
    assert_inventory_registrable,
    connection_fields_changed,
    creatable_inventory_types,
    default_port_for_type,
    extract_host,
    inventory_protocol,
    inventory_references,
    inventory_type_from_record,
    normalize_inventory_type,
)
from python.srv.plugins.pve import inventory as pve_inventory
from python.srv.plugins.pve.pve import vm_name_problem
from python.srv.services import replication_service
from python.srv.services.backup_copy import (
    apply_copy_settings,
    copy_job_view,
    create_copy_sessions,
    ensure_job_not_used_by_copies,
    ensure_repository_not_used_by_copies,
    has_no_source_left,
    missing_copy_sources,
    no_source_left_message,
)
from python.srv.services.backup_mode import (
    continues_chain_message,
    restore_point_copied_at,
    restore_point_taken_at,
)
from python.srv.services import backup_retries, deleted_backups, session_lock
from python.srv.services.share_mount import (
    mount_if_managed,
)
from python.srv.plugins.hyperv.hyperv import WINRM_PORTS, log_detected_protocol, with_protocol
from python.srv.plugins.hyperv.vhdx_tool import VhdxToolError, ensure_hyperv_repository
from python.srv.plugins.vcenter import disk_transport
from python.srv.services import vsphere_access
from python.srv.plugins.vcenter.vcenter_backup import DEFAULT_COMPRESSION_LEVEL
from python.srv.services.engine import (
    backup_tree,
    chain_deletion,
    chain_import,
    chain_retention,
    common,
    encryption_keys,
    inventory_records,
    job_records,
    object_lock,
    point_records,
    point_storage,
    repository_checks,
    repository_records,
    s3_probes,
    schedules,
    server_time,
    session_records,
    vm_platforms,
)
from python.srv.services.engine.chain_deletion import _ACTIVE_SESSION_STATES
from python.srv.services.engine.common import MAX_NAME_LENGTH
from python.srv.services.engine.constants import (
    BACKUP_KEEPING_JOB_TYPES,
    COPY_JOB_FIELDS,
    COPY_SHARED_KEYS,
    POINT_CHAIN_BROKEN,
    POINT_CORRUPT,
    POINT_DELETING,
    REPO_TYPES,
)
from python.srv.services.engine.inventory_records import INVENTORY_TEXT_FIELDS
from python.srv.services.engine.job_records import (
    DEFAULT_RETENTION_MIN_FULLS,
    DEFAULT_VERIFY_WHOLE_CHAIN_EVERY,
    EXECUTION_SCHEDULE_FIELDS,
    VERIFY_SETTING_KEYS,
)
from python.srv.services.engine.point_records import CLOCK_SKEW_TOLERANCE
from python.srv.services.engine.repository_records import REPOSITORY_TEXT_FIELDS

from .api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

# Whether `inventory add` kicks off VM discovery in the background. Off by
# default so engine-level tests stay deterministic; the running server enables
# it during startup (see backup_server lifespan). Discovery is best-effort —
# failures are logged, and the lazy discovery inside `job create` remains as the
# safety net if the background scan has not finished or failed.
AUTO_DISCOVER_ON_INVENTORY_ADD = False

# One lock per inventory so a background add-time scan and a lazy job-create
# scan never run concurrently for the same inventory (no duplicate discovery).
_INVENTORY_DISCOVERY_REGISTRY_LOCK = threading.Lock()
_INVENTORY_DISCOVERY_LOCKS: dict[str, threading.Lock] = {}


def _inventory_discovery_lock(inventory_id: str) -> threading.Lock:
    with _INVENTORY_DISCOVERY_REGISTRY_LOCK:
        lock = _INVENTORY_DISCOVERY_LOCKS.get(inventory_id)
        if lock is None:
            lock = threading.Lock()
            _INVENTORY_DISCOVERY_LOCKS[inventory_id] = lock
        return lock


def discover_inventory_vms(inventory_id: str, *, force: bool = False) -> list[dict[str, Any]]:
    """Discover and persist an inventory's resources, idempotently.

    Serialised per-inventory: if another caller (e.g. a background add-time
    scan) already populated VMs while we waited for the lock, we skip the
    rescan instead of running it twice. Propagates ``rescan_inventory``'s
    ``502 inventory_rescan_failed`` if discovery itself fails.
    """
    lock = _inventory_discovery_lock(inventory_id)
    with lock:
        if not force and inventory_records._resolve_inventory_vm_records(inventory_id):
            return inventory_records._resolve_inventory_vm_records(inventory_id)
        rescan_inventory(inventory_id)
        return inventory_records._resolve_inventory_vm_records(inventory_id)


def schedule_inventory_discovery(inventory_id: str, *, force: bool = False) -> threading.Thread:
    """Run discovery for an inventory in a background daemon thread.

    Best-effort: keeps `inventory add` responsive and never lets a discovery
    failure escape. Returns the thread so callers/tests can join if needed.
    ``force`` bypasses discover_inventory_vms's "already has VMs, skip"
    shortcut -- needed by callers (e.g. a completed in-place restore) that
    know the inventory is stale and must actually rescan, not just ensure
    *some* discovery has run at some point.
    """

    def _run() -> None:
        try:
            discover_inventory_vms(inventory_id, force=force)
        except Exception as exc:
            LOGGER.warning(
                "Background inventory discovery could not reach inventory %s: %s", inventory_id, exc
            )
            LOGGER.debug("Inventory discovery failure detail", exc_info=True)

    thread = threading.Thread(
        target=_run,
        name=f"inventory-discovery-{inventory_id}",
        daemon=True,
    )
    thread.start()
    return thread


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


def _proxmox_vm_details(payload: dict[str, Any], disks: list[dict[str, Any]]) -> dict[str, Any]:
    """What a backup of a Proxmox VE VM takes and leaves (ABR-741): whether the VM is a template, and each disk with
    whether vzdump backs it up (a disk marked backup=0 is left out) and whether it is a physical disk passed through by
    its path, which a backup takes like a disk but an in-place restore leaves as it is (``pve_restore.is_passthrough``)."""
    return {
        "template": bool(payload.get("template")),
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
    }


def _pve_drive_order(name: str) -> tuple[int, str, int]:
    """scsi0, scsi1, ..., virtio0, sata0, ide0 and efidisk0/tpmstate0 last, as PVE lists them."""
    match = re.match(r"^([a-z]+?)(\d+)$", name)
    bus, number = (match.group(1), int(match.group(2))) if match else (name, 0)
    rank = {"scsi": 0, "virtio": 1, "sata": 2, "ide": 3}.get(bus, 4)
    return rank, bus, number


HYPERV_QUIESCE_STATE = "hyperv_quiesce_failure"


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
                f"which cannot reach {repository.get('name')}, a folder of this appliance. Use an S3 repository, or "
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
        proxmox_disks = _hyperv_vm_parts(resources)[0] if _inventory_is_proxmox(inventory_id) else None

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
            if proxmox_disks is not None:
                vm_node["proxmox"] = _proxmox_vm_details(payload, proxmox_disks.get(vm_id, []))
            parent.setdefault("children", []).append(vm_node)

    nodes = [_finalize_inventory_vm_tree_node(node) for node in root["children"]]
    nodes.sort(key=lambda node: (str(node.get("label") or "").lower(), str(node.get("id") or "")))
    return [_strip_inventory_vm_tree_internal_keys(node) for node in nodes]


def _inventory_endpoint_key(record: dict[str, Any]) -> tuple[str, int]:
    """(host, port) of the box a record points at, for duplicate detection.

    The host is re-derived from `address` rather than read from
    `metadata["host"]` so that records written by either inventory-create path
    compare equal regardless of how each normalized the address.
    """
    metadata = record.get("metadata")
    raw_port = metadata.get("port") if isinstance(metadata, dict) else None
    try:
        port = int(raw_port or 0)
    except (TypeError, ValueError):
        port = 0
    host = extract_host(str(record.get("address") or record.get("endpoint") or ""))
    return host.strip().lower(), port


def _inventory_api_or_422(inventory_type: str, payload: dict[str, Any]) -> str | None:
    """A hypervisor's own API from ``api`` (or ABR-495's ``transport``), or None for inherit and an empty value."""
    given = {field: payload[field] for field in ("api", "transport") if payload.get(field) is not None}
    parsed: dict[str, str | None] = {}
    for field, value in given.items():
        try:
            parsed[field] = disk_transport.parse_api(value, field=field, inherit_allowed=True)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", f"Inventory {exc}", fields={field: str(exc)}) from exc
    common._ensure(
        len(set(parsed.values())) <= 1,
        422,
        "invalid_inventory",
        "api and transport name the same setting; give one of them, or the same value in both",
    )
    api = next(iter(parsed.values()), None)
    if api is not None:
        common._ensure(
            inventory_type == "vsphere",
            422,
            "invalid_inventory",
            f"{next(iter(parsed))} applies to vSphere inventories (vCenter or ESXi) only",
        )
    return api


def _inventory_library_or_422(inventory_type: str, value: Any) -> str | None:
    """An inventory's own VDDK library, checked on this server, or None for inherit and an empty value."""
    text = str(value or "").strip()
    if text in ("", disk_transport.INHERIT):
        return None
    common._ensure(
        inventory_type == "vsphere",
        422,
        "invalid_inventory",
        "vddk_library applies to vSphere inventories (vCenter or ESXi) only",
    )
    return vsphere_access.vddk_library_or_error(text)


def _apply_inventory_access(record: dict[str, Any], payload: dict[str, Any], *, creating: bool) -> bool:
    """Set a hypervisor's own API and VDDK library from the request; True when anything was asked for.

    ``api`` and ABR-495's ``transport`` are the same setting. The API the hypervisor ends up with must be one this
    server can use, and a VDDK library needs the VDDK.
    """
    asked = [
        key
        for key in ("api", "transport", "vddk_library")
        if key in payload and (payload[key] is not None or creating)
    ]
    if not asked:
        return False
    inventory_type = inventory_type_from_record(record)
    metadata = dict(record.get("metadata") if isinstance(record.get("metadata"), dict) else {})
    api_asked = "api" in asked or "transport" in asked
    if api_asked:
        api = _inventory_api_or_422(inventory_type, payload)
        if api:
            metadata["vsphere_transport"] = api
        else:
            metadata.pop("vsphere_transport", None)
    if "vddk_library" in asked:
        library = _inventory_library_or_422(inventory_type, payload["vddk_library"])
        if library:
            metadata["vddk_library"] = library
        else:
            metadata.pop("vddk_library", None)
    record["metadata"] = metadata
    if inventory_type != "vsphere":
        return True
    access = disk_transport.resolve_access(record)
    if "vddk_library" in asked and metadata.get("vddk_library") and access["api"] != disk_transport.VDDK:
        message = (
            "A VDDK library applies when the hypervisor uses the VDDK, and this one uses the vSphere SOAP API "
            f"({disk_transport.SOURCE_NAMES[access['api_source']]})"
        )
        raise api_error(422, "invalid_vddk_library", message, fields={"vddk_library": message})
    if api_asked and metadata.get("vsphere_transport"):
        api = access["api"]
        library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
        problem = disk_transport.transport_problem(api, library=library)
        common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=api, fields={"api": str(problem)})
    return True


def create_inventory_record(payload: dict[str, Any]) -> dict[str, Any]:
    requested_type = str(payload.get("type") or "").strip()
    supported_types = ", ".join(creatable_inventory_types())
    common._ensure(
        bool(requested_type),
        422,
        "invalid_inventory",
        f"Inventory type is required. Supported types: {supported_types}",
    )
    common._ensure(
        requested_type.lower() in creatable_inventory_types(),
        422,
        "invalid_inventory",
        f"Unsupported inventory type: {requested_type}. Supported types: {supported_types}",
        type=requested_type,
    )
    inventory_type = normalize_inventory_type(requested_type)
    name = str(payload.get("name") or "")
    address = str(payload.get("address") or "").strip()
    port = int(payload.get("port") or 0) if payload.get("port") is not None else None
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    token = str(payload.get("token") or "").strip()
    insecure = bool(payload.get("insecure", False))
    description = str(payload.get("description") or "")
    try:
        protocol = inventory_protocol(inventory_type, payload.get("protocol"))
    except ValueError as exc:
        raise api_error(422, "invalid_inventory", str(exc)) from exc
    common._ensure(bool(name.strip()), 422, "invalid_inventory", "Inventory name is required")
    common._ensure_ascii_name(name, field="Inventory name", code="invalid_inventory")
    common._validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    common._ensure_description_text(common._description_value(payload), field="Inventory description", code="invalid_inventory")
    common._ensure(bool(address), 422, "invalid_inventory", "Inventory address is required")
    if inventory_type == "vsphere":
        common._ensure(bool(username), 422, "invalid_inventory", "vSphere inventory requires username")
        common._ensure(bool(password), 422, "invalid_inventory", "vSphere inventory requires password")
    elif inventory_type == "proxmox-ve":
        try:
            pve_inventory.check_root_user(username)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", str(exc)) from exc
        common._ensure(bool(password), 422, "invalid_inventory", "Proxmox VE inventory requires root's password")
        common._ensure(not token, 422, "invalid_inventory", "Proxmox VE inventory takes no token: AltaStor creates its own")
    else:
        common._ensure(bool(token or (username and password)), 422, "invalid_inventory", "Inventory requires either token or username/password")
    created_at = utc_now()
    if port is not None:
        effective_port = port
    elif protocol:
        effective_port = WINRM_PORTS[protocol]
    else:
        effective_port = default_port_for_type(inventory_type)
    # Reject both a reused name and a second registration of the same box: the
    # same host under two names yields duplicate snapshots and duplicate jobs
    # racing each other on one vCenter.
    endpoint_key = (extract_host(address).strip().lower(), effective_port)
    for existing in catalog_records(HYPERVISORS):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "inventory_name_exists", "Inventory name already exists", name=name)
        if endpoint_key[0] and _inventory_endpoint_key(existing) == endpoint_key:
            existing_name = str(existing.get("name") or "")
            raise api_error(
                409,
                "inventory_address_exists",
                f"This host is already registered as inventory '{existing_name}'",
                address=address,
                port=effective_port,
                existing_id=str(existing.get("id") or ""),
                existing_name=existing_name,
            )
    record = {
        "id": str(uuid4()),
        "name": name,
        "type": inventory_type,
        "kind": INVENTORY_KIND_BY_TYPE[inventory_type],
        "address": address,
        "endpoint": address,
        "username": username or None,
        "status": "unknown",
        "description": description,
        "created_at": created_at,
        "updated_at": created_at,
        "last_scan_at": None,
        "status_checked_at": None,
        "status_error": None,
        "vm_count": 0,
        "host_count": 0,
        "cluster_count": 0,
        "metadata": {
            "host": address.split("/", 1)[0].split(":", 1)[0],
            "port": effective_port,
            "port_explicit": port is not None,
            **({"protocol": protocol} if protocol else {}),
            "verify_ssl": not insecure,
            "credentials": {
                "username": username or None,
                "password": password or None,
            },
            "token": token or None,
        },
    }
    _apply_inventory_access(record, payload, creating=True)
    try:
        proof = _proof_of_connection(assert_inventory_registrable(record))
    except EsxHostInClusterError as exc:
        raise api_error(
            409,
            "esx_host_in_cluster",
            str(exc),
            cluster=exc.cluster_name,
        ) from exc
    except InventoryUnreachableError as exc:
        raise api_error(
            422,
            "inventory_unreachable",
            str(exc),
            address=address,
            reason=exc.reason,
            **_failed_access(exc, record.get("metadata"), effective_port),
        ) from exc
    except pve_inventory.PveAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    record = pve_inventory.apply_setup(record, proof)
    try:
        record = _apply_inventory_identity(record, proof.get("identity") or {})
    except HyperVAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    if proof:
        checked_at = utc_now()
        record["status"] = "available"
        record["status_checked_at"] = checked_at
        record["status_error"] = None
        record["updated_at"] = checked_at
    persist_hypervisor(record)
    RESOURCES_BY_HV.setdefault(record["id"], {})
    if AUTO_DISCOVER_ON_INVENTORY_ADD:
        # Kick off discovery now so VM names are usable quickly, but keep `add`
        # responsive by doing it in the background. Lazy discovery in
        # `job create` still covers the case where this has not finished.
        schedule_inventory_discovery(record["id"])
    return inventory_records.normalize_inventory_record(record)


def _proof_of_connection(result: Any) -> dict[str, Any]:
    return result if isinstance(result, dict) else {}


def _already_registered_error(exc: HyperVAlreadyRegisteredError | pve_inventory.PveAlreadyRegisteredError) -> ApiError:
    return api_error(
        409,
        "inventory_already_registered",
        str(exc),
        scope=exc.scope,
        subject=exc.subject,
        existing_id=exc.existing_id,
        existing_name=exc.existing_name,
    )


def _record_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    updated = dict(record)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["cluster_name"] = str(identity.get("cluster") or "") or None
    metadata["computer_name"] = str(identity.get("computer") or "") or None
    protocol = str(identity.get("protocol") or "")
    if protocol and not metadata.get("protocol"):
        metadata = with_protocol(metadata, protocol)
        log_detected_protocol(str(updated.get("name") or updated.get("id") or ""), protocol)
    updated["metadata"] = metadata
    return updated


def _apply_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    assert_hyperv_identity_is_new(record, identity)
    return _record_inventory_identity(record, identity)


def _inventory_left_as_it_was(record: dict[str, Any], exc: InventoryUnreachableError) -> ApiError:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    host = str(metadata.get("host") or "")
    port = int(metadata.get("port", 443) or 443)
    message = (
        f"The TLS certificate of {host}:{port} is not trusted by this appliance, so certificate verification is not "
        f"turned on, and inventory {record.get('name')} is left as it was. Keep it --insecure, or give {host} a "
        "certificate this appliance trusts"
        if inventory_type_from_record(record) == "vsphere"
        else f"{exc}. Inventory {record.get('name')} is left as it was"
    )
    return api_error(
        422,
        "inventory_unreachable",
        message,
        address=host,
        reason=exc.reason,
        **_failed_access(exc, metadata, port),
    )


def _failed_access(exc: InventoryUnreachableError, metadata: Any, api_port: int) -> dict[str, Any]:
    if exc.service != "ssh":
        return {"port": exc.port or api_port, **({"service": exc.service} if exc.service else {})}
    pve = (metadata or {}).get("pve") if isinstance(metadata, dict) else None
    return {"port": exc.port or int((pve or {}).get("ssh_port") or 22), "service": "ssh"}


def _recheck_inventory_connection(record: dict[str, Any], *, refuse_untrusted_certificate: bool = False) -> dict[str, Any]:
    updated = dict(record)
    checked_at = utc_now()
    sets_up = inventory_type_from_record(updated) == "proxmox-ve" and bool(pve_inventory.root_password(updated))
    try:
        proof = _proof_of_connection(assert_inventory_registrable(updated))
    except (EsxHostInClusterError, InventoryUnreachableError) as exc:
        if sets_up and isinstance(exc, InventoryUnreachableError):
            raise _inventory_left_as_it_was(updated, exc) from exc
        if refuse_untrusted_certificate and getattr(exc, "reason", None) == "certificate":
            raise _inventory_left_as_it_was(updated, exc) from exc
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    except pve_inventory.PveAlreadyRegisteredError:
        raise
    except Exception as exc:
        if sets_up:
            raise
        LOGGER.warning(
            "Could not re-check inventory %s after an edit: %s", record.get("id"), exc
        )
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    if not proof:
        return updated
    updated = pve_inventory.apply_setup(updated, proof)
    updated = _apply_inventory_identity(updated, proof.get("identity") or {})
    updated["status"] = "available"
    updated["status_error"] = None
    updated["status_checked_at"] = checked_at
    updated["updated_at"] = checked_at
    return updated


def edit_inventory_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = inventory_records._inventory_record_for_update(record_id)
    common._validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    common._ensure_description_text(common._description_value(payload), field="Inventory description", code="invalid_inventory")
    normalized = dict(record)
    updates: dict[str, Any] = {}
    for field_name in ("name", "address", "port", "protocol", "username", "password", "description"):
        if field_name in payload and payload[field_name] is not None:
            updates[field_name] = payload[field_name]
    if "insecure" in payload and payload["insecure"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["verify_ssl"] = not bool(payload["insecure"])
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if _apply_inventory_access(normalized, payload, creating=False):
        normalized["updated_at"] = utc_now()
    if "token" in payload and payload["token"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["token"] = str(payload["token"] or "") or None
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if updates:
        if "name" in updates:
            new_name = str(updates["name"] or "")
            common._ensure(bool(new_name.strip()), 422, "invalid_inventory", "Inventory name must not be empty")
            common._ensure_ascii_name(new_name, field="Inventory name", code="invalid_inventory")
        normalized = apply_inventory_updates(normalized, updates)
    common._ensure(any(key in payload for key in ("name", "address", "port", "protocol", "username", "password", "description", "token", "insecure", "api", "transport", "vddk_library")), 422, "invalid_inventory", "inventory edit requires at least one editable option")
    if connection_fields_changed(payload):
        verifies = bool((normalized.get("metadata") or {}).get("verify_ssl", True))
        endpoint_or_tls_changed = payload.get("insecure") is False or any(
            payload.get(field) is not None for field in ("address", "port", "protocol")
        )
        try:
            normalized = _recheck_inventory_connection(normalized, refuse_untrusted_certificate=verifies and endpoint_or_tls_changed)
        except (HyperVAlreadyRegisteredError, pve_inventory.PveAlreadyRegisteredError) as exc:
            raise _already_registered_error(exc) from exc
    persist_hypervisor(normalized)
    return inventory_records.normalize_inventory_record(normalized)


def test_inventory(record_id: str) -> dict[str, Any]:
    record = inventory_records._inventory_record_for_update(record_id)
    provider = InventoryProviderRegistry.resolve(record)
    checked_at = utc_now()
    try:
        identity = provider.test_connection(record)
    except EsxHostInClusterError as exc:
        update_hypervisor_fields(
            record["id"],
            {
                "status": "unavailable",
                "status_error": str(exc),
                "status_checked_at": checked_at,
                "updated_at": checked_at,
            },
        )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "code": "esx_host_in_cluster",
            "message": str(exc),
            "cluster": exc.cluster_name,
            "error": str(exc),
        }
    except Exception as exc:
        update_hypervisor_fields(
            record["id"],
            {
                "status": "unavailable",
                "status_error": str(exc),
                "status_checked_at": checked_at,
                "updated_at": checked_at,
            },
        )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "message": "Unable to connect to virtualization environment",
            "error": str(exc),
        }
    learned = _record_inventory_identity(record, identity)
    update_hypervisor_fields(
        record["id"],
        {
            "status": "available",
            "status_error": None,
            "status_checked_at": checked_at,
            "updated_at": checked_at,
            "metadata": learned.get("metadata", record.get("metadata")),
        },
    )
    return {
        "id": record["id"],
        "name": record.get("name"),
        "type": inventory_type_from_record(record),
        "status": "success",
        "message": "Connection successful",
    }


VM_REASSIGNMENTS_KEPT = 10


def _vm_reassignment_message(entry: dict[str, Any]) -> str:
    return (
        f"Inventory rescan at {entry.get('reassigned_at')} moved this job from VM {entry.get('previous_vm_id')}, "
        f"which is no longer in the inventory, to VM {entry.get('vm_id')}, which now carries its name "
        f"'{entry.get('vm_name')}'. The job backs up that VM from now on, starting with a full backup"
    )


def _reconcile_jobs_after_vm_identity_change(
    inventory_id: str,
    previous_vm_ids_by_name: dict[str, str],
    discovered_items: list[dict[str, Any]],
) -> None:
    discovered_vms = [entry for entry in discovered_items if str(entry.get("resource_type") or "") == "virtual_machine"]
    present_ids = {str(entry.get("external_id") or "") for entry in discovered_vms}
    replaced: dict[str, tuple[str, str]] = {}
    for entry in discovered_vms:
        name = str(entry.get("name") or "")
        new_id = str(entry.get("external_id") or "")
        old_id = previous_vm_ids_by_name.get(name)
        if name and old_id and new_id and old_id != new_id and old_id not in present_ids:
            replaced[old_id] = (new_id, name)
    if not replaced:
        return
    reassigned_at = utc_now()
    for job in catalog_records(JOBS):
        if str(job.get("inventory_id") or job.get("hypervisor_id") or "") != inventory_id:
            continue
        if replication_service.is_replication_job(job):
            continue
        vm_ids = job.get("vm_ids")
        if not isinstance(vm_ids, list) or not vm_ids:
            continue
        entries = [
            {"vm_name": replaced[str(vm_id)][1], "previous_vm_id": str(vm_id), "vm_id": replaced[str(vm_id)][0], "reassigned_at": reassigned_at}
            for vm_id in vm_ids
            if str(vm_id) in replaced
        ]
        if not entries:
            continue
        for entry in entries:
            LOGGER.warning("Job %r: %s", job.get("name") or job.get("id"), _vm_reassignment_message(entry))
        kept = [entry for entry in job.get("vm_reassignments") or [] if isinstance(entry, dict)]
        job_records._persist_canonical_job(
            {
                **job,
                "vm_ids": [replaced[str(vm_id)][0] if str(vm_id) in replaced else vm_id for vm_id in vm_ids],
                "vm_reassignments": [*kept, *entries][-VM_REASSIGNMENTS_KEPT:],
                "updated_at": utc_now(),
            }
        )


def _job_vm_reassignments(job: dict[str, Any]) -> list[dict[str, Any]]:
    current = {str(vm_id) for vm_id in job.get("vm_ids") or []}
    return [
        {**entry, "message": _vm_reassignment_message(entry)}
        for entry in job.get("vm_reassignments") or []
        if isinstance(entry, dict) and str(entry.get("vm_id") or "") in current
    ]


def note_vm_reassignment(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS:
        return task
    vm_id = str(task.get("resource_external_id") or "")
    entry = next(
        (item for item in reversed(_job_vm_reassignments(JOBS[job_id])) if str(item.get("vm_id") or "") == vm_id),
        None,
    )
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    if entry is None or any(isinstance(item, dict) and item.get("code") == "vm_reassigned" for item in warnings):
        return task
    reassigned_at = str(entry.get("reassigned_at") or "")
    created_at = str(task.get("created_at") or "")
    if any(
        str(other.get("task_type") or "") == "backup"
        and str(other.get("job_id") or "") == job_id
        and str(other.get("resource_external_id") or "") == vm_id
        and str(other.get("id") or "") != str(task.get("id") or "")
        and reassigned_at < str(other.get("created_at") or "") < created_at
        for other in catalog_records(TASKS)
    ):
        return task
    task["warnings"] = [
        *warnings,
        {"code": "vm_reassigned", "message": entry["message"], "previous_vm_id": entry.get("previous_vm_id"), "vm_id": vm_id},
    ]
    session_records._append_task_log(task, level="warn", message=entry["message"], component="session")
    LOGGER.warning("Backup session %s of job %s: %s", task.get("id"), job_id, entry["message"])
    persist_task(task)
    return task


def rescan_inventory(record_id: str) -> dict[str, Any]:
    record = inventory_records._inventory_record_for_update(record_id)
    provider = InventoryProviderRegistry.resolve(record)
    previous_vm_ids_by_name = {
        str(resource.get("name") or ""): str(resource.get("external_id") or "")
        for resource in RESOURCES_BY_HV.get(record_id, {}).values()
        if resource.get("resource_type") == "virtual_machine" and resource.get("name")
    }
    try:
        resources = provider.rescan(record)
    except Exception as exc:
        # Persisted (not just raised) so the reason survives past this one
        # response -- a later GET (page reload, background auto-discovery
        # retry) still shows *why* the environment is unavailable instead of
        # just that it is. Cleared below on the next successful rescan.
        failed_at = utc_now()
        update_hypervisor_fields(
            record_id,
            {
                "status": "unavailable",
                "last_scan_error": str(exc),
                "status_error": str(exc),
                "status_checked_at": failed_at,
                "updated_at": failed_at,
            },
        )
        raise api_error(
            502,
            "inventory_rescan_failed",
            "Unable to query virtualization environment",
            inventory_id=record_id,
            error=str(exc),
        ) from exc
    discovered_at = utc_now()
    items = []
    counts = {"vm_count": 0, "host_count": 0, "cluster_count": 0}
    for resource in resources:
        entry = dict(resource)
        entry["discovered_at"] = discovered_at
        items.append(entry)
        resource_type = str(entry.get("resource_type") or "")
        if resource_type == "virtual_machine":
            counts["vm_count"] += 1
        elif resource_type == "host":
            counts["host_count"] += 1
        elif resource_type == "cluster":
            counts["cluster_count"] += 1
    replace_resources_for_hypervisor(record_id, items)
    _reconcile_jobs_after_vm_identity_change(record_id, previous_vm_ids_by_name, items)
    updated = dict(record)
    updated.update(counts)
    updated["status"] = "available"
    updated["last_scan_at"] = discovered_at
    updated["updated_at"] = discovered_at
    updated["last_scan_error"] = None
    updated["status_error"] = None
    updated["status_checked_at"] = discovered_at
    update_hypervisor_fields(
        record_id,
        {
            **counts,
            "status": "available",
            "last_scan_at": discovered_at,
            "updated_at": discovered_at,
            "last_scan_error": None,
            "status_error": None,
            "status_checked_at": discovered_at,
        },
    )
    return {
        "id": record_id,
        "name": updated.get("name"),
        "status": updated.get("status"),
        "last_scan_at": updated.get("last_scan_at"),
        "discovery": counts,
    }


def remove_inventory_record(record_id: str) -> dict[str, Any]:
    inventory = common._find_by_id(catalog_records(HYPERVISORS), record_id, label="Inventory")
    refs = inventory_references(record_id)
    if refs["jobs"] or refs["tasks"]:
        raise api_error(
            409,
            "inventory_in_use",
            "Inventory cannot be removed while jobs or active sessions still reference it",
            jobs=refs["jobs"],
            sessions=refs["tasks"],
        )
    # A Proxmox VE cluster keeps the inventory's API token and SSH key until they are taken back.
    warnings = pve_inventory.release(inventory) if inventory_type_from_record(inventory) == "proxmox-ve" else []
    delete_hypervisor(record_id)
    removed = {"id": str(inventory.get("id") or record_id), "removed": True}
    return {**removed, "warnings": warnings} if warnings else removed


def _refuse_local_repository_share(server: Any, share: Any) -> None:
    """Local repositories used to carry the SMB share their folder was
    exported as; that is an SMB repository now."""
    common._ensure(
        not str(server or "").strip() and not str(share or "").strip(),
        422,
        "invalid_repository",
        "A local repository has no SMB share: add the folder as an SMB repository "
        "(type smb, with path, server and share) for Hyper-V hosts to reach it",
    )


def _create_managed_smb_repository(
    payload: dict[str, Any], *, name: str, server: str | None, share: str | None, username: str | None, password: str | None
) -> dict[str, Any]:
    from python.srv.services import repository_mounts

    repository_checks._ensure_mountable_share(server, share, username, password)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    record_id = str(uuid4())
    repository_mounts.mount_arguments(record_id, str(server), str(share), str(username), str(password))
    probe = {"id": record_id, "name": name, "type": "smb", "metadata": {"server": server, "share": share, "username": username, "password": password}}
    session_lock.apply_host_account(common._json_clone(probe), payload)
    refuse_unstorable_repository_secrets(probe, None)
    repository_mounts.mount(probe)
    try:
        # The mount point is named by the repository ID, so a location with an ID of its own is mounted again under it
        adopted = repository_catalog.id_to_adopt(
            {**probe, "path": repository_mounts.mount_point(record_id)}, force=bool(payload.get("force"))
        )
        if adopted:
            repository_mounts.unmount(probe)
            record_id = probe["id"] = adopted
            repository_mounts.mount(probe)
        return create_repository_record(
            {**payload, "path": repository_mounts.mount_point(record_id), "server": server, "share": share},
            metadata_flags={repository_mounts.MANAGED_MARK: True},
            record_id=record_id,
        )
    except BaseException:
        try:
            repository_mounts.unmount(probe)
        except ApiError:
            LOGGER.exception("The share mounted for repository %s could not be unmounted after its creation failed", name)
        raise


def create_repository_record(
    payload: dict[str, Any], *, metadata_flags: dict[str, Any] | None = None, record_id: str | None = None
) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    repo_type = str(payload.get("type") or "").strip().lower()
    path = str(payload.get("path") or "").strip() or None
    address = str(payload.get("address") or "").strip() or None
    server = str(payload.get("server") or "").strip() or None
    share = str(payload.get("share") or "").strip() or None
    username = str(payload.get("username") or "").strip() or None
    password = str(payload.get("password") or "") or None
    description = str(payload.get("description") or "").strip() or None
    common._ensure(bool(name.strip()), 422, "invalid_repository", "Repository name is required")
    common._ensure_ascii_name(name, field="Repository name", code="invalid_repository")
    common._validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    common._ensure_description_text(common._description_value(payload), field="Repository description", code="invalid_repository")
    common._ensure(repo_type in REPO_TYPES, 422, "invalid_repository", "Repository type must be one of: local, nfs, smb, s3", repo_type=repo_type)
    s3_config: dict[str, Any] | None = None
    if repo_type == "smb" and address and (not server or not share):
        parsed_server, parsed_share = repository_records._split_repository_address(repo_type, address)
        server = server or parsed_server
        share = share or parsed_share
    elif repo_type == "local" and not path and address:
        path = address
    if repo_type == "smb" and not path and record_id is None and not (metadata_flags or {}).get("support_hyperv"):
        return _create_managed_smb_repository(payload, name=name, server=server, share=share, username=username, password=password)
    if is_file_repository({"type": repo_type}):
        repository_checks._ensure_appliance_folder(repo_type, path or "")
        local_path = Path(path)
        exists, is_dir, access_error = repository_checks._stat_operator_path(local_path)
        if access_error is not None:
            raise api_error(422, "invalid_repository", f"Path is not accessible: {local_path} ({access_error})", path=path)
        common._ensure(exists, 422, "invalid_repository", f"Path does not exist: {local_path}", path=path)
        common._ensure(is_dir, 422, "invalid_repository", f"Path is not a directory: {local_path}", path=path)
        repository_checks._reject_insecure_local_repository_path(local_path, mounted_by_server=bool((metadata_flags or {}).get("managed_mount")))
        if repo_type == "smb":
            repository_checks._ensure_smb_repository_share(server, share, username, password)
            password = password if username else None
        else:
            _refuse_local_repository_share(server, share)
    elif repo_type == "s3":
        s3_config = repository_records._normalize_s3_configuration(payload)
        if description and not s3_config.get("description"):
            s3_config["description"] = description
        repository_records._validate_s3_configuration(s3_config)
        path = repository_records._build_s3_repository_path(s3_config)
        description = str(s3_config.get("description") or "").strip() or None
    else:
        raw_address = address or path
        if raw_address and (not server or not share):
            parsed_server, parsed_share = repository_records._split_repository_address(repo_type, raw_address)
            server = server or parsed_server
            share = share or parsed_share
        common._ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        common._ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        path = repository_records._build_repository_path(repo_type, server, share)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    if repo_type == "s3":
        point_storage._refuse_overlapping_s3_repository(s3_config)
    else:
        conflict = point_storage._find_overlapping_repository(path)
        if conflict is not None:
            raise api_error(
                409,
                "repository_path_overlaps",
                "Repository path overlaps with an existing repository's storage root",
                conflicting_repository=conflict.get("name"),
                path=path,
            )
    narrowed = repository_checks.narrow_repository_folder({"type": repo_type, "path": path})
    now = utc_now()
    record = {
        "id": record_id or str(uuid4()),
        "name": name,
        "type": repo_type,
        "path": path,
        "status": "available",
        "created_at": now,
        "updated_at": now,
        "metadata": (
            {
                "description": description,
                "last_scan_at": None,
                "s3": {
                    "bucket": s3_config["bucket"],
                    "prefix": s3_config["prefix"],
                    "region": s3_config["region"],
                    "endpoint_url": s3_config["endpoint_url"],
                    "access_key": s3_config["access_key"],
                    "secret_key": s3_config["secret_key"],
                    "profile": s3_config["profile"],
                    "path_style": s3_config["path_style"],
                    "verify_tls": s3_config["verify_tls"],
                    "immutability": s3_config["immutability"],
                    "description": description,
                },
            }
            if repo_type == "s3"
            else {
                "server": server,
                "share": share,
                "username": username,
                "password": password,
                "description": description,
                "address": path,
                "last_scan_at": None,
                **(metadata_flags or {}),
            }
        ),
    }
    session_lock.apply_host_account(record, payload)
    create_bucket = bool(payload.get("create_bucket"))
    bucket_was_missing = (
        repo_type == "s3" and create_bucket and not s3_probes.s3_bucket_is_reachable(s3_config)
    )
    registration_check = repository_checks._assert_repository_is_usable(record, create_bucket=create_bucket)
    if registration_check is not None:
        record["last_verify"] = registration_check
    if repo_type == "s3" and immutability_is_enabled(s3_config.get("immutability")):
        object_lock._assert_immutability_is_usable(s3_config)
    found, found_warnings = repository_catalog.look_before_adding(record, force=bool(payload.get("force")))
    if found and record_id is None:
        # The location keeps the repository ID its sessions were written under
        record["id"] = repository_catalog.adoptable_repository_id(found) or record["id"]
    persist_repository(record)
    found_warnings = [*found_warnings, *repository_catalog.mark_repository(record)]
    created = repository_records.normalize_repository_record(record)
    if found:
        created["found"] = repository_catalog.found_report(found, record)
    created["warnings"] = [
        *([narrowed] if narrowed else []),
        *created.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
        *found_warnings,
    ]
    if bucket_was_missing:
        created["warnings"] = [
            *created.get("warnings", []),
            f"S3 bucket '{s3_config['bucket']}' did not exist and was created. Object Lock cannot be "
            "turned on after a bucket is created, so this bucket can never hold immutable backups.",
        ]
    if repo_type == "s3":
        created["immutability_effect"] = object_lock._immutability_effect_report(
            str(record["id"]),
            previous={"mode": "none", "retention_days": 0},
            current=s3_config.get("immutability"),
        )
    return created


def _reject_storage_location_change_if_repository_has_backups(
    record_id: str, *, original_path: str, new_path: str
) -> None:
    if new_path == original_path:
        return
    repo_points = [point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
    if repo_points:
        raise api_error(
            409,
            "repository_has_backups",
            "Repository storage location cannot be changed while backup chains still reference it",
            restore_point_count=len(repo_points),
        )


def edit_repository_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    from python.srv.services import repository_mounts
    from python.srv.services.repository_shares import refuse_managed_share_edit

    refuse_managed_share_edit(record, payload)
    repository_mounts.refuse_path_edit(record, payload)
    original_path = str(record.get("path") or "")
    common._validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    common._ensure_description_text(common._description_value(payload), field="Repository description", code="invalid_repository")
    updated = common._json_clone(record)
    changed = False
    previous_immutability: dict[str, Any] | None = None
    next_immutability: dict[str, Any] | None = None
    next_s3_config: dict[str, Any] | None = None
    if "name" in payload and payload["name"] is not None:
        new_name = str(payload["name"])
        common._ensure(bool(new_name.strip()), 422, "invalid_repository", "Repository name must not be empty")
        common._ensure_ascii_name(new_name, field="Repository name", code="invalid_repository")
        for existing_id, existing in catalog_entries(REPOSITORIES):
            if existing_id == record_id:
                continue
            if str(existing.get("name") or "").lower() == new_name.lower():
                raise api_error(409, "repository_name_exists", "Repository name already exists", name=new_name)
        updated["name"] = new_name
        changed = True
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    repo_type = str(updated.get("type") or "")
    if is_file_repository(updated):
        local_path = None
        if "path" in payload and payload["path"] is not None:
            local_path = str(payload["path"]).strip()
        elif repo_type == "local" and "address" in payload and payload["address"] is not None:
            local_path = str(payload["address"]).strip()
        if local_path is not None:
            updated["path"] = local_path
            changed = True
        repository_checks._ensure_appliance_folder(repo_type, str(updated.get("path") or "").strip())
        if local_path is not None and local_path != original_path:
            repository_checks._reject_insecure_local_repository_path(Path(local_path))
        if repo_type == "smb":
            if payload.get("address") is not None and payload.get("server") is None and payload.get("share") is None:
                metadata["server"], metadata["share"] = repository_records._split_repository_address(repo_type, str(payload["address"]))
                changed = True
            for field_name in ("server", "share"):
                if field_name in payload and payload[field_name] is not None:
                    metadata[field_name] = str(payload[field_name]).strip() or None
                    changed = True
            repository_checks._ensure_smb_repository_share(
                metadata.get("server"),
                metadata.get("share"),
                payload["username"] if payload.get("username") is not None else metadata.get("username"),
                payload.get("password"),
                previous_username=metadata.get("username"),
                stored_password=metadata.get("password") if payload.get("password") is None else None,
            )
        else:
            _refuse_local_repository_share(payload.get("server"), payload.get("share"))
    elif repo_type == "s3":
        current_s3 = extract_s3_config(updated)
        next_s3 = repository_records._normalize_s3_configuration(payload, existing=current_s3)
        repository_records._validate_s3_configuration(next_s3, previous=current_s3)
        previous_immutability = normalize_immutability_config(current_s3.get("immutability"))
        next_immutability = normalize_immutability_config(next_s3.get("immutability"))
        next_s3_config = next_s3
        description = str(next_s3.get("description") or "").strip() or None
        next_metadata = dict(metadata)
        next_metadata["description"] = description
        next_metadata["s3"] = {
            "bucket": next_s3.get("bucket"),
            "prefix": next_s3.get("prefix"),
            "region": next_s3.get("region"),
            "endpoint_url": next_s3.get("endpoint_url"),
            "access_key": next_s3.get("access_key"),
            "secret_key": next_s3.get("secret_key"),
            "profile": next_s3.get("profile"),
            "path_style": next_s3.get("path_style"),
            "verify_tls": next_s3.get("verify_tls"),
            "immutability": normalize_immutability_config(next_s3.get("immutability")),
            "description": description,
        }
        next_path = repository_records._build_s3_repository_path(next_s3)
        _reject_storage_location_change_if_repository_has_backups(
            record_id, original_path=original_path, new_path=next_path
        )
        if point_storage._s3_storage_key(next_s3) != point_storage._s3_storage_key(current_s3):
            point_storage._refuse_overlapping_s3_repository(next_s3, exclude_id=record_id)
        comparable_metadata = dict(metadata)
        if isinstance(comparable_metadata.get("s3"), dict):
            comparable_s3 = dict(comparable_metadata["s3"])
            comparable_s3["immutability"] = normalize_immutability_config(comparable_s3.get("immutability"))
            comparable_metadata["s3"] = comparable_s3
        if next_path != updated.get("path") or next_metadata != comparable_metadata or repository_records._s3_edit_given(payload):
            changed = True
        updated["path"] = next_path
        updated["metadata"] = next_metadata
    else:
        parsed_address = None
        if "address" in payload and payload["address"] is not None:
            parsed_address = str(payload["address"]).strip()
        elif "path" in payload and payload["path"] is not None and "server" not in payload and "share" not in payload:
            parsed_address = str(payload["path"]).strip()
        if parsed_address is not None:
            metadata["server"], metadata["share"] = repository_records._split_repository_address(repo_type, parsed_address)
            changed = True
        if "server" in payload and payload["server"] is not None:
            metadata["server"] = str(payload["server"]).strip()
            changed = True
        if "share" in payload and payload["share"] is not None:
            metadata["share"] = str(payload["share"]).strip()
            changed = True
        server = str(metadata.get("server") or "").strip()
        share = str(metadata.get("share") or "").strip()
        common._ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        common._ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        updated["path"] = repository_records._build_repository_path(repo_type, server, share)
    for field_name in ("username", "password", "description"):
        if repo_type == "s3":
            continue
        if field_name in payload and payload[field_name] is not None:
            value = str(payload[field_name]).strip() if field_name != "password" else str(payload[field_name])
            metadata[field_name] = value or None
            changed = True
    if repo_type == "smb" and not metadata.get("username"):
        # A share mounted by hand without an account serves vSphere jobs only,
        # so a password left behind would only be a secret kept for nothing.
        metadata["password"] = None
    if repo_type != "s3":
        metadata["address"] = updated.get("path")
        updated["metadata"] = metadata
        new_path = str(updated.get("path") or "")

        if new_path != original_path:
            _reject_storage_location_change_if_repository_has_backups(
                record_id, original_path=original_path, new_path=new_path
            )
            conflict = point_storage._find_overlapping_repository(new_path, exclude_id=record_id)
            if conflict is not None:
                raise api_error(
                    409,
                    "repository_path_overlaps",
                    "Repository path overlaps with an existing repository's storage root",
                    conflicting_repository=conflict.get("name"),
                    path=updated.get("path"),
                )
    if session_lock.apply_host_account(updated, payload):
        changed = True
    common._ensure(changed, 422, "invalid_repository", "repo edit requires at least one editable option")
    refuse_unstorable_repository_secrets(updated, record)
    repository_mounts.apply_change(record, updated)
    try:
        narrowed = repository_checks.narrow_repository_folder(updated) if str(updated.get("path") or "") != original_path else None
        registration_check = None
        if repository_checks._repository_connection_identity(updated) != repository_checks._repository_connection_identity(record):
            registration_check = repository_checks._assert_repository_is_usable(
                updated, create_bucket=bool(payload.get("create_bucket"))
            )
            if registration_check is not None:
                updated["last_verify"] = registration_check
        if next_s3_config is not None and immutability_is_enabled(next_immutability):
            mode_changed = previous_immutability.get("mode") != next_immutability.get("mode")
            connection_changed = registration_check is not None
            # Only when the answer can have changed. The bucket probe reads the
            # bucket's own Object Lock configuration -- whether it has one, how
            # strong it is, what its default rule says -- and none of that depends
            # on the retention period this repository asks for. Re-reading the
            # bucket to change "lock for 1 day" into "lock for 5 days" put a
            # round trip to the object store (and its timeouts) in front of an edit
            # that only rewrites one integer in the catalog. Turning the lock on,
            # changing its mode or repointing the repository still probe, and
            # "Validate" re-runs the whole thing on demand.
            if mode_changed or connection_changed:
                object_lock._assert_immutability_is_usable(
                    next_s3_config,
                    write_probe=mode_changed or connection_changed,
                )
        updated["updated_at"] = utc_now()
        persist_repository(updated)
    except BaseException:
        repository_mounts.revert_change(record, updated)
        raise
    account_changed = session_lock.lock_account(updated) != session_lock.lock_account(record)
    if account_changed:
        session_lock.forget_locks(record_id)
    if session_lock.in_lock_mode(updated) and account_changed:
        # The sessions the repository holds already are locked in the background, as later failed locks are.
        session_lock.request_lock_pass()
    edited = repository_records.normalize_repository_record(updated)
    edited["warnings"] = [
        *([narrowed] if narrowed else []),
        *edited.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
    ]
    if next_immutability is not None:
        edited["immutability_effect"] = object_lock._immutability_effect_report(
            record_id, previous=previous_immutability or {}, current=next_immutability
        )
    return edited


def verify_repository(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    failure = mount_if_managed(repository)
    narrowed = None
    if failure:
        result = {"status": "error", "checks": [{"name": "mounted", "status": "failed"}], "message": failure}
    else:
        narrowed = repository_checks.narrow_repository_folder(repository)
        result = repository_checks._repository_verification_result(repository)
    stored = common._json_clone(repository)
    stored["last_verify"] = repository_checks._verification_summary(result)
    if result.get("lock_sids"):
        stored["metadata"] = {**(stored.get("metadata") or {}), "lock_sids": result.pop("lock_sids")}
    persist_repository(stored)
    payload = repository_records.normalize_repository_record(stored)
    payload.update(result)
    if narrowed:
        payload["warnings"] = [narrowed, *(payload.get("warnings") or [])]
    if not failure and result.get("status") != "error" and is_abr_repository(stored):
        problem = repository_catalog.ensure_marker(stored)
        if problem:
            payload["warnings"] = [*(payload.get("warnings") or []), f"The repository marker could not be written: {problem}"]
    return payload


def rescan_repository(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    point_storage._ensure_share_mounted(repository)
    narrowed = repository_checks.narrow_repository_folder(repository)
    warnings = [narrowed] if narrowed else []
    reconciled = chain_retention.reconcile_repository_points(repository)
    updated = common._json_clone(repository)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["last_scan_at"] = utc_now()
    metadata["catalog"] = repository_records.repository_catalog_summary(record_id)
    updated["metadata"] = metadata
    updated["updated_at"] = metadata["last_scan_at"]
    persist_repository(updated)
    payload = repository_records.normalize_repository_record(updated)
    result = {
        "id": payload["id"],
        "name": payload["name"],
        "status": payload["status"],
        "last_scan_at": payload["last_scan_at"],
        "catalog": payload["catalog"],
        "restore_points": reconciled,
    }
    try:
        unknown = chain_import.sessions_not_in_catalog(repository)
    except ApiError as exc:
        LOGGER.warning("Could not list the sessions of repository %s: %s", repository.get("name"), exc.message)
        warnings.append(f"Backup sessions the catalog does not know were not counted. {exc.message}")
        unknown = []
    if unknown:
        _, where = chain_import._import_location(repository, "")
        result["sessions_not_in_catalog"] = len(unknown)
        result["import_hint"] = (
            f"{len(unknown)} backup session folder(s) under {where} are not in the catalog; "
            f'register them under their own IDs with: abr repo rebuild --name "{payload["name"]}", after a look at '
            "what it would do with --dry-run"
        )
    from python.srv.services import session_manifests

    # Manifests the repository did not take when their sessions ended are saved from the catalog's copies
    pending = session_manifests.save_pending_manifests(repository)
    if pending["saved"] or pending["failed"]:
        result["pending_manifests"] = pending
    migrated = session_manifests.migrate_legacy_manifests(repository)
    if migrated["saved"] or migrated["failed"]:
        result["migrated_manifests"] = migrated
    if warnings:
        result["warnings"] = warnings
    return result


def remove_repository_record(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    linked_jobs = repository_records._jobs_referencing_repository_id(record_id)
    if linked_jobs:
        raise api_error(409, "repository_in_use", "Repository cannot be removed while jobs still reference it", jobs=linked_jobs)
    ensure_repository_not_used_by_copies(repository)
    repo_points = [point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
    binned = [point for point in repo_points if deleted_backups.in_bin(point)]
    if binned and len(binned) == len(repo_points):
        raise api_error(
            409,
            "repository_has_backups",
            f"Repository cannot be removed while the recycle bin holds {len(binned)} of its restore point(s), whose data "
            f"is still in it until {min(str(point.get('purge_after') or '') for point in binned)}; delete their chains "
            "for good with abr backup delete first",
            restore_point_count=len(repo_points),
            backup_ids=sorted({str(point.get("chain_id") or "") for point in binned}),
        )
    if repo_points:
        raise api_error(409, "repository_has_backups", "Repository cannot be removed while backup chains still reference it", restore_point_count=len(repo_points))
    from python.srv.services import repository_mounts
    from python.srv.services.repository_shares import remove_repository_share

    repository_mounts.remove(repository)
    remove_repository_share(repository)
    delete_repository(record_id)
    return {"id": str(repository.get("id") or record_id), "removed": True}


def _resolve_vm_selection(
    inventory_id: str,
    vm_tokens: list[str],
    *,
    auto_discover: bool = False,
) -> tuple[list[str], list[str]]:
    vms = inventory_records._resolve_inventory_vm_records(inventory_id)
    if not vms and auto_discover:
        # Lazily discover VMs the first time names need resolving so callers do
        # not have to run an explicit `inventory rescan` between `inventory add`
        # and `job create`. rescan_inventory is idempotent (it replaces the
        # discovered resource set, so no duplicate entries) and raises a
        # meaningful 502 `inventory_rescan_failed` if discovery itself fails,
        # which surfaces a real error instead of the misleading
        # "no discovered VMs" message below. discover_inventory_vms is
        # serialised per-inventory, so it coalesces with any in-flight
        # background scan from `inventory add` rather than scanning twice.
        vms = discover_inventory_vms(inventory_id)
    if not vms:
        if auto_discover:
            message = "Inventory discovery returned no virtual machines."
        else:
            message = (
                "Inventory has no discovered VMs. After inventory add, run "
                "inventory rescan before using VM names in job create."
            )
        raise api_error(
            409,
            "inventory_not_scanned",
            message,
            inventory_id=inventory_id,
        )
    vm_ids = []
    vm_names = []
    for token in vm_tokens:
        lowered = token.lower()
        matches = [
            item
            for item in vms
            if str(item.get("external_id") or "") == token
            or str(item.get("name") or "").lower() == lowered
            or (
                isinstance(item.get("payload"), dict)
                and lowered in {
                    str(item["payload"].get(key) or "").lower()
                    for key in ("path", "inventory_path", "vm_path", "vmx_path")
                    if str(item["payload"].get(key) or "").strip()
                }
            )
        ]
        if not matches:
            raise api_error(404, "vm_not_found", "VM not found in inventory", inventory_id=inventory_id, vm=token)
        if len(matches) > 1:
            raise api_error(409, "ambiguous_vm", "Multiple VMs matched the provided selector", inventory_id=inventory_id, vm=token)
        vm_ids.append(str(matches[0].get("external_id")))
        vm_names.append(str(matches[0].get("name") or matches[0].get("external_id")))
    return vm_ids, vm_names


def _job_transport_view(job: dict[str, Any]) -> dict[str, Any]:
    if str(job.get("job_type") or "backup") == replication_service.REPLICATION_JOB_TYPE:
        settings = job.get("replication") if isinstance(job.get("replication"), dict) else {}
        target = HYPERVISORS.get(str(settings.get("target_inventory_id") or ""))
        if isinstance(target, dict) and inventory_type_from_record(target) == "vsphere":
            access = disk_transport.resolve_access(target)
            return {
                "transport": disk_transport.FROM_INVENTORY,
                "effective_transport": access["api"],
                "api_source": access["api_source"],
            }
        return {}
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    if not isinstance(inventory, dict) or inventory_type_from_record(inventory) != "vsphere":
        return {}
    access = disk_transport.resolve_access(inventory, job)
    return {
        "transport": disk_transport.job_transport(job) or disk_transport.FROM_INVENTORY,
        "effective_transport": access["api"],
        "api_source": access["api_source"],
    }


def job_to_dto(job: dict[str, Any]) -> dict[str, Any]:
    normalized = job_records.normalize_job_record(job)
    active_sessions = session_records._active_sessions_for_job(str(normalized["id"]))
    task_parameters = normalized.get("task_parameters") if isinstance(normalized.get("task_parameters"), dict) else {}
    compression_level = task_parameters.get("compression_level")
    if compression_level is None:
        compression_level = DEFAULT_COMPRESSION_LEVEL
    encryption_enabled = bool(task_parameters.get("encryption_enabled"))
    has_encryption_key = bool(str(task_parameters.get("encryption_key") or "").strip())
    encryption_keys = job_records._normalized_encryption_keys(task_parameters.get("encryption_keys"))
    current_key_id = task_parameters.get("encryption_key_id")
    task_parameters_view = mask_credential_fields(dict(task_parameters))
    if "encryption_keys" in task_parameters_view:
        task_parameters_view["encryption_keys"] = [
            {"key_id": entry["key_id"], "key": SECRET_MASK} for entry in encryption_keys
        ]
    return {
        "id": normalized["id"],
        "name": normalized["name"],
        "job_type": normalized["job_type"],
        "description": normalized.get("description") or None,
        "inventory": {
            "id": normalized.get("inventory_id") or None,
            "name": normalized.get("inventory_name") or None,
        },
        "storage_layout": str(normalized.get("storage_layout") or STORAGE_LAYOUT_BY_NAME),
        "vm_ids": list(normalized.get("vm_ids") or []),
        "vm_names": _job_vm_current_names(normalized) if len(normalized.get("vm_ids") or []) == len(normalized.get("vm_names") or []) else list(normalized.get("vm_names") or []),
        "vm_count": int(normalized.get("vm_count") or 0),
        "vms": [
            {"id": vm_id or None, "name": vm_name or None}
            for vm_id, vm_name in zip(normalized.get("vm_ids") or [], _job_vm_current_names(normalized))
        ],
        "repository": {
            "id": normalized.get("repo_id") or None,
            "name": normalized.get("repo_name") or None,
        },
        "source_job": (copy_job_view(normalized)["source_jobs"] or [None])[0] if normalized["job_type"] == "backup-copy" else None,
        "backup_copy": copy_job_view(normalized) if normalized["job_type"] == "backup-copy" else None,
        "retry": backup_retries.retry_view(normalized) if normalized["job_type"] == "backup" else None,
        "replication": replication_service.replication_view(normalized) if normalized["job_type"] == replication_service.REPLICATION_JOB_TYPE else None,
        "config_backup": config_backups.config_backup_view(normalized) if normalized["job_type"] == config_backups.JOB_TYPE else None,
        "schedule": schedules._schedule_dto(normalized.get("schedule")),
        "schedule_summary": normalized.get("schedule_summary"),
        "enabled": bool(normalized.get("enabled")),
        "schedule_state": normalized.get("schedule_state"),
        "retention_days": normalized.get("retention_days"),
        "retention_min_fulls": normalized.get("retention_min_fulls"),
        "gfs": normalized.get("gfs"),
        "active_full_days": normalized.get("active_full_days"),
        "synthetic_full_days": normalized.get("synthetic_full_days"),
        "active_full_schedule": schedules._schedule_dto(normalized.get("active_full_schedule")),
        "synthetic_full_schedule": schedules._schedule_dto(normalized.get("synthetic_full_schedule")),
        "active_full_next_run_at": normalized.get("active_full_next_run_at"),
        "synthetic_full_next_run_at": normalized.get("synthetic_full_next_run_at"),
        **job_records.verify_schedule_view(normalized),
        "compression_level": compression_level,
        "on_quiesce_failure": str(task_parameters.get("on_quiesce_failure") or default_quiesce_failure(normalized)),
        **_job_transport_view(normalized),
        "encryption": {
            "enabled": encryption_enabled,
            "key_set": has_encryption_key,
            "key_id": current_key_id,
            "key_ids": [entry["key_id"] for entry in encryption_keys],
            "key_count": len(encryption_keys),
        },
        "task_parameters": task_parameters_view,
        "backup_options": task_parameters_view,
        "effective_execution_policy": job_records.job_effective_policy(normalized),
        "status": normalized.get("status"),
        "created_at": normalized.get("created_at"),
        "updated_at": normalized.get("updated_at"),
        "next_run_at": job_records._earliest_next_run(normalized),
        "next_incremental_run_at": normalized.get("next_incremental_run_at"),
        "last_run_at": normalized.get("last_run_at"),
        "clock_anomalies": job_clock_anomalies(normalized),
        "vm_reassignments": _job_vm_reassignments(normalized),
        "last_session_id": normalized.get("last_session_id"),
        "last_run": job_run_summary(normalized),
        "active_sessions": active_sessions,
        "active_session_count": len(active_sessions),
        "can_delete": not active_sessions,
        "delete_disabled_reason": "Job has queued or running sessions" if active_sessions else None,
    }


RUN_RESULTS_WORST_FIRST = ("running", "failed", "stopped", "warning", "success")


def _session_run_result(task: dict[str, Any]) -> str:
    state = common._session_state(task)
    if state == "failed":
        return "failed"
    if state in {"stopped", "canceled"}:
        return "stopped"
    if state == "completed":
        return "warning" if task.get("warnings") else "success"
    return "running"


def _worse(first: str, second: str) -> str:
    return min(first, second, key=RUN_RESULTS_WORST_FIRST.index)


def job_run_summary(job: dict[str, Any]) -> dict[str, Any] | None:
    run = job.get("last_run")
    if not isinstance(run, dict) or not run.get("id"):
        return None
    vms: dict[str, dict[str, Any]] = {}
    finished: list[str] = []
    for session_id in run.get("session_ids") or []:
        task = TASKS.get(str(session_id))
        if not isinstance(task, dict) or task.get("retried_by"):
            continue
        session = session_records.session_to_dto(task, include_logs=False)
        result = "running" if backup_retries.retry_pending(task) else _session_run_result(task)
        vm_key = str(task.get("resource_external_id") or session_id)
        entry = vms.setdefault(
            vm_key,
            {"vm_id": session.get("vm_id"), "vm_name": session.get("vm_name"), "result": result, "session_ids": [], "message": None},
        )
        entry["session_ids"].append(str(session_id))
        entry["result"] = _worse(entry["result"], result)
        if result in {"failed", "stopped"} and not entry["message"]:
            errors = session.get("errors") or []
            entry["message"] = session.get("message") or (errors[0].get("message") if errors and isinstance(errors[0], dict) else None)
        if session.get("finished_at"):
            finished.append(str(session["finished_at"]))
    if not vms and run.get("error"):
        return {
            "id": run["id"],
            "trigger": run.get("trigger"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("started_at"),
            "result": "failed",
            "message": run["error"],
            "vm_count": 0,
            "succeeded": 0,
            **{name: 0 for name in ("warning", "failed", "stopped", "running")},
            "vms": [],
        }
    if not vms:
        return None
    counts = {name: sum(1 for vm in vms.values() if vm["result"] == name) for name in RUN_RESULTS_WORST_FIRST}
    result = "success"
    for vm in vms.values():
        result = _worse(result, vm["result"])
    return {
        "id": run["id"],
        "trigger": run.get("trigger"),
        "started_at": run.get("started_at"),
        "finished_at": max(finished) if result != "running" and finished else None,
        "result": result,
        "vm_count": len(vms),
        "succeeded": counts["success"] + counts["warning"],
        **{name: counts[name] for name in ("warning", "failed", "stopped", "running")},
        "vms": list(vms.values()),
    }


def job_clock_anomalies(job: dict[str, Any]) -> list[dict[str, Any]]:
    now = server_time._now_utc()
    anomalies: list[dict[str, Any]] = []
    raw_last_run = str(job.get("last_run_at") or "")
    try:
        last_run = server_time._parse_dt(raw_last_run) if raw_last_run else None
    except ValueError:
        last_run = None
    if last_run is not None and last_run - now > CLOCK_SKEW_TOLERANCE:
        anomalies.append(
            {
                "kind": "last_run_ahead_of_server_clock",
                "last_run_at": raw_last_run,
                "server_time": now.isoformat(),
                "message": (
                    f"The last run is dated {raw_last_run}, ahead of this server's time ({now.isoformat()}). "
                    "It was recorded while this server's clock was ahead, so the job shows a last run later "
                    "than its next run until the clock reaches that date. Check the clock on this server."
                ),
            }
        )
    return anomalies


def list_jobs() -> list[dict[str, Any]]:
    return [job_to_dto(job) for job in job_records.normalized_job_records()]


def _vm_state_warnings(inventory_id: str, vm_ids: list[str]) -> list[str]:
    from python.srv.plugins.vcenter.vcenter import vm_state_problem

    resources = RESOURCES_BY_HV.get(str(inventory_id)) or {}
    warnings = []
    for vm_id in vm_ids:
        resource = resources.get(("virtual_machine", str(vm_id))) or {}
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        problem = vm_state_problem(str(resource.get("name") or vm_id), payload.get("connection_state"))
        if problem:
            warnings.append(f"{problem}. Until then its backups fail")
    return warnings


def create_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    vm_tokens = payload.get("vms")
    repo_name = payload.get("repo")
    repo_id = payload.get("repo_id")
    inventory_name = payload.get("inventory")
    inventory_id = payload.get("inventory_id")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = job_records._validate_retention_days(payload["retention_days"]) if "retention_days" in payload else 14
    retention_min_fulls = (
        job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = job_records._validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = job_records._coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else None)
    active_full_days = schedules._normalize_day_list(payload.get("active_full_days") or common._split_csv(payload.get("active_full_days_csv")))
    synthetic_full_days = schedules._normalize_day_list(payload.get("synthetic_full_days") or common._split_csv(payload.get("synthetic_full_days_csv")))
    active_full_schedule = job_records._daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = job_records._daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not job_records._schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not job_records._schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = job_records._execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        job_records._requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = job_records._execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        job_records._requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else payload.get("backup_options")
    if task_parameters is None:
        task_parameters = {}
    common._ensure(isinstance(task_parameters, dict), 422, "invalid_job", "task_parameters must be an object")
    job_records._ensure_encryption_key_strength(task_parameters)
    task_parameters = job_records._validate_task_parameters(task_parameters)
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    job_records._ensure_full_backup_schedule(
        {
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    common._ensure(bool(vm_tokens), 422, "invalid_job", "Backup jobs require at least one VM")
    common._ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    repository = repository_records.resolve_repository(name=repo_name, record_id=repo_id) if (repo_name or repo_id) else repository_records._default_repository_for_job()
    tokens = vm_tokens if isinstance(vm_tokens, list) else common._split_csv(str(vm_tokens))
    if inventory_name or inventory_id:
        inventory = inventory_records.resolve_inventory(name=inventory_name, record_id=inventory_id)
    else:
        candidate_inventories = []
        for item in inventory_records.list_inventory_records():
            try:
                _resolve_vm_selection(str(item["id"]), tokens)
                candidate_inventories.append(item)
            except ApiError:
                continue
        common._ensure(
            len(candidate_inventories) == 1,
            422 if not candidate_inventories else 409,
            "inventory_required" if not candidate_inventories else "ambiguous_inventory",
            "Job create requires --inventory/--inventory-id unless VM names resolve uniquely to one inventory",
            vm_tokens=tokens,
        )
        inventory = candidate_inventories[0]
    _ensure_hosts_reach_repository(inventory["id"], repository)
    vm_ids, vm_names = _resolve_vm_selection(str(inventory["id"]), tokens, auto_discover=True)
    job_records._ensure_unique_vms(vm_ids, vm_names)
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup",
        "inventory_id": inventory["id"],
        "inventory_name": inventory["name"],
        "vm_ids": vm_ids,
        "vm_names": vm_names,
        "repo_id": repository["id"],
        "repo_name": repository["name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": job_records._execution_schedule_next_run(active_full_schedule) if base_is_enabled else None,
        "synthetic_full_next_run_at": job_records._execution_schedule_next_run(synthetic_full_schedule) if base_is_enabled else None,
        **job_records.verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    _ensure_job_transport(job)
    _ensure_job_guest_consistency(job, task_parameters)
    job["retry_count"], job["retry_interval_minutes"] = backup_retries.settings_from_request(payload, {}, creating=True)
    created = job_to_dto(job_records._persist_canonical_job(job))
    warnings = _vm_state_warnings(str(inventory["id"]), vm_ids)
    return {**created, "warnings": warnings} if warnings else created


def create_backup_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = job_records._validate_retention_days(payload["retention_days"]) if payload.get("retention_days") is not None else 14
    retention_min_fulls = (
        job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = job_records._validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = job_records._coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else payload.get("gfs_enabled"))
    active_full_days = schedules._normalize_day_list(payload.get("active_full_days") or ())
    synthetic_full_days = schedules._normalize_day_list(payload.get("synthetic_full_days") or ())
    active_full_schedule = job_records._daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = job_records._daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not job_records._schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not job_records._schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = job_records._execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        job_records._requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = job_records._execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        job_records._requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else {}
    job_records._ensure_encryption_key_strength(task_parameters)
    task_parameters = job_records._validate_task_parameters(task_parameters)
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    job_records._ensure_full_backup_schedule(
        {
            "job_type": "backup-copy",
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup-copy",
        "inventory_id": "",
        "inventory_name": "",
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": job_records._execution_schedule_next_run(active_full_schedule) if job_enabled else None,
        "synthetic_full_next_run_at": job_records._execution_schedule_next_run(synthetic_full_schedule) if job_enabled else None,
        **job_records.verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    apply_copy_settings(job, payload, creating=True)
    return job_to_dto(job_records._persist_canonical_job(job))


def create_replication_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": replication_service.REPLICATION_JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
        "replica": {},
        "run_pending": False,
    }
    replication_service.apply_replication_settings(job, payload, creating=True)
    return job_to_dto(job_records._persist_canonical_job(job))


def create_config_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    """A job that exports the catalog into the root of its repositories on its schedule, keeping two copies."""
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    schedule_runs = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else schedule_runs
    description = str(payload.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": config_backups.JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and schedule_runs else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    config_backups.apply_config_backup_settings(job, payload, creating=True)
    return job_to_dto(job_records._persist_canonical_job(job))


def create_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    source_job = job_records.resolve_job(
        name=payload.get("source") or payload.get("source_job"),
        record_id=payload.get("source_id") or payload.get("source_job_id"),
    )
    common._ensure(
        not config_backups.is_config_backup_job(source_job),
        422,
        "invalid_job",
        f"{source_job.get('name')} is a config-backup job, which is not copied: create another with "
        "abr job create-config-backup",
    )
    repository_selector_name = payload.get("repo") or payload.get("repository")
    repository_selector_id = payload.get("repo_id") or payload.get("repository_id")
    repository = repository_records.resolve_repository(name=repository_selector_name, record_id=repository_selector_id) if (repository_selector_name or repository_selector_id) else None
    raw_schedule = payload.get("schedule")
    schedule = job_records._schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else common._json_clone(source_job.get("schedule"))
    enabled_override = payload.get("enabled")
    if isinstance(schedule, dict) and enabled_override is not None:
        schedule["enabled"] = bool(enabled_override)
    job_enabled = bool(enabled_override) if enabled_override is not None else (
        bool(schedule.get("enabled", True)) if isinstance(schedule, dict) else True
    )
    if "retention_days" in payload:
        retention_days = job_records._validate_retention_days(payload["retention_days"])
    else:
        raw_retention_days = source_job.get("retention_days")
        retention_days = int(raw_retention_days) if raw_retention_days is not None else 14
    if payload.get("retention_min_fulls") is not None:
        retention_min_fulls = job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
    else:
        retention_min_fulls = job_records.stored_retention_min_fulls(source_job)
    description = str(payload.get("description") or source_job.get("description") or "").strip()
    common._ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    common._ensure_ascii_name(name, field="Job name", code="invalid_job")
    common._ensure_description_text(description, field="Job description", code="invalid_job")
    common._ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    common._ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    source_gfs = source_job.get("gfs") if isinstance(source_job.get("gfs"), dict) else {"weekly": 0, "monthly": 0, "yearly": 0, "enabled": True}
    source_task_parameters = source_job.get("task_parameters") if isinstance(source_job.get("task_parameters"), dict) else {}
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": source_job["job_type"],
        "inventory_id": source_job["inventory_id"],
        "inventory_name": source_job["inventory_name"],
        "vm_ids": list(source_job.get("vm_ids") or []),
        "vm_names": list(source_job.get("vm_names") or []),
        "source_job_id": source_job.get("source_job_id") or (source_job["id"] if source_job["job_type"] == "backup-copy" else ""),
        "source_job_name": source_job.get("source_job_name") or (source_job["name"] if source_job["job_type"] == "backup-copy" else ""),
        "repo_id": repository["id"] if repository is not None else source_job["repo_id"],
        "repo_name": repository["name"] if repository is not None else source_job["repo_name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": {
            "weekly": int(source_gfs.get("weekly") or 0),
            "monthly": int(source_gfs.get("monthly") or 0),
            "yearly": int(source_gfs.get("yearly") or 0),
            "enabled": job_records._coerce_gfs_enabled(source_gfs.get("enabled")),
        },
        "active_full_days": list(source_job.get("active_full_days") or []),
        "synthetic_full_days": list(source_job.get("synthetic_full_days") or []),
        "active_full_schedule": common._json_clone(source_job.get("active_full_schedule")),
        "synthetic_full_schedule": common._json_clone(source_job.get("synthetic_full_schedule")),
        "verify_schedule": common._json_clone(source_job.get("verify_schedule")),
        "verify_whole_chain_every": int(source_job.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY),
        **job_records.verify_settings_from_request(payload, source_job, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(source_task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedules.schedule_next_run(schedule, after=server_time._parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    if not job["source_job_id"]:
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
    if source_job["job_type"] == "backup-copy":
        for key in (
            "copy_mode",
            "source_job_ids",
            "source_job_names",
            "source_repository_ids",
            "source_repository_names",
            "run_after_job_id",
            "run_after_job_name",
            "retry_count",
            "retry_interval_minutes",
        ):
            job[key] = common._json_clone(source_job.get(key))
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
        apply_copy_settings(job, {"repo_id": job["repo_id"]}, creating=False)
    return job_to_dto(job_records._persist_canonical_job(job))


def _retune_weekly_schedule(schedule: Any, days: list[str]) -> dict[str, Any] | None:
    if not isinstance(schedule, dict) or str(schedule.get("kind") or "") != "weekly":
        return schedule
    if not days:
        return None
    return dict(schedule, weekdays=list(days))


def _touches_full_backup_policy(payload: dict[str, Any]) -> bool:
    if payload.get("retention_days") is not None:
        return True
    for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key in payload:
            return True
        if payload.get(days_key) is not None:
            return True
        if payload.get(job_records._execution_schedule_state_key(schedule_key)) is not None:
            return True
    return False


def _base_schedule_is_enabled(job: dict[str, Any]) -> bool:
    schedule = job.get("schedule")
    return isinstance(schedule, dict) and bool(schedule.get("enabled", True))


def edit_job_record(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    current = job_records.resolve_job(record_id=job_id)
    updated = common._json_clone(current)
    was_enabled = job_records._job_is_enabled(updated)
    changed = False
    if "enabled" in payload and payload["enabled"] is not None:
        runs = bool(payload["enabled"])
        updated["enabled"] = runs
        changed = True
        if payload.get("schedule") is None and job_records._schedule_runs(updated.get("schedule")) not in (None, runs):
            updated["schedule"] = dict(updated["schedule"], enabled=runs)
            updated["next_incremental_run_at"] = job_records._execution_schedule_next_run(updated["schedule"])
    if payload.get("name"):
        new_name = str(payload["name"])
        common._ensure(bool(new_name.strip()), 422, "invalid_job", "Job name must not be empty")
        common._ensure_ascii_name(new_name, field="Job name", code="invalid_job")
        for existing_id, existing in catalog_entries(JOBS):
            if existing_id == job_id:
                continue
            if str(existing.get("name") or "").lower() == new_name.lower():
                raise api_error(409, "job_name_exists", "Job name already exists", name=new_name)
        updated["name"] = new_name
        changed = True
    if "schedule" in payload and payload["schedule"] is None:
        updated["schedule"] = None
        updated["schedule_summary"] = None
        updated["next_incremental_run_at"] = None
        changed = True
    if "schedule" in payload and payload["schedule"] is not None:
        previously_ran = job_records._schedule_runs(updated.get("schedule"))
        updated["schedule"] = job_records._schedule_from_request(payload["schedule"])
        updated["next_incremental_run_at"] = schedules.schedule_next_run(updated["schedule"], after=server_time._now_utc()).isoformat() if bool(updated["schedule"].get("enabled", True)) else None
        if "enabled" not in payload and job_records._schedule_runs(updated["schedule"]) != previously_ran:
            updated["enabled"] = bool(updated["schedule"].get("enabled", True))
        changed = True
    if "retention_days" in payload and payload["retention_days"] is not None:
        updated["retention_days"] = job_records._validate_retention_days(payload["retention_days"])
        changed = True
    if payload.get("retention_min_fulls") is not None:
        updated["retention_min_fulls"] = job_records._validate_retention_min_fulls(payload["retention_min_fulls"])
        changed = True
    gfs_enabled_given = payload.get("gfs_enabled") is not None
    if gfs_enabled_given or any(key in payload for key in ("gfs_weekly", "gfs_monthly", "gfs_yearly")):
        current_gfs = updated.get("gfs") if isinstance(updated.get("gfs"), dict) else {}
        new_gfs = job_records._validate_gfs_counts(
            {
                "weekly": payload.get("gfs_weekly", current_gfs.get("weekly", 0)),
                "monthly": payload.get("gfs_monthly", current_gfs.get("monthly", 0)),
                "yearly": payload.get("gfs_yearly", current_gfs.get("yearly", 0)),
            }
        )
        # `gfs_enabled` toggles protection on/off independently of the counts
        # above — omit it to leave the job's current enabled state untouched.
        new_gfs["enabled"] = bool(payload["gfs_enabled"]) if gfs_enabled_given else job_records._coerce_gfs_enabled(current_gfs.get("enabled"))
        updated["gfs"] = new_gfs
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key not in payload:
            continue
        schedule_value = job_records._daily_schedule_from_request(payload[schedule_key], schedule_key)
        updated[schedule_key] = schedule_value
        updated[next_run_key] = job_records._execution_schedule_next_run(schedule_value)
        updated[days_key] = job_records._schedule_weekdays(schedule_value)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if days_key not in payload or payload[days_key] is None:
            continue
        days = schedules._normalize_day_list(payload[days_key])
        updated[days_key] = days
        retuned = _retune_weekly_schedule(updated.get(schedule_key), days)
        if retuned != updated.get(schedule_key):
            updated[schedule_key] = retuned
            updated[next_run_key] = job_records._execution_schedule_next_run(retuned)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        state = job_records._requested_execution_schedule_state(payload, schedule_key)
        if state is None:
            continue
        schedule_value = job_records._execution_schedule_with_state(
            schedule_key,
            updated.get(schedule_key),
            state,
            updated.get(days_key),
            updated.get("schedule"),
            updated.get("created_at"),
        )
        changed = True
        if schedule_value == updated.get(schedule_key):
            continue
        updated[schedule_key] = schedule_value
        updated[next_run_key] = job_records._execution_schedule_next_run(schedule_value)
    if "description" in payload:
        description = str(payload.get("description") or "").strip()
        common._ensure_description_text(description, field="Job description", code="invalid_job")
        updated["description"] = description
        changed = True
    if updated["job_type"] == config_backups.JOB_TYPE:
        foreign = sorted(
            key
            for key, value in payload.items()
            if value is not None and key not in config_backups.EDITABLE_FIELDS
        )
        common._ensure(
            not foreign,
            422,
            "invalid_job",
            f"{', '.join(foreign)} do not apply to config-backup job {updated.get('name')}: it takes a schedule, "
            "its repositories and its password",
        )
        changed = config_backups.apply_config_backup_settings(updated, payload, creating=False) or changed
        with CATALOG_LOCK:
            return _finish_job_edit(updated, payload, changed, was_enabled)
    if any(key in payload and (key == "verify_schedule" or payload[key] is not None) for key in VERIFY_SETTING_KEYS):
        common._ensure(
            updated["job_type"] in BACKUP_KEEPING_JOB_TYPES,
            422,
            "invalid_job",
            f"A verify schedule applies to backup and backup copy jobs, and {updated.get('name')} is a replication job",
        )
        updated.update(job_records.verify_settings_from_request(payload, updated, job_enabled=job_records._job_is_enabled(updated)))
        changed = True
    if "task_parameters" in payload and payload["task_parameters"] is not None:
        common._ensure(isinstance(payload["task_parameters"], dict), 422, "invalid_job", "task_parameters must be an object")
        stored_parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
        job_records._ensure_encryption_key_strength(payload["task_parameters"], job_records._known_encryption_keys(stored_parameters))
        merged = job_records._merge_task_parameters(stored_parameters, payload["task_parameters"])
        updated["task_parameters"] = job_records._validate_task_parameters(merged, previous=stored_parameters)
        changed = True
    retries = ("retry_count", "retry_interval_minutes")
    if updated["job_type"] == "backup" and any(payload.get(key) is not None for key in retries):
        updated["retry_count"], updated["retry_interval_minutes"] = backup_retries.settings_from_request(payload, current, creating=False)
        changed = True
    copy_only = [
        key for key in COPY_JOB_FIELDS if payload.get(key) is not None and not (updated["job_type"] == "backup" and key in retries)
    ]
    common._ensure(
        updated["job_type"] == "backup-copy" or not copy_only,
        422,
        "invalid_job",
        f"{', '.join(copy_only)} apply to backup copy jobs only, and {updated.get('name')} is a "
        f"{'replication' if updated['job_type'] == replication_service.REPLICATION_JOB_TYPE else 'backup'} job",
    )
    replication_only = [
        key for key in replication_service.SETTING_KEYS if key not in COPY_SHARED_KEYS and payload.get(key) is not None
    ]
    common._ensure(
        updated["job_type"] == replication_service.REPLICATION_JOB_TYPE or not replication_only,
        422,
        "invalid_job",
        f"{', '.join(replication_only)} apply to replication jobs only, and {updated.get('name')} is a "
        f"{'backup copy' if updated['job_type'] == 'backup-copy' else 'backup'} job",
    )
    if updated["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        changed = replication_service.apply_replication_settings(updated, payload, creating=False) or changed
        with CATALOG_LOCK:
            replication_service.keep_run_state(updated)
            return _finish_job_edit(updated, payload, changed, was_enabled)
    backup_only = [key for key in ("inventory", "inventory_id") if payload.get(key) is not None]
    common._ensure(
        updated["job_type"] == "backup" or not backup_only,
        422,
        "invalid_job",
        f"{', '.join(backup_only)} apply to backup jobs only: backup copy job {updated.get('name')} reads the VMs of its sources",
    )
    vm_warnings: list[str] = []
    if updated["job_type"] == "backup":
        if "repo" in payload or "repo_id" in payload:
            repository = repository_records.resolve_repository(name=payload.get("repo"), record_id=payload.get("repo_id"))
            updated["repo_id"] = repository["id"]
            updated["repo_name"] = repository["name"]
            changed = True
        if "inventory" in payload or "inventory_id" in payload:
            inventory = inventory_records.resolve_inventory(name=payload.get("inventory"), record_id=payload.get("inventory_id"))
            updated["inventory_id"] = inventory["id"]
            updated["inventory_name"] = inventory["name"]
            changed = True
        if "vms" in payload and payload["vms"] is not None:
            tokens = payload["vms"] if isinstance(payload["vms"], list) else common._split_csv(str(payload["vms"]))
            vm_ids, vm_names = _resolve_vm_selection(str(updated["inventory_id"]), tokens, auto_discover=True)
            job_records._ensure_unique_vms(vm_ids, vm_names)
            replication_service.ensure_source_job_free(
                current,
                removed_vm_ids=[str(vm_id) for vm_id in current.get("vm_ids") or [] if str(vm_id) not in vm_ids],
            )
            updated["vm_ids"] = vm_ids
            updated["vm_names"] = vm_names
            updated["vm_reassignments"] = []
            vm_warnings = _vm_state_warnings(str(updated["inventory_id"]), vm_ids)
            changed = True
        if any(key in payload for key in ("repo", "repo_id", "inventory", "inventory_id")):
            _ensure_hosts_reach_repository(updated["inventory_id"], repository_records.resolve_repository(record_id=updated["repo_id"]))
    else:
        changed = apply_copy_settings(updated, payload, creating=False) or changed
    if _touches_full_backup_policy(payload):
        job_records._ensure_full_backup_schedule(updated)
    _ensure_job_guest_consistency(updated, payload.get("task_parameters"), current.get("task_parameters"))
    edited = _finish_job_edit(updated, payload, changed, was_enabled)
    return {**edited, "warnings": vm_warnings} if vm_warnings else edited


def _ensure_job_transport(job: dict[str, Any]) -> None:
    override = disk_transport.job_transport(job)
    if override is None:
        return
    common._ensure(
        str(job.get("job_type") or "backup") == "backup",
        422,
        "invalid_job",
        f"transport applies to backup jobs; {job.get('name')} uses the transport of its target inventory",
    )
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    common._ensure(
        isinstance(inventory, dict) and inventory_type_from_record(inventory) == "vsphere",
        422,
        "invalid_job",
        f"transport applies to jobs of a vSphere inventory, and {job.get('inventory_name')} is not one",
    )
    access = disk_transport.resolve_access(inventory, job)
    library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
    problem = disk_transport.transport_problem(override, library=library)
    common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=override)


def _ensure_job_guest_consistency(job: dict[str, Any], requested: Any, stored: dict[str, Any] | None = None) -> None:
    asked = requested.get("hyperv_consistency") if isinstance(requested, dict) else None
    if asked is None or _inventory_is_hyperv(job.get("inventory_id")):
        return
    kept = (stored or {}).get("hyperv_consistency")
    if kept is not None and str(asked).strip().lower() == str(kept).strip().lower():
        return
    common._ensure(
        False,
        422,
        "invalid_job",
        f"guest consistency applies to jobs of a Hyper-V inventory, and {job.get('inventory_name') or job.get('name')} is not one",
    )


def _confirm_recovered_job(updated: dict[str, Any], payload: dict[str, Any], was_enabled: bool) -> None:
    """Enabling a job recreated from the manifests confirms its settings, once it has what a run needs."""
    if not job_records.recovered_job_unconfirmed(updated):
        return
    recovered = dict(updated["recovered"])
    if payload.get("retention_days") is not None:
        recovered["retention_set"] = True
    updated["recovered"] = recovered
    if was_enabled or not job_records._job_is_enabled(updated):
        return
    name = updated.get("name")
    inventory = HYPERVISORS.get(str(updated.get("inventory_id") or ""))
    common._ensure(
        isinstance(inventory, dict) and str(inventory.get("status") or "") != "placeholder",
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {job_records._recovered_from(updated)}, and its inventory is not complete: give the "
        "inventory its address and credentials with abr inventory edit first",
        inventory_id=updated.get("inventory_id"),
    )
    common._ensure(
        bool(recovered.get("retention_set")),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated from the manifests of its sessions, so its retention is a default: give it with "
        "--retention-days when enabling it, so that retention keeps what it should",
    )
    parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
    common._ensure(
        not parameters.get("encryption_enabled") or bool(str(parameters.get("encryption_key") or "").strip()),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {job_records._recovered_from(updated)} and encrypts its backups: give it its current "
        "encryption key first",
    )
    recovered["confirmed"] = True
    recovered["confirmed_at"] = utc_now()
    updated["recovered"] = recovered


def _finish_job_edit(updated: dict[str, Any], payload: dict[str, Any], changed: bool, was_enabled: bool) -> dict[str, Any]:
    common._ensure(changed, 422, "invalid_job", "job edit requires at least one editable option")
    _confirm_recovered_job(updated, payload, was_enabled)
    if "vsphere_transport" in (payload.get("task_parameters") or {}) or payload.get("inventory") or payload.get("inventory_id"):
        _ensure_job_transport(updated)
    updated["updated_at"] = utc_now()
    if updated.get("schedule"):
        updated["schedule_summary"] = schedules._render_schedule_summary(updated["schedule"])
        if not bool(updated["schedule"].get("enabled", True)):
            updated["next_incremental_run_at"] = None
    else:
        updated["next_incremental_run_at"] = None
    is_enabled = job_records._job_is_enabled(updated)
    if not is_enabled:
        updated["next_incremental_run_at"] = None
    if not is_enabled:
        updated["status"] = "disabled"
    elif job_records._job_has_a_schedule(updated):
        updated["status"] = "active"
    else:
        updated["status"] = "planned"
    if was_enabled and not is_enabled:
        for _schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = None
        updated["verify_next_run_at"] = None
    elif is_enabled and not was_enabled:
        for schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = job_records._execution_schedule_next_run(updated.get(schedule_key))
        updated["next_incremental_run_at"] = job_records._execution_schedule_next_run(updated.get("schedule"))
        updated["verify_next_run_at"] = job_records._execution_schedule_next_run(updated.get("verify_schedule"))
    return job_to_dto(job_records._persist_canonical_job(updated))


def delete_job_record(job_id: str, *, delete_replica: bool = False) -> dict[str, Any]:
    job = common._find_by_id(catalog_records(JOBS), job_id, label="Job")
    is_replication = str(job.get("job_type") or "") == replication_service.REPLICATION_JOB_TYPE
    common._ensure(
        is_replication or not delete_replica,
        422,
        "invalid_job",
        f"--delete-replica applies to replication jobs only, and {job.get('name')} is not one",
    )
    # The same sessions the job's active_session_count counts, so the console's
    # disabled Delete and this refusal agree (a "pending" task is queued too).
    active = session_records._active_sessions_for_job(str(job.get("id") or job_id))
    if active:
        raise api_error(
            409,
            "job_has_active_sessions",
            "Job cannot be deleted while sessions are queued or running",
            session_id=active[0]["id"],
        )
    if str(job.get("job_type") or "backup") == "backup":
        replication_service.ensure_source_job_free(job)
    ensure_job_not_used_by_copies(job)
    removed = replication_service.delete_replica(job_records.normalize_job_record(job)) if delete_replica else None
    session_records._keep_job_name_on_sessions(job)
    delete_job(job_id)
    result: dict[str, Any] = {"id": str(job.get("id") or job_id), "deleted": True}
    if removed is not None:
        result.update(removed)
        name = removed["replica_vm_name"]
        if removed["replica_deleted"]:
            result["message"] = f"Deleted the job and its replica {name}"
        elif name:
            result["message"] = f"Deleted the job; its replica {name} was not on the target any more"
        else:
            result["message"] = "Deleted the job; it had not created a replica yet"
        if removed.get("kept_vms"):
            result["message"] += (
                f". Kept {', '.join(removed['kept_vms'])}: it carries this job's mark but is a copy of the finished "
                "replica or is powered on, so it is not removed"
            )
        if removed["files_left"]:
            result["message"] += f". Could not delete {', '.join(removed['files_left'])}; remove them by hand"
    return result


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
    job = job_records.resolve_job(record_id=job_id)
    vm_id = str(task.get("resource_external_id") or "")
    has_point = point_records._latest_successful_point(job_id, vm_id, str(job.get("repo_id") or "") or None) is not None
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
        execution_type, execution_reason = "ActiveFull", "FirstRun"
    else:
        execution_type, execution_reason = queued_type, queued_reason
    damaged = point_records.damaged_chain_points(job_id, vm_id, str(job.get("repo_id") or "") or None)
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
                persist_task(task)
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
            persist_task(task)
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
            f"Runs as {execution_type} ({execution_reason}), decided when it started: it was queued as "
            f"{queued_type} ({queued_reason}), and the backup chain has changed since"
        ),
        component="session",
    )
    persist_task(task)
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
        job = job_records.resolve_job(record_id=job_id)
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
    persist_task(task)
    return task


def _inventory_host_records(inventory_id: str) -> list[dict[str, Any]]:
    hosts = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") == "host":
            hosts.append(resource)
    hosts.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return hosts


def _host_selector_aliases(value: Any) -> set[str]:
    raw = str(value or "").strip()
    if not raw:
        return set()
    aliases = {raw.lower()}
    candidate = raw if "://" in raw else f"//{raw}"
    parsed = urlparse(candidate)
    if parsed.hostname:
        aliases.add(str(parsed.hostname).lower())
    return aliases


def _inventory_label(inventory_id: Any) -> str:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return str((record or {}).get("name") or inventory_id or "")


def _inventory_selector_aliases(inventory_id: str) -> set[str]:
    record = HYPERVISORS.get(inventory_id, {})
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    aliases: set[str] = set()
    for value in (
        record.get("address"),
        record.get("endpoint"),
        metadata.get("host"),
    ):
        aliases.update(_host_selector_aliases(value))
    return aliases


def _resolve_host(inventory_id: str, identifier: str) -> dict[str, Any]:
    lowered = identifier.lower()
    host_records = _inventory_host_records(inventory_id)
    matches = []
    for resource in host_records:
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        resource_aliases = {
            str(resource.get("external_id") or "").lower(),
            str(resource.get("name") or "").lower(),
        }
        resource_aliases.update(_host_selector_aliases(payload.get("management_ip")))
        resource_aliases.update(_host_selector_aliases(payload.get("address")))
        if lowered in resource_aliases:
            matches.append(resource)
    if not matches:
        inventory_aliases = _inventory_selector_aliases(inventory_id)
        if lowered in inventory_aliases:
            if len(host_records) == 1:
                return host_records[0]
            if len(host_records) > 1:
                raise api_error(
                    409,
                    "ambiguous_host",
                    "Target host matched the inventory endpoint, but the inventory contains multiple hosts. Use the discovered host name.",
                    inventory_id=inventory_id,
                    host=identifier,
                    available_hosts=[str(resource.get("name") or "") for resource in host_records],
                )
        raise api_error(404, "host_not_found", f"Target host not found in inventory {_inventory_label(inventory_id)}: {identifier}", inventory_id=inventory_id, host=identifier)
    if len(matches) > 1:
        raise api_error(409, "ambiguous_host", "Multiple hosts matched the provided selector", inventory_id=inventory_id, host=identifier)
    return matches[0]


def _validate_datastore_on_host(host: dict[str, Any], datastore: str) -> None:
    payload = host.get("payload") if isinstance(host.get("payload"), dict) else {}
    datastores = payload.get("datastores") if isinstance(payload.get("datastores"), list) else []
    lowered = datastore.lower()
    if not any(str(item).lower() == lowered for item in datastores):
        raise api_error(404, "datastore_not_found", "Target datastore is not available on the selected host", host=host.get("name"), datastore=datastore)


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


def _load_restore_manifest_record(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    try:
        return session_manifests.restore_manifest(point)
    except session_manifests.ManifestNotFound:
        LOGGER.debug("No manifest of restore point %s is found; falling back to discovered metadata", point.get("id"))
    except session_manifests.ManifestUnreadable as exc:
        LOGGER.warning("Unable to load the restore manifest of point %s: %s", point.get("id"), exc)
    return {}


def _inventory_resources_by_type(inventory_id: str, resource_type: str) -> list[dict[str, Any]]:
    resources = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") == resource_type:
            resources.append(resource)
    resources.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return resources


def _find_inventory_resource(
    inventory_id: str,
    resource_type: str,
    *,
    external_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any] | None:
    external_selector = str(external_id or "").strip()
    name_selector = str(name or "").strip().lower()
    for resource in _inventory_resources_by_type(inventory_id, resource_type):
        if external_selector and str(resource.get("external_id") or "") == external_selector:
            return resource
        if name_selector and str(resource.get("name") or "").strip().lower() == name_selector:
            return resource
    return None


def _source_disk_id(vm_id: str | None, index: int, disk: dict[str, Any], discovered: dict[str, Any] | None = None) -> str:
    for value in (
        disk.get("id"),
        disk.get("uuid"),
        disk.get("disk_id"),
        discovered.get("external_id") if isinstance(discovered, dict) else None,
    ):
        token = str(value or "").strip()
        if token:
            return token
    return f"{str(vm_id or 'vm').strip() or 'vm'}::disk::{index}"


def _source_nic_id(vm_id: str | None, index: int, adapter: dict[str, Any], discovered: dict[str, Any] | None = None) -> str:
    for value in (
        adapter.get("id"),
        adapter.get("nic_id"),
        discovered.get("external_id") if isinstance(discovered, dict) else None,
    ):
        token = str(value or "").strip()
        if token:
            return token
    return f"{str(vm_id or 'vm').strip() or 'vm'}::nic::{index}"


def _source_network_fallbacks(manifest_vm_config: dict[str, Any], discovered_nics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    manifest_adapters = manifest_vm_config.get("network_adapters") if isinstance(manifest_vm_config.get("network_adapters"), list) else []
    nic_count = max(len(manifest_adapters), len(discovered_nics))
    adapters = []
    for index in range(nic_count):
        manifest_adapter = manifest_adapters[index] if index < len(manifest_adapters) and isinstance(manifest_adapters[index], dict) else {}
        discovered = discovered_nics[index] if index < len(discovered_nics) else None
        payload = discovered.get("payload") if isinstance(discovered, dict) and isinstance(discovered.get("payload"), dict) else {}
        recorded_mac = str(manifest_adapter.get("mac_address") or manifest_adapter.get("mac") or "").strip()
        inventory_mac = str(payload.get("mac") or "").strip()
        adapters.append(
            {
                "id": _source_nic_id(manifest_vm_config.get("instance_uuid") or manifest_vm_config.get("name"), index + 1, manifest_adapter, discovered),
                "label": str(manifest_adapter.get("label") or (discovered or {}).get("name") or f"Network adapter {index + 1}"),
                "source_network": str(manifest_adapter.get("network") or payload.get("network") or "").strip() or None,
                "mac_address": recorded_mac or inventory_mac or None,
                "mac_address_source": "restore_point" if recorded_mac else "inventory" if inventory_mac else None,
                "model": str(manifest_adapter.get("model") or "").strip() or None,
                "connected": bool(manifest_adapter.get("connected", payload.get("connected", True))),
            }
        )
    return adapters


def _preserve_mac_problem(point: dict[str, Any], manifest: dict[str, Any]) -> str | None:
    point_id = str(point.get("id") or "")
    if vm_platforms._point_inventory_type(point) != "vsphere":
        return f"Keeping the MAC addresses is not supported for {vm_platforms._point_platform_label(point)} restore points yet"
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    adapters = [adapter for adapter in vm_config.get("network_adapters") or [] if isinstance(adapter, dict)]
    if not adapters:
        return f"Restore point {point_id} records no network adapters, so there are no MAC addresses to keep"
    without = [str(adapter.get("label") or f"Network adapter {index}") for index, adapter in enumerate(adapters, start=1) if not str(adapter.get("mac") or "").strip()]
    if without and any("model" in adapter for adapter in adapters):
        return (
            f"Restore point {point_id} records no MAC address for {', '.join(without)} (the VM had not been powered on "
            "with it), so it cannot keep them; restore it without keeping the MAC addresses"
        )
    if without:
        return (
            f"Restore point {point_id} was made before MAC addresses were recorded in backups, so it cannot keep "
            "them; restore it without keeping the MAC addresses"
        )
    return None


def _build_restore_source_vm(point: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    inventory_id = str(point.get("inventory_id") or "").strip()
    vm_id = str(manifest.get("vm_external_id") or point.get("vm_id") or "").strip() or None
    vm_name = str(manifest.get("vm_name") or point.get("vm_name") or "").strip() or "Restored VM"
    manifest_vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}

    vm_resource = None
    if inventory_id:
        vm_resource = _find_inventory_resource(inventory_id, "virtual_machine", external_id=vm_id, name=vm_name)
    vm_payload = vm_resource.get("payload") if isinstance(vm_resource, dict) and isinstance(vm_resource.get("payload"), dict) else {}

    disk_resources = []
    nic_resources = []
    if inventory_id and vm_id:
        disk_resources = [
            resource
            for resource in _inventory_resources_by_type(inventory_id, "disk")
            if isinstance(resource.get("payload"), dict) and str(resource["payload"].get("vm_id") or "") == vm_id
        ]
        nic_resources = [
            resource
            for resource in _inventory_resources_by_type(inventory_id, "network_adapter")
            if isinstance(resource.get("payload"), dict) and str(resource["payload"].get("vm_id") or "") == vm_id
        ]

    manifest_disks = manifest.get("disks") if isinstance(manifest.get("disks"), list) else []
    artifact_disks = point_records._restore_point_artifact(point).get("disks") if isinstance(point_records._restore_point_artifact(point).get("disks"), list) else []
    disk_entries = [entry for entry in manifest_disks if isinstance(entry, dict)] or [entry for entry in artifact_disks if isinstance(entry, dict)]

    disks = []
    original_datastore = None
    original_folder = None
    for index, disk_entry in enumerate(disk_entries, start=1):
        datastore_path = (
            str(disk_entry.get("datastore_path") or "").strip()
            or str(disk_entry.get("current_datastore_path") or "").strip()
            or None
        )
        discovered = None
        for candidate in disk_resources:
            payload = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else {}
            if str(disk_entry.get("uuid") or "").strip() and str(payload.get("uuid") or "").strip() == str(disk_entry.get("uuid") or "").strip():
                discovered = candidate
                break
            if datastore_path and str(payload.get("datastore_path") or "").strip() == datastore_path:
                discovered = candidate
                break
        discovered_payload = discovered.get("payload") if isinstance(discovered, dict) and isinstance(discovered.get("payload"), dict) else {}
        effective_path = datastore_path or str(discovered_payload.get("datastore_path") or "").strip() or None
        host_bytes = _restore_disk_host_bytes(artifact_disks, disk_entry)
        datastore_name, folder_name, _filename = vm_platforms._parse_datastore_path_parts(effective_path)
        if original_datastore is None and datastore_name:
            original_datastore = datastore_name
        if original_folder is None and folder_name:
            original_folder = folder_name
        disks.append(
            {
                "id": _source_disk_id(vm_id, index, disk_entry, discovered),
                "label": str(disk_entry.get("disk_label") or (discovered or {}).get("name") or f"Hard disk {index}"),
                "capacity_bytes": vm_platforms._capacity_bytes_from_disk_entry(disk_entry) or vm_platforms._capacity_bytes_from_disk_entry(discovered_payload),
                "used_bytes": host_bytes or _restore_disk_used_bytes(manifest, disk_entry),
                "used_bytes_on_host": bool(host_bytes),
                "provisioning": str(disk_entry.get("source_disk_type_name") or discovered_payload.get("source_disk_type_name") or "").strip() or None,
                "controller_type": str(disk_entry.get("controller_type") or discovered_payload.get("bus") or "scsi").strip() or None,
                "datastore_path": effective_path,
            }
        )

    adapters = _source_network_fallbacks(manifest_vm_config, nic_resources)
    host_name = str(manifest_vm_config.get("source_host") or "").strip() or None
    if host_name is None and isinstance(vm_payload, dict):
        host_id = str(vm_payload.get("host_external_id") or "").strip()
        if inventory_id and host_id:
            host_resource = _find_inventory_resource(inventory_id, "host", external_id=host_id, name=host_id)
            host_name = str((host_resource or {}).get("name") or host_id).strip() or None

    firmware = str(manifest_vm_config.get("firmware") or vm_payload.get("firmware") or "").strip().lower() or None
    if firmware not in {None, "bios", "efi"}:
        firmware = None

    return {
        "id": vm_id,
        "instance_uuid": str(manifest_vm_config.get("instance_uuid") or "").strip() or None,
        "name": vm_name,
        "guest_id": str(manifest_vm_config.get("guest_id") or "").strip() or None,
        "guest_os": str(manifest_vm_config.get("guest_os") or vm_payload.get("guest_os") or "").strip() or None,
        "firmware": firmware,
        "cpu_count": common._safe_int(manifest_vm_config.get("num_cpu")) or common._safe_int(vm_payload.get("num_cpu")) or common._safe_int(vm_payload.get("vcpus")),
        "cores_per_socket": common._safe_int(manifest_vm_config.get("cores_per_socket")),
        "tpm_enabled": manifest_vm_config.get("tpm_enabled") if isinstance(manifest_vm_config.get("tpm_enabled"), bool) else None,
        "memory_mb": common._safe_int(manifest_vm_config.get("memory_mb")) or common._safe_int(vm_payload.get("memory_mb")),
        "original_host": host_name,
        "original_datastore": original_datastore,
        "folder": str(manifest_vm_config.get("folder") or vm_payload.get("folder") or original_folder or "").strip() or None,
        "resource_pool": str(manifest_vm_config.get("resource_pool") or vm_payload.get("resource_pool") or "").strip() or None,
        "disks": disks,
        "nics": adapters,
    }


def _restore_target_datastore_id(inventory_id: str, datastore_name: str) -> str:
    return f"{inventory_id}::datastore::{datastore_name}"


def _restore_target_network_id(inventory_id: str, network_name: str) -> str:
    return f"{inventory_id}::network::{network_name}"


def _automatic_restore_host_id(hosts: list[dict[str, Any]], original_host: Any) -> str | None:
    """The host a restore without a chosen one lands on, among the hosts of
    one target environment: the source VM's own host when that environment
    has a host by its name, otherwise its first host."""
    original = str(original_host or "").strip().lower()
    return next(
        (item["id"] for item in hosts if original and str(item.get("name") or "").strip().lower() == original),
        hosts[0]["id"] if hosts else None,
    )


def _build_restore_target_hosts(inventory_id: str) -> list[dict[str, Any]]:
    hosts = []
    inventory = HYPERVISORS.get(inventory_id, {})
    inventory_status = str(inventory.get("status") or "unknown").strip().lower()
    default_status = "connected" if inventory_status in {"available", "ok", "connected", "unknown"} else inventory_status or "unknown"
    for resource in _inventory_host_records(inventory_id):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        host_id = str(resource.get("external_id") or resource.get("name") or "").strip()
        if not host_id:
            continue
        hosts.append(
            {
                "id": host_id,
                "inventory_id": inventory_id,
                "name": str(resource.get("name") or host_id),
                "status": str(payload.get("status") or default_status or "unknown"),
                "datastore_ids": [
                    _restore_target_datastore_id(inventory_id, str(item))
                    for item in (payload.get("datastores") if isinstance(payload.get("datastores"), list) else [])
                    if str(item).strip()
                ],
                "network_ids": [
                    _restore_target_network_id(inventory_id, str(item))
                    for item in (payload.get("networks") if isinstance(payload.get("networks"), list) else [])
                    if str(item).strip()
                ],
            }
        )
    return hosts


def _build_restore_target_datastores(inventory_id: str) -> list[dict[str, Any]]:
    # Walks host *records* directly (same source `_build_restore_target_hosts`
    # reads) rather than that function's already-flattened output, so it can
    # reach each host's `datastore_capacity` payload — capacity is per
    # datastore, not per host, so it's merged in here rather than carried on
    # the hosts DTO.
    datastore_index: dict[str, dict[str, Any]] = {}
    for resource in _inventory_host_records(inventory_id):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        host_id = str(resource.get("external_id") or resource.get("name") or "").strip()
        if not host_id:
            continue
        capacity_by_name = payload.get("datastore_capacity") if isinstance(payload.get("datastore_capacity"), dict) else {}
        for name in (payload.get("datastores") if isinstance(payload.get("datastores"), list) else []):
            name = str(name).strip()
            if not name:
                continue
            datastore_id = _restore_target_datastore_id(inventory_id, name)
            entry = datastore_index.setdefault(
                datastore_id,
                {
                    "id": datastore_id,
                    "inventory_id": inventory_id,
                    "name": name,
                    "free_bytes": None,
                    "capacity_bytes": None,
                    "host_ids": [],
                    "inactive_host_ids": [],
                },
            )
            if host_id not in entry["host_ids"]:
                entry["host_ids"].append(host_id)
            capacity = capacity_by_name.get(name) if isinstance(capacity_by_name, dict) else None
            if isinstance(capacity, dict) and capacity.get("active") is False and host_id not in entry["inactive_host_ids"]:
                entry["inactive_host_ids"].append(host_id)
            if isinstance(capacity, dict):
                if entry["capacity_bytes"] is None and capacity.get("capacity_bytes") is not None:
                    entry["capacity_bytes"] = common._safe_int(capacity.get("capacity_bytes"))
                if capacity.get("free_bytes") is not None:
                    # A shared datastore's free space can drift slightly between
                    # hosts' cached views of it — take the most recently seen
                    # host's figure rather than freezing on the first.
                    entry["free_bytes"] = common._safe_int(capacity.get("free_bytes"))
    return sorted(datastore_index.values(), key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))


def _build_restore_target_networks(inventory_id: str, *, fallback_names: list[str] | None = None) -> list[dict[str, Any]]:
    """Networks a restored VM's NICs can land on, each scoped to the hosts that
    actually expose it.

    ``host_ids`` comes from host discovery (a standard virtual switch, and so its
    port groups, belongs to one host). Names only known from VM NICs or from the
    source VM's own adapters get an empty ``host_ids``: their scope is unknown,
    and callers read that as "offer everywhere" rather than hiding them — an
    inventory discovered before per-host networks were collected must keep
    working instead of presenting an empty list.
    """
    network_index: dict[str, dict[str, Any]] = {}

    def _entry(name: str) -> dict[str, Any]:
        network_id = _restore_target_network_id(inventory_id, name)
        return network_index.setdefault(
            network_id,
            {
                "id": network_id,
                "inventory_id": inventory_id,
                "name": name,
                "host_ids": [],
            },
        )

    for host in _build_restore_target_hosts(inventory_id):
        for network_id in host.get("network_ids", []):
            network_name = network_id.split("::network::", 1)[1] if "::network::" in network_id else network_id
            entry = _entry(network_name)
            if host["id"] not in entry["host_ids"]:
                entry["host_ids"].append(host["id"])

    for resource in _inventory_resources_by_type(inventory_id, "network_adapter"):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        network_name = str(payload.get("network") or "").strip()
        if network_name:
            _entry(network_name)
    for fallback_name in fallback_names or []:
        if str(fallback_name).strip():
            _entry(str(fallback_name).strip())

    return sorted(network_index.values(), key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))


def _restore_network_available_on_host(network: dict[str, Any], host_id: str) -> bool:
    """Whether a target network can be used on a given host. A network with no
    known host scope stays available on every host (see
    :func:`_build_restore_target_networks`)."""
    host_ids = network.get("host_ids") if isinstance(network.get("host_ids"), list) else []
    return not host_ids or not host_id or host_id in host_ids


def _restore_host_identifier(host: dict[str, Any] | None) -> str:
    if not isinstance(host, dict):
        return ""
    return str(host.get("external_id") or host.get("id") or host.get("name") or "").strip()


def _build_restore_existing_vms(inventory_id: str) -> list[dict[str, Any]]:
    items = []
    for resource in inventory_records._resolve_inventory_vm_records(inventory_id):
        vm_id = str(resource.get("external_id") or "").strip()
        vm_name = str(resource.get("name") or "").strip()
        if not vm_name:
            continue
        items.append(
            {
                "id": vm_id or vm_name,
                "inventory_id": inventory_id,
                "name": vm_name,
            }
        )
    return items


def _default_target_vm_name(inventory_id: str | None, source_vm_name: str, existing_vms: list[dict[str, Any]]) -> str:
    base_name = str(source_vm_name or "").strip() or "restored-vm"
    preferred = f"{base_name}-restored" if not base_name.endswith("-restored") else base_name
    relevant_names = {
        str(item.get("name") or "").strip().lower()
        for item in existing_vms
        if inventory_id is None or str(item.get("inventory_id") or "") == inventory_id
    }
    if preferred.lower() not in relevant_names:
        return preferred
    suffix = 2
    while f"{preferred}-{suffix}".lower() in relevant_names:
        suffix += 1
    return f"{preferred}-{suffix}"


def get_restore_context(restore_point_id: str) -> dict[str, Any]:
    point = point_records._resolve_restore_source_point({"point_id": restore_point_id})
    manifest = _load_restore_manifest_record(point)
    source_vm = _build_restore_source_vm(point, manifest)
    inventories = [item for item in inventory_records.list_inventory_records() if vm_platforms._restore_target_kind_matches(point, item)]
    target_inventories = [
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

    source_network_names = [str(item.get("source_network") or "").strip() for item in source_vm.get("nics", []) if str(item.get("source_network") or "").strip()]
    hosts = []
    datastores = []
    networks = []
    existing_vms = []
    for inventory in target_inventories:
        inventory_id = str(inventory["id"])
        hosts.extend(_build_restore_target_hosts(inventory_id))
        datastores.extend(_build_restore_target_datastores(inventory_id))
        networks.extend(
            _build_restore_target_networks(
                inventory_id,
                fallback_names=source_network_names if inventory_id == str(point.get("inventory_id") or "") else None,
            )
        )
        existing_vms.extend(_build_restore_existing_vms(inventory_id))

    default_inventory_id = next(
        (
            inventory["id"]
            for inventory in target_inventories
            if inventory["id"] == str(point.get("inventory_id") or "")
        ),
        target_inventories[0]["id"] if target_inventories else None,
    )
    default_hosts = [item for item in hosts if item.get("inventory_id") == default_inventory_id]
    default_host_id = _automatic_restore_host_id(default_hosts, source_vm.get("original_host"))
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
        and (default_host_id is None or _restore_network_available_on_host(item, default_host_id))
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
        name = _source_disk_datastore(disk)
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
    supports_in_place_restore = bool(source_vm.get("original_host")) and bool(source_vm.get("original_datastore"))
    preserve_mac_problem = _preserve_mac_problem(point, manifest)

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
        },
        "defaults": {
            "restore_mode": "new_vm",
            "target_inventory_id": default_inventory_id,
            "target_host_id": default_host_id,
            "target_datastore_id": default_datastore_id,
            "target_vm_name": _default_target_vm_name(default_inventory_id, str(source_vm.get("name") or ""), existing_vms),
            "power_on_after_restore": False,
            "preserve_mac_addresses": False,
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


def _resolve_restore_target_datastore(inventory_id: str, datastore_identifier: str, *, host: dict[str, Any]) -> dict[str, Any]:
    identifier = str(datastore_identifier or "").strip()
    common._ensure(bool(identifier), 422, "invalid_restore", "Restore target datastore is required")
    host_payload = host.get("payload") if isinstance(host.get("payload"), dict) else {}
    common._ensure(
        str(host_payload.get("status") or "").strip().lower() != "unavailable",
        409,
        "host_unavailable",
        f"Target host {host.get('name')} is unavailable: it did not answer the last inventory scan. Pick another "
        "host, or run abr inventory rescan once it is back",
        host=host.get("name"),
    )
    for datastore in _build_restore_target_datastores(inventory_id):
        datastore_id = str(datastore.get("id") or "")
        datastore_name = str(datastore.get("name") or "")
        if identifier == datastore_id or identifier.lower() == datastore_name.lower():
            host_id = str(host.get("external_id") or host.get("name") or "")
            common._ensure(
                host_id in set(datastore.get("host_ids") or []),
                404,
                "datastore_not_found",
                "Target datastore is not available on the selected host",
                host=host.get("name"),
                datastore=identifier,
            )
            common._ensure(
                host_id not in set(datastore.get("inactive_host_ids") or []),
                409,
                "datastore_inactive",
                f"Storage {datastore_name} is not active on node {host.get('name')}: mount or enable it there, run abr "
                "inventory rescan, or pick another storage",
                host=host.get("name"),
                datastore=datastore_name,
            )
            return datastore
    raise api_error(
        404,
        "datastore_not_found",
        f"Target datastore not found in inventory {_inventory_label(inventory_id)}: {identifier}",
        inventory_id=inventory_id,
        datastore=identifier,
    )


# Hyper-V's "dynamic" VHDX (and a differencing chain, restored as one dynamic
# disk) grows with its data the way a thin VMDK does.
_THIN_PROVISIONING_REQUESTS = {"thin", "thin-provisioned", "thin_provisioned", "vmfs_thin", "dynamic"}

_THIN_SOURCE_DISK_TYPES = {"vmfs_thin", "vmfs_sparse", "monolithic_sparse", "split_sparse", "dynamic", "differencing"}

_WHOLE_DISK_BACKUP_MODES = {"full", "incremental-full-fallback"}


def _restore_disk_host_bytes(artifact_disks: list[Any], disk_entry: dict[str, Any]) -> int | None:
    slot = str(disk_entry.get("slot") or disk_entry.get("disk_label") or "").strip()
    recorded = [
        disk
        for disk in artifact_disks
        if isinstance(disk, dict) and slot and str(disk.get("slot") or disk.get("disk_label") or "").strip() == slot
    ]
    for disk in (*recorded, disk_entry):
        allocated = common._safe_int(disk.get("allocated_bytes"))
        if allocated:
            return allocated
    return None


def _restore_disk_used_bytes(manifest: dict[str, Any], disk_entry: dict[str, Any]) -> int | None:
    store_mode = str(disk_entry.get("store_mode") or "").strip().lower()
    backup_mode = str(manifest.get("backup_mode") or "").strip().lower()
    holds_whole_disk = store_mode == "full" or (
        not store_mode and backup_mode in _WHOLE_DISK_BACKUP_MODES
    )
    if not holds_whole_disk:
        return None
    used = common._safe_int(disk_entry.get("logical_bytes"))
    return used if used is not None and used >= 0 else None


def _restore_disk_target_is_thin(disk: dict[str, Any], disk_provisioning: str | None) -> bool:
    requested = str(disk_provisioning or "").strip().lower()
    if requested and requested != "original":
        return requested in _THIN_PROVISIONING_REQUESTS
    return str(disk.get("provisioning") or "").strip().lower() in _THIN_SOURCE_DISK_TYPES


def _gib(value: int | None) -> str:
    if value is None:
        return "unknown"
    return f"{value / (1024 ** 3):.2f} GiB"


def _ensure_restore_target_capacity(
    disks: list[dict[str, Any]],
    datastore: dict[str, Any],
    restore_mode: str,
    disk_provisioning: str | None = None,
    *,
    original_removed_first: bool = False,
) -> None:
    requirements: list[int | None] = []
    thin_target = False
    host_measured = False
    for disk in disks:
        if not isinstance(disk, dict):
            continue
        if _restore_disk_target_is_thin(disk, disk_provisioning):
            thin_target = True
            host_measured = host_measured or bool(disk.get("used_bytes_on_host"))
            requirements.append(common._safe_int(disk.get("used_bytes")))
        else:
            requirements.append(common._safe_int(disk.get("capacity_bytes")))
    required = (
        sum(requirements) if requirements and all(value is not None for value in requirements) else None
    )
    second_copy = restore_mode == "in_place" and not original_removed_first
    required_total = None if required is None else required * (2 if second_copy else 1)
    free_bytes = common._safe_int(datastore.get("free_bytes"))
    common._ensure(
        required_total is None or free_bytes is None or free_bytes >= required_total,
        409,
        "insufficient_datastore_space",
        f"Datastore '{datastore.get('name')}' does not have enough free space for the disks that land on it: "
        f"{_gib(required_total)} required, {_gib(free_bytes)} free"
        + (
            " — a dynamic disk is measured by what it took on the host when the backup was made, "
            "not by its provisioned size"
            if host_measured
            else " — thin-provisioned disks are measured by the data the backup holds, "
            "not by their provisioned size"
            if thin_target
            else ""
        )
        + (
            " — an in-place restore needs room for a full second copy of the VM's disks "
            "while the original stays live during the swap"
            if second_copy
            else " — Proxmox VE removes the VM's disks before it writes the restored ones, so an in-place restore "
            "needs room for them once"
            if restore_mode == "in_place"
            else ""
        ),
        datastore=datastore.get("name"),
        free_bytes=free_bytes,
        required_bytes=required_total,
    )


def _source_disk_datastore(disk: dict[str, Any]) -> str:
    datastore_name, _folder, _filename = vm_platforms._parse_datastore_path_parts(disk.get("datastore_path"))
    return str(datastore_name or "").strip()


def _collect_restore_mapping(
    mappings: dict[str, str], source: str, target: str, *, flag: str, case_sensitive: bool = False
) -> None:
    def same(left: str, right: str) -> bool:
        return left == right if case_sensitive else left.lower() == right.lower()

    for existing_source, existing_target in mappings.items():
        if not same(existing_source, source):
            continue
        common._ensure(
            same(existing_target, target),
            422,
            "invalid_restore",
            f"{flag} maps the same source twice, to different targets",
            source=existing_source,
            targets=[existing_target, target],
        )
        return
    mappings[source] = target


def _parse_restore_identifier_map(value: Any, *, flag: str, source_key: str, target_key: str) -> dict[str, str]:
    form = f"Each {flag} value must use the form <source>=<target> or <source>:<target>"
    if isinstance(value, dict):
        pairs = list(value.items())
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get(source_key), raw.get(target_key)))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            common._ensure(separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()), 422, "invalid_restore", form, value=text)
            pairs.append((left, right))
    else:
        raise api_error(422, "invalid_restore", form)
    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_text = str(source or "").strip()
        target_text = str(target or "").strip()
        common._ensure(bool(source_text) and bool(target_text), 422, "invalid_restore", form)
        _collect_restore_mapping(mappings, source_text, target_text, flag=flag)
    return mappings


def _restore_disk_identities(source_vm: dict[str, Any]) -> list[dict[str, Any]]:
    return [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]


def _carried_items(items: list[dict[str, Any]]) -> str:
    names = []
    for item in items:
        label, identifier = str(item.get("label") or "").strip(), str(item.get("id") or "").strip()
        names.append(f"{label} ({identifier})" if label and identifier else label or identifier)
    return ", ".join(name for name in names if name) or "none"


def _resolve_restore_disk_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--disk-datastore", source_key="source_disk", target_key="target_datastore"
    )
    if not overrides:
        return [], {}
    common._ensure(
        restore_mode != "in_place",
        422,
        "invalid_restore",
        "In-place restore keeps every disk on its own datastore and cannot take a disk placement",
    )
    disks = _restore_disk_identities(source_vm)
    position_by_identifier: dict[str, int] = {}
    for position, disk in enumerate(disks, start=1):
        for identifier in (str(disk.get("id") or ""), str(disk.get("label") or "")):
            if identifier:
                position_by_identifier.setdefault(identifier.lower(), position)
    targets: list[dict[str, Any]] = []
    resolved: dict[str, dict[str, Any]] = {}
    for requested_disk, target_identifier in overrides.items():
        position = position_by_identifier.get(requested_disk.lower())
        common._ensure(
            position is not None,
            422,
            "invalid_restore",
            f"Disk placement names a disk this restore point does not carry: {requested_disk} "
            f"(the point carries: {_carried_items(disks)})",
            disk=requested_disk,
            disks=[{"id": disk.get("id"), "label": disk.get("label")} for disk in disks],
        )
        datastore = _resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        disk = disks[position - 1]
        targets.append(
            {
                "index": position,
                "disk_id": disk.get("id"),
                "label": disk.get("label"),
                "target_datastore": target_name,
            }
        )
        resolved[target_name] = datastore
    return sorted(targets, key=lambda item: int(item["index"])), resolved


def _restore_disk_target_name(
    disk: dict[str, Any],
    position: int,
    disk_targets: dict[int, str],
    placement: dict[str, str],
    default_name: str,
) -> str:
    override = str(disk_targets.get(position) or "").strip()
    if override:
        return override
    return str(placement.get(_source_disk_datastore(disk)) or default_name).strip() or default_name


def _resolve_restore_nic_network_mappings(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any] | None,
    requested: Any,
) -> list[dict[str, Any]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--nic-network", source_key="source_nic", target_key="target_network"
    )
    if not overrides:
        return []
    nics = [nic for nic in (source_vm.get("nics") or []) if isinstance(nic, dict)]
    nic_by_identifier: dict[str, dict[str, Any]] = {}
    for nic in nics:
        for identifier in (str(nic.get("id") or ""), str(nic.get("label") or "")):
            if identifier:
                nic_by_identifier.setdefault(identifier.lower(), nic)
    source_networks = [
        str(nic.get("source_network") or "").strip() for nic in nics if str(nic.get("source_network") or "").strip()
    ]
    mappings: list[dict[str, Any]] = []
    for requested_nic, target_identifier in overrides.items():
        nic = nic_by_identifier.get(requested_nic.lower())
        common._ensure(
            nic is not None,
            422,
            "invalid_restore",
            f"Adapter placement names an adapter this restore point does not carry: {requested_nic} "
            f"(the point carries: {_carried_items(nics)})",
            adapter=requested_nic,
            adapters=[{"id": item.get("id"), "label": item.get("label")} for item in nics],
        )
        network = _resolve_restore_target_network(
            inventory_id, target_identifier, source_networks=source_networks, host=host
        )
        mappings.append({"source_nic_id": nic.get("id"), "target_network_id": str(network.get("id") or "")})
    return mappings


def _resolve_restore_datastore_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    default_datastore: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    disks = [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]
    source_names: list[str] = []
    for disk in disks:
        name = _source_disk_datastore(disk)
        if name and name not in source_names:
            source_names.append(name)

    default_name = str(default_datastore.get("name") or "").strip()
    placement = {name: default_name for name in source_names}
    resolved = {default_name: default_datastore} if default_name else {}

    overrides = _parse_restore_datastore_map(requested)
    if restore_mode == "in_place":
        common._ensure(
            not overrides,
            422,
            "invalid_restore",
            "In-place restore keeps every disk on its own datastore and cannot take a datastore mapping",
        )
        overrides = {name: name for name in source_names}

    by_lowercase = {name.lower(): name for name in source_names}
    for requested_source, target_identifier in overrides.items():
        source_name = by_lowercase.get(requested_source.lower(), "")
        common._ensure(
            bool(source_name),
            422,
            "invalid_restore",
            "Datastore mapping names a datastore this VM does not use",
            source_datastore=requested_source,
            source_datastores=source_names,
        )
        datastore = _resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        placement[source_name] = target_name
        resolved[target_name] = datastore

    return placement, resolved


def _resolve_restore_target_network(
    inventory_id: str,
    network_identifier: str,
    *,
    source_networks: list[str],
    host: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identifier = str(network_identifier or "").strip()
    if not identifier:
        raise api_error(422, "invalid_restore", "Target network is required")
    networks = _build_restore_target_networks(inventory_id, fallback_names=source_networks)
    host_id = _restore_host_identifier(host)
    for network in networks:
        network_id = str(network.get("id") or "")
        network_name = str(network.get("name") or "")
        if identifier == network_id or identifier.lower() == network_name.lower():
            common._ensure(
                _restore_network_available_on_host(network, host_id),
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                host=(host or {}).get("name"),
                network=identifier,
            )
            return network
    raise api_error(
        404,
        "network_not_found",
        f"Target network not found in inventory {_inventory_label(inventory_id)}: {identifier}",
        inventory_id=inventory_id,
        network=identifier,
    )


def _normalize_restore_mode(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in {"new_vm", "new-vm", "new"}:
        return "new_vm"
    if normalized in {"in_place", "in-place", "overwrite"}:
        return "in_place"
    raise api_error(
        422,
        "invalid_restore",
        "Restore mode must be one of: new_vm, in_place",
        restore_mode=value,
    )


def _normalize_restore_request_payload(payload: dict[str, Any], point: dict[str, Any]) -> dict[str, Any]:
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    network_mappings = payload.get("network_mappings") if isinstance(payload.get("network_mappings"), list) else []

    restore_mode = _normalize_restore_mode(payload.get("restore_mode"))
    target_inventory_id = str(target.get("inventory_id") or payload.get("target_inventory_id") or "").strip() or None
    target_inventory_name = str(target.get("inventory") or payload.get("target_inventory") or "").strip() or None
    target_host_identifier = str(target.get("host_id") or payload.get("target_host_id") or payload.get("target_host") or "").strip() or None
    target_datastore_identifier = (
        str(target.get("datastore_id") or payload.get("target_datastore_id") or payload.get("target_datastore") or "").strip() or None
    )
    target_vm_name = str(target.get("vm_name") or payload.get("target_vm_name") or payload.get("name") or "").strip() or None
    repository_id = str(payload.get("repository_id") or payload.get("repo_id") or "").strip() or None
    repository_name = str(payload.get("repository") or payload.get("repo") or "").strip() or None
    backup_id = str(payload.get("backup_id") or payload.get("backup") or "").strip() or None
    source_inventory_id = str(payload.get("inventory_id") or "").strip() or None
    force = bool(payload.get("force", False))

    has_explicit_target_block = bool(target)
    has_legacy_target_values = any([target_inventory_id, target_inventory_name, target_host_identifier, target_datastore_identifier, target_vm_name])
    if restore_mode is None:
        restore_mode = "new_vm" if has_explicit_target_block or has_legacy_target_values or not force else "in_place"

    return {
        "restore_point_id": str(payload.get("restore_point_id") or payload.get("point_id") or point.get("id") or "").strip(),
        "backup_id": backup_id,
        "repository_id": repository_id,
        "repository_name": repository_name,
        "source_inventory_id": source_inventory_id,
        "restore_mode": restore_mode,
        "target_inventory_id": target_inventory_id,
        "target_inventory_name": target_inventory_name,
        "target_host_identifier": target_host_identifier,
        "target_datastore_identifier": target_datastore_identifier,
        "target_vm_name": target_vm_name,
        "target_folder_id": str(target.get("folder_id") or "").strip() or None,
        "target_resource_pool_id": str(target.get("resource_pool_id") or "").strip() or None,
        "power_on_after_restore": bool(options.get("power_on_after_restore", payload.get("power_on", payload.get("power_on_after_restore", False)))),
        "preserve_mac_addresses": bool(options.get("preserve_mac_addresses", payload.get("preserve_mac_addresses", False))),
        "preserve_firmware": options.get("preserve_firmware") if "preserve_firmware" in options else payload.get("preserve_firmware"),
        "connect_nics": bool(options.get("connect_nics", payload.get("connect_nics", True))),
        "disk_provisioning": str(options.get("disk_provisioning") or payload.get("disk_provisioning") or payload.get("disk_type") or "").strip() or None,
        "network_mappings": [item for item in network_mappings if isinstance(item, dict)],
        "legacy_network_map": payload.get("network_map"),
        "datastore_map": payload.get("datastore_map") or payload.get("datastore_mappings"),
        "disk_datastore_map": payload.get("disk_datastore_map") or payload.get("disk_datastore_mappings"),
        "nic_network_map": payload.get("nic_network_map") or payload.get("nic_network_mappings"),
        "force": force,
    }


def _validate_restore_request_matches_point(payload: dict[str, Any], point: dict[str, Any]) -> None:
    restore_point_id = str(payload.get("restore_point_id") or "").strip()
    backup_id = str(payload.get("backup_id") or "").strip()
    source_inventory_id = str(payload.get("source_inventory_id") or "").strip()

    if restore_point_id and restore_point_id != str(point.get("id") or ""):
        raise api_error(
            409,
            "restore_point_mismatch",
            "Restore point selector does not match the selected restore point",
            requested_restore_point_id=restore_point_id,
            restore_point_id=point.get("id"),
        )
    if backup_id and backup_id != str(point.get("chain_id") or ""):
        raise api_error(
            409,
            "backup_mismatch",
            "Restore point does not belong to the selected backup chain",
            requested_backup_id=backup_id,
            backup_id=point.get("chain_id"),
        )
    if source_inventory_id and source_inventory_id != str(point.get("inventory_id") or ""):
        raise api_error(
            409,
            "inventory_mismatch",
            "Restore point does not belong to the selected inventory",
            requested_inventory_id=source_inventory_id,
            inventory_id=point.get("inventory_id"),
        )


def _resolve_restore_network_selection(
    *,
    point: dict[str, Any],
    manifest: dict[str, Any],
    target_inventory_id: str,
    mappings: list[dict[str, Any]],
    legacy_network_map: Any,
    host: dict[str, Any] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Resolve where the restored VM's network adapters go.

    Returns the source-network-name map every path produces, plus -- for
    per-adapter ``mappings`` -- one entry per mapped adapter, by its position in
    the manifest's ``network_adapters``. The name map alone cannot tell two
    adapters on the same source network apart (a distributed switch's port
    groups used to be recorded under one name, too), so it sent them all to
    whichever target was listed last; the engine applies the per-adapter
    entries first.
    """
    source_vm = _build_restore_source_vm(point, manifest)
    source_nics = [item for item in source_vm.get("nics", []) if isinstance(item, dict)]
    if not source_nics:
        return _parse_restore_network_map(legacy_network_map), []

    source_networks = [str(item.get("source_network") or "").strip() for item in source_nics if str(item.get("source_network") or "").strip()]
    # A port group on another host's virtual switch is not a valid destination
    # for this restore, so scope every lookup below to the selected host.
    host_id = _restore_host_identifier(host)
    all_networks = _build_restore_target_networks(target_inventory_id, fallback_names=source_networks)
    target_networks = [item for item in all_networks if _restore_network_available_on_host(item, host_id)]
    off_host_ids = {str(item.get("id") or "") for item in all_networks} - {str(item.get("id") or "") for item in target_networks}
    off_host_names = {str(item.get("name") or "") for item in all_networks} - {str(item.get("name") or "") for item in target_networks}
    target_network_ids = {str(item.get("id") or ""): item for item in target_networks}
    target_network_names = {str(item.get("name") or ""): item for item in target_networks}

    legacy = _parse_restore_network_map(legacy_network_map)
    _ensure_restore_network_map_targets(
        legacy,
        source_networks=source_networks,
        target_networks=target_networks,
        off_host_names=off_host_names,
        target_inventory_id=target_inventory_id,
        host=host,
    )

    if mappings:
        resolved: dict[str, str] = {}
        adapter_targets: dict[int, dict[str, Any]] = {}
        # _source_network_fallbacks builds one NIC per manifest adapter, in the
        # manifest's order, so a NIC's position here is its adapter's position
        # in vm_config.network_adapters -- which is what the engine indexes.
        source_index = {str(item.get("id") or ""): (position, item) for position, item in enumerate(source_nics)}
        requested_targets: dict[str, str] = {}
        for entry in mappings:
            source_nic_id = str(entry.get("source_nic_id") or "").strip()
            target_network_id = str(entry.get("target_network_id") or "").strip()
            if not source_nic_id and not target_network_id:
                continue
            common._ensure(bool(source_nic_id and target_network_id), 422, "invalid_restore", "Each network mapping requires source_nic_id and target_network_id")
            _collect_restore_mapping(requested_targets, source_nic_id, target_network_id, flag="--nic-network")
            position, source_nic = source_index.get(source_nic_id) or (None, None)
            common._ensure(source_nic is not None, 422, "invalid_restore", "Source network adapter not found", source_nic_id=source_nic_id)
            source_network = str(source_nic.get("source_network") or "").strip()
            common._ensure(bool(source_network), 422, "invalid_restore", "Source network adapter is missing a source network", source_nic_id=source_nic_id)
            target_network = target_network_ids.get(target_network_id)
            common._ensure(
                target_network is not None or target_network_id not in off_host_ids,
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                target_network_id=target_network_id,
                host=(host or {}).get("name"),
                inventory_id=target_inventory_id,
            )
            common._ensure(
                target_network is not None,
                404,
                "network_not_found",
                f"Target network not found in inventory {_inventory_label(target_inventory_id)}: {target_network_id}",
                target_network_id=target_network_id,
                inventory_id=target_inventory_id,
            )
            target_network_name = str(target_network.get("name") or "")
            resolved[source_network] = target_network_name
            adapter_targets[position] = {
                "index": position,
                "label": source_nic.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
        for position, item in enumerate(source_nics):
            if position in adapter_targets:
                continue
            source_network = str(item.get("source_network") or "").strip()
            target_network_name = legacy.get(source_network) or (source_network if source_network in target_network_names else "")
            if not source_network or not target_network_name:
                continue
            adapter_targets[position] = {
                "index": position,
                "label": item.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
            resolved.setdefault(source_network, target_network_name)
        missing = [
            str(item.get("label") or item.get("id") or "network adapter")
            for position, item in enumerate(source_nics)
            if str(item.get("source_network") or "").strip() and position not in adapter_targets
        ]
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", adapters=missing)
        return resolved, [adapter_targets[position] for position in sorted(adapter_targets)]

    if legacy:
        legacy = {
            **{
                source_network: source_network
                for source_network in source_networks
                if source_network not in legacy and source_network in target_network_names
            },
            **legacy,
        }
        missing = [source_network for source_network in source_networks if source_network not in legacy]
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", networks=missing)
        return legacy, []

    automatic = {
        source_network: source_network
        for source_network in source_networks
        if source_network in target_network_names
    }
    missing = [source_network for source_network in source_networks if source_network and source_network not in automatic]
    common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for the selected restore target", networks=missing)
    return automatic, []


def _ensure_restore_network_map_targets(
    legacy: dict[str, str],
    *,
    source_networks: list[str],
    target_networks: list[dict[str, Any]],
    off_host_names: set[str],
    target_inventory_id: str,
    host: dict[str, Any] | None,
) -> None:
    source_network_set = set(source_networks)
    target_network_names = {str(item.get("name") or "") for item in target_networks}
    for source_network, target_network_name in legacy.items():
        common._ensure(
            source_network in source_network_set,
            422,
            "invalid_restore",
            f"Network map names a source network this restore point does not carry: {source_network} "
            f"(the point carries: {', '.join(sorted(source_network_set)) or 'none'})",
            source_network=source_network,
            networks=sorted(source_network_set),
        )
        if target_networks and target_network_name not in target_network_names:
            raise api_error(
                404,
                "network_not_found",
                (
                    "Target network is not available on the selected host"
                    if target_network_name in off_host_names
                    else f"Target network not found in inventory {_inventory_label(target_inventory_id)}: {target_network_name}"
                ),
                inventory_id=target_inventory_id,
                host=(host or {}).get("name"),
                network=target_network_name,
            )


def _parse_restore_network_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        mappings: dict[str, str] = {}
        for source, target in value.items():
            source_name = str(source or "").strip()
            target_name = str(target or "").strip()
            if source_name and target_name:
                mappings[source_name] = target_name
        return mappings
    if not value:
        return {}
    if not isinstance(value, list):
        raise api_error(
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
        )
    mappings: dict[str, str] = {}
    for raw in value:
        text = str(raw or "")
        left, separator, right = text.partition("=")
        if separator != "=":
            left, separator, right = text.partition(":")
        source_name = left.strip()
        target_name = right.strip()
        common._ensure(
            separator in {"=", ":"} and bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
            value=text,
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--network-map", case_sensitive=True)
    return mappings


def _parse_restore_datastore_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        pairs = [(source, target) for source, target in value.items()]
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get("source_datastore"), raw.get("target_datastore") or raw.get("target_datastore_id")))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            common._ensure(
                separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()),
                422,
                "invalid_restore",
                "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
                value=text,
            )
            pairs.append((left, right))
    else:
        raise api_error(
            422,
            "invalid_restore",
            "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
        )

    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_name = str(source or "").strip()
        target_name = str(target or "").strip()
        common._ensure(
            bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each datastore mapping requires a source datastore and a target datastore",
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--datastore-map")
    return mappings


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
            f"Job {job.get('name')}: {execution_type} ({execution_reason}) of {vm_name} from inventory "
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


def start_job_record(
    job_id: str,
    *,
    force_full: bool = False,
    force_synthetic: bool = False,
    target_repository_id: str | None = None,
) -> dict[str, Any]:
    job = job_records.resolve_job(record_id=job_id)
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
        target_repository = common._find_by_id(catalog_records(REPOSITORIES), target_repository_id, label="Repository")
        _ensure_hosts_reach_repository(job.get("inventory_id"), target_repository)
        common._ensure(
            repository_records.repository_supports_synthetic(repository_records.normalize_repository_record(target_repository)),
            422,
            "invalid_job",
            f"Repository '{target_repository.get('name')}' cannot hold a merged backup",
            repository_id=target_repository_id,
        )
    if job["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        common._ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a replication job: it keeps no backups of its own, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        active = session_records._active_sessions_for_job(str(job["id"]))
        common._ensure(
            not active,
            409,
            "job_already_running",
            f"Replication job {job.get('name')} is already running (session {active[0]['id'] if active else ''})",
            session_id=active[0]["id"] if active else None,
        )
    if job["job_type"] == config_backups.JOB_TYPE:
        common._ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a config-backup job: it exports the catalog, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        active = session_records._active_sessions_for_job(str(job["id"]))
        common._ensure(
            not active,
            409,
            "job_already_running",
            f"Config-backup job {job.get('name')} is already running (session {active[0]['id'] if active else ''})",
            session_id=active[0]["id"] if active else None,
        )
    if force_synthetic and job["job_type"] not in ("backup-copy", replication_service.REPLICATION_JOB_TYPE):
        _ensure_chain_can_be_merged(job)
    if job["job_type"] == "backup-copy":
        active = session_records._active_sessions_for_job(str(job["id"]))
        common._ensure(
            not active,
            409,
            "job_already_running",
            f"Backup copy job {job.get('name')} already has a session queued or running (session "
            f"{active[0]['id'] if active else ''}); start it again once that ends",
            session_id=active[0]["id"] if active else None,
        )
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
    if job["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        sessions.append(replication_service.create_replication_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == config_backups.JOB_TYPE:
        sessions.append(config_backups.create_config_backup_session(job, trigger="manual", run_id=run_id))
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
    schedule = job.get("schedule")
    # A manual "Run now"/"Run full backup" must push next_incremental_run_at forward the
    # same way the scheduler does after its own dispatch (_dispatch_due_jobs
    # in job_scheduler.py) — otherwise a job whose scheduled time has already
    # arrived (or was already due when triggered manually) keeps a stale,
    # now-past next_incremental_run_at, and the scheduler's next poll (every 5s) sees it
    # as still due and fires it again right behind the manual run, which
    # looks like the job running twice.
    next_incremental_run_at = (
        schedules.schedule_next_run(schedule, after=server_time._now_utc()).isoformat()
        if isinstance(schedule, dict) and bool(schedule.get("enabled", True))
        else job.get("next_incremental_run_at")
    )
    persisted = job_records._persist_canonical_job(
        {
            **job,
            "last_run_at": utc_now(),
            "last_session_id": sessions[-1]["id"] if sessions else None,
            "last_run": job_records.job_run_record(run_id, trigger="manual", started_at=run_started_at, session_ids=[s["id"] for s in sessions]),
            "next_incremental_run_at": next_incremental_run_at,
            "updated_at": utc_now(),
        }
    )
    return {
        "job": {"id": persisted["id"], "name": persisted["name"], "job_type": persisted["job_type"]},
        "items": sessions,
    }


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
        return f"{found} found its data damaged"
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


def plan_restore_session(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    point = point_records._resolve_restore_source_point(payload)
    point_id = str(point.get("id") or "")
    ensure_restore_point_available(point)

    point_storage._ensure_share_mounted(REPOSITORIES.get(str(point.get("repository_id") or "")))
    request = _normalize_restore_request_payload(payload, point)
    _validate_restore_request_matches_point(request, point)

    restore_context = get_restore_context(point_id)
    manifest = _load_restore_manifest_record(point)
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
    preserve_mac_addresses = bool(request.get("preserve_mac_addresses"))
    if preserve_mac_addresses:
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
    target_inventory = inventory_records.resolve_inventory(
        name=target_inventory_name,
        record_id=target_inventory_id or None,
        name_option="--target-inventory",
        id_option="--target-inventory-id",
    )
    common._ensure(
        vm_platforms._restore_target_kind_matches(point, target_inventory),
        422,
        "restore_option_unsupported",
        f"A {vm_platforms._point_platform_label(point)} restore point can only be restored to a {vm_platforms._point_platform_label(point)} "
        f"inventory; '{target_inventory.get('name')}' is {vm_platforms._inventory_platform_label(target_inventory)}",
        inventory_id=target_inventory.get("id"),
    )
    if str(target_inventory.get("status") or "unknown").strip().lower() == "unavailable":
        raise _target_inventory_unavailable(target_inventory)
    common._ensure(
        bool(_inventory_host_records(str(target_inventory["id"]))),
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
                    _automatic_restore_host_id(
                        _build_restore_target_hosts(str(target_inventory["id"])), source_vm.get("original_host")
                    )
                    or ""
                ).strip()
    common._ensure(bool(target_host), 422, "invalid_restore", "Restore target host is required")
    host = _resolve_host(str(target_inventory["id"]), target_host)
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
    datastore = _resolve_restore_target_datastore(str(target_inventory["id"]), target_datastore_identifier, host=host)
    resolved_target_datastore_id = str(datastore.get("id") or "").strip() or None
    target_datastore_name = str(datastore.get("name") or "").strip()
    datastore_placement, placement_datastores = _resolve_restore_datastore_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        default_datastore=datastore,
        requested=request.get("datastore_map"),
        restore_mode=restore_mode,
    )
    disk_targets, disk_target_datastores = _resolve_restore_disk_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        requested=request.get("disk_datastore_map"),
        restore_mode=restore_mode,
    )
    disk_target_by_index = {int(item["index"]): str(item["target_datastore"]) for item in disk_targets}
    disk_provisioning = str(request.get("disk_provisioning") or "").strip() or None
    for target_name, target_datastore in {**placement_datastores, **disk_target_datastores}.items():
        landing = [
            disk
            for position, disk in enumerate(source_vm.get("disks") or [], start=1)
            if isinstance(disk, dict)
            and _restore_disk_target_name(disk, position, disk_target_by_index, datastore_placement, target_datastore_name) == target_name
        ]
        if landing:
            _ensure_restore_target_capacity(
                landing,
                target_datastore,
                restore_mode,
                disk_provisioning,
                original_removed_first=str(target_inventory.get("kind") or "") == "proxmox-ve",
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

    common._ensure(
        restore_mode != "in_place"
        or not (
            request.get("network_mappings")
            or _parse_restore_network_map(request.get("legacy_network_map"))
            or request.get("nic_network_map")
        ),
        422,
        "invalid_restore",
        "In-place restore keeps every network adapter on its own network and cannot take a network mapping",
    )
    requested_network_mappings = [
        *(request.get("network_mappings") if isinstance(request.get("network_mappings"), list) else []),
        *_resolve_restore_nic_network_mappings(
            source_vm,
            inventory_id=str(target_inventory["id"]),
            host=host,
            requested=request.get("nic_network_map"),
        ),
    ]
    network_map, network_adapter_map = _resolve_restore_network_selection(
        point=point,
        manifest=manifest,
        target_inventory_id=str(target_inventory["id"]),
        mappings=requested_network_mappings,
        legacy_network_map=request.get("legacy_network_map"),
        host=host,
    )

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

    scenario = "backup_copy" if repo is not None and str(repo.get("id") or "") != str(point.get("repository_id") or "") else "out_of_place"
    power_on = bool(request.get("power_on_after_restore"))
    connect_nics = bool(request.get("connect_nics"))
    encryption_key = encryption_keys.restore_point_key(point, str(payload.get("encryption_key") or ""))
    transport_parameters = job_records.session_transport_parameters(target_inventory)
    if transport_parameters:
        problem = disk_transport.transport_problem(
            transport_parameters["vsphere_transport"], library=disk_transport.parameters_library(transport_parameters)
        )
        common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=transport_parameters["vsphere_transport"])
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
            "firmware": requested_firmware,
            **({"disk_type": disk_provisioning} if disk_provisioning else {}),
            **({"encryption_key": encryption_key} if encryption_key else {}),
            **job_records.session_transport_parameters(target_inventory),
        },
        "result": {
            "progress": 0,
            "scenario": scenario,
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    skipped = _skipped_newer_points(payload, point)
    if skipped:
        task["warnings"] = [newer_points_warning(skipped, point)]
    mode_label = "In-place" if restore_mode == "in_place" else "Out-of-place"
    placement_text = ", ".join(f"{source} -> {target}" for source, target in sorted((datastore_placement or {}).items()))
    network_text = ", ".join(f"{source} -> {target}" for source, target in sorted((network_map or {}).items()))
    restore_summary = (
        f"{mode_label} recovery of {point.get('vm_name') or point.get('vm_id')} from restore point {point_id} "
        f"({restore_point_taken_at(point)}, {point_records._restore_point_type(point)}"
        + (f", copied {restore_point_copied_at(point)}" if restore_point_copied_at(point) else "")
        + f") to {target_vm_name} on "
        f"{target_inventory['name']}/{resolved_target_host_name}, storage {target_datastore_name}"
        + (f", datastore mapping {placement_text}" if placement_text and restore_mode != "in_place" else "")
        + (f", network mapping {network_text}" if network_text and restore_mode != "in_place" else "")
        + (", power on afterwards" if power_on else "")
    )
    return task, point, restore_summary


_RESTORE_START_LOCK = threading.Lock()


def _restore_onto_same_new_vm(parameters: dict[str, Any]) -> dict[str, Any] | None:
    if parameters.get("restore_mode") == "in_place":
        return None
    name = str(parameters.get("target_vm_name") or "").casefold()
    inventory_id = str(parameters.get("target_inventory_id") or "")
    for other in catalog_records(TASKS):
        other_parameters = other.get("parameters") if isinstance(other.get("parameters"), dict) else {}
        if (
            other.get("task_type") == "restore"
            and common._session_state(other) in _ACTIVE_SESSION_STATES
            and other_parameters.get("restore_mode") != "in_place"
            and str(other_parameters.get("target_inventory_id") or "") == inventory_id
            and str(other_parameters.get("target_vm_name") or "").casefold() == name
        ):
            return other
    return None


def restore_start(payload: dict[str, Any]) -> dict[str, Any]:
    task, point, restore_summary = plan_restore_session(payload)
    parameters = task["parameters"]
    session_records._append_task_log(
        task, level="info", message=f"Queued restore session for restore point {parameters['point_id']}", component="session"
    )
    session_records._append_task_log(task, level="info", message=restore_summary, component="session")
    LOGGER.info("Restore session %s queued: %s", task["id"], restore_summary)
    for warning in task.get("warnings") or []:
        session_records._append_task_log(task, level="warn", message=warning["message"], component="session")
        LOGGER.warning("Restore session %s: %s", task["id"], warning["message"])
    with _RESTORE_START_LOCK:
        running = _restore_onto_same_new_vm(parameters)
        common._ensure(
            running is None,
            409,
            "restore_target_busy",
            f"A restore onto {parameters.get('target_vm_name')} is already running (session {(running or {}).get('id')}): "
            "wait for it to end, or restore under another name",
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


_MOVED_TO = {
    "python.srv.services.engine.constants": (
        "BACKUP_KEEPING_JOB_TYPES",
        "BACKUP_READER_FOLDER_MODE",
        "CHAIN_READER_TYPES",
        "COPY_JOB_FIELDS",
        "COPY_SHARED_KEYS",
        "DEFAULT_REPOSITORY_MARK",
        "EXECUTION_REASONS",
        "EXECUTION_TYPES",
        "INITIAL_REPOSITORY_MARK",
        "JOB_TYPES",
        "MAX_IMMUTABILITY_RETENTION_DAYS",
        "POINTS_LEAVING",
        "POINT_CHAIN_BROKEN",
        "POINT_CORRUPT",
        "POINT_DELETING",
        "POINT_MISSING",
        "PRODUCT_STORAGE_MODE",
        "REPO_TYPES",
        "SESSION_PAGE_DEFAULT",
        "SESSION_PAGE_LIMIT_MAX",
        "SESSION_STATES",
        "TASK_TYPES",
    ),
    "python.srv.services.engine.server_time": (
        "ZONEINFO_ROOT",
        "_effective_timezone_name",
        "_load_timezone",
        "_local_zoneinfo_name",
        "_now_utc",
        "_parse_dt",
        "_server_timezone_aliases",
        "_server_timezone_name",
        "server_timezone",
    ),
    "python.srv.services.engine.common": (
        "ASCII_NAME_PATTERN",
        "LINE_BREAKING_CATEGORIES",
        "MAX_LONG_TEXT_LENGTH",
        "MAX_NAME_LENGTH",
        "MAX_TEXT_LENGTH",
        "NO_CONTROL_CHARS_PATTERN",
        "PRINTABLE_ASCII_PATTERN",
        "_current_name",
        "_description_value",
        "_ensure",
        "_ensure_ascii_name",
        "_ensure_ascii_text",
        "_ensure_description_text",
        "_find_by_id",
        "_find_by_name",
        "_get_required",
        "_json_clone",
        "_repository_name_for",
        "_safe_int",
        "_session_state",
        "_sort_key",
        "_split_csv",
        "_validate_text_fields",
        "resolve_selector",
    ),
    "python.srv.services.engine.schedules": (
        "CRON_PATTERN",
        "CRON_WEEKDAY_NAMES",
        "DAY_ALIASES",
        "DAY_ORDER",
        "DAY_TO_INDEX",
        "DAY_TO_LONG_NAME",
        "DURATION_PATTERN",
        "LONG_TO_DAY",
        "TIME_PATTERN",
        "_cron_field_values",
        "_day_values_to_long_names",
        "_duration_to_minutes",
        "_format_interval_minutes",
        "_localize",
        "_normalize_day_list",
        "_normalize_schedule_text",
        "_parse_hhmm",
        "_render_schedule_summary",
        "_repeated_hour_start",
        "_schedule_dto",
        "_title_day",
        "normalize_schedule_payload",
        "schedule_latest_next_run",
        "schedule_next_run",
        "schedule_today_matches_days",
        "validate_cron_expression",
    ),
    "python.srv.services.engine.system_info": (
        "CATALOG_SNAPSHOT_FORMAT_VERSION",
        "CONFIGURATION_EXPORT_ALLOWLIST",
        "DEFAULT_SERVER_DEFAULTS_FILE",
        "PACKAGE_QUERY_TIMEOUT_SECONDS",
        "PRODUCT_NAME",
        "PRODUCT_VERSION",
        "SECRET_CONFIGURATION_KEY_PARTS",
        "SERVER_DEFAULTS_FILE_ENV_VAR",
        "SERVER_PACKAGE_NAME",
        "_URI_CREDENTIALS_PATTERN",
        "_linux_os_pretty_name",
        "_read_env_defaults_file",
        "_server_defaults_file_candidates",
        "_system_memory_gb",
        "_system_uptime_seconds",
        "configuration_without_secrets",
        "installed_package_versions",
        "product_version",
        "snapshot_configuration",
        "system_health",
        "system_info",
        "system_version",
    ),
    "python.srv.services.engine.vm_platforms": (
        "_CSV_PATH",
        "_DRIVE_PATH",
        "_PLATFORM_LABELS",
        "_POINT_KIND_TO_INVENTORY_TYPE",
        "_PVE_VOLUME",
        "_UNC_PATH",
        "_capacity_bytes_from_disk_entry",
        "_inventory_platform_label",
        "_parse_datastore_path_parts",
        "_parse_windows_storage_path",
        "_point_inventory_type",
        "_point_platform_label",
        "_restore_target_kind_matches",
    ),
    "python.srv.services.engine.inventory_records": (
        "INVENTORY_TEXT_FIELDS",
        "_inventory_record_for_update",
        "_inventory_vm_name_exists",
        "_resolve_inventory_vm_records",
        "list_inventory_records",
        "normalize_inventory_record",
        "resolve_inventory",
    ),
    "python.srv.services.engine.job_records": (
        "DEFAULT_RETENTION_MIN_FULLS",
        "DEFAULT_VERIFY_WHOLE_CHAIN_EVERY",
        "DERIVED_FULL_SCHEDULE_TIME",
        "DERIVED_FULL_SCHEDULE_TIMEZONE",
        "EXECUTION_SCHEDULE_FIELDS",
        "MAX_BANDWIDTH_LIMIT_MIB",
        "MAX_GFS_COUNTS",
        "MAX_RETENTION_DAYS",
        "MAX_RETENTION_MIN_FULLS",
        "MAX_VERIFY_WHOLE_CHAIN_EVERY",
        "MIN_ENCRYPTION_KEY_CLASSES",
        "MIN_ENCRYPTION_KEY_LENGTH",
        "MIN_WHOLE_RUN_MINUTES",
        "TASK_PARAMETER_CHOICES",
        "VERIFY_SETTING_KEYS",
        "WHOLE_RUN_REASONS",
        "_coerce_gfs_enabled",
        "_daily_schedule_from_request",
        "_earliest_next_run",
        "_encryption_key_classes",
        "_ensure_encryption_key_strength",
        "_ensure_full_backup_schedule",
        "_ensure_known_timezone",
        "_ensure_unique_vms",
        "_execution_schedule_next_run",
        "_execution_schedule_state_key",
        "_execution_schedule_with_state",
        "_has_full_backup_schedule",
        "_job_has_a_schedule",
        "_job_is_enabled",
        "_known_encryption_keys",
        "_merge_task_parameters",
        "_normalize_execution_schedule",
        "_normalized_encryption_keys",
        "_persist_canonical_job",
        "_record_encryption_key",
        "_recovered_from",
        "_requested_execution_schedule_state",
        "_schedule_from_legacy_days",
        "_schedule_from_request",
        "_schedule_runs",
        "_schedule_weekdays",
        "_time_of_day_in_schedule_timezone",
        "_validate_gfs_counts",
        "_validate_retention_days",
        "_validate_retention_min_fulls",
        "_validate_task_parameters",
        "_whole_number",
        "job_effective_policy",
        "job_run_record",
        "normalize_job_record",
        "normalized_job_records",
        "recovered_job_unconfirmed",
        "resolve_job",
        "session_transport_parameters",
        "stored_retention_min_fulls",
        "stored_slot_next_run",
        "verify_schedule_view",
        "verify_settings_from_request",
    ),
    "python.srv.services.engine.point_records": (
        "CLOCK_SKEW_TOLERANCE",
        "_GFS_FORCED_REASONS",
        "_apply_gfs_marks",
        "_backup_points_newest_first",
        "_backup_points_raw",
        "_chain_base_mismatch_message",
        "_chain_base_mismatches",
        "_chain_id_for_point",
        "_descendant_ids",
        "_encryption_differs_from_point",
        "_find_restore_point_placement",
        "_gfs_forced",
        "_latest_successful_point",
        "_point_manifest",
        "_point_period_key",
        "_points_by_parent",
        "_points_for_job_vm_repo",
        "_repository_chain_points",
        "_repository_latest_points",
        "_resolve_restore_manifest_path",
        "_resolve_restore_source_point",
        "_restore_point_artifact",
        "_restore_point_is_available",
        "_restore_point_matches_backup",
        "_restore_point_matches_inventory",
        "_restore_point_matches_vm",
        "_restore_point_placements",
        "_restore_point_size_bytes",
        "_restore_point_type",
        "_segment_points",
        "_select_restore_point_placement",
        "damaged_chain_points",
        "grouped_backup_points",
        "normalize_backup_point",
        "normalized_backup_points",
        "restore_point_to_dto",
    ),
    "python.srv.services.engine.repository_records": (
        "NFS_PATTERN",
        "REPOSITORY_TEXT_FIELDS",
        "S3_EDIT_FIELDS",
        "SMB_PATTERN",
        "_IPV4_ADDRESS",
        "_S3_BUCKET_NAME",
        "_build_repository_path",
        "_build_s3_repository_path",
        "_coerce_bool_value",
        "_default_repository_for_job",
        "_jobs_referencing_repository_id",
        "_local_path_permissions",
        "_local_repository_permission_warnings",
        "_normalize_s3_configuration",
        "_raw_s3_payload",
        "_reader_refuses_folder_mode",
        "_s3_edit_given",
        "_service_account_name",
        "_share_folder_mode_problem",
        "_split_repository_address",
        "_tighten_mode_hint",
        "_validate_s3_configuration",
        "_world_writable_repository_message",
        "is_initial_repository_metadata",
        "item_is_managed_mount",
        "list_repository_records",
        "normalize_repository_record",
        "repository_catalog_summary",
        "repository_supports_synthetic",
        "resolve_repository",
        "s3_bucket_name_problem",
        "s3_prefix_problem",
        "stored_repository",
    ),
    "python.srv.services.engine.encryption_keys": (
        "_job_current_key",
        "_job_key_by_id",
        "_point_is_encrypted",
        "_point_own_key",
        "_resolve_restore_encryption_key",
        "restore_point_key",
    ),
    "python.srv.services.engine.session_records": (
        "SESSIONS_PATH",
        "SESSION_TYPES",
        "STOPPED_BEFORE_START_MESSAGE",
        "_JOB_LOG_LINE",
        "_TERMINAL_SESSION_STATES",
        "_active_sessions_for_job",
        "_append_task_log",
        "_keep_job_name_on_sessions",
        "_replication_report",
        "_session_end",
        "_session_vm_names",
        "_sessions_link",
        "_started_after",
        "_synthetic_full_report",
        "_update_session_result",
        "deleted_job_name",
        "get_session",
        "get_session_log",
        "list_sessions",
        "list_sessions_page",
        "session_to_dto",
        "session_type_of",
        "stop_session",
    ),
    "python.srv.services.engine.catalog_snapshots": (
        "_ensure_export_password",
        "_snapshot_repository",
        "catalog_snapshot_archive",
        "export_catalog_snapshot",
        "import_catalog_snapshot",
        "list_catalog_snapshots",
    ),
    "python.srv.services.engine.s3_probes": (
        "_s3_connectivity_checks",
        "_s3_format_checks",
        "_s3_immutability_info_timeout",
        "_s3_immutability_probe_timeout",
        "_s3_probe_timeout",
        "s3_accepted_checks",
        "s3_bucket_is_reachable",
        "s3_bucket_open_error",
    ),
    "python.srv.services.engine.object_lock": (
        "OBJECT_LOCK_CHECK_MARGIN_SECONDS",
        "OBJECT_LOCK_UNAVAILABLE_HINT",
        "_applied_period_text",
        "_apply_immutability_to_existing_backups",
        "_assert_immutability_is_usable",
        "_assert_repository_supports_immutability",
        "_bucket_default_rule_text",
        "_immutability_effect_report",
        "_immutability_job_retention_warnings",
        "_immutability_summary",
        "_lock_end_held",
        "_object_lock_shortfall",
        "_restore_point_abr_targets",
        "_s3_immutability_checks",
        "_s3_object_lock_snapshot",
        "_validate_s3_immutability_config",
        "apply_immutability_to_existing_backups",
        "extend_segment_object_lock",
        "repository_actual_retention_days",
        "test_s3_immutability",
        "validate_s3_immutability_config",
        "verify_repository_immutability",
    ),
    "python.srv.services.engine.point_storage": (
        "_delete_backup_artifacts_from_point",
        "_delete_local_point_cache",
        "_delete_local_point_paths",
        "_ensure_share_mounted",
        "_find_overlapping_repository",
        "_find_overlapping_s3_repository",
        "_path_is_within_repository",
        "_point_artifact_locations",
        "_point_chain_parent_folder",
        "_point_repository_unmounted",
        "_point_session_folder",
        "_refuse_overlapping_s3_repository",
        "_repository_storage_roots",
        "_resolve_owning_repository_id",
        "_s3_storage_key",
        "_stored_backup_is_absent",
        "_stored_backup_names",
    ),
    "python.srv.services.engine.backup_tree": (
        "_aggregate_backup_health",
        "_chain_name",
        "_corrupt_behind",
        "_corruption_summary",
        "_ensure_backup_tree_child",
        "_finalize_backup_tree_node",
        "_new_backup_tree_node",
        "_normalize_backup_health",
        "_pending_deletion_summary",
        "_restore_candidate_from_point",
        "_restore_disabled_reason_for_kind",
        "_strip_backup_tree_internal_keys",
        "backup_chain_to_dto",
        "corrupt_point_message",
        "get_backup_chain",
        "list_backup_chains",
        "list_backup_tree",
    ),
    "python.srv.services.engine.chain_deletion": (
        "_ACTIVE_SESSION_STATES",
        "_RECYCLE_BIN_LOCK",
        "_chain_leftover_sessions",
        "_create_delete_session",
        "_deleting_point_message",
        "_deletion_due",
        "_discard_chain_leftovers",
        "_ensure_chain_not_read",
        "_mark_for_deletion",
        "_move_to_recycle_bin",
        "_point_repository_holds_immutable_backups",
        "_remove_emptied_point_folders",
        "_remove_empty_chain_folders",
        "_run_delete_session",
        "_sessions_reading_chain",
        "_undelete_conflicts",
        "_unmark_for_deletion",
        "delete_backup_chain",
        "delete_backup_chain_request",
        "purge_recycle_bin",
        "retry_pending_deletions",
        "sweep_deletions",
        "undelete_backup_chain",
    ),
    "python.srv.services.engine.chain_retention": (
        "_RETENTION_LOCK_REPORTED",
        "_job_chains",
        "_keep_points_others_still_need",
        "_missing_ancestor",
        "_point_object_lock",
        "_retention_dates",
        "_store_gfs_marks",
        "apply_retention_to_chain",
        "chain_clock_anomalies",
        "new_retention_report",
        "reconcile_repository_points",
        "run_job_retention",
    ),
    "python.srv.services.engine.chain_verify": (
        "HEALTHY_POINT_STATUSES",
        "VERIFY_ARTIFACT_TIMEOUT_SECONDS",
        "VERIFY_CONCURRENCY",
        "_VERIFY_RUNS",
        "_VERIFY_RUNS_LOCK",
        "_VerifyProgressTracker",
        "_create_verify_session",
        "_damaged_ancestor",
        "_imported_disk_folder",
        "_job_verify_targets",
        "_record_job_verify",
        "_run_job_verify",
        "_run_verify_session",
        "_verified_backup_health",
        "_verify_artifact_progress_reporter",
        "_verify_disk_artifact",
        "_verify_report_summary",
        "_verify_repository_backup_health",
        "_verify_session_cancel_requested",
        "apply_verify_marks",
        "job_verify_running",
        "newest_restore_path",
        "run_job_verify",
        "verify_backup_chain",
        "verify_backup_chain_request",
    ),
    "python.srv.services.engine.repository_checks": (
        "_assert_bucket_creation_is_sensible",
        "_assert_repository_is_usable",
        "_backup_folder_mode_problem",
        "_ensure_appliance_folder",
        "_ensure_mountable_share",
        "_ensure_smb_repository_share",
        "_reject_insecure_local_repository_path",
        "_repository_backup_folders",
        "_repository_connection_identity",
        "_repository_registration_checks",
        "_repository_storage_location_mismatch",
        "_repository_verification_result",
        "_stat_operator_path",
        "_test_mounted_smb_share",
        "_verification_summary",
        "_verify_local_repository",
        "_verify_remote_repository",
        "_verify_s3_repository",
        "_with_session_lock_check",
        "_with_share_account",
        "narrow_repository_folder",
        "test_s3_connection",
        "test_smb_connection",
    ),
    "python.srv.services.engine.chain_import": (
        "_ImportSession",
        "_LOCK_PROBE_PREFIX",
        "_NOT_SESSION_FOLDERS",
        "_import_location",
        "_import_session",
        "_imported_parent_point",
        "_imported_point_at",
        "_is_session_folder_name",
        "_manifest_parent_folder",
        "_previous_session_in_chain",
        "_read_import_manifest",
        "_same_folder",
        "_sessions_under",
        "import_backup_chain",
        "import_backup_request",
        "sessions_not_in_catalog",
    ),
    "python.srv.core.credential_encryption": (
        "credential_key_problem",
    ),
    "python.srv.core.mongo_db_wrapper": (
        "BACKUPS",
        "delete_backup",
        "persist_backup",
    ),
    "python.srv.core.storage_tool": (
        "StorageToolError",
        "apply_repository_immutability",
        "disk_tool_supports_retention_till",
        "list_disk_tool_backups",
        "list_repository_names",
        "probe_repository_access",
        "read_storage_backup_info",
        "remove_disk_tool_backup",
        "s3_endpoint_connect_error",
        "verify_disk_tool_backup",
    ),
    "python.srv.core.subprocess_util": (
        "run_capped",
    ),
    "python.srv.services": (
        "audit_service",
        "clock_guard",
    ),
    "python.srv.services.share_mount": (
        "read_mounts",
        "share_mount_check",
        "unmounted_share_message",
    ),
}
_OWNER_OF = {name: owner for owner, names in _MOVED_TO.items() for name in names}


def __getattr__(name: str) -> Any:
    owner = _OWNER_OF.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(owner), name)


class _ForwardingModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _OWNER_OF:
            raise AttributeError(f"{name} moved to {_OWNER_OF[name]}; set or patch it there")
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _OWNER_OF:
            raise AttributeError(f"{name} moved to {_OWNER_OF[name]}; delete or patch it there")
        super().__delattr__(name)


sys.modules[__name__].__class__ = _ForwardingModule
