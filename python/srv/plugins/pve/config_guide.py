# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The restore guides of a Proxmox VE inventory backup, written from the backup itself.

Four failures have a guide: a lost node while the rest of the cluster runs, a lost cluster, a file changed or deleted
by mistake, and a damaged cluster database on one node.
A single node, with no cluster, is restored as a cluster of one.
Each guide names the cluster's own nodes, addresses, disks, pools and files, and gives the commands to type; the
administrator does the restore. The steps follow the rehearsals on a two-node cluster with a QDevice (plan item C0):
the QDevice stays configured while a node is replaced, the node's own files bring back its host ID, SSH host keys and
QDevice vote, the same database copy goes onto every node, and the ABR package is installed before anyone edits a
storage.
A backup without a usable database copy gives a cluster made again, with the files of /etc/pve copied into it once
every node has joined.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping

from ...services.inventory_backup.archive import Item
from ...services.inventory_backup.guide import (
    Failure,
    FactGroup,
    Guide,
    GuideError,
    GuideSource,
    Step,
    command,
    pipeline,
)
from .config_report import (
    Corosync,
    Disk,
    FstabEntry,
    Report,
    Storage,
    ZfsPool,
    host_line,
    pam_users,
    parse_corosync,
    parse_fstab,
    parse_storage_cfg,
)

DATABASE_MEMBER = "cluster/config.db"
COROSYNC_MEMBERS = ("cluster/corosync/authkey", "cluster/corosync/corosync.conf")
CLI = "ABR CLI"
# A guide names this many guests of a node or a cluster; a longer list is counted and left to the backup's file list
GUESTS_SHOWN = 20
GUESTS_FOLDER = "cluster/pve/nodes"
PVE_FOLDER = "cluster/pve/"
# The files of /etc/pve that do not go into a new database. pmxcfs makes cluster-id and its links itself and refuses a
# copy of them. corosync.conf is the new cluster's own, and what HA last wrote about its services no longer holds.
TREE_LEFT_OUT = (
    "cluster-id",
    "local",
    "lxc",
    "openvz",
    "qemu-server",
    "corosync.conf",
    "ha/crm_commands",
    "ha/manager_status",
)
FAILURES = [
    Failure("node", "A node is lost and the rest of the cluster runs", needs=["node"]),
    Failure("cluster", "The whole cluster, or a single node without a cluster, is lost"),
    Failure("file", "A setting or a guest configuration was changed or deleted by mistake", optional=["path"]),
    Failure("database", "The cluster database of a node is damaged", optional=["node"]),
]
_GUEST = re.compile(r"^cluster/pve/nodes/([^/]+)/(qemu-server|lxc)/([0-9]+)\.conf$")
_HA_RESOURCE = re.compile(r"^(vm|ct):\s*([0-9]+)\s*$")
# HA moves the resources in these states to another node when it fences theirs, and leaves disabled and ignored ones
_HA_RECOVERED = ("started", "stopped", "enabled")
# The options of a guest configuration that hold a disk or a mount point the guest needs to start, and their volume
_GUEST_DISK = re.compile(r"^(?:ide|sata|scsi|virtio|efidisk|tpmstate|rootfs|mp)[0-9]*:\s*([^,\s]+)(.*)$", re.MULTILINE)
_REPLICATION_JOB = re.compile(r"^local:\s*([0-9]+)-[0-9]+\s*$", re.MULTILINE)
SOURCES_FOLDER = "etc/apt/sources.list.d"
_TAR_PATTERN = re.compile(r"[\\*?[]")
_UNIT_FOLDERS = ("/lib/systemd/", "/usr/lib/systemd/", "/etc/systemd/system/")
_NETWORK_FILES = ("etc/network", "usr/local/lib/systemd/network", "etc/systemd/network")
HOST_ID = "etc/hostid"
_CATEGORIES = (
    ("identity and SSH", ("etc/hostname", "etc/hosts", "etc/hostid", "etc/resolv.conf", "etc/ssh", "root")),
    (
        "storage",
        (
            "etc/iscsi",
            "var/lib/iscsi",
            "etc/multipath.conf",
            "etc/multipath",
            "etc/mdadm",
            "etc/crypttab",
            "etc/lvm",
            "etc/zfs",
            "etc/ceph",
        ),
    ),
    (
        "kernel and devices",
        (
            "etc/modules",
            "etc/modules-load.d",
            "etc/modprobe.d",
            "etc/sysctl.conf",
            "etc/sysctl.d",
            "etc/udev",
            "etc/default",
            "etc/kernel",
        ),
    ),
    ("QDevice", ("etc/corosync",)),
    ("services and other settings", ("",)),
)
# How a file of /etc/pve is changed through Proxmox rather than copied back
_PVE_WAYS = (
    ("storage.cfg", "the storages: pvesm set <storage> --<option> <value>, pvesm add or pvesm remove"),
    ("datacenter.cfg", "the datacenter options: pvesh set /cluster/options --<option> <value>"),
    (
        "user.cfg",
        "users, groups, pools, roles and permissions: pveum user, pveum group, pveum pool, pveum role, pveum acl",
    ),
    ("domains.cfg", "the authentication realms: pveum realm"),
    ("ha/", "the HA resources and rules: ha-manager add, ha-manager set, ha-manager remove"),
    ("firewall/", "the firewall: pvesh under /cluster/firewall and /nodes/<node>/firewall, or the web UI"),
    ("sdn/", "the software-defined network: pvesh under /cluster/sdn, then pvesh set /cluster/sdn to apply"),
    ("jobs.cfg", "the backup jobs: pvesh under /cluster/backup"),
    ("replication.cfg", "the replication jobs: pvesr create-local-job, pvesr update, pvesr delete"),
    ("mapping/", "the resource mappings: pvesh under /cluster/mapping"),
    ("notifications.cfg", "the notification targets and matchers: pvesh under /cluster/notifications"),
)


def _unit_name(path: str) -> str:
    """The systemd mount unit of a path, as systemd-escape --path makes it."""
    escaped = path.strip("/").replace("\\", "\\x5c").replace("-", "\\x2d").replace("/", "-")
    return f"{escaped or '-'}.mount"


def _under(path: str, prefix: str) -> bool:
    return prefix == "" or path == prefix or path.startswith(prefix + "/")


# A folder is named whole, with the links it holds that are not copied left out by name, up to this many
EXCLUDED_LINKS = 3


def _compact(chosen: set[str], every: Mapping[str, Item]) -> tuple[list[str], list[str]]:
    """The shortest list of folders and files that names the chosen paths, and the links under those folders to
    leave out: a folder stands for its members when it is at least two levels deep, as etc/apt is, all its files are
    chosen and only a few of its links are not, fewer than the members it takes."""

    def walk(folder: str, depth: int) -> tuple[list[str], list[str]]:
        members = [path for path in every if _under(path, folder)]
        if folder and depth >= 2:
            left = [path for path in members if path not in chosen]
            links_only = all(every[path].type == "link" for path in left)
            if links_only and len(left) <= EXCLUDED_LINKS and len(left) < len(members) - len(left):
                return [folder], sorted(left)
        start = len(folder) + 1 if folder else 0
        children = sorted({(folder + "/" if folder else "") + path[start:].split("/")[0] for path in members})
        names: list[str] = []
        excluded: list[str] = []
        for child in children:
            if child in every:
                if child in chosen:
                    names.append(child)
            else:
                more, less = walk(child, depth + 1)
                names += more
                excluded += less
        return names, excluded

    return walk("", 0)


def _tar_pattern(path: str) -> str:
    return _TAR_PATTERN.sub(lambda found: "\\" + found.group(0), path)


def _extract_words(archive: str, node: "NodeView", paths: set[str]) -> list[str]:
    """tar words that put the node's chosen files in place under /, with their modes and owners."""
    names, excluded = _compact(paths, node.files)
    words = ["tar", "-xzpf", archive, "--numeric-owner", "--strip-components=3", "-C", "/"]
    words += ["--exclude=" + _tar_pattern(node.member(path)) for path in excluded]
    return words + [node.member(path) for path in names]


# ---- what the guide knows of the backup ---------------------------------------------------------------------


@dataclass
class HaGuest:
    """A guest of a node that HA moves to another node when it fences the node."""

    sid: str
    folder: str
    number: str
    text: str
    state: str
    # Its disks were on the node's own storage and nowhere else, so it cannot start on another node
    stranded: bool
    # It had a disk on a node's own storage, replicated or not, which is gone when every node is lost
    local_disk: bool = False


def _ha_states(text: str | None) -> dict[str, str]:
    """The requested state of each HA resource of resources.cfg by guest ID; started when none is given."""
    states: dict[str, str] = {}
    current = None
    for line in (text or "").splitlines():
        header = _HA_RESOURCE.match(line)
        if header:
            current = header.group(2)
            states[current] = "started"
        elif current and line[:1].isspace():
            words = line.split()
            if len(words) == 2 and words[0] == "state":
                states[current] = words[1]
        elif line.strip():
            current = None
    return states


def _local_disk(config: str, storages: Mapping[str, Storage]) -> bool:
    """Whether a guest has a disk or mount point on a node's own storage, or on a device or path of the node.

    Only the current configuration counts, not its snapshots. A storage that storage.cfg does not name counts as
    shared: a guide stops the guests with local disks, and must not stop one that may run on another node.
    """
    current = config.split("\n[", 1)[0]
    for volume, options in _GUEST_DISK.findall(current):
        if volume == "none" or "media=cdrom" in options:
            continue
        if volume.startswith("/"):
            return True
        storage = storages.get(volume.split(":", 1)[0])
        if storage is not None and storage.local:
            return True
    return False


