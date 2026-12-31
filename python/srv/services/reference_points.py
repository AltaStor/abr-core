# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The Hyper-V reference points that this server's backups left on VMs, and their removal once no job needs them.

A Hyper-V backup turns its recovery checkpoint into a reference point, which keeps the change tracking position of the
VM's disks for the next incremental. Only the newest reference point of a job that still protects a VM is needed, and
only while its restore point is in the catalog. Every other one is removed, so that VMs do not gather them.

The catalog keeps each reference point a backup left, by inventory, VM and job, in a collection of its own: a restore
point and its manifest leave the catalog with their chain, and the VM's reference point has to be found after that.
A reference point that this server did not record is never touched: other backup products and other servers keep
theirs on the same VMs.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from pymongo.errors import PyMongoError

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, catalog_records, get_database
from python.srv.core.utils import utc_now
from python.srv.services import backup_catalog, catalog_events
from python.srv.services.engine import session_records

logger = logging.getLogger(__name__)

COLLECTION = "reference_points"
HYPERV_KIND = "hyper-v"
RECORD_FIELDS = ("inventory_id", "vm_id", "job_id", "reference_point_id", "point_id", "created_at")
# The document that says the reference points of earlier versions were taken from the catalog's restore points.
SEEDED_ID = "seeded-from-restore-points"

# The reference points of a server without a catalog database, as in tests
_MEMORY: dict[str, dict[str, Any]] = {}
_MEMORY_LOCK = threading.Lock()
# One sweep at a time; a sweep asked for while one runs follows it once.
_SWEEP_LOCK = threading.Lock()
_SWEEP_STATE = {"running": False, "again": False}


# ---- the records -------------------------------------------------------------------------------------------------


def _key(inventory_id: str, vm_id: str, reference_id: str) -> str:
    return f"{inventory_id}/{vm_id.lower()}/{reference_id.upper()}"


def _store(document: dict[str, Any]) -> None:
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            _MEMORY[document["id"]] = document
        return
    db.upsert(COLLECTION, "id", document)


def _documents() -> list[dict[str, Any]]:
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            return [dict(document) for document in _MEMORY.values()]
    return [dict(document) for document in db.find(COLLECTION, {})]


def _forget(key: str) -> None:
    db = get_database()
    if db is None:
        with _MEMORY_LOCK:
            _MEMORY.pop(key, None)
        return
    db.delete(COLLECTION, "id", key)


def recorded() -> list[dict[str, Any]]:
    """Every reference point the catalog records."""
    return [document for document in _documents() if document.get("reference_point_id")]


def record(inventory_id: str, vm_id: str, job_id: str, reference_id: str, point_id: str, created_at: str = "") -> None:
    """Records a reference point that a backup of a job left on a VM, with the restore point it belongs to."""
    if not (inventory_id and vm_id and reference_id):
        return
    _store(
        {
            "id": _key(inventory_id, vm_id, reference_id),
            "inventory_id": inventory_id,
            "vm_id": vm_id,
            "job_id": job_id,
            "reference_point_id": reference_id,
            "point_id": point_id,
            "created_at": created_at or utc_now(),
        }
    )


def point_reference_point(point: dict[str, Any]) -> str:
    """The reference point that a restore point's backup left on its VM, for the next incremental."""
    details = point.get("details") if isinstance(point.get("details"), dict) else {}
    platform = details.get("platform") if isinstance(details.get("platform"), dict) else {}
    return str(platform.get("reference_point_id") or "").strip()


def record_point(point: dict[str, Any]) -> bool:
    """Records the reference point of a Hyper-V restore point of a backup job; whether it had one of this server."""
    reference = point_reference_point(point)
    if str(point.get("hypervisor_kind") or "") != HYPERV_KIND or point.get("copy_source") or not reference:
        return False
    if (point.get("recovered") or {}).get("by") == "import":
        return False
    record(
        str(point.get("inventory_id") or ""),
        str(point.get("vm_id") or ""),
        str(point.get("job_id") or ""),
        reference,
        str(point.get("id") or ""),
        str(point.get("created_at") or ""),
    )
    return True


