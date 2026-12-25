# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    TASKS,
    persist_backup,
    persist_task,
)
from python.srv.core.storage_tool import (
    IMMUTABILITY_PROBE_FOLDER,
    INVENTORY_BACKUP_FOLDER,
    MANIFEST_BACKUP_NAME,
    StorageToolError,
    disk_tool_reads_recursively,
    extract_s3_config,
    is_s3_repository,
    list_repository_names,
    normalize_s3_prefix,
    read_backup_info_tree,
)
from python.srv.core.utils import utc_now
from python.srv.services import session_lock
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    backup_tree,
    common,
    point_records,
    repository_records,
)
from python.srv.services.engine.constants import POINTS_LEAVING

LOGGER = logging.getLogger(__name__)

# ---- importing session folders --------------------------------------------------------------------------------------
#
# Sessions are found and read through the disk tool alone, in file and S3 repositories alike: list --recursive
# --metadata names every backup and metadata object under a folder, and a session is a folder that holds a manifest
# or a disk backup. Its manifest is manifest.abrm, or the manifest.json of a session written by 26.11 and earlier
# when the tool reports that there is no manifest.abrm.

# Folders that hold no backup session: the server's own metadata, and the probes of repository checks
_NOT_SESSION_FOLDERS = (".abr-catalog", IMMUTABILITY_PROBE_FOLDER, INVENTORY_BACKUP_FOLDER)
_LOCK_PROBE_PREFIX = "abr-lock-check-"


class _ImportSession:
    """One session folder found under the import path, with its manifest once it is read."""

    def __init__(self, relative: str, abr_path: str, label: str) -> None:
        self.relative = relative
        self.abr_path = abr_path
        self.label = label
        self.manifest: dict[str, Any] | None = None
        self.legacy_path = ""
        self.error = ""

    @property
    def created_at(self) -> str:
        return str((self.manifest or {}).get("created_at") or "")


def _import_location(repository: dict[str, Any], path_value: str) -> tuple[str, str]:
    """Where to look for sessions: the folder the disk tool takes, and how to name it in messages.

    A file repository takes a folder of this server, a path relative to the repository or an absolute one. An S3
    repository takes a key prefix relative to the repository's own prefix; an empty path is the whole repository.
    """
    value = str(path_value or "").strip()
    for name in ("manifest.json", f"{MANIFEST_BACKUP_NAME}.abrm"):
        if value.rstrip("/").endswith(f"/{name}") or value == name:
            value = value.rstrip("/")[: -len(name)].rstrip("/")
    if is_s3_repository(repository):
        relative = value.replace("\\", "/").strip("/")
        prefix = normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
        if prefix and (relative == prefix or relative.startswith(f"{prefix}/")):
            relative = relative[len(prefix) :].strip("/")
        abr_path = "/".join(part for part in (prefix, relative) if part)
        bucket = str(extract_s3_config(repository).get("bucket") or "")
        return abr_path, f"s3://{bucket}/{abr_path}".rstrip("/")
    root = str(repository.get("path") or "")
    folder = Path(value).expanduser() if value else Path(root)
    if not folder.is_absolute():
        folder = Path(root) / folder
    return str(folder), str(folder)


def _is_session_folder_name(relative: str) -> bool:
    parts = [part for part in relative.split("/") if part]
    if any(part in _NOT_SESSION_FOLDERS for part in parts):
        return False
    return not any(part.startswith(_LOCK_PROBE_PREFIX) for part in parts)


def _sessions_under(repository: dict[str, Any], abr_path: str, label: str) -> list[_ImportSession]:
    """The session folders the disk tool lists under abr_path: those that hold a manifest or a disk backup."""
    try:
        backups, metadata = list_repository_names(repository, abr_path, recursive=True)
    except StorageToolError as exc:
        raise api_error(
            422, "invalid_import", f"The sessions under {label} cannot be listed: {exc}", path=label
        ) from exc
    folders: set[str] = set()
    for name in [*backups, *metadata]:
        folder, _, leaf = name.rpartition("/")
        if name in metadata and leaf != MANIFEST_BACKUP_NAME and name not in backups:
            # Metadata of its own, such as diagnostics, a marker or a configuration backup, makes no session
            continue
        if _is_session_folder_name(folder):
            folders.add(folder)
    sessions = []
    for relative in sorted(folders):
        session_path = f"{abr_path.rstrip('/')}/{relative}" if relative else abr_path
        session_label = f"{label.rstrip('/')}/{relative}" if relative else label
        sessions.append(_ImportSession(relative, session_path, session_label))
    return sessions


