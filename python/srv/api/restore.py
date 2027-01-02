# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Depends, Query, Request

from python.srv.services import guest_inspection, rbac
from python.srv.services.engine import restore_listing, restore_start

from ._routing import build_router, register
from .auth_guard import require_session
from .schemas import (
    ConversionReportDTO,
    RestoreContextDTO,
    RestorePointList,
    RestoreStartResult,
    RestoreVmList,
    StartRestoreRequest,
    unset_excluded,
)

router = build_router("/restore", tag="restore")


def list_restore_vms(
    inventory: str | None = Query(
        default=None,
        description="Only VMs backed up from the inventory with this name: the inventory's name, not its ID, matched whole and case-insensitively",
    ),
) -> RestoreVmList:
    return {"items": restore_listing.restore_vm_list(inventory_name=inventory)}


def list_restore_point_catalog(
    vm: str | None = Query(
        default=None,
        description="Only restore points of this VM: its ID, or its name matched whole and case-insensitively",
    ),
    backup: str | None = Query(
        default=None,
        description="Only restore points of this backup chain: the chain ID as GET /backups lists it (backup::<job>::<vm>::<repository>)",
    ),
    inventory: str | None = Query(
        default=None,
        description="Only restore points from this inventory: its ID, or its name matched whole and case-insensitively",
    ),
    job: str | None = Query(
        default=None,
        description="Only restore points this job wrote, a backup or a backup copy job: its ID, or its name matched whole and case-insensitively",
    ),
) -> RestorePointList:
    return {"items": restore_listing.list_restore_points(vm=vm, backup_id=backup, inventory=inventory, job=job)}


def list_restore_points(vm_id: str) -> RestorePointList:
    return {"items": restore_listing.restore_point_list(vm_id)}


def get_restore_context(
    restore_point_id: str = Query(..., description="ID of the restore point to restore, as GET /restore/points lists it"),
    target_inventory_id: str | None = Query(
        default=None,
        description=(
            "Only the targets of this inventory, by ID. One of another platform than the restore point's, as "
            "targets.other_platform_inventories lists them, adds the choices of a restore to it in conversion"
        ),
    ),
) -> RestoreContextDTO:
    return restore_listing.get_restore_context(restore_point_id, target_inventory_id)


def start_restore(
    request: Request,
    payload: StartRestoreRequest = Body(default_factory=StartRestoreRequest),
    session: dict = Depends(require_session),
) -> RestoreStartResult:
    """A restore to another platform, with conversion, needs restore.cross_platform as well. It answers 409
    conversion_refused when its report refuses it, and 409 conversion_not_confirmed when the report has warnings and
    accept_warnings is not true; both carry the report in error.details.report."""
    body = unset_excluded(payload)
    if body.get("conversion") is not None:
        rbac.require(session, "restore.cross_platform")
    started = restore_start.restore_start(body, guest_inspection.complete)
    if started.get("conversion"):
        request.state.audit.details["conversion"] = {
            key: value for key, value in started["conversion"].items() if key != "stages"
        }
    return started


def check_restore(payload: StartRestoreRequest = Body(default_factory=StartRestoreRequest)) -> ConversionReportDTO:
    """What a restore to another platform would do, with what speaks against it. It takes the body of POST
    /restore/start and starts nothing."""
    return restore_start.check_conversion(unset_excluded(payload), guest_inspection.complete)


register(router, [
    ("/vms", list_restore_vms, ["GET"], "restore.view"),
    ("/points", list_restore_point_catalog, ["GET"], "restore.view"),
    ("/vms/{vm_id}/points", list_restore_points, ["GET"], "restore.view"),
    ("/context", get_restore_context, ["GET"], "restore.view"),
    ("/preflight", check_restore, ["POST"], "restore.cross_platform"),
    ("/start", start_restore, ["POST"], "restore.start"),
])
