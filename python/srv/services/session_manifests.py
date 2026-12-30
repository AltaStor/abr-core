# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The manifests of backup sessions.

Each session's manifest is written into its session folder of the repository as the metadata object manifest.abrm,
through the disk tool alone, and a copy is kept in the catalog database under the restore point's ID. Backups,
copies, synthetic fulls and the other work of a running server read that copy. Restore and recovery read the
repository: manifest.abrm first, and the session's manifest.json, written by 26.11 and earlier, only when the tool
reports that there is no manifest.abrm. A manifest.abrm that cannot be read is an error, never answered with
manifest.json; a restore takes the catalog's copy instead of a damaged or changed one, and the verifies write it
back from that copy.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from uuid import uuid4

from pymongo.errors import PyMongoError

from python.srv.core.disk_sizes import exact_capacity_bytes
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    JOBS,
    REPOSITORIES,
    catalog_records,
    get_database,
)
from python.srv.core.storage_tool import (
    INDEX_DIGEST_KEY,
    INDEX_DIGEST_POINT_KEY,
    MANIFEST_BACKUP_NAME,
    MetadataNotFound,
    StorageToolError,
    apply_repository_immutability,
    build_s3_location,
    disk_tool_lists_metadata,
    disk_tool_reads_recursively,
    disk_tool_takes_index_digests,
    extract_s3_config,
    is_abr_repository,
    is_s3_repository,
    list_disk_tool_backups,
    list_repository_names,
    load_metadata,
    load_metadata_tree,
    normalize_s3_prefix,
    read_only_now,
    read_storage_backup_info,
    refused_index_digest,
    retention_till_text,
    save_metadata,
)
from python.srv.core.utils import utc_now

logger = logging.getLogger(__name__)

MANIFEST_FORMAT_VERSION = 2
LEGACY_MANIFEST_FILE = "manifest.json"
MANIFEST_SAVE_TRIES = 3
MANIFESTS_COLLECTION = "manifests"

# Keys that hold absolute paths of manifest.json on the server that wrote a format 1 manifest
LEGACY_PATH_KEYS = ("manifest_path", "parent_manifest_path")
DISK_FINGERPRINT_KEY = "index_sha256"
INDEX_HEADER_BYTES = 4096
INDEX_SIGNATURE = b"abrindex"
INDEX_READ_TRIES = 3
INDEX_READ_PAUSE_SECONDS = 1.5
# How many indexes of a chain are read at once to compare them, and how long the tool may take for one in S3
INDEX_CHECK_CONCURRENCY = 8
INDEX_CHECK_TIMEOUT_SECONDS = 60
EMPTY_INDEX_FINGERPRINT = hashlib.sha256(bytes(INDEX_HEADER_BYTES)).hexdigest()

# The manifests of a server without a catalog database, as in tests
_MEMORY: dict[str, dict[str, Any]] = {}
_MEMORY_LOCK = threading.Lock()


class ManifestNotFound(Exception):
    """Neither the repository nor the catalog holds the manifest of a session."""


class ManifestUnreadable(Exception):
    """The manifest of a session is there but cannot be read or is not a JSON object."""


class ManifestDamaged(ManifestUnreadable):
    pass


# ---- the catalog's copy ------------------------------------------------------------------------------------------


def store_manifest(point_id: str, manifest: dict[str, Any]) -> None:
    """Keep the manifest of a restore point in the catalog database."""
    if not point_id:
        return
    document = {"id": point_id, "manifest": manifest, "stored_at": utc_now()}
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            _MEMORY[point_id] = document
        return
    db.upsert(MANIFESTS_COLLECTION, "id", document)


def stored_manifest(point_id: str) -> dict[str, Any] | None:
    """The catalog's copy of a restore point's manifest, or None when it has none."""
    if not point_id:
        return None
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            document = _MEMORY.get(point_id)
    else:
        try:
            document = db.get(MANIFESTS_COLLECTION, "id", point_id)
        except PyMongoError:
            logger.warning("Could not read the manifest of restore point %s from the catalog", point_id, exc_info=True)
            return None
    manifest = (document or {}).get("manifest")
    return dict(manifest) if isinstance(manifest, dict) else None


def drop_manifest(point_id: str) -> None:
    """Forget the catalog's copy of a restore point's manifest, when the point goes."""
    if not point_id:
        return
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            _MEMORY.pop(point_id, None)
        return
    try:
        db.delete(MANIFESTS_COLLECTION, "id", point_id)
    except PyMongoError:
        logger.warning("Could not drop the manifest of restore point %s from the catalog", point_id, exc_info=True)


def all_stored_manifests() -> dict[str, dict[str, Any]]:
    """Every manifest the catalog keeps, by restore point ID, for a catalog export."""
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            documents = list(_MEMORY.values())
    else:
        documents = db.find(MANIFESTS_COLLECTION, {})
    return {
        str(document["id"]): dict(document["manifest"])
        for document in documents
        if document.get("id") and isinstance(document.get("manifest"), dict)
    }


def restore_stored_manifests(manifests: dict[str, Any]) -> int:
    """Take the manifests of a catalog import into the catalog."""
    restored = 0
    for point_id, manifest in (manifests or {}).items():
        if isinstance(manifest, dict) and point_id:
            store_manifest(str(point_id), manifest)
            restored += 1
    return restored


def forget_manifests_without_points(stored_before: str) -> int:
    """Drop the manifests stored before a moment whose restore point is not in the catalog, such as those of a
    session that failed after its manifest was written. A newer one may belong to a session still being recorded."""
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            stale = [
                point_id
                for point_id, document in _MEMORY.items()
                if point_id not in BACKUPS and str(document.get("stored_at") or "") < stored_before
            ]
            for point_id in stale:
                _MEMORY.pop(point_id, None)
        return len(stale)
    stored = db.find_ids(MANIFESTS_COLLECTION, {"stored_at": {"$lt": stored_before}})
    stale = [point_id for point_id in stored if point_id not in BACKUPS]
    for point_id in stale:
        drop_manifest(point_id)
    return len(stale)


