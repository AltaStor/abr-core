# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlparse

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.services.api_errors import api_error
from python.srv.services.engine import (
    common,
    inventory_records,
    point_records,
    vm_platforms,
)

LOGGER = logging.getLogger(__name__)


# Hyper-V's "dynamic" VHDX (and a differencing chain, restored as one dynamic
# disk) grows with its data the way a thin VMDK does.
_THIN_PROVISIONING_REQUESTS = {"thin", "thin-provisioned", "thin_provisioned", "vmfs_thin", "dynamic"}

_THIN_SOURCE_DISK_TYPES = {"vmfs_thin", "vmfs_sparse", "monolithic_sparse", "split_sparse", "dynamic", "differencing"}

_WHOLE_DISK_BACKUP_MODES = {"full", "incremental-full-fallback"}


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


def _load_restore_manifest_record(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    try:
        return session_manifests.restore_manifest(point)
    except session_manifests.ManifestNotFound:
        LOGGER.debug("No manifest of restore point %s is found; falling back to discovered metadata", point.get("id"))
    except session_manifests.ManifestUnreadable as exc:
        LOGGER.warning("Unable to load the restore manifest of point %s: %s", point.get("id"), exc)
    return {}


def ensure_own_disk_files(point: dict[str, Any]) -> None:
    from python.srv.services import session_manifests

    found = session_manifests.foreign_restore_files(point)
    if found:
        LOGGER.warning("Restore of restore point %s refused: %s", point.get("id"), " ".join(found))
        raise api_error(
            409,
            "restore_point_foreign_files",
            "Restore point is not available for restore: " + " ".join(found),
            point_id=str(point.get("id") or ""),
        )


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
    resources = _inventory_resources_by_type(inventory_id, resource_type)
    for resource in resources if external_selector else []:
        if str(resource.get("external_id") or "") == external_selector:
            return resource
    for resource in resources if name_selector else []:
        if str(resource.get("name") or "").strip().lower() == name_selector:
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


def _mac_address(value: Any) -> str:
    """The MAC address of an adapter; empty for the zeros Hyper-V gives one with a dynamic address that never ran."""
    text = str(value or "").strip()
    return text if re.sub(r"[^0-9A-Fa-f]", "", text).strip("0") else ""


def _source_network_fallbacks(manifest_vm_config: dict[str, Any], discovered_nics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    manifest_adapters = manifest_vm_config.get("network_adapters") if isinstance(manifest_vm_config.get("network_adapters"), list) else []
    nic_count = max(len(manifest_adapters), len(discovered_nics))
    adapters = []
    for index in range(nic_count):
        manifest_adapter = manifest_adapters[index] if index < len(manifest_adapters) and isinstance(manifest_adapters[index], dict) else {}
        discovered = discovered_nics[index] if index < len(discovered_nics) else None
        payload = discovered.get("payload") if isinstance(discovered, dict) and isinstance(discovered.get("payload"), dict) else {}
        recorded_mac = _mac_address(manifest_adapter.get("mac_address") or manifest_adapter.get("mac"))
        inventory_mac = _mac_address(payload.get("mac"))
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
    platform = vm_platforms._point_inventory_type(point)
    if platform not in ("vsphere", "hyper-v"):
        return f"Keeping the MAC addresses is not supported for {vm_platforms._point_platform_label(point)} restore points yet"
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    adapters = [adapter for adapter in vm_config.get("network_adapters") or [] if isinstance(adapter, dict)]
    if not adapters:
        return "This restore point records no network adapters, so there are no MAC addresses to keep"
    if platform == "hyper-v":
        # Hyper-V gives an adapter with a dynamic address one only when the VM first runs; until then it has zeros.
        unset = [
            str(adapter.get("label") or f"Network adapter {index}")
            for index, adapter in enumerate(adapters, 1)
            if not _mac_address(adapter.get("mac"))
        ]
        if unset:
            return (
                f"This restore point records no MAC address for {', '.join(unset)} (the VM had not run with it), "
                "so it cannot keep them; restore it without keeping the MAC addresses"
            )
        return None
    without = [str(adapter.get("label") or f"Network adapter {index}") for index, adapter in enumerate(adapters, start=1) if not str(adapter.get("mac") or "").strip()]
    if without and any("model" in adapter for adapter in adapters):
        return (
            f"This restore point records no MAC address for {', '.join(without)} (the VM had not been powered on "
            "with it), so it cannot keep them; restore it without keeping the MAC addresses"
        )
    if without:
        return (
            "This restore point was made before MAC addresses were recorded in backups, so it cannot keep "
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


def _restore_target_datastore_id(inventory_id: str, datastore_name: str, host_id: str | None = None) -> str:
    if host_id:
        return f"{inventory_id}::host::{host_id}::datastore::{datastore_name}"
    return f"{inventory_id}::datastore::{datastore_name}"


def _node_local_datastores(inventory_id: str) -> set[str]:
    hosts_by_name: dict[str, set[str]] = {}
    shared: set[str] = set()
    local: set[str] = set()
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
            hosts_by_name.setdefault(name, set()).add(host_id)
            capacity = capacity_by_name.get(name)
            if isinstance(capacity, dict) and "shared" in capacity:
                (shared if capacity.get("shared") else local).add(name)
    return {name for name, hosts in hosts_by_name.items() if len(hosts) > 1 and name in local and name not in shared}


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
    node_local = _node_local_datastores(inventory_id)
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
                    _restore_target_datastore_id(
                        inventory_id, str(item).strip(), host_id if str(item).strip() in node_local else None
                    )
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
    node_local = _node_local_datastores(inventory_id)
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
            datastore_id = _restore_target_datastore_id(inventory_id, name, host_id if name in node_local else None)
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


def _datastore_name_in_id(inventory_id: str, identifier: str) -> str | None:
    plain = f"{inventory_id}::datastore::"
    if identifier.startswith(plain):
        return identifier[len(plain):]
    per_host = f"{inventory_id}::host::"
    if identifier.startswith(per_host) and "::datastore::" in identifier[len(per_host):]:
        return identifier[len(per_host):].split("::datastore::", 1)[1]
    return None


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
    host_id = str(host.get("external_id") or host.get("name") or "")
    named = _datastore_name_in_id(inventory_id, identifier)
    candidates = [
        datastore
        for datastore in _build_restore_target_datastores(inventory_id)
        if identifier == str(datastore.get("id") or "")
        or named == str(datastore.get("name") or "")
        or identifier.lower() == str(datastore.get("name") or "").lower()
    ]
    if candidates:
        datastore = next((item for item in candidates if host_id in set(item.get("host_ids") or [])), candidates[0])
        datastore_name = str(datastore.get("name") or "")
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
