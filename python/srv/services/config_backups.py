# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Configuration backups: the encrypted catalog export, kept in the root of a repository.

abr system export --repo writes the archive of abr system export into a repository as the metadata object
abr-config-backup.abrm, through the disk tool, and keeps the one it replaces as abr-config-backup-previous.abrm: the
current and the previous copy. abr system import --repo brings either back onto a server whose catalog is lost.
A config-backup job does the export on its own schedule, into one or more repositories. In an S3 repository with
Object Lock both copies are held for the repository's retention, as its backups are.

The object is JSON: the time, the server, the product version and the counts in plain text, so a copy can be told
apart without its password, and the archive itself, encrypted with the password as abr system export encrypts it.
"""

from __future__ import annotations

import base64
import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    JOBS,
    REPOSITORIES,
    catalog_records,
    delete_repository,
    persist_task,
)
from python.srv.core.storage_tool import (
    MetadataNotFound,
    StorageToolError,
    apply_repository_immutability,
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    load_metadata_to_file,
    normalize_immutability_config,
    normalize_s3_prefix,
    save_metadata,
)
from python.srv.core.utils import utc_now
from python.srv.services.api_errors import api_error

logger = logging.getLogger(__name__)

CONFIG_BACKUP_NAME = "abr-config-backup"
PREVIOUS_CONFIG_BACKUP_NAME = "abr-config-backup-previous"
COPIES = {"current": CONFIG_BACKUP_NAME, "previous": PREVIOUS_CONFIG_BACKUP_NAME}
ENVELOPE_FORMAT = "altastor-config-backup"
ENVELOPE_VERSION = 1

JOB_TYPE = "config-backup"
TASK_TYPE = "config-backup"
WORKER_MODE = "config-backup"
SAVE_TIMEOUT_SECONDS = 900
# What abr job edit may change on a config-backup job
EDITABLE_FIELDS = frozenset(
    {"name", "schedule", "enabled", "description", "repo", "repo_id", "repos", "repo_ids", "password"}
)

ProgressCallback = Callable[[dict[str, Any]], None] | None


# ---- the copies in a repository ----------------------------------------------------------------------------------


def repository_root(repository: dict[str, Any]) -> str:
    """The root of a repository as the disk tool takes it: its folder, or its prefix in the bucket."""
    if is_s3_repository(repository):
        return normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
    return str(repository.get("path") or "")


def _where(repository: dict[str, Any], name: str) -> str:
    if is_s3_repository(repository):
        bucket = str(extract_s3_config(repository).get("bucket") or "")
        root = repository_root(repository)
        return f"s3://{bucket}/{root + '/' if root else ''}{name}.abrm"
    return f"{repository_root(repository).rstrip('/')}/{name}.abrm"


def _envelope(manifest: dict[str, Any], archive: bytes, repository: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import server_identity

    return {
        "format": ENVELOPE_FORMAT,
        "format_version": ENVELOPE_VERSION,
        "product": manifest.get("product"),
        "product_version": manifest.get("product_version"),
        "server_id": server_identity.server_id(),
        "created_at": manifest.get("exported_at") or utc_now(),
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "counts": manifest.get("counts") or {},
        "archive_base64": base64.b64encode(archive).decode("ascii"),
    }


def _summary(envelope: dict[str, Any], which: str, size: int) -> dict[str, Any]:
    return {
        "copy": which,
        "name": COPIES[which],
        "created_at": envelope.get("created_at"),
        "server_id": envelope.get("server_id"),
        "product_version": envelope.get("product_version"),
        "repository_id": envelope.get("repository_id"),
        "repository_name": envelope.get("repository_name"),
        "counts": envelope.get("counts") or {},
        "size_bytes": size,
    }


def _load_text(repository: dict[str, Any], name: str) -> str:
    """The object name in the root of the repository. Raises MetadataNotFound when there is none."""
    with tempfile.TemporaryDirectory(prefix="abr-config-backup-") as folder:
        target = Path(folder) / f"{name}.json"
        load_metadata_to_file(repository, repository_root(repository), name, target, timeout=SAVE_TIMEOUT_SECONDS)
        return target.read_text(encoding="utf-8")


def _parse_envelope(text: str, repository: dict[str, Any], name: str) -> dict[str, Any]:
    try:
        envelope = json.loads(text)
    except ValueError as exc:
        raise api_error(
            422, "invalid_config_backup", f"{_where(repository, name)} is not a configuration backup: {exc}"
        ) from exc
    if not isinstance(envelope, dict) or envelope.get("format") != ENVELOPE_FORMAT:
        raise api_error(422, "invalid_config_backup", f"{_where(repository, name)} is not a configuration backup")
    if not isinstance(envelope.get("archive_base64"), str):
        raise api_error(422, "invalid_config_backup", f"{_where(repository, name)} holds no archive")
    return envelope


def read_config_backup(repository: dict[str, Any], which: str = "current") -> dict[str, Any]:
    """The current or the previous configuration backup of a repository."""
    if which not in COPIES:
        raise api_error(422, "invalid_argument", "Choose the current or the previous configuration backup")
    name = COPIES[which]
    try:
        text = _load_text(repository, name)
    except MetadataNotFound as exc:
        raise api_error(
            404,
            "config_backup_not_found",
            f"Repository {repository.get('name')} holds no {which} configuration backup ({_where(repository, name)})",
            repository_id=repository.get("id"),
        ) from exc
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_unreadable",
            f"The {which} configuration backup of repository {repository.get('name')} cannot be read: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    envelope = _parse_envelope(text, repository, name)
    envelope["_size_bytes"] = len(text)
    return envelope


def list_config_backups(repository: dict[str, Any]) -> dict[str, Any]:
    """The configuration backups a repository holds, without their archives."""
    copies: list[dict[str, Any]] = []
    missing: list[str] = []
    for which in COPIES:
        try:
            envelope = read_config_backup(repository, which)
        except Exception as exc:  # noqa: BLE001 - each copy is reported on its own
            code = getattr(exc, "code", "")
            if code == "config_backup_not_found":
                missing.append(which)
                continue
            copies.append({"copy": which, "name": COPIES[which], "error": getattr(exc, "message", str(exc))})
            continue
        copies.append(_summary(envelope, which, int(envelope.get("_size_bytes") or 0)))
    return {
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "copies": copies,
        "missing": missing,
    }


def _object_lock(repository: dict[str, Any]) -> dict[str, Any] | None:
    """The Object Lock a repository holds its backups under, or None when it has none."""
    if not is_s3_repository(repository):
        return None
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    return config if immutability_is_enabled(config) else None


def _hold(repository: dict[str, Any], name: str, lock: dict[str, Any] | None) -> str | None:
    """Put a copy under the repository's Object Lock retention. Answers until when it is held."""
    if lock is None:
        return None
    try:
        held = apply_repository_immutability(
            repository,
            repository_root(repository),
            name,
            retention_days=int(lock["retention_days"]),
            timeout=SAVE_TIMEOUT_SECONDS,
        )
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_not_locked",
            f"The configuration backup was stored in repository {repository.get('name')} as "
            f"{_where(repository, name)}, but it could not be put under the repository's Object Lock: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    return str((held or {}).get("held_until") or "") or None


