# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from python.srv.services.engine import common
from python.srv.services.inventory_management import inventory_type_from_record

_PLATFORM_LABELS = {"vsphere": "VMware", "hyper-v": "Hyper-V", "proxmox-ve": "Proxmox VE", "xcp-ng": "XCP-ng"}
_POINT_KIND_TO_INVENTORY_TYPE = {"vcenter": "vsphere", "hyper-v": "hyper-v", "proxmox-ve": "proxmox-ve"}

_CSV_PATH = re.compile(r"^([A-Za-z]:\\ClusterStorage\\[^\\]+)(?:\\(.*))?$", re.IGNORECASE)
_DRIVE_PATH = re.compile(r"^([A-Za-z]:)(?:\\(.*))?$")
_UNC_PATH = re.compile(r"^(\\\\[^\\]+\\[^\\]+)(?:\\(.*))?$")
# A Proxmox VE volume ID: a storage of two characters or more, which a Windows drive letter is not, and its volume.
_PVE_VOLUME = re.compile(r"^([A-Za-z][A-Za-z0-9_.-]*[A-Za-z0-9]):([^/\\:]\S*)$")


def _capacity_bytes_from_disk_entry(disk: dict[str, Any]) -> int | None:
    direct = common._safe_int(disk.get("capacity_bytes"))
    if direct is not None and direct >= 0:
        return direct

    # "capacity_gb" is vCenter's field name; "size_gb" is what the generic /
    # simulated hypervisor discovery uses for the same value.
    capacity_gb = disk.get("capacity_gb", disk.get("size_gb"))
    if capacity_gb not in (None, ""):
        try:
            return int(float(capacity_gb) * 1024 * 1024 * 1024)
        except (TypeError, ValueError):
            return None

    capacity_mb = disk.get("capacity_mb")
    if capacity_mb not in (None, ""):
        try:
            return int(float(capacity_mb) * 1024 * 1024)
        except (TypeError, ValueError):
            return None
    return None


def platform_of_kind(hypervisor_kind: Any) -> str | None:
    return _POINT_KIND_TO_INVENTORY_TYPE.get(str(hypervisor_kind or "").strip().lower())


def label(platform: str) -> str:
    return _PLATFORM_LABELS.get(platform, platform)


def inventory_platform(inventory: dict[str, Any]) -> str:
    return inventory_type_from_record(inventory)


def _point_inventory_type(point: dict[str, Any]) -> str | None:
    return platform_of_kind(point.get("hypervisor_kind"))


def _point_platform_label(point: dict[str, Any]) -> str:
    return _PLATFORM_LABELS.get(_point_inventory_type(point) or "", "source platform")


def _inventory_platform_label(inventory: dict[str, Any]) -> str:
    return _PLATFORM_LABELS.get(inventory_type_from_record(inventory), str(inventory.get("type") or "another platform"))


def _restore_target_kind_matches(point: dict[str, Any], inventory: dict[str, Any]) -> bool:
    """Whether the inventory is of the platform the restore point came from. Another one needs a conversion of the VM.
    Points of unknown origin (imported, mock) keep the old behaviour and may go anywhere except Hyper-V, whose restore
    needs a Hyper-V manifest."""
    expected = _point_inventory_type(point)
    actual = inventory_type_from_record(inventory)
    if expected:
        return actual == expected
    return actual != "hyper-v"


def _parse_windows_storage_path(raw: str) -> tuple[str | None, str | None, str | None]:
    """A Hyper-V disk path as (datastore, folder, file name): the datastore is
    the Cluster Shared Volume, drive or share the file lives on, which is
    what Hyper-V hosts report as their storage."""
    value = raw.replace("/", "\\")
    for pattern in (_CSV_PATH, _UNC_PATH, _DRIVE_PATH):
        match = pattern.match(value)
        if not match:
            continue
        datastore = match.group(1)
        if pattern is not _UNC_PATH:
            datastore = datastore[0].upper() + datastore[1:]
        rest = (match.group(2) or "").strip("\\")
        if not rest:
            return datastore, None, None
        parts = rest.split("\\")
        folder = "\\".join(parts[:-1]) or None
        return datastore, folder, parts[-1] or None
    return None, None, None


def _parse_datastore_path_parts(datastore_path: str | None) -> tuple[str | None, str | None, str | None]:
    raw = str(datastore_path or "").strip()
    volume = _PVE_VOLUME.match(raw)
    if volume:
        return volume.group(1), None, volume.group(2)
    if not raw.startswith("["):
        return _parse_windows_storage_path(raw) if raw else (None, None, None)
    if "]" not in raw:
        return None, None, None
    datastore, relative_path = raw.split("]", 1)
    datastore_name = datastore[1:].strip() or None
    relative = relative_path.strip()
    if not relative:
        return datastore_name, None, None
    folder = str(Path(relative).parent)
    if folder == ".":
        folder = ""
    return datastore_name, folder or None, Path(relative).name or None