@dataclass
class NodeView:
    name: str
    report: Report | None
    links: list[str]
    hosts: tuple[str, list[str]] | None
    fstab: list[FstabEntry]
    # The node part's files and links, under nodes/<name>/files/, by their path on the node without the leading /
    files: dict[str, Item] = field(default_factory=dict)
    guests: list[str] = field(default_factory=list)
    ha_guests: list[HaGuest] = field(default_factory=list)
    # The number of each corosync link, and the node's ID and votes in the cluster
    link_numbers: list[int] = field(default_factory=list)
    nodeid: str | None = None
    votes: str | None = None

    @property
    def in_backup(self) -> bool:
        return bool(self.files) or self.report is not None

    @property
    def prefix(self) -> str:
        return f"nodes/{self.name}/files"

    @property
    def fqdn(self) -> str:
        names = self.hosts[1] if self.hosts else []
        return next((name for name in names if name.startswith(self.name + ".")), self.name)

    @property
    def address(self) -> str | None:
        """Where to reach the node: the address of its name, which SSH and the API use. A corosync link may be a
        network of its own that only the nodes are on."""
        if self.hosts:
            return self.hosts[0]
        if self.links:
            return self.links[0]
        for interface in self.report.interfaces() if self.report else []:
            if interface.addresses:
                return interface.addresses[0].split("/")[0]
        return None

    def member(self, path: str) -> str:
        return f"{self.prefix}/{path}"

    def numbered_links(self) -> list[tuple[int, str]]:
        return list(zip(self.link_numbers, self.links))

    @property
    def zfs_root(self) -> bool:
        return bool(self.report and self.report.root_pool())

    def how(self, path: str, item: Item) -> str | None:
        """How a restore treats a file of the node, restore or reference.

        The old host ID is not put back on a ZFS root: the new installation's root pool records its own host ID, and
        an old one stops the first boot in the initramfs, which finds the pool in use by another system.
        """
        if path == HOST_ID and self.zfs_root and item.how == "restore":
            return "reference"
        return item.how

    def restored(self) -> set[str]:
        """The files a restore copies back, and the links that enable systemd units."""
        chosen = set()
        for path, item in self.files.items():
            if self.how(path, item) != "restore":
                continue
            if item.type == "file" or (path.startswith("etc/systemd/system/") and item.link.startswith(_UNIT_FOLDERS)):
                chosen.add(path)
        return chosen

    def network_files(self) -> list[str]:
        return sorted(path for path in self.files if any(_under(path, prefix) for prefix in _NETWORK_FILES))

    def package_sources(self) -> list[str] | None:
        """The names of the files in /etc/apt/sources.list.d of the old node, or None when the backup lacks /etc/apt."""
        if not any(_under(path, "etc/apt") for path in self.files):
            return None
        return sorted(path.rsplit("/", 1)[1] for path in self.files if path.startswith(SOURCES_FOLDER + "/"))


class Backup:
    """The parts of a backup a guide is written from, read once."""

    def __init__(self, source: GuideSource, secret: Callable[[str], bool]) -> None:
        self.source = source
        self.secret = secret
        manifest = source.manifest
        self.items = manifest.by_path
        self.fields = manifest.fields
        names = {str(name) for name in self.fields.get("node_names") or []}
        names |= {path.split("/")[1] for path in self.items if path.startswith("nodes/") and path.count("/") >= 2}
        guests = [match for path in self.items if (match := _GUEST.match(path))]
        wanted = {
            "cluster/corosync/corosync.conf",
            "cluster/pve/corosync.conf",
            "cluster/pve/storage.cfg",
            "cluster/pve/user.cfg",
            "cluster/pve/ha/resources.cfg",
            "cluster/pve/replication.cfg",
            *(match.group(0) for match in guests),
        }
        for name in names:
            wanted |= {f"nodes/{name}/report.json", f"nodes/{name}/files/etc/hosts", f"nodes/{name}/files/etc/fstab"}
        self.content = source.read(wanted)
        self.corosync: Corosync | None = parse_corosync(
            self.text("cluster/corosync/corosync.conf") or self.text("cluster/pve/corosync.conf")
        )
        names |= {node.name for node in self.corosync.nodes} if self.corosync else set()
        self.storages: list[Storage] = parse_storage_cfg(self.text("cluster/pve/storage.cfg"))
        self.pam_users = pam_users(self.text("cluster/pve/user.cfg"))
        high_availability = _ha_states(self.text("cluster/pve/ha/resources.cfg"))
        # HA starts a guest with storage replication from its copy on another node
        replicated = set(_REPLICATION_JOB.findall(self.text("cluster/pve/replication.cfg") or ""))
        storages = {storage.id: storage for storage in self.storages}
        self.nodes: dict[str, NodeView] = {}
        for name in sorted(names):
            node = NodeView(
                name,
                Report.from_bytes(self.content.get(f"nodes/{name}/report.json")),
                self.corosync.node(name).addresses if self.corosync and self.corosync.node(name) else [],
                host_line(self.text(f"nodes/{name}/files/etc/hosts"), name),
                parse_fstab(self.text(f"nodes/{name}/files/etc/fstab")),
            )
            member = self.corosync.node(name) if self.corosync else None
            if member:
                node.link_numbers = member.link_numbers or list(range(len(member.addresses)))
                node.nodeid, node.votes = member.nodeid, member.votes
            prefix = node.prefix + "/"
            node.files = {path[len(prefix) :]: item for path, item in self.items.items() if path.startswith(prefix)}
            self.nodes[name] = node
        for match in sorted(guests, key=lambda found: int(found.group(3))):
            node = self.nodes.get(match.group(1))
            if node is None:
                continue
            kind = "VM" if match.group(2) == "qemu-server" else "CT"
            key = "name" if kind == "VM" else "hostname"
            config = self.text(match.group(0)) or ""
            label = re.search(rf"^{key}:\s*(\S+)", config, re.MULTILINE)
            number = match.group(3)
            text = f"{kind} {number}" + (f" {label.group(1)}" if label else "")
            node.guests.append(text + (" (HA)" if number in high_availability else ""))
            state = high_availability.get(number)
            if state in _HA_RECOVERED:
                sid = f"{'vm' if kind == 'VM' else 'ct'}:{number}"
                local = _local_disk(config, storages)
                stranded = local and number not in replicated
                node.ha_guests.append(HaGuest(sid, match.group(2), number, text, state, stranded, local))
        cluster = self.fields.get("cluster") if isinstance(self.fields.get("cluster"), dict) else {}
        self.taken_from = cluster.get("taken_from")
        self.quorate = cluster.get("quorate")
        self.cluster_name = self.fields.get("cluster_name") or (self.corosync.cluster_name if self.corosync else None)

    def text(self, path: str) -> str | None:
        content = self.content.get(path)
        return content.decode("utf-8", "replace") if content is not None else None

    @property
    def standalone(self) -> bool:
        """A node in no cluster: no corosync.conf, or one that names no nodes on a single node without a cluster name."""
        if self.corosync is None:
            return True
        return not self.corosync.nodes and len(self.nodes) <= 1 and not self.fields.get("cluster_name")

    @property
    def database(self) -> bool:
        return DATABASE_MEMBER in self.items

    @property
    def corosync_files(self) -> bool:
        return all(path in self.items for path in COROSYNC_MEMBERS)

    def node(self, name: Any, *, required: bool) -> NodeView | None:
        text = str(name or "").strip()
        if not text:
            if required and len(self.nodes) != 1:
                raise GuideError("Name the node the guide is for; the backup holds " + ", ".join(self.nodes))
            return next(iter(self.nodes.values())) if len(self.nodes) == 1 else None
        if text not in self.nodes:
            raise GuideError(f"The backup holds no node {text}; its nodes are " + ", ".join(self.nodes))
        return self.nodes[text]

    def selector(self) -> list[str]:
        """The CLI's options that name this backup."""
        return ["--name", self.source.name, "--repo", self.source.repository_name]

    def extract(self, archive: str, paths: list[str] | None = None) -> str:
        words = [
            "abr",
            "inventory-backup",
            "extract",
            "--name",
            self.source.name,
            "--repo",
            self.source.repository_name,
        ]
        for path in paths or []:
            words += ["--path", path]
        return command([*words, "--archive", archive])

    def verify_step(self) -> Step:
        return Step(
            "Check the backup",
            CLI,
            [
                "Open the backup and check every file against its manifest, and the database copy. A guide is only as "
                "good as the backup it is written from: when this one is damaged, ask for the guide of an earlier one."
            ],
            [
                command(
                    [
                        "abr",
                        "inventory-backup",
                        "verify",
                        "--name",
                        self.source.name,
                        "--repo",
                        self.source.repository_name,
                    ]
                )
            ],
        )

    def inventory_words(self) -> list[str]:
        return ["--name", self.source.inventory_name or "<inventory>"]


# ---- facts ---------------------------------------------------------------------------------------------------


def _version_text(report: Report | None) -> str | None:
    versions = report.versions() if report else {}
    parts = [f"{name} {versions[name]}" for name in ("pve-manager", "proxmox-ve") if versions.get(name)]
    if versions.get("kernel"):
        parts.append(f"kernel {versions['kernel']}")
    return ", ".join(parts) or None


def _root_text(report: Report | None, disks: list[Disk]) -> str | None:
    root = report.root_mount() if report else None
    if root is None:
        return None
    source, fstype = root
    system = [disk.name for disk in disks if disk.system]
    on = f" on {', '.join(system)}" if system else ""
    if fstype == "zfs":
        return f"ZFS, pool {source.split('/', 1)[0]}{on}"
    groups = sorted({group for disk in disks if disk.system for group in disk.volume_groups})
    return f"{fstype} on {source}" + (f", volume group {', '.join(groups)}" if groups else "") + on


def _local_storages(backup: Backup, node: NodeView) -> list[tuple[Storage, str | None]]:
    """The storages on the node's own disks, with their state there as pvesm status said."""
    states = node.report.storage_status() if node.report else {}
    return [
        (storage, states.get(storage.id))
        for storage in backup.storages
        if storage.local and storage.on(node.name) and not storage.disabled
    ]


def _storage_text(storage: Storage, state: str | None) -> str:
    detail = {
        "dir": storage.options.get("path"),
        "btrfs": storage.options.get("path"),
        "zfspool": f"pool {storage.options.get('pool')}",
        "lvm": f"volume group {storage.options.get('vgname')}",
        "lvmthin": f"thin pool {storage.options.get('vgname')}/{storage.options.get('thinpool')}",
    }.get(storage.type)
    text = f"{storage.id} ({storage.type}{', ' + detail if detail else ''})"
    return text + (f", {state} on this node" if state and state != "active" else "")


