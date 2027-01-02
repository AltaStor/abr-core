# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    JOBS,
    REPOSITORIES,
    TASK_LOCK,
    TASKS,
    _normalize_record,
    catalog_entries,
    catalog_records,
    persist_task,
    save_progress,
)
from python.srv.core.utils import utc_now
from python.srv.services.engine import common, conversion_choices, conversion_stages, job_records, server_time

LOGGER = logging.getLogger(__name__)


_JOB_LOG_LINE = re.compile(r"^Job (.+?): ")

# A run of a job has the job's type, so every job type is listed here. The other sessions have types of their own.
SESSION_TYPES = (
    "backup", "backup-copy", "replication", "config-backup", "inventory-backup", "restore", "verify", "delete",
    "file_browse", "guest_inspection",
)

SESSIONS_PATH = "/api/v1/sessions"

STOPPED_BEFORE_START_MESSAGE = "Stopped before execution started"
_STOPPED_BEFORE_START_LINE = "Session stopped before execution started"
_TERMINAL_SESSION_STATES = {"completed", "failed", "stopped", "canceled"}


_OPEN_SESSION_STATES = {"queued", "running", "stopping"}


def open_sessions_by_job() -> dict[str, list[dict[str, Any]]]:
    """The records of the queued and running sessions by the ID of their job, found in one pass over the history."""
    found: dict[str, list[dict[str, Any]]] = {}
    for task in catalog_records(TASKS):
        if task.get("status") not in _TERMINAL_SESSION_STATES and common._session_state(task) in _OPEN_SESSION_STATES:
            found.setdefault(str(task.get("job_id") or ""), []).append(task)
    return found


