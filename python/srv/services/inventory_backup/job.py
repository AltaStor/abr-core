# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Running an inventory-backup job, and what its settings need from the catalog.

A run asks the platform's provider for the inventory's configuration, seals it, and stores the object in each
repository of the job, in its folder of inventory backups next to the VM backups it belongs to.
A repository that fails is named while the others still get their copy.
A node that does not answer makes the backup partial, and the session says which.
The session fails when there is no backup to store or no repository took it.
The settings themselves, which the engine's job modules import at the top, are in job_settings.py; this module reads
the catalog, so the engine imports it only inside the functions that need it.
"""

from __future__ import annotations

import base64
import binascii
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from python.srv.services.api_errors import api_error

from . import job_settings, service, store
from .job_settings import JOB_TYPE, TASK_TYPE, WORKER_MODE, settings_of
from .provider import CollectionFailed, NoProvider, provider_for

ProgressCallback = Callable[[dict[str, Any]], None] | None


def _default_repositories(inventory_id: str) -> list[dict[str, Any]]:
    """The repositories of the inventory's backup jobs, which is where its VM backups are."""
    from python.srv.core.mongo_db_wrapper import REPOSITORIES
    from python.srv.services.engine import job_records, repository_records

    found: dict[str, dict[str, Any]] = {}
    for job in job_records.normalized_job_records():
        if str(job.get("job_type")) == "backup" and str(job.get("inventory_id") or "") == inventory_id:
            repository = REPOSITORIES.get(str(job.get("repo_id") or ""))
            if isinstance(repository, dict):
                found.setdefault(str(repository["id"]), repository_records.normalize_repository_record(repository))
    return list(found.values())


def _jobs_by_repository(inventory_id: str) -> dict[str, set[str]]:
    from python.srv.services.engine import job_records

    found: dict[str, set[str]] = {}
    for job in job_records.normalized_job_records():
        if job_settings.is_inventory_backup_job(job) and str(job.get("inventory_id") or "") == inventory_id:
            for repository_id in settings_of(job).get("repository_ids") or []:
                found.setdefault(str(repository_id), set()).add(str(job["id"]))
    return found


def resolve_inventory(payload: dict[str, Any]) -> dict[str, Any]:
    """The inventory a new job is for, which must be one whose platform has inventory backups."""
    from python.srv.services.engine import inventory_records
    from python.srv.services.inventory_management import inventory_type_from_record

    name, record_id = payload.get("inventory"), payload.get("inventory_id")
    if not str(name or "").strip() and not str(record_id or "").strip():
        raise api_error(422, "invalid_job", "An inventory-backup job needs the inventory it backs up (--inventory)")
    inventory = inventory_records.resolve_inventory(
        name=str(name).strip() if name else None,
        record_id=str(record_id).strip() if record_id else None,
        name_option="--inventory",
        id_option="--inventory-id",
    )
    platform = inventory_type_from_record(inventory)
    try:
        provider_for(platform)
    except NoProvider as exc:
        raise api_error(
            422, "invalid_job", f"{exc}: inventory {inventory.get('name')} is a {platform} inventory"
        ) from exc
    return inventory


def apply_inventory_backup_settings(
    job: dict[str, Any], payload: dict[str, Any], *, creating: bool
) -> tuple[bool, str | None]:
    """Take the settings of a request into the job, with the repositories it names, or on creation those of the
    inventory's backup jobs. Answers whether any changed, and the recovery key when the request made one."""
    from python.srv.services.auth_service import MIN_PASSWORD_LENGTH
    from python.srv.services.engine import repository_records

    repositories = repository_records.selected_repositories(payload)
    if repositories is None and creating:
        repositories = _default_repositories(str(job.get("inventory_id") or ""))
        if not repositories:
            raise api_error(
                422,
                "invalid_job",
                "An inventory-backup job needs at least one repository (--repo): the inventory has no backup job whose "
                "repository could be taken",
            )
    return job_settings.apply_settings(
        job, payload, repositories, creating=creating, min_password_length=MIN_PASSWORD_LENGTH
    )


