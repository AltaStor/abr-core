# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    JOBS,
    SESSIONS,
    TASKS,
    audit_timestamp_at,
    catalog_records,
    count_audit_records,
    load_system_state,
    login_session_expired,
    persist_system_state,
    remove_audit_records_before,
    remove_login_sessions,
    remove_tasks,
)
from python.srv.core.server_defaults import env_int
from python.srv.core.storage_tool import is_s3_repository
from python.srv.core.utils import utc_now
from python.srv.services.api_errors import api_error

logger = logging.getLogger(__name__)

FINISHED_STATES = {"completed", "failed", "stopped", "canceled", "cancelled"}
SETTINGS_ID = "history"
SWEEP_STATE_ID = "history_sweep"
DEFAULTS = {"session_days": 90, "session_count": 10_000, "audit_days": 365, "audit_count": 500_000}
RANGES = {
    "session_days": (7, 3650),
    "session_count": (1_000, 100_000),
    "audit_days": (30, 3650),
    "audit_count": (10_000, 10_000_000),
}
MEANINGS = {
    "session_days": "the days a finished session is kept",
    "session_count": "the most sessions kept",
    "audit_days": "the days an audit record is kept",
    "audit_count": "the most audit records kept",
}

_sweep_lock = threading.Lock()
_change_lock = threading.Lock()
_sweep_requested = threading.Event()


def _moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _result(task: dict[str, Any]) -> dict[str, Any]:
    return task.get("result") if isinstance(task.get("result"), dict) else {}


def _parameters(task: dict[str, Any]) -> dict[str, Any]:
    return task.get("parameters") if isinstance(task.get("parameters"), dict) else {}


def session_ended_at(task: dict[str, Any]) -> datetime | None:
    for value in (_result(task).get("finished_at"), task.get("finished_at"), task.get("created_at")):
        moment = _moment(value)
        if moment is not None:
            return moment
    return None


def _registered_folders() -> set[str]:
    folders: set[str] = set()
    for point in catalog_records(BACKUPS):
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        paths = [
            artifact.get("manifest_path"),
            artifact.get("session"),
            *(disk.get("abr_path") for disk in artifact.get("disks") or [] if isinstance(disk, dict)),
        ]
        for path in paths:
            folders.update(re.split(r"[\\/]", str(path or "")))
    return folders


def _repository_readable(repository: dict[str, Any], readable: dict[str, bool]) -> bool:
    from python.srv.services.share_mount import unmounted_share_message

    key = str(repository.get("id") or "")
    if key not in readable:
        try:
            folder = Path(str(repository.get("path") or "").strip())
            readable[key] = unmounted_share_message(repository) is None and folder.is_dir() and any(folder.iterdir())
        except OSError:
            readable[key] = False
    return readable[key]


def _leaves_chain_data(
    task: dict[str, Any], chains: set[tuple[str, str]], registered: set[str], readable: dict[str, bool]
) -> bool:
    from python.srv.services.backup_catalog import _interrupted_task_output_location

    if str(task.get("task_type") or "") != "backup":
        return False
    if (str(task.get("job_id") or ""), str(task.get("resource_external_id") or "")) not in chains:
        return False
    location = _interrupted_task_output_location(task)
    if location is None:
        return False
    repository, output = location
    if is_s3_repository(repository):
        return _result(task).get("failure_kind") in {"interrupted", "ended_by_import"}
    if str(task.get("id") or "") in registered:
        return False
    if not _repository_readable(repository, readable):
        return True
    return Path(output).exists()


