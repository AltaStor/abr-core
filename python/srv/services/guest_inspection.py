# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The inspection of the guest in a restore point, for the report on a restore to another platform.

It reads the disks from the repository and writes nothing. Each one is a session, so retention leaves the chain alone
while it runs. What it finds stays true as long as the restore point exists and is kept for the next report.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Mapping
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import REPOSITORIES, TASKS, catalog_records, persist_task
from python.srv.core.utils import utc_now
from python.srv.services import conversion_worker, flr_sessions, restore_chains
from python.srv.services.engine import common, cross_restore, encryption_keys, session_records
from python.srv.services.flr_worker import worker_disks

LOGGER = logging.getLogger(__name__)

SESSION_TYPE = "guest_inspection"
RUNNING, DONE, FAILED = "running", "done", "failed"
# Less than the time a client or a proxy waits for an answer. A client asks again while the inspection runs.
WAIT_SECONDS = 20
# A failed inspection is not repeated by the next question, only by one after this time.
FAILURE_SECONDS = 60
KEPT = 200
AT_ONCE = 2
STAGES = {
    "disks": (5, "Opening the disks"),
    "launch": (20, "Starting the appliance"),
    "inspect": (50, "Reading the guest"),
}


@dataclass
class Inspection:
    """found is the answer of the worker, problem why there is none."""

    session_id: str
    point_id: str
    state: str = RUNNING
    found: dict[str, Any] | None = None
    problem: str = ""
    ended_at: float = 0.0
    ended: threading.Event = field(default_factory=threading.Event)

    def view(self) -> dict[str, Any]:
        return {"state": self.state, "session_id": self.session_id or None, "message": self.problem or None}


_KNOWN: OrderedDict[str, Inspection] = OrderedDict()
_LOCK = threading.Lock()
_TURNS = threading.BoundedSemaphore(AT_ONCE)
_SERVER_STOPS = threading.Event()


def of_point(
    point: dict[str, Any],
    *,
    placement: Mapping[str, Any] | None,
    manifest_path: str,
    encryption_key: str = "",
) -> Inspection:
    """What is known of the guest in a restore point. Without an earlier inspection one starts, and this waits a while
    for it: its state is running when it takes longer. placement is the copy of the point to read, None for its own."""
    point_id = str(point.get("id") or "")
    with _LOCK:
        known = _KNOWN.get(point_id)
        if known is not None and known.state == FAILED and time.monotonic() - known.ended_at > FAILURE_SECONDS:
            known = None
        if known is None:
            known = _start(point, placement, manifest_path, encryption_key)
            _KNOWN[point_id] = known
        _KNOWN.move_to_end(point_id)
        for old in [key for key, item in _KNOWN.items() if item.ended.is_set()][: max(len(_KNOWN) - KEPT, 0)]:
            del _KNOWN[old]
    known.ended.wait(WAIT_SECONDS)
    return known


def complete(
    assessment: cross_restore.Assessment, point: dict[str, Any], **source: Any
) -> tuple[cross_restore.Assessment, dict[str, Any]]:
    """The assessment with what the disks of the restore point tell, and the state of their inspection. source is where
    the point is read, as of_point takes it."""
    inspection = of_point(point, **source)
    if inspection.state == DONE:
        store = conversion_worker.payload_store()
        return cross_restore.with_guest(assessment, inspection.found, store), inspection.view()
    if inspection.state == RUNNING:
        text = "The guest is still being read from the restore point: ask for the report again in some seconds"
        return cross_restore.without_guest(assessment, "guest_inspection_running", text), inspection.view()
    text = f"The guest cannot be changed, since it could not be inspected: {inspection.problem}"
    return cross_restore.without_guest(assessment, "guest_not_inspected", text), inspection.view()


def _start(
    point: dict[str, Any], placement: Mapping[str, Any] | None, manifest_path: str, encryption_key: str
) -> Inspection:
    inspection = Inspection(session_id=str(uuid4()), point_id=str(point.get("id") or ""))
    repository_id = str((placement or {}).get("repository_id") or point.get("repository_id") or "")
    repository = REPOSITORIES.get(repository_id) or {}
    settings = conversion_worker.ConversionSettings.from_environment()
    problem = flr_sessions.installed_problem(settings.worker)
    if problem:
        # Nothing was read, so there is no session to look at either.
        inspection.session_id = ""
        text = f"this server cannot read guests: {problem}. The altastor-backup-server package brings what it needs"
        _finish(inspection, None, text)
        return inspection
    key = encryption_keys.restore_point_key(point, encryption_key)
    persist_task(_record(inspection, point, repository))
    try:
        # A copy of the point has a manifest of its own, and the point's record names the one of the original.
        chains = restore_chains.disk_chains(point, repository, manifest_path=manifest_path if placement else "")
        disks = worker_disks(chains, restore_chains.plugin_arguments(repository, chains, key=key))
    except restore_chains.RestoreChainError as exc:
        _end(inspection, None, str(exc))
        return inspection
    run = partial(_run, inspection, disks, settings)
    threading.Thread(target=run, name=f"inspect-{inspection.session_id[:8]}", daemon=True).start()
    return inspection