def active_sessions_view(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sessions = [{"id": task.get("id"), "state": common._session_state(task)} for task in tasks]
    return sorted(sessions, key=lambda item: (str(item["state"]), str(item["id"] or "")))


def _active_sessions_for_job(job_id: str) -> list[dict[str, Any]]:
    return active_sessions_view(open_sessions_by_job().get(job_id, []))


def sessions_of_repository(repository_id: str) -> list[dict[str, Any]]:
    found = []
    for task in catalog_records(TASKS):
        if not isinstance(task, dict) or common._session_state(task) not in _OPEN_SESSION_STATES:
            continue
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        named = [parameters.get("repository_id"), parameters.get("source_repository_id"), *(parameters.get("repository_ids") or [])]
        if repository_id in named:
            found.append(task)
    return found


def _base_and_ancestors(task: dict[str, Any]) -> set[str]:
    known = [task.get(field) for field in ("result", "parameters")]
    point_id = next((str(item["parent_point_id"]) for item in known if isinstance(item, dict) and item.get("parent_point_id")), "")
    found: set[str] = set()
    while point_id and point_id not in found:
        found.add(point_id)
        point_id = str((BACKUPS.get(point_id) or {}).get("parent_point_id") or "")
    return found


def sessions_building_on(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    point_ids = {str(point.get("id") or "") for point in points} - {""}
    return [
        task
        for task in catalog_records(TASKS)
        if isinstance(task, dict)
        and str(task.get("task_type") or "") == "backup"
        and common._session_state(task) in _OPEN_SESSION_STATES
        and point_ids & _base_and_ancestors(task)
    ]


def ensure_nothing_builds_on(points: list[dict[str, Any]], *, what: str, backup_id: str) -> None:
    building = sessions_building_on(points)
    task = building[0] if building else {}
    kind = "Backup copy" if (task.get("parameters") or {}).get("copy_job") else "Backup"
    common._ensure(
        not building,
        409,
        "backup_chain_in_use",
        f"{kind} session {task.get('id')} is writing an incremental backup onto the restore points of this backup chain; "
        f"delete the {what} once that session has finished",
        backup_id=backup_id,
        session_id=task.get("id"),
    )


def _append_task_log(task: dict[str, Any], *, level: str, message: str, component: str = "engine", **extra: Any) -> None:
    logs = task.get("logs") if isinstance(task.get("logs"), list) else []
    entry = {
        "timestamp": utc_now(),
        "level": level,
        "component": component,
        "message": message,
    }
    entry.update(extra)
    task["logs"] = [*logs, entry]


def _session_vm_names(task: dict[str, Any]) -> tuple[str | None, str | None]:
    """The VM a session acts on, and (restores only) the VM it came from.

    A backup task names the VM it protects in ``parameters.vm_name``; a restore
    task names the VM it *creates* in ``parameters.target_vm_name`` and the VM
    the restore point was taken from in ``parameters.source_vm_name``. Neither
    is reachable from ``resource_external_id`` alone (that is an opaque moref),
    so the console had nothing but the job name to show in a "Virtual machine"
    column -- which is why it used to render the job name there, and "-" for a
    restore, which has no job at all.
    """
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if str(task.get("task_type") or "") == "restore":
        target = str(parameters.get("target_vm_name") or "").strip() or None
        source = str(parameters.get("source_vm_name") or "").strip() or None
        return target or source, source
    return str(parameters.get("vm_name") or "").strip() or None, None


def _replication_report(task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """What a replication session did to its replica: ``mode`` is create,
    incremental, rebuild or up_to_date once it finished, null before."""
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    applied = result.get("applied_point_ids")
    return {
        "mode": result.get("mode") if result.get("operation") == "replication" else None,
        "source_job_id": result.get("source_job_id") or parameters.get("source_job_id"),
        "source_job_name": result.get("source_job_name") or parameters.get("source_job_name"),
        "restore_point_id": result.get("restore_point_id"),
        "restore_point_created_at": result.get("restore_point_created_at"),
        "applied_point_ids": list(applied) if isinstance(applied, list) else [],
        "target_inventory_name": result.get("target_inventory_name") or parameters.get("target_inventory_name"),
        "target_host_name": result.get("target_host_name"),
        "replica_vm_name": result.get("replica_vm_name") or parameters.get("replica_name"),
        "attempts": result.get("attempts"),
    }


def _synthetic_full_report(result: dict[str, Any]) -> dict[str, Any] | None:
    if not bool(result.get("synthetic_full")):
        return None
    merged_ids = result.get("merged_restore_point_ids")
    target_id = str(result.get("repository_id") or "")
    source_id = str(result.get("source_repository_id") or "") or target_id
    return {
        "merged_from": common._safe_int(result.get("merged_from")),
        "merged_restore_point_ids": list(merged_ids) if isinstance(merged_ids, list) else [],
        "source_repository_id": source_id or None,
        "source_repository_name": common._repository_name_for(source_id),
        "target_repository_id": target_id or None,
        "target_repository_name": common._repository_name_for(target_id),
        "disk_count": common._safe_int(result.get("disk_count")),
        "logical_bytes": common._safe_int(result.get("logical_bytes")),
        "stored_bytes": common._safe_int(result.get("transferred_bytes")),
    }


def deleted_job_name(task: dict[str, Any]) -> str:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if parameters.get("job_name"):
        return str(parameters["job_name"])
    for line in (task.get("logs") if isinstance(task.get("logs"), list) else [])[:10]:
        match = _JOB_LOG_LINE.match(str((line or {}).get("message") or "")) if isinstance(line, dict) else None
        if match:
            return match.group(1)
    return ""


def _keep_job_name_on_sessions(job: dict[str, Any]) -> None:
    job_id = str(job.get("id") or "")
    name = str(job.get("name") or "")
    if not job_id or not name:
        return
    task_history.keep_job_name(job_id, name)


def _session_job(task: dict[str, Any]) -> dict[str, Any] | None:
    """The job a session ran for, by its ID and name; a deleted one by the name the session kept."""
    if not task.get("job_id"):
        return None
    job_id = str(task["job_id"])
    job = JOBS.get(job_id)
    if job is None:
        return {"id": job_id, "name": deleted_job_name(task) or None, "deleted": True}
    return {"id": job_id, "name": job_records.stored_job_name(job)}


def session_to_dto(task: dict[str, Any], *, include_logs: bool = True) -> dict[str, Any]:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    error = task.get("error") if isinstance(task.get("error"), dict) else {}
    job_dto = _session_job(task)
    vm_name, source_vm_name = _session_vm_names(task)
    finished_at, message = _session_end(task, result)
    dto: dict[str, Any] = {
        "id": task.get("id"),
        "state": common._session_state(task),
        "type": session_type_of(task),
        "job": job_dto,
        "vm_id": task.get("resource_external_id") if str(task.get("resource_type") or "") == "virtual_machine" else None,
        # The VM this session acts on, by name. For a restore this is the VM
        # being created (e.g. "testVM-restore"); source_vm_name is where the
        # restore point came from.
        "vm_name": vm_name,
        "source_vm_name": source_vm_name,
        "started_at": task.get("created_at"),
        "finished_at": finished_at,
        "resolved_backup_type": result.get("resolved_backup_type"),
        "resolved_backup_reason": result.get("resolved_backup_reason"),
        "consistency": result.get("consistency"),
        "consistency_reason": result.get("consistency_reason"),
        # "schedule" only for tasks the JobScheduler enqueued on its own; every
        # other path (Run now/Run full backup, restores, backup-copy) is a
        # human clicking a button, so default to "manual" when unset.
        "triggered_by": task.get("trigger") or "manual",
        "run_id": task.get("run_id"),
        "progress": result.get("progress"),
        "message": message,
        # Best-effort byte counters (see run_vcenter_backup) -- absent/0 for
        # non-vCenter (mock) engines and for restores, which don't track them.
        "processed_bytes": result.get("processed_bytes"),
        "transferred_bytes": result.get("transferred_bytes"),
        "errors": error
        or (
            [{"message": message, **({"detail": result["detail"]} if result.get("detail") else {})}]
            if message and common._session_state(task) == "failed"
            else []
        ),
        "warnings": task.get("warnings") if isinstance(task.get("warnings"), list) else [],
    }
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository_id = str(parameters.get("repository_id") or result.get("repository_id") or "")
    if repository_id:
        repository = REPOSITORIES.get(repository_id)
        dto["repository"] = {
            "id": repository_id,
            "name": (repository or {}).get("name") or parameters.get("repository_name"),
            "exists": repository is not None,
        }
    if parameters.get("vsphere_transport"):
        dto["transport"] = parameters["vsphere_transport"]
        for key, field in (
            ("vsphere_api_source", "api_source"),
            ("vddk_library", "vddk_library"),
            ("vddk_library_file", "vddk_library_file"),
            ("vddk_library_source", "vddk_library_source"),
        ):
            if parameters.get(key):
                dto[field] = parameters[key]
    if result.get("failure_kind"):
        dto["failure_kind"] = result.get("failure_kind")
    if result.get("restore_point_id"):
        dto["restore_point_id"] = result.get("restore_point_id")
        dto["backup_id"] = result.get("backup_id")
    synthetic = _synthetic_full_report(result)
    if synthetic is not None:
        dto["synthetic_full"] = synthetic
    if str(task.get("task_type") or "") == "verify":
        dto["verify"] = result.get("verify")
    if str(task.get("task_type") or "") == "delete":
        dto["delete"] = result.get("delete")
    if conversion_choices.is_conversion(task):
        state = common._session_state(task)
        dto["conversion"] = conversion_stages.view(task, state if state in _TERMINAL_SESSION_STATES else None, finished_at)
    if str(task.get("task_type") or "") == "replication":
        dto["replication"] = _replication_report(task, result)
    if str(task.get("task_type") or "") == "repository-rebuild":
        dto["rebuild"] = result.get("report") if isinstance(result.get("report"), dict) else None
    if str(task.get("task_type") or "") == "file_browse":
        dto["file_browse"] = result.get("file_browse") if isinstance(result.get("file_browse"), dict) else {}
        dto["restore_point_id"] = parameters.get("point_id")
    # A session's log is the bulk of its DTO (task_pool appends a line per
    # progress update), so list callers that only need the row can drop it and
    # read GET /sessions/{id}/log on demand instead.
    if include_logs:
        dto["logs"] = task.get("logs") if isinstance(task.get("logs"), list) else []
    return dto


_COPY_MARKS = ("copy_job", "copy_mode")


def session_type_of(task: dict[str, Any]) -> str | None:
    task_type = task.get("task_type")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if task_type == "backup" and any(parameters.get(name) for name in _COPY_MARKS):
        return "backup-copy"
    return task_type


_UNSET = [None, False, "", 0]
_NOT_LISTED = {"result.disks": 0, "result.vm_config": 0}


def _session_filters(
    *, job_name: str | None, session_type: str | None, run_id: str | None, since: str | None = None
) -> tuple[dict[str, Any], Callable[[dict[str, Any]], bool]]:
    query: dict[str, Any] = {}
    checks: list[Callable[[dict[str, Any]], bool]] = []
    if session_type:
        common._ensure(
            session_type in SESSION_TYPES,
            422,
            "invalid_argument",
            f"type must be one of: {', '.join(SESSION_TYPES)}",
            type=session_type,
        )
        query["task_type"] = session_type
        if session_type == "backup":
            query.update({f"parameters.{name}": {"$in": _UNSET} for name in _COPY_MARKS})
        elif session_type == "backup-copy":
            query["task_type"] = "backup"
            query["$or"] = [{f"parameters.{name}": {"$nin": _UNSET}} for name in _COPY_MARKS]
        checks.append(lambda task: session_type_of(task) == session_type)
    if run_id:
        query["run_id"] = run_id
        checks.append(lambda task: str(task.get("run_id") or "") == run_id)
    if job_name:
        lowered = job_name.lower()
        job_ids = {job_id for job_id, job in catalog_entries(JOBS) if job_records.stored_job_name(job).lower() == lowered}
        query["job_id"] = {"$in": sorted(job_ids)}
        checks.append(lambda task: str(task.get("job_id") or "") in job_ids)
    cutoff = server_time.time_bound(since, "since")
    if cutoff is not None:
        query["created_at"] = {"$gte": cutoff.isoformat()}
        checks.append(lambda task: _started_after(task, cutoff))
    return query, lambda task: all(check(task) for check in checks)


def _name_only_in_log(task: dict[str, Any]) -> bool:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    return bool(task.get("job_id")) and str(task["job_id"]) not in JOBS and not parameters.get("job_name")


def _without_message(task: dict[str, Any]) -> bool:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    return not result.get("message") and common._session_state(task) in _TERMINAL_SESSION_STATES


def with_needed_logs(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bare = [task for task in tasks if "logs" not in task]
    logs = {
        **task_history.logs_of([str(task["id"]) for task in bare if _without_message(task)], with_message=_STOPPED_BEFORE_START_LINE),
        **task_history.logs_of([str(task["id"]) for task in bare if _name_only_in_log(task)]),
    }
    return [{**task, "logs": logs[str(task["id"])]} if str(task.get("id") or "") in logs else task for task in tasks]


def _sessions(
    query: dict[str, Any],
    matches: Callable[[dict[str, Any]], bool],
    *,
    skip: int = 0,
    limit: int | None = None,
    include_logs: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    def build(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [session_to_dto(task, include_logs=include_logs) for task in with_needed_logs(tasks)]

    def from_memory() -> tuple[list[dict[str, Any]], int]:
        tasks = sorted(filter(matches, TASKS.all_known()), key=common._sort_key, reverse=True)
        return build(tasks[skip:] if limit is None else tasks[skip : skip + limit]), len(tasks)

    fields = _NOT_LISTED if include_logs else {**_NOT_LISTED, **task_history.NO_LOGS}
    return task_history.page(query, skip=skip, limit=limit, fields=fields, build=build, otherwise=from_memory)


def list_sessions(
    *,
    job_name: str | None = None,
    session_type: str | None = None,
    run_id: str | None = None,
    include_logs: bool = True,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    query, matches = _session_filters(job_name=job_name, session_type=session_type, run_id=run_id)
    return _sessions(query, matches, limit=limit, include_logs=include_logs)[0]


def _sessions_link(path_params: dict[str, Any], limit: int, offset: int) -> str:
    """A ready-to-follow URL for another page of the same query."""
    query = {key: value for key, value in path_params.items() if value not in (None, "")}
    query["limit"] = limit
    query["offset"] = offset
    return f"{SESSIONS_PATH}?{urlencode(query)}"


def _started_after(task: dict[str, Any], cutoff: datetime) -> bool:
    """Whether a session starts at or after ``cutoff``.

    A session whose timestamp cannot be parsed is kept: a ``since`` filter is there
    to shrink a response, and silently dropping records the console would
    otherwise show is the one failure mode worse than sending too many.
    """
    try:
        return server_time._parse_dt(task.get("created_at")) >= cutoff
    except (TypeError, ValueError):
        return True


def list_sessions_page(
    *,
    job_name: str | None = None,
    session_type: str | None = None,
    run_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    since: str | None = None,
) -> dict[str, Any]:
    """One newest-first page of the session list, with the unpaged match count.

    The page comes from the database, with the records the memory holds in place
    of the stored ones, and only its sessions are built. Without a database, or
    while it does not answer, the sessions in the memory are filtered and sorted
    instead. Items here carry no ``logs`` (GET /sessions/{id}/log serves those
    per session).

    The envelope is what lets a client fetch only what it needs rather than
    walking the whole history in chunks: ``total`` is the unpaged match count,
    ``page``/``pages`` locate this slice, and ``next``/``prev`` are ready-made
    URLs for the neighbouring pages (null at either end). ``since`` narrows the
    match set itself -- the console asks for the window it actually renders
    instead of paging back through years of runs to build a 14-day chart.
    """
    query, matches = _session_filters(job_name=job_name, session_type=session_type, run_id=run_id, since=since)
    start = max(0, offset)
    items, total = _sessions(query, matches, skip=start, limit=limit)

    # With no limit the whole match set is one page -- saying "page 1 of 1" is
    # truer than reporting a page size the caller never asked for.
    per_page = limit if limit is not None else total
    pages = 1 if not limit else max(1, math.ceil(total / limit))
    page = 1 if not limit else (start // limit) + 1
    has_next = start + len(items) < total
    has_prev = start > 0

    link_params = {"job": job_name, "type": session_type, "run_id": run_id, "since": since}
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": start,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "has_next": has_next,
        "has_prev": has_prev,
        "next": _sessions_link(link_params, limit, start + len(items)) if (has_next and limit) else None,
        "prev": _sessions_link(link_params, limit, max(0, start - limit)) if (has_prev and limit) else None,
    }


def get_session(session_id: str) -> dict[str, Any]:
    task = common.stored_record(TASKS, session_id, label="Session")
    return session_to_dto(task)


def get_session_log(session_id: str) -> dict[str, Any]:
    task = common.stored_record(TASKS, session_id, label="Session")
    return {
        "id": task.get("id"),
        "logs": task.get("logs") if isinstance(task.get("logs"), list) else [],
    }


def _session_end(task: dict[str, Any], result: dict[str, Any]) -> tuple[Any, Any]:
    finished_at = result.get("finished_at")
    message = result.get("message")
    if common._session_state(task) not in _TERMINAL_SESSION_STATES:
        return finished_at, message
    if not finished_at and task.get("updated_at"):
        try:
            finished_at = server_time._parse_dt(task.get("updated_at")).isoformat()
        except ValueError:
            finished_at = task.get("updated_at")
    logs = task.get("logs") if isinstance(task.get("logs"), list) else []
    if not message and any(
        isinstance(entry, dict) and entry.get("message") == _STOPPED_BEFORE_START_LINE for entry in logs
    ):
        message = STOPPED_BEFORE_START_MESSAGE
    return finished_at, message


def follows_platform_task(task: dict[str, Any]) -> bool:
    """A Proxmox VE backup or restore whose PVE task had started, or was being started: the task runs on in PVE without
    the server, and the session follows it again when it runs once more, by its UPID or by looking for it."""
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    run = result.get("pve_run") if isinstance(result.get("pve_run"), dict) else {}
    started = bool(run.get("upid")) or run.get("state") == "starting"
    return str(task.get("task_type") or "") in ("backup", "restore") and started


def _already_finished(task: dict[str, Any]) -> dict[str, Any]:
    return {"id": task["id"], "state": common._session_state(task), "message": "Session is already finished"}


def stop_session(session_id: str, *, force: bool = False) -> dict[str, Any]:
    if TASKS.in_memory(session_id) is None:
        ended = common.stored_record(TASKS, session_id, label="Session")
        if common._session_state(ended) in _TERMINAL_SESSION_STATES:
            return _already_finished(ended)
    # Under the lock the pool claims sessions with: a session is stopped in the queue or it runs, never both
    with TASK_LOCK:
        stored = common.stored_record(TASKS, session_id, label="Session")
        current_state = common._session_state(stored)
        if current_state in _TERMINAL_SESSION_STATES:
            return _already_finished(stored)
        task = dict(stored)
        task["logs"] = list(stored["logs"]) if isinstance(stored.get("logs"), list) else []
        task["updated_at"] = utc_now()
        waits = current_state == "queued"
        if waits and not follows_platform_task(stored):
            task["status"] = "stopped"
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            task["result"] = {**result, "message": STOPPED_BEFORE_START_MESSAGE, "finished_at": utc_now()}
            _append_task_log(task, level="warn", message=_STOPPED_BEFORE_START_LINE, component="session")
        else:
            # A queued session whose PVE task still runs has to start once more, to end that task
            task["status"] = "queued" if waits else "stopping"
            task["cancel_requested"] = True
            _append_task_log(
                task,
                level="warn",
                message="Forced stop requested for running session" if force else "Stop requested for running session",
                component="session",
                force=force,
            )
            # The session reads the request from the memory, so it stops also while the database does not answer
            TASKS[session_id] = task
        persist_task(task)
        return {
            "id": task["id"],
            "state": common._session_state(task),
            "message": "Stop requested",
        }


# Why a session was asked to stop, when no user asked for it.
SERVER_STOP = "server_stop"


def stop_with_server(session_id: str) -> bool:
    """Ask a running session to stop because the server does, and answer whether the server should wait for its end.

    One that follows a Proxmox VE task is left alone: the task runs on without the server, and the next start follows
    it again."""
    with TASK_LOCK:
        stored = TASKS.known(session_id)
        if not isinstance(stored, dict):
            return False
        if stored.get("cancel_requested") or common._session_state(stored) in _TERMINAL_SESSION_STATES:
            return True
        if follows_platform_task(stored):
            return False
        task = {**stored, "status": "stopping", "cancel_requested": True, "cancel_reason": SERVER_STOP, "updated_at": utc_now()}
        _append_task_log(task, level="warn", message="The server is being stopped, so the session stops too", component="session")
        TASKS[session_id] = task
        try:
            persist_task(task)
        except Exception as exc:
            LOGGER.warning("Could not save that session %s stops with the server: %s", session_id, exc)
        return True


def stops_with_server(task: dict[str, Any]) -> bool:
    return task.get("cancel_reason") == SERVER_STOP


SERVER_STOPPED = "The server was stopped while this session ran"
SERVER_STOPPED_FAILURE = "server_stopped"
STOP_REQUESTED = "Session stop requested"


def say_server_stopped(result: dict[str, Any]) -> None:
    """Name the stop of the server as the reason, followed by what the session says of its clean-up or its error."""
    said = str(result.get("message") or "")
    rest = said.removeprefix(STOP_REQUESTED)
    result["message"] = f"{SERVER_STOPPED}{rest}" if rest != said or not said else f"{SERVER_STOPPED}: {said}"
    if result.get("failure_kind") in (None, "runtime"):
        result["failure_kind"] = SERVER_STOPPED_FAILURE


def save_claimed_task(task: dict[str, Any]) -> None:
    """Save what was decided for a session after the pool claimed it, and keep a stop requested in the meantime."""
    with TASK_LOCK:
        stored = TASKS.get(str(task.get("id") or ""))
        if isinstance(stored, dict) and stored.get("cancel_requested") and not task.get("cancel_requested"):
            task["cancel_requested"] = True
            task["status"] = stored.get("status")
            known = task.get("logs") if isinstance(task.get("logs"), list) else []
            task["logs"] = [*known, *(entry for entry in stored.get("logs") or [] if entry not in known)]
        persist_task(task)


def _update_session_result(task_id: str, update: dict[str, Any], *, status: str | None = None) -> None:
    fields = _normalize_record(update)
    as_log_entry = bool(fields.pop("log_entry", True))
    with TASK_LOCK:
        stored = TASKS.get(task_id)
        if not stored:
            return
        task = dict(stored)
        if status is not None:
            task["status"] = status
        task["result"] = {**(task.get("result") if isinstance(task.get("result"), dict) else {}), **fields}
        if as_log_entry and fields.get("message"):
            _append_task_log(task, level="info", message=str(fields["message"]), component="engine")
        task["updated_at"] = utc_now()
        TASKS[task_id] = task
    try:
        save_progress(task_id)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Failed to persist verify session progress for '%s': %s", task_id, exc)