# ---- where a session lies ----------------------------------------------------------------------------------------


def relative_session(repository: dict[str, Any] | None, abr_path: Any) -> str:
    """The session folder abr_path of the disk tool, relative to the repository, with '/' between folders.

    Empty when abr_path does not lie in the repository.
    """
    location = str(abr_path or "").strip()
    if not isinstance(repository, dict) or not location:
        return ""
    if is_s3_repository(repository):
        prefix = normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
        folder = normalize_s3_prefix(location)
        if not prefix:
            return folder
        return folder[len(prefix) + 1 :] if folder.startswith(f"{prefix}/") else ""
    root = str(repository.get("path") or "").strip()
    if not root:
        return ""
    try:
        return PurePosixPath(Path(location).relative_to(Path(root))).as_posix().strip(".").strip("/")
    except ValueError:
        return ""


def storage_session(repository: dict[str, Any], session: str) -> str:
    """The folder abr_path the disk tool takes for a session folder given relative to the repository."""
    relative = str(session or "").strip().strip("/")
    if is_s3_repository(repository):
        prefix = normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
        return "/".join(part for part in (prefix, relative) if part)
    root = str(repository.get("path") or "").rstrip("/")
    return f"{root}/{relative}" if relative else root


def point_storage_folder(point: dict[str, Any], repository: dict[str, Any] | None = None) -> str:
    """The session folder of a restore point as the disk tool takes it: a folder for a file repository, a key prefix
    under the bucket for S3.

    A file repository's point records its session folder, also when it was imported from a folder another server
    wrote, whose manifest names other folders. An S3 point records the key prefix of its disks.
    """
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    disk_folder = next(
        (
            str(disk["abr_path"]).strip()
            for disk in artifact.get("disks") or []
            if isinstance(disk, dict) and str(disk.get("abr_path") or "").strip()
        ),
        "",
    )
    s3 = is_s3_repository(repository) if repository is not None else str(point.get("repository_type") or "") == "s3"
    if s3:
        session = str(artifact.get("session") or "").strip()
        if disk_folder or repository is None:
            return disk_folder
        return storage_session(repository, session) if session else ""
    session = str(artifact.get("session") or "").strip()
    if session and repository is not None:
        # Where the session lies in the repository now, also after the repository moved
        return storage_session(repository, session)
    backup_root = str(artifact.get("backup_root") or "").strip()
    if backup_root:
        return backup_root
    manifest_path = str(artifact.get("manifest_path") or "").strip()
    if manifest_path:
        return str(Path(manifest_path).parent)
    return disk_folder


def point_repository(point: dict[str, Any]) -> dict[str, Any] | None:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    return repository if isinstance(repository, dict) else None


def point_session(point: dict[str, Any]) -> str:
    """A restore point's session folder relative to its repository."""
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    recorded = str(artifact.get("session") or "").strip()
    if recorded:
        return recorded
    repository = point_repository(point)
    return relative_session(repository, point_storage_folder(point, repository))


# ---- what a manifest carries -------------------------------------------------------------------------------------


def new_point_id(task: dict[str, Any]) -> str:
    """The ID the restore point of a session gets, chosen when its manifest is written so the manifest names it."""
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    chosen = str(result.get("point_id") or "")
    return chosen if chosen and chosen not in BACKUPS else str(uuid4())


def _job_type(job: dict[str, Any] | None) -> str:
    if not isinstance(job, dict):
        return ""
    return str(job.get("job_type") or "backup")