def _owes_work(
    task: dict[str, Any], chains: set[tuple[str, str]], registered: set[str], readable: dict[str, bool]
) -> bool:
    from python.srv.core.task_pool import task_in_flight
    from python.srv.services.backup_catalog import (
        _task_backup_snapshot,
        task_access_lock,
    )

    task_id = str(task.get("id") or "")
    result = _result(task)
    left = result.get("left_session_data")
    return (
        str(task.get("status") or "") not in FINISHED_STATES
        or task_in_flight(task_id)
        or _task_backup_snapshot(task) is not None
        or (isinstance(left, dict) and bool(str(left.get("path") or "").strip()))
        or task_access_lock(task) is not None
        or bool(result.get("swap_plan"))
        or bool(result.get("staging_vm_id"))
        or _leaves_chain_data(task, chains, registered, readable)
    )


def _referenced_by_jobs() -> set[str]:
    referenced: set[str] = set()
    for job in catalog_records(JOBS):
        referenced.update(str(job.get(key) or "") for key in ("last_session_id", "last_task_id"))
        for key in ("last_run", "last_verify"):
            run = job.get(key) if isinstance(job.get(key), dict) else {}
            referenced.update(str(item) for item in run.get("session_ids") or [])
        replica = job.get("replica") if isinstance(job.get("replica"), dict) else {}
        referenced.add(str(replica.get("created_by_session") or ""))
    return referenced


def _restore_point_sessions() -> tuple[set[str], set[tuple[str, str]]]:
    sessions: set[str] = set()
    chains: set[tuple[str, str]] = set()
    for point in catalog_records(BACKUPS):
        origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
        sessions.add(str(origin.get("task_id") or ""))
        chains.add((str(point.get("job_id") or ""), str(point.get("vm_id") or "")))
    return sessions, chains


_OVERVIEW_FIELDS = dict.fromkeys(
    (
        "id", "status", "task_type", "job_id", "hypervisor_id", "resource_external_id", "created_at", "finished_at",
        "result.finished_at", "result.pve_run.vmid", "result.pve_run.vzdump_ok", "result.pve_run.finished_at",
        "retried_by", "parameters.retry_of", "parameters.requires_task_id",
    ),
    1,
)