def write_config_backup(repository: dict[str, Any], password: str) -> dict[str, Any]:
    """Export the catalog into the root of a repository, keeping the copy it replaces as the previous one."""
    from python.srv.services.engine import catalog_snapshots, repository_checks

    manifest, archive = catalog_snapshots.catalog_snapshot_archive(password)
    text = json.dumps(_envelope(manifest, archive, repository), indent=1)
    root = repository_root(repository)
    # The copies go into the repository's folder itself, which backups never open
    narrowed = repository_checks.narrow_repository_folder(repository)
    previous_kept = False
    try:
        current = _load_text(repository, CONFIG_BACKUP_NAME)
    except MetadataNotFound:
        current = None
    except StorageToolError as exc:
        # A copy that cannot be read is not worth keeping as the previous one
        logger.warning(
            "The configuration backup in repository %s cannot be read, so it is not kept as the previous one: %s",
            repository.get("name"),
            exc,
        )
        current = None
    lock = _object_lock(repository)
    held_until = None
    try:
        if current is not None:
            save_metadata(repository, root, PREVIOUS_CONFIG_BACKUP_NAME, current, timeout=SAVE_TIMEOUT_SECONDS)
            previous_kept = True
        if previous_kept:
            _hold(repository, PREVIOUS_CONFIG_BACKUP_NAME, lock)
        save_metadata(repository, root, CONFIG_BACKUP_NAME, text, timeout=SAVE_TIMEOUT_SECONDS)
        held_until = _hold(repository, CONFIG_BACKUP_NAME, lock)
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_failed",
            f"The configuration backup could not be stored in repository {repository.get('name')}: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    logger.info(
        "Stored the configuration backup in repository %s (%d bytes)%s%s",
        repository.get("name"),
        len(text),
        ", the copy it replaced kept as the previous one" if previous_kept else "",
        f", both held under Object Lock ({lock['mode']}) until {held_until}" if lock else "",
    )
    return {
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "location": _where(repository, CONFIG_BACKUP_NAME),
        "name": CONFIG_BACKUP_NAME,
        "previous_kept": previous_kept,
        "previous_location": _where(repository, PREVIOUS_CONFIG_BACKUP_NAME) if previous_kept else None,
        "created_at": manifest.get("exported_at"),
        "size_bytes": len(text),
        "object_lock": {"mode": lock["mode"], "retention_days": lock["retention_days"], "held_until": held_until}
        if lock
        else None,
        "warnings": [narrowed] if narrowed else [],
        "manifest": manifest,
    }


