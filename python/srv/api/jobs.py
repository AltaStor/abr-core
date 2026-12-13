# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Depends, Query

from python.srv.services import abr_v41, backup_keys, config_backups, rbac

from ._routing import build_router, register
from .auth_guard import require_session
from .schemas import (
    AddEncryptionKeysRequest,
    AddEncryptionKeysResult,
    CreateBackupCopyJobRequest,
    CreateCopyJobRequest,
    CreateJobRequest,
    CreateConfigBackupJobRequest,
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
    return abr_v41.create_backup_job(unset_excluded(payload))


def create_copy_job(payload: CreateCopyJobRequest = Body(default_factory=CreateCopyJobRequest)) -> JobDTO:
    return abr_v41.create_copy_job(unset_excluded(payload))


def create_backup_copy_job(
    payload: CreateBackupCopyJobRequest = Body(default_factory=CreateBackupCopyJobRequest),
) -> JobDTO:
    return abr_v41.create_backup_copy_job(unset_excluded(payload))


def create_replication_job(
    payload: CreateReplicationJobRequest = Body(default_factory=CreateReplicationJobRequest),
) -> JobDTO:
    return abr_v41.create_replication_job(unset_excluded(payload))


def create_config_backup_job(
    payload: CreateConfigBackupJobRequest = Body(default_factory=CreateConfigBackupJobRequest),
) -> JobDTO:
    """A job that exports the catalog into the root of its repositories on its schedule, as abr system export
    --repo does, keeping the current and the previous copy in each."""
    return abr_v41.create_config_backup_job(unset_excluded(payload))


def list_jobs() -> JobList:
    return {"items": abr_v41.list_jobs()}


def get_job(job_id: str) -> JobDTO:
    return abr_v41.job_to_dto(abr_v41.resolve_job(record_id=job_id))


def patch_job(
    job_id: str,
    payload: UpdateJobRequest = Body(default_factory=UpdateJobRequest),
    session: dict = Depends(require_session),
) -> JobDTO:
    """Changing a config-backup job needs system.export as well: it writes the whole catalog under its password."""
    if config_backups.is_config_backup_job(abr_v41.resolve_job(record_id=job_id)):
        rbac.require(session, "system.export")
    return abr_v41.edit_job_record(job_id, unset_excluded(payload))


def delete_job(
    job_id: str,
    delete_replica: bool = Query(
        default=False,
        description=(
            "Replication jobs only: true deletes the replica VM and its disks on the target too, and is refused while "
            "the replica is powered on or the target cannot be reached; without it the replica VM is kept"
        ),
    ),
) -> JobDeletedResult:
    return abr_v41.delete_job_record(job_id, delete_replica=delete_replica)


def start_job(job_id: str, payload: StartJobRequest = Body(default_factory=StartJobRequest)) -> JobStartResult:
    body = unset_excluded(payload)
    return abr_v41.start_job_record(
        job_id,
        force_full=bool(body.get("force_full", False)),
        force_synthetic=bool(body.get("force_synthetic", False)),
        target_repository_id=str(body.get("target_repository_id") or "") or None,
    )


def run_retention(job_id: str, payload: RunRetentionRequest = Body(default_factory=RunRetentionRequest)) -> RetentionRunResult:
    body = unset_excluded(payload)
    return abr_v41.run_job_retention(job_id, dry_run=bool(body.get("dry_run", False)))


def add_job_keys(
    job_id: str, payload: AddEncryptionKeysRequest = Body(default_factory=AddEncryptionKeysRequest)
) -> AddEncryptionKeysResult:
    """Try keys on the encrypted restore points of a job that have none, as after a rebuild of the catalog, and keep
    each key with the points it opens."""
    return backup_keys.add_job_keys(job_id, unset_excluded(payload))


register(router, [
    ("", create_job, ["POST"], "job.create"),
    ("/copy", create_copy_job, ["POST"], "job.create"),
    ("/backup-copy", create_backup_copy_job, ["POST"], "job.create"),
    ("/replication", create_replication_job, ["POST"], "job.create"),
    # Its copies hold the whole catalog under a password of the caller, so it takes the right to export it
    ("/config-backup", create_config_backup_job, ["POST"], "system.export"),
    ("", list_jobs, ["GET"], "job.view"),
    ("/{job_id}", get_job, ["GET"], "job.view"),
    ("/{job_id}", patch_job, ["PATCH"], "job.edit"),
    ("/{job_id}", delete_job, ["DELETE"], "job.delete"),
    ("/{job_id}/start", start_job, ["POST"], "job.start"),
    ("/{job_id}/retention", run_retention, ["POST"], "job.retention"),
    ("/{job_id}/keys", add_job_keys, ["POST"], "job.edit"),
])