def node_facts(backup: Backup, node: NodeView) -> FactGroup:
    group = FactGroup(f"Node {node.name}")
    report = node.report
    disks = report.disks() if report else []
    group.add("Host name", node.fqdn)
    if node.links:
        group.add("Cluster links", [f"link {number}: {address}" for number, address in node.numbered_links()])
    if report:
        group.add(
            "Addresses",
            [f"{item.name} {', '.join(item.addresses)}" for item in report.interfaces() if item.addresses],
        )
        group.add("Gateway", [f"{gateway} on {device}" if device else gateway for gateway, device in report.gateways()])
        group.add("Version", _version_text(report))
        group.add("Root file system", _root_text(report, disks))
        group.add("Boot", report.boot_mode())
        group.add(
            "Network cards",
            [
                f"{item.name} {item.mac or ''}".rstrip()
                + (f" ({', '.join(item.altnames)})" if item.altnames else "")
                + (f", in {item.master}" if item.master else "")
                for item in report.interfaces()
                if item.card
            ],
        )
        group.add(
            "Disks",
            [
                f"{disk.describe()}: {', '.join(disk.uses) or 'not in use'}" + (" (system)" if disk.system else "")
                for disk in disks
            ],
        )
        group.add(
            "ZFS pools",
            [" ".join(value for value in (pool.name, pool.size, pool.health) if value) for pool in report.pools()],
        )
        thin = {}
        for volume in report.logical_volumes():
            if volume.thin_pool:
                thin.setdefault(volume.vg, []).append(f"thin pool {volume.name} {volume.size}")
        group.add(
            "Volume groups",
            [
                f"{name} {size}" + (f": {', '.join(thin[name])}" if name in thin else "")
                for name, size in report.volume_groups().items()
            ],
        )
    group.add("Storages", [_storage_text(storage, state) for storage, state in _local_storages(backup, node)])
    group.add("Guests", guest_text(node.guests, f"{GUESTS_FOLDER}/{node.name}"))
    if report:
        group.add("Local accounts", [f"{account['name']} (UID {account['uid']})" for account in report.user_accounts()])
        packages = report.manual_packages()
        if packages:
            group.add("Packages", f"{len(packages)} installed by hand (apt-mark showmanual)")
    if not node.in_backup:
        group.add("In the backup", "no: the node did not answer when the backup was made")
    return group


def cluster_facts(backup: Backup) -> FactGroup:
    group = FactGroup(f"Cluster {backup.cluster_name}" if backup.cluster_name else "Node without a cluster")
    if backup.corosync:
        group.add(
            "Nodes",
            [
                f"{node.name} (ID {node.nodeid}): {', '.join(node.addresses) or 'no address'}"
                for node in backup.corosync.nodes
            ],
        )
        qdevice = backup.corosync.qdevice
        if qdevice:
            group.add("QDevice", f"{qdevice.get('host')}, {qdevice.get('algorithm') or qdevice.get('model')}")
        version = backup.corosync.config_version
        group.add("Corosync config", f"version {version}" if version else None)
    if backup.database:
        source = f", taken from {backup.taken_from}" if backup.taken_from else ""
        group.add("Database copy", f"yes{source}" + (", which was not quorate" if backup.quorate is False else ""))
    else:
        group.add("Database copy", "no: the file tree of /etc/pve is what a restore starts from")
    group.add("Backup", f"{backup.source.name}, made {backup.source.created_at}, in {backup.source.repository_name}")
    return group


def _warnings(backup: Backup, nodes: list[NodeView]) -> list[str]:
    warnings = []
    if backup.fields.get("partial"):
        warnings.append("The backup is partial: a node did not answer or a part was cut short. The run said:")
        warnings += [str(line) for line in backup.fields.get("warnings") or []]
    for node in nodes:
        if not node.in_backup:
            warnings.append(
                f"The backup holds no part of node {node.name}: its files and report are missing, so its steps name "
                "only what the cluster part knows. An earlier backup may have it."
            )
        elif node.report is None:
            warnings.append(
                f"The backup has no readable report of node {node.name}, so its disks and cards are unknown"
            )
    versions = sorted({version for node in backup.nodes.values() if (version := _version_text(node.report))})
    if len(versions) > 1:
        warnings.append("The nodes ran different versions: " + "; ".join(versions))
    return warnings


def _data(backup: Backup, nodes: list[NodeView]) -> dict[str, Any]:
    """What the guide was written from, for a reader that lays it out itself."""

    def node_data(node: NodeView) -> dict[str, Any]:
        report = node.report
        return {
            "name": node.name,
            "fqdn": node.fqdn,
            "links": node.links,
            "link_numbers": node.link_numbers,
            "in_backup": node.in_backup,
            "versions": report.versions() if report else {},
            "interfaces": [asdict(item) for item in report.interfaces()] if report else [],
            "gateways": [list(item) for item in report.gateways()] if report else [],
            "disks": [asdict(disk) for disk in report.disks()] if report else [],
            "pools": [asdict(pool) for pool in report.pools()] if report else [],
            "volume_groups": report.volume_groups() if report else {},
            "storages": [
                {"id": storage.id, "type": storage.type, "state": state, **storage.options}
                for storage, state in _local_storages(backup, node)
            ],
            "guests": node.guests,
            "accounts": report.user_accounts() if report else [],
        }

    return {
        "cluster": {
            "name": backup.cluster_name,
            "standalone": backup.standalone,
            "nodes": [asdict(node) for node in backup.corosync.nodes] if backup.corosync else [],
            "qdevice": backup.corosync.qdevice if backup.corosync else None,
            "database": backup.database,
            "taken_from": backup.taken_from,
        },
        "nodes": [node_data(node) for node in nodes],
    }


# ---- steps that a node's restore shares ----------------------------------------------------------------------


def _per_node(nodes: list[NodeView], lines_of: Callable[[NodeView], list[str]]) -> list[str]:
    """Commands for each node, headed by the node's name when there are several."""
    commands: list[str] = []
    for node in nodes:
        lines = lines_of(node)
        if not lines:
            continue
        if len(nodes) > 1:
            commands.append(f"# on {node.name}")
        commands += lines
    return commands


def install_step(backup: Backup, nodes: list[NodeView]) -> Step:
    text = []
    data_disks = False
    for node in nodes:
        report = node.report
        disks = report.disks() if report else []
        interfaces = [item for item in report.interfaces() if item.addresses] if report else []
        address = next(
            (f"{item.addresses[0]} on {item.name}" for item in interfaces), node.address or "its old address"
        )
        gateway = ", ".join(gateway for gateway, _ in report.gateways()) if report else ""
        line = f"{node.name}: version {_version_text(report) or 'unknown'}; host name {node.fqdn}, "
        line += f"address {address}" + (f", gateway {gateway}" if gateway else "")
        root = _root_text(report, disks)
        if root:
            line += f"; root file system {root}"
        data = [disk for disk in disks if not disk.system and disk.uses]
        if data:
            line += "; leave alone the data disks " + "; ".join(disk.describe() for disk in data)
            data_disks = True
        text.append(line + ".")
    known = "ABR knows" if backup.standalone else "the cluster and ABR know"
    text.append(f"Use the same name and address: {known} the node by them.")
    if data_disks:
        text[-1] += (
            ' A ZFS installation takes every disk it finds and overwrites its pools: set the data disks to "do not '
            'use" in the installer.'
        )
    return Step(
        "Install Proxmox VE" if len(nodes) == 1 else "Install the nodes",
        "the new machine" if len(nodes) == 1 else "every node",
        text,
    )


def copy_step(backup: Backup, nodes: list[NodeView], archive: str) -> Step:
    def lines(node: NodeView) -> list[str]:
        chosen = node.restored()
        if not chosen:
            return []
        found = []
        for title, prefixes in _CATEGORIES:
            part = {path for path in chosen if any(_under(path, prefix) for prefix in prefixes)}
            chosen -= part
            if not part:
                continue
            found += [f"# {title}", command(_extract_words(archive, node, part))]
        return found

    commands = _per_node(nodes, lines)
    hosts = "/etc/hosts" if backup.standalone else "/etc/hosts (Proxmox finds the other nodes through it)"
    settings = "storage and kernel" if backup.standalone else "storage, kernel and QDevice"
    zfs = [node.name for node in nodes if node.zfs_root]
    host_id = "" if len(zfs) == len(nodes) else "/etc/hostid (a ZFS data pool then imports without -f), "
    text = [
        f"Put back the files a restore copies: {hosts}, the SSH host keys (ABR's pinned key stays valid), {host_id}"
        f"the {settings} settings, root's SSH files and the links that enable services. Files kept for reference, "
        "such as the network settings, are not copied here. Do not reboot yet."
    ]
    if zfs:
        text.append(
            f"{', '.join(zfs)} {'has' if len(zfs) == 1 else 'have'} a ZFS root file system and does not get its old "
            "/etc/hostid back: the new installation's root pool records its own host ID, and an old one stops the "
            "first boot, which finds the pool in use by another system. The old data pools are imported with -f "
            "instead, once the old machine is off for good."
        )
    if not commands:
        text.append("The backup holds no files of this node to copy back.")
    return Step("Copy the node's files back", nodes[0].name if len(nodes) == 1 else "every node", text, commands)


def network_step(backup: Backup, nodes: list[NodeView], archive: str) -> Step | None:
    def lines(node: NodeView) -> list[str]:
        files = node.network_files()
        if not files:
            return []
        found = ["ip -br link"]
        if "etc/network/interfaces" in node.files:
            found.append(
                pipeline(
                    command(["tar", "-xzOf", archive, node.member("etc/network/interfaces")]),
                    "diff -u /etc/network/interfaces -",
                )
            )
        words = ["tar", "-xzpf", archive, "--numeric-owner", "--strip-components=3", "-C", "/"]
        folders = [prefix for prefix in _NETWORK_FILES if any(_under(path, prefix) for path in files)]
        found += ["# only when the cards have the old names", command(words + [node.member(path) for path in folders])]
        return found

    commands = _per_node(nodes, lines)
    if not commands:
        return None
    cards = []
    for node in nodes:
        own = [
            f"{item.name} {item.mac}" + (f" in {item.master}" if item.master else "")
            for item in (node.report.interfaces() if node.report else [])
            if item.card
        ]
        if own:
            cards.append((f"{node.name}: " if len(nodes) > 1 else "") + ", ".join(own))
    text = [
        "The network settings and the pins of the card names depend on the old hardware, so they are kept for "
        "reference. Compare the new node's cards with the old ones"
        + (": " + "; ".join(cards) + "." if cards else ".")
        + " When the names match, take the old settings with the last command. When they do not, edit "
        "/etc/network/interfaces after the old one, or pin the names first with pve-network-interface-pinning "
        "generate. A wrong file can cut the node off the network: keep its console open."
    ]
    return Step("Check the network settings", nodes[0].name if len(nodes) == 1 else "every node", text, commands)


