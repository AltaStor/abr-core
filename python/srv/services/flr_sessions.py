# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""File-level restore sessions: restore points opened for browsing and downloads.

A session is a record of type file_browse in the session catalog. The user who opened it owns it, and only that
user and administrators see and use it here. Its FLR worker serves the restore point's disks and reads their file
systems; the session passes the worker its owner's commands and keeps a log of what was opened and downloaded.

The record's status takes the catalog's session states: running while the session opens and serves, stopping while
it closes, completed when it was closed or timed out, stopped when the session list stopped it or the server went
down, and failed when it did not open or its worker ended. The session's own state, starting, ready, closing, ended
or failed, is in the result beside the operating systems and volumes found.

While a session is active it reads its restore point's chain as a restore does: retention leaves the chain alone,
deleting it is refused, and an SMB repository's share is neither moved nor unmounted under it. Sessions are limited
per server and per user. A reaper closes a session after its idle time or its lifetime, closes the ones stopped from
the session list, and notices workers that ended. At server start the sessions a stopped server left are marked
ended and their workers' folders removed. The decryption key of a point reaches the worker only, never the record.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from uuid import uuid4

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    REPOSITORIES,
    TASK_LOCK,
    TASKS,
    catalog_records,
    persist_task,
)
from python.srv.core.server_defaults import env_int
from python.srv.core.utils import utc_now
from python.srv.services import rbac
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.backup_mode import restore_point_copied_at, restore_point_taken_at
from python.srv.services.flr_worker import (
    WORKER_PATH_ENV,
    FlrWorker,
    FlrWorkerError,
    WorkerSettings,
    remove_leftovers,
    worker_disks,
)
from python.srv.services.restore_chains import (
    RestoreChainError,
    disk_chains,
    plugin_arguments,
)

LOGGER = logging.getLogger(__name__)

SESSION_TYPE = "file_browse"
OPEN_STATES = ("starting", "ready", "closing")
ACTIVE_STATUSES = ("queued", "running", "stopping")
REAP_SECONDS = 15
CLOSE_SECONDS = 30

# The worker's refusals as API errors.
WORKER_ERRORS = {
    "not_found": (404, "flr_path_not_found"),
    "unknown_volume": (404, "flr_volume_not_found"),
    "not_a_folder": (422, "flr_not_a_folder"),
    "is_a_folder": (422, "flr_is_a_folder"),
    "link_loop": (422, "flr_link_loop"),
    "unreadable_name": (422, "flr_unreadable_name"),
    "not_supported": (422, "flr_not_supported"),
    "bad_request": (422, "invalid_argument"),
    "volume_unreadable": (409, "flr_volume_unreadable"),
    "busy": (409, "flr_session_busy"),
    "cancelled": (409, "flr_cancelled"),
    "broken_pipe": (409, "flr_cancelled"),
    "timeout": (504, "flr_timeout"),
    "stalled": (504, "flr_timeout"),
    "io_error": (502, "flr_read_failed"),
}
ENDED_CODES = ("ended", "closed", "not_open")


@dataclass(frozen=True)
class SessionLimits:
    per_server: int
    per_user: int
    idle_seconds: float
    lifetime_seconds: float

    @classmethod
    def from_environment(cls) -> SessionLimits:
        return cls(
            per_server=env_int("ALTASTOR_FLR_SESSIONS_PER_SERVER"),
            per_user=env_int("ALTASTOR_FLR_SESSIONS_PER_USER"),
            idle_seconds=env_int("ALTASTOR_FLR_IDLE_MINUTES") * 60.0,
            lifetime_seconds=env_int("ALTASTOR_FLR_LIFETIME_HOURS") * 3600.0,
        )


@dataclass
class LiveSession:
    """A session of this server process: its worker, its owner and when it was last used."""

    id: str
    owner_id: str
    owner_name: str
    point_id: str
    opened_at: float = field(default_factory=time.monotonic)
    used_at: float = field(default_factory=time.monotonic)
    state: str = "starting"
    worker: FlrWorker | None = None
    commands: int = 0
    # The downloads, searches and counts that run or wait, oldest first: the worker runs them in this order.
    busy: dict[int, dict[str, Any]] = field(default_factory=dict)
    ending: bool = False
    ended: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)