def create_inventory_backup_session(job: dict[str, Any], *, trigger: str, run_id: str) -> dict[str, Any]:
    from python.srv.core.mongo_db_wrapper import persist_task
    from python.srv.core.utils import utc_now
    from python.srv.services.engine import session_records

    settings = settings_of(job)
    now = utc_now()
    task = {
        "id": str(uuid4()),
        "job_id": str(job["id"]),
        "task_type": TASK_TYPE,
        "hypervisor_id": str(job.get("inventory_id") or ""),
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
            f"Inventory-backup job {job.get('name')}: the configuration of inventory {job.get('inventory_name')} goes "
            f"into {', '.join(str(name) for name in settings.get('repository_names') or []) or 'its repositories'}, "
            f"trigger {trigger}"
        ),
        component="session",
    )
    persist_task(task)
    return task


# ---- a run -----------------------------------------------------------------------------------------------------


def _report(progress_callback: ProgressCallback, progress: int, message: str, **extra: Any) -> None:
    from python.srv.core.utils import utc_now

    if progress_callback is None:
        return
    progress_callback(
        {
            "stage": extra.pop("stage", "inventory-backup"),
            "progress": progress,
            "message": message,
            "worker_mode": WORKER_MODE,
            "updated_at": utc_now(),
            **extra,
        }
    )


def _warn(progress_callback: ProgressCallback, progress: int, code: str, message: str) -> None:
    """Keep a failure with the session, whose state alone would call the run a success."""
    _report(progress_callback, progress, message, log_level="warn", warning={"code": code, "message": message})


def _object_time() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_context(task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, bytes | None]:
    """The job, its settings, the inventory record, the password and the recovery key's public half."""
    from python.srv.core.credential_encryption import is_encrypted
    from python.srv.core.mongo_db_wrapper import HYPERVISORS, JOBS
    from python.srv.services.engine import job_records

    job = JOBS.get(str(task.get("job_id") or ""))
    if not isinstance(job, dict):
        raise RuntimeError("The inventory-backup job of this session is no longer in the catalog")
    normalized = job_records.normalize_job_record(job)
    settings = settings_of(normalized)
    password = str(settings.get("encryption_key") or "")
    if not password or is_encrypted(password):
        raise RuntimeError(
            "The password of the inventory backups cannot be read with this server's credential key; give it again "
            "with abr job edit --password"
        )
    inventory = HYPERVISORS.get(str(normalized.get("inventory_id") or ""))
    if not isinstance(inventory, dict):
        raise RuntimeError(
            f"Inventory {normalized.get('inventory_name') or normalized.get('inventory_id')} is no longer in the catalog"
        )
    public = str(settings.get("recovery_public") or "")
    try:
        recovery_public = base64.b64decode(public, validate=True) if public else None
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(
            "The job's recovery key is damaged: make a new one with abr job edit --recovery-key"
        ) from exc
    return normalized, settings, inventory, password, recovery_public


