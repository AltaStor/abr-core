# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Inventory backups to write restore guides from, without an archive: the manifest and the files a guide reads.

two_nodes is a cluster of two nodes with a QDevice and two corosync links:
pve-a has its root on LVM, a data volume group with a thin pool, a backup disk mounted through fstab, a local account
and an HA guest; pve-b has its root on ZFS and a mirrored data pool with a log device.
solo is a single node without a cluster.
The command output follows what the nodes printed in the rehearsals.
"""

from __future__ import annotations

import json
from typing import Any

from python.srv.plugins.pve.config_provider import PveConfigProvider
from python.srv.services.inventory_backup.archive import Item, Manifest
from python.srv.services.inventory_backup.guide import GuideSource

NAME = "abr-inventory-pve-1-20261215T020000Z"
CREATED = "2026-12-15T02:00:00Z"
CHECKSUM = "0" * 64


def run(argv: str, stdout: Any, status: int | None = 0) -> dict[str, Any]:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return {"argv": argv.split(), "status": status, "stdout": text}


def card(index: int, name: str, mac: str, master: str | None, altnames: list[str] | None = None) -> dict[str, Any]:
    entry = {"ifindex": index, "ifname": name, "link_type": "ether", "address": mac, "addr_info": []}
    if master:
        entry["master"] = master
    if altnames:
        entry["altnames"] = altnames
    return entry


def bridge(index: int, name: str, mac: str, address: str, prefix: int) -> dict[str, Any]:
    return {
        "ifindex": index,
        "ifname": name,
        "link_type": "ether",
        "address": mac,
        "addr_info": [
            {"family": "inet", "local": address, "prefixlen": prefix, "scope": "global"},
            {"family": "inet6", "local": "fe80::1", "prefixlen": 64, "scope": "link"},
        ],
    }


LOOPBACK = {
    "ifindex": 1,
    "ifname": "lo",
    "link_type": "loopback",
    "address": "00:00:00:00:00:00",
    "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "scope": "host"}],
}


def disk(name: str, size: str, model: str, serial: str, children: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "type": "disk",
        "size": size,
        "model": model,
        "serial": serial,
        "id-link": f"ata-{model.replace(' ', '_')}_{serial}",
        "tran": "sata",
        "path": f"/dev/{name}",
        "fstype": None,
        "mountpoints": [],
        "children": children,
    }


def part(name: str, size: str, fstype: str | None = None, label: str | None = None, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "type": "part",
        "size": size,
        "fstype": fstype,
        "label": label,
        "path": f"/dev/{name}",
        "mountpoints": more.pop("mountpoints", []),
        **more,
    }


def volume(name: str, size: str, fstype: str | None, mountpoints: list[str]) -> dict[str, Any]:
    return {"name": name, "type": "lvm", "size": size, "fstype": fstype, "mountpoints": mountpoints}


PVEVERSION = (
    "proxmox-ve: {ve} (running kernel: {kernel})\n"
    "pve-manager: {manager} (running version: {manager}/b9984c6d90a4bd80)\n"
    "pve-cluster: 9.1.18\n"
    "corosync: 3.2.0-pve1\n"
)

PVESM_HEADER = "Name             Type     Status     Total (KiB)      Used (KiB) Available (KiB)        %\n"


def report_a() -> dict[str, Any]:
    lsblk = {
        "blockdevices": [
            disk(
                "sda",
                "240G",
                "SAMSUNG SSD 870",
                "S1A",
                [
                    part("sda1", "1007K"),
                    part("sda2", "1G", "vfat", mountpoints=["/boot/efi"]),
                    part(
                        "sda3",
                        "239G",
                        "LVM2_member",
                        children=[
                            volume("pve-swap", "8G", "swap", ["[SWAP]"]),
                            volume("pve-root", "60G", "ext4", ["/"]),
                            volume("pve-data_tmeta", "1.4G", None, []),
                        ],
                    ),
                ],
            ),
            # A disk that is a physical volume as a whole: lsblk gives it the fstype and the volumes as children
            disk("sdb", "1.8T", "WDC WD20EFRX", "WD-B1", [volume("vmdata-vmthin_tdata", "1.8T", None, [])])
            | {"fstype": "LVM2_member"},
            disk("sdc", "3.6T", "WDC WD40EFRX", "WD-C1", [part("sdc1", "3.6T", "ext4", mountpoints=["/mnt/backup"])]),
            {"name": "zd0", "type": "disk", "size": "32G"},
        ]
    }
    return {
        "format": "abr-pve-report",
        "version": 1,
        "node": "pve-a",
        "collected_at": "2026-12-15T02:00:04Z",
        "commands": [
            run("pveversion -v", PVEVERSION.format(ve="9.3.0", manager="9.3.1", kernel="7.0.14-34-pve")),
            run(
                "ip -j addr",
                [
                    LOOPBACK,
                    card(2, "eno1", "aa:bb:cc:00:00:01", "vmbr0", ["enp3s0f0"]),
                    card(3, "eno2", "aa:bb:cc:00:00:02", "vmbr1", ["enp3s0f1"]),
                    bridge(4, "vmbr0", "aa:bb:cc:00:00:01", "192.0.2.11", 24),
                    bridge(5, "vmbr1", "aa:bb:cc:00:00:02", "198.51.100.11", 24),
                    card(6, "tap100i0", "de:ad:be:ef:00:01", "fwbr100i0"),
                    {"ifindex": 7, "ifname": "vmbr0.20", "link": "vmbr0", "link_type": "ether", "address": "aa:bb"},
                ],
            ),
            run(
                "ip -j route",
                [
                    {"dst": "default", "gateway": "192.0.2.1", "dev": "vmbr0"},
                    {"dst": "192.0.2.0/24", "dev": "vmbr0"},
                ],
            ),
            run("lsblk -J -O", lsblk),
            run(
                "pvs",
                "  PV         VG     Fmt  Attr PSize    PFree\n"
                "  /dev/sda3  pve    lvm2 a--  <239.00g 16.00g\n"
                "  /dev/sdb   vmdata lvm2 a--    <1.82t     0 \n",
            ),
            run(
                "vgs",
                "  VG     #PV #LV #SN Attr   VSize    VFree\n"
                "  pve      1   4   0 wz--n- <239.00g 16.00g\n"
                "  vmdata   1   1   0 wz--n-   <1.82t     0 \n",
            ),
            run(
                "lvs",
                "  LV            VG     Attr       LSize   Pool Origin Data%  Meta%  Move Log Cpy%Sync Convert\n"
                "  data          pve    twi-aotz-- 141.23g             2.10   0.40\n"
                "  root          pve    -wi-ao----  60.00g\n"
                "  swap          pve    -wi-ao----   8.00g\n"
                "  vm-200-disk-0 pve    Vwi-aotz--   8.00g data        6.10\n"
                "  vmthin        vmdata twi-aotz--   1.80t             10.00  0.50\n",
            ),
            run("zpool status", "", status=1),
            run("zpool list", "no pools available\n"),
            run(
                "pvesm status",
                PVESM_HEADER
                + "backup            dir     active      3844640564       412345678      3236982216   10.73%\n"
                "iso               nfs     active      1000000000       500000000       500000000   50.00%\n"
                "local             dir     active        61611820         9876543        48572345   16.03%\n"
                "local-lvm     lvmthin     active       148087808         3109843       144977965    2.10%\n"
                "tank          zfspool   disabled               0               0               0      N/A\n"
                "vmdata        lvmthin     active      1932735283       193273528      1739461755   10.00%\n",
            ),
            run("apt-mark showmanual", "ifupdown2\nproxmox-ve\nvim\nzfsutils-linux\n"),
            run("proxmox-boot-tool status", "System currently booted with uefi\n4A1B-2C3D is configured with: uefi\n"),
            run(
                "findmnt -J",
                {
                    "filesystems": [
                        {
                            "target": "/",
                            "source": "/dev/mapper/pve-root",
                            "fstype": "ext4",
                            "children": [
                                {"target": "/boot/efi", "source": "/dev/sda2", "fstype": "vfat"},
                                {"target": "/mnt/backup", "source": "/dev/sdc1", "fstype": "ext4"},
                                {"target": "/etc/pve", "source": "/dev/fuse", "fstype": "fuse"},
                            ],
                        }
                    ]
                },
            ),
            run("smartctl --scan", "", status=None) | {"error": "not-installed"},
        ],
        "accounts": [
            {"name": "root", "uid": 0, "gid": 0, "home": "/root", "shell": "/bin/bash"},
            {"name": "ops", "uid": 1000, "gid": 1000, "home": "/home/ops", "shell": "/bin/bash"},
            {"name": "ceph", "uid": 64045, "gid": 64045, "home": "/var/lib/ceph", "shell": "/usr/sbin/nologin"},
            {"name": "nobody", "uid": 65534, "gid": 65534, "home": "/nonexistent", "shell": "/usr/sbin/nologin"},
        ],
    }


def report_b() -> dict[str, Any]:
    lsblk = {
        "blockdevices": [
            disk(
                "sda",
                "240G",
                "SAMSUNG SSD 870",
                "S2A",
                [part("sda1", "1007K"), part("sda2", "1G", "vfat"), part("sda3", "239G", "zfs_member", "rpool")],
            ),
            disk(
                "sdb", "3.6T", "WDC WD40EFRX", "WD-B2", [part("sdb1", "3.6T", "zfs_member", "tank"), part("sdb9", "8M")]
            ),
            disk(
                "sdc", "3.6T", "WDC WD40EFRX", "WD-C2", [part("sdc1", "3.6T", "zfs_member", "tank"), part("sdc9", "8M")]
            ),
            disk("nvme0n1", "500G", "SAMSUNG NVME 980", "N1", [part("nvme0n1p1", "500G", "zfs_member", "tank")]),
        ]
    }
    return {
        "format": "abr-pve-report",
        "version": 1,
        "node": "pve-b",
        "collected_at": "2026-12-15T02:00:09Z",
        "commands": [
            run("pveversion -v", PVEVERSION.format(ve="9.3.0", manager="9.3.1", kernel="7.0.14-34-pve")),
            run(
                "ip -j addr",
                [
                    LOOPBACK,
                    card(2, "enp1s0", "aa:bb:cc:00:00:11", "vmbr0"),
                    bridge(3, "vmbr0", "aa:bb:cc:00:00:11", "192.0.2.12", 24),
                ],
            ),
            run("ip -j route", [{"dst": "default", "gateway": "192.0.2.1", "dev": "vmbr0"}]),
            run("lsblk -J -O", lsblk),
            run("pvs", ""),
            run("vgs", ""),
            run("lvs", ""),
            run(
                "zpool status",
                "  pool: rpool\n"
                " state: ONLINE\n"
                "config:\n"
                "\n"
                "\tNAME                             STATE     READ WRITE CKSUM\n"
                "\trpool                            ONLINE       0     0     0\n"
                "\t  ata-SAMSUNG_SSD_870_S2A-part3  ONLINE       0     0     0\n"
                "\n"
                "errors: No known data errors\n"
                "\n"
                "  pool: tank\n"
                " state: ONLINE\n"
                "config:\n"
                "\n"
                "\tNAME                        STATE     READ WRITE CKSUM\n"
                "\ttank                        ONLINE       0     0     0\n"
                "\t  mirror-0                  ONLINE       0     0     0\n"
                "\t    ata-WDC_WD40EFRX_WD-B2  ONLINE       0     0     0\n"
                "\t    ata-WDC_WD40EFRX_WD-C2  ONLINE       0     0     0\n"
                "\tlogs\n"
                "\t  nvme-SAMSUNG_NVME_980_N1  ONLINE       0     0     0\n"
                "\n"
                "errors: No known data errors\n",
            ),
            run(
                "zpool list",
                "NAME    SIZE  ALLOC   FREE  CKPOINT  EXPANDSZ   FRAG    CAP  DEDUP    HEALTH  ALTROOT\n"
                "rpool   222G  3.10G   219G        -         -     1%     1%  1.00x    ONLINE  -\n"
                "tank   3.62T   410G  3.22T        -         -     2%    11%  1.00x    ONLINE  -\n",
            ),
            run(
                "pvesm status",
                PVESM_HEADER
                + "iso               nfs     active      1000000000       500000000       500000000   50.00%\n"
                "local             dir     active       229638144         3250585       226387559    1.42%\n"
                "tank          zfspool     active      3887104000       429916160      3457187840   11.06%\n",
            ),
            run("apt-mark showmanual", "ifupdown2\nproxmox-ve\nzfsutils-linux\n"),
            run("proxmox-boot-tool status", "System currently booted with legacy bios\n"),
            run(
                "findmnt -J",
                {
                    "filesystems": [
                        {
                            "target": "/",
                            "source": "rpool/ROOT/pve-1",
                            "fstype": "zfs",
                            "children": [{"target": "/var/lib/vz", "source": "rpool/var-lib-vz", "fstype": "zfs"}],
                        }
                    ]
                },
            ),
        ],
        "accounts": [{"name": "root", "uid": 0, "gid": 0, "home": "/root", "shell": "/bin/bash"}],
    }


def report_solo() -> dict[str, Any]:
    document = report_a()
    document["node"] = "pve-solo"
    keep = ("pveversion -v", "ip -j addr", "ip -j route", "lsblk -J -O", "pvs", "vgs", "lvs", "pvesm status")
    document["commands"] = [entry for entry in document["commands"] if " ".join(entry["argv"]) in keep]
    for entry in document["commands"]:
        if entry["argv"][0] == "pvesm":
            entry["stdout"] = (
                PVESM_HEADER
                + "local             dir     active        61611820         9876543        48572345   16.03%\n"
                "local-lvm     lvmthin     active       148087808         3109843       144977965    2.10%\n"
            )
    document["accounts"] = document["accounts"][:1]
    for entry in document["commands"]:
        entry["stdout"] = entry["stdout"].replace("192.0.2.11", "192.0.2.50")
    return document


COROSYNC = """totem {
  cluster_name: demo
  config_version: 7
  interface {
    linknumber: 0
  }
  interface {
    linknumber: 1
  }
  secauth: on
  version: 2
}

