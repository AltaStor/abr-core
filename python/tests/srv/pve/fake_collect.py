# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Stand-in nodes for the inventory backup tests: they answer collect-config as abr-pve-backup's
formats/collect-config.md says, so the provider is tested without a node and without the helper.

stream() builds one answer, a tar that ends with its manifest, from the files it is given.
StandInCluster makes a cluster of such nodes, with a database in the shape pmxcfs keeps (a log not yet checkpointed,
as on a node) that agrees with the files of /etc/pve.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

DIRECTORY, FILE = 4, 8


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_database(folder: Path, files: dict[str, bytes]) -> tuple[bytes, bytes]:
    """config.db and config.db-wal as a helper reads them, holding the given files under their /etc/pve paths."""
    live = folder / "live"
    live.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(live / "config.db")
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute(
            "CREATE TABLE tree (inode INTEGER PRIMARY KEY NOT NULL, parent INTEGER NOT NULL, version INTEGER NOT NULL,"
            " writer INTEGER NOT NULL, mtime INTEGER NOT NULL, type INTEGER NOT NULL, name TEXT NOT NULL, data BLOB)"
        )
        rows = [(0, 0, 100, 0, 1_700_000_000, FILE, "__version__", None)]
        inodes: dict[str, int] = {"": 0}
        next_inode = 2

        def folder_inode(path: str) -> int:
            nonlocal next_inode
            parent = 0
            walked = ""
            for part in [p for p in path.split("/") if p]:
                walked = f"{walked}/{part}".lstrip("/")
                if walked not in inodes:
                    inodes[walked] = next_inode
                    rows.append((next_inode, parent, next_inode, 0, 1_700_000_000, DIRECTORY, part, None))
                    next_inode += 1
                parent = inodes[walked]
            return parent

        for path, data in sorted(files.items()):
            directory, _, name = path.rpartition("/")
            parent = folder_inode(directory)
            rows.append((next_inode, parent, next_inode, 0, 1_700_000_000, FILE, name, data))
            next_inode += 1
        connection.executemany("INSERT INTO tree VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        connection.commit()
        database = (live / "config.db").read_bytes()
        log = (live / "config.db-wal").read_bytes()
    finally:
        connection.close()
    shutil.rmtree(live)
    return database, log


def stream(
    part: str,
    node: str,
    members: dict[str, Any],
    *,
    quorate: bool | None = True,
    database_state: str = "stable",
    complete: bool = True,
    warnings: tuple[str, ...] = (),
    skipped: tuple[dict[str, str], ...] = (),
    how: dict[str, str] | None = None,
    mismatch: str | None = None,
    extra: dict[str, Any] | None = None,
    manifest: bool = True,
) -> bytes:
    """A helper's answer. A member is bytes for a file or ("link", target); how marks a node file restore or reference.

    mismatch names a member whose content is changed after the manifest was written, extra adds a member the manifest
    does not list, and manifest=False leaves the manifest out, as a stream that stopped early does.
    """
    out = io.BytesIO()
    items = []
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path, content in members.items():
            info = tarfile.TarInfo(path)
            if isinstance(content, tuple):
                info.type, info.linkname = tarfile.SYMTYPE, content[1]
                tar.addfile(info)
                items.append({"path": path, "type": "link", "link": content[1], "how": (how or {}).get(path)})
                continue
            written = content + b"!" if path == mismatch else content
            info.size, info.mode = len(written), 0o600
            tar.addfile(info, io.BytesIO(written))
            item = {
                "path": path,
                "type": "file",
                "size": len(content),
                "sha256": sha(content),
                "mode": 0o640,
                "uid": 0,
                "gid": 33,
                "mtime": 1_700_000_000,
            }
            if how and path in how:
                item["how"] = how[path]
            items.append(item)
        for path, content in (extra or {}).items():
            info = tarfile.TarInfo(path)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        if manifest:
            document: dict[str, Any] = {
                "format": "abr-pve-collection",
                "version": 1,
                "part": part,
                "node": node,
                "helper_version": "1.0.18",
                "collected_at": "2026-12-15T12:30:00Z",
                "complete": complete,
                "limits": {"file_bytes": 8 << 20, "part_bytes": 320 << 20, "seconds": 120},
                "items": [{key: value for key, value in item.items() if value is not None} for item in items],
                "skipped": list(skipped),
                "warnings": list(warnings),
            }
            if part == "cluster":
                document["quorate"] = quorate
                document["database"] = {"state": database_state, "reads": 2}
            body = json.dumps(document).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return out.getvalue()


def report(node: str, version: str = "9.2.2") -> bytes:
    document = {
        "format": "abr-pve-report",
        "version": 1,
        "node": node,
        "collected_at": "2026-12-15T12:30:04Z",
        "commands": [
            {
                "argv": ["pveversion", "-v"],
                "status": 0,
                "stdout": f"proxmox-ve: {version} (running kernel: 6.14)\n"
                f"pve-manager: {version} (running version: {version}/abc)\n",
            },
            {"argv": ["zpool", "status"], "status": 1, "stdout": "", "stderr": "no pools available\n"},
            {"argv": ["smartctl", "--scan"], "status": None, "stdout": "", "error": "not-installed"},
        ],
        "accounts": [{"name": "root", "uid": 0, "gid": 0, "home": "/root", "shell": "/bin/bash"}],
    }
    return json.dumps(document).encode()


class StandInHelper:
    def __init__(self, behaviour: "StandInNode") -> None:
        self.behaviour = behaviour

    def collect_config(self, part: str, destination: BinaryIO) -> str:
        self.behaviour.asked.append(part)
        answer = self.behaviour.answers[part]
        if isinstance(answer, BaseException):
            raise answer
        destination.write(answer)
        return ""


class StandInShell:
    def __init__(self, behaviour: "StandInNode") -> None:
        self.helper = StandInHelper(behaviour)


class StandInNode:
    """One node: what it answers to each part (bytes, or an exception to raise), and what it was asked."""

    def __init__(self, name: str, online: bool = True) -> None:
        self.name = name
        self.online = online
        self.answers: dict[str, Any] = {}
        self.asked: list[str] = []


class StandInCluster:
    """A cluster of stand-in nodes standing in for PveNode: its status, node names and shells."""

    def __init__(self, name: str = "abrc0", nodes: tuple[str, ...] = ("pve-a", "pve-b"), version: str = "9.2.2"):
        self.cluster_name = name
        self.folder = Path(tempfile.mkdtemp(prefix="abr-collect-test-"))
        self.pve_files = {
            "storage.cfg": b"dir: local\n\tpath /var/lib/vz\n",
            "datacenter.cfg": b"keyboard: en-us\n",
            "priv/authorized_keys": b"ssh-ed25519 AAAA abr\n",
            "user.cfg": b"user:root@pam:1:0::::::\n",
        }
        for number, node in enumerate(nodes, start=100):
            self.pve_files[f"nodes/{node}/qemu-server/{number}.conf"] = f"name: vm{number}\ncores: 2\n".encode()
        self.corosync = {"authkey": b"k" * 256, "corosync.conf": b"totem {\n  cluster_name: abrc0\n}\n"}
        self.nodes = {node: StandInNode(node) for node in nodes}
        for node in nodes:
            self.nodes[node].answers["cluster"] = self.cluster_stream(node)
            self.nodes[node].answers["node"] = self.node_stream(node, version)
        self.disconnected = False

    def cleanup(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def cluster_members(self) -> dict[str, Any]:
        database, log = make_database(self.folder, self.pve_files)
        members: dict[str, Any] = {"cluster/raw/config.db": database, "cluster/raw/config.db-wal": log}
        members.update({f"cluster/pve/{path}": data for path, data in self.pve_files.items()})
        members["cluster/pve/local"] = ("link", "nodes/pve-a")
        members.update({f"cluster/corosync/{name}": data for name, data in self.corosync.items()})
        return members

    def cluster_stream(self, node: str, **options: Any) -> bytes:
        return stream("cluster", node, self.cluster_members(), **options)

    def node_stream(self, node: str, version: str = "9.2.2", **options: Any) -> bytes:
        base = f"nodes/{node}"
        members: dict[str, Any] = {
            f"{base}/files/etc/hosts": f"127.0.0.1 localhost\n10.0.0.1 {node}\n".encode(),
            f"{base}/files/etc/network/interfaces": b"auto lo\niface lo inet loopback\n",
            f"{base}/files/root/.ssh/authorized_keys": ("link", "/etc/pve/priv/authorized_keys"),
            f"{base}/report.json": report(node, version),
        }
        how = {
            f"{base}/files/etc/hosts": "restore",
            f"{base}/files/etc/network/interfaces": "reference",
            f"{base}/files/root/.ssh/authorized_keys": "restore",
        }
        return stream("node", node, members, how=how, **options)

    # What the provider asks of PveNode
    def cluster_status(self) -> list[dict[str, Any]]:
        status = [{"type": "cluster", "name": self.cluster_name, "quorate": 1}]
        status += [{"type": "node", "name": n.name, "online": 1 if n.online else 0} for n in self.nodes.values()]
        return status

    def node_names(self) -> list[str]:
        return sorted(self.nodes)

    def shell(self, name: str) -> StandInShell:
        return StandInShell(self.nodes[name])

    def disconnect(self) -> None:
        self.disconnected = True
