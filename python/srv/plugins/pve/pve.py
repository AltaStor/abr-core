# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A Proxmox VE cluster, or a single PVE node, as an AltaStor inventory.

abr-core reaches the cluster in two ways, both set up once from the root password (see setup.py):

- the REST API with the token of the PVE user abr@pve, for the inventory and for backup and restore tasks;
- SSH as root with the inventory's own key, only for run files, the package and setup.

The inventory lists the cluster's nodes, the storages each node can put VM disks on, the bridges VMs connect to, and
every VM with its disks and network adapters, read from the VMs' configurations. VM IDs are unique in a cluster, so a
VM's ID is its external ID, and a disk is named by its VM and its drive key, such as 9002:scsi0.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping
from urllib.parse import quote

from .. import guest_network
from ..hypervisor import Hypervisor, ProgressCallback
from .pve_api import DEFAULT_PORT, PveApi, PveApiError, PvePermissionError
from .ssh import DEFAULT_PORT as SSH_PORT
from .ssh import NodeShell

logger = logging.getLogger(__name__)

PLATFORM = "proxmox-ve"
CONFIG_READERS = 8

DISK_KEY = re.compile(r"^(?:(?:ide|sata|scsi|virtio)\d+|efidisk0|tpmstate0)$")
NET_KEY = re.compile(r"^net\d+$")
UNUSED_KEY = re.compile(r"^unused\d+$")
NIC_MODELS = (
    "virtio",
    "e1000",
    "e1000e",
    "rtl8139",
    "vmxnet3",
    "i82551",
    "i82557b",
    "i82559er",
    "ne2k_isa",
    "ne2k_pci",
    "pcnet",
)
SIZE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]?)$")
SIZE_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}

GUEST_OS = {
    "l26": "Linux 2.6 - 6.x kernel",
    "l24": "Linux 2.4 kernel",
    "win11": "Microsoft Windows 11/2022/2025",
    "win10": "Microsoft Windows 10/2016/2019",
    "win8": "Microsoft Windows 8.x/2012/2012r2",
    "win7": "Microsoft Windows 7/2008r2",
    "w2k8": "Microsoft Windows Vista/2008",
    "wvista": "Microsoft Windows Vista",
    "w2k3": "Microsoft Windows 2003",
    "wxp": "Microsoft Windows XP",
    "w2k": "Microsoft Windows 2000",
    "solaris": "Solaris kernel",
    "other": "Other",
}


class PveError(RuntimeError):
    pass


# ---- VM configuration ------------------------------------------------------------------------------------------------


# PVE's dns-name format, which a VM's name must follow.
VM_NAME = re.compile(r"^(?=.{1,63}$)[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")


THICK_STORAGE_TYPES = frozenset({"lvm"})
OWN_VOLUME_ROUNDING_BYTES = 128 << 20
ROOM_READ_TIMEOUT_SECONDS = 10.0


def _quick_cluster(record: Mapping[str, Any]) -> "PveNode":
    access = access_from_record(record)
    return PveNode(
        access,
        PveApi(
            access.api_addresses,
            port=access.port,
            token_id=access.token_id,
            token_secret=access.token_secret,
            trusted_certificates=access.certificates,
            read_timeout=ROOM_READ_TIMEOUT_SECONDS,
        ),
    )


def cluster_vms_named(record: Mapping[str, Any], name: str) -> list[dict[str, str]]:
    cluster = _quick_cluster(record)
    try:
        return cluster.vms_named(name)
    finally:
        cluster.disconnect()


def cluster_bridge_use_refused(record: Mapping[str, Any], bridge: str) -> tuple[str, str] | None:
    cluster = _quick_cluster(record)
    try:
        return cluster.bridge_use_refused(bridge)
    finally:
        cluster.disconnect()


def storage_room(
    record: Mapping[str, Any], node: str, vm_id: str | None = None
) -> tuple[str, dict[str, dict[str, Any]], dict[str, str]]:
    cluster = _quick_cluster(record)
    try:
        if vm_id:
            try:
                node = str(cluster.locate_vm(vm_id).get("node") or node)
            except PveError:
                vm_id = None
        room, drives = cluster.room_for(node, vm_id)
    finally:
        cluster.disconnect()
    return node, room, drives


def room_shortfalls(
    drive_storages: Mapping[str, str],
    disk_room: Mapping[str, Mapping[str, Any]],
    room: Mapping[str, Mapping[str, Any]],
    *,
    in_place: bool,
) -> list[dict[str, Any]]:
    written: dict[str, int] = {}
    for drive, storage in drive_storages.items():
        info = disk_room.get(drive)
        if not isinstance(info, Mapping) or room.get(storage, {}).get("type") not in THICK_STORAGE_TYPES:
            continue
        written[storage] = written.get(storage, 0) + int(info.get("capacity_bytes") or 0)
    shortfalls = []
    for storage, needed in sorted(written.items()):
        if in_place and room[storage].get("own") is None:
            continue
        free = int(room[storage]["free"])
        freed = int(room[storage].get("own") or 0) if in_place else 0
        if free + freed < needed:
            shortfalls.append({"storage": storage, "required_bytes": needed, "free_bytes": free, "freed_bytes": freed})
    return shortfalls


