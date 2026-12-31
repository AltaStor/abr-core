# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The rebuild of a repository's part of the catalog from what the repository holds.

The rebuild lists the whole repository with one call of the disk tool and registers every session the catalog does
not hold, under the restore point ID, job ID and session ID its manifest names. When the repository holds a
configuration backup and its password is given, the points, sessions, jobs and inventories it recorded for the
session folders still there come back from it as they were, keys and credentials included, and only the sessions
taken after it are read from their manifests. Jobs and inventories the points refer to and neither the catalog nor
the configuration backup holds are recreated from the manifests as placeholders: a job without a schedule, disabled,
whose retention waits until an admin confirms it; an inventory without address or credentials. When the repository
holds an inventory backup of such an inventory, the envelope of the newest one, which needs no password, gives the
placeholder its name, platform, cluster and nodes.

Chains are built by job, VM and repository, never by folder. An incremental links to the point its manifest names,
else to the session its manifest names as parent, else to the newest earlier session of the same job and VM, and
each link is checked disk by disk: the parent is older, holds every disk the session continues with the same
capacity, and for Proxmox VE has the same SMBIOS UUID.

The rebuild writes nothing into the repository. The import of session folders, abr backup import, registers points
with the same builders.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from python.srv.core.disk_sizes import (
    capacity_text,
    exact_capacity_bytes,
    same_capacity,
)
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    TASKS,
    catalog_records,
    persist_backup,
    persist_hypervisor,
    persist_job,
    persist_task,
)
from python.srv.core.secure_archive import (
    ArchiveError,
    WrongPasswordError,
    decrypt_payload,
)
from python.srv.core.storage_tool import (
    INVENTORY_BACKUP_FOLDER,
    MANIFEST_BACKUP_NAME,
    StorageToolError,
    inventory_backup_folder,
    load_metadata_to_file,
    disk_tool_reads_recursively,
    extract_s3_config,
    is_s3_repository,
    list_repository_names,
    normalize_s3_prefix,
    read_backup_info_tree,
    read_storage_folder_info,
)
from python.srv.core.utils import utc_now
from python.srv.services import (
    catalog_events,
    catalog_folder,
    config_backup_copies,
    config_backups,
    point_details,
    repository_catalog,
    session_lock,
    session_manifests,
)
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.inventory_backup import envelope as inventory_envelope
from python.srv.services.inventory_management import apply_inventory_updates

logger = logging.getLogger(__name__)

TASK_TYPE = "repository-rebuild"
READ_THREADS_ENV = "ALTASTOR_REBUILD_READ_THREADS"
DEFAULT_READ_THREADS = 4
MAX_READ_THREADS = 32
# Derived restore point IDs: UUID5 of the repository ID and the session's task ID under this namespace
POINT_ID_NAMESPACE = uuid5(NAMESPACE_URL, "https://altastor.com/abr/restore-point")
PLACEHOLDER_INVENTORY_STATUS = "placeholder"
IMPORTED_JOB_NAME = "Imported Backup"
FULL_TYPES = frozenset({"ActiveFull", "SyntheticFull"})
# What the report lists of each kind, at most; the counts are always whole
REPORT_LIMIT = 500
# One run of the tool reads every manifest, which pays when at least this share of them is wanted
BULK_READ_SHARE = 0.1

PLATFORM_NAMES = {"vcenter": "vSphere", "hyper-v": "Hyper-V", "proxmox-ve": "Proxmox VE"}

SOURCE_MANIFEST = "manifest"
SOURCE_CONFIG_BACKUP = "config-backup"
SOURCE_DEFINITIONS = "job-definitions"
# A point whose time in the recycle bin ran out while its server was gone is still kept this long after a rebuild
BIN_GRACE = timedelta(days=7)

_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()


# ---- what the repository holds -------------------------------------------------------------------------------------


@dataclass
class FoundSession:
    """One session folder the listing found, relative to the folder listed."""

    relative: str
    abr_path: str
    label: str
    disk_names: set[str] = field(default_factory=set)
    without_data: set[str] = field(default_factory=set)
    has_manifest_object: bool = False
    manifest: dict[str, Any] | None = None
    legacy_path: str = ""
    error: str = ""
    unreadable: bool = False

    @property
    def leaf(self) -> str:
        return PurePosixPath(self.relative).name if self.relative else PurePosixPath(self.abr_path).name

    @property
    def task_id(self) -> str:
        return str((self.manifest or {}).get("task_id") or "") or self.leaf

    @property
    def created_at(self) -> str:
        return str((self.manifest or {}).get("created_at") or "")


def found_sessions(abr_path: str, label: str, backups: list[str], metadata: list[str]) -> dict[str, FoundSession]:
    """The session folders of a listing: those that hold a manifest object or a disk backup.

    Metadata of its own, a configuration backup or a marker, makes no session, nor do the server's own folders and
    the probes of repository checks.
    """
    from python.srv.services.engine import chain_import

    sessions: dict[str, FoundSession] = {}

    def session(folder: str) -> FoundSession:
        if folder not in sessions:
            session_path = f"{abr_path.rstrip('/')}/{folder}" if folder else abr_path
            session_label = f"{label.rstrip('/')}/{folder}" if folder else label
            sessions[folder] = FoundSession(folder, session_path, session_label)
        return sessions[folder]

    for name in backups:
        folder, _, leaf = name.rpartition("/")
        if chain_import._is_session_folder_name(folder):
            session(folder).disk_names.add(leaf)
    for name in metadata:
        folder, _, leaf = name.rpartition("/")
        if leaf == MANIFEST_BACKUP_NAME and chain_import._is_session_folder_name(folder):
            session(folder).has_manifest_object = True
    return sessions


def _data_file_gone(session: FoundSession, name: str) -> bool:
    try:
        os.stat(f"{session.abr_path}/{name}.abrd")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def read_manifest(
    repository: dict[str, Any], session: FoundSession, blobs: dict[str, str | StorageToolError] | None = None
) -> None:
    """Read a session's manifest: manifest.abrm, or the manifest.json of a session written by 26.11 and earlier.

    blobs are the manifest.abrm files read in one run of the tool, when they were.
    """
    try:
        session.manifest = session_manifests.load_repository_manifest(
            repository, session.abr_path, fetched=session_manifests.fetched_manifest(blobs, session.relative)
        )
    except session_manifests.ManifestNotFound:
        session.error = f"{session.label} holds disk backups but no manifest"
        return
    except session_manifests.ManifestUnreadable as exc:
        session.error = str(exc)
        session.unreadable = True
        return
    if not is_s3_repository(repository) and not session.has_manifest_object:
        legacy = Path(session.abr_path) / session_manifests.LEGACY_MANIFEST_FILE
        if legacy.is_file():
            session.legacy_path = str(legacy)


def read_threads() -> int:
    try:
        threads = int(os.environ.get(READ_THREADS_ENV) or DEFAULT_READ_THREADS)
    except ValueError:
        threads = DEFAULT_READ_THREADS
    return max(1, min(MAX_READ_THREADS, threads))


def read_manifests(
    repository: dict[str, Any],
    sessions: list[FoundSession],
    progress: Callable[[int, int], None] | None = None,
    blobs: dict[str, str | StorageToolError] | None = None,
) -> None:
    """Read the manifests of many sessions, a few at a time, since without blobs each takes a call of the tool."""
    total = len(sessions)
    if not total:
        return
    done = 0
    lock = threading.Lock()

    def one(session: FoundSession) -> None:
        nonlocal done
        read_manifest(repository, session, blobs)
        with lock:
            done += 1
            if progress is not None:
                progress(done, total)

    with ThreadPoolExecutor(max_workers=min(read_threads(), total), thread_name_prefix="rebuild-read") as pool:
        list(pool.map(one, sessions))


# ---- what the disk backups say of themselves -----------------------------------------------------------------------


def _disk_backups(session: FoundSession) -> list[tuple[str, dict[str, Any]]]:
    """The disks a session's manifest names a backup for, each with the name of that backup as the listing gives it."""
    folder = f"{session.relative}/" if session.relative else ""
    return [
        (f"{folder}{disk['abr_backup_name']}", disk)
        for disk in (session.manifest or {}).get("disks") or []
        if isinstance(disk, dict) and disk.get("abr_backup_name")
    ]


def object_lock_end(session: Any, infos: dict[str, dict[str, Any]]) -> str | None:
    ends = [
        str(infos[name]["retention_till"])
        for name, _disk in _disk_backups(session)
        if (infos.get(name) or {}).get("retention_till")
    ]
    return min(ends).replace("Z", "+00:00") if ends else None


def locks_backups(repository: dict[str, Any]) -> bool:
    if not is_s3_repository(repository):
        return False
    try:
        folder = read_storage_folder_info(repository)
    except StorageToolError as exc:
        logger.warning("Could not ask repository %s about Object Lock: %s", repository.get("name"), exc)
        return False
    return str(folder.get("immutability_supported") or "none") != "none"


def fill_disk_sizes(sessions: list[FoundSession], infos: dict[str, dict[str, Any]]) -> None:
    """Give the disks of older sessions the exact size their backups hold, which their manifests only round."""
    for session in sessions:
        for name, disk in _disk_backups(session):
            info = infos.get(name) or {}
            size = int(info.get("sectors") or 0) * int(info.get("sector_size") or 0)
            if size and not exact_capacity_bytes(disk):
                disk["capacity_bytes"] = size


# ---- restore points from manifests ---------------------------------------------------------------------------------


def manifest_vm_id(manifest: dict[str, Any]) -> str:
    return str(manifest.get("vm_external_id") or manifest.get("vm_id") or "")


