# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import os
import posixpath
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from python.srv.core.mongo_db_wrapper import REPOSITORIES, catalog_entries
from python.srv.core.storage_tool import (
    StorageToolError,
    extract_s3_config,
    is_s3_repository,
    list_disk_tool_backups,
    list_repository_names,
    normalize_s3_prefix,
    remove_disk_tool_backup,
)
from python.srv.services import repository_disk
from python.srv.services.api_errors import api_error
from python.srv.services.engine import common, repository_records, repository_storage
from python.srv.services.share_mount import mount_id, mount_if_managed, unmounted_share_message

LOGGER = logging.getLogger(__name__)
DATA_FILE_ENDING = ".abrd"
INDEX_AND_DATA_ENDINGS = (".abri", DATA_FILE_ENDING)


@dataclass(frozen=True)
class StorageRefusal:
    reason: str

    def __bool__(self) -> bool:
        return False


def _ensure_share_mounted(repository: dict[str, Any] | None) -> None:
    """Refuse a request for a repository whose share or disk is not mounted, or an S3 one without its keys."""
    failure = mount_if_managed(repository) if isinstance(repository, dict) else None
    common._ensure(
        not failure,
        409,
        "repository_share_not_mounted",
        str(failure),
        repository=(repository or {}).get("name"),
        path=(repository or {}).get("path"),
    )
    message = unmounted_share_message(repository) if isinstance(repository, dict) else None
    common._ensure(
        not message,
        409,
        "repository_without_keys"
        if is_s3_repository(repository)
        else "repository_disk_not_mounted"
        if repository_disk.is_own_folder(repository)
        else "repository_share_not_mounted",
        str(message),
        repository=(repository or {}).get("name"),
        path=(repository or {}).get("path"),
    )
    if isinstance(repository, dict):
        repository_disk.remember_mount(repository)


def _point_repository_unmounted(point: dict[str, Any]) -> str | None:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    return unmounted_share_message(repository) if isinstance(repository, dict) else None


def _repository_storage_roots(repository: dict[str, Any] | None) -> list[Path]:
    if not isinstance(repository, dict):
        return []
    
    repo_type = str(repository.get("type") or "").strip().lower()

    if repo_type == "s3":
        return []
    
    roots: list[Path] = []
    repo_path_value = repository.get("path")

    if isinstance(repo_path_value, str) and repo_path_value:
        try:
            roots.append(Path(repo_path_value).expanduser().resolve())
        except OSError:
            pass

    return roots


def _start_resolving(repository: dict[str, Any]) -> repository_storage.StorageReading | None:
    path = repository.get("path")
    if not isinstance(path, str) or not path or str(repository.get("type") or "").strip().lower() == "s3":
        return None
    return repository_storage.start_reading(
        "root", str(repository.get("id") or ""), path, mount_id(path), lambda: _repository_storage_roots(repository)
    )


def _roots_or_path(repository: dict[str, Any], resolving: repository_storage.StorageReading | None) -> list[Path]:
    if resolving is None:
        return []
    try:
        return resolving.result()
    except repository_storage.StorageNotAnswering:
        return [Path(os.path.abspath(Path(repository["path"]).expanduser()))]


def _nfs_export(repository_type: str, path: str) -> tuple[str, tuple[str, ...]] | None:
    if str(repository_type or "").strip().lower() != "nfs":
        return None
    server, found, export = str(path or "").partition(":")
    if not found:
        return None
    export = posixpath.normpath("/" + export.strip().lstrip("/"))
    return server.strip().lower(), tuple(part for part in export.split("/") if part)