def shortfall_text(shortfall: Mapping[str, Any], node: str) -> str:
    def gib(value: Any) -> str:
        return f"{int(value) / (1 << 30):.2f} GiB"

    return (
        f"Datastore '{shortfall['storage']}' on node {node} does not have enough free space for the disks that land "
        f"on it: {gib(shortfall['required_bytes'])} required, {gib(shortfall['free_bytes'])} free"
        + (
            f" and {gib(shortfall['freed_bytes'])} that Proxmox VE frees when it removes the VM's own volumes there "
            "before it writes the restored ones"
            if shortfall["freed_bytes"]
            else ""
        )
    )


def vm_name_problem(name: str) -> str | None:
    """Why PVE would not take a VM name, or None when it would."""
    if VM_NAME.match(name):
        return None
    return (
        f"{name!r} cannot name a Proxmox VE VM: PVE takes letters, digits and hyphens, in parts separated by dots, up "
        "to 63 characters"
    )


def parse_property_string(value: str, default_key: str = "") -> dict[str, str]:
    """A PVE property string such as "local-lvm:vm-9002-disk-0,size=32G".

    A value without a key belongs to default_key.
    """
    properties: dict[str, str] = {}
    for part in str(value or "").split(","):
        if not part:
            continue
        key, separator, item = part.partition("=")
        if separator:
            properties[key.strip()] = item.strip()
        elif default_key:
            properties[default_key] = part.strip()
    return properties


def parse_size(value: str | None) -> int:
    """A PVE size, such as 32G or 528K, in bytes; 0 for none."""
    match = SIZE.match(str(value or "").strip())
    if not match:
        return 0
    return int(float(match.group(1)) * SIZE_UNITS[match.group(2)])


def volume_storage(volume: str) -> str:
    """The storage a volume ID such as local-lvm:vm-9002-disk-0 is on; empty for a path such as /dev/sdb."""
    storage, separator, _name = str(volume or "").partition(":")
    return storage if separator and not storage.startswith("/") else ""


def volume_format(volume: str, properties: Mapping[str, str]) -> str:
    if properties.get("format"):
        return str(properties["format"])
    name = str(volume or "").rsplit("/", 1)[-1]
    for suffix in ("qcow2", "raw", "vmdk"):
        if name.endswith(f".{suffix}"):
            return suffix
    return "raw"


