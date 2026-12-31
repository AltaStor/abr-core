# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Query, Request

from python.srv.services import backup_keys
from python.srv.services.engine import (
    backup_tree,
    chain_deletion,
    chain_import,
    chain_verify,
)

from ._routing import build_router, register
from .schemas import (
    AddEncryptionKeysRequest,
    AddEncryptionKeysResult,
    BackupChainDTO,
    BackupDeleteResult,
    BackupFolderImportResult,
    BackupList,
    BackupTreeResponse,
    BackupUndeleteResult,
    BackupVerifyResult,
    ImportBackupRequest,
    VerifyBackupRequest,
    unset_excluded,
)

router = build_router("/backups", tag="backups")


def list_backups(
    repo: str | None = Query(
        default=None,
        description="Only chains in the repository with this name: the repository's name, not its ID, matched whole and case-insensitively",
    ),
) -> BackupList:
    return {"items": backup_tree.list_backup_chains(repo_name=repo)}


def list_backup_tree() -> BackupTreeResponse:
    return {"nodes": backup_tree.list_backup_tree()}


def get_backup(backup_id: str) -> BackupChainDTO:
    return backup_tree.get_backup_chain(backup_id)


def delete_backup(
    request: Request,
    backup_id: str,
    segment: str | None = Query(
        default=None,
        description=(
            "Delete only one segment of the chain, a full backup and the incrementals on it: the restore point ID of "
            "that segment's full backup. Omitted, the whole chain is deleted"
        ),
    ),
    force: bool = Query(
        default=False,
        description=(
            "true deletes restore points GFS keeps; without it such a delete is refused with 409 gfs_protected_backup. It "
            "also takes the restore points of a repository whose disk is gone out of the catalog, which is refused with "
            "409 repository_disk_not_mounted otherwise"
        ),
    ),
    wait: bool = Query(
        default=True,
        description="true answers when the delete has finished; false starts it as a session and answers at once with the session ID",
    ),
) -> BackupDeleteResult:
    """Delete a backup chain, or one segment of it. When the recycle bin keeps deleted backups (GET
    /system/recycle-bin, keep_days above 0), the restore points move there with status deleted: their data stays in
    the repository until purge_after, they are not restored, copied, verified or used by a job, and POST
    /backups/{backup_id}/undelete brings them back. Deleting a chain whose restore points are all in the recycle bin
    deletes them for good at once. 409 backup_chain_in_use while a session needs the restore points: a backup or a
    backup copy that writes an incremental onto them, a restore, a file-level restore or a replication run."""
    return chain_deletion.delete_backup_chain_request(
        backup_id, segment_id=segment, force=force, wait=wait, user=getattr(request.state, "user_name", None)
    )


def undelete_backup(
    backup_id: str,
    segment: str | None = Query(
        default=None,
        description="Bring back only one segment in the recycle bin: the restore point ID of its full backup. Omitted, every restore point of the chain in the recycle bin comes back",
    ),
) -> BackupUndeleteResult:
    """Bring the restore points of a backup chain back from the recycle bin, with the status they had. 409
    backup_not_in_recycle_bin when none is there (it was deleted for good, or never deleted); 409
    backup_undelete_conflict when restore points taken since build on older ones and would be mixed into one segment
    with them."""
    return chain_deletion.undelete_backup_chain(backup_id, segment_id=segment)


def verify_backup(
    backup_id: str,
    wait: bool = Query(
        default=True,
        description="true answers with the verdict when the check has finished; false starts it as a session and answers at once with the session ID",
    ),
    payload: VerifyBackupRequest = Body(default_factory=VerifyBackupRequest),
) -> BackupVerifyResult:
    body = unset_excluded(payload)
    return chain_verify.verify_backup_chain_request(
        backup_id,
        wait=wait,
        encryption_key=str(body.get("encryption_key") or "").strip() or None,
        quick=bool(body.get("quick")),
    )


def add_backup_keys(
    backup_id: str, payload: AddEncryptionKeysRequest = Body(default_factory=AddEncryptionKeysRequest)
) -> AddEncryptionKeysResult:
    """Try keys on the encrypted restore points of a chain that have none, as after a rebuild of the catalog, and keep
    each key with the points it opens."""
    return backup_keys.add_chain_keys(backup_id, unset_excluded(payload))


def import_backup(payload: ImportBackupRequest = Body(default_factory=ImportBackupRequest)) -> BackupChainDTO | BackupFolderImportResult:
    body = unset_excluded(payload)
    return chain_import.import_backup_request(
        path_value=str(body.get("path") or ""),
        repo_name=body.get("repo"),
        repo_id=body.get("repo_id"),
    )


register(router, [
    ("", list_backups, ["GET"], "backup.view"),
    ("/tree", list_backup_tree, ["GET"], "backup.view"),
    ("/{backup_id}", get_backup, ["GET"], "backup.view"),
    ("/{backup_id}", delete_backup, ["DELETE"], "backup.delete"),
    ("/{backup_id}/undelete", undelete_backup, ["POST"], "backup.undelete"),
    ("/{backup_id}/verify", verify_backup, ["POST"], "backup.verify"),
    ("/{backup_id}/keys", add_backup_keys, ["POST"], "backup.import"),
    ("/import", import_backup, ["POST"], "backup.import"),
])