def _find_overlapping_repository(
    candidate_path: str, *, repository_type: str = "local", exclude_id: str | None = None
) -> dict[str, Any] | None:
    export = _nfs_export(repository_type, candidate_path)
    candidate: Path | None = None
    if export is None:
        try:
            candidate = Path(candidate_path).expanduser().resolve()
        except OSError:
            return None

    resolving = {} if export else {repo_id: _start_resolving(repo) for repo_id, repo in catalog_entries(REPOSITORIES)}
    for repo_id, repo in catalog_entries(REPOSITORIES):
        if repo_id == exclude_id or str(repo.get("type") or "").strip().lower() == "s3":
            continue

        other = _nfs_export(str(repo.get("type") or ""), str(repo.get("path") or ""))
        if export is not None or other is not None:
            if export is not None and other is not None and export[0] == other[0]:
                shorter = min(len(export[1]), len(other[1]))
                if export[1][:shorter] == other[1][:shorter]:
                    return repo
            continue

        for root in _roots_or_path(repo, resolving.get(repo_id)):
            if candidate == root or root in candidate.parents or candidate in root.parents:
                return repo
    return None

    for repo_id, repo in catalog_entries(REPOSITORIES):
        if repo_id == exclude_id or str(repo.get("type") or "").strip().lower() == "s3":
            continue

        other = _network_storage(str(repo.get("path") or ""))
        if network is not None or other is not None:
            if network is not None and other is not None and network[0] == other[0]:
                shorter = min(len(network[1]), len(other[1]))
                if network[1][:shorter] == other[1][:shorter]:
                    return repo
            continue

        for root in _repository_storage_roots(repo):
            if candidate == root or root in candidate.parents or candidate in root.parents:
                return repo
    return None


def _s3_storage_key(config: dict[str, Any]) -> tuple[str, str, tuple[str, ...]]:
    endpoint = str(config.get("endpoint_url") or "").strip().rstrip("/").lower()
    prefix = str(config.get("prefix") or "").replace("\\", "/")
    return endpoint, str(config.get("bucket") or "").strip().lower(), tuple(part for part in prefix.split("/") if part)


def _find_overlapping_s3_repository(config: dict[str, Any], *, exclude_id: str | None = None) -> dict[str, Any] | None:
    endpoint, bucket, parts = _s3_storage_key(config)
    for repo_id, repo in catalog_entries(REPOSITORIES):
        if repo_id == exclude_id or str(repo.get("type") or "").lower() != "s3":
            continue
        other_endpoint, other_bucket, other_parts = _s3_storage_key(extract_s3_config(repo))
        if (other_endpoint, other_bucket) != (endpoint, bucket):
            continue
        shorter = min(len(parts), len(other_parts))
        if parts[:shorter] == other_parts[:shorter]:
            return repo
    return None


def _refuse_overlapping_s3_repository(config: dict[str, Any], *, exclude_id: str | None = None) -> None:
    conflict = _find_overlapping_s3_repository(config, exclude_id=exclude_id)
    if conflict is not None:
        raise api_error(
            409,
            "repository_path_overlaps",
            f"Bucket {config.get('bucket')} and prefix {config.get('prefix') or '(none)'} overlap with the storage of "
            f"repository {conflict.get('name')}: one is the same as or inside the other",
            conflicting_repository=conflict.get("name"),
            path=repository_records._build_s3_repository_path(config),
        )


def _resolve_owning_repository_id(path: Path) -> str | None:
    best_id: str | None = None
    best_depth = -1

    entries = [(repo_id, repo, _start_resolving(repo)) for repo_id, repo in catalog_entries(REPOSITORIES)]
    for repo_id, repo, resolving in entries:
        for root in _roots_or_path(repo, resolving):
            if path == root or root in path.parents:
                depth = len(root.parts)

                if depth > best_depth:
                    best_depth = depth
                    best_id = repo_id
    return best_id


def _path_is_within_repository(path: Path, storage_roots: list[Path], repository_id: str | None) -> bool:
    if not storage_roots:
        return True
    
    if not any(path == root or root in path.parents for root in storage_roots):
        return False
    
    owner_id = _resolve_owning_repository_id(path)
    return owner_id is None or owner_id == repository_id