def add_to_export(catalog: dict[str, Any]) -> None:
    catalog[COLLECTION] = {
        str(document["id"]): {field: str(document.get(field) or "") for field in RECORD_FIELDS}
        for document in recorded()
    }


def points_restored(catalog: dict[str, Any]) -> None:
    for point in (catalog.get("backups") or {}).values():
        record_point(point)
    for document in (catalog.get(COLLECTION) or {}).values():
        record(*(str(document.get(field) or "") for field in RECORD_FIELDS))


def seed_from_catalog() -> int:
    """Records, once, the reference points that the restore points of earlier versions name.

    Those versions kept no record of their own, so these are the only reference points of theirs that can be removed.
    """
    try:
        if any(document.get("id") == SEEDED_ID for document in _documents()):
            return 0
        seeded = sum(1 for point in catalog_records(BACKUPS) if record_point(point))
        _store({"id": SEEDED_ID, "seeded_at": utc_now(), "count": seeded})
    except PyMongoError:
        logger.warning("Could not record the reference points that earlier versions left", exc_info=True)
        return 0
    return seeded


# ---- what is still needed -----------------------------------------------------------------------------------------


def _job_vm_ids(job: dict[str, Any]) -> set[str]:
    metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    values = job.get("vm_ids") or metadata.get("vm_ids") or metadata.get("vm_external_ids") or []
    if not values and metadata.get("vm_external_id"):
        values = [metadata["vm_external_id"]]
    return {str(value).lower() for value in values if str(value or "").strip()}


def _point_alive(point_id: str) -> bool:
    point = BACKUPS.get(point_id)
    return isinstance(point, dict) and str(point.get("status") or "available") not in ("deleting", "deleted")


def _restore_point_alive(document: dict[str, Any]) -> bool:
    if _point_alive(str(document.get("point_id") or "")):
        return True
    wanted = _key(*(str(document.get(field) or "") for field in ("inventory_id", "vm_id", "reference_point_id")))
    return any(
        _key(str(point.get("inventory_id") or ""), str(point.get("vm_id") or ""), point_reference_point(point)) == wanted
        and str(point.get("job_id") or "") == str(document.get("job_id") or "")
        and not point.get("copy_source")
        and _point_alive(str(point.get("id") or ""))
        for point in catalog_records(BACKUPS)
    )


