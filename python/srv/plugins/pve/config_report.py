# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the restore guide reads from a Proxmox VE inventory backup: a node's report, corosync.conf, storage.cfg,
user.cfg, the hosts file and fstab.

The report holds each command's output as the node printed it (abr-pve-backup formats/collect-config.md), so the tables
of lvs, zpool and pvesm are read here from their text.
Every reader takes what it understands and leaves out the rest: a report from another version, a command that was not
installed or output in an unknown shape gives fewer facts, never an error.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

# Interfaces that Proxmox VE or the kernel make, as against the node's network cards
_VIRTUAL_INTERFACE = re.compile(r"^(?:lo|vmbr|tap|fwbr|fwpr|fwln|veth|bond|vlan|virbr|docker|tun|wg|vxlan|ovs|dummy)")
# Block devices that are not the node's disks: zvols, RBD, NBD, loop and RAM disks, DRBD
_VIRTUAL_DISK = re.compile(r"^(?:zd|rbd|nbd|loop|ram|drbd|md)")
_GROUP_VDEV = re.compile(r"^(mirror|raidz[123]?|draid[123]?(?::[0-9a-z:]+)?|replacing|spare)-[0-9]+$")
_POOL_CLASSES = {"logs": "log", "cache": "cache", "spares": "spare", "special": "special", "dedup": "dedup"}
_VERSION_LINE = re.compile(r"^([A-Za-z0-9.+-]+):\s+(\S+)(?:\s+\((.*)\))?\s*$")
_RUNNING_KERNEL = re.compile(r"running kernel:\s*(\S+)")
_STORAGE_HEADER = re.compile(r"^([A-Za-z0-9_-]+):\s*(\S+)\s*$")
_STORAGE_OPTION = re.compile(r"^\s+(\S+)(?:\s+(.*?))?\s*$")
# Local storage types whose volumes live on the node's own disks
LOCAL_STORAGE_TYPES = ("dir", "lvm", "lvmthin", "zfspool", "btrfs")
FIRST_USER_UID = 1000
# Debian gives people the IDs below 60000; packages take static ones above it (ceph has 64045), and nobody has 65534
FIRST_RESERVED_UID = 60000


# ---- corosync.conf ------------------------------------------------------------------------------------------


@dataclass
class CorosyncNode:
    name: str
    nodeid: str | None
    # The node's address on each corosync link, the lowest link number first
    addresses: list[str]
    # The number of each of these links: a cluster may lack link 0 or skip a number
    link_numbers: list[int] = field(default_factory=list)
    votes: str | None = None


@dataclass
class Corosync:
    cluster_name: str | None = None
    config_version: str | None = None
    nodes: list[CorosyncNode] = field(default_factory=list)
    # host, model, algorithm and votes of the QDevice, when the cluster has one
    qdevice: dict[str, str] | None = None
    # The knet priority of the links that have one, by link number
    link_priorities: dict[int, str] = field(default_factory=dict)

    def node(self, name: str) -> CorosyncNode | None:
        return next((node for node in self.nodes if node.name == name), None)


def _corosync_tree(text: str) -> dict[str, Any]:
    """corosync.conf as nested sections; a section that may repeat, such as node, is a list."""
    root: dict[str, Any] = {}
    stack = [root]
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.endswith("{"):
            child: dict[str, Any] = {}
            stack[-1].setdefault(line[:-1].strip(), []).append(child)
            stack.append(child)
        elif line == "}":
            if len(stack) > 1:
                stack.pop()
        elif ":" in line:
            key, _, value = line.partition(":")
            stack[-1][key.strip()] = value.strip()
    return root


def _section(tree: Mapping[str, Any], name: str) -> dict[str, Any]:
    found = tree.get(name)
    return found[0] if isinstance(found, list) and found and isinstance(found[0], dict) else {}


def parse_corosync(text: str | None) -> Corosync | None:
    if not text:
        return None
    tree = _corosync_tree(text)
    totem = _section(tree, "totem")
    nodes = []
    for entry in _section(tree, "nodelist").get("node") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        links = sorted(
            (int(match.group(1)), value)
            for key, value in entry.items()
            if (match := re.fullmatch(r"(?:ring|link)([0-9])_addr", key)) and value
        )
        nodes.append(
            CorosyncNode(
                str(entry["name"]),
                entry.get("nodeid"),
                [value for _, value in links],
                [number for number, _ in links],
                entry.get("quorum_votes"),
            )
        )
    priorities = {}
    for interface in totem.get("interface") or []:
        number = interface.get("linknumber", interface.get("ringnumber")) if isinstance(interface, dict) else None
        if number is not None and str(number).isdigit() and interface.get("knet_link_priority"):
            priorities[int(number)] = str(interface["knet_link_priority"])
    device = _section(_section(tree, "quorum"), "device")
    qdevice = None
    if device:
        net = _section(device, "net")
        qdevice = {
            key: value
            for key, value in (
                ("host", net.get("host")),
                ("model", device.get("model")),
                ("algorithm", net.get("algorithm")),
                ("votes", device.get("votes")),
            )
            if value
        }
    return Corosync(totem.get("cluster_name"), totem.get("config_version"), nodes, qdevice, priorities)