LIVE: dict[str, LiveSession] = {}
LIVE_LOCK = threading.Lock()
_GUESTFS_FOUND: set[str] = set()
_REAPER: dict[str, Any] = {}
_BUSY_IDS = itertools.count(1)
# The worker's time limit of a search or a count that names none, which the busy state reports.
COMMAND_SECONDS = 60


# ---- the record ----------------------------------------------------------------------------------------------------


def _log_entry(level: str, message: str) -> dict[str, Any]:
    return {"timestamp": utc_now(), "level": level, "component": "flr", "message": message}


def _update(
    session_id: str,
    *,
    status: str | None = None,
    result: Mapping[str, Any] | None = None,
    browse: Mapping[str, Any] | None = None,
    log: str | None = None,
    level: str = "info",
) -> None:
    with TASK_LOCK:
        stored = TASKS.get(session_id)
        if stored is None:
            return
        task = dict(stored)
        if status is not None:
            task["status"] = status
        current = dict(task.get("result") if isinstance(task.get("result"), dict) else {})
        current.update(result or {})
        if browse:
            current["file_browse"] = {**(current.get("file_browse") or {}), **browse}
        task["result"] = current
        if log:
            task["logs"] = [*(task.get("logs") if isinstance(task.get("logs"), list) else []), _log_entry(level, log)]
        task["updated_at"] = utc_now()
        persist_task(task)