def _held(title: str, held: list[str]) -> list[str]:
    """A note naming what the disks held, one disk on the same line, several on lines of their own."""
    if len(held) == 1:
        return [f"# {title}, on {held[0]}"]
    return [f"# {title}" + (", on:" if held else "")] + [f"#   {entry}" for entry in held]


def _pool_lines(
    pool: str, layout: ZfsPool | None, disks: list[Disk], datasets: list[str], force: bool = False
) -> list[str]:
    """The commands for a pool; force adds -f, which a new installation's host ID makes necessary."""
    devices = layout.layout if layout and layout.layout else [("raw", "<disks>")]
    lines = _held(f"ZFS pool {pool}", [disk.describe() for disk in disks if pool in disk.pools])
    survived = "# when its disks survived"
    survived += " (-f: the new installation has another host ID, the old machine stays off):" if force else ":"
    lines += [
        survived,
        command(["zpool", "import", *(["-f"] if force else []), pool]),
        "# when they did not, on new disks in the old layout, with the new disks' names in place of the old:",
        command(["zpool", "create", "-o", "ashift=12", pool, *devices]),
    ]
    return lines + [command(["zfs", "create", "-p", dataset]) for dataset in datasets]


def _group_lines(group: str, thin: list[tuple[str, str]], report: Report, disks: list[Disk]) -> list[str]:
    volumes = sorted(path for path, owner in report.physical_volumes().items() if owner == group)
    held = [disk.describe() for disk in disks if group in disk.volume_groups]
    lines = _held(f"LVM volume group {group}", held) + [
        "# when its disks survived:",
        command(["vgchange", "-ay", group]),
        "# when they did not, on new disks, with the new disks' names in place of the old:",
        command(["pvcreate", *(volumes or ["<disk>"])]),
        command(["vgcreate", group, *(volumes or ["<disk>"])]),
    ]
    lines += [
        command(["lvcreate", "--type", "thin-pool", "-L", size.lstrip("<"), "-n", name, group]) for name, size in thin
    ]
    return lines


def storage_step(backup: Backup, nodes: list[NodeView]) -> Step | None:
    notes: list[str] = []

    def lines(node: NodeView) -> list[str]:
        report = node.report
        if report is None:
            return []
        disks = report.disks()
        pools = {pool.name: pool for pool in report.pools()}
        root_pool = report.root_pool()
        system_groups = {group for disk in disks if disk.system for group in disk.volume_groups}
        thin_sizes = {(volume.vg, volume.name): volume.size for volume in report.logical_volumes() if volume.thin_pool}
        mounts = report.mounts()
        found: list[str] = []
        zfs: dict[str, list[str]] = {}
        groups: dict[str, list[tuple[str, str]]] = {}
        for storage, state in _local_storages(backup, node):
            if state is not None and state != "active":
                notes.append(f"{storage.id} was {state} on {node.name}, so nothing is made for it.")
                continue
            if storage.type == "zfspool":
                dataset = storage.options.get("pool", "")
                pool = dataset.split("/", 1)[0]
                if pool:
                    datasets = zfs.setdefault(pool, [])
                    # The installer makes rpool/data on a ZFS root
                    if "/" in dataset and dataset != f"{root_pool}/data" and dataset not in datasets:
                        datasets.append(dataset)
            elif storage.type in ("lvm", "lvmthin"):
                group, thin = storage.options.get("vgname", ""), storage.options.get("thinpool")
                if not group:
                    continue
                entry = groups.setdefault(group, [])
                if thin and (group, thin) in thin_sizes and (group not in system_groups or thin != "data"):
                    entry.append((thin, thin_sizes[(group, thin)]))
            elif storage.type in ("dir", "btrfs"):
                found += _mount_lines(node, storage, mounts)
        for pool, datasets in zfs.items():
            if pool != root_pool:
                found += _pool_lines(pool, pools.get(pool), disks, datasets, force=node.zfs_root)
            elif datasets:
                found += ["# datasets on the system pool, which the installer made"]
                found += [command(["zfs", "create", "-p", dataset]) for dataset in datasets]
        for group, thin in groups.items():
            if group in system_groups:
                if thin:
                    found += [f"# volume group {group} is on the system disk; the installer made it"]
                    found += [
                        command(["lvcreate", "--type", "thin-pool", "-L", size.lstrip("<"), "-n", name, group])
                        for name, size in thin
                    ]
                continue
            found += _group_lines(group, thin, report, disks)
        return found

    commands = _per_node(nodes, lines)
    if not commands and not notes:
        return None
    text = [
        "Bring back the pools, volume groups and mounts the node's storages use. ABR never makes or wipes them: "
        "choose the disks yourself. Mount the disks of directory storages before the Proxmox services start, or "
        "Proxmox makes the missing folder as an empty one on the root file system."
    ]
    text += notes
    return Step("Disks, pools and volume groups", nodes[0].name if len(nodes) == 1 else "every node", text, commands)


def _mount_lines(node: NodeView, storage: Storage, mounts: list[tuple[str, str, str]]) -> list[str]:
    path = storage.options.get("path") or ""
    found = [target for target, _, _ in mounts if target != "/" and _under(path, target)]
    if not path or not found:
        return []
    target = max(found, key=len)
    source, fstype = next((source, fstype) for name, source, fstype in mounts if name == target)
    if fstype == "zfs":
        # ZFS mounts its datasets by itself once their pool is there
        return []
    unit = _unit_name(target)
    where = (
        f"at {path}, on {source} ({fstype}) mounted at {target}"
        if path != target
        else f"on {source} ({fstype}) at {path}"
    )
    lines = [f"# storage {storage.id} {where}"]
    if f"etc/systemd/system/{unit}" in node.files:
        return lines + [
            "# its mount unit came back with the node's files",
            "systemctl daemon-reload",
            command(["systemctl", "start", unit]),
        ]
    entry = next((entry for entry in node.fstab if entry.target == target), None)
    if entry is None:
        return lines + [command(["mkdir", "-p", target]), f"# mount {source} at {target} and add it to /etc/fstab"]
    lines += ["# the line of the old /etc/fstab; a new disk has a new UUID (blkid)"]
    return lines + [
        command(["mkdir", "-p", target]),
        f"echo {shlex.quote(entry.line)} >> /etc/fstab",
        command(["mount", target]),
    ]


def accounts_step(backup: Backup, nodes: list[NodeView]) -> Step | None:
    missing: list[str] = []

    def lines(node: NodeView) -> list[str]:
        accounts = node.report.user_accounts() if node.report else []
        found = []
        for account in accounts:
            name, uid, gid = str(account.get("name")), account.get("uid"), account.get("gid", account.get("uid"))
            found.append(f"getent group {gid} >/dev/null || groupadd -g {gid} {shlex.quote(name)}")
            found.append(
                command(
                    ["useradd", "-m", "-u", str(uid), "-g", str(gid), "-d", str(account.get("home") or f"/home/{name}")]
                    + ["-s", str(account.get("shell") or "/bin/bash"), name]
                )
            )
            found.append(command(["passwd", name]))
        known = {str(account.get("name")) for account in accounts}
        missing.extend(f"{user}@pam has no account on {node.name}" for user in backup.pam_users if user not in known)
        return found

    commands = _per_node(nodes, lines)
    if not commands and not missing:
        return None
    text = [
        "Make the local accounts again with their old IDs; the backup holds no passwords, so set them anew. Every "
        "@pam user of the cluster needs an account on each node."
    ]
    text += [f"Note: {line}." for line in missing]
    return Step("Local accounts", nodes[0].name if len(nodes) == 1 else "every node", text, commands)


def _find_pattern(name: str) -> str:
    """A file name as find -name takes it, its pattern characters escaped."""
    return re.sub(r"([\\*?\[])", r"\\\1", name)


def _sources_lines(node: NodeView) -> list[str]:
    """Remove the package sources the new installation brought and the old node did not have."""
    kept = node.package_sources()
    if kept is None:
        return []
    words: list[Any] = ["find", "/" + SOURCES_FOLDER, "-maxdepth", "1", "-type", "f"]
    words += [("raw", "\\("), "-name", "*.list", "-o", "-name", "*.sources", ("raw", "\\)")]
    words += [("raw", f"! -name {shlex.quote(_find_pattern(name))}") for name in kept]
    return ["# sources of the new installation that the old node did not have", command(words + ["-print", "-delete"])]


def packages_step(backup: Backup, nodes: list[NodeView], archive: str) -> Step:
    def lines(node: NodeView) -> list[str]:
        found = _sources_lines(node) + ["apt update", "apt full-upgrade", "pveversion"]
        if node.report and node.report.manual_packages() and f"nodes/{node.name}/report.txt" in backup.items:
            listing = f"/root/{node.name}-packages.txt"
            found.append(
                pipeline(
                    command(["tar", "-xzOf", archive, f"nodes/{node.name}/report.txt"]),
                    "sed -n '/^\\$ apt-mark showmanual$/,/^\\$ /{/^\\$ /d;/^$/d;p}'",
                    f"sort -u > {shlex.quote(listing)}",
                )
            )
            found.append(pipeline("apt-mark showmanual", "sort -u", f"comm -23 {shlex.quote(listing)} -"))
        if backup.corosync and backup.corosync.qdevice:
            found.append("apt install corosync-qdevice")
        return found

    versions = "; ".join(f"{node.name} {_version_text(node.report)}" for node in nodes if _version_text(node.report))
    text = []
    if any(node.package_sources() is not None for node in nodes):
        text.append(
            "The restored /etc/apt holds the old package sources, beside those the new installation brought. The first "
            "command removes and names the ones the old node did not have: on a node without a subscription apt update "
            "fails with 401 Unauthorized for the enterprise repositories."
        )
    text.append(
        "Bring the node to the version it had"
        + (f" ({versions})" if versions else "")
        + (" or newer." if backup.standalone else " or newer, the same on every node.")
        + " The last commands list the packages the old node had installed by hand and this one lacks: install those "
        "it needs with apt install."
    )
    if backup.corosync and backup.corosync.qdevice:
        text.append(
            "The cluster has a QDevice: the node needs the corosync-qdevice package; its own QDevice files came "
            "back with the node's files."
        )
    return Step(
        "Packages and version", nodes[0].name if len(nodes) == 1 else "every node", text, _per_node(nodes, lines)
    )