def _delete_backup_artifacts_from_point(point: dict[str, Any]) -> bool | StorageRefusal:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    point_repository_id = str(point.get("repository_id") or "")
    repository = REPOSITORIES.get(point_repository_id)

    if not isinstance(repository, dict):
        repository = None

    storage_roots = _repository_storage_roots(repository)
    paths = []
    manifest_abr_paths: set[str] = set()
    all_removed = True

    for key in ("backup_root", "manifest_path"):
        value = artifact.get(key)
        if isinstance(value, str) and value:
            paths.append(Path(value))
    session_folder = _point_session_folder(point, repository)
    if session_folder is not None:
        paths.append(session_folder)
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        abr_path = str(disk.get("abr_path") or "").strip()
        abr_backup_name = str(disk.get("abr_backup_name") or "").strip()
        if repository is not None and abr_path and abr_backup_name:
            # Covers both local and S3 disks -- both are stored in the .abr
            # artifact format (see storage_tool.is_abr_repository). For local
            # disks this duplicates the backup_root rmtree below, which is
            # harmless; it's required for S3, where there is no local folder
            # to wipe.
            if not _path_is_within_repository(Path(abr_path).resolve(), storage_roots, point_repository_id):
                all_removed = False
                LOGGER.warning(
                    "Refusing to delete backup artifact outside repository storage root: point=%s repository_id=%s path=%s",
                    point.get("id"),
                    point.get("repository_id"),
                    abr_path,
                )
                continue
            manifest_abr_paths.add(abr_path)
            try:
                remove_disk_tool_backup(repository, abr_path, abr_backup_name, timeout=120)
            except StorageToolError as exc:
                if _stored_backup_is_absent(repository, abr_path, abr_backup_name):
                    LOGGER.info(
                        "Backup artifact was already gone, counting it as deleted: point=%s path=%s name=%s",
                        point.get("id"),
                        abr_path,
                        abr_backup_name,
                    )
                else:
                    LOGGER.warning(
                        "Failed to delete backup artifact: point=%s path=%s name=%s",
                        point.get("id"),
                        abr_path,
                        abr_backup_name,
                        exc_info=True,
                    )
                    # The point stays in the catalog, so its other disks and its manifest stay with it.
                    return StorageRefusal(str(exc))
            continue
        destination_path = disk.get("destination_path")
        if isinstance(destination_path, str) and destination_path:
            paths.append(Path(destination_path))

    for abr_path in manifest_abr_paths:
        try:
            remove_disk_tool_backup(repository, abr_path, "manifest", timeout=120)
        except StorageToolError:
            LOGGER.debug(
                "Ignoring manifest metadata cleanup failure for point %s path=%s",
                point.get("id"),
                abr_path,
                exc_info=True,
            )

    removed = _delete_local_point_paths(point, paths, storage_roots)
    if isinstance(removed, StorageRefusal) and not is_s3_repository(repository):
        return removed
    return bool(removed) and all_removed


def _point_session_folder(point: dict[str, Any], repository: dict[str, Any] | None) -> Path | None:
    """The session folder of a point in a file repository, from its record relative to the repository.

    None without one, so a point of a folder outside the repository never stands for the repository's own root.
    """
    from python.srv.services.session_manifests import storage_session

    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    session = str(artifact.get("session") or "").strip().strip("/")
    if not isinstance(repository, dict) or is_s3_repository(repository) or not session or ".." in session.split("/"):
        return None
    return Path(storage_session(repository, session))


def _point_chain_parent_folder(point: dict[str, Any]) -> Path | None:
    """The chain folder a restore point's session lies in, on this server."""
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    folder = _point_session_folder(point, repository)
    if folder is None:
        backup_root = str(artifact.get("backup_root") or "").strip()
        folder = Path(backup_root) if backup_root else None
    return folder.resolve().parent if folder is not None else None


def _delete_local_point_cache(point: dict[str, Any]) -> bool:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    paths = [
        Path(value)
        for value in (artifact.get("backup_root"), artifact.get("manifest_path"))
        if isinstance(value, str) and value
    ]
    session_folder = _point_session_folder(point, repository)
    if session_folder is not None:
        paths.append(session_folder)
    return bool(
        _delete_local_point_paths(
            point, paths, _repository_storage_roots(repository if isinstance(repository, dict) else None)
        )
    )