# ---- storage.cfg and user.cfg -------------------------------------------------------------------------------


@dataclass
class Storage:
    id: str
    type: str
    options: dict[str, str] = field(default_factory=dict)

    @property
    def nodes(self) -> list[str] | None:
        """The nodes the storage is limited to, or None when it is on every node."""
        value = self.options.get("nodes")
        return [name.strip() for name in value.split(",") if name.strip()] if value else None

    @property
    def disabled(self) -> bool:
        return "disable" in self.options

    @property
    def local(self) -> bool:
        """Whether its volumes live on each node's own disks."""
        return self.type in LOCAL_STORAGE_TYPES and self.options.get("shared") != "1"

    def on(self, node: str) -> bool:
        return self.nodes is None or node in self.nodes


def parse_storage_cfg(text: str | None) -> list[Storage]:
    storages: list[Storage] = []
    for line in (text or "").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            header = _STORAGE_HEADER.match(line)
            if header:
                storages.append(Storage(header.group(2), header.group(1)))
            continue
        option = _STORAGE_OPTION.match(line)
        if option and storages:
            storages[-1].options[option.group(1)] = option.group(2) or ""
    return storages


def pam_users(text: str | None) -> list[str]:
    """The Linux accounts that user.cfg names as @pam users, root left out."""
    found = []
    for line in (text or "").splitlines():
        fields = line.split(":")
        if len(fields) > 1 and fields[0] == "user" and fields[1].endswith("@pam"):
            name = fields[1][: -len("@pam")]
            if name and name != "root" and name not in found:
                found.append(name)
    return found


# ---- hosts and fstab ----------------------------------------------------------------------------------------


def host_line(text: str | None, node: str) -> tuple[str, list[str]] | None:
    """The address and names of the hosts line that names the node, by its short name or a full one."""
    for line in (text or "").splitlines():
        words = line.split("#", 1)[0].split()
        if len(words) > 1 and any(name == node or name.startswith(node + ".") for name in words[1:]):
            return words[0], words[1:]
    return None


@dataclass
class FstabEntry:
    line: str
    source: str
    target: str
    fstype: str


def parse_fstab(text: str | None) -> list[FstabEntry]:
    entries = []
    for line in (text or "").splitlines():
        words = line.split("#", 1)[0].split()
        if len(words) >= 3:
            entries.append(FstabEntry(line.strip(), words[0], words[1], words[2]))
    return entries


# ---- the report ---------------------------------------------------------------------------------------------


@dataclass
class Interface:
    name: str
    mac: str | None
    altnames: list[str]
    # The bridge or bond the card is in
    master: str | None
    addresses: list[str]
    card: bool


@dataclass
class Disk:
    name: str
    size: str | None
    model: str | None
    serial: str | None
    by_id: str | None
    transport: str | None
    uses: list[str] = field(default_factory=list)
    pools: list[str] = field(default_factory=list)
    volume_groups: list[str] = field(default_factory=list)
    system: bool = False

    def describe(self) -> str:
        """sdb, 2G, QEMU HARDDISK, serial drive-scsi1"""
        parts = [self.name]
        parts += [value for value in (self.size, self.model) if value]
        if self.serial:
            parts.append(f"serial {self.serial}")
        return ", ".join(parts)


@dataclass
class ZfsPool:
    name: str
    size: str | None = None
    health: str | None = None
    # The words after the pool's name in zpool create, such as mirror dev1 dev2 log dev3
    layout: list[str] = field(default_factory=list)


@dataclass
class LogicalVolume:
    name: str
    vg: str
    attr: str
    size: str
    pool: str | None = None

    @property
    def thin_pool(self) -> bool:
        return self.attr.startswith("t")


def _rows(text: str | None) -> list[list[str]]:
    """The rows of a table that a command printed, its header line left out."""
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return [line.split() for line in lines[1:]]


def _walk_blocks(devices: Any) -> Iterator[dict[str, Any]]:
    for device in devices or []:
        if isinstance(device, dict):
            yield device
            yield from _walk_blocks(device.get("children"))


def _walk_mounts(filesystems: Any) -> Iterator[dict[str, Any]]:
    for entry in filesystems or []:
        if isinstance(entry, dict):
            yield entry
            yield from _walk_mounts(entry.get("children"))