def _new_record(
    live: LiveSession, point: Mapping[str, Any], repository: Mapping[str, Any], limits: SessionLimits
) -> dict[str, Any]:
    point_id = str(point.get("id") or "")
    vm_name = str(point.get("vm_name") or point.get("vm_id") or "")
    owner = {"id": live.owner_id, "name": live.owner_name}
    taken = str(restore_point_taken_at(point) or "at an unknown time")
    if restore_point_copied_at(point):
        taken += f" (copied {restore_point_copied_at(point)})"
    return {
        "id": live.id,
        "job_id": None,
        "task_type": SESSION_TYPE,
        "hypervisor_id": point.get("inventory_id"),
        "resource_type": "virtual_machine",
        "resource_external_id": point.get("vm_id") or point_id,
        "status": "running",
        "trigger": "manual",
        "owner": owner,
        "parameters": {
            "point_id": point_id,
            "backup_id": point.get("chain_id"),
            "vm_name": vm_name,
            "repository_id": repository.get("id"),
            "repository_name": repository.get("name"),
        },
        "result": {
            "progress": 0,
            "message": "Opening the restore point",
            "file_browse": {
                "state": "starting",
                "owner": owner,
                "point_created_at": restore_point_taken_at(point),
                "idle_minutes": round(limits.idle_seconds / 60),
                "lifetime_hours": round(limits.lifetime_seconds / 3600),
            },
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [
            _log_entry(
                "info",
                f"{live.owner_name or live.owner_id} opened restore point {point_id} of {vm_name}, taken {taken}, "
                f"from repository {repository.get('name')}",
            )
        ],
    }


# ---- opening -------------------------------------------------------------------------------------------------------


def installed_problem(settings: WorkerSettings) -> str | None:
    """Why this server cannot open sessions, or None when it can."""
    if not Path(settings.plugin).is_file():
        return f"nbdkit-abr-plugin is not at {settings.plugin}"
    if shutil.which(settings.nbdkit, path=WORKER_PATH_ENV["PATH"]) is None:
        return "nbdkit is not installed"
    if settings.python not in _GUESTFS_FOUND:
        try:
            found = subprocess.run(
                [settings.python, "-I", "-c", "import guestfs"], capture_output=True, timeout=60
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            found = False
        if not found:
            return f"{settings.python} has no python3-guestfs"
        _GUESTFS_FOUND.add(settings.python)
    return None


def _repository_of(point: Mapping[str, Any], payload: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """The repository the session reads the point from, a backup copy's when one is given, and the manifest of the
    point there when that is not the one the point records."""
    from python.srv.services.engine import point_records, repository_records

    given_id = str(payload.get("repository_id") or "").strip()
    given_name = str(payload.get("repository") or payload.get("repository_name") or "").strip()
    chosen = None
    if given_id or given_name:
        chosen = repository_records.resolve_repository(name=given_name or None, record_id=given_id or None)
    placement = point_records._select_restore_point_placement(dict(point), chosen)
    repository_id = str(
        (placement or {}).get("repository_id") or (chosen or {}).get("id") or point.get("repository_id") or ""
    )
    repository = REPOSITORIES.get(repository_id)
    if not isinstance(repository, dict):
        raise api_error(
            404, "repository_not_found",
            f"The repository of restore point {point.get('id')} is no longer in the catalog",
            repository_id=repository_id,
        )
    own = repository_id == str(point.get("repository_id") or "") and placement is None
    manifest_path = "" if own else point_records._resolve_restore_manifest_path(dict(point), placement)
    return repository, manifest_path


def _limit_refusal(active: list[LiveSession], owner_id: str, limits: SessionLimits) -> ApiError | None:
    if len(active) >= limits.per_server:
        return api_error(
            409, "flr_session_limit",
            f"This server has {len(active)} file-level restore sessions open, as many as it allows: close one, or "
            "wait for one to time out",
            limit=limits.per_server,
        )
    mine = [live for live in active if live.owner_id == owner_id]
    if len(mine) >= limits.per_user:
        return api_error(
            409, "flr_session_limit",
            f"You have {len(mine)} file-level restore sessions open, as many as a user may: close one first",
            limit=limits.per_user, sessions=[live.id for live in mine],
        )
    return None


def open_session(
    payload: Mapping[str, Any], user: Mapping[str, Any], *, settings: WorkerSettings | None = None
) -> dict[str, Any]:
    """Opens a restore point for browsing: answers at once with the session, which is ready once its worker found
    the volumes. payload names the point (restore_point_id), and may give a backup copy's repository and the
    encryption key."""
    from python.srv.services.engine import encryption_keys, point_records, restore_start

    settings = settings or WorkerSettings.from_environment()
    problem = installed_problem(settings)
    if problem:
        raise api_error(
            503, "flr_not_installed",
            f"File-level restore is not installed on this server: {problem}. Install the altastor-backup-file-restore "
            "package",
        )
    point = point_records._resolve_restore_source_point(dict(payload))
    point_id = str(point.get("id") or "")
    restore_start.ensure_restore_point_available(point)
    repository, manifest_path = _repository_of(point, payload)
    key = encryption_keys.restore_point_key(point, str(payload.get("encryption_key") or ""))
    try:
        chains = disk_chains(point, repository, manifest_path=manifest_path)
        disks = worker_disks(chains, plugin_arguments(repository, chains, key=key))
    except RestoreChainError as exc:
        raise api_error(409, "flr_chain_unreadable", str(exc), restore_point_id=point_id) from None
    if not disks:
        raise api_error(409, "flr_no_disks", f"Restore point {point_id} holds no disk with file systems",
                        restore_point_id=point_id)

    limits = SessionLimits.from_environment()
    owner_id = str(user.get("user_id") or "")
    with LIVE_LOCK:
        refusal = _limit_refusal([live for live in LIVE.values() if live.state in OPEN_STATES], owner_id, limits)
        if refusal is not None:
            raise refusal
        live = LiveSession(id=str(uuid4()), owner_id=owner_id, owner_name=str(user.get("user_name") or ""),
                           point_id=point_id)
        persist_task(_new_record(live, point, repository, limits))
        LIVE[live.id] = live
    LOGGER.info("File-level restore session %s opens restore point %s for %s", live.id, point_id, live.owner_name)
    threading.Thread(target=_open, args=(live, disks, settings), name=f"flr-open-{live.id[:8]}", daemon=True).start()
    return get_session(live.id, user)


def _on_event(session_id: str, event: Mapping[str, Any]) -> None:
    kind = event.get("event")
    if kind == "stage":
        progress = {"disks": 10, "launch": 25, "inspect": 60, "mount": 90}.get(str(event.get("stage")), 0)
        _update(session_id, result={"progress": progress}, browse={"stage": event.get("stage")})
    elif kind == "log":
        level = "warn" if event.get("level") == "warning" else str(event.get("level") or "info")
        _update(session_id, log=str(event.get("message") or ""), level=level)


def _system_name(system: Mapping[str, Any]) -> str:
    """How the log names an operating system: inspection gives Debian's version alone as its product name."""
    if system.get("type") == "windows":
        name = str(system.get("product") or "Windows")
    else:
        distro = str(system.get("distro") or system.get("type") or "an unknown system")
        version = str(system.get("product") or system.get("version") or "")
        name = version if distro.lower() in version.lower() else f"{distro.capitalize()} {version}".strip()
    return name + (f" ({system['hostname']})" if system.get("hostname") else "")


def _volume_line(volume: Mapping[str, Any]) -> str:
    place = volume.get("mountpoint") or (f"{volume['drive']}:" if volume.get("drive") else "") or volume.get("label")
    return f"{volume.get('id')} {volume.get('device')} {volume.get('type')}" + (f" ({place})" if place else "")


def _open(live: LiveSession, disks: list[dict], settings: WorkerSettings) -> None:
    try:
        worker = FlrWorker.start(live.id, settings, on_event=partial(_on_event, live.id))
    except (FlrWorkerError, OSError, ValueError) as exc:
        _end(live, "failed", f"The FLR worker did not start: {getattr(exc, 'message', exc)}", level="error")
        return
    with live.lock:
        abandoned = live.state != "starting"
        if not abandoned:
            live.worker = worker
    if abandoned:
        worker.close()
        return
    try:
        opened = worker.open(disks)
    except FlrWorkerError as exc:
        if live.state == "starting":
            _end(live, "failed", f"The restore point did not open: {exc.message}", level="error")
        return
    with live.lock:
        if live.state != "starting":
            return
        live.state = "ready"
        live.used_at = time.monotonic()
    volumes = opened.get("volumes") or []
    readable = [volume for volume in volumes if volume.get("state") == "mounted"]
    systems = ", ".join(_system_name(system) for system in opened.get("os") or [])
    seconds = (opened.get("seconds") or {}).get("ready")
    _update(
        live.id,
        result={"progress": 100, "message": f"Ready: {len(readable)} of {len(volumes)} volume(s) can be read"},
        browse={"state": "ready", "os": opened.get("os") or [], "volumes": volumes, "kvm": opened.get("kvm"),
                "ready_seconds": seconds},
        log=f"Ready in {seconds} s: {systems or 'no operating system recognized'}; volumes "
            + ("; ".join(_volume_line(volume) for volume in readable) or "none that can be read"),
    )
    for volume in volumes:
        if volume.get("state") != "mounted":
            _update(live.id, log=f"Volume {_volume_line(volume)} cannot be read: {volume.get('reason')}", level="warn")
        for note in volume.get("notes") or []:
            _update(live.id, log=f"Volume {_volume_line(volume)}: {note}")


# ---- the end -------------------------------------------------------------------------------------------------------


def _end(live: LiveSession, status: str, message: str, *, level: str = "info") -> None:
    """Closes the session's worker and records how it ended; a second call waits for the first."""
    with live.lock:
        if live.ending:
            first = False
        else:
            live.ending, first = True, True
            live.state = "closing"
    if not first:
        live.ended.wait(CLOSE_SECONDS * 2)
        return
    _update(live.id, status="stopping", browse={"state": "closing"})
    if live.worker is not None:
        try:
            live.worker.close(CLOSE_SECONDS)
        except Exception:  # noqa: BLE001 - the record must still end
            LOGGER.exception("File-level restore session %s: its worker did not close", live.id)
    final = "failed" if status == "failed" else "ended"
    live.state = final
    _update(
        live.id,
        status=status,
        result={"message": message, "finished_at": utc_now(), **({"progress": 100} if final == "ended" else {})},
        browse={"state": final},
        log=message,
        level=level,
    )
    with LIVE_LOCK:
        LIVE.pop(live.id, None)
    live.ended.set()
    LOGGER.info("File-level restore session %s ended: %s", live.id, message)


def close_session(session_id: str, user: Mapping[str, Any]) -> dict[str, Any]:
    """Closes a session of the user's: the worker stops and the chain is free again."""
    task = _record(session_id, user)
    live = LIVE.get(session_id)
    if live is not None:
        _end(live, "completed", f"Closed by {user.get('user_name') or user.get('user_id')}")
    return _view(TASKS.get(session_id) or task)


def reap_once(now: float | None = None) -> list[str]:
    """Closes the sessions that ran out of idle time or lifetime, those stopped from the session list and those
    whose worker ended; answers which."""
    now = time.monotonic() if now is None else now
    limits = SessionLimits.from_environment()
    reaped = []
    for live in list(LIVE.values()):
        if live.ending:
            continue
        task = TASKS.get(live.id) or {}
        worker = live.worker
        if task.get("cancel_requested"):
            _end(live, "stopped", "Stopped from the session list")
        elif live.state == "ready" and worker is not None and not worker.alive:
            _end(live, "failed", f"The FLR worker ended: {worker.end_message or worker.log_tail(300)}", level="error")
        elif live.state == "ready" and live.commands == 0 and now - live.used_at > limits.idle_seconds:
            _end(live, "completed", f"Closed after {round(limits.idle_seconds / 60)} minutes without a request")
        elif now - live.opened_at > limits.lifetime_seconds:
            hours = round(limits.lifetime_seconds / 3600)
            _end(live, "completed", f"Closed at the end of its lifetime of {hours} hours")
        else:
            continue
        reaped.append(live.id)
    return reaped


def _reap_loop(stop: threading.Event) -> None:
    while not stop.wait(REAP_SECONDS):
        try:
            reap_once()
        except Exception:  # noqa: BLE001 - the reaper must keep running
            LOGGER.exception("The file-level restore session reaper failed; it goes on")


def start() -> None:
    """Starts the reaper, once."""
    if _REAPER.get("thread") is not None and _REAPER["thread"].is_alive():
        return
    stop = threading.Event()
    thread = threading.Thread(target=_reap_loop, args=(stop,), name="flr-reaper", daemon=True)
    _REAPER.update(thread=thread, stop=stop)
    thread.start()


def shutdown() -> None:
    """Stops the reaper and closes every open session, as the server stops."""
    stop = _REAPER.pop("stop", None)
    if stop is not None:
        stop.set()
    _REAPER.pop("thread", None)
    for live in list(LIVE.values()):
        _end(live, "stopped", "The server stopped, and the session with it")


def recover_at_startup(settings: WorkerSettings | None = None) -> int:
    """Marks ended the sessions a server left when it stopped, before anything else treats them as interrupted
    tasks, and removes their workers' folders. Answers how many records it ended."""
    ended = 0
    for task in catalog_records(TASKS):
        if str(task.get("task_type") or "") != SESSION_TYPE or str(task.get("status") or "") not in ACTIVE_STATUSES:
            continue
        message = "The server stopped while the session was open, and the session ended with it"
        _update(
            str(task.get("id")),
            status="stopped",
            result={"message": message, "finished_at": utc_now()},
            browse={"state": "ended"},
            log=message,
            level="warn",
        )
        ended += 1
    settings = settings or WorkerSettings.from_environment()
    try:
        removed = remove_leftovers(settings.base_dir)
    except OSError as exc:
        LOGGER.warning("Could not remove what file-level restore workers left in %s: %s", settings.base_dir, exc)
    else:
        if removed:
            LOGGER.info("Removed the folders of %d file-level restore worker(s) an earlier server left", len(removed))
    return ended


# ---- access --------------------------------------------------------------------------------------------------------


def _may_use(task: Mapping[str, Any], user: Mapping[str, Any]) -> bool:
    owner = task.get("owner") if isinstance(task.get("owner"), dict) else {}
    return str(user.get("role") or "") == rbac.ADMINISTRATOR or (
        bool(owner.get("id")) and str(owner.get("id")) == str(user.get("user_id") or "")
    )


def _record(session_id: str, user: Mapping[str, Any]) -> dict[str, Any]:
    task = TASKS.get(session_id)
    if not isinstance(task, dict) or task.get("task_type") != SESSION_TYPE or not _may_use(task, user):
        # Another user's session does not exist for a user: its files are not theirs to see.
        raise api_error(404, "flr_session_not_found", "File-level restore session not found", session_id=session_id)
    return task


def _view(task: Mapping[str, Any]) -> dict[str, Any]:
    from python.srv.services.engine import session_records

    dto = session_records.session_to_dto(dict(task), include_logs=False)
    if isinstance(dto.get("file_browse"), dict):
        # What holds the session lives in this process only: it is never written to the catalog.
        dto["file_browse"] = {**dto["file_browse"], "busy": _busy_of(LIVE.get(str(task.get("id") or "")))}
    return dto


def get_session(session_id: str, user: Mapping[str, Any]) -> dict[str, Any]:
    return _view(_record(session_id, user))


def list_sessions(user: Mapping[str, Any], *, active_only: bool = True) -> list[dict[str, Any]]:
    """The user's sessions, every user's for an administrator, newest first."""
    tasks = [
        task
        for task in (catalog_records(TASKS) if active_only else task_history.candidates({"task_type": SESSION_TYPE}))
        if task.get("task_type") == SESSION_TYPE
        and _may_use(task, user)
        and (not active_only or str(task.get("status") or "") in ACTIVE_STATUSES)
    ]
    tasks.sort(key=lambda task: str(task.get("created_at") or ""), reverse=True)
    return [_view(task) for task in tasks]


def _live(session_id: str, user: Mapping[str, Any]) -> LiveSession:
    task = _record(session_id, user)
    live = LIVE.get(session_id)
    if live is None or live.state in ("closing", "ended", "failed"):
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        raise api_error(410, "flr_session_ended", f"The session has ended: {result.get('message') or 'closed'}",
                        session_id=session_id)
    if live.state == "starting":
        raise api_error(
            409, "flr_session_not_ready", "The session is still opening its restore point; try again shortly",
            session_id=session_id,
        )
    return live


def ready_record(session_id: str, user: Mapping[str, Any]) -> dict[str, Any]:
    """The record of a ready session of the user's, with the volumes it found."""
    _live(session_id, user)
    return dict(TASKS.get(session_id) or {})


def _busy_of(live: LiveSession | None) -> dict[str, Any] | None:
    """What holds the session now: the oldest of its downloads, searches and counts, or None when it takes requests
    at once."""
    if live is None:
        return None
    with live.lock:
        running = next(iter(live.busy.values()), None)
        return dict(running) if running else None


def _busy_refusal(session_id: str, live: LiveSession, message: str) -> ApiError:
    """The 409 of a request that came while a download runs, naming the download."""
    running = _busy_of(live)
    if running and running.get("request") == "download":
        who = (running.get("user") or {}).get("name")
        message = (
            f"The session is busy with a download of {running.get('filename') or 'an archive'}"
            f"{f' by {who}' if who else ''}, started {running.get('started_at')}: try again when it ends"
        )
    return api_error(409, "flr_session_busy", message, session_id=session_id, **({"busy": running} if running else {}))


@contextlib.contextmanager
def _using(
    session_id: str, user: Mapping[str, Any], busy: dict[str, Any] | None = None
) -> Iterator[FlrWorker]:
    """The session's worker for one request; the session does not idle out while a request runs. A request that
    holds the session for long gives busy, which the session shows while it runs."""
    live = _live(session_id, user)
    key = next(_BUSY_IDS)
    with live.lock:
        live.commands += 1
        live.used_at = time.monotonic()
        if busy is not None:
            busy.update(started_at=utc_now(), user={"id": user.get("user_id"), "name": user.get("user_name")})
            live.busy[key] = busy
    try:
        assert live.worker is not None
        yield live.worker
    except FlrWorkerError as exc:
        if exc.code in ENDED_CODES:
            raise api_error(410, "flr_session_ended", f"The session has ended: {exc.message}",
                            session_id=session_id) from None
        if exc.code == "busy":
            raise _busy_refusal(session_id, live, exc.message) from None
        status, code = WORKER_ERRORS.get(exc.code, (502, "flr_failed"))
        raise api_error(status, code, exc.message, session_id=session_id) from None
    finally:
        with live.lock:
            live.commands -= 1
            live.used_at = time.monotonic()
            live.busy.pop(key, None)


# ---- what a session does -------------------------------------------------------------------------------------------


def volumes(session_id: str, user: Mapping[str, Any]) -> dict[str, Any]:
    with _using(session_id, user) as worker:
        return worker.volumes()


def list_folder(
    session_id: str, user: Mapping[str, Any], volume: str, path: str, *, cursor: str | None = None, limit: int = 1000
) -> dict[str, Any]:
    with _using(session_id, user) as worker:
        return worker.list(volume, path, cursor=cursor, limit=limit)


def entry(session_id: str, user: Mapping[str, Any], volume: str, path: str) -> dict[str, Any]:
    with _using(session_id, user) as worker:
        return worker.entry(volume, path)


def find(
    session_id: str, user: Mapping[str, Any], volume: str, path: str, pattern: str, **limits: Any
) -> dict[str, Any]:
    busy = {"request": "find", "seconds": limits.get("seconds") or COMMAND_SECONDS}
    with _using(session_id, user, busy) as worker:
        return worker.find(volume, path, pattern, **{key: value for key, value in limits.items() if value is not None})


def size(session_id: str, user: Mapping[str, Any], items: list[Mapping[str, str]], **limits: Any) -> dict[str, Any]:
    busy = {"request": "size", "seconds": limits.get("seconds") or COMMAND_SECONDS}
    with _using(session_id, user, busy) as worker:
        return worker.size(items, **{key: value for key, value in limits.items() if value is not None})


def default_format(session_id: str, items: list[Mapping[str, str]]) -> str:
    """zip when every item is on a Windows drive, which keeps no Linux owners or modes, and tar.gz otherwise."""
    task = TASKS.get(session_id) or {}
    browse = (task.get("result") or {}).get("file_browse") or {}
    drives = {volume.get("id") for volume in browse.get("volumes") or [] if volume.get("drive")}
    return "zip" if items and all(item.get("volume") in drives for item in items) else "tar.gz"


def _selection_text(items: list[Mapping[str, str]]) -> str:
    return ", ".join(f"{item.get('volume')}:{item.get('path')}" for item in items)


def archive(
    session_id: str,
    user: Mapping[str, Any],
    items: list[Mapping[str, str]],
    sink: Callable[[bytes], Any],
    *,
    archive_format: str | None = None,
    compression: str = "deflate",
    filename: str | None = None,
) -> dict[str, Any]:
    """Streams a tar.gz or zip of the selection to sink. The session's log names who downloaded what, every path, and
    the session shows the download while it runs, with the bytes of the archive made so far."""
    archive_format = archive_format or default_format(session_id, items)
    who = user.get("user_name") or user.get("user_id")
    busy = {"request": "download", "filename": filename, "format": archive_format, "items": len(items), "bytes": 0}

    def counted(chunk: bytes) -> Any:
        taken = sink(chunk)
        busy["bytes"] += len(chunk)
        return taken

    with _using(session_id, user, busy) as worker:
        _update(session_id, log=f"{who} downloads {len(items)} item(s) as {archive_format}: {_selection_text(items)}")
        try:
            result = worker.archive(items, archive_format, counted, compression=compression)
        except FlrWorkerError as exc:
            _update(session_id, log=f"The download as {archive_format} did not finish: {exc.message}", level="warn")
            raise
        except BaseException as exc:
            _update(session_id, log=f"The download as {archive_format} stopped: {exc}", level="warn")
            raise
    _update(
        session_id,
        log=f"The download as {archive_format} finished: {result.get('files')} file(s), {result.get('data_bytes')} "
            f"bytes of data in {result.get('seconds')} s",
    )
    if result.get("skipped_count") or result.get("error_count"):
        _update(
            session_id,
            log=f"The download left out {result.get('skipped_count')} entry(ies) that the {archive_format} cannot hold and could "
                f"not read {result.get('error_count')}: "
                + ", ".join(item["path"] for item in [*result.get("errors", []), *result.get("skipped", [])][:20]),
            level="warn",
        )
    return result