def _record(inspection: Inspection, point: Mapping[str, Any], repository: Mapping[str, Any]) -> dict[str, Any]:
    vm_name = str(point.get("vm_name") or point.get("vm_id") or "")
    text = (
        f"Reading restore point {inspection.point_id} of {vm_name}, taken {point.get('created_at')}, from repository "
        f"{repository.get('name')} to inspect its guest"
    )
    return {
        "id": inspection.session_id,
        "job_id": None,
        "task_type": SESSION_TYPE,
        "hypervisor_id": point.get("inventory_id"),
        "resource_type": "virtual_machine",
        "resource_external_id": point.get("vm_id") or inspection.point_id,
        "status": "running",
        "trigger": "manual",
        "parameters": {
            "point_id": inspection.point_id,
            "backup_id": point.get("chain_id"),
            "vm_name": vm_name,
            "repository_id": repository.get("id"),
            "repository_name": repository.get("name"),
        },
        "result": {"progress": 0, "message": "Waiting for the inspection of another guest"},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [{"timestamp": utc_now(), "level": "info", "component": "inspection", "message": text}],
    }


def _stop_asked(session_id: str) -> bool:
    return _SERVER_STOPS.is_set() or bool((TASKS.get(session_id) or {}).get("cancel_requested"))


def _on_event(session_id: str, event: Mapping[str, Any]) -> None:
    if event.get("event") == "stage" and event.get("stage") in STAGES:
        progress, message = STAGES[event["stage"]]
        session_records._update_session_result(
            session_id, {"progress": progress, "message": message, "log_entry": False}
        )
    elif event.get("event") == "log":
        session_records._update_session_result(session_id, {"message": str(event.get("message") or "")})


def _run(inspection: Inspection, disks: list[dict[str, Any]], settings: conversion_worker.ConversionSettings) -> None:
    session_id = inspection.session_id
    while not _TURNS.acquire(timeout=1):
        if _stop_asked(session_id):
            _end(inspection, None, "the inspection was stopped", stopped=True)
            return
    try:
        found = conversion_worker.inspect(
            session_id,
            disks,
            settings=settings,
            on_event=partial(_on_event, session_id),
            stopped=partial(_stop_asked, session_id),
        )
    except conversion_worker.ConversionError as exc:
        stopped = exc.code == "stopped"
        # nbdkit explains a failure in several lines, and the report shows a refusal in one.
        reason = "; ".join(line.strip() for line in exc.message.splitlines())
        _end(inspection, None, "the inspection was stopped" if stopped else reason, stopped=stopped)
    except Exception as exc:  # noqa: BLE001 - whoever waits for the inspection must get an answer
        LOGGER.exception("The inspection of restore point %s failed", inspection.point_id)
        _end(inspection, None, str(exc))
    else:
        _end(inspection, found, "")
    finally:
        _TURNS.release()


def _finish(inspection: Inspection, found: dict[str, Any] | None, problem: str) -> None:
    inspection.found, inspection.problem = found, problem
    inspection.ended_at = time.monotonic()
    inspection.state = FAILED if found is None else DONE
    inspection.ended.set()


def _found_text(found: Mapping[str, Any]) -> str:
    names = ", ".join(str(system.get("name")) for system in found["systems"]) or "no operating system"
    refused = "; ".join(item["text"] for item in found["refusals"])
    return f"Found {names} in {found['seconds']} s" + (f". {refused}" if refused else "")


def _end(inspection: Inspection, found: dict[str, Any] | None, problem: str, *, stopped: bool = False) -> None:
    """The record first: a restore that starts on this answer must not meet a session that still reads the chain."""
    message = _found_text(found) if found is not None else f"The guest was not inspected: {problem}"
    status = "completed" if found is not None else "stopped" if stopped else "failed"
    try:
        session_records._update_session_result(
            inspection.session_id, {"progress": 100, "message": message, "finished_at": utc_now()}, status=status
        )
    finally:
        _finish(inspection, found, problem)


def recover_at_startup() -> int:
    """Ends the inspections that an earlier server left, with their workers, and answers how many. It names the
    restores whose guest is half changed."""
    _SERVER_STOPS.clear()
    ended = 0
    for task in catalog_records(TASKS):
        if (
            task.get("task_type") != SESSION_TYPE
            or common._session_state(task) not in session_records._OPEN_SESSION_STATES
        ):
            continue
        message = "The server stopped while the guest was inspected"
        session_records._update_session_result(
            str(task["id"]), {"message": message, "finished_at": utc_now()}, status="stopped"
        )
        ended += 1
    try:
        pending = conversion_worker.remove_stale()
    except OSError as exc:
        LOGGER.warning("Could not remove what the workers of earlier conversions left: %s", exc)
        return ended
    for session_id in pending:
        LOGGER.warning(
            "The change of the guest restored by session %s did not reach all of its disks: the VM must stay powered "
            "off until the change was repeated",
            session_id,
        )
    return ended


def shutdown() -> None:
    """Stops the inspections that run, as the server stops."""
    _SERVER_STOPS.set()
    with _LOCK:
        running = [item for item in _KNOWN.values() if not item.ended.is_set()]
    deadline = time.monotonic() + 2 * conversion_worker.CLOSE_SECONDS
    for inspection in running:
        inspection.ended.wait(max(0.0, deadline - time.monotonic()))


def forget() -> None:
    """Drops what is known, for tests."""
    with _LOCK:
        _KNOWN.clear()
    _SERVER_STOPS.clear()