def manifest_execution_type(manifest: dict[str, Any]) -> str:
    """The execution type a manifest records: ActiveFull, SyntheticFull or Incremental."""
    raw = str(manifest.get("resolved_backup_type") or "").strip()
    if raw in FULL_TYPES or raw == "Incremental":
        return raw
    lowered = raw.lower()
    if lowered in {"full", "activefull", "active_full", "active-full"}:
        return "ActiveFull"
    if lowered in {"syntheticfull", "synthetic_full", "synthetic-full"}:
        return "SyntheticFull"
    if (
        lowered == "incremental"
        or str(manifest.get("backup_mode") or "").lower() == "incremental"
        or manifest.get("incremental")
    ):
        return "Incremental"
    return "ActiveFull"


def derived_point_id(repository_id: str, task_id: str) -> str:
    """The restore point ID of a session whose manifest names none, the same in every run."""
    return str(uuid5(POINT_ID_NAMESPACE, f"{repository_id}/{task_id}"))


def recovered_point_id(manifest: dict[str, Any], repository_id: str, task_id: str, taken: set[str]) -> tuple[str, str]:
    """The ID a recovered restore point takes, and where it came from: the manifest's own point ID, one derived from
    the repository and the session, or a new one when both are taken by other sessions."""
    named = str(manifest.get("point_id") or "")
    if named and named not in taken:
        return named, "manifest"
    written_under = str(manifest.get("repository_id") or "") or repository_id
    derived = derived_point_id(written_under, task_id)
    if derived not in taken:
        return derived, "derived"
    return str(uuid4()), "new"


def _placement(repository: dict[str, Any], *, legacy_path: str, backup_root: str, created_at: str) -> dict[str, Any]:
    return {
        "repository_id": repository["id"],
        "repository_name": repository.get("name"),
        "repository_type": repository.get("type"),
        "status": "available",
        "present": True,
        "created_at": created_at,
        "manifest_path": legacy_path,
        "backup_root": backup_root,
        "disk_paths": [],
    }