def _delete_local_point_paths(point: dict[str, Any], paths: list[Path], storage_roots: Any) -> bool | StorageRefusal:
    """Delete the files and folders of a point: a StorageRefusal when one of them could not be deleted, False when one
    was left alone because it lies outside the repository."""
    point_repository_id = str(point.get("repository_id") or "")
    all_removed = True
    refusal: StorageRefusal | None = None
    for candidate in sorted({path.resolve() for path in paths if path.exists()}, key=lambda item: len(str(item)), reverse=True):
        if not _path_is_within_repository(candidate, storage_roots, point_repository_id):
            all_removed = False
            LOGGER.warning(
                "Refusing to delete backup artifact outside repository storage root: point=%s repository_id=%s path=%s",
                point.get("id"),
                point.get("repository_id"),
                candidate,
            )
            continue
        try:
            if candidate.is_dir():
                shutil.rmtree(candidate)
            else:
                candidate.unlink()
        except FileNotFoundError:
            # Another removal of the same point, such as the server's own retry, was faster.
            continue
        except OSError as exc:
            if refusal is None:
                refusal = StorageRefusal(f"Failed to delete '{candidate}': {exc.strerror or exc}")
            LOGGER.warning(
                "Failed to delete backup artifact: point=%s repository_id=%s path=%s",
                point.get("id"),
                point.get("repository_id"),
                candidate,
                exc_info=True,
            )
    return all_removed if refusal is None else refusal


def _stored_backup_names(repository: dict[str, Any], abr_path: str) -> set[str] | None:
    if not is_s3_repository(repository):
        location = Path(abr_path)
        if not location.exists():
            return set()
        if not os.access(location, os.R_OK | os.X_OK):
            return None
    try:
        return list_disk_tool_backups(repository, abr_path, timeout=60)
    except StorageToolError:
        return None


def stored_backup_listing(repository: dict[str, Any]) -> dict[str, set[str]]:
    root = normalize_s3_prefix(extract_s3_config(repository).get("prefix")) if is_s3_repository(repository) else str(repository.get("path") or "").strip()
    if not root:
        return {}
    try:
        backups, _ = list_repository_names(repository, root, recursive=True)
    except (StorageToolError, OSError) as exc:
        LOGGER.info("The backups of repository %s could not be listed in one run, so each folder is listed on its own: %s", repository.get("id"), exc)
        return {}
    listing: dict[str, set[str]] = {}
    for name in backups:
        folder, _, backup = name.rpartition("/")
        listing.setdefault(listing_key(repository, f"{root}/{folder}" if folder else root), set()).add(backup)
    return listing


def listing_key(repository: dict[str, Any], abr_path: str) -> str:
    if is_s3_repository(repository):
        return normalize_s3_prefix(abr_path)
    return os.path.normpath(abr_path) if abr_path else ""


def _whole_backup_names(repository: dict[str, Any], abr_path: str, listed: set[str] | None = None) -> set[str] | None:
    names = _stored_backup_names(repository, abr_path) if listed is None else listed
    if names is None or is_s3_repository(repository):
        return names
    whole: set[str] = set()
    for name in names:
        try:
            os.stat(f"{abr_path}/{name}{DATA_FILE_ENDING}")
        except FileNotFoundError:
            continue
        except OSError:
            return None
        whole.add(name)
    return whole


def _backup_files_present(abr_path: str, backup_name: str) -> bool:
    return all(os.path.exists(f"{abr_path}/{backup_name}{ending}") for ending in INDEX_AND_DATA_ENDINGS)


def _stored_backup_is_absent(repository: dict[str, Any], abr_path: str, backup_name: str) -> bool:
    names = _stored_backup_names(repository, abr_path)
    return names is not None and backup_name not in names


def _point_artifact_locations(point: dict[str, Any]) -> list[tuple[str, str]]:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    locations: list[tuple[str, str]] = []
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        abr_path = str(disk.get("abr_path") or "").strip()
        backup_name = str(disk.get("abr_backup_name") or "").strip()
        if abr_path and backup_name:
            locations.append((abr_path, backup_name))
    return locations
