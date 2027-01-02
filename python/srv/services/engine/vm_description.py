# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A VM in the terms every platform has, for a restore to another platform than the one it was backed up on.

Each platform describes the VM of a restore point from the point's manifest, and builds a VM from a description.
Controller and adapter models are not part of it: the target chooses them.
What only the source platform knows is listed as not carried over, for the report before the restore.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


class VmDescriptionError(ValueError):
    pass


@dataclass(frozen=True)
class GuestInterface:
    """An interface of the guest as the source platform reported it at backup time. None is what it did not tell."""

    name: str | None
    dhcp: bool | None
    addresses: tuple[tuple[str, int | None], ...]
    gateways: tuple[str, ...] | None
    dns_servers: tuple[str, ...] | None


@dataclass(frozen=True)
class Disk:
    """name is the one the disk's chain of backups has, slot where the disk was attached on the source platform."""

    name: str
    index: int
    label: str
    slot: str
    capacity_bytes: int
    logical_sector_size: int
    physical_sector_size: int
    boot: bool


@dataclass(frozen=True)
class NetworkAdapter:
    """An adapter can have several interfaces in the guest, such as a bridge on top of its own one."""

    label: str
    network: str
    connected: bool
    mac: str | None
    vlan: int | None
    interfaces: tuple[GuestInterface, ...] = ()


@dataclass(frozen=True)
class NotCarried:
    """Something of the source VM that the restored VM does not get. code is stable, text is for the user."""

    code: str
    text: str


@dataclass(frozen=True)
class GuestSystem:
    """What an inspection of the disks found. version is the build of a Windows."""

    family: str
    name: str
    version: str
    architecture: str


@dataclass(frozen=True)
class VmDescription:
    """guest_network_missing says why no adapter has interfaces: a code of the backup, or not_recorded for a point
    from before backups recorded them. highly_available is None when the point does not tell."""

    platform: str
    name: str
    guest_os: str
    firmware: str
    secure_boot: bool
    tpm: bool
    sockets: int
    cores_per_socket: int
    memory_mb: int
    disks: tuple[Disk, ...]
    adapters: tuple[NetworkAdapter, ...]
    notes: str
    highly_available: bool | None
    guest_network_missing: str | None
    not_carried: tuple[NotCarried, ...]
    guest: GuestSystem | None = None

    @property
    def boot_disk(self) -> Disk | None:
        """None when the disk the VM boots from is not in the restore point."""
        return next((disk for disk in self.disks if disk.boot), None)


NOT_RECORDED = "not_recorded"
DEFAULT_SECTOR_BYTES = 512


def whole_number(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def vm_config(manifest: Mapping[str, Any]) -> dict[str, Any]:
    config = manifest.get("vm_config")
    if not isinstance(config, dict) or not config:
        raise VmDescriptionError("The restore point records no VM configuration, so no VM can be built from it")
    return config


def entries(values: Any) -> list[dict[str, Any]]:
    return [value for value in values if isinstance(value, dict)] if isinstance(values, list) else []


def topology(cpus: Any, cores_per_socket: Any = None) -> tuple[int, int]:
    """Sockets and cores per socket. Without a usable number of cores the CPUs are the cores of one socket, since
    Windows runs on a limited number of sockets."""
    count, cores = whole_number(cpus), whole_number(cores_per_socket)
    if count <= 0:
        raise VmDescriptionError("The restore point records no number of CPUs")
    return (count // cores, cores) if cores > 0 and count % cores == 0 else (1, count)


def memory(config: Mapping[str, Any]) -> int:
    size = whole_number(config.get("memory_mb"))
    if size <= 0:
        raise VmDescriptionError("The restore point records no memory size")
    return size


def disk(entry: Mapping[str, Any], index: int, *, name: str, slot: str, boot: bool) -> Disk:
    # The oldest restore points record the size in GB alone.
    size = whole_number(entry.get("capacity_bytes")) or round(float(entry.get("capacity_gb") or 0) * (1 << 30))
    if size <= 0:
        raise VmDescriptionError(f"The restore point records no size of disk {name or index}")
    return Disk(
        name=name or f"disk {index}",
        index=whole_number(entry.get("index")) or index,
        label=str(entry.get("disk_label") or name or f"disk {index}"),
        slot=slot,
        capacity_bytes=size,
        logical_sector_size=whole_number(entry.get("logical_sector_size")) or DEFAULT_SECTOR_BYTES,
        physical_sector_size=whole_number(entry.get("physical_sector_size")) or DEFAULT_SECTOR_BYTES,
        boot=boot,
    )


def guest_interfaces(config: Mapping[str, Any], label: str) -> tuple[GuestInterface, ...]:
    """The interfaces the backup recorded under the label of an adapter."""
    network = config.get("guest_network")
    found = []
    for entry in entries(network.get("interfaces")) if isinstance(network, dict) else []:
        if entry.get("adapter") != label:
            continue
        gateways, dns_servers = entry.get("gateways"), entry.get("dns_servers")
        found.append(
            GuestInterface(
                name=entry.get("name") or None,
                dhcp=entry.get("dhcp"),
                addresses=tuple((str(item["address"]), item.get("prefix")) for item in entries(entry.get("addresses"))),
                gateways=tuple(gateways) if isinstance(gateways, list) else None,
                dns_servers=tuple(dns_servers) if isinstance(dns_servers, list) else None,
            )
        )
    return tuple(found)


def guest_network_missing(config: Mapping[str, Any]) -> str | None:
    network = config.get("guest_network")
    return network.get("missing") if isinstance(network, dict) else NOT_RECORDED


def highly_available(config: Mapping[str, Any], key: str = "highly_available") -> bool | None:
    return bool(config[key]) if config.get(key) is not None else None


def disks_left_out(rows: Any, name_key: str, path_key: str) -> list[NotCarried]:
    """Disks of the VM that the backup skipped, each with the reason it gave."""
    return [
        NotCarried(
            "disk_not_in_backup",
            f"disk {row.get(name_key) or row.get(path_key)}, which the backup left out: "
            f"{row.get('reason') or 'no reason recorded'}",
        )
        for row in entries(rows)
    ]