def _read_import_manifest(
    repository: dict[str, Any], session: _ImportSession, blobs: dict[str, str | StorageToolError] | None = None
) -> None:
    from python.srv.services import session_manifests

    try:
        session.manifest = session_manifests.load_repository_manifest(
            repository, session.abr_path, fetched=session_manifests.fetched_manifest(blobs, session.relative)
        )
    except session_manifests.ManifestNotFound:
        session.error = f"{session.label} holds disk backups but no manifest, so it cannot be imported"
        return
    except session_manifests.ManifestUnreadable as exc:
        session.error = str(exc)
        return
    if not is_s3_repository(repository) and not session.manifest.get("point_id"):
        legacy = Path(session.abr_path) / "manifest.json"
        if session.manifest.get("format_version") in (None, 1) and legacy.is_file():
            session.legacy_path = str(legacy)


def _same_folder(repository: dict[str, Any], first: str, second: str) -> bool:
    if not first or not second:
        return False
    if is_s3_repository(repository):
        return normalize_s3_prefix(first) == normalize_s3_prefix(second)
    try:
        return Path(first).resolve() == Path(second).resolve()
    except OSError:
        return first.rstrip("/") == second.rstrip("/")


def _folder_key(repository: dict[str, Any], folder: str) -> str:
    if is_s3_repository(repository):
        return normalize_s3_prefix(folder)
    try:
        return str(Path(folder).resolve())
    except OSError:
        return folder.rstrip("/")


def _imported_folders(repository: dict[str, Any]) -> set[str]:
    from python.srv.services.session_manifests import point_storage_folder

    return {
        _folder_key(repository, folder)
        for folder in (
            point_storage_folder(point, repository)
            for point in point_records.normalized_backup_points()
            if str(point.get("repository_id") or "") == str(repository.get("id") or "") and point.get("status") not in POINTS_LEAVING
        )
        if folder
    }


def _imported_point_at(repository: dict[str, Any], abr_path: str) -> dict[str, Any] | None:
    from python.srv.services.session_manifests import point_storage_folder

    for point in point_records.normalized_backup_points():
        if str(point.get("repository_id") or "") != str(repository.get("id") or ""):
            continue
        if point.get("status") in POINTS_LEAVING:
            continue
        if _same_folder(repository, point_storage_folder(point, repository), abr_path):
            return point
    return None


def _manifest_parent_folder(repository: dict[str, Any], session: _ImportSession) -> str:
    """The folder of the session an incremental names as its parent, where the import found it."""
    manifest = session.manifest or {}
    chain_folder = session.abr_path.rstrip("/").rpartition("/")[0]
    parent_session = str(manifest.get("parent_session") or "").strip("/")
    if parent_session:
        own = str(manifest.get("session") or "").strip("/")
        # A session written into the same tree names its parent relative to the same root
        if own and session.abr_path.rstrip("/").endswith(own):
            root = session.abr_path.rstrip("/")[: -len(own)].rstrip("/")
            return f"{root}/{parent_session}" if root else parent_session
        return f"{chain_folder}/{parent_session.rpartition('/')[2]}"
    candidates = [manifest.get("parent_manifest_path")]
    candidates += [disk.get("parent_manifest_path") for disk in manifest.get("disks") or [] if isinstance(disk, dict)]
    recorded = next((str(value).strip() for value in candidates if str(value or "").strip()), "")
    if recorded:
        return f"{chain_folder}/{PurePosixPath(recorded.replace(chr(92), '/')).parent.name}"
    return ""


def _previous_session_in_chain(
    repository: dict[str, Any], session: _ImportSession, found: dict[str, _ImportSession]
) -> str:
    """The newest earlier session next to an incremental, for a manifest that names no parent."""
    chain_folder = session.abr_path.rstrip("/").rpartition("/")[0]
    siblings = [item for item in found.values() if item.abr_path.rstrip("/").rpartition("/")[0] == chain_folder]
    if len(siblings) <= 1:
        siblings = _sessions_under(repository, chain_folder, chain_folder)
        for sibling in siblings:
            if sibling.abr_path != session.abr_path:
                _read_import_manifest(repository, sibling)
    earlier = [
        (item.created_at, item.abr_path)
        for item in siblings
        if item.abr_path != session.abr_path and item.manifest and item.created_at and item.created_at < session.created_at
    ]
    return max(earlier)[1] if earlier else ""