def guest_text(guests: list[str], folder: str) -> str:
    """The guests in one line: all of a short list, the first ones and a count of a long one."""
    if len(guests) <= GUESTS_SHOWN:
        return ", ".join(guests)
    return (
        f"{', '.join(guests[:GUESTS_SHOWN])} and {len(guests) - GUESTS_SHOWN} more, {len(guests)} in all, whose "
        f"configurations are under {folder} in the backup"
    )


def abr_step(backup: Backup, guests: list[str], folder: str) -> Step:
    words = ["abr", "inventory", "edit", *backup.inventory_words(), "--password"]
    what, reach = ("node", "") if backup.standalone else ("cluster", " for the whole cluster")
    text = [
        f"Set the {what} up again in ABR with root's password: it installs the ABR package and writes the abr storage "
        "again. Do it before anyone edits a storage: on a node without the package, the next change of storage.cfg "
        f"drops the abr storage{reach}. Then rescan the inventory and restore the guests whose disks were on the lost "
        "local storage."
    ]
    commands = [command(words), command(["abr", "inventory", "rescan", *backup.inventory_words()])]
    if guests:
        text.append(f"Guests in the backup: {guest_text(guests, folder)}.")
    if len(guests) > GUESTS_SHOWN:
        text.append(f"The last command lists the files under {folder}, the configurations of every guest among them.")
        commands.append(command(["abr", "inventory-backup", "files", *backup.selector(), "--path", folder]))
    return Step("ABR", CLI, text, commands)


def _ha_names(guests: list[HaGuest]) -> str:
    return guest_text([guest.text for guest in guests], GUESTS_FOLDER)


def _each_ha_guest(guests: list[HaGuest], line: Callable[[HaGuest], str]) -> list[str]:
    """A command for each guest of a short list; a long one gets the first ones and a note for the rest."""
    lines = [line(guest) for guest in guests[:GUESTS_SHOWN]]
    if len(guests) > GUESTS_SHOWN:
        lines.append(f"# and the same for the other {len(guests) - GUESTS_SHOWN}")
    return lines


def ha_hold(node: NodeView) -> tuple[list[str], list[str]]:
    """What to tell and type on a node that runs while the lost node is away, so that HA leaves alone the HA guests
    whose disks were on its own storage."""
    stranded = [guest for guest in node.ha_guests if guest.stranded]
    if not stranded:
        return [], []
    text = (
        f"HA fences {node.name} and recovers its HA guests to the nodes that run. {_ha_names(stranded)} had disks on "
        f"its own storage, which are gone with it, and cannot start anywhere else. Disable every such guest in HA, so "
        "that HA neither starts nor moves it before ABR has restored its disks."
    )
    commands = ["ha-manager status"]
    commands += _each_ha_guest(stranded, lambda guest: command(["ha-manager", "set", guest.sid, "--state", "disabled"]))
    return [text], commands


def ha_moved_step(node: NodeView, others: list[NodeView]) -> Step | None:
    """Bring the HA guests HA moved off the lost node back to it, once it is in the cluster again."""
    if not node.ha_guests:
        return None
    stranded = [guest for guest in node.ha_guests if guest.stranded]
    whole = [guest for guest in node.ha_guests if not guest.stranded]
    text = [
        f"HA moved the HA guests of {node.name} to other nodes when it fenced it: their configurations are there now, "
        f"not in /etc/pve/nodes/{node.name}, and the node did not get them back when it joined. ha-manager status "
        f"names the node each is on. One it shows on {node.name} was not moved, as when HA's rules allow no other "
        "node: leave out its command."
    ]
    commands = ["ha-manager status"]
    if stranded:
        where = "" if len(others) == 1 else ", with the node it is on in place of <node>"
        text.append(
            f"Move the configurations of {_ha_names(stranded)} back to {node.name}{where}: ABR restores their disks "
            "there in the next step. Or leave a guest where HA put it and have ABR restore it there, onto a storage of "
            "that node."
        )

        def move(guest: HaGuest) -> str:
            target = f"/etc/pve/nodes/{node.name}/{guest.folder}/"
            if len(others) == 1:
                # With one other node HA had no choice
                return command(["mv", f"/etc/pve/nodes/{others[0].name}/{guest.folder}/{guest.number}.conf", target])
            return command(["mv", ("raw", f"/etc/pve/nodes/<node>/{guest.folder}/{guest.number}.conf"), target])

        commands += _each_ha_guest(stranded, move)
    if whole:
        one = len(whole) == 1
        text.append(
            f"{_ha_names(whole)} {'needs' if one else 'need'} no restore: {'its' if one else 'their'} disks are on "
            f"shared storage or replicated, and HA goes on with {'it' if one else 'them'} on the other node. "
            f"ha-manager migrate brings {'it' if one else 'one'} back to {node.name} when you want it there."
        )
        commands.append(f"# only when you want {'it' if one else 'them'} on {node.name} again")
        commands += _each_ha_guest(whole, lambda guest: command(["ha-manager", "migrate", guest.sid, node.name]))
    return Step("Guests HA moved", node.name, text, commands)


def ha_release_step(node: NodeView) -> Step | None:
    """Give the HA guests whose disks ABR restored their old HA state again."""
    stranded = [guest for guest in node.ha_guests if guest.stranded]
    if not stranded:
        return None
    return Step(
        "Give the HA guests back to HA",
        node.name,
        [f"Once ABR has restored their disks, set {_ha_names(stranded)} to the HA state each had before."],
        _each_ha_guest(
            stranded,
            lambda guest: command(
                ["ha-manager", "set", guest.sid, "--state", "started" if guest.state == "enabled" else guest.state]
            ),
        ),
    )


def _lost_ha_guests(nodes: list[NodeView]) -> list[HaGuest]:
    """The HA guests HA starts by itself that had a disk on a node's own storage."""
    return [
        guest
        for node in nodes
        for guest in node.ha_guests
        if guest.local_disk and guest.state in ("started", "enabled")
    ]


def cluster_ha_hold_step(nodes: list[NodeView]) -> Step | None:
    """Keep HA from the guests whose disks went with the nodes, until ABR has restored them."""
    guests = _lost_ha_guests(nodes)
    if not guests:
        return None
    text = [
        f"HA starts its guests as soon as the nodes are up. {_ha_names(guests)} had disks on a node's own storage. "
        "Where these disks are gone the start fails, and within a minute HA holds the guest in the error state, in "
        "which it refuses every start, also after a restore.",
        "Disable every such guest in HA until ABR has restored its disks: this clears the error state too. Leave out "
        "the command of a guest that ha-manager status shows as started, since its disks are there.",
    ]
    commands = ["ha-manager status"]
    commands += _each_ha_guest(guests, lambda guest: command(["ha-manager", "set", guest.sid, "--state", "disabled"]))
    return Step("Hold the HA guests", nodes[0].name, text, commands)


def cluster_ha_release_step(nodes: list[NodeView]) -> Step | None:
    guests = _lost_ha_guests(nodes)
    if not guests:
        return None
    return Step(
        "Give the HA guests back to HA",
        nodes[0].name,
        [f"Once ABR has restored their disks, start the guests you disabled in HA again: {_ha_names(guests)}."],
        _each_ha_guest(guests, lambda guest: command(["ha-manager", "set", guest.sid, "--state", "started"])),
    )


def cleanup_step(nodes: list[NodeView], archive: str, local_archive: str) -> Step:
    def lines(node: NodeView) -> list[str]:
        return [command(["rm", "-f", archive, f"/root/{node.name}-packages.txt"])]

    return Step(
        "Remove the downloaded files",
        "every node and " + CLI if len(nodes) > 1 else f"{nodes[0].name} and {CLI}",
        ["The archive holds the cluster's keys. Remove it from the nodes and from the machine it was downloaded to."],
        _per_node(nodes, lines) + ["# on the machine with the ABR CLI", command(["rm", "-f", local_archive])],
    )


def download_step(
    backup: Backup,
    title: str,
    archive_name: str,
    paths: list[str] | None,
    nodes: list[NodeView],
    *,
    later: bool = False,
    secret: bool = True,
    cluster_down: bool = False,
) -> Step:
    """Download members of the backup with the ABR CLI and copy the archive to the nodes that need it.

    cluster_down: pve-cluster does not run on the nodes, so they refuse root's SSH keys and scp asks for a password.
    """
    sign_in = ["-o", "PubkeyAuthentication=no"] if cluster_down else []
    copies = [command(["scp", *sign_in, archive_name, f"root@{node.address or node.name}:/root/"]) for node in nodes]
    text = [
        ("The archive holds keys: keep it where only root reads it. " if secret else "")
        + f"Copy it to {'each node' if len(nodes) > 1 else 'the node'} "
        f"as /root/{archive_name}" + (", once the node is installed." if later else ".")
    ]
    if cluster_down:
        # PVE links /root/.ssh/authorized_keys to /etc/pve/priv/authorized_keys, which pve-cluster serves
        text.append(
            "pve-cluster does not run there, so /etc/pve is empty, and Proxmox VE keeps root's authorized_keys in "
            "/etc/pve/priv: the node refuses every SSH key of root until its database is back. scp signs in with "
            "root's password instead. When its SSH server takes no password for root, put the archive there from the "
            "node's console."
        )
    if later:
        copies = [
            f"# once {node.name} is installed\n{line}" if len(nodes) > 1 else line for node, line in zip(nodes, copies)
        ]
        # An installation makes new SSH host keys, and scp refuses a node whose key it knows as another
        text.append(
            "A node that is installed again has new SSH host keys: when scp refuses because the host key changed, "
            "remove the old one from known_hosts with ssh-keygen -R and the node's address. The node's own keys come "
            "back with its files, so the host key changes a second time, back to the old one, when the node reboots."
        )
    return Step(title, CLI, text, [backup.extract(archive_name, paths), *copies])


