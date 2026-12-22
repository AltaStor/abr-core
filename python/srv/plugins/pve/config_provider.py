# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The Proxmox VE provider of inventory backups: collecting a cluster's configuration through the node helper.

The cluster part comes from one node, a quorate one when there is one: the database as the two files the helper read,
the files of /etc/pve and the corosync key and configuration.
Every node of the cluster gives its own node part and report.
The database copy is recovered here, since a node cannot open the live database safely (config_database.py).
A node that does not answer is recorded and the backup is partial; without the cluster part there is no backup.

The archive's layout:

    cluster/config.db              the single-file database, recovered from the node's two files
    cluster/pve/...                the files of /etc/pve as the mount shows them
    cluster/corosync/...           authkey and corosync.conf
    nodes/<name>/files/...         the node's allowlisted files
    nodes/<name>/report.json       what the node's commands printed, and report.txt, the same as text
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ...services.inventory_backup.archive import ArchiveWriter, Manifest, SealedArchive
from ...services.inventory_backup.guide import Failure, Guide, GuideSource
from ...services.inventory_backup.provider import (
    Collection,
    CollectionFailed,
    InventoryBackupProvider,
    ProgressCallback,
)
from .collection import NODE_NAME, RAW_DATABASE, RAW_LOG, Collected, CollectionError, read_collection
from .config_guide import DATABASE_MEMBER, FAILURES, write_guide
from .config_database import DatabaseCopyError, compare_with_tree, recover_database, summary
from .node_helper import NodeHelperError
from .pve import PLATFORM, PveError, PveNode
from .setup import ensure_helper, package_path
from .ssh import SshError

logger = logging.getLogger(__name__)

_GUEST_CONFIG = re.compile(r"^cluster/pve/nodes/[^/]+/(?:qemu-server|lxc)/[0-9]+\.conf$")
# What holds secrets whatever its name: the database and priv/ of /etc/pve, the corosync key, and node files with
# CHAP, mail relay, apt or Ceph credentials and root's private SSH keys; apt's come only from an older helper
_SECRET_MEMBER = re.compile(
    r"^(?:cluster/config\.db$|cluster/raw/|cluster/pve/priv/|cluster/corosync/authkey$"
    r"|nodes/[^/]+/files/(?:var/lib/iscsi/|etc/iscsi/iscsid\.conf$|etc/postfix/sasl_passwd|etc/ceph/.*keyring"
    r"|etc/apt/auth\.conf"
    r"|root/\.ssh/id_[^/]*$))"
)
# What the nodes write anew all the time: their reports, with uptime and used space, and the state of HA
_EACH_RUN_MEMBER = re.compile(
    r"^(?:nodes/[^/]+/report\.(?:json|txt)|cluster/pve/(?:nodes/[^/]+/lrm_status|ha/manager_status))$"
)
_PVE_MANAGER = re.compile(r"^pve-manager:\s+([0-9][^\s]*)", re.MULTILINE)
NODE_FAULTS = (SshError, NodeHelperError, CollectionError, PveError)


@dataclass
class Outcome:
    """What became of one node's part: ok, offline (the cluster says so) or failed (it did not answer well)."""

    node: str
    part: str
    status: str
    reason: str = ""

    def as_json(self) -> dict[str, str]:
        record = {"node": self.node, "part": self.part, "status": self.status}
        if self.reason:
            record["reason"] = self.reason
        return record


def report_text(report: Mapping[str, Any]) -> str:
    """The report of a node as text for people: each command, then what it printed."""
    lines = []
    for entry in report.get("commands") or []:
        if not isinstance(entry, dict):
            continue
        lines.append("$ " + " ".join(str(word) for word in entry.get("argv") or []))
        if entry.get("error"):
            lines.append(f"({entry['error']})")
        lines.append(str(entry.get("stdout") or "").rstrip("\n"))
        if entry.get("status") not in (0, None) and entry.get("stderr"):
            lines.append(str(entry["stderr"]).rstrip("\n"))
        lines.append("")
    accounts = report.get("accounts") or []
    if accounts:
        lines.append("local accounts (name uid gid home shell)")
        lines += [
            " ".join(str(account.get(key, "")) for key in ("name", "uid", "gid", "home", "shell"))
            for account in accounts
            if isinstance(account, dict)
        ]
    return "\n".join(lines).rstrip("\n") + "\n"