class _Overview:
    def __init__(self, tasks: Iterable[dict[str, Any]]) -> None:
        self.ended: dict[str, datetime | None] = {}
        self.links: dict[str, list[str]] = {}
        self._newest: dict[tuple[str, ...], tuple[str, str]] = {}
        self._newest_finished: dict[tuple[str, ...], tuple[str, str]] = {}
        self._newest_vzdump: dict[tuple[str, str], tuple[str, str]] = {}
        self._replication: dict[str, list[tuple[str, str]]] = {}
        for task in tasks:
            self._add(task)

    def _add(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        self.ended[task_id] = session_ended_at(task)
        links = _linked_sessions(task)
        if links:
            self.links[task_id] = links
        key = tuple(
            str(task.get(field) or "") for field in ("task_type", "job_id", "hypervisor_id", "resource_external_id")
        )
        created = str(task.get("created_at") or "")
        if key not in self._newest or created > self._newest[key][0]:
            self._newest[key] = (created, task_id)
        if str(task.get("status") or "") in FINISHED_STATES and (
            key not in self._newest_finished or created > self._newest_finished[key][0]
        ):
            self._newest_finished[key] = (created, task_id)
        if key[0] == "replication":
            self._replication[key[1]] = sorted([*self._replication.get(key[1], []), (created, task_id)])[-2:]
        run = _result(task).get("pve_run")
        if isinstance(run, dict) and run.get("vzdump_ok"):
            vm_key = (str(task.get("hypervisor_id") or ""), str(run.get("vmid") or ""))
            finished = str(run.get("finished_at") or "")
            if vm_key not in self._newest_vzdump or finished > self._newest_vzdump[vm_key][0]:
                self._newest_vzdump[vm_key] = (finished, task_id)

    def newest_sessions(self) -> set[str]:
        newest = [*self._newest.values(), *self._newest_finished.values(), *self._newest_vzdump.values()]
        for runs in self._replication.values():
            newest.extend(runs)
        return {task_id for _moment_text, task_id in newest}

    def over_count(self, count: int) -> set[str]:
        if not count:
            return set()
        dated = sorted(((ended, task_id) for task_id, ended in self.ended.items() if ended is not None), reverse=True)
        return {task_id for _ended, task_id in dated[count:]}


def _linked_sessions(task: dict[str, Any]) -> list[str]:
    parameters = _parameters(task)
    links = (task.get("retried_by"), parameters.get("retry_of"), parameters.get("requires_task_id"))
    return [str(value) for value in links if value]


def _as_chosen(task: dict[str, Any]) -> dict[str, Any]:
    return task if TASKS.in_memory(str(task["id"])) is task else {"updated_at": task.get("updated_at")}


def sessions_to_remove(
    tasks: Iterable[dict[str, Any]], cutoff: datetime | None, count: int = 0
) -> dict[str, dict[str, Any]]:
    if cutoff is None and not count:
        return {}
    overview = _Overview(tasks)
    over_count = overview.over_count(count)
    if cutoff is None and not over_count:
        return {}
    point_sessions, chains = _restore_point_sessions()
    kept = _referenced_by_jobs() | point_sessions | overview.newest_sessions()
    due = [
        task_id
        for task_id, ended in overview.ended.items()
        if task_id and task_id not in kept and ended is not None and (task_id in over_count or (cutoff is not None and ended < cutoff))
    ]
    if not due:
        return {}
    registered = _registered_folders()
    readable: dict[str, bool] = {}
    chosen = {
        str(task["id"]): _as_chosen(task)
        for task in task_history.whole(due)
        if not _owes_work(task, chains, registered, readable)
    }
    pending = [task_id for task_id in overview.links if task_id not in chosen]
    while pending:
        for linked in overview.links.get(pending.pop(), []):
            if chosen.pop(linked, None) is not None:
                pending.append(linked)
    return chosen


def _cutoff(now: datetime, days: int) -> datetime | None:
    if not days:
        return None
    try:
        return now - timedelta(days=days)
    except OverflowError:
        return None


def _whole(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def _allowed(name: str, value: int | None) -> bool:
    low, high = RANGES[name]
    return value is not None and (value == 0 or low <= value <= high)


def limits() -> dict[str, int]:
    state = load_system_state(SETTINGS_ID) or {}
    chosen = {name: _whole(state.get(name)) if state.get(name) is not None else default for name, default in DEFAULTS.items()}
    values = {name: value if _allowed(name, value) else DEFAULTS[name] for name, value in chosen.items()}
    if not values["session_days"] and not values["session_count"]:
        values["session_days"], values["session_count"] = DEFAULTS["session_days"], DEFAULTS["session_count"]
    return values


def _refuse(message: str, **fields: Any) -> None:
    raise api_error(422, "invalid_history_settings", message, fields=fields)


def _validated(body: dict[str, Any], current: dict[str, int]) -> dict[str, int]:
    given = {name: body[name] for name in DEFAULTS if name in body and body[name] is not None}
    use_defaults = body.get("use_defaults")
    if use_defaults is not None and not isinstance(use_defaults, bool):
        _refuse("use_defaults must be true or false", use_defaults=use_defaults)
    if use_defaults:
        if given:
            _refuse("use_defaults cannot be given with other limits", **given)
        return dict(DEFAULTS)
    if not given:
        _refuse("Give at least one of session_days, session_count, audit_days and audit_count, or use_defaults")
    values = dict(current)
    for name, raw in given.items():
        value = _whole(raw)
        if not _allowed(name, value):
            low, high = RANGES[name]
            _refuse(f"{name} must be 0 or a whole number from {low:,} to {high:,}: {MEANINGS[name]}, 0 turns this limit off", **{name: raw})
        values[name] = int(value)
    if not values["session_days"] and not values["session_count"]:
        _refuse(
            "session_days and session_count cannot both be 0: sessions are kept in the catalog database, so one of "
            "the two limits must stay on",
            session_days=values["session_days"],
            session_count=values["session_count"],
        )
    return values


def _audit_cutoff(values: dict[str, int], now: datetime, blocked: bool) -> str | None:
    from python.srv.services.audit_service import timestamp

    cutoffs = []
    age = None if blocked else _cutoff(now, values["audit_days"])
    if age is not None:
        cutoffs.append(timestamp(age))
    if values["audit_count"]:
        nth = audit_timestamp_at(values["audit_count"] - 1, newest=True)
        if nth is not None:
            cutoffs.append(nth)
    return max(cutoffs) if cutoffs else None


def _clock_blocked() -> str | None:
    from python.srv.services import clock_guard

    return clock_guard.retention_block()


def _sessions_plan(values: dict[str, int], now: datetime, blocked: bool) -> dict[str, dict[str, Any]]:
    cutoff = None if blocked else _cutoff(now, values["session_days"])
    return sessions_to_remove(task_history.candidates({}, _OVERVIEW_FIELDS), cutoff, values["session_count"])


def _expired_login(now: datetime) -> Any:
    return lambda session: login_session_expired(session, now)


def preview(values: dict[str, int], now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(timezone.utc)
    blocked = _clock_blocked() is not None
    cutoff = _audit_cutoff(values, moment, blocked)
    expired = _expired_login(moment)
    return {
        "sessions": len(_sessions_plan(values, moment, blocked)),
        "audit": count_audit_records(cutoff) if cutoff is not None else 0,
        "login_sessions": sum(1 for session in catalog_records(SESSIONS) if expired(session)),
    }


def prune_sessions(values: dict[str, int], now: datetime, blocked: bool) -> int:
    return remove_tasks(_sessions_plan(values, now, blocked))


def prune_audit(values: dict[str, int], now: datetime, blocked: bool) -> tuple[int, str | None]:
    cutoff = _audit_cutoff(values, now, blocked)
    if cutoff is None:
        return 0, None
    return remove_audit_records_before(cutoff), cutoff


def prune_login_sessions(now: datetime) -> int:
    return remove_login_sessions(_expired_login(now))


def request_sweep() -> None:
    _sweep_requested.set()


def take_sweep_request() -> bool:
    requested = _sweep_requested.is_set()
    _sweep_requested.clear()
    return requested


def sweep_requested() -> bool:
    return _sweep_requested.is_set()


def _record_audit_sweep(removed: dict[str, int], cutoff: str | None) -> None:
    from python.srv.services import audit_service

    audit_service.record(
        function_id="system.history",
        result=audit_service.ALLOWED,
        user=audit_service.SYSTEM_USER,
        interface=audit_service.SERVER_INTERFACE,
        details={
            "trigger": "history-sweep",
            "audit_removed": removed["audit"],
            "audit_cutoff": cutoff,
            "sessions_removed": removed["sessions"],
            "login_sessions_removed": removed["login_sessions"],
        },
    )


def _remember_sweep(moment: datetime, removed: dict[str, int], cutoff: str | None) -> None:
    try:
        persist_system_state(
            {
                "id": SWEEP_STATE_ID,
                "at": moment.isoformat(timespec="seconds"),
                "sessions_removed": removed["sessions"],
                "audit_removed": removed["audit"],
                "audit_cutoff": cutoff,
                "login_sessions_removed": removed["login_sessions"],
            }
        )
    except Exception:
        logger.exception("Could not record the history clean-up in the catalog")


def sweep_history(now: datetime | None = None) -> dict[str, int]:
    with _sweep_lock:
        return _sweep(now)


def _sweep(now: datetime | None) -> dict[str, int]:
    removed = {"sessions": 0, "audit": 0, "login_sessions": 0}
    try:
        values = limits()
    except Exception:
        logger.exception("Could not read the history limits; the history clean-up removed nothing")
        return removed
    moment = now or datetime.now(timezone.utc)
    block = _clock_blocked()
    if block and (values["session_days"] or values["audit_days"]):
        logger.warning("The history clean-up removes nothing by age, only above the record counts: %s", block)
    blocked = block is not None
    cutoff: str | None = None
    try:
        removed["sessions"] = prune_sessions(values, moment, blocked)
    except Exception:
        logger.exception("Could not remove the old session history")
    try:
        removed["audit"], cutoff = prune_audit(values, moment, blocked)
    except Exception:
        logger.exception("Could not remove the old audit history")
    try:
        removed["login_sessions"] = prune_login_sessions(moment)
    except Exception:
        logger.exception("Could not remove the expired login sessions")
    try:
        from python.srv.services import session_manifests

        dropped = session_manifests.forget_manifests_without_points((moment - timedelta(days=1)).isoformat())
        if dropped:
            logger.info("Dropped the catalog's manifests of %d session(s) that left no restore point", dropped)
    except Exception:
        logger.exception("Could not drop the manifests of sessions that left no restore point")
    if removed["audit"]:
        _record_audit_sweep(removed, cutoff)
    _remember_sweep(moment, removed, cutoff)
    if any(removed.values()):
        logger.info(
            "History clean-up removed %d session(s), %d audit record(s) older than %s and %d expired login "
            "session(s); limits: sessions %s day(s) / %s, audit %s day(s) / %s",
            removed["sessions"],
            removed["audit"],
            cutoff or "-",
            removed["login_sessions"],
            values["session_days"],
            values["session_count"],
            values["audit_days"],
            values["audit_count"],
        )
    return removed


def _oldest(records: list[dict[str, Any]]) -> str | None:
    moments = [moment for record in records if (moment := _moment(record.get("created_at"))) is not None]
    return min(moments).isoformat(timespec="seconds") if moments else None


def settings_view() -> dict[str, Any]:
    state = load_system_state(SETTINGS_ID) or {}
    sweep = load_system_state(SWEEP_STATE_ID) or {}
    last = sweep.get("at")
    return {
        **limits(),
        "defaults": dict(DEFAULTS),
        "is_default": all(state.get(name) is None for name in DEFAULTS),
        "updated_at": state.get("updated_at"),
        "updated_by": state.get("updated_by"),
        "sweep_interval_seconds": env_int("BACKUPSERVER_HISTORY_PURGE_SECONDS"),
        "last_sweep_at": last,
        "collections": {
            "sessions": {
                "records": task_history.count(),
                "oldest_at": _oldest(task_history.oldest()),
                "last_sweep_at": last,
                "last_removed": sweep.get("sessions_removed"),
            },
            "audit": {
                "records": count_audit_records(),
                "oldest_at": audit_timestamp_at(0, newest=False),
                "last_sweep_at": last,
                "last_removed": sweep.get("audit_removed"),
                "last_cutoff": sweep.get("audit_cutoff"),
            },
            "login_sessions": {
                "records": len(SESSIONS),
                "oldest_at": _oldest(catalog_records(SESSIONS)),
                "last_sweep_at": last,
                "last_removed": sweep.get("login_sessions_removed"),
            },
        },
    }


def change_limits(body: dict[str, Any], *, user: str | None, dry_run: bool) -> tuple[dict[str, Any], dict[str, int], dict[str, int]]:
    with _change_lock:
        return _change_limits(body, user=user, dry_run=dry_run)


def _change_limits(body: dict[str, Any], *, user: str | None, dry_run: bool) -> tuple[dict[str, Any], dict[str, int], dict[str, int]]:
    current = limits()
    values = _validated(body, current)
    to_remove = preview(values)
    if dry_run:
        view = settings_view()
        view.update(values)
        view["is_default"] = bool(body.get("use_defaults"))
        return {**view, "dry_run": True, "to_remove": to_remove}, current, values
    stored = {name: None for name in DEFAULTS} if body.get("use_defaults") else values
    persist_system_state({"id": SETTINGS_ID, **stored, "updated_at": utc_now(), "updated_by": user})
    request_sweep()
    return {**settings_view(), "dry_run": False, "to_remove": to_remove}, current, values