# ---- the guides ----------------------------------------------------------------------------------------------


def _heading(backup: Backup, failure: str, title: str, nodes: list[NodeView]) -> Guide:
    guide = Guide(failure, title)
    guide.facts = [cluster_facts(backup)] + [node_facts(backup, node) for node in nodes]
    guide.warnings = _warnings(backup, nodes)
    guide.data = _data(backup, nodes)
    return guide


def _old_host_key_text(nodes: list[NodeView]) -> str:
    """What to do when SSH refuses a node for the second time, now for its own host key.

    The SSH server reads its keys when it starts, so the keys copied back are in use from the reboot on.
    """
    which, address = "each node", "and the node's address"
    if len(nodes) == 1:
        which, address = "the node", nodes[0].address or nodes[0].name
    return (
        f"If your machine accepted the new installation's host key, SSH now refuses {which} again because the host key "
        "changed. This is expected: the old key is back. Remove the new installation's key from known_hosts with "
        f"ssh-keygen -R {address}, then sign in again."
    )


def _reboot_text(node: NodeView) -> list[str]:
    what = "name, address and SSH host keys" if node.zfs_root else "name, address, host ID and SSH host keys"
    return [f"The node comes up with its old {what}.", _old_host_key_text([node])]


def _node_votes(corosync: Corosync) -> int:
    return sum(int(node.votes) if node.votes and node.votes.isdigit() else 1 for node in corosync.nodes)


def _member_words(node: NodeView, *, create: bool = False, priorities: Mapping[int, str] | None = None) -> list[str]:
    """The options of pvecm create and pvecm add that give a node its old place in the cluster.

    Every link goes with its own number: a node that joins must name exactly the links the cluster has, and without a
    link option pvecm takes the address of the node's name, which need not be on the corosync network.
    The priorities of the links are the cluster's, so only pvecm create takes them. It takes no node without a vote.
    """
    words = ["--nodeid", node.nodeid] if node.nodeid else []
    if node.votes and node.votes != "1" and not (create and node.votes == "0"):
        words += ["--votes", node.votes]
    for number, address in node.numbered_links():
        priority = (priorities or {}).get(number) if create else None
        words += [f"--link{number}", address + (f",priority={priority}" if priority else "")]
    return words


def node_guide(backup: Backup, options: Mapping[str, Any]) -> Guide:
    node = backup.node(options.get("node"), required=True)
    assert node is not None
    others = [other for other in backup.nodes.values() if other.name != node.name]
    if backup.standalone or not others:
        guide = cluster_guide(backup, options, failure="node")
        guide.summary.insert(0, f"Node {node.name} has no cluster, so restoring it is the restore of the whole.")
        return guide
    survivor = others[0]
    survivor_address = survivor.address or survivor.name
    archive_name = f"{node.name}-config.tar.gz"
    archive = f"/root/{archive_name}"
    guide = _heading(backup, "node", f"Restore guide: node {node.name} is lost", [node])
    guide.summary = [
        f"Node {node.name} of cluster {backup.cluster_name} is lost and the other nodes run. Install it again with "
        "the same name, address and version, put back its own files, and let it join the cluster again: the cluster "
        f"still holds its guest configurations in /etc/pve/nodes/{node.name}. The backup gives the node's files and "
        "report; no cluster part is needed.",
    ]
    if node.ha_guests:
        guide.summary.append(
            f"Its HA guests are the exception, {_ha_names(node.ha_guests)}: HA moves them to another node when it "
            f"fences {node.name}, with their configurations, whether or not their disks can be reached from there."
        )
    qdevice = backup.corosync.qdevice if backup.corosync else None
    remove = Step(
        "Remove the lost node from the cluster",
        f"{survivor.name} ({survivor_address})",
        [
            f"Power node {node.name} off for good first: it must never come back with its old disks. Its folder "
            f"/etc/pve/nodes/{node.name} stays and comes back to the node when it joins."
        ],
        [],
    )
    if len(backup.nodes) == 2 and not qdevice:
        remove.text.append(
            "With one of two nodes left and no QDevice the cluster has no quorum: give it one expected vote first."
        )
        remove.commands.append("pvecm expected 1")
    if qdevice:
        remove.text.append(
            "Leave the QDevice configured: pvecm qdevice remove refuses to run while a node is offline, and the "
            "cluster stays quorate through it."
        )
    held_text, held_commands = ha_hold(node)
    remove.text += held_text
    remove.commands += held_commands + [command(["pvecm", "delnode", node.name])]
    download = download_step(
        backup, "Download the node's files", archive_name, [f"nodes/{node.name}"], [node], later=True
    )
    join = Step(
        "Join the cluster",
        node.name,
        [
            f"pvecm add asks for the root password of {survivor.name}. The node gets back its storages, a new "
            "certificate and its guest configurations"
            + (", all but those of its HA guests," if node.ha_guests else "")
            + " from the cluster."
        ],
        [command(["pvecm", "add", survivor_address, *_member_words(node)])],
    )
    if qdevice:
        votes = _node_votes(backup.corosync) + int(qdevice.get("votes") or 1)
        join.text.append(
            f"Its own QDevice files brought its QDevice vote back: start the QDevice client and check that the cluster "
            f"is quorate with {votes} votes and the flag Qdevice."
        )
        join.commands += ["systemctl enable --now corosync-qdevice", "pvecm status"]
    else:
        join.commands.append("pvecm status")
    steps = [
        backup.verify_step(),
        download,
        remove,
        install_step(backup, [node]),
        copy_step(backup, [node], archive),
        network_step(backup, [node], archive),
        storage_step(backup, [node]),
        accounts_step(backup, [node]),
        packages_step(backup, [node], archive),
        Step(
            "Reboot and check",
            node.name,
            _reboot_text(node),
            ["reboot", "hostname -f", "ip -br addr", "zpool status" if node.report and node.report.pools() else "vgs"],
        ),
        join,
        node_sdn_step(backup, node),
        ha_moved_step(node, others),
        abr_step(backup, node.guests, f"{GUESTS_FOLDER}/{node.name}"),
        ha_release_step(node),
        cleanup_step([node], archive, archive_name),
    ]
    guide.steps = [step for step in steps if step is not None]
    return guide


def _database_lines(backup: Backup, archive: str) -> list[str]:
    services = ["pve-ha-lrm", "pve-ha-crm", "pve-cluster"] + ([] if backup.standalone else ["corosync"])
    lines = [
        command(["systemctl", "stop", *services]),
        "install -d -m 0700 /root/pve-cluster-before",
        "mv /var/lib/pve-cluster/config.db* /root/pve-cluster-before/",
        command(
            [
                "tar",
                "-xzpf",
                archive,
                "--numeric-owner",
                "--strip-components=1",
                "-C",
                "/var/lib/pve-cluster",
                DATABASE_MEMBER,
            ]
        ),
    ]
    if not backup.standalone:
        lines.append(
            command(
                [
                    "tar",
                    "-xzpf",
                    archive,
                    "--numeric-owner",
                    "--strip-components=2",
                    "-C",
                    "/etc/corosync",
                    *COROSYNC_MEMBERS,
                ]
            )
        )
    return lines + ["reboot"]


def cluster_guide(backup: Backup, options: Mapping[str, Any], *, failure: str = "cluster") -> Guide:
    nodes = list(backup.nodes.values())
    if not nodes:
        raise GuideError("The backup holds no node, so there is nothing to restore from it")
    single = len(nodes) == 1
    label = backup.cluster_name or nodes[0].name
    archive_name = f"{label}-config.tar.gz"
    archive = f"/root/{archive_name}"
    what = f"node {nodes[0].name}" if backup.standalone else f"cluster {backup.cluster_name}"
    from_copy = backup.database and (backup.standalone or backup.corosync_files)
    guide = _heading(backup, failure, f"Restore guide: {what} is lost", nodes)
    if backup.standalone:
        settings = "the cluster database copy" if from_copy else "the files of /etc/pve"
        guide.summary = [
            f"Node {nodes[0].name} is lost. Install it again with the same name, address and version, put back its "
            f"own files and {settings}, and restore the guests with ABR."
        ]
    else:
        settings = (
            "then the same database copy and corosync files on every node"
            if from_copy
            else "make the cluster again, copy the files of /etc/pve into it"
        )
        guide.summary = [
            f"Every node of cluster {backup.cluster_name} is lost. Install each node again with its old name, "
            f"address and version, put back its own files, {settings}, and restore the guests with ABR."
        ]
    steps: list[Step | None] = [backup.verify_step()]
    if not backup.standalone:
        keep_off = (
            "Power off every old node that still runs, or wipe its disks, until every node has the restored "
            "database: a node that comes back with a newer database leads the cluster and overwrites the "
            "restored one. Never replace the database of a node whose cluster is quorate with other nodes "
            "online."
            if from_copy
            else "Switch off for good every old node that still runs, or wipe its disks: the nodes installed again "
            "have the old names and addresses."
        )
        steps.append(Step("Keep the old nodes off", "every old node", [keep_off]))
    steps += [
        download_step(backup, "Download the backup", archive_name, None, nodes, later=True),
        install_step(backup, nodes),
        copy_step(backup, nodes, archive),
        network_step(backup, nodes, archive),
        storage_step(backup, nodes),
        accounts_step(backup, nodes),
        packages_step(backup, nodes, archive),
    ]
    where = nodes[0].name if single else "every node"
    if from_copy:
        text = [
            "Stop the cluster services, move the new installation's database away and put the backup's copy in its "
            "place, mode 0600"
            + ("" if backup.standalone else ", with the cluster's corosync key and configuration")
            + ", then reboot. pve-ha-lrm may take minutes to stop: wait for it, never kill it."
        ]
        if not single:
            text.append("Use the same copy on every node.")
        steps.append(Step("Put the cluster database back", where, text, _database_lines(backup, archive)))
    else:
        steps += [tree_step(backup, nodes, archive), tree_reboot_step(nodes), qdevice_step(backup, nodes)]
    steps.append(sdn_step(backup, nodes))
    check = ([] if backup.standalone else ["pvecm status"]) + ["ls /etc/pve/nodes", "pvesm status"]
    owner = "node's" if backup.standalone else "cluster's"
    check_text = [
        f"After the reboot /etc/pve holds the {owner} settings and guest configurations again.",
        _old_host_key_text(nodes),
    ]
    if backup.corosync and not backup.standalone:
        votes = _node_votes(backup.corosync) + (
            int(backup.corosync.qdevice.get("votes") or 1) if backup.corosync.qdevice else 0
        )
        check_text.append(f"The cluster must be quorate with {votes} votes once every node is up.")
    steps += [
        Step("Check the cluster" if not single else "Check the node", where, check_text, check),
        cluster_ha_hold_step(nodes),
        abr_step(backup, [guest for node in nodes for guest in node.guests], GUESTS_FOLDER),
        cluster_ha_release_step(nodes),
        cleanup_step(nodes, archive, archive_name),
    ]
    guide.steps = [step for step in steps if step is not None]
    if not backup.database:
        guide.warnings.append("The backup has no database copy: the guide restores from the file tree of /etc/pve")
    elif not backup.standalone and not backup.corosync_files:
        guide.warnings.append("The backup lacks the corosync key or configuration, so its database copy cannot be used")
    return guide