class Report:
    """A node's report.json: what each command printed, and the local accounts."""

    def __init__(self, document: Mapping[str, Any]) -> None:
        self.node = str(document.get("node") or "")
        self.collected_at = document.get("collected_at")
        self._commands: dict[str, Mapping[str, Any]] = {}
        for entry in document.get("commands") or []:
            if isinstance(entry, dict) and isinstance(entry.get("argv"), list):
                self._commands[" ".join(str(word) for word in entry["argv"])] = entry
        self._accounts = [entry for entry in document.get("accounts") or [] if isinstance(entry, dict)]

    @classmethod
    def from_bytes(cls, content: bytes | None) -> "Report | None":
        if not content:
            return None
        try:
            document = json.loads(content.decode("utf-8"))
        except ValueError:
            return None
        return cls(document) if isinstance(document, dict) else None

    def output(self, command: str) -> str | None:
        """What the command printed when it ran and succeeded, else None."""
        entry = self._commands.get(command)
        if not entry or entry.get("status") != 0:
            return None
        return str(entry.get("stdout") or "")

    def _json(self, command: str) -> Any:
        text = self.output(command)
        try:
            return json.loads(text) if text else None
        except ValueError:
            return None

    # ---- versions and boot ----

    def versions(self) -> dict[str, str]:
        """proxmox-ve, pve-manager, pve-cluster, corosync and the other packages pveversion -v lists, and kernel."""
        found: dict[str, str] = {}
        for line in (self.output("pveversion -v") or "").splitlines():
            match = _VERSION_LINE.match(line.strip())
            if not match:
                continue
            found[match.group(1)] = match.group(2)
            kernel = _RUNNING_KERNEL.search(match.group(3) or "")
            if kernel:
                found["kernel"] = kernel.group(1)
        return found

    def boot_mode(self) -> str | None:
        text = self.output("proxmox-boot-tool status") or ""
        match = re.search(r"booted with (uefi|legacy bios)", text, re.IGNORECASE)
        return match.group(1).lower() if match else None

    # ---- network ----

    def interfaces(self) -> list[Interface]:
        addresses: dict[str, list[str]] = {}
        for entry in self._json("ip -j addr") or []:
            if isinstance(entry, dict):
                addresses[str(entry.get("ifname"))] = [
                    f"{info.get('local')}/{info.get('prefixlen')}"
                    for info in entry.get("addr_info") or []
                    if isinstance(info, dict) and info.get("scope") == "global"
                ]
        links = self._json("ip -j link") or self._json("ip -j addr") or []
        found = []
        for entry in links:
            if not isinstance(entry, dict) or not entry.get("ifname"):
                continue
            name = str(entry["ifname"])
            card = (
                entry.get("link_type") == "ether"
                and not _VIRTUAL_INTERFACE.match(name)
                and "link" not in entry
                and "." not in name
            )
            found.append(
                Interface(
                    name,
                    entry.get("address"),
                    [str(alt) for alt in entry.get("altnames") or []],
                    entry.get("master"),
                    addresses.get(name, []),
                    card,
                )
            )
        return found

    def gateways(self) -> list[tuple[str, str | None]]:
        return [
            (str(route["gateway"]), route.get("dev"))
            for route in self._json("ip -j route") or []
            if isinstance(route, dict) and route.get("dst") == "default" and route.get("gateway")
        ]

    # ---- disks, pools and volume groups ----

    def mounts(self) -> list[tuple[str, str, str]]:
        """(target, source, fstype) of every mounted file system."""
        document = self._json("findmnt -J") or {}
        return [
            (str(entry.get("target")), str(entry.get("source")), str(entry.get("fstype")))
            for entry in _walk_mounts(document.get("filesystems") if isinstance(document, dict) else None)
            if entry.get("target")
        ]

    def root_mount(self) -> tuple[str, str] | None:
        """(source, fstype) of the root file system."""
        return next(((source, fstype) for target, source, fstype in self.mounts() if target == "/"), None)

    def root_pool(self) -> str | None:
        root = self.root_mount()
        return root[0].split("/", 1)[0] if root and root[1] == "zfs" else None

    def physical_volumes(self) -> dict[str, str | None]:
        """Each LVM physical volume and the volume group it is in, None when in none."""
        found: dict[str, str | None] = {}
        for row in _rows(self.output("pvs")):
            if row and row[0].startswith("/"):
                found[row[0]] = row[1] if len(row) >= 6 else None
        return found

    def volume_groups(self) -> dict[str, str]:
        """Each volume group and its size."""
        return {row[0]: row[5] for row in _rows(self.output("vgs")) if len(row) >= 7}

    def logical_volumes(self) -> list[LogicalVolume]:
        volumes = []
        for row in _rows(self.output("lvs")):
            if len(row) < 4:
                continue
            pool = row[4] if row[2].startswith("V") and len(row) > 4 else None
            volumes.append(LogicalVolume(row[0], row[1], row[2], row[3], pool))
        return volumes

    def pools(self) -> list[ZfsPool]:
        pools = {pool.name: pool for pool in self._pool_layouts()}
        text = self.output("zpool list")
        lines = [line for line in (text or "").splitlines() if line.strip()]
        header = lines[0].split() if lines else []
        for row in (line.split() for line in lines[1:]):
            if len(row) != len(header):
                continue
            record = dict(zip(header, row))
            pool = pools.setdefault(record.get("NAME", row[0]), ZfsPool(record.get("NAME", row[0])))
            pool.size, pool.health = record.get("SIZE"), record.get("HEALTH")
        return list(pools.values())

    def _pool_layouts(self) -> list[ZfsPool]:
        """Each pool of zpool status with the layout of its devices, as zpool create takes it."""
        pools: list[ZfsPool] = []
        current: ZfsPool | None = None
        in_config = False
        # Whether the devices at the next depth belong to a group such as mirror-0
        in_group = False
        for raw in (self.output("zpool status") or "").splitlines():
            stripped = raw.strip()
            if stripped.startswith("pool:"):
                current = ZfsPool(stripped.split(":", 1)[1].strip())
                pools.append(current)
                in_config, in_group = False, False
                continue
            if current is None:
                continue
            if stripped.startswith("config:"):
                in_config = True
                continue
            if stripped.startswith("errors:"):
                in_config = False
                continue
            if not in_config or not stripped or stripped.startswith("NAME "):
                continue
            body = raw.lstrip("\t")
            depth = len(body) - len(body.lstrip(" "))
            word = stripped.split()[0]
            if depth == 0:
                if word in _POOL_CLASSES:
                    current.layout.append(_POOL_CLASSES[word])
                in_group = False
                continue
            if depth == 2:
                group = _GROUP_VDEV.match(word)
                current.layout.append(group.group(1) if group else word)
                in_group = bool(group)
                continue
            if in_group:
                current.layout.append(word)
        return pools

    def disks(self) -> list[Disk]:
        """The node's disks from lsblk, each with what it held: pools, volume groups, swap and mounts."""
        document = self._json("lsblk -J -O") or {}
        volumes = self.physical_volumes()
        root_pool = self.root_pool()
        found = []
        for device in document.get("blockdevices") or [] if isinstance(document, dict) else []:
            if not isinstance(device, dict) or device.get("type") != "disk":
                continue
            name = str(device.get("name") or device.get("kname") or "")
            if not name or _VIRTUAL_DISK.match(name):
                continue
            disk = Disk(
                name,
                device.get("size"),
                str(device.get("model") or "").strip() or None,
                str(device.get("serial") or "").strip() or None,
                device.get("id-link"),
                device.get("tran"),
            )
            # The disk itself too: a whole disk may be a physical volume or a pool member
            for part in _walk_blocks([device]):
                fstype = part.get("fstype")
                if fstype == "zfs_member" and part.get("label"):
                    if part["label"] not in disk.pools:
                        disk.pools.append(str(part["label"]))
                elif fstype == "LVM2_member":
                    group = volumes.get(str(part.get("path") or f"/dev/{part.get('name')}"))
                    if group and group not in disk.volume_groups:
                        disk.volume_groups.append(group)
                elif fstype == "swap":
                    _add(disk.uses, "swap")
                elif fstype == "linux_raid_member":
                    _add(disk.uses, f"RAID member {part.get('label') or ''}".strip())
                elif fstype == "crypto_LUKS":
                    _add(disk.uses, "encrypted (LUKS)")
                for target in part.get("mountpoints") or []:
                    if target and target != "[SWAP]":
                        _add(disk.uses, f"mounted at {target}")
                        disk.system = disk.system or target == "/"
            disk.system = disk.system or bool(root_pool and root_pool in disk.pools)
            uses = [f"ZFS pool {pool}" for pool in disk.pools]
            uses += [f"LVM volume group {group}" for group in disk.volume_groups]
            disk.uses = uses + disk.uses
            found.append(disk)
        return found

    def storage_status(self) -> dict[str, str]:
        """Each storage pvesm status lists and its state on the node: active, inactive or disabled."""
        return {row[0]: row[2] for row in _rows(self.output("pvesm status")) if len(row) >= 3}

    # ---- software and accounts ----

    def manual_packages(self) -> list[str]:
        return [line.strip() for line in (self.output("apt-mark showmanual") or "").splitlines() if line.strip()]

    def user_accounts(self) -> list[dict[str, Any]]:
        """The local accounts people use: the IDs Debian leaves to people, not the packages' or nobody's."""
        return [
            account
            for account in self._accounts
            if isinstance(account.get("uid"), int) and FIRST_USER_UID <= account["uid"] < FIRST_RESERVED_UID
        ]


def _add(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)