def _imported_parent_point(
    repository: dict[str, Any], session: _ImportSession, vm_id: str, found: dict[str, _ImportSession]
) -> dict[str, Any]:
    parent_folder = _manifest_parent_folder(repository, session) or _previous_session_in_chain(repository, session, found)
    common._ensure(
        bool(parent_folder),
        422,
        "invalid_import",
        f"{session.label} is an incremental backup, and no backup it builds on is found next to it, so it cannot be "
        "imported",
        path=session.label,
    )
    parent = _imported_point_at(repository, parent_folder)
    if parent is not None and str(parent.get("vm_id") or "") == vm_id:
        return parent
    raise api_error(
        409,
        "import_parent_missing",
        f"{session.label} is an incremental backup on {parent_folder}, which is not imported into repository "
        f"{repository.get('name')}; import {parent_folder} first",
        path=session.label,
        parent_path=parent_folder,
    )


def _lock_ends(repository: dict[str, Any], abr_path: str, sessions: list[_ImportSession]) -> dict[str, str]:
    from python.srv.services import catalog_rebuild

    if not sessions or not catalog_rebuild.locks_backups(repository) or not disk_tool_reads_recursively():
        return {}
    try:
        infos = read_backup_info_tree(repository, abr_path)
    except StorageToolError as exc:
        LOGGER.warning("Could not read until when repository %s holds the backups under %s: %s", repository.get("name"), abr_path, exc)
        return {}
    ends = {session.abr_path: catalog_rebuild.object_lock_end(session, infos) for session in sessions}
    return {path: end for path, end in ends.items() if end}


def _import_session(
    repository: dict[str, Any], session: _ImportSession, found: dict[str, _ImportSession], lock_end: str | None = None
) -> dict[str, Any]:
    """Register one session folder as a restore point under the IDs its manifest names.

    The point keeps the restore point ID, the job ID and the session ID of its manifest, or for a manifest of 26.11
    and earlier an ID derived from the repository and the session, and a job or inventory the catalog lacks is
    recreated from the manifest, disabled, as the rebuild does.
    """
    # Imported at call time: catalog_rebuild imports this module, so a top-level import here would close the cycle.
    from python.srv.services import catalog_rebuild, session_manifests

    if session.manifest is None:
        raise api_error(422, "invalid_import", session.error or f"{session.label} cannot be read", path=session.label)
    already = _imported_point_at(repository, session.abr_path)
    if already is not None:
        raise api_error(
            409,
            "import_already_done",
            f"{session.label} is already in repository {repository.get('name')} as restore point {already['id']}",
            path=session.label,
            point_id=already["id"],
        )
    payload = session.manifest
    if not payload.get("vm_name") and not payload.get("name"):
        payload = {**payload, "vm_name": PurePosixPath(session.relative or session.label).name}
    vm_id = catalog_rebuild.manifest_vm_id(payload)
    if not vm_id:
        payload = {**payload, "vm_external_id": f"imported-{uuid4()}"}
        vm_id = payload["vm_external_id"]
    task_id = str(payload.get("task_id") or "") or PurePosixPath(session.abr_path.rstrip("/")).name
    point_id, how = catalog_rebuild.recovered_point_id(payload, str(repository["id"]), task_id, set(BACKUPS))
    incremental = catalog_rebuild.manifest_execution_type(payload) == "Incremental"
    parent = None
    if incremental:
        named = BACKUPS.get(str(payload.get("parent_point_id") or ""))
        if (
            isinstance(named, dict)
            and str(named.get("repository_id") or "") == str(repository["id"])
            and str(named.get("vm_id") or "") == vm_id
            and named.get("status") not in POINTS_LEAVING
        ):
            parent = point_records.normalize_backup_point(named)
        else:
            parent = _imported_parent_point(repository, session, vm_id, found)
    recovered = {"by": "import", "at": utc_now(), "repository_id": repository["id"], "source": "manifest", "point_id_from": how}
    point = catalog_rebuild.point_from_manifest(
        payload,
        repository=repository,
        session_abr_path=session.abr_path,
        point_id=point_id,
        task_id=task_id,
        parent=parent,
        legacy_path=session.legacy_path,
        recovered=recovered,
    )
    if incremental and parent is not None:
        # The incremental continues the chain its parent is in, also one imported before jobs were kept
        point["chain_id"] = parent.get("chain_id") or point["chain_id"]
        catalog_rebuild.place_details(point, repository)
    if lock_end:
        point["immutability_expires_at"] = lock_end
    records = catalog_rebuild.recreate_missing_records([(point, payload)], repository, recovered)
    for job in records["jobs"]:
        point["job_name"] = job.get("name") or point.get("job_name")
    session_manifests.store_manifest(point["id"], payload)
    persist_backup(point)
    if task_id and task_id not in TASKS:
        persist_task(catalog_rebuild.recovered_task(point, payload, session.label, recovered))
    session_manifests.request_migration()
    session_lock.request_lock_pass_for(point)
    return point


