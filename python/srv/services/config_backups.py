# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Configuration backups: the encrypted catalog export, kept in repositories.

abr system export --repo writes the archive of abr system export into a repository through the disk tool, and abr
system import --repo brings it back onto a server whose catalog is lost.
A config-backup job does the export on its own schedule, into one or more repositories, and keeps the newest N it
made in each.

config_backup_copies.py has the objects themselves: where they lie, what they say of themselves and which one is
taken back.
"""

from __future__ import annotations

import logging
import time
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
    extract_s3_config,
    is_s3_repository,
    normalize_s3_prefix,
)
from python.srv.core.utils import utc_now
from python.srv.services import config_backup_copies
from python.srv.services.api_errors import api_error
from python.srv.services.config_backup_copies import DEFAULT_KEEP, MAX_KEEP

logger = logging.getLogger(__name__)

JOB_TYPE = "config-backup"
TASK_TYPE = "config-backup"
WORKER_MODE = "config-backup"
# What abr job edit may change on a config-backup job
EDITABLE_FIELDS = frozenset(
    {"name", "schedule", "enabled", "description", "repo", "repo_id", "repos", "repo_ids", "password", "keep"}
)

ProgressCallback = Callable[[dict[str, Any]], None] | None


# ---- the copies in a repository ----------------------------------------------------------------------------------


def _holds_no_points() -> bool:
    return not any(True for _ in catalog_records(BACKUPS))


def _ensure_mounted(repository: dict[str, Any]) -> None:
    from python.srv.services.engine import point_storage

    point_storage._ensure_share_mounted(repository)


def choose_config_backup(
    repository: dict[str, Any], which: str = "current", *, from_server: str = ""
) -> config_backup_copies.ConfigBackupName:
    """The configuration backup of a repository that a request means."""
    _ensure_mounted(repository)
    return config_backup_copies.choose_copy(repository, which, from_server=from_server, fresh=_holds_no_points())


def list_config_backups(repository: dict[str, Any]) -> dict[str, Any]:
    """The configuration backups a repository holds, of every server, without their archives."""
    _ensure_mounted(repository)
    return config_backup_copies.list_copies(repository, fresh=_holds_no_points())


def _jobs_storing_in(repository_id: str) -> set[str]:
    """This server's config-backup jobs that store in a repository."""
    return {
        str(job.get("id"))
        for job in catalog_records(JOBS)
        if is_config_backup_job(job)
        and repository_id in {str(value) for value in _settings(job).get("repository_ids") or []}
    }


def write_config_backup(
    repository: dict[str, Any], password: str, *, session_id: str | None = None, job: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Export the catalog into a repository, for a job or by hand, and keep the newest of those before it."""
    from python.srv.services.engine import catalog_snapshots

    # The tool makes the server's folder, so an unmounted share would take the export onto the server's own disk
    _ensure_mounted(repository)
    manifest, archive = catalog_snapshots.catalog_snapshot_archive(password, session_id=session_id)
    stored = config_backup_copies.write_copy(
        repository,
        manifest,
        archive,
        job=job,
        keep=_keep(_settings(job)) if job else DEFAULT_KEEP,
        jobs=_jobs_storing_in(str(repository.get("id") or "")),
    )
    return {
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "location": stored.location,
        "name": stored.name,
        "previous_kept": stored.earlier > 0,
        "earlier_kept": stored.earlier,
        "removed": stored.removed,
        "held": stored.held,
        "created_at": manifest.get("exported_at"),
        "size_bytes": stored.size_bytes,
        "object_lock": stored.object_lock,
        "warnings": stored.warnings,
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


def restore_config_backup(
    repository: dict[str, Any], password: str, which: str = "current", *, from_server: str = ""
) -> dict[str, Any]:
    """Import a configuration backup of a repository into the catalog."""
    from python.srv.services.engine import catalog_snapshots

    copy = choose_config_backup(repository, which, from_server=from_server)
    envelope = config_backup_copies.read_copy(repository, copy)
    result = catalog_snapshots.import_catalog_snapshot(
        {"password": password, "archive_base64": envelope["archive_base64"]},
        check_server=lambda server_id: config_backup_copies.ensure_written_by(copy, server_id),
    )
    replaced_by = _drop_reading_repository(repository)
    result["config_backup"] = {
        **config_backup_copies.summary(repository, copy, envelope, which if which in ("current", "previous") else None),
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


def _keep(settings: dict[str, Any]) -> int:
    try:
        return max(1, int(settings.get("keep") or DEFAULT_KEEP))
    except (TypeError, ValueError):
        return DEFAULT_KEEP


def normalize_config_backup_fields(item: dict[str, Any]) -> None:
    """The settings of a config-backup job: its repositories, the archive password and how many backups it keeps."""
    settings = _settings(item)
    ids = [str(value) for value in settings.get("repository_ids") or [] if str(value or "").strip()]
    names = [str((REPOSITORIES.get(value) or {}).get("name") or "") for value in ids]
    stored_names = [str(value or "") for value in settings.get("repository_names") or []]
    item["config_backup"] = {
        "repository_ids": ids,
        "repository_names": [name or (stored_names[index] if index < len(stored_names) else "") for index, name in enumerate(names)],
        "encryption_key": str(settings.get("encryption_key") or ""),
        "keep": _keep(settings),
        "last_results": [entry for entry in settings.get("last_results") or [] if isinstance(entry, dict)],
    }
    item["repo_id"] = ids[0] if ids else ""
    item["repo_name"] = item["config_backup"]["repository_names"][0] if ids else ""


def apply_config_backup_settings(job: dict[str, Any], payload: dict[str, Any], *, creating: bool) -> bool:
    """Take the repositories, the password and the count of a config-backup job from a request. Answers whether any
    changed."""
    from python.srv.services.auth_service import MIN_PASSWORD_LENGTH
    from python.srv.services.engine import repository_records

    settings = dict(_settings(job))
    changed = False
    repositories = repository_records.selected_repositories(payload)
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
    if payload.get("keep") is not None:
        try:
            keep = int(payload["keep"])
        except (TypeError, ValueError):
            keep = 0
        if not 1 <= keep <= MAX_KEEP:
            raise api_error(422, "invalid_job", f"keep is the number of backups to keep, from 1 to {MAX_KEEP}")
        settings["keep"] = keep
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
        "keep": _keep(settings),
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
            written = write_config_backup(repository, password, session_id=str(task.get("id") or "") or None, job=job)
        except Exception as exc:  # noqa: BLE001 - one repository failing leaves the others to try
            message = f"Repository {repository.get('name')}: {getattr(exc, 'message', str(exc))}"
            warnings.append(message)
            _warn(progress_callback, progress, message)
            results.append(
                {"repository_id": repository_id, "repository_name": repository.get("name"), "status": "failed", "message": message}
            )
            continue
        for note in written["warnings"]:
            message = f"Repository {repository.get('name')}: {note}"
            warnings.append(message)
            _warn(progress_callback, progress, message, "config_backup_warning")
        if written["held"]:
            # Not a warning: it is what Object Lock is for, and a run after the holds end removes them
            _report(
                progress_callback,
                progress,
                f"Repository {repository.get('name')}: {len(written['held'])} older configuration backup(s) stay "
                f"under Object Lock until their holds end, so more than {_keep(settings)} are kept for now",
            )
        results.append(
            {
                "repository_id": repository_id,
                "repository_name": repository.get("name"),
                "status": "ok",
                "name": written["name"],
                "location": written["location"],
                "previous_kept": written["previous_kept"],
                "removed": written["removed"],
                "held": written["held"],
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