def run_inventory_backup(task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
    """Collect the inventory's configuration, seal it, and store it in each repository of the job."""
    from python.srv.core.utils import utc_now
    from python.srv.services import server_identity
    from python.srv.services.engine import system_info
    from python.srv.services.inventory_management import inventory_type_from_record

    started = time.time()
    job, settings, inventory, password, recovery_public = _run_context(task)
    try:
        provider = provider_for(inventory_type_from_record(inventory))
    except NoProvider as exc:
        raise RuntimeError(str(exc)) from exc
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository_ids = [str(value) for value in parameters.get("repository_ids") or settings.get("repository_ids") or []]
    warnings: list[str] = []

    def collecting(event: dict[str, Any]) -> None:
        if event.get("stage") == "collect":
            _report(
                progress_callback,
                5,
                f"Collecting the {event.get('part')} part from node {event.get('node')}",
                stage="collect",
            )
        else:
            _report(progress_callback, 55, "Building the archive", stage="archive")

    with tempfile.TemporaryDirectory(prefix="abr-inventory-backup-") as folder:
        _report(
            progress_callback,
            1,
            f"Collecting the configuration of inventory {job.get('inventory_name')}",
            stage="collect",
        )
        try:
            made = service.make_backup(
                inventory,
                provider,
                folder=Path(folder) / "made",
                password=password,
                created_at=_object_time(),
                server_id=server_identity.server_id(),
                product_version=system_info.product_version(),
                recovery_public=recovery_public,
                progress=collecting,
                job_id=str(job["id"]),
            )
        except CollectionFailed as exc:
            raise RuntimeError(
                f"The configuration of {job.get('inventory_name')} could not be collected: {exc}"
            ) from exc
        for line in made.collection.warnings:
            warnings.append(line)
            _warn(progress_callback, 60, "inventory_backup_warning", line)
        results = _store_everywhere(
            made,
            repository_ids,
            int(settings.get("keep") or job_settings.DEFAULT_KEEP),
            _jobs_by_repository(str(job.get("inventory_id") or "")),
            progress_callback,
            warnings,
        )
    _remember_results(str(job["id"]), results)
    stored = [entry for entry in results if entry["status"] == "ok"]
    if not stored:
        raise RuntimeError("No repository took the inventory backup: " + "; ".join(warnings))
    partial = made.collection.partial
    summary = (
        f"Inventory backup of {job.get('inventory_name')}{' (partial)' if partial else ''} stored in {len(stored)} of "
        f"{len(results)} repositories: " + ", ".join(str(entry.get("repository_name")) for entry in stored)
    )
    _report(progress_callback, 100, summary)
    return {
        "operation": "inventory-backup",
        "worker_mode": WORKER_MODE,
        "message": summary,
        "partial": partial,
        "backup": {
            "name": made.name,
            "created_at": made.envelope["created_at"],
            "platform_version": made.envelope.get("platform_version"),
            "cluster_name": made.envelope.get("cluster_name"),
            "node_names": made.envelope.get("node_names"),
            "parts": made.envelope.get("parts"),
            "counts": made.envelope.get("counts"),
            "sizes": made.envelope.get("sizes"),
            "recovery_key": bool(recovery_public),
        },
        "nodes": made.collection.details.get("outcomes", []),
        "repositories": results,
        "warnings": warnings,
        "duration_seconds": round(time.time() - started, 3),
        "finished_at": utc_now(),
    }


def _store_everywhere(
    made: service.MadeBackup,
    repository_ids: list[str],
    keep: int,
    jobs: dict[str, set[str]],
    progress_callback: ProgressCallback,
    warnings: list[str],
) -> list[dict[str, Any]]:
    from python.srv.core.mongo_db_wrapper import REPOSITORIES
    from python.srv.services.share_mount import ensure_share_mounted

    results: list[dict[str, Any]] = []
    for position, repository_id in enumerate(repository_ids, start=1):
        repository = REPOSITORIES.get(repository_id)
        progress = 60 + int(38 * (position - 1) / max(len(repository_ids), 1))
        if not isinstance(repository, dict):
            message = f"Repository {repository_id} is no longer in the catalog"
            warnings.append(message)
            _warn(progress_callback, progress, "inventory_backup_failed", message)
            results.append({"repository_id": repository_id, "status": "failed", "message": message})
            continue
        _report(
            progress_callback,
            progress,
            f"Storing the inventory backup in repository {repository.get('name')}",
            stage="store",
        )
        try:
            # The tool makes the folder of inventory backups, so an unmounted share would take it onto the server's disk
            ensure_share_mounted(repository)
            stored = store.store_backup(repository, made, keep=keep, jobs=jobs.get(repository_id, set()))
        except Exception as exc:  # noqa: BLE001 - one repository failing leaves the others to try
            message = f"Repository {repository.get('name')}: {getattr(exc, 'message', str(exc))}"
            warnings.append(message)
            _warn(progress_callback, progress, "inventory_backup_failed", message)
            results.append(
                {
                    "repository_id": repository_id,
                    "repository_name": repository.get("name"),
                    "status": "failed",
                    "message": message,
                }
            )
            continue
        for line in stored.warnings:
            message = f"Repository {repository.get('name')}: {line}"
            warnings.append(message)
            _warn(progress_callback, progress, "inventory_backup_warning", message)
        if stored.held:
            # Not a warning: it is what Object Lock is for, and a run after the holds end removes them
            _report(
                progress_callback,
                progress,
                f"Repository {repository.get('name')}: {len(stored.held)} older backup(s) stay under Object Lock "
                f"until their holds end, so more than {keep} are kept for now",
                stage="store",
            )
        results.append({"status": "ok", **stored.as_json(), "created_at": made.envelope["created_at"]})
    return results


def _remember_results(job_id: str, results: list[dict[str, Any]]) -> None:
    from python.srv.core.mongo_db_wrapper import CATALOG_LOCK, JOBS, persist_job
    from python.srv.core.utils import utc_now

    with CATALOG_LOCK:
        stored = JOBS.get(job_id)
        if not isinstance(stored, dict):
            return
        updated = dict(stored)
        settings = dict(settings_of(updated))
        settings["last_results"] = [{**entry, "at": utc_now()} for entry in results]
        updated["inventory_backup"] = settings
        persist_job(updated)