def unneeded(inventory_id: str | None = None, vm_id: str | None = None) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The recorded reference points that no job needs any more, by inventory and VM.

    A job needs the newest reference point it left on a VM while the job still exists, still protects the VM, and the
    restore point of that reference point is still in the catalog. Everything else the catalog records can go.
    """
    records = recorded()
    jobs = {str(job.get("id") or ""): job for job in catalog_records(JOBS)}
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for document in records:
        inventory, vm = str(document.get("inventory_id") or ""), str(document.get("vm_id") or "")
        if (inventory_id and inventory != inventory_id) or (vm_id and vm.lower() != vm_id.lower()):
            continue
        groups.setdefault((inventory, vm.lower(), str(document.get("job_id") or "")), []).append(document)
    found: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for (inventory, vm, job_id), documents in groups.items():
        job = jobs.get(job_id)
        protects = isinstance(job, dict) and vm in _job_vm_ids(job)
        newest = max(documents, key=lambda document: str(document.get("created_at") or ""))
        keep = newest if protects and _restore_point_alive(newest) else None
        stale = [document for document in documents if document is not keep]
        if stale:
            found.setdefault((inventory, str(stale[0].get("vm_id") or vm)), []).extend(stale)
    return found


# ---- removal ------------------------------------------------------------------------------------------------------


def sweep(inventory_id: str | None = None, vm_id: str | None = None) -> dict[str, Any]:
    """Removes the recorded reference points that no job needs, one call per VM; reports what it did.

    One already gone is forgotten as well. A VM that cannot be reached keeps its records for the next sweep.
    """
    from python.srv.plugins import build_hypervisor_plugin
    from python.srv.plugins.hyperv import HyperVVmGoneError

    report: dict[str, Any] = {"removed": [], "forgotten": [], "failures": []}
    for (inventory, vm), documents in unneeded(inventory_id, vm_id).items():
        hypervisor = HYPERVISORS.get(inventory)
        references = [str(document["reference_point_id"]) for document in documents]
        if not isinstance(hypervisor, dict):
            # The inventory is gone, and with it the way to its VMs.
            for document in documents:
                _forget(str(document["id"]))
            continue
        try:
            with build_hypervisor_plugin(hypervisor) as node:
                found = node.remove_reference_points(vm, references)
        except HyperVVmGoneError as exc:
            logger.info("Forgot the reference point(s) %s of VM %s, which is gone: %s", ", ".join(references), vm, exc)
            for document in documents:
                _forget(str(document["id"]))
            report["forgotten"].extend((vm, reference) for reference in references)
            continue
        except Exception as exc:
            logger.warning("Could not remove the reference point(s) %s of VM %s: %s", ", ".join(references), vm, exc)
            report["failures"].append(
                {"vm_id": vm, "inventory_id": inventory, "references": references, "error": str(exc)}
            )
            continue
        for document in documents:
            _forget(str(document["id"]))
        for reference in references:
            report["removed" if found.get(reference) else "forgotten"].append((vm, reference))
    return report


def request_sweep(inventory_id: str | None = None) -> None:
    """Sweeps in the background, after a job, a chain or a VM's place in a job went, or after a rescan."""
    if inventory_id and str((HYPERVISORS.get(inventory_id) or {}).get("kind") or "") != HYPERV_KIND:
        return
    with _SWEEP_LOCK:
        if _SWEEP_STATE["running"]:
            _SWEEP_STATE["again"] = True
            return
        _SWEEP_STATE["running"] = True

    def run() -> None:
        while True:
            try:
                report = sweep()
                if report["removed"]:
                    logger.info(
                        "Removed %d reference point(s) that no job needs any more: %s",
                        len(report["removed"]),
                        ", ".join(f"{reference} of VM {vm}" for vm, reference in report["removed"]),
                    )
            except Exception:
                logger.exception("The sweep of unneeded Hyper-V reference points failed")
            with _SWEEP_LOCK:
                if not _SWEEP_STATE["again"]:
                    _SWEEP_STATE["running"] = False
                    return
                _SWEEP_STATE["again"] = False

    threading.Thread(target=run, name="reference-point-sweep", daemon=True).start()


# ---- the catalog's events -----------------------------------------------------------------------------------------


def point_registered(task: dict[str, Any], point: dict[str, Any]) -> None:
    """Records the reference point of a new Hyper-V restore point and removes those of its VM that no job needs now.

    It runs once the point is in the catalog, so a backup that fails before that leaves the VM with the reference
    point the job's last registered backup relies on. It is safe to repeat: one already gone is not an error, and a
    failure is tried again by the next sweep.
    """
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    if result.get("operation") != "backup" or result.get("hypervisor_kind") != HYPERV_KIND or point.get("copy_source"):
        return
    vm_id = str(point.get("vm_id") or "")
    vm_name = point.get("vm_name") or vm_id
    record_point(point)
    report = sweep(str(point.get("inventory_id") or ""), vm_id)
    removed = [reference for _vm, reference in report["removed"]]
    if removed:
        session_records._append_task_log(
            task,
            level="info",
            message=f"Removed the reference point(s) that no job needs from {vm_name}: {', '.join(removed)}",
            component="catalog",
        )
    for failure in report["failures"]:
        backup_catalog._record_session_warning(
            task,
            f"The reference point(s) {', '.join(failure['references'])} of {vm_name}, which no job needs, could not "
            f"be removed ({failure['error']}); the next sweep tries again",
            component="catalog",
            code="reference_point_left",
        )
    backup_catalog.forget_task_backup_reference(str(task.get("id") or ""))
    result.pop("backup_reference", None)


def install() -> None:
    """Acts on the catalog's events in this process: the server calls it when it starts."""
    catalog_events.on_point_registered(point_registered)
    catalog_events.on_protection_changed(request_sweep)
    catalog_events.on_catalog_exported(add_to_export)
    catalog_events.on_points_restored(points_restored)