def complete_manifest(
    manifest: dict[str, Any],
    *,
    task: dict[str, Any],
    repository: dict[str, Any],
    abr_path: str,
    point_id: str,
    parent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The manifest of a new session in format 2, with all a restore from the repository alone needs.

    It names its restore point, session, job, inventory, repository and server, and its parent by restore point
    and by session folder relative to the repository, instead of the absolute manifest.json paths of format 1.
    The encryption key is never in it, only its number among the job's keys.
    """
    from python.srv.core.mongo_db_wrapper import HYPERVISORS
    from python.srv.services import server_identity

    job_id = str(task.get("job_id") or manifest.get("job_id") or "")
    job = JOBS.get(job_id) if job_id else None
    hypervisor_id = str(task.get("hypervisor_id") or manifest.get("hypervisor_id") or "")
    hypervisor = HYPERVISORS.get(hypervisor_id) if hypervisor_id else None
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    completed = {key: value for key, value in manifest.items() if key not in LEGACY_PATH_KEYS}
    completed.update(
        {
            "format_version": MANIFEST_FORMAT_VERSION,
            "point_id": point_id,
            "task_id": str(task.get("id") or manifest.get("task_id") or ""),
            "session": relative_session(repository, abr_path),
            "job_id": job_id,
            "job_name": str((job or {}).get("name") or manifest.get("job_name") or ""),
            "job_type": _job_type(job) or str(manifest.get("job_type") or ""),
            "hypervisor_id": hypervisor_id,
            "inventory_id": hypervisor_id,
            "inventory_name": str((hypervisor or {}).get("name") or ""),
            "inventory_kind": str((hypervisor or {}).get("kind") or manifest.get("hypervisor_kind") or ""),
            "repository_id": str(repository.get("id") or ""),
            "repository_name": str(repository.get("name") or ""),
            "repository_type": str(repository.get("type") or manifest.get("repository_type") or ""),
            "server_id": server_identity.server_id(),
            "parent_point_id": str((parent or {}).get("id") or "") or None,
            "parent_session": point_session(parent) if parent else None,
            "encryption_key_id": parameters.get("encryption_key_id"),
            "chain_id": (
                f"backup::{job_id or '-'}::{manifest.get('vm_external_id') or task.get('resource_external_id') or '-'}"
                f"::{repository.get('id') or '-'}"
            ),
        }
    )
    if not completed.get("created_at"):
        completed["created_at"] = utc_now()
    return completed


def manifest_text(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True)


# ---- writing -----------------------------------------------------------------------------------------------------


def save_manifest(
    repository: dict[str, Any],
    abr_path: str,
    manifest: dict[str, Any],
    *,
    tool_path: Path | None = None,
    tries: int = MANIFEST_SAVE_TRIES,
    retention_days: int | None = None,
    retention_till: str | None = None,
) -> str | None:
    """Write a session's manifest into the repository as manifest.abrm, with the manifest on the tool's standard
    input, and put it under the repository's Object Lock retention.

    Answers None once it is stored, or the error of the last of its tries.
    """
    text = manifest_text(manifest)
    error: str | None = None
    for attempt in range(1, max(1, tries) + 1):
        try:
            save_metadata(repository, abr_path, MANIFEST_BACKUP_NAME, text, tool_path=tool_path)
        except StorageToolError as exc:
            error = str(exc)
            logger.warning(
                "Saving the manifest into %s failed (try %d of %d): %s", abr_path, attempt, tries, error
            )
            continue
        error = None
        break
    if error is not None:
        return error
    try:
        apply_repository_immutability(
            repository,
            abr_path,
            MANIFEST_BACKUP_NAME,
            retention_days=retention_days,
            retention_till=retention_till,
            timeout=120,
        )
    except StorageToolError as exc:
        logger.warning("Could not put the manifest in %s under Object Lock: %s", abr_path, exc)
    return None


def _index_header(folder: str, backup_name: str) -> bytes | None:
    path = Path(folder) / f"{backup_name}.abri"
    header = b""
    for attempt in range(INDEX_READ_TRIES):
        if attempt:
            time.sleep(INDEX_READ_PAUSE_SECONDS)
        try:
            os.stat(path)
            with open(path, "rb") as handle:
                header = handle.read(INDEX_HEADER_BYTES)
        except OSError:
            return None
        if len(header) == INDEX_HEADER_BYTES and header.startswith(INDEX_SIGNATURE):
            break
    return header if len(header) == INDEX_HEADER_BYTES else None


def disk_fingerprint(folder: str, backup_name: str) -> str | None:
    header = _index_header(folder, backup_name)
    return hashlib.sha256(header).hexdigest() if header else None


def _own_digest(manifest: dict[str, Any], disk: dict[str, Any]) -> dict[str, str]:
    """The index digest a session's tool reported for a disk, bound to the restore point the manifest is of."""
    point_id = str(manifest.get("point_id") or "")
    digest = str(disk.get(INDEX_DIGEST_KEY) or "")
    if not digest or not point_id or str(disk.get(INDEX_DIGEST_POINT_KEY) or point_id) != point_id:
        return {}
    return {INDEX_DIGEST_KEY: digest, INDEX_DIGEST_POINT_KEY: point_id}


def _with_fingerprint(
    repository: dict[str, Any], abr_path: str, disk: dict[str, Any], digest: dict[str, str]
) -> dict[str, Any]:
    left_out = {DISK_FINGERPRINT_KEY, INDEX_DIGEST_KEY, INDEX_DIGEST_POINT_KEY}
    disk = {**{key: value for key, value in disk.items() if key not in left_out}, **digest}
    name = str(disk.get("abr_backup_name") or "").strip()
    folder = str(disk.get("abr_path") or abr_path or "").strip()
    if not name or is_s3_repository(repository) or not Path(folder).is_absolute():
        return disk
    header = _index_header(folder, name)
    if header is None or not header.startswith(INDEX_SIGNATURE):
        logger.warning("Could not read the index of backup %s in %s, so its manifest records no fingerprint", name, folder)
        return disk
    return {**disk, DISK_FINGERPRINT_KEY: hashlib.sha256(header).hexdigest()}


def _record_disk_fingerprints(repository: dict[str, Any], abr_path: str, manifest: dict[str, Any]) -> None:
    if isinstance(manifest.get("disks"), list):
        manifest["disks"] = [
            _with_fingerprint(repository, abr_path, disk, _own_digest(manifest, disk)) if isinstance(disk, dict) else disk
            for disk in manifest["disks"]
        ]


# ---- the files of a restore point --------------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordedIndex:
    """What a manifest records of the index of a disk's backup: the digest of the whole index, which the tool that
    wrote it reported, and for a file repository the fingerprint of its header, all that v26.12 recorded."""

    digest: str = ""
    header: str = ""

    def __bool__(self) -> bool:
        return bool(self.digest or self.header)


def recorded_index_digest(manifest: dict[str, Any], disk: dict[str, Any]) -> str:
    """The digest a manifest records for the index of a disk's backup, or an empty string.

    One recorded for another restore point does not count: a server of v26.12 that merges or copies points takes
    the fields of their entries over into the new one.
    """
    point_id = str(manifest.get("point_id") or "")
    own = bool(point_id) and str(disk.get(INDEX_DIGEST_POINT_KEY) or "") == point_id
    return str(disk.get(INDEX_DIGEST_KEY) or "") if own else ""


def _recorded(manifest: dict[str, Any], disk: dict[str, Any]) -> RecordedIndex:
    header = str(disk.get(DISK_FINGERPRINT_KEY) or "")
    return RecordedIndex(
        digest=recorded_index_digest(manifest, disk), header="" if header == EMPTY_INDEX_FINGERPRINT else header
    )


def recorded_index(point: dict[str, Any], disk: dict[str, Any]) -> RecordedIndex:
    """What the catalog's manifest of a restore point records of the index of a disk's backup."""
    name = str(disk.get("abr_backup_name") or "").strip()
    manifest = (stored_manifest(str(point.get("id") or "")) or {}) if name else {}
    entry = next(
        (item for item in manifest.get("disks") or [] if isinstance(item, dict) and item.get("abr_backup_name") == name),
        {},
    )
    return _recorded(manifest, entry)


def _file_index_digest(folder: str, backup_name: str, expected: str) -> str | None:
    """The digest of an index file, or None when it cannot be read. One that is not the expected one is read again:
    an SMB client can hold pages of a file from before a Hyper-V host wrote it."""
    path = Path(folder) / f"{backup_name}.abri"
    found = None
    for attempt in range(INDEX_READ_TRIES):
        if attempt:
            time.sleep(INDEX_READ_PAUSE_SECONDS)
        try:
            os.stat(path)
            with open(path, "rb") as handle:
                found = hashlib.file_digest(handle, "sha256").hexdigest()
        except OSError:
            return None
        if found == expected:
            break
    return found


def _s3_index_digest(repository: dict[str, Any], folder: str, backup_name: str) -> str:
    """The digest of an index in S3 as the disk tool reads it. For an index the tool refuses to open, its error has the
    digest. An error without one says nothing about the index, and is raised."""
    try:
        info = read_storage_backup_info(repository, folder, backup_name, timeout=INDEX_CHECK_TIMEOUT_SECONDS)
    except StorageToolError as exc:
        refused = refused_index_digest(exc)
        if not refused:
            raise
        logger.info("The disk tool refuses the index of backup %s in %s: %s", backup_name, folder, exc)
        return refused
    return str(info.get(INDEX_DIGEST_KEY) or "")


def foreign_disk_files(repository: dict[str, Any], folder: str, backup_name: str, recorded: RecordedIndex) -> bool:
    """Whether the index of a stored backup is not the one its manifest records. An index that cannot be read, or of
    which nothing is recorded, is not called foreign; StorageToolError is raised when S3 does not answer for it."""
    if is_s3_repository(repository):
        if not recorded.digest or not disk_tool_takes_index_digests():
            return False
        found, expected = _s3_index_digest(repository, folder, backup_name), recorded.digest
    elif recorded.digest:
        found, expected = _file_index_digest(folder, backup_name, recorded.digest), recorded.digest
    elif recorded.header:
        found, expected = disk_fingerprint(folder, backup_name), recorded.header
    else:
        return False
    return bool(found) and found != expected


def _disk_label(disk: dict[str, Any], backup_name: str) -> str:
    return str(disk.get("disk_label") or disk.get("drive") or disk.get("slot") or backup_name)


def foreign_files_finding(
    repository: dict[str, Any], point: dict[str, Any], disk: dict[str, Any], folder: str
) -> dict[str, Any] | None:
    """What a verify finds of a disk whose files are not the ones its restore point wrote, or None."""
    name = str(disk.get("abr_backup_name") or "").strip()
    try:
        if not name or not foreign_disk_files(repository, folder, name, recorded_index(point, disk)):
            return None
    except StorageToolError as exc:
        # The verify that follows reads the same index, and says what is wrong with it
        logger.info("Could not compare the index of backup %s in %s: %s", name, folder, exc)
        return None
    message = foreign_files_message(repository, _disk_label(disk, name), folder, name, str(point.get("id") or ""))
    return {"status": "corrupt", "message": message, "foreign_files": True}


def foreign_chain_files(points: list[dict[str, Any]]) -> list[str]:
    """The disks of these restore points whose files are not the ones the points wrote, each as a message.

    The indexes are read a few at a time. S3 that fails to answer for one is not asked for the rest: whatever reads
    the chain next reports it.
    """
    repository = point_repository(points[0]) if points else None
    if repository is None:
        return []
    wanted: list[tuple[str, dict[str, Any], str, str, RecordedIndex]] = []
    for current in points:
        point_id = str(current.get("id") or "")
        manifest = stored_manifest(point_id) or {}
        for disk in manifest.get("disks") or []:
            name = str(disk.get("abr_backup_name") or "").strip() if isinstance(disk, dict) else ""
            recorded = _recorded(manifest, disk) if name else RecordedIndex()
            if recorded:
                folder = relocated_disk_folder(manifest, current, str(disk.get("abr_path") or ""), repository)
                wanted.append((point_id, disk, folder, name, recorded))
    unanswered = threading.Event()

    def check(item: tuple[str, dict[str, Any], str, str, RecordedIndex]) -> str | None:
        point_id, disk, folder, name, recorded = item
        if unanswered.is_set():
            return None
        try:
            if foreign_disk_files(repository, folder, name, recorded):
                return foreign_files_message(repository, _disk_label(disk, name), folder, name, point_id)
        except StorageToolError as exc:
            unanswered.set()
            logger.warning("Could not compare the index of backup %s in %s: %s", name, folder, exc)
        return None

    if not wanted:
        return []
    with ThreadPoolExecutor(max_workers=min(INDEX_CHECK_CONCURRENCY, len(wanted))) as pool:
        return [message for message in pool.map(check, wanted) if message]


def foreign_restore_files(point: dict[str, Any]) -> list[str]:
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: dict[str, Any] | None = point
    while current is not None and str(current.get("id") or "") not in seen:
        seen.add(str(current.get("id") or ""))
        chain.append(current)
        parent_id = str(current.get("parent_point_id") or "")
        current = BACKUPS.get(parent_id) if parent_id else None
    return foreign_chain_files(chain)


def foreign_files_message(
    repository: dict[str, Any], disk_name: str, folder: str, backup_name: str, point_id: str
) -> str:
    where = folder
    if is_s3_repository(repository):
        where = build_s3_location(str(extract_s3_config(repository).get("bucket") or ""), folder)
    return (
        f"The backup files of disk {disk_name} ({backup_name}.abri and .abrd in {where}) are not the ones restore "
        f"point {point_id} wrote: their index differs from the one its manifest records, so it was changed, or they "
        "hold the data of another backup, for example of another full copied into this folder. Put the point's own "
        "files back and verify it again"
    )


def write_session_manifest(
    repository: dict[str, Any],
    abr_path: str,
    manifest: dict[str, Any],
    written: list[str],
    *,
    tool_path: Path | None = None,
    retention_days: int | None = None,
    retention_till: str | None = None,
) -> dict[str, Any]:
    """Store a new session's finished manifest in the repository and in the catalog.

    Answers what the session reports about it: manifest_pending with the reason when the repository did not take
    it, so the point is registered with the catalog's copy and the manifest is saved again later.
    """
    if not is_s3_repository(repository) and Path(abr_path).is_absolute() and not Path(abr_path).is_dir():
        # The disk backups written into the folder went with it: the session is lost, not merely without a manifest
        raise FileNotFoundError(
            errno.ENOENT, f"The session folder {abr_path} is gone, and the disk backups written into it with it", abr_path
        )
    point_id = str(manifest.get("point_id") or "")
    _record_disk_fingerprints(repository, abr_path, manifest)
    store_manifest(point_id, manifest)
    error = save_manifest(
        repository,
        abr_path,
        manifest,
        tool_path=tool_path,
        retention_days=retention_days,
        retention_till=retention_till,
    )
    if error is None:
        written.append(MANIFEST_BACKUP_NAME)
        return {}
    return {"manifest_pending": True, "manifest_error": error}


def pending_warning(state: dict[str, Any]) -> dict[str, str] | None:
    if not state.get("manifest_pending"):
        return None
    message = (
        f"The repository did not take the manifest of this session ({state.get('manifest_error')}); the server "
        "keeps it and saves it again with repo verify or repo rescan"
    )
    return {"code": "manifest_pending", "message": message}


def save_pending_manifests(repository: dict[str, Any]) -> dict[str, Any]:
    """Save the manifests the repository did not take when their sessions ended, from the catalog's copies."""
    from python.srv.core.mongo_db_wrapper import persist_backup

    saved: list[str] = []
    failed: list[dict[str, str]] = []
    if read_only_now(repository):
        return {"saved": saved, "failed": failed}
    for point in catalog_records(BACKUPS):
        if str(point.get("repository_id") or "") != str(repository.get("id") or "") or not point.get("manifest_pending"):
            continue
        point_id = str(point.get("id") or "")
        manifest = stored_manifest(point_id)
        abr_path = point_storage_folder(point, repository)
        if manifest is None or not abr_path:
            failed.append({"point_id": point_id, "message": "the catalog holds no manifest of this restore point"})
            continue
        error = save_manifest(repository, abr_path, manifest, tries=1)
        if error is not None:
            failed.append({"point_id": point_id, "message": error})
            continue
        updated = dict(point)
        updated.pop("manifest_pending", None)
        updated.pop("manifest_error", None)
        persist_backup(updated)
        saved.append(point_id)
    if saved:
        logger.info("Saved the manifests of %d restore point(s) into repository %s", len(saved), repository.get("name"))
    return {"saved": saved, "failed": failed}


# ---- sessions written by 26.11 and earlier -------------------------------------------------------------------------

# Set when restore points of older sessions may have come in, so the pass runs soon instead of the next day
MIGRATION_REQUESTED = threading.Event()


def request_migration() -> None:
    MIGRATION_REQUESTED.set()


def _to_migrate(repository: dict[str, Any]) -> list[dict[str, Any]]:
    """The restore points of a repository whose session may still lack manifest.abrm: those recorded with the
    manifest.json of an older server, until the pass has seen their manifest.abrm."""
    repository_id = str(repository.get("id") or "")
    wanted = []
    for point in catalog_records(BACKUPS):
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        if (
            str(point.get("repository_id") or "") == repository_id
            and str(artifact.get("manifest_path") or "").endswith(LEGACY_MANIFEST_FILE)
            and not artifact.get("manifest_object")
            and not point.get("manifest_pending")
            and str(point.get("status") or "") != "deleting"
        ):
            wanted.append(point)
    return wanted


def _note_migrated(point_id: str) -> None:
    from python.srv.core.mongo_db_wrapper import persist_backup

    with CATALOG_LOCK:
        current = BACKUPS.get(point_id)
        if isinstance(current, dict):
            artifact = current.get("artifact") if isinstance(current.get("artifact"), dict) else {}
            persist_backup({**current, "artifact": {**artifact, "manifest_object": True}})


def _sessions_with_manifests(repository: dict[str, Any]) -> set[str]:
    """The session folders of an S3 repository that hold manifest.abrm, from one listing."""
    prefix = normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
    _, metadata = list_repository_names(repository, prefix, recursive=True)
    return {name.rpartition("/")[0] for name in metadata if name.rpartition("/")[2] == MANIFEST_BACKUP_NAME}


def _hold_as_the_point(repository: dict[str, Any], abr_path: str, point: dict[str, Any]) -> None:
    """Hold a manifest added to a session as long as the session's disk backups are held."""
    expires = str(point.get("immutability_expires_at") or "").strip()
    if not expires or not is_s3_repository(repository):
        return
    try:
        moment = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        if moment > datetime.now(timezone.utc):
            apply_repository_immutability(
                repository, abr_path, MANIFEST_BACKUP_NAME, retention_till=retention_till_text(moment), timeout=120
            )
    except (ValueError, StorageToolError) as exc:
        logger.warning("Could not put the manifest in %s under Object Lock: %s", abr_path, exc)


def migrate_legacy_manifests(repository: dict[str, Any]) -> dict[str, Any]:
    """Store manifest.abrm for the sessions of a repository written by 26.11 and earlier, which have manifest.json
    alone. The disk tool reads that file and writes the object, and the file stays where it is.

    A session of an S3 repository whose bucket never took the manifest gets the copy the server kept of it.
    Answers the restore points saved and those that could not be, each with the reason.
    """
    from python.srv.services.share_mount import unmounted_share_message

    saved: list[str] = []
    failed: list[dict[str, str]] = []
    if read_only_now(repository):
        return {"saved": saved, "failed": failed}
    points = _to_migrate(repository)
    if not points or not disk_tool_lists_metadata() or unmounted_share_message(repository):
        return {"saved": saved, "failed": failed}
    s3 = is_s3_repository(repository)
    stored_sessions: set[str] = set()
    if s3:
        try:
            stored_sessions = _sessions_with_manifests(repository)
        except StorageToolError as exc:
            return {"saved": saved, "failed": [{"point_id": "", "session": "", "message": str(exc)}]}
    for point in points:
        point_id = str(point.get("id") or "")
        session = point_session(point)
        abr_path = point_storage_folder(point, repository)
        # A session outside the repository, as an import takes it, is another server's folder and is left alone
        if not session or not abr_path or (not s3 and not Path(abr_path).is_dir()):
            continue
        if session in stored_sessions if s3 else (Path(abr_path) / f"{MANIFEST_BACKUP_NAME}.abrm").is_file():
            _note_migrated(point_id)
            continue
        candidates = [] if s3 else [Path(abr_path) / LEGACY_MANIFEST_FILE]
        candidates.append(Path(_legacy_path(point)).expanduser())
        source = next((path for path in candidates if path.is_file()), None)
        manifest = stored_manifest(point_id) if source is None else None
        if source is None and manifest is None:
            failed.append(
                {"point_id": point_id, "session": session, "message": "no manifest.json of the session is left"}
            )
            continue
        try:
            save_metadata(
                repository,
                abr_path,
                MANIFEST_BACKUP_NAME,
                "" if source is not None else manifest_text(manifest),
                source=source,
            )
        except StorageToolError as exc:
            failed.append({"point_id": point_id, "session": session, "message": str(exc)})
            continue
        _hold_as_the_point(repository, abr_path, point)
        _note_migrated(point_id)
        saved.append(point_id)
    if saved:
        logger.info(
            "Stored manifest.abrm for %d older session(s) of repository %s", len(saved), repository.get("name")
        )
    if failed:
        logger.warning(
            "%d older session(s) of repository %s have no manifest.abrm yet, for example %s: %s",
            len(failed),
            repository.get("name"),
            failed[0]["session"],
            failed[0]["message"],
        )
    return {"saved": saved, "failed": failed}


def migrate_all_repositories() -> None:
    """The migration pass over every repository."""
    MIGRATION_REQUESTED.clear()
    for repository in catalog_records(REPOSITORIES):
        if not is_abr_repository(repository):
            continue
        try:
            migrate_legacy_manifests(dict(repository))
        except Exception:
            logger.exception("The migration of the older sessions of repository %s failed", repository.get("name"))


# ---- reading -----------------------------------------------------------------------------------------------------


def _parse(text: str, where: str) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ManifestDamaged(f"the manifest in {where} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ManifestDamaged(f"the manifest in {where} is not a JSON object")
    return payload


def _legacy_manifest(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ManifestNotFound(f"{path} is not there") from exc
    except UnicodeDecodeError as exc:
        raise ManifestDamaged(f"{path} cannot be read: {exc}") from exc
    except OSError as exc:
        raise ManifestUnreadable(f"{path} cannot be read: {exc}") from exc
    return _parse(text, str(path))


def fetch_repository_manifests(
    repository: dict[str, Any], abr_path: str, *, on_progress: Callable[[int], None] | None = None
) -> dict[str, str | StorageToolError] | None:
    """The manifest.abrm of every session folder under abr_path from one run of the tool, by folder relative to it.

    None when they have to be read one by one: with a tool that does not take meta_load --recursive, or when the run
    failed as a whole.
    """
    if not disk_tool_reads_recursively():
        return None
    try:
        return load_metadata_tree(repository, abr_path, MANIFEST_BACKUP_NAME, on_progress=on_progress)
    except StorageToolError as exc:
        logger.warning("Could not read the manifests under %s in one run, reading them one by one: %s", abr_path, exc)
        return None


def fetched_manifest(blobs: dict[str, str | StorageToolError] | None, folder: str) -> str | StorageToolError | None:
    """What fetch_repository_manifests() answered for one session folder, as load_repository_manifest() takes it.

    A folder it names no manifest for has no manifest.abrm.
    """
    if blobs is None:
        return None
    return blobs.get(folder, MetadataNotFound(f"no {MANIFEST_BACKUP_NAME}.abrm is stored in {folder or 'the folder'}"))


def load_repository_manifest(
    repository: dict[str, Any],
    abr_path: str,
    *,
    legacy_path: str = "",
    tool_path: Path | None = None,
    fetched: str | StorageToolError | None = None,
) -> dict[str, Any]:
    """A session's manifest as the repository holds it.

    manifest.abrm through the tool first. Only when the tool reports that there is none, the manifest.json of a
    session written by 26.11 or earlier: legacy_path, or the one in the session folder of a file repository. That
    file is read and never written. fetched is what the tool already answered for manifest.abrm, when it was read
    along with those of other sessions.
    """
    try:
        if isinstance(fetched, StorageToolError):
            raise fetched
        text = fetched
        if text is None:
            text = load_metadata(repository, abr_path, MANIFEST_BACKUP_NAME, tool_path=tool_path)
        return _parse(text, f"{abr_path}/{MANIFEST_BACKUP_NAME}.abrm")
    except MetadataNotFound:
        pass
    except StorageToolError as exc:
        raise ManifestUnreadable(f"the manifest in {abr_path} cannot be read: {exc}") from exc
    candidates = [legacy_path] if legacy_path else []
    if not is_s3_repository(repository) and abr_path:
        candidates.append(str(Path(abr_path) / LEGACY_MANIFEST_FILE))
    for candidate in dict.fromkeys(candidates):
        try:
            return _legacy_manifest(Path(candidate).expanduser())
        except ManifestNotFound:
            continue
    raise ManifestNotFound(f"no manifest is stored in {abr_path or 'the session folder'}")


def _legacy_path(point: dict[str, Any], placement: dict[str, Any] | None = None) -> str:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    return str((placement or {}).get("manifest_path") or artifact.get("manifest_path") or "").strip()


def _remember_recovered(point_id: str, manifest: dict[str, Any]) -> None:
    """Keep a manifest recovered from the repository in the catalog, so the next read does not go to it again, and
    give its restore point the details of it when the point has none yet.

    A server without a catalog database, as in tests, keeps only the manifests its sessions wrote.
    """
    if get_database() is not None:
        store_manifest(point_id, manifest)
    record = BACKUPS.get(point_id)
    if isinstance(record, dict) and not isinstance(record.get("details"), dict):
        from python.srv.core.mongo_db_wrapper import persist_backup
        from python.srv.services import point_details

        fields = point_details.record_fields(manifest)
        if fields:
            try:
                persist_backup({**record, **fields})
            except PyMongoError:
                logger.warning("Could not keep the details of restore point %s", point_id, exc_info=True)


def point_manifest(point: dict[str, Any]) -> dict[str, Any]:
    """The manifest of a restore point for the work of a running server: the catalog's copy.

    A point recorded before the catalog kept manifests, or after a catalog import without them, gets its copy from
    the repository once, as a recovery. Answers {} when neither has it.
    """
    point_id = str(point.get("id") or "")
    stored = stored_manifest(point_id)
    if stored is not None:
        return stored
    repository = point_repository(point)
    abr_path = point_storage_folder(point, repository) if repository else ""
    legacy = _legacy_path(point)
    if repository is None or not (abr_path or legacy):
        if legacy:
            try:
                manifest = _legacy_manifest(Path(legacy).expanduser())
            except (ManifestNotFound, ManifestUnreadable):
                return {}
            _remember_recovered(point_id, manifest)
            return manifest
        return {}
    try:
        manifest = load_repository_manifest(repository, abr_path, legacy_path=legacy)
    except (ManifestNotFound, ManifestUnreadable) as exc:
        logger.warning("The manifest of restore point %s is not available: %s", point_id, exc)
        return {}
    _remember_recovered(point_id, manifest)
    return manifest


def restore_manifest(
    point: dict[str, Any],
    *,
    placement: dict[str, Any] | None = None,
    repository: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The manifest of a restore point for a restore: from the repository it is restored from.

    The catalog's copy stands in when the repository holds no manifest of the session, as for S3 sessions of 26.11
    whose manifest the bucket never took, and is used for every restore from the point's own repository; the
    repository's is read then only to log that it is damaged or differs. Raises ManifestNotFound or ManifestUnreadable.
    """
    if repository is None and isinstance(placement, dict) and placement.get("repository_id"):
        repository = REPOSITORIES.get(str(placement["repository_id"]))
    repository = repository or point_repository(point)
    point_id = str(point.get("id") or "")
    legacy = _legacy_path(point, placement)
    if repository is not None:
        abr_path = point_storage_folder(point, repository)
        own = point_repository(point)
        kept = stored_manifest(point_id) if own is not None and own.get("id") == repository.get("id") else None
        try:
            held = load_repository_manifest(repository, abr_path, legacy_path=legacy)
        except ManifestNotFound:
            pass
        except ManifestDamaged as exc:
            if kept is None:
                raise
            logger.warning("The restore of %s uses the catalog's copy of its manifest: %s", point_id, exc)
            return kept
        else:
            if kept is not None and not _same_manifest(point, held, kept):
                logger.warning("The restore of %s uses the catalog's copy of its manifest: the repository's differs", point_id)
            return held if kept is None else kept
    elif legacy:
        try:
            return _legacy_manifest(Path(legacy).expanduser())
        except ManifestNotFound:
            pass
    stored = stored_manifest(point_id)
    if stored is not None:
        return stored
    raise ManifestNotFound(f"no manifest of restore point {point_id} is in its repository or in the catalog")


def manifest_findings(points: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for point in points:
        try:
            found = _check_repository_manifest(point)
        except Exception as exc:
            logger.exception("Could not check the manifest of restore point %s", point.get("id"))
            found = ("warning", f"The manifest of restore point {point.get('id')} could not be checked: {exc}")
        if found is not None and found[0] == "error":
            errors.append({"chain_id": point.get("chain_id"), "point_id": point.get("id"), "disk_key": None, "manifest": True, "message": found[1]})
        elif found is not None:
            warnings.append({"point_id": point.get("id"), "message": found[1]})
    return errors, warnings


def manifest_check(points: list[dict[str, Any]]) -> dict[str, Any]:
    errors, warnings = manifest_findings(points)
    found = errors or warnings
    if not found:
        return {"name": "manifests", "status": "ok", "message": f"No manifest problem found in {len(points)} restore point(s)"}
    message = found[0]["message"] + (f" ({len(found) - 1} more like it)" if len(found) > 1 else "")
    return {
        "name": "manifests",
        "status": "failed" if errors else "warning",
        "message": message,
        **({"errors": errors} if errors else {}),
        **({"warnings": warnings} if warnings else {}),
    }


def _check_repository_manifest(point: dict[str, Any]) -> tuple[str, str] | None:
    point_id = str(point.get("id") or "")
    repository = point_repository(point)
    abr_path = point_storage_folder(point, repository) if repository else ""
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    abr_disks = [disk for disk in artifact.get("disks") or [] if isinstance(disk, dict) and disk.get("abr_backup_name")]
    if repository is None or not abr_path or not abr_disks:
        return None
    stored = stored_manifest(point_id)
    try:
        held = load_repository_manifest(repository, abr_path, legacy_path=_legacy_path(point))
    except ManifestNotFound:
        if stored is None:
            return "error", f"No manifest of restore point {point_id} is in its repository or in the catalog, so it cannot be restored"
        if not _holds_disks(repository, abr_path):
            return None
        problem = "is not there"
    except ManifestDamaged as exc:
        if stored is None:
            return "error", (
                f"The manifest of restore point {point_id} cannot be read ({exc}), and the catalog holds no copy of it, "
                "so the restore point cannot be restored"
            )
        problem = f"cannot be read ({exc})"
    except (ManifestUnreadable, OSError) as exc:
        return "warning", f"The manifest of restore point {point_id} could not be read to check it: {exc}"
    else:
        if stored is None or _same_manifest(point, held, stored):
            return None
        problem = "differs from the copy the catalog kept of it"
    return "warning", _write_back(repository, abr_path, point, stored, problem)


def _holds_disks(repository: dict[str, Any], abr_path: str) -> bool:
    try:
        return bool(list_disk_tool_backups(repository, abr_path, timeout=30))
    except StorageToolError:
        return False


def _same_manifest(point: dict[str, Any], held: dict[str, Any], stored: dict[str, Any]) -> bool:
    if held == stored:
        return True
    recovered = point.get("recovered") if isinstance(point.get("recovered"), dict) else {}
    if recovered.get("by") == "rebuild":
        return _without_exact_sizes(held, held) == _without_exact_sizes(stored, held)
    if recovered.get("by") == "import":
        return _without_import_names(held, held) == _without_import_names(stored, held)
    return False


def _without_exact_sizes(manifest: dict[str, Any], held: dict[str, Any]) -> dict[str, Any]:
    disks, held_disks = manifest.get("disks"), held.get("disks")
    if not isinstance(disks, list) or not isinstance(held_disks, list) or len(disks) != len(held_disks):
        return manifest
    return {
        **manifest,
        "disks": [
            {key: value for key, value in disk.items() if key != "capacity_bytes"}
            if isinstance(disk, dict) and isinstance(other, dict) and not exact_capacity_bytes(other) else disk
            for disk, other in zip(disks, held_disks, strict=True)
        ],
    }


def _without_import_names(manifest: dict[str, Any], held: dict[str, Any]) -> dict[str, Any]:
    added = set()
    if not held.get("vm_name") and not held.get("name"):
        added.add("vm_name")
    if not held.get("vm_external_id") and not held.get("vm_id"):
        added.add("vm_external_id")
    return {key: value for key, value in manifest.items() if key not in added}


def _write_back(repository: dict[str, Any], abr_path: str, point: dict[str, Any], manifest: dict[str, Any], problem: str) -> str:
    from python.srv.core.mongo_db_wrapper import persist_backup

    point_id = str(point.get("id") or "")
    said = f"The manifest of restore point {point_id} in the repository {problem}"
    if read_only_now(repository) or not point_session(point):
        return f"{said}; a restore uses the catalog's copy of it"
    with CATALOG_LOCK:
        current = BACKUPS.get(point_id)
    if not isinstance(current, dict) or (current.get("status") or "available") != (point.get("status") or "available"):
        return f"{said}; the restore point changed meanwhile, so it was left as it is"
    try:
        save_metadata(repository, abr_path, MANIFEST_BACKUP_NAME, manifest_text(manifest))
        error = None
    except StorageToolError as exc:
        error = str(exc)
    if error is None:
        _hold_as_the_point(repository, abr_path, current)
    with CATALOG_LOCK:
        current = BACKUPS.get(point_id)
        if isinstance(current, dict) and error is not None:
            persist_backup({**current, "manifest_pending": True, "manifest_error": error})
        elif isinstance(current, dict) and current.get("manifest_pending"):
            persist_backup({key: value for key, value in current.items() if key not in ("manifest_pending", "manifest_error")})
    if error is None:
        logger.warning("%s; it was written again from the catalog's copy", said)
        return f"{said}; it was written again from the catalog's copy"
    return (
        f"{said}, and writing it again from the catalog's copy failed ({error}); a restore uses the catalog's copy, "
        "and repo verify and repo rescan write it again"
    )


def relocated_disk_folder(
    manifest: dict[str, Any], point: dict[str, Any], recorded: str, repository: dict[str, Any] | None = None
) -> str:
    """Where the disk backups of a session lie, for a manifest written on another server, in another folder or under
    another S3 prefix.

    A disk named in the manifest by the session folder its writer had is found in the folder the catalog records
    for the point instead. Any other folder is kept, and so is every folder when the session is read from another
    repository than the point's own, as a copy is.
    """
    own = point_repository(point)
    if not recorded:
        return recorded
    reading = str((repository or {}).get("id") or "")
    if reading and own is not None and reading != str(own.get("id") or ""):
        return recorded
    written = {str(manifest.get(key) or "").strip() for key in ("backup_root", "repository_storage_path")} - {""}
    if str(manifest.get("storage_mode") or manifest.get("repository_type") or "").strip().lower() == "s3":
        if normalize_s3_prefix(recorded) not in {normalize_s3_prefix(folder) for folder in written}:
            return recorded
    elif recorded not in written:
        return recorded
    actual = point_storage_folder(point, own)
    return actual or recorded