def _same_location(first: dict[str, Any], second: dict[str, Any]) -> bool:
    if is_s3_repository(first) != is_s3_repository(second):
        return False
    if is_s3_repository(first):
        one, two = extract_s3_config(first), extract_s3_config(second)
        return (
            str(one.get("bucket") or "") == str(two.get("bucket") or "")
            and normalize_s3_prefix(one.get("prefix")) == normalize_s3_prefix(two.get("prefix"))
            and str(one.get("endpoint_url") or "").rstrip("/") == str(two.get("endpoint_url") or "").rstrip("/")
        )
    return str(first.get("path") or "").rstrip("/") == str(second.get("path") or "").rstrip("/")


def _drop_reading_repository(reading: dict[str, Any]) -> str | None:
    """The repository added only to read the backup gives way to the record of the same location it brought back.

    Answers the ID of the record that took its place, or None when it stays.
    """
    reading_id = str(reading.get("id") or "")
    with CATALOG_LOCK:
        replacement = next(
            (
                repository
                for repository in catalog_records(REPOSITORIES)
                if str(repository.get("id") or "") != reading_id and _same_location(repository, reading)
            ),
            None,
        )
        if replacement is None:
            return None
        in_use = any(str(point.get("repository_id") or "") == reading_id for point in catalog_records(BACKUPS)) or any(
            reading_id in {str(job.get("repo_id") or ""), *[str(value) for value in job.get("repository_ids") or []]}
            for job in catalog_records(JOBS)
        )
        if in_use:
            return None
        delete_repository(reading_id)
    logger.info(
        "Repository record %s, added to read the configuration backup, gave way to the restored record %s of the "
        "same location",
        reading_id,
        replacement.get("id"),
    )
    return str(replacement.get("id") or "")


def restore_config_backup(repository: dict[str, Any], password: str, which: str = "current") -> dict[str, Any]:
    """Import the current or the previous configuration backup of a repository into the catalog."""
    from python.srv.services.engine import catalog_snapshots

    envelope = read_config_backup(repository, which)
    result = catalog_snapshots.import_catalog_snapshot({"password": password, "archive_base64": envelope["archive_base64"]})
    replaced_by = _drop_reading_repository(repository)
    result["config_backup"] = {
        **_summary(envelope, which, int(envelope.get("_size_bytes") or 0)),
        "location": _where(repository, COPIES[which]),
        "read_through_repository_id": repository.get("id"),
        "read_through_repository_replaced_by": replaced_by,
    }
    return result


# ---- the config-backup job ---------------------------------------------------------------------------------------


def is_config_backup_job(job: dict[str, Any] | None) -> bool:
    return isinstance(job, dict) and str(job.get("job_type") or "") == JOB_TYPE


def is_config_backup_task(task: dict[str, Any]) -> bool:
    return str(task.get("task_type") or "") == TASK_TYPE


def _settings(job: dict[str, Any]) -> dict[str, Any]:
    settings = job.get("config_backup")
    return settings if isinstance(settings, dict) else {}


