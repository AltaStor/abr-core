# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Depends

from python.srv.services import (
    catalog_rebuild,
    default_repository,
    orphan_cleanup,
    rbac,
    repository_catalog,
    repository_shares,
)
from python.srv.services.engine import (
    object_lock,
    repository_admin,
    repository_checks,
    repository_records,
)

from ._routing import build_router, register
from .auth_guard import require_session
from .schemas import (
    REPOSITORY_REFUSALS,
    SHARE_PROTECTION_REFUSALS,
    SMB_MOUNT_REFUSALS,
    CreateRepositoryRequest,
    RemovedResult,
    RepositoryCleanupRequest,
    RepositoryCleanupResult,
    RepositoryDTO,
    RepositoryImmutabilityApplyResult,
    RepositoryJobDefinitions,
    RepositoryList,
    RepositoryRebuildRequest,
    RepositoryRebuildResult,
    RepositoryScanResult,
    RepositoryShareCheckResult,
    RepositoryShareDTO,
    RepositoryShareList,
    RepositoryShareProtectionRequest,
    RepositoryShareProtectionResult,
    RepositoryVerifyResult,
    S3TestResult,
    UpdateRepositoryRequest,
    unset_excluded,
)

router = build_router("/repositories", tag="repositories")


def create_repository(
    payload: CreateRepositoryRequest = Body(default_factory=CreateRepositoryRequest),
) -> RepositoryDTO:
    body = unset_excluded(payload)
    shared = body.pop("shared", None)
    created = repository_admin.create_repository_record(body)
    if shared is False:
        return created
    return repository_shares.share_new_repository(created)


def test_s3_connection(
    payload: CreateRepositoryRequest = Body(default_factory=CreateRepositoryRequest),
) -> S3TestResult:
    return repository_checks.test_s3_connection(unset_excluded(payload))


def test_smb_connection(
    payload: CreateRepositoryRequest = Body(default_factory=CreateRepositoryRequest),
) -> S3TestResult:
    return repository_checks.test_smb_connection(unset_excluded(payload))


def test_s3_immutability(
    payload: CreateRepositoryRequest = Body(default_factory=CreateRepositoryRequest),
) -> S3TestResult:
    return object_lock.test_s3_immutability(unset_excluded(payload))


def list_repository_shares() -> RepositoryShareList:
    return repository_shares.list_shares()


def share_repository(repository_id: str) -> RepositoryShareDTO:
    return repository_shares.share_view(repository_shares.share_repository(repository_shares.stored_repository(repository_id)))


def unshare_repository(repository_id: str) -> RepositoryShareDTO:
    return repository_shares.share_view(repository_shares.unshare_repository(repository_shares.stored_repository(repository_id)))


def check_repository_share(repository_id: str) -> RepositoryShareCheckResult:
    return repository_shares.check_share(repository_shares.stored_repository(repository_id))


def protect_repository_share(
    repository_id: str, payload: RepositoryShareProtectionRequest = Body(...)
) -> RepositoryShareProtectionResult:
    return repository_shares.protect_share(repository_shares.stored_repository(repository_id), payload.protected)


def list_repositories() -> RepositoryList:
    return {"items": repository_records.list_repository_records()}


def get_repository(repository_id: str) -> RepositoryDTO:
    return repository_records.resolve_repository(record_id=repository_id)


def patch_repository(
    repository_id: str, payload: UpdateRepositoryRequest = Body(default_factory=UpdateRepositoryRequest)
) -> RepositoryDTO:
    body = unset_excluded(payload)
    default = body.pop("default", None)
    if default is None:
        return repository_admin.edit_repository_record(repository_id, body)
    edited = repository_admin.edit_repository_record(repository_id, body) if any(value is not None for value in body.values()) else None
    repository = default_repository.set_default_repository(repository_id, bool(default))
    if edited is None:
        return repository
    return {**edited, "default": repository["default"], "updated_at": repository["updated_at"]}


def delete_repository(repository_id: str) -> RemovedResult:
    return repository_admin.remove_repository_record(repository_id)


def rescan_repository(repository_id: str) -> RepositoryScanResult:
    return repository_admin.rescan_repository(repository_id)


def rebuild_repository(
    repository_id: str,
    payload: RepositoryRebuildRequest = Body(default_factory=RepositoryRebuildRequest),
    session: dict = Depends(require_session),
) -> RepositoryRebuildResult:
    """With the password of the configuration backup the rebuild needs system.import as well: it then imports the jobs,
    keys and credentials the backup holds. A dry run opens the backup too, so it needs the same."""
    body = unset_excluded(payload)
    if body.get("config_backup_password") is not None:
        rbac.require(session, "system.import")
    return catalog_rebuild.rebuild_request(repository_id, body)


def get_job_definitions(repository_id: str) -> RepositoryJobDefinitions:
    return repository_catalog.show_job_definitions(repository_id)


def cleanup_repository(
    repository_id: str, payload: RepositoryCleanupRequest = Body(default_factory=RepositoryCleanupRequest)
) -> RepositoryCleanupResult:
    return orphan_cleanup.cleanup_request(repository_id, unset_excluded(payload))


def verify_repository(repository_id: str) -> RepositoryVerifyResult:
    return repository_admin.verify_repository(repository_id)


def verify_repository_immutability(repository_id: str) -> RepositoryVerifyResult:
    return object_lock.verify_repository_immutability(repository_id)


def apply_repository_immutability(repository_id: str) -> RepositoryImmutabilityApplyResult:
    return object_lock.apply_immutability_to_existing_backups(repository_id)


register(router, [
    ("", create_repository, ["POST"], "repository.create", REPOSITORY_REFUSALS),
    ("/test-s3", test_s3_connection, ["POST"], "repository.create"),
    ("/test-smb", test_smb_connection, ["POST"], "repository.create", SMB_MOUNT_REFUSALS),
    ("/test-immutability", test_s3_immutability, ["POST"], "repository.create"),
    ("", list_repositories, ["GET"], "repository.view"),
    ("/shares", list_repository_shares, ["GET"], "repository.view"),
    ("/{repository_id}", get_repository, ["GET"], "repository.view"),
    ("/{repository_id}", patch_repository, ["PATCH"], "repository.edit", REPOSITORY_REFUSALS),
    ("/{repository_id}", delete_repository, ["DELETE"], "repository.delete"),
    ("/{repository_id}/rescan", rescan_repository, ["POST"], "repository.rescan"),
    ("/{repository_id}/rebuild", rebuild_repository, ["POST"], "repository.rebuild"),
    ("/{repository_id}/job-definitions", get_job_definitions, ["GET"], "repository.view"),
    ("/{repository_id}/cleanup", cleanup_repository, ["POST"], "backup.delete"),
    ("/{repository_id}/verify", verify_repository, ["POST"], "repository.verify"),
    ("/{repository_id}/verify-immutability", verify_repository_immutability, ["POST"], "repository.verify"),
    ("/{repository_id}/apply-immutability", apply_repository_immutability, ["POST"], "repository.apply_immutability"),
    ("/{repository_id}/share", share_repository, ["POST"], "repository.edit"),
    ("/{repository_id}/share", unshare_repository, ["DELETE"], "repository.edit"),
    ("/{repository_id}/share/check", check_repository_share, ["POST"], "repository.verify"),
    ("/{repository_id}/share/protection", protect_repository_share, ["PUT"], "repository.edit", SHARE_PROTECTION_REFUSALS),
])
