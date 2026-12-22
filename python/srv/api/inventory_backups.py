# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The inventory backups in the repositories: listing them and their envelopes, and opening one to verify it, list,
download and compare its files, and to read the restore guide written from it.

Opening hands out the cluster's keys, so it is a right of its own, inventory_backup.open; listing and the envelopes
need inventory_backup.view. A secret goes in the request's body, which the audit records masked.
"""

from __future__ import annotations

import shutil
from typing import Any

from fastapi import Body, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from python.srv.services.inventory_backup import reading

from ._routing import build_router, register
from .schemas import (
    InventoryBackupDiffRequest,
    InventoryBackupDiffResult,
    InventoryBackupDTO,
    InventoryBackupFilesResult,
    InventoryBackupGuideRequest,
    InventoryBackupGuideResult,
    InventoryBackupList,
    InventoryBackupOpenRequest,
    InventoryBackupVerifyResult,
    unset_excluded,
)

router = build_router("/inventory-backups", tag="inventory backups")


def _audit(request: Request, **details: Any) -> None:
    """Names the backup in the request's audit record, beside the repository the path gives."""
    context = getattr(request.state, "audit", None)
    if context is not None:
        context.details.update({key: value for key, value in details.items() if value not in (None, [], "")})


def list_inventory_backups(
    inventory: str | None = Query(default=None, description="Only the backups of this inventory, by name"),
    inventory_id: str | None = Query(
        default=None, description="Only the backups of this inventory, by ID; also one the catalog no longer holds"
    ),
    repo: str | None = Query(default=None, description="Only this repository, by name"),
    repo_id: str | None = Query(default=None, description="Only this repository, by ID"),
    details: bool = Query(
        default=True, description="false answers from the objects' names alone, without reading their envelopes"
    ),
) -> InventoryBackupList:
    """The inventory backups in the folder .abr-inventory of every repository, or of the one named, newest first.

    Each item says where the backup is and, from its envelope, the platform, cluster and node names, the parts, the
    counts and sizes and whether it is partial. An envelope is read once and then kept, since a stored backup never
    changes. A repository that cannot be listed is named in `repositories` with why.
    """
    return reading.list_backups(
        {"inventory": inventory, "inventory_id": inventory_id, "repo": repo, "repo_id": repo_id, "details": details}
    )


def get_inventory_backup(repository_id: str, name: str) -> InventoryBackupDTO:
    """What the envelope of one backup says. 404 inventory_backup_not_found when the repository does not hold it."""
    return reading.show_backup(repository_id, name)


def verify_inventory_backup(
    request: Request,
    repository_id: str,
    name: str,
    payload: InventoryBackupOpenRequest = Body(default_factory=InventoryBackupOpenRequest),
) -> InventoryBackupVerifyResult:
    """Open the backup, check every file against its manifest, and let the platform check its own parts, such as
    the database copy of a Proxmox VE cluster.

    A damaged archive is an answer, result damaged; a wrong secret is 422 wrong_password, and no secret where the
    server has no job of the inventory is 422 password_required.
    """
    _audit(request, backup=name)
    return reading.verify_backup(repository_id, name, unset_excluded(payload))


def list_inventory_backup_files(
    request: Request,
    repository_id: str,
    name: str,
    payload: InventoryBackupOpenRequest = Body(default_factory=InventoryBackupOpenRequest),
) -> InventoryBackupFilesResult:
    """Open the backup and list its members, all or those under paths, with which of them hold secrets."""
    body = unset_excluded(payload)
    _audit(request, backup=name, paths=body.get("paths"))
    return reading.list_files(repository_id, name, body)


def extract_inventory_backup(
    request: Request,
    repository_id: str,
    name: str,
    payload: InventoryBackupOpenRequest = Body(default_factory=InventoryBackupOpenRequest),
) -> FileResponse:
    """Download the members of the backup, all or those under paths, as a gzip-compressed tar in clear.

    The members keep the modes, owners and times the backup recorded; links stay links. The tar is made on the server
    in a private folder that is removed once it is sent. Extract it with care: it holds the cluster's keys.
    """
    body = unset_excluded(payload)
    _audit(request, backup=name, paths=body.get("paths"))
    export = reading.export_backup(repository_id, name, body)
    _audit(request, files=export.extraction.files, links=export.extraction.links)
    return FileResponse(
        export.path,
        media_type="application/gzip",
        filename=export.filename,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(shutil.rmtree, export.folder, ignore_errors=True),
    )


def diff_inventory_backup(
    request: Request,
    repository_id: str,
    name: str,
    payload: InventoryBackupDiffRequest = Body(default_factory=InventoryBackupDiffRequest),
) -> InventoryBackupDiffResult:
    """Compare the backup with another, by default the one before it, from the older to the newer.

    For a member that holds secrets the answer says only what changed about it; for a text file that holds none it
    gives the changed lines, up to 400 a file and 5000 in all. The lines of a member that changes on every run are
    left out unless paths names it.
    """
    body = unset_excluded(payload)
    _audit(request, backup=name, other=body.get("other"))
    return reading.diff_backups(repository_id, name, body)


def guide_inventory_backup(
    request: Request,
    repository_id: str,
    name: str,
    payload: InventoryBackupGuideRequest = Body(default_factory=InventoryBackupGuideRequest),
) -> InventoryBackupGuideResult:
    """The restore guide for one failure, written from the backup with the cluster's own names, addresses, disks and
    files: facts, warnings and numbered steps with the commands to type, and the same as text.

    The guide names files that hold keys but never shows their content. 422 invalid_argument when the platform has no
    guide for the failure, or the backup holds no such node or member.
    """
    body = unset_excluded(payload)
    _audit(request, backup=name, failure=body.get("failure"), node=body.get("node"), path=body.get("path"))
    return reading.guide_backup(repository_id, name, body)


register(
    router,
    [
        ("", list_inventory_backups, ["GET"], "inventory_backup.view"),
        ("/{repository_id}/{name}", get_inventory_backup, ["GET"], "inventory_backup.view"),
        ("/{repository_id}/{name}/verify", verify_inventory_backup, ["POST"], "inventory_backup.open"),
        ("/{repository_id}/{name}/files", list_inventory_backup_files, ["POST"], "inventory_backup.open"),
        (
            "/{repository_id}/{name}/extract",
            extract_inventory_backup,
            ["POST"],
            "inventory_backup.open",
            {200: {"description": "The selected members as a tar.gz", "content": {"application/gzip": {}}}},
        ),
        ("/{repository_id}/{name}/diff", diff_inventory_backup, ["POST"], "inventory_backup.open"),
        ("/{repository_id}/{name}/guide", guide_inventory_backup, ["POST"], "inventory_backup.open"),
    ],
)