def point_from_manifest(
    manifest: dict[str, Any],
    *,
    repository: dict[str, Any],
    session_abr_path: str,
    point_id: str,
    task_id: str,
    parent: dict[str, Any] | None,
    legacy_path: str = "",
    recovered: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The restore point record of a session from its manifest, in the shape a backup registers it, for every
    hypervisor.

    The disk backups lie in the session folder where the session is found now, which may differ from the one its
    writer had. The point keeps the job, inventory and session its manifest names.
    """
    from python.srv.services.backup_catalog import (
        resolve_compression_ratio,
        resolve_logical_size_bytes,
    )
    from python.srv.services.engine import point_records

    job_id = str(manifest.get("job_id") or "") or None
    job = JOBS.get(job_id) if job_id else None
    inventory_id = str(manifest.get("inventory_id") or manifest.get("hypervisor_id") or "") or None
    inventory = HYPERVISORS.get(inventory_id) if inventory_id else None
    vm_id = manifest_vm_id(manifest) or f"imported-{uuid4()}"
    vm_name = str(manifest.get("vm_name") or manifest.get("name") or "") or vm_id
    execution_type = manifest_execution_type(manifest)
    incremental = execution_type == "Incremental"
    created_at = str(manifest.get("created_at") or "") or utc_now()
    s3 = is_s3_repository(repository)
    backup_root = "" if s3 else session_abr_path
    relative = session_manifests.relative_session(repository, session_abr_path)
    disks = [
        (
            {**disk, "abr_path": session_abr_path, "repository_id": repository["id"]}
            if isinstance(disk, dict) and disk.get("abr_path") and disk.get("abr_backup_name")
            else disk
        )
        for disk in manifest.get("disks") or []
    ]
    try:
        compression_level = int(manifest.get("compression_level"))
    except (TypeError, ValueError):
        compression_level = None
    try:
        encryption_key_id = (
            int(manifest["encryption_key_id"]) if manifest.get("encryption_key_id") is not None else None
        )
    except (TypeError, ValueError):
        encryption_key_id = None
    transferred = manifest.get("transferred_bytes")
    try:
        size_bytes = int(transferred) if transferred not in (None, "") else None
    except (TypeError, ValueError):
        size_bytes = None
    job_name = str((job or {}).get("name") or manifest.get("job_name") or "") or (None if job_id else IMPORTED_JOB_NAME)
    reason = str(manifest.get("resolved_backup_reason") or "")
    record: dict[str, Any] = {
        "id": point_id,
        "status": "available",
        "backup_mode": "incremental" if incremental else "full",
        "size_bytes": size_bytes,
        "logical_size_bytes": resolve_logical_size_bytes(manifest),
        "compression_ratio": resolve_compression_ratio(manifest),
        "compression_level": compression_level,
        "encryption_enabled": bool(manifest.get("encryption_enabled")),
        "encryption_key_id": encryption_key_id,
        "consistency": manifest.get("consistency"),
        "consistency_reason": manifest.get("consistency_reason"),
        "execution_type": execution_type,
        "execution_reason": reason or ("StandardIncremental" if incremental else "FirstRun"),
        "full_backup": not incremental,
        "parent_point_id": parent["id"] if parent else None,
        "segment_id": (parent.get("segment_id") or parent["id"]) if parent else point_id,
        "hypervisor_kind": point_details.hypervisor_kind(manifest) or None,
        "job_id": job_id,
        "job_name": job_name,
        "vm_id": vm_id,
        "vm_name": vm_name,
        "inventory_id": inventory_id,
        "inventory_name": str((inventory or {}).get("name") or manifest.get("inventory_name") or "") or None,
        "repository_id": repository["id"],
        "repository_name": repository.get("name"),
        "repository_type": repository.get("type"),
        "gfs_marks": {"weekly": False, "monthly": False, "yearly": False},
        "gfs_protected": False,
        "source": {
            "hypervisor_id": inventory_id,
            "hypervisor_name": str((inventory or {}).get("name") or manifest.get("inventory_name") or "") or None,
            "resource_type": "virtual_machine",
            "resource_external_id": vm_id,
            "resource_name": vm_name,
            "vm_name": vm_name,
            "vm_external_id": vm_id,
        },
        "origin": {"task_id": task_id, "job_id": job_id, "job_name": job_name, "created_at": created_at},
        "artifact": {
            "manifest_path": legacy_path,
            "backup_root": backup_root,
            "session": relative or None,
            "parent_session": str(manifest.get("parent_session") or "") or None,
            "disk_count": manifest.get("disk_count") or len(disks),
            "disks": disks,
            "skipped_disks": manifest.get("skipped_disks") or [],
        },
        "placements": [_placement(repository, legacy_path=legacy_path, backup_root=backup_root, created_at=created_at)],
        "created_at": created_at,
    }
    if isinstance(manifest.get("copy_source"), dict):
        record["copy_source"] = dict(manifest["copy_source"])
    if recovered:
        record["recovered"] = dict(recovered)
    record.update(point_details.record_fields(manifest))
    point = point_records.normalize_backup_point(record)
    place_details(point, repository)
    return point


def place_details(point: dict[str, Any], repository: dict[str, Any]) -> None:
    details = point.get("details")
    if not isinstance(details, dict):
        return
    point["details"] = {
        **details,
        "repository": {"id": repository["id"], "name": repository.get("name"), "type": repository.get("type")},
        "chain_id": point.get("chain_id") or details.get("chain_id"),
    }


# ---- links between sessions ----------------------------------------------------------------------------------------


def point_disks(point: dict[str, Any], manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The disks of a restore point as its manifest names them, from the manifest when it is at hand, else from the
    record, which keeps the same entries."""
    for source in (
        manifest,
        session_manifests.stored_manifest(str(point.get("id") or "")) if manifest is None else None,
    ):
        if isinstance(source, dict) and isinstance(source.get("disks"), list):
            return [disk for disk in source["disks"] if isinstance(disk, dict)]
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    return [disk for disk in artifact.get("disks") or [] if isinstance(disk, dict)]


def _point_smbios(point: dict[str, Any], manifest: dict[str, Any] | None) -> str:
    if isinstance(manifest, dict):
        return point_details.smbios_uuid(manifest)
    details = point.get("details") if isinstance(point.get("details"), dict) else {}
    platform = details.get("platform") if isinstance(details.get("platform"), dict) else {}
    if platform.get("smbios_uuid"):
        return str(platform["smbios_uuid"])
    stored = session_manifests.stored_manifest(str(point.get("id") or ""))
    return point_details.smbios_uuid(stored) if stored else ""


def link_problem(
    manifest: dict[str, Any],
    created_at: str,
    parent: dict[str, Any],
    parent_manifest: dict[str, Any] | None = None,
) -> str | None:
    """Why a session cannot build on a restore point, or None when it can.

    The parent is older, holds every disk the session continues, with the same identity and capacity, and for
    Proxmox VE was taken of the same guest, by its SMBIOS UUID.
    """
    from python.srv.services.restore_chains import same_disk
    from python.srv.services.synthetic_full import starts_disk_chain

    parent_created = str(parent.get("created_at") or "")
    if parent_created and created_at and parent_created >= created_at:
        return f"restore point {parent.get('id')} is not older than the session"
    parent_entries = point_disks(parent, parent_manifest)
    for position, disk in enumerate(manifest.get("disks") or [], start=1):
        if not isinstance(disk, dict) or starts_disk_chain(disk):
            continue
        found = next((entry for entry in parent_entries if same_disk(entry, disk)), None)
        name = point_details.disk_details(disk, position)["name"]
        if found is None:
            return f"restore point {parent.get('id')} holds no backup of disk {name}, which the session continues"
        if not same_capacity(disk, found):
            return (
                f"disk {name} has {capacity_text(disk)} in the session and {capacity_text(found)} in restore point "
                f"{parent.get('id')}"
            )
    if point_details.hypervisor_kind(manifest) == point_details.KIND_PVE:
        own_uuid = point_details.smbios_uuid(manifest)
        parent_uuid = _point_smbios(parent, parent_manifest)
        if own_uuid and parent_uuid and own_uuid != parent_uuid:
            return (
                f"the session was taken of a guest with SMBIOS UUID {own_uuid}, restore point {parent.get('id')} of "
                f"one with {parent_uuid}: another VM took the VMID"
            )
    return None


def legacy_parent_leaf(manifest: dict[str, Any]) -> str:
    """The folder name of the parent session a format 1 manifest names by the absolute path of its manifest.json."""
    candidates = [manifest.get("parent_manifest_path")]
    candidates += [disk.get("parent_manifest_path") for disk in manifest.get("disks") or [] if isinstance(disk, dict)]
    recorded = next((str(value).strip() for value in candidates if str(value or "").strip()), "")
    return PurePosixPath(recorded.replace("\\", "/")).parent.name if recorded else ""


# ---- jobs, inventories and sessions the points refer to ------------------------------------------------------------


def _unique_name(wanted: str, record_id: str, used: set[str]) -> str:
    name = wanted
    if name.lower() in used:
        name = f"{wanted} ({record_id[:8]})"
    used.add(name.lower())
    return name


# How long the rebuild waits for the envelope of one inventory backup
ENVELOPE_LOAD_SECONDS = 300


class InventoryBackups:
    """The inventory backups in the folder .abr-inventory of a repository, from the listing of the whole repository.
    The envelope of each, which needs no password, says what its inventory was: its name, platform, cluster and nodes.
    It is read only for an inventory a rebuild recreates."""

    def __init__(self, repository: dict[str, Any], metadata: list[str]) -> None:
        self.repository = repository
        self.newest: dict[str, tuple[str, str]] = {}
        for listed in metadata:
            folder, _, name = listed.rpartition("/")
            parsed = inventory_envelope.parse_object_name(name) if folder == INVENTORY_BACKUP_FOLDER else None
            if parsed is None:
                continue
            inventory_id, compact = parsed
            if inventory_id not in self.newest or self.newest[inventory_id][1] < compact:
                self.newest[inventory_id] = (name.removesuffix(".abrm"), compact)
        self._read: dict[str, dict[str, Any] | None] = {}
        self.problems: list[str] = []

    def envelope(self, inventory_id: str) -> tuple[str, dict[str, Any]] | None:
        """The name and the envelope of the inventory's newest backup, or None when there is none or it cannot be
        read; why not is kept in problems."""
        if inventory_id not in self.newest:
            return None
        name = self.newest[inventory_id][0]
        if name not in self._read:
            self._read[name] = None
            try:
                with tempfile.TemporaryDirectory(prefix="abr-rebuild-envelope-") as folder:
                    path = Path(folder) / "object.abrm"
                    load_metadata_to_file(
                        self.repository,
                        inventory_backup_folder(self.repository),
                        name,
                        path,
                        timeout=ENVELOPE_LOAD_SECONDS,
                    )
                    self._read[name] = inventory_envelope.read_envelope(path)
            except (StorageToolError, inventory_envelope.EnvelopeError) as exc:
                self.problems.append(f"Inventory backup {name} cannot be read: {exc}")
        document = self._read[name]
        return (name, document) if document is not None else None


def placeholder_inventory(
    inventory_id: str,
    manifests: list[dict[str, Any]],
    used_names: set[str],
    recovered: dict[str, Any],
    found: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """An inventory the catalog lacks, from what the manifests say of it and the envelope of its newest inventory
    backup, found: its kind, name, cluster and nodes, no address and no credentials, until an admin completes it."""
    newest = manifests[-1] if manifests else {}
    backup_name, envelope = found or ("", {})
    kind = point_details.hypervisor_kind(newest) or str(envelope.get("platform") or "") or "unknown"
    label = PLATFORM_NAMES.get(kind, kind)
    wanted = (
        str(newest.get("inventory_name") or "")
        or str(envelope.get("inventory_name") or "")
        or f"Recovered {label} {inventory_id[:8]}"
    )
    now = utc_now()
    record = {
        "id": inventory_id,
        "name": _unique_name(wanted, inventory_id, used_names),
        "kind": kind,
        "address": "",
        "endpoint": "",
        "status": PLACEHOLDER_INVENTORY_STATUS,
        "status_error": "Recreated by a rebuild from the manifests: give its address and credentials with abr inventory edit",
        "metadata": {"credentials": {}},
        "description": "Recreated from the manifests of its sessions",
        "recovered": {**recovered, "source": SOURCE_MANIFEST},
        "created_at": now,
        "updated_at": now,
    }
    if found:
        nodes = [str(node) for node in envelope.get("node_names") or []]
        cluster = envelope.get("cluster_name")
        record["recovered"]["inventory_backup"] = {
            "name": backup_name,
            "created_at": envelope.get("created_at"),
            "platform_version": envelope.get("platform_version"),
            "cluster_name": cluster,
            "node_names": nodes,
        }
        what = f"cluster {cluster} with the nodes {', '.join(nodes)}" if cluster else f"node {', '.join(nodes)}"
        record["description"] = (
            f"Recreated from the manifests of its sessions; it was the {what}, as inventory backup {backup_name} says"
        )
    return record


def placeholder_job(
    job_id: str,
    manifests: list[dict[str, Any]],
    repository: dict[str, Any],
    used_names: set[str],
    recovered: dict[str, Any],
) -> dict[str, Any]:
    """A job the catalog lacks, from the manifests of its sessions: its name, type, inventory, VMs and repository,
    and the compression and encryption of its newest session. It has no schedule and stays disabled, and its
    retention waits, until an admin confirms its settings by enabling it."""
    from python.srv.services.engine import job_records

    ordered = sorted(manifests, key=lambda manifest: str(manifest.get("created_at") or ""))
    newest = ordered[-1] if ordered else {}
    copy_source = next(
        (manifest["copy_source"] for manifest in reversed(ordered) if isinstance(manifest.get("copy_source"), dict)),
        None,
    )
    vms: dict[str, str] = {}
    for manifest in ordered:
        vm_id = manifest_vm_id(manifest)
        if vm_id:
            vms[vm_id] = str(manifest.get("vm_name") or vm_id)
    inventory_id = str(newest.get("inventory_id") or newest.get("hypervisor_id") or "")
    inventory = HYPERVISORS.get(inventory_id) or {}
    wanted = str(newest.get("job_name") or "") or f"Recovered job {job_id[:8]}"
    now = utc_now()
    task_parameters: dict[str, Any] = {}
    try:
        task_parameters["compression_level"] = int(newest.get("compression_level"))
    except (TypeError, ValueError):
        pass
    if newest.get("encryption_enabled"):
        task_parameters["encryption_enabled"] = True
    job: dict[str, Any] = {
        "id": job_id,
        "name": _unique_name(wanted, job_id, used_names),
        "job_type": "backup-copy" if copy_source else "backup",
        "inventory_id": inventory_id,
        "inventory_name": str(inventory.get("name") or newest.get("inventory_name") or ""),
        "vm_ids": list(vms),
        "vm_names": list(vms.values()),
        "repo_id": repository["id"],
        "repo_name": repository.get("name"),
        "schedule": None,
        "retention_days": 14,
        "retention_min_fulls": job_records.DEFAULT_RETENTION_MIN_FULLS,
        "gfs": {"weekly": 0, "monthly": 0, "yearly": 0, "enabled": False},
        "active_full_days": [],
        "synthetic_full_days": [],
        "active_full_schedule": None,
        "synthetic_full_schedule": None,
        "description": (
            f"Recreated by the rebuild of repository {repository.get('name')} from the manifests of its sessions: give "
            "it a schedule and retention, then enable it"
        ),
        "task_parameters": task_parameters,
        "enabled": False,
        "status": "disabled",
        "recovered": {**recovered, "source": SOURCE_MANIFEST, "confirmed": False},
        "created_at": now,
        "updated_at": now,
        "last_run_at": None,
        "last_session_id": None,
    }
    if copy_source:
        job.update(
            {
                "source_job_id": str(copy_source.get("job_id") or ""),
                "source_job_ids": [str(copy_source["job_id"])] if copy_source.get("job_id") else [],
                "source_repository_ids": (
                    [str(copy_source["repository_id"])] if copy_source.get("repository_id") else []
                ),
                "copy_mode": "periodic",
            }
        )
    return job


def _same_place(entry: dict[str, Any], repository: dict[str, Any]) -> bool:
    """Whether a repository of the job definitions lies where a repository of this catalog does."""
    if str(entry.get("type") or "").lower() == "s3":
        if not is_s3_repository(repository):
            return False
        config = extract_s3_config(repository)
        return (
            str(entry.get("bucket") or "") == str(config.get("bucket") or "")
            and normalize_s3_prefix(entry.get("prefix")) == normalize_s3_prefix(config.get("prefix"))
            and str(entry.get("endpoint_url") or "").rstrip("/") == str(config.get("endpoint_url") or "").rstrip("/")
        )
    path = str(entry.get("path") or "").rstrip("/")
    return bool(path) and not is_s3_repository(repository) and path == str(repository.get("path") or "").rstrip("/")


def definition_repository_ids(
    document: dict[str, Any], repository: dict[str, Any], written_under: set[str]
) -> dict[str, str]:
    """The IDs job definitions and manifests give repositories, mapped to those this catalog has for the same place."""
    mapping = {old: str(repository["id"]) for old in written_under if old and old not in REPOSITORIES}
    for entry in document.get("repositories") or []:
        old = str(entry.get("id") or "") if isinstance(entry, dict) else ""
        if not old or old in REPOSITORIES:
            continue
        match = next((item for item in [repository, *catalog_records(REPOSITORIES)] if _same_place(entry, item)), None)
        if match is not None:
            mapping[old] = str(match["id"])
    return mapping


def defined_job(
    definition: dict[str, Any], repository_ids: dict[str, str], used_names: set[str], recovered: dict[str, Any]
) -> dict[str, Any]:
    """A job the catalog lacks, as the job definitions describe it, with its VMs, schedules, retention and GFS
    policy. It stays disabled, and its retention waits, until an admin enables it."""

    def mapped(value: Any) -> Any:
        return repository_ids.get(str(value or ""), value)

    job = {key: definition[key] for key in repository_catalog.JOB_FIELDS if key in definition}
    job["task_parameters"] = dict(definition.get("task_parameters") or {})
    if isinstance(definition.get("replication"), dict):
        job["replication"] = dict(definition["replication"])
    if job.get("repo_id"):
        job["repo_id"] = mapped(job["repo_id"])
        job["repo_name"] = (REPOSITORIES.get(str(job["repo_id"])) or {}).get("name") or job.get("repo_name")
    if isinstance(job.get("source_repository_ids"), list):
        job["source_repository_ids"] = [mapped(value) for value in job["source_repository_ids"]]
    job_id = str(definition.get("id") or "")
    was_enabled = bool(definition.get("enabled", True))
    now = utc_now()
    job.update(
        {
            "name": _unique_name(str(definition.get("name") or f"Recovered job {job_id[:8]}"), job_id, used_names),
            "description": "Recreated by a rebuild from the job definitions: complete its inventory, then enable it",
            "enabled": False,
            "status": "disabled",
            "next_incremental_run_at": None,
            "last_run_at": None,
            "last_session_id": None,
            "updated_at": now,
            "recovered": {
                **recovered,
                "source": SOURCE_DEFINITIONS,
                "confirmed": False,
                # The definitions carry the retention the job had, so enabling it needs none given again
                "retention_set": True,
                "was_enabled": was_enabled,
            },
        }
    )
    job.setdefault("created_at", now)
    return job


def defined_inventory(
    inventory_id: str,
    definition: dict[str, Any],
    manifests: list[dict[str, Any]],
    used_names: set[str],
    recovered: dict[str, Any],
) -> dict[str, Any]:
    """An inventory the catalog lacks, with the name, kind and address the job definitions give; its credentials are
    still to be given."""
    record = placeholder_inventory(inventory_id, manifests, set(), recovered)
    record["name"] = _unique_name(str(definition.get("name") or record["name"]), inventory_id, used_names)
    record["kind"] = definition.get("kind") or record["kind"]
    address = str(definition.get("address") or "")
    if address:
        # As an edit fills them, so that giving the credentials alone connects the inventory
        updates = {"address": address, **({"port": definition["port"]} if definition.get("port") else {})}
        try:
            record = apply_inventory_updates(record, updates)
        except ValueError:
            record["address"] = record["endpoint"] = address
    record["status_error"] = "Recreated by a rebuild from the job definitions: give its credentials with abr inventory edit"
    record["description"] = "Recreated from the job definitions"
    record["recovered"] = {**recovered, "source": SOURCE_DEFINITIONS}
    return record


def recovered_task(
    point: dict[str, Any], manifest: dict[str, Any] | None, session_label: str, recovered: dict[str, Any]
) -> dict[str, Any]:
    """The backup session of a recovered restore point, under its own ID, so session lists and reports show it."""
    origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
    manifest = manifest or {}
    created_at = str(point.get("created_at") or utc_now())
    message = f"Recovered from the manifest of session folder {session_label}"
    if recovered.get("session_id"):
        message += f" by rebuild session {recovered['session_id']}"
    parameters: dict[str, Any] = {
        "vm_name": point.get("vm_name"),
        "repository_id": point.get("repository_id"),
        "repository_name": point.get("repository_name"),
        "job_name": point.get("job_name"),
        "recovered": True,
    }
    if isinstance(point.get("copy_source"), dict):
        parameters["copy_job"] = True
    return {
        "id": str(origin.get("task_id") or ""),
        "job_id": point.get("job_id"),
        "task_type": "backup",
        "trigger": "recovered",
        "status": "completed",
        "hypervisor_id": point.get("inventory_id"),
        "resource_type": "virtual_machine",
        "resource_external_id": point.get("vm_id"),
        "parameters": parameters,
        "result": {
            "progress": 100,
            "point_id": point.get("id"),
            "recovered": True,
            "vm_name": point.get("vm_name"),
            "vm_external_id": point.get("vm_id"),
            "resolved_backup_type": point.get("execution_type"),
            "resolved_backup_reason": point.get("execution_reason"),
            "processed_bytes": manifest.get("processed_bytes"),
            "transferred_bytes": manifest.get("transferred_bytes"),
            "logical_bytes": manifest.get("logical_bytes"),
            "disk_count": (point.get("artifact") or {}).get("disk_count"),
            "session": (point.get("artifact") or {}).get("session"),
            "finished_at": created_at,
            "message": message,
        },
        "warnings": [str(item) for item in manifest.get("warnings") or [] if str(item or "").strip()],
        "recovered": dict(recovered),
        "logs": [{"time": utc_now(), "level": "info", "component": "catalog", "message": message}],
        "created_at": created_at,
        "started_at": created_at,
        "updated_at": created_at,
        "finished_at": created_at,
    }


def recreate_missing_records(
    points: list[tuple[dict[str, Any], dict[str, Any] | None]],
    repository: dict[str, Any],
    recovered: dict[str, Any],
    *,
    config: "ConfigCatalog | None" = None,
    definitions: "repository_catalog.Definitions | None" = None,
    written_under: set[str] | None = None,
    dry_run: bool = False,
    inventory_backups: InventoryBackups | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Bring back the inventories and jobs the points refer to and the catalog lacks: from the configuration backup
    when it holds them, else from the job definitions of the repository, else as placeholders from the points'
    manifests and the envelopes of the inventory backups. Answers what came back."""
    by_job: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_inventory: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point, manifest in points:
        manifest = manifest or {}
        if point.get("job_id"):
            by_job[str(point["job_id"])].append(manifest)
        if point.get("inventory_id"):
            by_inventory[str(point["inventory_id"])].append(manifest)
    inventories: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    used_inventory_names = {str(record.get("name") or "").lower() for record in catalog_records(HYPERVISORS)}
    for inventory_id, manifests in sorted(by_inventory.items()):
        if inventory_id in HYPERVISORS:
            continue
        record = config.inventory(inventory_id) if config else None
        defined = definitions.inventory(inventory_id) if record is None and definitions else None
        if record is not None:
            record = {**record, "recovered": {**recovered, "source": SOURCE_CONFIG_BACKUP}}
            used_inventory_names.add(str(record.get("name") or "").lower())
        elif defined is not None:
            record = defined_inventory(inventory_id, defined, manifests, used_inventory_names, recovered)
        else:
            found = inventory_backups.envelope(inventory_id) if inventory_backups else None
            record = placeholder_inventory(inventory_id, manifests, used_inventory_names, recovered, found)
        if not dry_run:
            persist_hypervisor(record)
        inventories.append(record)
    used_job_names = {str(record.get("name") or "").lower() for record in catalog_records(JOBS)}
    for job_id, manifests in sorted(by_job.items()):
        if job_id in JOBS:
            continue
        record = config.job(job_id, repository) if config else None
        found = definitions.job(job_id) if record is None and definitions else None
        if found is not None:
            definition, document = found
            repository_ids = definition_repository_ids(document, repository, written_under or set())
            record = defined_job(definition, repository_ids, used_job_names, recovered)
        elif record is not None:
            was_enabled = bool(record.get("enabled", True))
            record = {
                **record,
                "enabled": False,
                "status": "disabled",
                "next_incremental_run_at": None,
                "recovered": {
                    **recovered,
                    "source": SOURCE_CONFIG_BACKUP,
                    "confirmed": True,
                    "was_enabled": was_enabled,
                },
            }
            used_job_names.add(str(record.get("name") or "").lower())
        else:
            record = placeholder_job(job_id, manifests, repository, used_job_names, recovered)
        if not dry_run:
            persist_job(record)
        jobs.append(record)
    return {"inventories": inventories, "jobs": jobs}


# ---- the configuration backup ----------------------------------------------------------------------------------------


class ConfigCatalog:
    """What a configuration backup of the repository holds, decrypted, for the rebuild to take from."""

    def __init__(self, summary: dict[str, Any], catalog: dict[str, Any], repository: dict[str, Any]) -> None:
        self.summary = summary
        self.catalog = catalog
        self.server_id = str(summary.get("server_id") or "")
        repository_id = str(repository.get("id") or "")
        # The IDs this repository had on the server that wrote the backup
        self.repository_ids = {repository_id}
        for record in (catalog.get("repositories") or {}).values():
            if isinstance(record, dict) and (
                str(record.get("id") or "") == repository_id or config_backups._same_location(record, repository)
            ):
                self.repository_ids.add(str(record.get("id") or ""))
        self.repository_ids.discard("")
        self.points_by_task: dict[str, dict[str, Any]] = {}
        for record in (catalog.get("backups") or {}).values():
            if not isinstance(record, dict) or str(record.get("repository_id") or "") not in self.repository_ids:
                continue
            origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
            task_id = str(origin.get("task_id") or "")
            if task_id:
                self.points_by_task[task_id] = record

    def map_repository(self, value: Any, repository: dict[str, Any]) -> Any:
        return repository["id"] if str(value or "") in self.repository_ids else value

    def inventory(self, inventory_id: str) -> dict[str, Any] | None:
        record = (self.catalog.get("hypervisors") or {}).get(inventory_id)
        return dict(record) if isinstance(record, dict) else None

    def job(self, job_id: str, repository: dict[str, Any]) -> dict[str, Any] | None:
        record = (self.catalog.get("jobs") or {}).get(job_id)
        if not isinstance(record, dict):
            return None
        job = dict(record)
        for key in ("repo_id",):
            if key in job:
                job[key] = self.map_repository(job[key], repository)
        for key in ("repository_ids", "source_repository_ids", "target_repository_ids"):
            if isinstance(job.get(key), list):
                job[key] = [self.map_repository(value, repository) for value in job[key]]
        if str(job.get("repo_id") or "") == repository["id"]:
            job["repo_name"] = repository.get("name")
        return job

    def task(self, task_id: str) -> dict[str, Any] | None:
        record = (self.catalog.get("tasks") or {}).get(task_id)
        return dict(record) if isinstance(record, dict) else None

    def point(self, session: FoundSession, repository: dict[str, Any]) -> dict[str, Any] | None:
        """The restore point the backup recorded for a session folder, moved to where the folder is found now."""
        record = self.points_by_task.get(session.leaf)
        if record is None:
            return None
        point = dict(record)
        point["repository_id"] = repository["id"]
        point["repository_name"] = repository.get("name")
        point["repository_type"] = repository.get("type")
        chain_id = str(point.get("chain_id") or "")
        parts = chain_id.split("::")
        if len(parts) == 4 and parts[3] in self.repository_ids:
            point["chain_id"] = "::".join([*parts[:3], repository["id"]])
        s3 = is_s3_repository(repository)
        artifact = dict(point.get("artifact") if isinstance(point.get("artifact"), dict) else {})
        relative = session_manifests.relative_session(repository, session.abr_path)
        artifact["session"] = relative or artifact.get("session")
        artifact["backup_root"] = "" if s3 else session.abr_path
        if artifact.get("manifest_path"):
            # The absolute path of a manifest.json on the server that wrote it; the folder holds its own
            legacy = Path(session.abr_path) / session_manifests.LEGACY_MANIFEST_FILE
            artifact["manifest_path"] = str(legacy) if not s3 and not session.has_manifest_object else ""
        artifact["disks"] = [
            (
                {**disk, "abr_path": session.abr_path, "repository_id": repository["id"]}
                if isinstance(disk, dict) and disk.get("abr_path") and disk.get("abr_backup_name")
                else disk
            )
            for disk in artifact.get("disks") or []
        ]
        point["artifact"] = artifact
        placements = []
        for placement in point.get("placements") or []:
            if not isinstance(placement, dict):
                continue
            moved = dict(placement)
            if str(moved.get("repository_id") or "") in self.repository_ids:
                moved.update(
                    {
                        "repository_id": repository["id"],
                        "repository_name": repository.get("name"),
                        "repository_type": repository.get("type"),
                        "backup_root": artifact["backup_root"],
                        "manifest_path": artifact.get("manifest_path") or "",
                    }
                )
            placements.append(moved)
        point["placements"] = placements
        place_details(point, repository)
        # The lock state belongs to the session as the old server left it; the lock pass checks it again
        point.pop("session_lock", None)
        return point


def open_config_backup(
    repository: dict[str, Any], password: str, which: str = "current", *, from_server: str = ""
) -> ConfigCatalog:
    """Decrypt a configuration backup of a repository for the rebuild."""
    from python.srv.services.engine import system_info

    copy = config_backups.choose_config_backup(repository, which, from_server=from_server)
    envelope = config_backup_copies.read_copy(repository, copy)
    label = f"configuration backup {copy.name}"
    try:
        archive = base64.b64decode(envelope["archive_base64"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise api_error(
            422, "invalid_config_backup", f"The {label} holds no valid archive"
        ) from exc
    try:
        payload = decrypt_payload(archive, password)
    except WrongPasswordError as exc:
        raise api_error(
            422, "wrong_password", f"The password does not open the {label}: {exc}"
        ) from exc
    except ArchiveError as exc:
        raise api_error(422, "invalid_config_backup", str(exc)) from exc
    manifest = payload.get("manifest") if isinstance(payload, dict) else None
    catalog = payload.get("catalog") if isinstance(payload, dict) else None
    if not isinstance(manifest, dict) or not isinstance(catalog, dict):
        raise api_error(422, "invalid_config_backup", f"The {label} holds no catalog")
    if manifest.get("format_version") != system_info.CATALOG_SNAPSHOT_FORMAT_VERSION:
        raise api_error(
            422,
            "incompatible_export",
            f"The {label} has format {manifest.get('format_version')!r}, which this server does "
            "not read",
        )
    server = payload.get("server") if isinstance(payload.get("server"), dict) else {}
    config_backup_copies.ensure_written_by(copy, server.get("server_id"))
    marked = which if which in (config_backup_copies.CURRENT, config_backup_copies.PREVIOUS) else None
    return ConfigCatalog(config_backup_copies.summary(repository, copy, envelope, marked), catalog, repository)


# ---- the rebuild ---------------------------------------------------------------------------------------------------


@dataclass
class _Registered:
    point: dict[str, Any]
    manifest: dict[str, Any] | None
    session: FoundSession
    source: str
    task: dict[str, Any] | None = None


def _known_points(repository: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """The restore points the catalog holds in the repository, by session folder and by task ID."""
    from python.srv.services.engine import point_records

    by_session: dict[str, dict[str, Any]] = {}
    by_task: dict[str, dict[str, Any]] = {}
    for point in point_records.normalized_backup_points():
        if str(point.get("repository_id") or "") != str(repository.get("id") or ""):
            continue
        relative = session_manifests.point_session(point)
        if relative:
            by_session[relative] = point
        origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
        task_id = str(origin.get("task_id") or "")
        if task_id:
            by_task[task_id] = point
    return by_session, by_task


def _limit(items: list[Any]) -> list[Any]:
    return items[:REPORT_LIMIT]


class Rebuild:
    """One rebuild of one repository."""

    def __init__(
        self,
        repository: dict[str, Any],
        *,
        dry_run: bool = False,
        config: ConfigCatalog | None = None,
        adopt_server_id: str = "",
        accepted_server_ids: set[str] | None = None,
        session_id: str = "",
        progress: Callable[[int, str], None] | None = None,
    ) -> None:
        from python.srv.services import server_identity

        self.repository = repository
        self.dry_run = dry_run
        self.config = config
        self.session_id = session_id
        self.progress = progress or (lambda _percent, _message: None)
        self.own_server_id = server_identity.server_id()
        self.adopt_server_id = adopt_server_id
        self.accepted_server_ids = {self.own_server_id, adopt_server_id, *(accepted_server_ids or set())} - {""}
        self.recovered = {"by": "rebuild", "at": utc_now(), "repository_id": repository["id"]}
        if session_id:
            self.recovered["session_id"] = session_id
        self.report: dict[str, Any] = {
            "repository_id": repository["id"],
            "repository_name": repository.get("name"),
            "dry_run": dry_run,
            "session_id": session_id or None,
            "sessions_found": 0,
            "already_registered": 0,
            "classes": {"complete": 0, "partial": 0, "orphan": 0, "foreign": 0, "unreadable": 0},
            "registered": {"points": 0, "from_config_backup": 0, "from_manifests": 0, "missing": 0, "chain_broken": 0},
            "manifests_read": 0,
            "chains": 0,
            "point_ids": {"manifest": 0, "derived": 0, "new": 0},
            "jobs": [],
            "inventories": [],
            "sessions_recovered": 0,
            "encrypted_chains_without_keys": [],
            "fallback_links": [],
            "broken_links": [],
            "skipped": [],
            "server": {"own": self.own_server_id, "adopted": None, "foreign": {}},
            "written_under_repository_ids": [],
            "config_backup": None,
            "job_definitions": None,
            "inventory_backups": None,
            "repository_settings": [],
            "restore_point_states": {"gfs": 0, "recycle_bin": 0},
        }
        self.definition_names: dict[str, list[str]] = {}
        self.listed_metadata: list[str] = []

    # ---- steps ----

    def _list(self) -> dict[str, FoundSession]:
        from python.srv.services.engine import chain_import

        abr_path, label = chain_import._import_location(self.repository, "")
        self.abr_path = abr_path
        try:
            backups, metadata = list_repository_names(self.repository, abr_path, recursive=True)
        except StorageToolError as exc:
            raise api_error(
                502,
                "repository_unreadable",
                f"The sessions of repository {self.repository.get('name')} cannot be listed: {exc}",
                repository_id=self.repository["id"],
            ) from exc
        self.definition_names = repository_catalog.definitions_in_listing(metadata)
        self.listed_metadata = metadata
        sessions = found_sessions(abr_path, label, backups, metadata)
        if not is_s3_repository(self.repository):
            for session in sessions.values():
                session.without_data = {name for name in session.disk_names if _data_file_gone(session, name)}
                session.disk_names -= session.without_data
        return sessions

    def _fetch_manifests(
        self, wanted: list[FoundSession], found: list[FoundSession]
    ) -> dict[str, str | StorageToolError] | None:
        """The manifests read in one run of the tool, or None when the wanted ones are better read one by one."""
        asked = sum(1 for session in wanted if session.has_manifest_object)
        stored = sum(1 for session in found if session.has_manifest_object)
        if asked < 2 or asked < stored * BULK_READ_SHARE:
            return None
        return session_manifests.fetch_repository_manifests(
            self.repository,
            self.abr_path,
            on_progress=lambda percent: self.progress(10 + percent * 55 // 100, f"Read {percent}% of the manifests"),
        )

    def _locks_backups(self) -> bool:
        """Whether the points to register may be held under Object Lock. A dry run registers none."""
        return not self.dry_run and locks_backups(self.repository)

    def _backup_infos(self, sessions: list[FoundSession]) -> dict[str, dict[str, Any]]:
        """What info says of the disk backups, from one run of the tool, by name: the exact sizes of older sessions
        and until when S3 holds them. Empty when neither is needed or the tool cannot answer for all at once."""
        sizes = any(not exact_capacity_bytes(disk) for session in sessions for _name, disk in _disk_backups(session))
        if not sessions or not (sizes or self._locks_backups()) or not disk_tool_reads_recursively():
            return {}
        self.progress(70, "Reading the disk backups")
        try:
            return read_backup_info_tree(
                self.repository,
                self.abr_path,
                on_progress=lambda percent: self.progress(70 + percent // 50, f"Read {percent}% of the disk backups"),
            )
        except StorageToolError as exc:
            # The chains are then checked by the rounded sizes, and the points learn their locks when first asked
            logger.warning("Could not read the disk backups of repository %s: %s", self.repository.get("name"), exc)
            return {}

    def _note_object_locks(self, registered: list[_Registered], infos: dict[str, dict[str, Any]]) -> None:
        """Until when S3 holds each point's disk backups, so their removal waits as before the catalog was lost."""
        for item in registered:
            if item.source != SOURCE_MANIFEST:
                continue
            end = object_lock_end(item.session, infos)
            if end:
                item.point["immutability_expires_at"] = end

    def _skip(self, session: FoundSession, kind: str, reason: str) -> None:
        self.report["classes"][kind] += 1
        if len(self.report["skipped"]) < REPORT_LIMIT:
            self.report["skipped"].append({"session": session.label, "class": kind, "reason": reason})

    def _report_unused_config_backups(self) -> None:
        """Say that the repository holds configuration backups this rebuild could take from: those of this server or
        of one it accepts, and those of any server while this one holds no restore point."""
        found = catalog_folder.config_backups_in_listing(self.listed_metadata, datetime.now(timezone.utc))
        fresh = not any(True for _ in catalog_records(BACKUPS))
        usable = {server: copies for server, copies in found.items() if fresh or server in self.accepted_server_ids}
        if not usable:
            return
        servers = ", ".join(f"{len(copies)} of server {server}" for server, copies in usable.items())
        self.report["config_backup"] = {
            "used": False,
            "servers": {server: len(copies) for server, copies in usable.items()},
            "hint": (
                f"The repository holds configuration backups, {servers}: with the password of one an Administrator can "
                "take the points, jobs, inventories, keys and sessions it recorded from it instead of reading each "
                "manifest"
            ),
        }

    def _accepted(self, server_id: str) -> bool:
        return not server_id or server_id in self.accepted_server_ids

    def run(self) -> dict[str, Any]:
        started = time.monotonic()
        self.progress(2, f"Listing the sessions of repository {self.repository.get('name')}")
        sessions = self._list()
        self.report["sessions_found"] = len(sessions)
        if self.config is not None:
            self.report["config_backup"] = {**self.config.summary, "used": True, "points": 0}
        else:
            self._report_unused_config_backups()

        by_session, by_task = _known_points(self.repository)
        new: list[FoundSession] = []
        for relative, session in sorted(sessions.items()):
            if relative in by_session or session.leaf in by_task:
                self.report["already_registered"] += 1
                continue
            new.append(session)

        taken = set(BACKUPS)
        registered: list[_Registered] = []
        to_read: list[FoundSession] = []
        for session in new:
            point = self.config.point(session, self.repository) if self.config else None
            if point is None:
                to_read.append(session)
                continue
            if str(point.get("id") or "") in taken:
                to_read.append(session)
                continue
            taken.add(str(point["id"]))
            registered.append(
                _Registered(
                    point, None, session, SOURCE_CONFIG_BACKUP, self.config.task(session.leaf) if self.config else None
                )
            )

        self.progress(10, f"Reading the manifests of {len(to_read)} session(s)")
        read = [
            session
            for session in to_read
            if session.has_manifest_object or session.disk_names or session.without_data
        ]
        blobs = self._fetch_manifests(read, list(sessions.values()))
        start = 10 if blobs is None else 65
        read_manifests(
            self.repository,
            read,
            lambda done, total: self.progress(
                start + int((70 - start) * done / max(1, total)), f"Read {done} of {total} manifest(s)"
            ),
            blobs,
        )
        self.report["manifests_read"] = len(read)

        readable: list[FoundSession] = []
        written_under: set[str] = set()
        for session in to_read:
            if session.manifest is None:
                kind = "unreadable" if session.unreadable else "orphan"
                self._skip(session, kind, session.error or "the folder holds neither a manifest nor a disk backup")
                continue
            server_id = str(session.manifest.get("server_id") or "")
            if not self._accepted(server_id):
                self.report["server"]["foreign"][server_id] = self.report["server"]["foreign"].get(server_id, 0) + 1
                self._skip(session, "foreign", f"written by server {server_id}, not by this one")
                continue
            names = [
                str(disk.get("abr_backup_name") or "")
                for disk in session.manifest.get("disks") or []
                if isinstance(disk, dict)
            ]
            names = [name for name in names if name]
            if not names:
                self._skip(session, "orphan", "its manifest names no disk backup")
                continue
            written = str(session.manifest.get("repository_id") or "")
            if written:
                written_under.add(written)
            readable.append(session)
        self.report["written_under_repository_ids"] = sorted(written_under - {self.repository["id"]})

        infos = self._backup_infos(readable)
        fill_disk_sizes(readable, infos)
        self.progress(72, "Building the chains")
        self._register_from_manifests(readable, registered, taken)
        self._note_object_locks(registered, infos)
        for item in registered:
            if item.source == SOURCE_CONFIG_BACKUP:
                missing = self._missing_disks(item.point, item.session)
                if missing:
                    item.point["status"] = "missing"
                    self.report["classes"]["partial"] += 1
                else:
                    self.report["classes"]["complete"] += 1
        self._mark_broken(registered)

        # Whichever server wrote them: they give settings only to the jobs and points registered here, by their IDs,
        # and sessions of 26.11 name no server that could say whose definitions to read
        definitions = (
            repository_catalog.Definitions(self.repository, self.definition_names) if self.definition_names else None
        )
        if definitions is not None:
            self.progress(78, "Reading the job definitions")
            self._apply_point_states(registered, definitions)
        inventory_backups = InventoryBackups(self.repository, self.listed_metadata)
        records = recreate_missing_records(
            [(item.point, item.manifest) for item in registered],
            self.repository,
            self.recovered,
            config=self.config,
            definitions=definitions,
            written_under=written_under,
            dry_run=self.dry_run,
            inventory_backups=inventory_backups,
        )
        named = [record for record in records["inventories"] if (record.get("recovered") or {}).get("inventory_backup")]
        self.report["inventory_backups"] = {
            "inventories": len(inventory_backups.newest),
            "used": len(named),
            "problems": inventory_backups.problems[:REPORT_LIMIT],
        }
        if definitions is not None:
            newest = definitions.newest()
            self.report["repository_settings"] = self._settings_to_give_again(newest or {})
            self.report["job_definitions"] = {
                "used": newest is not None,
                "server_id": (newest or {}).get("server_id"),
                "created_at": (newest or {}).get("created_at"),
                "problems": definitions.problems,
            }
        self.report["inventories"] = [
            {
                "id": record["id"],
                "name": record.get("name"),
                "kind": record.get("kind"),
                "source": (record.get("recovered") or {}).get("source"),
                "inventory_backup": ((record.get("recovered") or {}).get("inventory_backup") or {}).get("name"),
            }
            for record in records["inventories"]
        ]
        self.report["jobs"] = [
            {
                "id": record["id"],
                "name": record.get("name"),
                "job_type": record.get("job_type"),
                "source": (record.get("recovered") or {}).get("source"),
                "enabled": False,
                "was_enabled": (record.get("recovered") or {}).get("was_enabled"),
            }
            for record in records["jobs"]
        ]
        self._fill_names(registered)
        self._count(registered)
        if not self.dry_run:
            self.progress(85, f"Registering {len(registered)} restore point(s)")
            self._persist(registered)
            # Older sessions among them get their manifest.abrm from the migration pass
            session_manifests.request_migration()
            if self.adopt_server_id and self.adopt_server_id != self.own_server_id and registered:
                from python.srv.services import server_identity

                server_identity.adopt_server_id({"server_id": self.adopt_server_id})
                self.report["server"]["adopted"] = self.adopt_server_id
        elif self.adopt_server_id and self.adopt_server_id != self.own_server_id:
            self.report["server"]["adopted"] = self.adopt_server_id
        self.report["seconds"] = round(time.monotonic() - started, 3)
        self.progress(100, self.summary())
        return self.report

    def _settings_to_give_again(self, document: dict[str, Any]) -> list[str]:
        """What the repository had on the server that wrote the definitions and lacks here: its host account and the
        protection of its share, which only an admin can give again."""
        name = self.repository.get("name")
        metadata = self.repository.get("metadata") if isinstance(self.repository.get("metadata"), dict) else {}
        entry = next(
            (
                item
                for item in document.get("repositories") or []
                if isinstance(item, dict)
                and (str(item.get("id") or "") == self.repository["id"] or _same_place(item, self.repository))
            ),
            {},
        )
        hints = []
        if entry.get("has_host_account") and not metadata.get("host_username"):
            hints.append(
                f'Repository {name} had a host account: give it again with abr repo edit --name "{name}" --host-user'
            )
        if entry.get("share_protected") and not metadata.get("share_protected"):
            hints.append(f'Repository {name} had a protected share: protect it with abr repo share protect on --name "{name}"')
        return hints

    def _apply_point_states(
        self, registered: list[_Registered], definitions: "repository_catalog.Definitions"
    ) -> None:
        """Give the points their GFS marks and recycle bin states, which no manifest carries, from the job
        definitions. A point the configuration backup brought back takes them only from newer definitions."""
        states = definitions.point_states()
        newest = definitions.newest() or {}
        config_is_older = self.config is not None and str(newest.get("created_at") or "") > str(
            self.config.summary.get("created_at") or ""
        )
        for item in registered:
            if item.source != SOURCE_MANIFEST and not config_is_older:
                continue
            point = item.point
            state = states.get(str((point.get("origin") or {}).get("task_id") or ""))
            if state is None:
                continue
            marks = [str(tier) for tier in state.get("gfs") or []]
            if marks:
                point["gfs_marks"] = {tier: tier in marks for tier in ("weekly", "monthly", "yearly")}
                point["gfs_protected"] = True
                self.report["restore_point_states"]["gfs"] += 1
            if state.get("deleted_at") and str(point.get("status") or "") != "deleted":
                grace = datetime.now(timezone.utc) + BIN_GRACE
                try:
                    purge = datetime.fromisoformat(str(state.get("purge_after") or "").replace("Z", "+00:00"))
                except ValueError:
                    purge = grace
                point.update(
                    {
                        "status_before_delete": point.get("status") or "available",
                        "status": "deleted",
                        "deleted_at": state.get("deleted_at"),
                        "purge_after": max(purge, grace).isoformat(),
                    }
                )
                self.report["restore_point_states"]["recycle_bin"] += 1

    def _missing_disks(self, point: dict[str, Any], session: FoundSession) -> list[str]:
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        names = [
            str(disk.get("abr_backup_name") or "") for disk in artifact.get("disks") or [] if isinstance(disk, dict)
        ]
        return [name for name in names if name and name not in session.disk_names]

    def _register_from_manifests(
        self, sessions: list[FoundSession], registered: list[_Registered], taken: set[str]
    ) -> None:
        from python.srv.services.engine import point_records

        repository_id = str(self.repository["id"])
        candidates = [
            point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == repository_id
        ] + [item.point for item in registered]
        manifests: dict[str, dict[str, Any]] = {}
        by_id = {str(point.get("id") or ""): point for point in candidates}
        by_session = {session_manifests.point_session(point): point for point in candidates}
        by_session.pop("", None)
        by_task = {str((point.get("origin") or {}).get("task_id") or ""): point for point in candidates}
        by_task.pop("", None)
        by_chain: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for point in candidates:
            by_chain[(str(point.get("job_id") or ""), str(point.get("vm_id") or ""))].append(point)

        ordered = sorted(sessions, key=lambda session: (session.created_at, session.relative))
        for session in ordered:
            manifest = session.manifest or {}
            point_id, how = recovered_point_id(manifest, repository_id, session.task_id, taken)
            self.report["point_ids"][how] += 1
            taken.add(point_id)
            parent = None
            if manifest_execution_type(manifest) == "Incremental":
                parent = self._parent(session, manifest, by_id, by_session, by_task, by_chain, manifests)
            missing = [name for name in self._manifest_disk_names(manifest) if name not in session.disk_names]
            point = point_from_manifest(
                manifest,
                repository=self.repository,
                session_abr_path=session.abr_path,
                point_id=point_id,
                task_id=session.task_id,
                parent=parent,
                legacy_path=session.legacy_path,
                recovered={**self.recovered, "source": SOURCE_MANIFEST, "point_id_from": how},
            )
            if missing:
                point["status"] = "missing"
                self.report["classes"]["partial"] += 1
                self._note_skipped_disks(session, missing)
            else:
                self.report["classes"]["complete"] += 1
            if manifest_execution_type(manifest) == "Incremental" and parent is None:
                point["status"] = point["status"] if point["status"] == "missing" else "chain_broken"
                point["segment_id"] = point["id"]
                named = str(manifest.get("parent_point_id") or "")
                if named:
                    point["missing_ancestor_id"] = named
            manifests[point_id] = manifest
            registered.append(_Registered(point, manifest, session, SOURCE_MANIFEST))
            by_id[point_id] = point
            relative = str((point.get("artifact") or {}).get("session") or "")
            if relative:
                by_session[relative] = point
            by_task[session.task_id] = point
            by_chain[(str(point.get("job_id") or ""), str(point.get("vm_id") or ""))].append(point)

    @staticmethod
    def _manifest_disk_names(manifest: dict[str, Any]) -> list[str]:
        names = [
            str(disk.get("abr_backup_name") or "") for disk in manifest.get("disks") or [] if isinstance(disk, dict)
        ]
        return [name for name in names if name]

    def _note_skipped_disks(self, session: FoundSession, missing: list[str]) -> None:
        if len(self.report["skipped"]) < REPORT_LIMIT:
            no_data = [name for name in missing if name in session.without_data]
            no_index = [name for name in missing if name not in session.without_data]
            reasons = [f"no index of disk backup(s) {', '.join(no_index)}"] if no_index else []
            reasons += [f"no data file of disk backup(s) {', '.join(no_data)}"] if no_data else []
            self.report["skipped"].append(
                {"session": session.label, "class": "partial", "reason": f"registered as missing: {'; '.join(reasons)}"}
            )

    def _parent(
        self,
        session: FoundSession,
        manifest: dict[str, Any],
        by_id: dict[str, dict[str, Any]],
        by_session: dict[str, dict[str, Any]],
        by_task: dict[str, dict[str, Any]],
        by_chain: dict[tuple[str, str], list[dict[str, Any]]],
        manifests: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """The restore point a session builds on, by what its manifest names, else the newest earlier session of
        its job and VM, each candidate checked disk by disk."""
        job_id = str(manifest.get("job_id") or "")
        vm_id = manifest_vm_id(manifest)
        created_at = session.created_at
        named: list[tuple[str, dict[str, Any]]] = []
        parent_id = str(manifest.get("parent_point_id") or "")
        if parent_id and parent_id in by_id:
            named.append(("parent_point_id", by_id[parent_id]))
        parent_session = str(manifest.get("parent_session") or "").strip("/")
        if parent_session and parent_session in by_session:
            named.append(("parent_session", by_session[parent_session]))
        leaf = PurePosixPath(parent_session).name if parent_session else legacy_parent_leaf(manifest)
        if leaf and leaf in by_task:
            named.append(("parent_session" if parent_session else "parent_manifest_path", by_task[leaf]))
        problems: list[str] = []
        for how, candidate in named:
            if str(candidate.get("vm_id") or "") != vm_id:
                problems.append(f"{how} names restore point {candidate.get('id')} of another VM")
                continue
            problem = link_problem(manifest, created_at, candidate, manifests.get(str(candidate.get("id") or "")))
            if problem is None:
                return candidate
            problems.append(problem)
        earlier = sorted(
            (
                point
                for point in by_chain.get((job_id, vm_id), [])
                if str(point.get("created_at") or "") < created_at and point.get("status") not in {"deleting"}
            ),
            key=lambda point: str(point.get("created_at") or ""),
            reverse=True,
        )
        for candidate in earlier:
            problem = link_problem(manifest, created_at, candidate, manifests.get(str(candidate.get("id") or "")))
            if problem is None:
                if len(self.report["fallback_links"]) < REPORT_LIMIT:
                    self.report["fallback_links"].append(
                        {
                            "session": session.label,
                            "parent_point_id": candidate.get("id"),
                            "reason": "; ".join(problems) or "the manifest names no parent this repository holds",
                        }
                    )
                return candidate
            problems.append(problem)
            break
        if len(self.report["broken_links"]) < REPORT_LIMIT:
            self.report["broken_links"].append(
                {
                    "session": session.label,
                    "reason": "; ".join(problems) or "no earlier session of its job and VM is in the repository",
                }
            )
        return None

    def _mark_broken(self, registered: list[_Registered]) -> None:
        """Incrementals on a restore point registered as missing or with a broken chain have a broken chain too."""
        by_id = {str(item.point["id"]): item.point for item in registered}
        for item in sorted(registered, key=lambda entry: str(entry.point.get("created_at") or "")):
            point = item.point
            if point.get("status") not in (None, "available"):
                continue
            parent_id = str(point.get("parent_point_id") or "")
            parent = by_id.get(parent_id) or BACKUPS.get(parent_id)
            if parent is None:
                continue
            if parent.get("status") == "missing":
                point["status"] = "chain_broken"
                point["missing_ancestor_id"] = parent_id
            elif parent.get("status") == "chain_broken":
                point["status"] = "chain_broken"
                point["missing_ancestor_id"] = parent.get("missing_ancestor_id") or parent_id

    def _fill_names(self, registered: list[_Registered]) -> None:
        """Points take the names of the jobs and inventories that came back with them."""
        for item in registered:
            point = item.point
            job = JOBS.get(str(point.get("job_id") or "")) or next(
                (record for record in self.report["jobs"] if record["id"] == point.get("job_id")), None
            )
            if job and job.get("name") and item.source == SOURCE_MANIFEST:
                point["job_name"] = job["name"]
                if isinstance(point.get("origin"), dict):
                    point["origin"]["job_name"] = job["name"]
            inventory = HYPERVISORS.get(str(point.get("inventory_id") or "")) or next(
                (record for record in self.report["inventories"] if record["id"] == point.get("inventory_id")), None
            )
            if inventory and inventory.get("name") and not point.get("inventory_name"):
                point["inventory_name"] = inventory["name"]

    def _count(self, registered: list[_Registered]) -> None:
        registered_counts = self.report["registered"]
        registered_counts["points"] = len(registered)
        registered_counts["from_config_backup"] = sum(1 for item in registered if item.source == SOURCE_CONFIG_BACKUP)
        registered_counts["from_manifests"] = sum(1 for item in registered if item.source == SOURCE_MANIFEST)
        registered_counts["missing"] = sum(1 for item in registered if item.point.get("status") == "missing")
        registered_counts["chain_broken"] = sum(1 for item in registered if item.point.get("status") == "chain_broken")
        if self.report["config_backup"] and self.config is not None:
            self.report["config_backup"]["points"] = registered_counts["from_config_backup"]
        chains = {str(item.point.get("chain_id") or "") for item in registered}
        self.report["chains"] = len(chains - {""})
        without_keys = sorted(
            {
                str(item.point.get("chain_id") or "")
                for item in registered
                if item.point.get("encryption_enabled") and not str(item.point.get("encryption_key") or "").strip()
            }
        )
        self.report["encrypted_chains_without_keys"] = _limit(without_keys)
        self.report["sessions_recovered"] = sum(
            1 for item in registered if str((item.point.get("origin") or {}).get("task_id") or "") not in TASKS
        )

    def _persist(self, registered: list[_Registered]) -> None:
        for item in sorted(registered, key=lambda entry: str(entry.point.get("created_at") or "")):
            point = item.point
            if item.manifest is not None:
                session_manifests.store_manifest(str(point["id"]), item.manifest)
            persist_backup(point)
            task_id = str((point.get("origin") or {}).get("task_id") or "")
            if task_id and task_id not in TASKS:
                task = item.task or recovered_task(point, item.manifest, item.session.label, self.recovered)
                if task.get("id"):
                    persist_task(task)
            session_lock.request_lock_pass_for(point)
        of_a_known_server = [item.point for item in registered if item.manifest is None or item.manifest.get("server_id")]
        catalog_events.points_restored({"backups": {str(point["id"]): point for point in of_a_known_server}})

    def summary(self) -> str:
        registered = self.report["registered"]
        classes = self.report["classes"]
        verb = "Would register" if self.dry_run else "Registered"
        text = (
            f"{verb} {registered['points']} restore point(s) in {self.report['chains']} chain(s) from "
            f"{self.report['sessions_found']} session folder(s) of repository {self.repository.get('name')}: "
            f"{registered['from_config_backup']} from the configuration backup, {registered['from_manifests']} from "
            f"their manifests; {self.report['already_registered']} already registered, {classes['partial']} partial, "
            f"{classes['orphan']} orphan, {classes['foreign']} of another server, {classes['unreadable']} unreadable"
        )
        if self.report["jobs"]:
            text += (
                f"; {len(self.report['jobs'])} job(s) and {len(self.report['inventories'])} inventory(ies) recreated"
            )
        return text


# ---- requests ------------------------------------------------------------------------------------------------------


def _rebuild_session(repository: dict[str, Any], *, which: str | None) -> dict[str, Any]:
    from python.srv.services.engine import session_records

    task = {
        "id": str(uuid4()),
        "job_id": None,
        "task_type": TASK_TYPE,
        "hypervisor_id": None,
        "resource_type": "repository",
        "resource_external_id": repository["id"],
        "status": "running",
        "parameters": {
            "repository_id": repository["id"],
            "repository_name": repository.get("name"),
            "config_backup": which,
        },
        "result": {"progress": 0},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    session_records._append_task_log(
        task, level="info", message=f"Started the rebuild of repository {repository.get('name')}", component="session"
    )
    persist_task(task)
    return task


def _progress_of(task_id: str) -> Callable[[int, str], None]:
    from python.srv.services.engine import session_records

    def report(percent: int, message: str) -> None:
        session_records._update_session_result(task_id, {"progress": percent, "message": message})

    return report


def _run_session(rebuild: Rebuild, task_id: str) -> dict[str, Any]:
    from python.srv.services.engine import session_records

    try:
        report = rebuild.run()
    except ApiError as exc:
        session_records._update_session_result(
            task_id, {"progress": 100, "message": exc.message, "finished_at": utc_now()}, status="failed"
        )
        raise
    except Exception as exc:
        logger.exception("The rebuild of repository %s failed", rebuild.repository.get("name"))
        session_records._update_session_result(
            task_id, {"progress": 100, "message": str(exc), "finished_at": utc_now()}, status="failed"
        )
        raise
    finally:
        with _RUNNING_LOCK:
            _RUNNING.discard(str(rebuild.repository["id"]))
    status = (
        "completed_with_warnings"
        if (
            report["classes"]["partial"]
            or report["classes"]["orphan"]
            or report["classes"]["unreadable"]
            or report["broken_links"]
        )
        else "completed"
    )
    session_records._update_session_result(
        task_id,
        {"progress": 100, "finished_at": utc_now(), "report": report, "message": rebuild.summary(), "log_entry": False},
        status=status,
    )
    return report


def rebuild_repository(
    repository: dict[str, Any],
    *,
    dry_run: bool = False,
    password: str | None = None,
    which: str = "current",
    from_server: str = "",
    adopt_server_id: str = "",
    wait: bool = True,
) -> dict[str, Any]:
    """Rebuild a repository's part of the catalog from its sessions, as a session of its own.

    A dry run answers what it would register and changes nothing. A configuration backup is used only with its
    password: the one which names, of the server from_server names, else of the server to adopt, else of this one. A
    server that holds no restore point yet may go on as the server that wrote the sessions: the one of the
    configuration backup, or the one named.
    """
    from python.srv.services import server_identity
    from python.srv.services.engine import point_storage

    point_storage._ensure_share_mounted(repository)
    which = config_backup_copies.checked_choice(which)
    adopt_server_id = str(adopt_server_id or "").strip()
    config = (
        open_config_backup(repository, password, which, from_server=from_server or adopt_server_id)
        if password
        else None
    )
    own = server_identity.server_id()
    fresh = not any(True for _ in catalog_records(BACKUPS))
    if adopt_server_id and adopt_server_id != own and not fresh:
        raise api_error(
            409,
            "server_has_points",
            f"This server holds restore points already, so it keeps its server ID {own} and does not go on as server "
            f"{adopt_server_id}; abr backup import takes the sessions of another server",
            server_id=own,
        )
    accepted: set[str] = set()
    if config is not None and config.server_id and config.server_id != own:
        # The sessions of the server that wrote the configuration backup are taken with it, and a server without
        # restore points of its own goes on as that server, as an import of the backup makes it
        accepted.add(config.server_id)
        if fresh and not adopt_server_id:
            adopt_server_id = config.server_id
    with _RUNNING_LOCK:
        if str(repository["id"]) in _RUNNING:
            raise api_error(
                409,
                "rebuild_running",
                f"A rebuild of repository {repository.get('name')} is running already",
                repository_id=repository["id"],
            )
        _RUNNING.add(str(repository["id"]))
    try:
        if dry_run:
            return Rebuild(
                repository, dry_run=True, config=config, adopt_server_id=adopt_server_id, accepted_server_ids=accepted
            ).run()
        task = _rebuild_session(repository, which=str(config.summary["name"]) if config else None)
    except BaseException:
        with _RUNNING_LOCK:
            _RUNNING.discard(str(repository["id"]))
        raise
    finally:
        if dry_run:
            with _RUNNING_LOCK:
                _RUNNING.discard(str(repository["id"]))
    rebuild = Rebuild(
        repository,
        config=config,
        adopt_server_id=adopt_server_id,
        accepted_server_ids=accepted,
        session_id=str(task["id"]),
        progress=_progress_of(str(task["id"])),
    )
    if wait:
        return _run_session(rebuild, str(task["id"]))
    threading.Thread(
        target=_run_session, args=(rebuild, str(task["id"])), name=f"rebuild-{task['id']}", daemon=True
    ).start()
    return {
        "repository_id": repository["id"],
        "repository_name": repository.get("name"),
        "session_id": task["id"],
        "dry_run": False,
        "result": "running",
    }


def rebuild_request(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services.engine import repository_records

    payload = payload if isinstance(payload, dict) else {}
    repository = repository_records.stored_repository(record_id=record_id)
    which = config_backup_copies.checked_choice(payload.get("config_backup"))
    password = payload.get("config_backup_password")
    if password is not None and (not isinstance(password, str) or not password):
        raise api_error(
            422, "invalid_argument", "config_backup_password must be the password of the configuration backup"
        )
    return rebuild_repository(
        repository,
        dry_run=bool(payload.get("dry_run")),
        password=password or None,
        which=which,
        from_server=str(payload.get("from_server") or ""),
        adopt_server_id=str(payload.get("adopt_server_id") or ""),
        wait=bool(payload.get("wait", True)),
    )