def normalize_config_backup_fields(item: dict[str, Any]) -> None:
    """The settings of a config-backup job: its repositories and the archive password."""
    settings = _settings(item)
    ids = [str(value) for value in settings.get("repository_ids") or [] if str(value or "").strip()]
    names = [str((REPOSITORIES.get(value) or {}).get("name") or "") for value in ids]
    stored_names = [str(value or "") for value in settings.get("repository_names") or []]
    item["config_backup"] = {
        "repository_ids": ids,
        "repository_names": [name or (stored_names[index] if index < len(stored_names) else "") for index, name in enumerate(names)],
        "encryption_key": str(settings.get("encryption_key") or ""),
        "last_results": [entry for entry in settings.get("last_results") or [] if isinstance(entry, dict)],
    }
    item["repo_id"] = ids[0] if ids else ""
    item["repo_name"] = item["config_backup"]["repository_names"][0] if ids else ""


def _selected_repositories(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    from python.srv.services.engine import repository_records

    names = payload.get("repos") if payload.get("repos") is not None else payload.get("repo")
    ids = payload.get("repo_ids") if payload.get("repo_ids") is not None else payload.get("repo_id")
    if names is None and ids is None:
        return None
    chosen: list[dict[str, Any]] = []
    for value in [names] if isinstance(names, str) else names or []:
        if str(value or "").strip():
            chosen.append(repository_records.resolve_repository(name=str(value).strip()))
    for value in [ids] if isinstance(ids, str) else ids or []:
        if str(value or "").strip():
            chosen.append(repository_records.resolve_repository(record_id=str(value).strip()))
    unique: dict[str, dict[str, Any]] = {}
    for repository in chosen:
        unique.setdefault(str(repository["id"]), repository)
    return list(unique.values())


def apply_config_backup_settings(job: dict[str, Any], payload: dict[str, Any], *, creating: bool) -> bool:
    """Take the repositories and the password of a config-backup job from a request. Answers whether any changed."""
    from python.srv.services.auth_service import MIN_PASSWORD_LENGTH

    settings = dict(_settings(job))
    changed = False
    repositories = _selected_repositories(payload)
    if repositories is not None:
        if not repositories:
            raise api_error(422, "invalid_job", "A config-backup job needs at least one repository")
        settings["repository_ids"] = [str(repository["id"]) for repository in repositories]
        settings["repository_names"] = [str(repository.get("name") or "") for repository in repositories]
        changed = True
    password = payload.get("password")
    if password is not None:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
            raise api_error(
                422,
                "invalid_job",
                f"The password of the configuration backups must be at least {MIN_PASSWORD_LENGTH} characters: it is "
                "the only thing protecting the credentials and keys in them",
            )
        settings["encryption_key"] = password
        changed = True
    if creating:
        if not settings.get("repository_ids"):
            raise api_error(422, "invalid_job", "A config-backup job needs at least one repository (--repo)")
        if not settings.get("encryption_key"):
            raise api_error(422, "invalid_job", "A config-backup job needs the password its backups are encrypted with")
    job["config_backup"] = settings
    return changed


def config_backup_view(job: dict[str, Any]) -> dict[str, Any]:
    settings = _settings(job)
    ids = [str(value) for value in settings.get("repository_ids") or []]
    names = list(settings.get("repository_names") or [])
    return {
        "repositories": [
            {"id": repository_id, "name": names[index] if index < len(names) else None}
            for index, repository_id in enumerate(ids)
        ],
        "password_set": bool(settings.get("encryption_key")),
        "copies": [CONFIG_BACKUP_NAME, PREVIOUS_CONFIG_BACKUP_NAME],
        "last_results": [entry for entry in settings.get("last_results") or [] if isinstance(entry, dict)],
    }


def create_config_backup_session(job: dict[str, Any], *, trigger: str, run_id: str) -> dict[str, Any]:
    from python.srv.services.engine import session_records

    settings = _settings(job)
    now = utc_now()
    task = {
        "id": str(uuid4()),
        "job_id": str(job["id"]),
        "task_type": TASK_TYPE,
        "hypervisor_id": "",
        "resource_type": "configuration",
        "resource_external_id": "",
        "status": "queued",
        "trigger": trigger,
        "run_id": run_id,
        "parameters": {"repository_ids": list(settings.get("repository_ids") or [])},
        "result": {"progress": 0, "worker_mode": WORKER_MODE},
        "created_at": now,
        "updated_at": now,
        "logs": [],
    }
    session_records._append_task_log(
        task,
        level="info",
        message=(
            f"Config-backup job {job.get('name')}: the catalog goes into "
            f"{', '.join(str(name) for name in settings.get('repository_names') or []) or 'its repositories'}, "
            f"trigger {trigger}"
        ),
        component="session",
    )
    persist_task(task)
    return task


def _report(progress_callback: ProgressCallback, progress: int, message: str, **extra: Any) -> None:
    if progress_callback is None:
        return
    progress_callback(
        {
            "stage": "export",
            "progress": progress,
            "message": message,
            "worker_mode": WORKER_MODE,
            "updated_at": utc_now(),
            **extra,
        }
    )


def _warn(progress_callback: ProgressCallback, progress: int, message: str, code: str = "config_backup_failed") -> None:
    """Keep a repository that did not take its copy with the session, whose state alone would call the run a success."""
    _report(progress_callback, progress, message, log_level="warn", warning={"code": code, "message": message})


def run_config_backup(task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
    """Store the configuration backup in each repository of the job. A repository that fails is named while the
    others still get theirs; the session fails only when none got it."""
    from python.srv.core.credential_encryption import is_encrypted
    from python.srv.services.engine import job_records

    started = time.time()
    job = JOBS.get(str(task.get("job_id") or ""))
    if not isinstance(job, dict):
        raise RuntimeError("The config-backup job of this session is no longer in the catalog")
    settings = _settings(job_records.normalize_job_record(job))
    password = str(settings.get("encryption_key") or "")
    if not password or is_encrypted(password):
        raise RuntimeError(
            "The password of the configuration backups cannot be read with this server's credential key; give it "
            "again with abr job edit --password"
        )
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository_ids = [str(value) for value in parameters.get("repository_ids") or settings.get("repository_ids") or []]
    results: list[dict[str, Any]] = []
    warnings: list[str] = []
    for position, repository_id in enumerate(repository_ids, start=1):
        repository = REPOSITORIES.get(repository_id)
        progress = int(90 * (position - 1) / max(len(repository_ids), 1))
        if not isinstance(repository, dict):
            message = f"Repository {repository_id} is no longer in the catalog"
            warnings.append(message)
            _warn(progress_callback, progress, message)
            results.append({"repository_id": repository_id, "status": "failed", "message": message})
            continue
        _report(progress_callback, progress, f"Storing the configuration backup in repository {repository.get('name')}")
        try:
            written = write_config_backup(repository, password)
        except Exception as exc:  # noqa: BLE001 - one repository failing leaves the others to try
            message = f"Repository {repository.get('name')}: {getattr(exc, 'message', str(exc))}"
            warnings.append(message)
            _warn(progress_callback, progress, message)
            results.append(
                {"repository_id": repository_id, "repository_name": repository.get("name"), "status": "failed", "message": message}
            )
            continue
        for note in written.get("warnings") or []:
            warnings.append(note)
            _warn(progress_callback, progress, note, "repository_folder_mode")
        results.append(
            {
                "repository_id": repository_id,
                "repository_name": repository.get("name"),
                "status": "ok",
                "location": written["location"],
                "previous_kept": written["previous_kept"],
                "object_lock": written["object_lock"],
                "size_bytes": written["size_bytes"],
                "created_at": written["created_at"],
            }
        )
    _remember_results(str(job["id"]), results)
    stored = [entry for entry in results if entry["status"] == "ok"]
    if not stored:
        raise RuntimeError("No repository took the configuration backup: " + "; ".join(warnings))
    summary = (
        f"Configuration backup stored in {len(stored)} of {len(results)} repositories: "
        + ", ".join(str(entry.get("repository_name")) for entry in stored)
    )
    _report(progress_callback, 100, summary)
    return {
        "operation": "config-backup",
        "worker_mode": WORKER_MODE,
        "message": summary,
        "repositories": results,
        "warnings": warnings,
        "duration_seconds": round(time.time() - started, 3),
        "finished_at": utc_now(),
    }


def _remember_results(job_id: str, results: list[dict[str, Any]]) -> None:
    from python.srv.core.mongo_db_wrapper import persist_job

    with CATALOG_LOCK:
        stored = JOBS.get(job_id)
        if not isinstance(stored, dict):
            return
        updated = dict(stored)
        settings = dict(_settings(updated))
        settings["last_results"] = [{**entry, "at": utc_now()} for entry in results]
        updated["config_backup"] = settings
        persist_job(updated)