def _tree_words(backup: Backup, archive: str) -> list[str]:
    """tar words that unpack the files of /etc/pve a new database takes into /root/pve-tree."""
    left_out = [name for name in TREE_LEFT_OUT if PVE_FOLDER + name in backup.items]
    if any(path.startswith(PVE_FOLDER) and path.endswith("/lrm_status") for path in backup.items):
        left_out.append("nodes/*/lrm_status")
    words = ["tar", "-xzf", archive, "--strip-components=2", "-C", "/root/pve-tree"]
    return words + [f"--exclude={PVE_FOLDER}{name}" for name in left_out] + [PVE_FOLDER.rstrip("/")]


def tree_step(backup: Backup, nodes: list[NodeView], archive: str) -> Step:
    """Without a usable database copy: a new database, with the files of the tree copied in."""
    first, others = nodes[0], nodes[1:]
    where = first.name
    lines = ["install -d -m 0700 /root/pve-tree", command(_tree_words(backup, archive))]
    if backup.standalone:
        text = [
            "The backup has no database copy. The new installation's database is empty: renew the certificates and "
            "copy the files of the backup's tree into /etc/pve, priv/ included: its keys belong to the certificates "
            "beside it, and it holds the passwords and tokens of users and storages."
        ]
        lines.append("pvecm updatecerts")
    else:
        lack = (
            "lacks the corosync key or configuration its database copy needs"
            if backup.database
            else "has no database copy"
        )
        join = ", let the other nodes join it, which asks for its root password," if others else ""
        text = [
            f"The backup {lack}, so the cluster is made again: create it on {first.name}{join} and copy the files of "
            "the backup's tree into /etc/pve. The new cluster has no settings of its own yet, so all of them go in as "
            "they are: the storages, the users with their passwords and tokens, the HA resources, the firewall, SDN, "
            "the backup and replication jobs and the guest configurations, and priv/ with the keys that belong to the "
            "certificates.",
            "Only corosync.conf stays the new cluster's own. The commands give every node its old ID, votes and "
            "links; other settings the old one had are in cluster/pve/corosync.conf of the backup. The state HA keeps "
            "of its services is left out too, and HA writes it anew.",
        ]
        name = backup.cluster_name or "<cluster>"
        priorities = backup.corosync.link_priorities if backup.corosync else {}
        lines.append(command(["pvecm", "create", name, *_member_words(first, create=True, priorities=priorities)]))
        for node in others:
            join_words = ["pvecm", "add", first.address or first.name, *_member_words(node)]
            lines += [f"# then on {node.name}", command(join_words)]
        if others:
            where = f"{first.name}, and the other nodes where named"
            lines.insert(0, f"# on {first.name}")
            if _ha_states(backup.text("cluster/pve/ha/resources.cfg")):
                text.append(
                    "Stop HA on every node before the copy: it would start its guests at once, and a node that runs "
                    "one waits in its shutdown, or is reset by its watchdog, when the reboot of another node takes "
                    "the quorum away. HA starts again with the node."
                )
                lines += ["# then on every node, once all have joined", "systemctl stop pve-ha-lrm pve-ha-crm"]
            lines += [f"# then on {first.name} again, once every node has joined", "pvecm status"]
            text.append("Copy the files once pvecm status says Quorate: Yes, since /etc/pve takes none without quorum.")
    text.append(
        "The command after the copy compares the files and prints nothing when every one arrived. When it names one, "
        "copy again before you remove the unpacked tree."
    )
    lines += [
        "cp -r /root/pve-tree/. /etc/pve/",
        "(cd /root/pve-tree && find . -type f -exec cmp {} /etc/pve/{} \\;)",
        "rm -rf /root/pve-tree",
    ]
    return Step("Bring /etc/pve back from the file tree", where, text, lines)


def tree_reboot_step(nodes: list[NodeView]) -> Step:
    """The reboot the copy step puts off. The database step has its own, the file tree works on one node only."""
    effect = "The files put back before, such as the SSH host keys and kernel settings, are in use from this reboot on."
    if len(nodes) == 1:
        return Step("Reboot", nodes[0].name, [effect], ["reboot"])
    wait = "Reboot each node once every node has joined the cluster and /etc/pve holds the backup's files."
    return Step("Reboot", "every node", [wait, effect], ["reboot"])


def qdevice_step(backup: Backup, nodes: list[NodeView]) -> Step | None:
    """The QDevice of a cluster that was made again, which starts without one.

    pvecm qdevice setup signs in to every node with SSH. The nodes know each other by the host keys copied back, which
    are in use only from the reboot on. It refuses to run while a node has a QDevice certificate store.
    """
    qdevice = backup.corosync.qdevice if backup.corosync and not backup.standalone else None
    if not qdevice:
        return None
    host = str(qdevice.get("host") or "<QDevice address>")
    text = [
        "The cluster made again has no QDevice, and its old QDevice files came back with the nodes' files. Once every "
        "node is up, remove these files from every node, since pvecm qdevice setup refuses to run with them, and add "
        f"the QDevice again. corosync-qnetd must run on {host}; the setup asks for root's password there when it does "
        "not know the node's SSH key."
    ]
    setup = ["pvecm", "qdevice", "setup", host]
    if len(nodes) % 2:
        text.append("Proxmox VE sets up a QDevice for an odd number of nodes only with --force.")
        setup.append("--force")
    commands = ["# on every node", "rm -rf /etc/corosync/qdevice", f"# then on {nodes[0].name}", command(setup)]
    return Step("Add the QDevice again", f"every node, then {nodes[0].name}", text, commands)


def _has_sdn(backup: Backup) -> bool:
    files = [backup.items.get(f"{PVE_FOLDER}sdn/{name}.cfg") for name in ("zones", "fabrics")]
    return any(item and item.size for item in files)


def node_sdn_step(backup: Backup, node: NodeView) -> Step | None:
    """The vnets of a node that joined a cluster with SDN: the join brings the configuration, not the node's files."""
    if not _has_sdn(backup):
        return None
    text = (
        "The cluster's SDN configuration came with the join, but the node installed again lacks the network settings "
        "Proxmox VE writes from it, so its vnets are missing and guests on them do not start. Reload the node's "
        "network: this writes the settings and reloads the network on this node only."
    )
    return Step("Apply SDN", node.name, [text], [command(["pvesh", "set", f"/nodes/{node.name}/network"])])


def sdn_step(backup: Backup, nodes: list[NodeView]) -> Step | None:
    """Write the nodes' network settings of SDN again. At a boot Proxmox VE does so only for a changed configuration."""
    if not _has_sdn(backup):
        return None
    when, where = (
        ("the node", "and reloads the network")
        if len(nodes) == 1
        else ("every node", "on every node and reloads its network")
    )
    text = (
        "The SDN configuration is in /etc/pve again, but a node installed again lacks the network settings Proxmox VE "
        f"writes from it, so its vnets are missing and guests on them do not start. Once {when} is up, apply the "
        f"configuration: this writes the settings {where}."
    )
    return Step("Apply SDN", nodes[0].name, [text], ["pvesh set /cluster/sdn"])


def _target_of(path: str) -> tuple[str | None, str]:
    """Where a member lives: the node it is on, or None for the cluster's files, and its path there."""
    if path.startswith("cluster/pve/"):
        return None, "/etc/pve/" + path[len("cluster/pve/") :]
    if path.startswith("cluster/corosync/"):
        return None, "/etc/corosync/" + path[len("cluster/corosync/") :]
    parts = path.split("/", 3)
    if len(parts) == 4 and parts[0] == "nodes" and parts[2] == "files":
        return parts[1], "/" + parts[3]
    return None, ""


