# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Depends, Query

from python.srv.services import backup_keys, config_backups, rbac
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.engine import (
    chain_retention,
    job_admin,
    job_create,
    job_records,
    job_start,
    job_views,
)

from ._routing import build_router, register
from .auth_guard import require_session
from .schemas import (
    AddEncryptionKeysRequest,
    AddEncryptionKeysResult,
    CreateBackupCopyJobRequest,
    CreateConfigBackupJobRequest,
    CreateCopyJobRequest,
    CreateInventoryBackupJobRequest,
    CreateJobRequest,
    CreateReplicationJobRequest,
    JobDeletedResult,
    JobDTO,
    JobList,
    JobStartResult,
    RetentionRunResult,
    RunRetentionRequest,
    StartJobRequest,
    UpdateJobRequest,
    unset_excluded,
)

router = build_router("/jobs", tag="jobs")


def create_job(payload: CreateJobRequest = Body(default_factory=CreateJobRequest)) -> JobDTO:
    return job_create.create_backup_job(unset_excluded(payload))


def create_copy_job(payload: CreateCopyJobRequest = Body(default_factory=CreateCopyJobRequest)) -> JobDTO:
    return job_create.create_copy_job(unset_excluded(payload))


def create_backup_copy_job(
    payload: CreateBackupCopyJobRequest = Body(default_factory=CreateBackupCopyJobRequest),
) -> JobDTO:
    return job_create.create_backup_copy_job(unset_excluded(payload))


def create_replication_job(
    payload: CreateReplicationJobRequest = Body(default_factory=CreateReplicationJobRequest),
) -> JobDTO:
    return job_create.create_replication_job(unset_excluded(payload))


def create_config_backup_job(
    payload: CreateConfigBackupJobRequest = Body(default_factory=CreateConfigBackupJobRequest),
) -> JobDTO:
    """A job that exports the catalog into its repositories on its schedule, as abr system export --repo does, and
    keeps the newest it made in each."""
    return job_create.create_config_backup_job(unset_excluded(payload))


def create_inventory_backup_job(
    payload: CreateInventoryBackupJobRequest = Body(default_factory=CreateInventoryBackupJobRequest),
    session: dict = Depends(require_session),
) -> JobDTO:
    """A job that backs up the configuration of one inventory, a Proxmox VE cluster, into the root of its
    repositories on its schedule, daily at 02:00 unless it says otherwise.

    It needs job.create as well as inventory_backup.open, since its backups hold the cluster's keys under its
    password. With recovery_key true the answer holds new_recovery_key, shown this once.
    """
    rbac.require(session, "job.create")
    return job_create.create_inventory_backup_job(unset_excluded(payload))


def list_jobs() -> JobList:
    return {"items": job_views.list_jobs()}


def get_job(job_id: str) -> JobDTO:
    return job_views.job_to_dto(job_records.resolve_job(record_id=job_id))


def patch_job(
    job_id: str,
    payload: UpdateJobRequest = Body(default_factory=UpdateJobRequest),
    session: dict = Depends(require_session),
) -> JobDTO:
    """Changing a config-backup job needs system.export as well: it writes the whole catalog under its password.
    Changing an inventory-backup job needs inventory_backup.open as well: its backups hold a cluster's keys."""
    job = _inventory_backup_right(session, job_id)
    if config_backups.is_config_backup_job(job):
        rbac.require(session, "system.export")
    return job_admin.edit_job_record(job_id, unset_excluded(payload))


def _inventory_backup_right(session: dict, job_id: str) -> dict:
    job = job_records.resolve_job(record_id=job_id)
    if inventory_backup_settings.is_inventory_backup_job(job):
        rbac.require(session, "inventory_backup.open")
    return job


def delete_job(
    job_id: str,
    delete_replica: bool = Query(
        default=False,
        description=(
            "Replication jobs only: true deletes the replica VM and its disks on the target too, and is refused while "
            "the replica is powered on or the target cannot be reached; without it the replica VM is kept"
        ),
    ),
    session: dict = Depends(require_session),
) -> JobDeletedResult:
    _inventory_backup_right(session, job_id)
    return job_admin.delete_job_record(job_id, delete_replica=delete_replica)


def start_job(
    job_id: str,
    payload: StartJobRequest = Body(default_factory=StartJobRequest),
    session: dict = Depends(require_session),
) -> JobStartResult:
    _inventory_backup_right(session, job_id)
    body = unset_excluded(payload)
    return job_start.start_job_record(
        job_id,
        force_full=bool(body.get("force_full", False)),
        force_synthetic=bool(body.get("force_synthetic", False)),
        target_repository_id=str(body.get("target_repository_id") or "") or None,
    )


def run_retention(
    job_id: str,
    payload: RunRetentionRequest = Body(default_factory=RunRetentionRequest),
    session: dict = Depends(require_session),
) -> RetentionRunResult:
    _inventory_backup_right(session, job_id)
    body = unset_excluded(payload)
    return chain_retention.run_job_retention(job_id, dry_run=bool(body.get("dry_run", False)))


def add_job_keys(
    job_id: str,
    payload: AddEncryptionKeysRequest = Body(default_factory=AddEncryptionKeysRequest),
    session: dict = Depends(require_session),
) -> AddEncryptionKeysResult:
    """Try keys on the encrypted restore points of a job that have none, as after a rebuild of the catalog, and keep
    each key with the points it opens."""
    _inventory_backup_right(session, job_id)
    return backup_keys.add_job_keys(job_id, unset_excluded(payload))


register(router, [
    ("", create_job, ["POST"], "job.create"),
    ("/copy", create_copy_job, ["POST"], "job.create"),
    ("/backup-copy", create_backup_copy_job, ["POST"], "job.create"),
    ("/replication", create_replication_job, ["POST"], "job.create"),
    # Its copies hold the whole catalog under a password of the caller, so it takes the right to export it
    ("/config-backup", create_config_backup_job, ["POST"], "system.export"),
    # Its backups hold a cluster's keys under a password of the caller, so it takes the right to open them
    ("/inventory-backup", create_inventory_backup_job, ["POST"], "inventory_backup.open"),
    ("", list_jobs, ["GET"], "job.view"),
    ("/{job_id}", get_job, ["GET"], "job.view"),
    ("/{job_id}", patch_job, ["PATCH"], "job.edit"),
    ("/{job_id}", delete_job, ["DELETE"], "job.delete"),
    ("/{job_id}/start", start_job, ["POST"], "job.start"),
    ("/{job_id}/retention", run_retention, ["POST"], "job.retention"),
    ("/{job_id}/keys", add_job_keys, ["POST"], "job.edit"),
])