def product_version(report: Mapping[str, Any]) -> str | None:
    """The pve-manager version from the output of pveversion -v."""
    for entry in report.get("commands") or []:
        if isinstance(entry, dict) and entry.get("argv", [None])[0] == "pveversion":
            found = _PVE_MANAGER.search(str(entry.get("stdout") or ""))
            if found:
                return found.group(1)
    return None


class PveConfigProvider(InventoryBackupProvider):
    platform = PLATFORM

    def __init__(self, connect: Callable[[Mapping[str, Any]], PveNode] | None = None) -> None:
        # A test gives a connection that talks to stand-in nodes
        self._connect = connect or PveNode.from_record

    # ---- collecting -----------------------------------------------------------------------------------------------

    def collect(
        self, record: Mapping[str, Any], writer: ArchiveWriter, workdir: Path, progress: ProgressCallback = None
    ) -> Collection:
        def say(**event: Any) -> None:
            if progress is not None:
                progress(event)

        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pve = self._connect(record)
        try:
            names, offline = self._nodes(pve)
            outcomes: list[Outcome] = []
            warnings: list[str] = []
            ready: set[str] = set()
            # A node in no cluster cannot be quorate or not, and is the cluster's only state
            alone = len(names) == 1 and not offline and not pve.cluster_name
            cluster = self._cluster_part(pve, names, workdir, ready, outcomes, warnings, say, alone)
            nodes = {
                name: part
                for name in names
                if (part := self._node_part(pve, name, workdir, ready, outcomes, warnings, say)) is not None
            }
            for name in offline:
                outcomes.append(Outcome(name, "node", "offline", "the cluster reports it offline"))
                warnings.append(f"Node {name} is offline: its part and report are not in this backup")
            return self._assemble(pve, writer, workdir, cluster, nodes, [*names, *offline], outcomes, warnings, say)
        finally:
            pve.disconnect()

    @staticmethod
    def _nodes(pve: PveNode) -> tuple[list[str], list[str]]:
        online, offline = [], []
        status = {
            str(item.get("name")): bool(item.get("online"))
            for item in pve.cluster_status()
            if item.get("type") == "node"
        }
        for name in pve.node_names():
            if not NODE_NAME.match(name):
                raise CollectionFailed(f"The cluster has a node whose name {name[:40]!r} cannot be kept in a backup")
            (online if status.get(name, True) else offline).append(name)
        if not online:
            raise CollectionFailed("No node of the cluster is online, so there is nothing to collect from")
        return online, offline

    def _ask(self, pve: PveNode, name: str, part: str, workdir: Path, ready: set[str]) -> Collected:
        shell = pve.shell(name)
        if name not in ready:
            ensure_helper(shell, package_path())
            ready.add(name)
        stream = workdir / f"{name}-{part}.tar"
        with stream.open("wb") as out:
            shell.helper.collect_config(part, out)
        return read_collection(stream, part=part, node=name)

    def _cluster_part(
        self,
        pve: PveNode,
        names: list[str],
        workdir: Path,
        ready: set[str],
        outcomes: list[Outcome],
        warnings: list[str],
        say: Callable[..., None],
        alone: bool = False,
    ) -> Collected:
        """The cluster part from the first node that is quorate; failing that from the first that answers. A node in no
        cluster answers that it cannot tell, and its part is taken as it is."""
        fallback: Collected | None = None
        failures: list[str] = []
        for name in names:
            say(stage="collect", node=name, part="cluster")
            try:
                collected = self._ask(pve, name, "cluster", workdir, ready)
            except NODE_FAULTS as exc:
                failures.append(f"{name}: {exc}")
                outcomes.append(Outcome(name, "cluster", "failed", str(exc)))
                continue
            if collected.quorate or (alone and collected.quorate is None):
                outcomes.append(Outcome(name, "cluster", "ok"))
                return collected
            if fallback is None:
                fallback = collected
        if fallback is None:
            raise CollectionFailed("No node gave the cluster part: " + "; ".join(failures))
        outcomes.append(Outcome(fallback.node, "cluster", "ok", "not quorate"))
        warnings.append(
            f"No node reported a quorum, so the cluster part comes from {fallback.node}, which may hold an old state"
        )
        return fallback

    def _node_part(
        self,
        pve: PveNode,
        name: str,
        workdir: Path,
        ready: set[str],
        outcomes: list[Outcome],
        warnings: list[str],
        say: Callable[..., None],
    ) -> Collected | None:
        say(stage="collect", node=name, part="node")
        try:
            collected = self._ask(pve, name, "node", workdir, ready)
        except NODE_FAULTS as exc:
            outcomes.append(Outcome(name, "node", "failed", str(exc)))
            warnings.append(f"Node {name} gave no usable part, so it is not in this backup: {exc}")
            return None
        outcomes.append(Outcome(name, "node", "ok"))
        return collected

    # ---- writing the archive --------------------------------------------------------------------------------------

    def _assemble(
        self,
        pve: PveNode,
        writer: ArchiveWriter,
        workdir: Path,
        cluster: Collected,
        nodes: dict[str, Collected],
        member_names: list[str],
        outcomes: list[Outcome],
        warnings: list[str],
        say: Callable[..., None],
    ) -> Collection:
        say(stage="archive")
        database_path = self._database(cluster, workdir, warnings)
        counts = {"files": 0, "links": 0, "guests": 0}
        for item, content in cluster.members():
            if item.path in (RAW_DATABASE, RAW_LOG):
                continue
            self._copy(writer, item, content, counts)
        if database_path is not None:
            writer.add_file(DATABASE_MEMBER, database_path, mode=0o600)
            counts["files"] += 1
            tree = [item for item in writer.items if item.path.startswith("cluster/pve/")]
            files = sum(1 for item in tree if item.type == "file")
            notice = summary(compare_with_tree(database_path, tree), files)
            if notice:
                warnings.append(notice)
        partial = not cluster.complete
        if not cluster.complete:
            warnings.append(f"The cluster part from {cluster.node} is cut short at the helper's limit")
        warnings += [f"{cluster.node}: {line}" for line in cluster.warnings]
        versions: dict[str, str | None] = {}
        for name, node in sorted(nodes.items()):
            for item, content in node.members():
                self._copy(writer, item, content, counts)
            partial = partial or not node.complete
            if not node.complete:
                warnings.append(f"The part of node {name} is cut short at the helper's limit")
            warnings += [f"{name}: {line}" for line in node.warnings]
            versions[name] = self._report(writer, node, name, warnings)
        partial = partial or any(outcome.status != "ok" for outcome in outcomes if outcome.part != "cluster")
        known = sorted({version for version in versions.values() if version})
        platform_version = versions.get(cluster.node) or (known[-1] if known else None)
        if len(known) > 1:
            warnings.append("The nodes run different versions: " + ", ".join(known))
        counts["nodes"] = len(nodes)
        return Collection(
            platform_version=platform_version,
            cluster_name=pve.cluster_name,
            node_names=sorted(member_names),
            parts=["cluster", *[f"nodes/{name}" for name in sorted(nodes)]],
            counts=counts,
            partial=partial,
            warnings=warnings,
            details={
                "cluster": {
                    "name": pve.cluster_name,
                    "taken_from": cluster.node,
                    "quorate": cluster.quorate,
                    "database": {**cluster.database, "copy": database_path is not None},
                    "helper_version": cluster.helper_version,
                },
                "outcomes": [outcome.as_json() for outcome in outcomes],
                "versions": versions,
                "skipped": [{**entry, "node": cluster.node} for entry in cluster.skipped]
                + [{**entry, "node": name} for name, node in sorted(nodes.items()) for entry in node.skipped],
            },
        )

    @staticmethod
    def _copy(writer: ArchiveWriter, item: Any, content: Any, counts: dict[str, int]) -> None:
        attributes = dict(mode=item.mode, uid=item.uid, gid=item.gid, mtime=item.mtime, how=item.how)
        if item.type == "link":
            writer.add_link(item.path, item.link, **attributes)
            counts["links"] += 1
            return
        writer.add_file(item.path, content, size=item.size, **attributes)
        counts["files"] += 1
        if _GUEST_CONFIG.match(item.path):
            counts["guests"] += 1

    @staticmethod
    def _database(cluster: Collected, workdir: Path, warnings: list[str]) -> Path | None:
        """The single-file database recovered from the node's two files, or None with a warning saying why not."""
        state = cluster.database.get("state")
        if state != "stable":
            warnings.append(
                f"The database of {cluster.node} could not be copied ({state}); the file tree is in the backup and is "
                "what a restore without the database copy starts from"
            )
            return None
        files = {}
        for item, content in cluster.members():
            if item.path in (RAW_DATABASE, RAW_LOG):
                target = workdir / Path(item.path).name
                with target.open("wb") as out:
                    while block := content.read(1 << 20):
                        out.write(block)
                files[item.path] = target
        try:
            return recover_database(files[RAW_DATABASE], files.get(RAW_LOG), workdir / "database").path
        except DatabaseCopyError as exc:
            warnings.append(
                f"The database of {cluster.node} could not be recovered: {exc}; the file tree is in the backup"
            )
            return None

    @staticmethod
    def _report(writer: ArchiveWriter, node: Collected, name: str, warnings: list[str]) -> str | None:
        """Add the report as text beside report.json and answer the node's version."""
        for item, content in node.members():
            if item.path != f"nodes/{name}/report.json":
                continue
            try:
                report = json.loads(content.read().decode("utf-8"))
            except ValueError:
                warnings.append(f"The report of node {name} is not JSON, so it has no text form")
                return None
            if not isinstance(report, dict):
                return None
            writer.add_file(f"nodes/{name}/report.txt", report_text(report).encode("utf-8"), mode=0o600)
            return product_version(report)
        warnings.append(f"Node {name} sent no report")
        return None

    # ---- reading back ---------------------------------------------------------------------------------------------

    def secret(self, path: str) -> bool:
        if path.endswith(".pub"):
            return False
        return bool(_SECRET_MEMBER.match(path)) or super().secret(path)

    def changes_each_run(self, path: str) -> bool:
        return bool(_EACH_RUN_MEMBER.match(path))

    def check(self, archive: SealedArchive, manifest: Manifest, workdir: Path) -> list[str]:
        """The database copy opens, passes its integrity check and agrees with the file tree."""
        by_path = manifest.by_path
        if DATABASE_MEMBER not in by_path:
            return ["The backup has no database copy; its file tree is what a restore starts from"]
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = workdir / "check" / "config.db"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.write_bytes(archive.read_file(DATABASE_MEMBER, manifest=manifest, limit=512 << 20))
        try:
            recovered = recover_database(target, None, workdir / "check-copy")
        except DatabaseCopyError as exc:
            return [str(exc)]
        problems = compare_with_tree(recovered.path, manifest.items)
        notice = summary(problems, recovered.files)
        return [notice] if notice else []

    # ---- the restore guide ----------------------------------------------------------------------------------------

    def failures(self) -> list[Failure]:
        return list(FAILURES)

    def guide(self, source: GuideSource, failure: str, options: Mapping[str, Any]) -> Guide:
        """The guide for a lost node, a lost cluster, a file or a damaged database (config_guide.py)."""
        return write_guide(source, failure, options, self.secret)