def file_guide(backup: Backup, options: Mapping[str, Any]) -> Guide:
    path = str(options.get("path") or "").strip().strip("/")
    guide = Guide("file", "Restore guide: a file changed or deleted by mistake")
    guide.facts = [cluster_facts(backup)]
    inventory = backup.source.inventory_name or "<inventory>"
    rule = (
        "Where Proxmox's commands take the setting, use them and leave the file to Proxmox; copy a file into /etc/pve "
        "only when nothing else will do, and never the whole tree."
    )
    if not path:
        guide.summary = [
            "Find the backup made before the mistake, see what changed since, and take back the one file. " + rule
        ]
        guide.steps = [
            Step(
                "Find the backup before the mistake",
                CLI,
                [],
                [command(["abr", "inventory-backup", "list", "--inventory", inventory])],
            ),
            Step(
                "See what changed",
                CLI,
                ["Compare the backup with the one after it, or with any other, to find the file and its old lines."],
                [command(["abr", "inventory-backup", "diff", *backup.selector()])],
            ),
            Step(
                "Ask for the guide of the file",
                CLI,
                ["The guide then says how that file goes back."],
                [
                    command(
                        ["abr", "inventory-backup", "guide", "file", *backup.selector(), "--path", ("raw", "<member>")]
                    )
                ],
            ),
        ]
        return guide
    if path == DATABASE_MEMBER or _under(path, "cluster/raw"):
        raise GuideError("The database copy goes back as the guide for a damaged database says: ask for that one")
    members = [item for item in backup.items.values() if _under(item.path, path)]
    if not members:
        raise GuideError(f"The backup holds nothing under {path}; abr inventory-backup files lists what it holds")
    single = len(members) == 1 and members[0].path == path
    node_name, target = _target_of(path)
    node = backup.nodes.get(node_name) if node_name else None
    first = next(iter(backup.nodes.values()), None)
    destination = node or first
    where = node_name or (f"{first.name} or another node of the cluster" if first else "a node of the cluster")
    secret = any(backup.secret(item.path) for item in members)
    archive_name = "abr-file.tar.gz"
    archive = f"/root/{archive_name}"
    how = members[0].how if single else None
    if single and node:
        how = node.how(path.removeprefix(node.prefix + "/"), members[0])
    group = FactGroup("The file" if single else "The folder")
    group.add("In the backup", path)
    group.add("On the node", f"{target} on {node_name}" if node_name else target or "nothing: it is the backup's own")
    if single:
        item = members[0]
        group.add(
            "Link to" if item.type == "link" else "Size", item.link if item.type == "link" else f"{item.size} bytes"
        )
        group.add("Mode and owner", f"{item.mode:04o} {item.uid}:{item.gid}" if item.mode is not None else None)
        group.add("Restore", {"restore": "copied back by a restore", "reference": "kept for reference"}.get(how or ""))
    else:
        group.add("Members", str(len(members)))
    if secret:
        group.add("Holds secrets", "yes: keep the download where only root reads it")
    guide.facts.append(group)
    guide.summary = [f"Take {path} back from the backup made {backup.source.created_at}. " + rule]
    if single and target:
        compare = [pipeline(command(["tar", "-xzOf", archive, path]), f"diff -u {shlex.quote(target)} -")]
    else:
        unpacked = f"/root/abr-file/{path}"
        compare = [
            "install -d -m 0700 /root/abr-file",
            command(["tar", "-xzpf", archive, "--numeric-owner", "-C", "/root/abr-file"]),
        ]
        if target:
            compare.append(command(["diff", "-ru", target, unpacked]))
    guide.steps = [
        download_step(backup, "Download it", archive_name, [path], [destination] if destination else [], secret=secret),
        Step(
            "Compare it with the file now",
            where,
            ["See what the mistake changed before you change anything."],
            compare,
        ),
        _put_back_step(path, node_name, where, target, archive, single, how),
        Step(
            "Remove the download",
            f"{where} and {CLI}",
            [],
            [command(["rm", "-rf", archive, "/root/abr-file"]), "# on the machine with the ABR CLI"]
            + [command(["rm", "-f", archive_name])],
        ),
    ]
    guide.data = {"path": path, "node": node_name, "target": target, "members": [item.as_json() for item in members]}
    return guide


def _put_back_step(
    path: str, node: str | None, where: str, target: str, archive: str, single: bool, how: str | None
) -> Step:
    if not single:
        return Step(
            "Put back what you need",
            where,
            [
                "Take back the files you need one by one, from /root/abr-file or with the guide of each file "
                "(--path names it), rather than the whole folder."
            ],
        )
    copy = command(["tar", "-xzOf", archive, path, ("raw", ">"), target])
    if path.startswith("cluster/pve/"):
        relative = path[len("cluster/pve/") :]
        guest = _GUEST.match(path)
        if guest:
            number, tool = guest.group(3), "qm" if guest.group(2) == "qemu-server" else "pct"
            return Step(
                "Put it back",
                where,
                [
                    f"When guest {number} still exists, set the old values with {tool} set {number} --<option> "
                    f"<value>. When it is gone, put the file back once no guest uses the ID {number}: guest IDs are "
                    "the cluster's."
                ],
                [
                    "# the guests the cluster has now",
                    command(["pvesh", "get", "/cluster/resources", "--type", "vm"]),
                    f"# only when guest {number} is gone and its ID is free",
                    copy,
                ],
            )
        for prefix, way in _PVE_WAYS:
            if relative == prefix or (prefix.endswith("/") and relative.startswith(prefix)):
                return Step(
                    "Put it back through Proxmox",
                    where,
                    [f"Set the old values of {way}, after the comparison."],
                    ["# only when nothing else will do", copy],
                )
        return Step(
            "Put it back",
            where,
            ["Proxmox has no command for this file: copy it back into /etc/pve, which shares it with every node."],
            [copy],
        )
    if path.startswith("cluster/corosync/"):
        return Step(
            "Put it back",
            "every node",
            [
                "The corosync files are the same on every node. corosync.conf is changed through /etc/pve/corosync.conf "
                "as Proxmox describes it: edit a copy, raise config_version, move it into place. authkey goes back "
                "only when the whole cluster is restored."
            ],
        )
    if node:
        return Step(
            "Put it back",
            node,
            ["The current file is kept beside it with the ending .abr-before."]
            + (
                [
                    "It is kept for reference and depends on the old hardware: edit the current one after it rather than "
                    "copy it."
                ]
                if how == "reference"
                else []
            ),
            [
                command(["cp", "-a", target, f"{target}.abr-before"]),
                command(["tar", "-xzpf", archive, "--numeric-owner", "--strip-components=3", "-C", "/", path]),
            ],
        )
    return Step("Read it", where, ["It is the backup's own and goes nowhere: read it."])


def _put_database_lines(archive: str) -> list[str]:
    return [
        command(["systemctl", "stop", "pve-ha-lrm", "pve-ha-crm", "pve-cluster"]),
        "install -d -m 0700 /root/pve-cluster-before",
        "mv /var/lib/pve-cluster/config.db* /root/pve-cluster-before/",
        command(
            ["tar", "-xzpf", archive, "--numeric-owner", "--strip-components=1", "-C", "/var/lib/pve-cluster"]
            + [DATABASE_MEMBER]
        ),
        "reboot",
    ]


def database_guide(backup: Backup, options: Mapping[str, Any]) -> Guide:
    node = backup.node(options.get("node"), required=not backup.standalone)
    assert node is not None
    healthy = [] if backup.standalone else [other for other in backup.nodes if other != node.name]
    guide = _heading(backup, "database", f"Restore guide: the cluster database of {node.name} is damaged", [node])
    archive_name = "config-db.tar.gz"
    archive = f"/root/{archive_name}"
    cleanup = Step(
        "Remove the download",
        f"{node.name} and {CLI}",
        ["The archive holds keys."],
        [command(["rm", "-f", archive]), "# on the machine with the ABR CLI", command(["rm", "-f", archive_name])],
    )
    wait = "pve-ha-lrm may take minutes to stop: wait for it, never kill it."
    if not healthy:
        if not backup.database:
            raise GuideError(
                "The backup has no database copy: restore the node from its file tree as the cluster guide says"
            )
        guide.summary = [
            f"The database of {node.name} is damaged and no other node holds the cluster's. The backup's copy goes "
            f"in; what changed after {backup.source.created_at} is lost, so compare /etc/pve with the backup after."
        ]
        paths = [DATABASE_MEMBER] + ([] if backup.standalone else list(COROSYNC_MEMBERS))
        guide.steps = [
            backup.verify_step(),
            download_step(backup, "Download the database copy", archive_name, paths, [node], cluster_down=True),
            Step(
                "Put the copy in place",
                node.name,
                [f"The damaged database is kept in /root/pve-cluster-before. {wait}"],
                _database_lines(backup, archive),
            ),
            Step("Check", node.name, [], ["ls /etc/pve/nodes", "pvesm status"]),
            cleanup,
        ]
        return guide
    job = backup.source.job_names[0] if backup.source.job_names else "<inventory-backup job>"
    guide.summary = [
        f"The database of {node.name} is damaged and {', '.join(healthy)} still {'holds' if len(healthy) == 1 else 'hold'} the cluster's. Put a copy taken "
        f"from a healthy node in its place; {node.name} gets every later change from the cluster when it joins, since "
        "the node with the newer database leads. When no node is healthy, follow the guide for the whole cluster."
    ]
    usable = backup.database and backup.taken_from and backup.taken_from != node.name
    choose = Step("Choose the database copy", CLI, [], [])
    if usable:
        choose.text.append(
            f"The copy in this backup was taken from {backup.taken_from}, a healthy node, and can be used as it is. "
            "For the newest copy, run the inventory-backup job now and ask for this guide for the new backup."
        )
    else:
        choose.text.append(
            f"This backup has no copy taken from another node than {node.name}. Run the inventory-backup job now and "
            "ask for this guide for the new backup."
        )
        guide.warnings.append(
            f"The copy in this backup was taken from {node.name} itself: use a new backup"
            if backup.database
            else "This backup has no database copy: use a new backup"
        )
    choose.text.append(
        "The job copies the database of a quorate node without stopping it and checks the copy. Copying the live file "
        "by hand can catch it half written, and stopping pve-cluster on a healthy node can get it fenced when it runs "
        "HA guests."
    )
    choose.commands = [
        command(["abr", "job", "start", "--name", job, "--wait"]),
        command(["abr", "inventory-backup", "list", "--inventory", backup.source.inventory_name or "<inventory>"]),
    ]
    guide.steps = [
        Step(
            "Check that the other nodes are well",
            healthy[0],
            ["The cluster must be quorate without the damaged node."],
            ["pvecm status"],
        ),
        choose,
        download_step(backup, "Download the database copy", archive_name, [DATABASE_MEMBER], [node], cluster_down=True),
        Step(
            "Put the copy in place",
            node.name,
            [
                "Stop the services, keep the damaged database in /root/pve-cluster-before, put the copy in its place "
                f"with mode 0600 and reboot. corosync keeps running. {wait}"
            ],
            _put_database_lines(archive),
        ),
        Step(
            "Check",
            node.name,
            ["The node is in the cluster again and its /etc/pve is the cluster's."],
            ["pvecm status", "ls /etc/pve/nodes"],
        ),
        cleanup,
    ]
    return guide


def write_guide(source: GuideSource, failure: str, options: Mapping[str, Any], secret: Callable[[str], bool]) -> Guide:
    """The guide for one failure; secret says which members hold keys, as the provider knows them."""
    writers = {"node": node_guide, "cluster": cluster_guide, "file": file_guide, "database": database_guide}
    writer = writers.get(str(failure or "").strip())
    if writer is None:
        raise GuideError(f"There is no guide for {failure!r}; the guides are " + ", ".join(writers))
    return writer(Backup(source, secret), options)