nodelist {
  node {
    name: pve-a
    nodeid: 1
    quorum_votes: 1
    ring0_addr: 192.0.2.11
    ring1_addr: 198.51.100.11
  }
  node {
    name: pve-b
    nodeid: 2
    quorum_votes: 1
    ring0_addr: 192.0.2.12
    ring1_addr: 198.51.100.12
  }
}

quorum {
  device {
    model: net
    net {
      algorithm: ffsplit
      host: 192.0.2.30
      tls: on
    }
    votes: 1
  }
  provider: corosync_votequorum
}
"""

STORAGE = """dir: local
\tpath /var/lib/vz
\tcontent backup,iso,vztmpl

lvmthin: local-lvm
\tthinpool data
\tvgname pve
\tcontent images,rootdir
\tnodes pve-a

lvmthin: vmdata
\tthinpool vmthin
\tvgname vmdata
\tcontent images,rootdir
\tnodes pve-a

dir: backup
\tpath /mnt/backup
\tcontent backup
\tis_mountpoint 1
\tnodes pve-a

zfspool: tank
\tpool tank/vmdata
\tcontent images,rootdir
\tsparse 1
\tnodes pve-b

nfs: iso
\texport /export/iso
\tpath /mnt/pve/iso
\tserver 192.0.2.40
\tcontent iso
"""

USERS = "user:root@pam:1:0:::root@example.net:::\nuser:ops@pam:1:0::::operator::\nuser:alice@pve:1:0:::::\n"
HOSTS = "127.0.0.1 localhost\n192.0.2.11 pve-a.example.net pve-a\n192.0.2.12 pve-b.example.net pve-b\n"
FSTAB_A = (
    "# <file system> <mount point> <type> <options> <dump> <pass>\n"
    "/dev/pve/root / ext4 errors=remount-ro 0 1\n"
    "UUID=4A1B-2C3D /boot/efi vfat defaults 0 1\n"
    "/dev/pve/swap none swap sw 0 0\n"
    "UUID=0b6f6e1c-77aa-4c1e-9d3e-2f6b1d3c9a11 /mnt/backup ext4 defaults,nofail 0 2\n"
    "proc /proc proc defaults 0 0\n"
)
QDEVICE_LINK = "/usr/lib/systemd/system/corosync-qdevice.service"

# Each node's files: path on the node, how, and a link target for a link
NODE_FILES = [
    ("etc/hostname", "restore", None),
    ("etc/hosts", "restore", None),
    ("etc/hostid", "restore", None),
    ("etc/resolv.conf", "restore", None),
    ("etc/ssh/sshd_config", "restore", None),
    ("etc/ssh/ssh_host_ed25519_key", "restore", None),
    ("etc/ssh/ssh_host_ed25519_key.pub", "restore", None),
    (
        "etc/ssh/ssh_config.d/20-systemd-ssh-proxy.conf",
        "restore",
        "/usr/lib/systemd/ssh_config.d/20-systemd-ssh-proxy.conf",
    ),
    ("root/.ssh/id_rsa", "restore", None),
    ("root/.ssh/id_rsa.pub", "restore", None),
    ("root/.ssh/authorized_keys", "restore", "/etc/pve/priv/authorized_keys"),
    ("etc/apt/sources.list.d/debian.sources", "restore", None),
    ("etc/apt/sources.list.d/pve-enterprise.sources", "restore", None),
    ("etc/lvm/lvm.conf", "restore", None),
    ("etc/lvm/backup/pve", "reference", None),
    ("etc/modprobe.d/zfs.conf", "restore", None),
    ("etc/sysctl.d/90-local.conf", "restore", None),
    ("etc/corosync/qdevice/net/nssdb/cert9.db", "restore", None),
    ("etc/corosync/qdevice/net/nssdb/key4.db", "restore", None),
    ("etc/systemd/system/multi-user.target.wants/corosync-qdevice.service", "restore", QDEVICE_LINK),
    ("etc/systemd/system/ceph.service", "restore", "/dev/null"),
    ("etc/cron.d/vzdump", "restore", "/etc/pve/vzdump.cron"),
    ("etc/cron.d/tidy", "restore", None),
    ("usr/local/bin/tidy.sh", "restore", None),
    ("etc/network/interfaces", "reference", None),
    ("etc/fstab", "reference", None),
]
NODE_FILES_A = NODE_FILES + [("usr/local/lib/systemd/network/50-pmx-eno1.link", "reference", None)]
NODE_FILES_B = NODE_FILES + [
    ("etc/zfs/zfs-functions", "restore", None),
    ("etc/zfs/zpool.cache", "reference", None),
    ("etc/kernel/cmdline", "reference", None),
]
NODE_FILES_SOLO = [entry for entry in NODE_FILES if "corosync" not in entry[0]]


class StoredGuideBackup:
    """A backup's manifest and contents, as a guide reads them."""

    def __init__(self, fields: dict[str, Any]) -> None:
        self.fields = fields
        self.items: list[Item] = []
        self.content: dict[str, bytes] = {}

    def file(self, path: str, content: bytes | str = b"x\n", *, mode: int = 0o644, how: str | None = None) -> None:
        data = content.encode() if isinstance(content, str) else content
        self.items.append(
            Item(path, "file", len(data), CHECKSUM, mode=mode, uid=0, gid=0, mtime=1_797_300_000, how=how)
        )
        self.content[path] = data

    def link(self, path: str, target: str, how: str | None = None) -> None:
        self.items.append(Item(path, "link", link=target, how=how))

    def node(
        self, name: str, report: dict[str, Any] | None, files: list[tuple[str, str, str | None]], **content: str
    ) -> None:
        for path, how, target in files:
            member = f"nodes/{name}/files/{path}"
            if target:
                self.link(member, target, how)
            else:
                text = {"etc/hosts": content.get("hosts"), "etc/fstab": content.get("fstab")}.get(path) or f"{path}\n"
                self.file(member, text, mode=0o600 if "key" in path or "id_rsa" in path else 0o644, how=how)
        if report is not None:
            self.file(f"nodes/{name}/report.json", json.dumps(report), mode=0o600)
            self.file(f"nodes/{name}/report.txt", "report\n", mode=0o600)

    def without(self, *paths: str) -> "StoredGuideBackup":
        self.items = [item for item in self.items if item.path not in paths]
        for path in paths:
            self.content.pop(path, None)
        return self

    def source(self, *, jobs: tuple[str, ...] = ("Config backup",), inventory: str = "PVE-Demo") -> GuideSource:
        content = self.content
        return GuideSource(
            name=NAME,
            repository_name="Main",
            created_at=CREATED,
            inventory_name=inventory,
            manifest=Manifest(list(self.items), dict(self.fields)),
            read=lambda paths: {path: content[path] for path in paths if path in content},
            job_names=list(jobs),
        )