def import_backup_request(*, path_value: str, repo_name: str | None = None, repo_id: str | None = None) -> dict[str, Any]:
    """Import the backup sessions of a folder this server did not write, in file and S3 repositories alike.

    A session folder imports that session and answers its chain. Any other folder, a repository root or a job's or
    VM's folder, imports every session under it, oldest first, so each incremental joins its full's chain.
    """
    from python.srv.services import session_manifests

    repository = repository_records.stored_repository(name=repo_name, record_id=repo_id)
    abr_path, label = _import_location(repository, path_value)
    common._ensure(
        is_s3_repository(repository) or Path(abr_path).exists(),
        404,
        "import_path_not_found",
        "Import path not found",
        path=label,
    )
    sessions = _sessions_under(repository, abr_path, label)
    common._ensure(
        bool(sessions),
        422,
        "invalid_import",
        f"No backup session is found under {label}: a session is a folder that holds a manifest or a disk backup",
        path=label,
    )
    blobs = session_manifests.fetch_repository_manifests(repository, abr_path) if len(sessions) > 1 else None
    for session in sessions:
        _read_import_manifest(repository, session, blobs)
    single = len(sessions) == 1 and sessions[0].relative == ""
    found = {session.abr_path: session for session in sessions}
    imported = _imported_folders(repository)
    new_sessions = [
        session for session in sessions if session.manifest is not None and _folder_key(repository, session.abr_path) not in imported
    ]
    lock_ends = _lock_ends(repository, abr_path, new_sessions)
    if single:
        point = _import_session(repository, sessions[0], found, lock_ends.get(sessions[0].abr_path))
        return backup_tree.get_backup_chain(point["chain_id"])

    ordered = sorted(sessions, key=lambda session: (session.created_at, session.label))
    results: list[dict[str, Any]] = []
    for session in ordered:
        entry: dict[str, Any] = {"path": session.label}
        try:
            point = _import_session(repository, session, found, lock_ends.get(session.abr_path))
            entry.update({"result": "imported", "restore_point_id": point.get("id"), "backup_id": point.get("chain_id")})
        except ApiError as exc:
            entry["result"] = "already_imported" if exc.code == "import_already_done" else "failed"
            entry["message"] = exc.message
            known = _imported_point_at(repository, session.abr_path) if entry["result"] == "already_imported" else None
            if known is not None:
                entry.update({"restore_point_id": known.get("id"), "backup_id": known.get("chain_id")})
        results.append(entry)

    counts = {result: sum(1 for entry in results if entry["result"] == result) for result in ("imported", "already_imported", "failed")}
    LOGGER.info(
        "Imported %d backup session(s) from %s into repository %s (%d already there, %d failed)",
        counts["imported"],
        label,
        repository.get("name"),
        counts["already_imported"],
        counts["failed"],
    )
    return {
        "path": label,
        "repository_id": repository["id"],
        "repository_name": repository["name"],
        "sessions_found": len(results),
        **counts,
        "backup_ids": sorted({str(entry["backup_id"]) for entry in results if entry.get("backup_id")}),
        "sessions": results,
    }


def import_backup_chain(*, path_value: str, repo_name: str | None = None, repo_id: str | None = None) -> dict[str, Any]:
    """Import one session folder and answer its chain."""
    repository = repository_records.stored_repository(name=repo_name, record_id=repo_id)
    abr_path, label = _import_location(repository, path_value)
    session = _ImportSession("", abr_path, label)
    _read_import_manifest(repository, session)
    if session.manifest is None and "holds disk backups but no manifest" in session.error:
        raise api_error(404, "import_path_not_found", "Import path not found", path=label)
    lock_end = _lock_ends(repository, abr_path, [session]).get(session.abr_path) if session.manifest is not None else None
    point = _import_session(repository, session, {session.abr_path: session}, lock_end)
    return backup_tree.get_backup_chain(point["chain_id"])


def sessions_not_in_catalog(repository: dict[str, Any]) -> list[str]:
    """The session folders of a repository the catalog does not hold, as the disk tool lists them."""
    from python.srv.services.session_manifests import point_storage_folder

    abr_path, label = _import_location(repository, "")
    if not abr_path:
        return []
    sessions = _sessions_under(repository, abr_path, label)
    known = {
        _folder_key(repository, folder)
        for folder in (
            point_storage_folder(point, repository)
            for point in point_records.normalized_backup_points()
            if str(point.get("repository_id") or "") == str(repository.get("id") or "")
        )
        if folder
    }
    return [session.label for session in sessions if session.relative and _folder_key(repository, session.abr_path) not in known]