def vm_disks(vm_id: str, config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The VM's disks as vzdump sees them: CD-ROM drives and empty drives are not disks."""
    disks = []
    for key in sorted(config, key=_drive_order):
        if not DISK_KEY.match(key):
            continue
        properties = parse_property_string(str(config[key]), "file")
        volume = properties.get("file", "")
        if properties.get("media") == "cdrom" or not volume or volume == "none":
            continue
        size = parse_size(properties.get("size"))
        disks.append(
            {
                "external_id": f"{vm_id}:{key}",
                "name": key,
                "vm_id": vm_id,
                "drive": key,
                "drive_id": f"drive-{key}",
                "capacity_bytes": size,
                "capacity_gb": round(size / (1 << 30), 2),
                "datastore_path": volume,
                "storage": volume_storage(volume),
                "format": volume_format(volume, properties),
                # vzdump leaves out a disk marked backup=0.
                "backup": properties.get("backup", "1") != "0",
                "uuid": "",
                "controller": key,
            }
        )
    return disks


def vm_cdrom_drives(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    drives = []
    for key in sorted(config, key=_drive_order):
        if not DISK_KEY.match(key):
            continue
        properties = parse_property_string(str(config[key]), "file")
        if properties.get("media") != "cdrom":
            continue
        media = properties.get("file") or "none"
        drives.append({"name": key, "media": media, "storage": volume_storage(media)})
    return drives


def unused_volumes(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    found = []
    for key in sorted((key for key in config if UNUSED_KEY.match(key)), key=lambda key: int(key[6:])):
        volume = parse_property_string(str(config[key]), "file").get("file", "")
        if volume:
            found.append((key, volume))
    return found


def vm_unused_volumes(config: Mapping[str, Any], sizes: Mapping[str, int]) -> list[dict[str, Any]]:
    return [
        {"name": key, "path": volume, "storage": volume_storage(volume), "capacity_bytes": sizes.get(volume)}
        for key, volume in unused_volumes(config)
    ]


def vm_network_adapters(vm_id: str, config: Mapping[str, Any]) -> list[dict[str, Any]]:
    adapters = []
    for key in sorted((key for key in config if NET_KEY.match(key)), key=lambda key: int(key[3:])):
        properties = parse_property_string(str(config[key]))
        model = next((name for name in NIC_MODELS if name in properties), "")
        adapters.append(
            {
                "external_id": f"{vm_id}:{key}",
                "name": key,
                "vm_id": vm_id,
                "model": model,
                "mac": properties.get(model, properties.get("macaddr", "")).upper(),
                "network": properties.get("bridge", ""),
                "vlan": int(properties["tag"]) if properties.get("tag", "").isdigit() else None,
                "connected": properties.get("link_down", "0") != "1",
                "firewall": properties.get("firewall", "0") == "1",
            }
        )
    return adapters


def restore_metadata(vm_id: str, name: str, node: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """What a restore offers of a VM, in the terms the restore wizard uses for every platform, with its PVE config."""
    os_type = str(config.get("ostype") or "")
    return {
        "vmid": str(vm_id),
        "name": name,
        "node": node,
        "source_host": node,
        "firmware": "efi" if config.get("bios") == "ovmf" else "bios",
        "num_cpu": config_cpu_count(config) or 1,
        "memory_mb": config_memory_mb(config) or 512,
        "guest_os": GUEST_OS.get(os_type, os_type),
        "config": dict(config),
        "network_adapters": [
            {
                "label": adapter["name"],
                "network": adapter["network"],
                "mac_address": adapter["mac"],
                "connected": adapter["connected"],
                "model": adapter["model"],
                "vlan": adapter["vlan"],
            }
            for adapter in vm_network_adapters(str(vm_id), config)
        ],
    }


def config_cpu_count(config: Mapping[str, Any]) -> int:
    if not config:
        return 0
    try:
        return int(config.get("vcpus") or 0) or int(config.get("cores") or 1) * int(config.get("sockets") or 1)
    except (TypeError, ValueError):
        return 0


def config_memory_mb(config: Mapping[str, Any]) -> int:
    if not config:
        return 0
    value = str(config.get("memory") or "").strip()
    if not value:
        return 512
    current = parse_property_string(value, "current").get("current", "")
    return int(current) if current.isdigit() else 0


def agent_enabled(config: Mapping[str, Any]) -> bool:
    """Whether the VM's configuration turns the QEMU guest agent on (`agent: 1` or `agent: enabled=1,...`)."""
    first = parse_property_string(str(config.get("agent") or ""), "enabled").get("enabled", "")
    return first.strip().lower() in ("1", "on", "yes", "true")


def guest_address(interfaces: Any) -> str | None:
    """The address to show for a VM from the guest agent's network-get-interfaces: its first IPv4 address, else its
    first IPv6 one, never a loopback or link-local address."""
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for interface in interfaces if isinstance(interfaces, list) else []:
        if not isinstance(interface, Mapping):
            continue
        for entry in interface.get("ip-addresses") or []:
            try:
                address = ipaddress.ip_address(str((entry or {}).get("ip-address") or "").split("%", 1)[0])
            except ValueError:
                continue
            if not (address.is_loopback or address.is_link_local or address.is_unspecified):
                found.append(address)
    found.sort(key=lambda address: address.version)
    return str(found[0]) if found else None


def adapter_interfaces(adapters: list[dict[str, Any]], interfaces: list[Any]) -> list[dict[str, Any]]:
    """The guest agent's interfaces that have the MAC address of one of the VM's network adapters.

    The others, such as loopback and the interfaces of containers, belong to no adapter.
    A bridge, a bond or a VLAN on top of an adapter's interface has its address too, and is listed beside it.
    """
    labels = {guest_network.mac_address(adapter["mac"]): adapter["name"] for adapter in adapters}
    found = []
    for interface in interfaces:
        mac = guest_network.mac_address(interface.get("hardware-address")) if isinstance(interface, Mapping) else None
        if mac is None or mac not in labels:
            continue
        addresses = [entry for entry in interface.get("ip-addresses") or [] if isinstance(entry, Mapping)]
        found.append(
            guest_network.interface(
                adapter=labels[mac],
                mac=mac,
                name=str(interface.get("name") or "") or None,
                addresses=[(entry.get("ip-address"), entry.get("prefix")) for entry in addresses],
            )
        )
    return found


def in_ha(resource: Mapping[str, Any]) -> bool:
    """Whether the cluster's HA manager looks after a VM of the cluster's resources."""
    return str(resource.get("hastate") or "") not in ("", "ignored")


def _drive_order(key: str) -> tuple[int, int, str]:
    match = re.match(r"^(ide|sata|scsi|virtio|efidisk|tpmstate)(\d+)$", key)
    if not match:
        return (9, 0, key)
    order = ("scsi", "virtio", "sata", "ide", "efidisk", "tpmstate").index(match.group(1))
    return (order, int(match.group(2)), key)


# ---- access --------------------------------------------------------------------------------------------------------


@dataclass
class PveAccess:
    """What abr-core keeps to reach a cluster: the API's token and pinned certificates, and SSH's key and pinned host
    keys, per node."""

    host: str
    port: int = DEFAULT_PORT
    token_id: str = ""
    token_secret: str = ""
    certificates: list[str] = field(default_factory=list)
    ssh_key: str = ""
    ssh_port: int = SSH_PORT
    nodes: list[dict[str, Any]] = field(default_factory=list)
    storage: str = "abr"
    cluster_name: str = ""

    @property
    def api_addresses(self) -> list[str]:
        """The address the admin gave first, then every node's own address."""
        addresses = [self.host]
        for node in self.nodes:
            address = str(node.get("address") or "")
            if address and address not in addresses:
                addresses.append(address)
        return addresses

    def node(self, name: str) -> dict[str, Any]:
        for node in self.nodes:
            if str(node.get("name") or "").lower() == str(name or "").lower():
                return node
        raise PveError(
            f"Node {name} is not one AltaStor knows in this cluster. If it joined the cluster since, run inventory "
            "rescan, which reads its address and host keys from the cluster"
        )


def access_from_record(record: Mapping[str, Any]) -> PveAccess:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    pve = metadata.get("pve") if isinstance(metadata.get("pve"), dict) else {}
    access = PveAccess(
        host=str(metadata.get("host") or ""),
        port=int(metadata.get("port") or DEFAULT_PORT),
        token_id=str(pve.get("token_id") or ""),
        token_secret=str(metadata.get("token") or ""),
        certificates=[str(item) for item in pve.get("certificates") or []],
        ssh_key=str(pve.get("ssh_key") or ""),
        ssh_port=int(pve.get("ssh_port") or SSH_PORT),
        nodes=[dict(item) for item in pve.get("nodes") or [] if isinstance(item, dict)],
        storage=str(pve.get("storage") or "abr"),
        cluster_name=str(metadata.get("cluster_name") or ""),
    )
    if not access.host or not access.token_id or not access.token_secret or not access.ssh_key:
        raise PveError(
            "This Proxmox VE inventory has not been set up: AltaStor has no API token or SSH key for it. Run "
            "inventory edit with the root password to set it up again"
        )
    return access


# ---- the cluster ---------------------------------------------------------------------------------------------------


_SMBIOS_UUID = re.compile(r"(?:^|,)\s*uuid=([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})")


def smbios_uuid(value: Any) -> str:
    match = _SMBIOS_UUID.search(str(value or ""))
    return match.group(1).lower() if match else ""


def guest_config_smbios_uuid(text: Any) -> str:
    for line in str(text or "").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "smbios1":
            return smbios_uuid(value)
    return ""


_IDENTITY_UID = re.compile(r"(?:^|,)\s*uid=([a-z2-7]{20})(?:,|$)")


def identity_uid(meta: Any) -> str:
    match = _IDENTITY_UID.search(str(meta or "").strip())
    return match.group(1) if match else ""


def guest_config_identity_uid(text: Any) -> str:
    for line in str(text or "").splitlines():
        if line.startswith("["):
            break
        key, _, value = line.partition(":")
        if key.strip() == "meta":
            return identity_uid(value)
    return ""


class PveNode(Hypervisor):
    PLATFORM = PLATFORM

    def __init__(
        self,
        access: PveAccess,
        api: PveApi | None = None,
        reload: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> None:
        """reload answers the inventory's record as the catalog holds it now, so that a session takes the API token
        that a setup put in place while it ran."""
        self.access = access
        self._api: PveApi | None = api
        self._reload = reload
        self._shells: dict[str, NodeShell] = {}
        self._lock = threading.Lock()
        self._status: list[dict[str, Any]] | None = None
        # Set once a scan learnt that the token may not ask the guest agents, so it says so once.
        self._agent_refused = False

    @classmethod
    def from_record(
        cls, record: Mapping[str, Any], reload: Callable[[], Mapping[str, Any] | None] | None = None
    ) -> "PveNode":
        return cls(access_from_record(record), reload=reload)

    # ---- connections ------------------------------------------------------------------------------------------------

    def connect(self) -> None:
        if self._api is None:
            self._api = PveApi(
                self.access.api_addresses,
                port=self.access.port,
                token_id=self.access.token_id,
                token_secret=self.access.token_secret,
                trusted_certificates=self.access.certificates,
                token_source=self._current_token if self._reload is not None else None,
            )

    def _current_token(self) -> tuple[str, str] | None:
        """The inventory's API token as the catalog holds it now."""
        record = self._reload() if self._reload is not None else None
        if not record:
            return None
        access = access_from_record(record)
        self.access.token_id, self.access.token_secret = access.token_id, access.token_secret
        return access.token_id, access.token_secret

    def disconnect(self) -> None:
        with self._lock:
            shells, self._shells = list(self._shells.values()), {}
        for shell in shells:
            shell.close()
        if self._api is not None:
            self._api.close()
            self._api = None

    @property
    def api(self) -> PveApi:
        self.connect()
        assert self._api is not None
        return self._api

    def shell(self, node: str) -> NodeShell:
        """SSH to a node as root with the inventory's key; the node must present a host key pinned for it."""
        entry = self.access.node(node)
        name = str(entry.get("name"))
        with self._lock:
            shell = self._shells.get(name)
            if shell is None:
                shell = NodeShell(
                    str(entry.get("address") or name),
                    port=self.access.ssh_port,
                    private_key=self.access.ssh_key,
                    host_keys=[str(key) for key in entry.get("host_keys") or []],
                )
                self._shells[name] = shell
        return shell

    def cluster_status(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._status is None or refresh:
            self._status = [dict(item) for item in self.api.get("/cluster/status") or []]
        return self._status

    @property
    def cluster_name(self) -> str | None:
        for item in self.cluster_status():
            if item.get("type") == "cluster":
                return str(item.get("name") or "") or None
        return None

    def node_names(self) -> list[str]:
        return sorted(str(item.get("name")) for item in self.cluster_status() if item.get("type") == "node")

    def get_thumbprint(self) -> str:
        return ""

    def get_service_type(self) -> str:
        return "cluster" if self.cluster_name else "node"

    def identity(self) -> Dict[str, Any]:
        nodes = self.node_names()
        return {"cluster": self.cluster_name, "computer": nodes[0] if nodes else "", "nodes": nodes}

    # ---- inventory --------------------------------------------------------------------------------------------------

    def _resources(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.api.get("/cluster/resources") or []]

    def list_hosts(self) -> List[Dict[str, Any]]:
        resources = self._resources()
        online = {
            str(item.get("name")): bool(item.get("online"))
            for item in self.cluster_status()
            if item.get("type") == "node"
        }
        addresses = {
            str(item.get("name")): str(item.get("ip") or "")
            for item in self.cluster_status()
            if item.get("type") == "node"
        }
        hosts = []
        for item in sorted(
            (item for item in resources if item.get("type") == "node"), key=lambda item: str(item.get("node"))
        ):
            name = str(item.get("node") or "")
            available = online.get(name, item.get("status") == "online")
            storages = {
                str(store.get("storage")): {
                    "capacity_bytes": int(store.get("maxdisk") or 0),
                    "free_bytes": max(int(store.get("maxdisk") or 0) - int(store.get("disk") or 0), 0),
                    "shared": bool(store.get("shared")),
                    "type": str(store.get("plugintype") or ""),
                    "content": sorted(str(store.get("content") or "").split(",")) if store.get("content") else [],
                    "active": store.get("status") == "available",
                }
                for store in resources
                if store.get("type") == "storage" and store.get("node") == name
            }
            images = sorted(store for store, info in storages.items() if "images" in info["content"])
            hosts.append(
                {
                    "name": name,
                    "dns_name": "",
                    "address": addresses.get(name, ""),
                    "cluster": self.cluster_name,
                    "datacenter": None,
                    "version": self._node_version(name) if available else "",
                    "datastores": images,
                    "datastore_capacity": {store: storages[store] for store in images},
                    "backup_storage_active": bool(storages.get(self.access.storage, {}).get("active")),
                    "networks": self.bridges(name) if available else [],
                    "cpu_count": int(item.get("maxcpu") or 0),
                    "cpu_model": self._node_cpu_model(name) if available else "",
                    "memory_bytes": int(item.get("maxmem") or 0),
                    "status": "connected" if available else "unavailable",
                }
            )
        return hosts

    def _node_version(self, node: str) -> str:
        try:
            return str((self.api.get(f"/nodes/{quote(node, safe='')}/version") or {}).get("version") or "")
        except PveApiError as exc:
            logger.warning("Could not read the PVE version of node %s: %s", node, exc)
            return ""

    def _node_cpu_model(self, node: str) -> str:
        try:
            status = self.api.get(f"/nodes/{quote(node, safe='')}/status") or {}
        except PveApiError as exc:
            logger.warning("Could not read the CPU of node %s: %s", node, exc)
            return ""
        return str((status.get("cpuinfo") or {}).get("model") or "").strip()

    def _agent_interfaces(self, node: str, vm_id: str) -> tuple[list[Any], str | None]:
        """The guest's interfaces as its QEMU guest agent reports them, or why there are none. PVE 9 asks for
        VM.GuestAgent.Audit, which clusters set up before it was added to AltaStor's role lack until set up again."""
        path = f"/nodes/{quote(node, safe='')}/qemu/{quote(str(vm_id), safe='')}/agent/network-get-interfaces"
        try:
            answer = self.api.get(path)
        except PvePermissionError:
            if not self._agent_refused:
                self._agent_refused = True
                logger.info(
                    "The PVE token may not ask the guest agents for the VMs' addresses (VM.GuestAgent.Audit): edit "
                    "the environment with root's password to set the cluster up again"
                )
            return [], guest_network.NOT_PERMITTED
        except PveApiError as exc:
            # The agent is configured but not running in the guest, or did not answer in time.
            logger.debug("No address from the guest agent of VM %s on node %s: %s", vm_id, node, exc)
            return [], guest_network.NO_ANSWER
        interfaces = answer.get("result") if isinstance(answer, Mapping) else None
        return (interfaces, None) if isinstance(interfaces, list) else ([], guest_network.NO_ANSWER)

    def guest_ip_address(self, node: str, vm_id: str) -> str | None:
        """The VM's address as its QEMU guest agent reports it, None when the agent does not answer."""
        return guest_address(self._agent_interfaces(node, vm_id)[0])

    def reported_guest_network(self, node: str, vm_id: str, config: Mapping[str, Any], power_state: Any) -> dict[str, Any]:
        """The guest's network for a backup, as its QEMU guest agent reports it."""
        if power_state != "running":
            return guest_network.report([], guest_network.VM_NOT_RUNNING)
        if not agent_enabled(config):
            return guest_network.report([], guest_network.AGENT_OFF)
        interfaces, missing = self._agent_interfaces(node, vm_id)
        return guest_network.report(adapter_interfaces(vm_network_adapters(vm_id, config), interfaces), missing)

    def bridges(self, node: str) -> list[str]:
        try:
            rows = self.api.get(f"/nodes/{quote(node, safe='')}/network", type="any_bridge") or []
        except PveApiError as exc:
            logger.warning("Could not list the bridges of node %s: %s", node, exc)
            return []
        return sorted(str(row.get("iface")) for row in rows if row.get("iface"))

    def bridge_use_refused(self, bridge: str) -> tuple[str, str] | None:
        path = f"/sdn/zones/localnetwork/{bridge}"
        try:
            answer = self.api.request("GET", "/access/permissions", {"path": path}).get("data") or {}
        except PveApiError as exc:
            logger.warning("Could not read AltaStor's permissions on %s: %s", path, exc)
            return None
        privileges = answer.get(path) if isinstance(answer, Mapping) else None
        if isinstance(privileges, Mapping) and privileges.get("SDN.Use"):
            return None
        return self.access.token_id.split("!", 1)[0], path

    def image_storages(self, node: str) -> dict[str, dict[str, Any]]:
        """The enabled storages of a node that hold VM disks, by name, with whether they are active and their room."""
        rows = self.api.get(f"/nodes/{quote(node, safe='')}/storage", content="images", enabled=1) or []
        return {str(row.get("storage")): dict(row) for row in rows if row.get("storage")}

    def room_for(
        self, node: str, vm_id: str | None = None
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        room: dict[str, dict[str, Any]] = {}
        for name, row in self.image_storages(node).items():
            if str(row.get("active", 1)) == "0":
                continue
            if row.get("total") is not None and row.get("used") is not None:
                free = int(row["total"]) - int(row["used"])
            elif row.get("avail") is not None:
                free = int(row["avail"])
            else:
                continue
            room[name] = {"free": max(free, 0), "type": str(row.get("type") or "")}
        drives: dict[str, str] = {}
        if vm_id:
            config = self.vm_config(node, vm_id)
            unsized: set[str] = set()
            for storage in room.values():
                storage["own"] = 0
            for disk in vm_disks(vm_id, config):
                drives[disk["drive"]] = disk["storage"]
                if disk["storage"] not in room or not disk["backup"] or f"vm-{vm_id}-" not in disk["datastore_path"]:
                    continue
                extents = -(-int(disk["capacity_bytes"] or 0) // OWN_VOLUME_ROUNDING_BYTES)
                room[disk["storage"]]["own"] += extents * OWN_VOLUME_ROUNDING_BYTES
                if not disk["capacity_bytes"]:
                    unsized.add(disk["storage"])
            if config.get("parent"):
                unsized.update(room)
            for key, value in config.items():
                volume = parse_property_string(str(value), "file").get("file", "")
                if f"vm-{vm_id}-" in volume and (key.startswith("unused") or "media=cdrom" in str(value)):
                    unsized.add(volume_storage(volume))
            for storage in unsized & set(room):
                room[storage]["own"] = None
        return room, drives

    def next_vm_id(self) -> str:
        return str(self.api.get("/cluster/nextid"))

    def vm_state(self, node: str, vm_id: str) -> str:
        """running or stopped as the VM's node tells it now; the cluster's resource list lags by several seconds."""
        current = self.api.get(f"/nodes/{quote(node, safe='')}/qemu/{quote(str(vm_id), safe='')}/status/current")
        return str((current or {}).get("status") or "")

    def firewall_digest(self, node: str, vm_id: str) -> str:
        """The digest of the VM's firewall settings, which change without changing its configuration's digest."""
        options = self.api.get(f"/nodes/{quote(node, safe='')}/qemu/{quote(str(vm_id), safe='')}/firewall/options")
        return str((options or {}).get("digest") or "")

    def vm_config(self, node: str, vm_id: str) -> dict[str, Any]:
        return dict(self.api.get(f"/nodes/{quote(node, safe='')}/qemu/{quote(str(vm_id), safe='')}/config") or {})

    def _volume_rows(self, node: str, vm_id: str, volumes: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for storage in sorted({volume_storage(volume) for volume in volumes} - {""}):
            try:
                rows = self.api.get(
                    f"/nodes/{quote(node, safe='')}/storage/{quote(storage, safe='')}/content", vmid=vm_id
                ) or []
            except PveApiError as exc:
                logger.warning("Could not list the volumes of VM %s on storage %s of node %s: %s", vm_id, storage, node, exc)
                continue
            found.extend(row for row in rows if isinstance(row, dict) and row.get("volid"))
        return found

    def volume_sizes(self, node: str, vm_id: str, volumes: list[str]) -> dict[str, int]:
        return {
            str(row["volid"]): int(row["size"]) for row in self._volume_rows(node, vm_id, volumes) if row.get("size")
        }

    def volume_size(self, node: str, volume: str) -> int:
        path = f"/nodes/{quote(node, safe='')}/storage/{quote(volume_storage(volume), safe='')}/content/{quote(volume, safe='')}"
        try:
            info = self.api.get(path) or {}
        except PveApiError as exc:
            logger.warning("Could not read the size of volume %s on node %s: %s", volume, node, exc)
            return 0
        size = info.get("size") if isinstance(info, dict) else None
        return size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0

    def volume_data_bytes(self, node: str, vm_id: str, volumes: list[str]) -> dict[str, int]:
        """How much data each volume holds, for those whose storage tells it ("used" of the storage's content: a qcow2
        file's allocated size, a ZFS volume's used space), never more than the volume's size. A storage that tells
        nothing useful there, as many do, leaves its volumes out."""
        held: dict[str, int] = {}
        for row in self._volume_rows(node, vm_id, volumes):
            used, size = row.get("used"), row.get("size")
            if str(row["volid"]) not in volumes or not isinstance(used, int) or isinstance(used, bool) or used <= 0:
                continue
            held[str(row["volid"])] = min(used, int(size)) if isinstance(size, int) and size > 0 else used
        return held

    def _vm_record(
        self,
        item: Mapping[str, Any],
        config: Mapping[str, Any] | None,
        ip_address: str | None = None,
        power_state: str | None = None,
        unused_sizes: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        vm_id = str(item.get("vmid") or "")
        # The cluster's resource list lags by several seconds here too: a VM just made a template is not one in it yet.
        template = (item if config is None else config).get("template")
        config = config or {}
        os_type = str(config.get("ostype") or "")
        return {
            "vm_id": vm_id,
            "name": str(config.get("name") or item.get("name") or f"VM {vm_id}"),
            "cdrom_drives": vm_cdrom_drives(config),
            "unused_volumes": vm_unused_volumes(config, unused_sizes or {}),
            "power_state": power_state or str(item.get("status") or ""),
            "num_cpu": config_cpu_count(config) or int(item.get("maxcpu") or 0),
            "memory_mb": config_memory_mb(config) or int(item.get("maxmem") or 0) // (1 << 20),
            "guest_os": GUEST_OS.get(os_type, os_type),
            "os_type": os_type,
            "ip_address": ip_address,
            "firmware": "efi" if config.get("bios") == "ovmf" else "bios",
            "machine": str(config.get("machine") or ""),
            "host": str(item.get("node") or ""),
            "template": str(template or "0") != "0",
            "lock": str(item.get("lock") or config.get("lock") or ""),
            "ha_state": str(item.get("hastate") or ""),
            "tags": [tag for tag in re.split(r"[;, ]+", str(item.get("tags") or config.get("tags") or "")) if tag],
            "pool": str(item.get("pool") or ""),
            "guest_agent": agent_enabled(config),
            "config_digest": str(config.get("digest") or ""),
        }

    def get_inventory(self) -> Dict[str, List[Dict[str, Any]]]:
        vms = sorted(
            (item for item in self._resources() if item.get("type") == "qemu"),
            key=lambda item: int(item.get("vmid") or 0),
        )

        def read(item: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
            node, vm_id = str(item.get("node")), str(item.get("vmid"))
            try:
                config = self.vm_config(node, vm_id)
            except PveApiError as exc:
                # A VM on a node that is down keeps its configuration in /etc/pve, but the API reads it on that node.
                logger.warning("Could not read the configuration of VM %s on node %s: %s", vm_id, node, exc)
                return None, None, None
            try:
                state = self.vm_state(node, vm_id) or None
            except PveApiError as exc:
                logger.warning("Could not read the state of VM %s on node %s: %s", vm_id, node, exc)
                state = None
            # Only a running VM's agent can answer, and only one its configuration turns on.
            running = (state or item.get("status")) == "running"
            return config, self.guest_ip_address(node, vm_id) if running and agent_enabled(config) else None, state

        self._agent_refused = False
        with ThreadPoolExecutor(max_workers=CONFIG_READERS) as pool:
            read_vms = list(pool.map(read, vms))
        records: Dict[str, List[Dict[str, Any]]] = {"virtual_machines": [], "disks": [], "network_adapters": []}
        for item, (config, ip_address, state) in zip(vms, read_vms):
            node, vm_id = str(item.get("node")), str(item.get("vmid"))
            disks = vm_disks(vm_id, config) if config is not None else []
            unsized = [disk for disk in disks if not disk["capacity_bytes"] and disk["storage"]]
            unused = [volume for _, volume in unused_volumes(config or {})]
            wanted = unused + [disk["datastore_path"] for disk in unsized]
            sizes = self.volume_sizes(node, vm_id, wanted) if wanted else {}
            for disk in unsized:
                size = sizes.get(disk["datastore_path"]) or 0
                if not size and not re.search(rf"\b(?:vm|base)-{vm_id}-", disk["datastore_path"]):
                    size = self.volume_size(node, disk["datastore_path"])
                disk.update(capacity_bytes=size, capacity_gb=round(size / (1 << 30), 2))
            record = self._vm_record(item, config, ip_address, state, sizes)
            record["config_read"] = config is not None
            records["virtual_machines"].append(record)
            records["disks"].extend(disks)
            if config is not None:
                records["network_adapters"].extend(vm_network_adapters(vm_id, config))
        return records

    def get_all_vms(self) -> List[Dict[str, Any]]:
        return self.get_inventory()["virtual_machines"]

    def locate_vm(self, vm_id: str) -> dict[str, Any]:
        """Where a VM runs now, and its state: VMs move between nodes."""
        for item in self.api.get("/cluster/resources", type="vm") or []:
            if item.get("type") == "qemu" and str(item.get("vmid")) == str(vm_id):
                return dict(item)
        raise PveError(f"VM {vm_id} is not in the PVE cluster any more")

    def vms_named(self, name: str) -> list[dict[str, str]]:
        wanted = name.lower()
        online = sorted(
            str(item.get("name"))
            for item in self.cluster_status(refresh=True)
            if item.get("type") == "node" and item.get("online")
        )
        found: list[dict[str, str]] = []
        unread: set[str] = set()
        for node in online:
            try:
                vms = self.api.get(f"/nodes/{quote(node, safe='')}/qemu") or []
            except PveApiError as exc:
                logger.warning("Could not list the VMs of node %s: %s", node, exc)
                unread.add(node)
                continue
            found.extend(
                {"vmid": str(vm.get("vmid")), "node": node}
                for vm in vms
                if str(vm.get("name") or "").lower() == wanted
            )
        for item in self.api.get("/cluster/resources", type="vm") or []:
            node = str(item.get("node") or "")
            if (
                item.get("type") == "qemu"
                and (node not in online or node in unread)
                and str(item.get("name") or "").lower() == wanted
            ):
                found.append({"vmid": str(item.get("vmid")), "node": node})
        return sorted(found, key=lambda vm: (vm["node"], int(vm["vmid"]) if vm["vmid"].isdigit() else 0))

    def get_vm_disks(self, vm_name: str) -> List[Dict[str, Any]]:
        located = self.locate_vm(vm_name)
        return vm_disks(str(located.get("vmid")), self.vm_config(str(located.get("node")), str(located.get("vmid"))))

    def get_vm_restore_metadata(self, vm_name: str) -> Dict[str, Any]:
        located = self.locate_vm(vm_name)
        vm_id, node = str(located.get("vmid")), str(located.get("node") or "")
        config = self.vm_config(node, vm_id)
        metadata = restore_metadata(vm_id, str(config.get("name") or located.get("name") or ""), node, config)
        return {
            **metadata,
            "vm_id": vm_id,
            "highly_available": in_ha(located),
            "guest_network": self.reported_guest_network(node, vm_id, config, located.get("status")),
            "disks": vm_disks(vm_id, config),
        }

    # ---- backup and restore -----------------------------------------------------------------------------------------

    def backup(self, task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
        from .pve_backup import run_pve_backup

        return run_pve_backup(task, progress_callback=progress_callback)

    def restore(self, task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
        from .pve_restore import run_pve_restore

        return run_pve_restore(task, progress_callback=progress_callback)