def two_nodes(*, taken_from: str = "pve-a", partial: bool = False, warnings: tuple[str, ...] = ()) -> StoredGuideBackup:
    backup = StoredGuideBackup(
        {
            "platform": "proxmox-ve",
            "cluster_name": "demo",
            "node_names": ["pve-a", "pve-b"],
            "partial": partial,
            "warnings": list(warnings),
            "cluster": {"name": "demo", "taken_from": taken_from, "quorate": True},
        }
    )
    backup.file("cluster/config.db", b"SQLite format 3\x00", mode=0o600)
    backup.file("cluster/corosync/authkey", b"k" * 256, mode=0o400)
    backup.file("cluster/corosync/corosync.conf", COROSYNC)
    backup.file("cluster/pve/corosync.conf", COROSYNC)
    backup.file("cluster/pve/storage.cfg", STORAGE)
    backup.file("cluster/pve/user.cfg", USERS)
    backup.file("cluster/pve/datacenter.cfg", "keyboard: en-us\n")
    backup.file("cluster/pve/ha/resources.cfg", "vm: 100\n\tstate started\n")
    backup.file("cluster/pve/priv/authkey.key", "key\n", mode=0o600)
    backup.file("cluster/pve/priv/authorized_keys", "ssh-ed25519 AAAA abr\n", mode=0o600)
    backup.file(
        "cluster/pve/nodes/pve-a/qemu-server/100.conf", "name: web\ncores: 2\nscsi0: local-lvm:vm-100-disk-0,size=32G\n"
    )
    backup.file("cluster/pve/nodes/pve-a/lxc/200.conf", "hostname: dns\nrootfs: vmdata:vm-200-disk-0,size=8G\n")
    backup.file(
        "cluster/pve/nodes/pve-b/qemu-server/101.conf", "name: db\ncores: 4\nscsi0: tank:vm-101-disk-0,size=64G\n"
    )
    backup.node("pve-a", report_a(), NODE_FILES_A, hosts=HOSTS, fstab=FSTAB_A)
    backup.node("pve-b", report_b(), NODE_FILES_B, hosts=HOSTS, fstab="rpool/ROOT/pve-1 / zfs defaults 0 0\n")
    return backup


def solo() -> StoredGuideBackup:
    backup = StoredGuideBackup(
        {
            "platform": "proxmox-ve",
            "cluster_name": None,
            "node_names": ["pve-solo"],
            "partial": False,
            "warnings": [],
            "cluster": {"name": None, "taken_from": "pve-solo", "quorate": None},
        }
    )
    backup.file("cluster/config.db", b"SQLite format 3\x00", mode=0o600)
    backup.file(
        "cluster/pve/storage.cfg",
        "dir: local\n\tpath /var/lib/vz\n\nlvmthin: local-lvm\n\tthinpool data\n\tvgname pve\n",
    )
    backup.file("cluster/pve/user.cfg", "user:root@pam:1:0:::::\n")
    backup.file("cluster/pve/nodes/pve-solo/qemu-server/100.conf", "name: app\n")
    backup.node("pve-solo", report_solo(), NODE_FILES_SOLO, hosts="192.0.2.50 pve-solo.example.net pve-solo\n")
    return backup


def guide(stored: StoredGuideBackup, failure: str, **options: Any):
    return PveConfigProvider().guide(stored.source(), failure, options)
