# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the catalog keeps of a session's manifest with its restore point, in one shape for every hypervisor.

The writers of vSphere, Hyper-V and Proxmox VE, backup copies and synthetic fulls each put the facts of their platform
into the manifest under their own keys. The restore point record keeps the useful part of it as details: the VM, the
backup, its encryption, sizes and disks, and what only one platform has, under the same keys for all of them. The
whole manifest stays in the catalog's collection manifests and in the repository; the details are what lists,
reports and the rebuild read without loading it.
"""

from __future__ import annotations

from typing import Any

DETAILS_VERSION = 1

# The kinds a manifest names its hypervisor with
KIND_VSPHERE = "vcenter"
KIND_HYPERV = "hyper-v"
KIND_PVE = "proxmox-ve"
KINDS = {
    "vcenter": KIND_VSPHERE,
    "vsphere": KIND_VSPHERE,
    "hyper-v": KIND_HYPERV,
    "hyperv": KIND_HYPERV,
    "proxmox-ve": KIND_PVE,
    "pve": KIND_PVE,
}

# How each platform tracks the blocks changed since the previous backup
CHANGE_TRACKING = {KIND_VSPHERE: "cbt", KIND_HYPERV: "rct", KIND_PVE: "dirty-bitmap"}

# Keys the details take from the manifest itself; whatever else a platform writes at the top goes under platform
_COMMON_KEYS = frozenset(
    {
        "format_version",
        "operation",
        "point_id",
        "task_id",
        "session",
        "parent_session",
        "parent_point_id",
        "parent_manifest_path",
        "manifest_path",
        "job_id",
        "job_name",
        "job_type",
        "hypervisor_id",
        "hypervisor_kind",
        "inventory_id",
        "inventory_name",
        "inventory_kind",
        "repository_id",
        "repository_name",
        "repository_type",
        "repository_storage_path",
        "storage_mode",
        "backup_root",
        "server_id",
        "chain_id",
        "vm_name",
        "vm_external_id",
        "vm_config",
        "backup_mode",
        "resolved_backup_type",
        "resolved_backup_reason",
        "incremental",
        "differential",
        "consistency",
        "consistency_reason",
        "consistency_requested",
        "cbt_enabled",
        "snapshot_name",
        "snapshot_moref",
        "compression_level",
        "compression_ratio",
        "encryption_enabled",
        "encryption_algorithm",
        "encryption_key_id",
        "service_type",
        "processed_bytes",
        "transferred_bytes",
        "logical_bytes",
        "disk_count",
        "disks",
        "skipped_disks",
        "excluded_disks",
        "warnings",
        "created_at",
        "copy_source",
        "storage_layout",
        "unchanged",
        "pve",
    }
)

# The platform keys of a vSphere manifest that tell how the session read the disks
_VSPHERE_PLATFORM_KEYS = (
    "transport_mode",
    "vsphere_transport",
    "query_changed_areas_only",
    "incremental_fallback_full",
    "incremental_fallback_metadata",
    "incremental_full_fallback_used",
    "incremental_metadata_fallback_used",
    "vm_config_changed_full_required",
    "vm_config_change_reason",
)


def hypervisor_kind(manifest: dict[str, Any]) -> str:
    """The hypervisor kind a manifest names, as inventories name it: vcenter, hyper-v or proxmox-ve."""
    raw = str(manifest.get("hypervisor_kind") or manifest.get("inventory_kind") or "").strip().lower()
    return KINDS.get(raw, raw)


def _text(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    return text or None


def _int(value: Any) -> int | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _float(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def smbios_uuid(manifest: dict[str, Any]) -> str:
    """The SMBIOS UUID of a Proxmox VE guest as its configuration in the manifest names it, or empty."""
    from python.srv.plugins.pve.pve import guest_config_smbios_uuid

    vm_config = _dict(manifest.get("vm_config"))
    return guest_config_smbios_uuid(vm_config.get("guest_config"))


def _network_adapters(vm_config: dict[str, Any]) -> list[dict[str, Any]]:
    adapters = []
    for adapter in _list(vm_config.get("network_adapters")):
        if not isinstance(adapter, dict):
            continue
        adapters.append(
            {
                "label": _text(adapter.get("label") or adapter.get("name")),
                "network": _text(adapter.get("network") or adapter.get("switch_name")),
                "mac_address": _text(adapter.get("mac_address") or adapter.get("mac")),
                "model": _text(adapter.get("model") or adapter.get("type")),
                "vlan": adapter.get("vlan"),
                "connected": _bool(adapter.get("connected")),
            }
        )
    return adapters


def _vm(manifest: dict[str, Any], kind: str) -> dict[str, Any]:
    vm_config = _dict(manifest.get("vm_config"))
    pve = _dict(manifest.get("pve"))
    uuid = _text(vm_config.get("instance_uuid"))
    if kind == KIND_PVE:
        uuid = smbios_uuid(manifest) or uuid
    return {
        "name": _text(manifest.get("vm_name") or vm_config.get("name")),
        "external_id": _text(manifest.get("vm_external_id") or manifest.get("vm_id") or vm_config.get("vmid")),
        "uuid": uuid,
        "guest_os": _text(vm_config.get("guest_os")),
        "guest_id": _text(vm_config.get("guest_id") or _dict(vm_config.get("config")).get("ostype")),
        "firmware": _text(vm_config.get("firmware")),
        "generation": _int(vm_config.get("generation")),
        "version": _text(vm_config.get("version")),
        "num_cpu": _int(vm_config.get("num_cpu")),
        "memory_mb": _int(vm_config.get("memory_mb")),
        "power_state": _text(vm_config.get("power_state") or pve.get("power_state")),
        "secure_boot": _bool(vm_config.get("secure_boot_enabled")),
        "tpm": _bool(vm_config.get("tpm_enabled")),
        "host": _text(
            vm_config.get("source_host") or vm_config.get("node") or pve.get("node") or manifest.get("source_node")
        ),
        "cluster": _text(manifest.get("cluster_name")),
        "network_adapters": _network_adapters(vm_config),
    }


def _change_tracking(manifest: dict[str, Any], kind: str) -> dict[str, Any]:
    disks = [disk for disk in _list(manifest.get("disks")) if isinstance(disk, dict)]
    reference = None
    if kind == KIND_HYPERV:
        reference = _text(manifest.get("reference_point_id"))
    elif kind == KIND_PVE:
        reference = next((_text(disk.get("change_id")) for disk in disks if _text(disk.get("change_id"))), None)
    enabled = manifest.get("cbt_enabled")
    return {
        "enabled": bool(enabled) if enabled is not None else any(_text(disk.get("change_id")) for disk in disks),
        "method": CHANGE_TRACKING.get(kind),
        "reference": reference,
    }


def _snapshot(manifest: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind == KIND_HYPERV:
        return {
            "name": _text(manifest.get("checkpoint_id") or manifest.get("snapshot_name")),
            "id": _text(manifest.get("checkpoint_id")),
        }
    if kind == KIND_PVE:
        pve = _dict(manifest.get("pve"))
        return {"name": _text(pve.get("archive")), "id": _text(pve.get("upid"))}
    return {"name": _text(manifest.get("snapshot_name")), "id": _text(manifest.get("snapshot_moref"))}


def _transport(manifest: dict[str, Any], kind: str) -> str | None:
    if kind == KIND_VSPHERE:
        return _text(manifest.get("transport_mode") or manifest.get("vsphere_transport"))
    if kind == KIND_PVE:
        return "vzdump"
    if kind == KIND_HYPERV:
        return "wmi"
    return None


def _capacity_bytes(disk: dict[str, Any]) -> int | None:
    capacity = _int(disk.get("capacity_bytes") or disk.get("configured_bytes"))
    if capacity:
        return capacity
    gigabytes = _float(disk.get("capacity_gb"))
    return int(round(gigabytes * (1 << 30))) if gigabytes else None


def _controller(disk: dict[str, Any]) -> dict[str, Any] | None:
    kind = _text(disk.get("controller_type"))
    bus = _int(disk.get("controller_bus") if disk.get("controller_bus") is not None else disk.get("controller_number"))
    unit = _int(disk.get("unit_number") if disk.get("unit_number") is not None else disk.get("controller_location"))
    if kind is None and bus is None and unit is None:
        return None
    return {"type": kind, "bus": bus, "unit": unit}


def disk_details(disk: dict[str, Any], position: int) -> dict[str, Any]:
    """One disk of a session, as the details keep it for every platform."""
    name = _text(disk.get("drive") or disk.get("slot") or disk.get("disk_label")) or f"disk {position}"
    uuid = _text(disk.get("uuid"))
    if uuid and uuid.lower() in {"n/a", "none", "null", "unknown"}:
        uuid = None
    return {
        "name": name,
        "label": _text(disk.get("disk_label")),
        "index": _int(disk.get("index")) or position,
        "backup_name": _text(disk.get("abr_backup_name")),
        "store_mode": _text(disk.get("store_mode")),
        "uuid": uuid,
        "drive": _text(disk.get("drive") or disk.get("slot")),
        "datastore_path": _text(disk.get("datastore_path")),
        "storage": _text(disk.get("storage")),
        "format": _text(disk.get("format")),
        "controller": _controller(disk),
        "capacity_bytes": _capacity_bytes(disk),
        "logical_sector_size": _int(disk.get("logical_sector_size")),
        "physical_sector_size": _int(disk.get("physical_sector_size")),
        "stored_bytes": _int(disk.get("stored_bytes")),
        "logical_bytes": _int(disk.get("logical_bytes")),
        "compression_ratio": _float(disk.get("compression_ratio")),
        "change_id": _text(disk.get("change_id")),
    }


def _platform(manifest: dict[str, Any], kind: str) -> dict[str, Any]:
    platform: dict[str, Any] = {"kind": kind or None}
    if kind == KIND_PVE:
        pve = _dict(manifest.get("pve"))
        platform.update(
            {
                "node": _text(pve.get("node")),
                "upid": _text(pve.get("upid")),
                "archive": _text(pve.get("archive")),
                "provider_version": _text(pve.get("provider_version")),
                "config_digest": _text(pve.get("config_digest")),
                "firewall_digest": _text(pve.get("firewall_digest")),
                "unchanged_since": _text(pve.get("unchanged_since")),
                "smbios_uuid": smbios_uuid(manifest) or None,
            }
        )
    elif kind == KIND_HYPERV:
        platform.update(
            {
                "node": _text(manifest.get("source_node")),
                "cluster": _text(manifest.get("cluster_name")),
                "checkpoint_id": _text(manifest.get("checkpoint_id")),
                "reference_point_id": _text(manifest.get("reference_point_id")),
                "consistency_requested": _text(manifest.get("consistency_requested")),
            }
        )
    elif kind == KIND_VSPHERE:
        platform.update({key: manifest.get(key) for key in _VSPHERE_PLATFORM_KEYS if key in manifest})
        platform["snapshot_moref"] = _text(manifest.get("snapshot_moref"))
    # Whatever else the platform wrote at the top of its manifest is kept as it is
    for key, value in manifest.items():
        if key in _COMMON_KEYS or key in platform or key in _VSPHERE_PLATFORM_KEYS:
            continue
        if key in {"checkpoint_id", "reference_point_id", "source_node", "cluster_name"}:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            platform[key] = value
    return platform


def point_details(manifest: dict[str, Any] | None) -> dict[str, Any] | None:
    """The details of a restore point from its session's manifest, the same keys for every hypervisor.

    None when there is no manifest to take them from.
    """
    if not isinstance(manifest, dict) or not manifest:
        return None
    kind = hypervisor_kind(manifest)
    disks = [disk for disk in _list(manifest.get("disks")) if isinstance(disk, dict)]
    copy_source = _dict(manifest.get("copy_source"))
    skipped = [item for item in _list(manifest.get("skipped_disks")) if isinstance(item, dict)]
    excluded = [item for item in _list(manifest.get("excluded_disks")) if isinstance(item, dict)]
    fallbacks = [
        key
        for key in (
            "incremental_full_fallback_used",
            "incremental_metadata_fallback_used",
            "vm_config_changed_full_required",
        )
        if manifest.get(key)
    ]
    return {
        "version": DETAILS_VERSION,
        "manifest_format": _int(manifest.get("format_version")) or 1,
        "server_id": _text(manifest.get("server_id")),
        "task_id": _text(manifest.get("task_id")),
        "session": _text(manifest.get("session")),
        "parent_session": _text(manifest.get("parent_session")),
        "parent_point_id": _text(manifest.get("parent_point_id")),
        "chain_id": _text(manifest.get("chain_id")),
        "job": {
            "id": _text(manifest.get("job_id")),
            "name": _text(manifest.get("job_name")),
            "type": _text(manifest.get("job_type")),
        },
        "inventory": {
            "id": _text(manifest.get("inventory_id") or manifest.get("hypervisor_id")),
            "name": _text(manifest.get("inventory_name")),
            "kind": kind or None,
        },
        "repository": {
            "id": _text(manifest.get("repository_id")),
            "name": _text(manifest.get("repository_name")),
            "type": _text(manifest.get("repository_type") or manifest.get("storage_mode")),
        },
        "service_type": _text(manifest.get("service_type")),
        "vm": _vm(manifest, kind),
        "backup": {
            "type": _text(manifest.get("resolved_backup_type")),
            "reason": _text(manifest.get("resolved_backup_reason")),
            "mode": _text(manifest.get("backup_mode")),
            "differential": bool(manifest.get("differential")),
            "unchanged": bool(manifest.get("unchanged")),
            "consistency": _text(manifest.get("consistency")),
            "consistency_reason": _text(manifest.get("consistency_reason")),
            "consistency_requested": _text(manifest.get("consistency_requested")),
            "change_tracking": _change_tracking(manifest, kind),
            "snapshot": _snapshot(manifest, kind),
            "transport": _transport(manifest, kind),
            "fallbacks": fallbacks,
        },
        "encryption": {
            "enabled": bool(manifest.get("encryption_enabled")),
            "algorithm": manifest.get("encryption_algorithm"),
            "key_id": _int(manifest.get("encryption_key_id")),
        },
        "sizes": {
            "processed_bytes": _int(manifest.get("processed_bytes")),
            "transferred_bytes": _int(manifest.get("transferred_bytes")),
            "logical_bytes": _int(manifest.get("logical_bytes")),
            "compression_ratio": _float(manifest.get("compression_ratio")),
            "compression_level": _int(manifest.get("compression_level")),
        },
        "disks": [disk_details(disk, position) for position, disk in enumerate(disks, start=1)],
        "skipped_disks": skipped,
        "excluded_disks": excluded,
        "copy_source": dict(copy_source) or None,
        "platform": _platform(manifest, kind),
        "warnings": [str(item) for item in _list(manifest.get("warnings")) if str(item or "").strip()],
        "created_at": _text(manifest.get("created_at")),
    }


def record_fields(manifest: dict[str, Any] | None) -> dict[str, Any]:
    """The fields of a restore point record that a format 2 manifest adds to what the catalog kept before:
    the details, the server that wrote the session, the job type and the parent's session folder."""
    details = point_details(manifest)
    if details is None:
        return {}
    fields: dict[str, Any] = {"details": details}
    if details["server_id"]:
        fields["server_id"] = details["server_id"]
    if details["job"]["type"]:
        fields["job_type"] = details["job"]["type"]
    if details["inventory"]["kind"]:
        fields["inventory_kind"] = details["inventory"]["kind"]
    return fields
