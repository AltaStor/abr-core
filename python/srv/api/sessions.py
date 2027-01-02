# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Depends, Query

from python.srv.core.mongo_db_wrapper import TASKS
from python.srv.services import rbac
from python.srv.services.engine import constants, session_records
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings

from ._routing import build_router, register
from .auth_guard import require_session
from .schemas import (
    SessionDTO,
    SessionList,
    SessionLogDTO,
    StopSessionRequest,
    StopSessionResult,
    unset_excluded,
)

router = build_router("/sessions", tag="sessions")


def list_sessions(
    job: str | None = Query(
        default=None,
        description=(
            "Only sessions of the job with this name: the job's name, not its ID, matched whole and case-insensitively "
            "(nightly finds Nightly, night finds nothing). Sessions of a deleted job no longer carry a job and are not matched."
        ),
    ),
    type: str | None = Query(default=None, description="Only sessions of this type: backup, backup-copy (the sessions of backup copy jobs), replication, config-backup, inventory-backup, restore, verify, delete, file_browse (file-level restore) or guest_inspection (the look at a guest before its restore to another platform)"),
    run_id: str | None = Query(
        default=None,
        description="Only the sessions of one run of a job: the run_id of a session, or last_run.id of the job",
    ),
    limit: int | None = Query(
        default=None,
        ge=1,
        le=constants.SESSION_PAGE_LIMIT_MAX,
        description=f"Page size, 1 to {constants.SESSION_PAGE_LIMIT_MAX}, used with offset; omitted, every match is returned",
    ),
    offset: int = Query(
        default=0, ge=0, le=constants.PAGE_POSITION_MAX, description="How many of the newest matching sessions to skip, used with limit"
    ),
    page: int | None = Query(
        default=None,
        ge=1,
        le=constants.PAGE_POSITION_MAX,
        description="Page number from 1, used with per_page; page or per_page given wins over limit and offset",
    ),
    per_page: int | None = Query(
        default=None,
        ge=1,
        le=constants.SESSION_PAGE_LIMIT_MAX,
        description=f"Page size for page, 1 to {constants.SESSION_PAGE_LIMIT_MAX} ({constants.SESSION_PAGE_DEFAULT} when only page is given)",
    ),
    since: str | None = Query(
        default=None,
        description="Only sessions started at or after this ISO 8601 time, for example 2026-10-20T00:00:00Z",
    ),
) -> SessionList:
    """Newest-first page of sessions.

    Two spellings of the same slice: ``limit``/``offset``, or ``page``/
    ``per_page`` for callers that count in pages. Passing ``page`` or
    ``per_page`` wins over the offset pair; ``since`` (an ISO timestamp) narrows
    the match set to runs started at or after it, which is how a client asks for
    only the window it renders instead of walking the whole history.

    Omitting all of them still returns the whole list, so existing clients (and
    `abr session list`) keep working. The envelope always reports ``total`` plus
    ``page``/``pages`` and ``next``/``prev`` links. Items carry no ``logs`` --
    GET /sessions/{id}/log serves those.
    """
    if page is not None or per_page is not None:
        limit = per_page or limit or constants.SESSION_PAGE_DEFAULT
        offset = ((page or 1) - 1) * limit
    return session_records.list_sessions_page(
        job_name=job, session_type=type, run_id=run_id, limit=limit, offset=offset, since=since
    )


def get_session(session_id: str) -> SessionDTO:
    return session_records.get_session(session_id)


def get_session_log(session_id: str) -> SessionLogDTO:
    return session_records.get_session_log(session_id)


def stop_session(
    session_id: str,
    payload: StopSessionRequest = Body(default_factory=StopSessionRequest),
    session: dict = Depends(require_session),
) -> StopSessionResult:
    task = TASKS.get(session_id)
    if isinstance(task, dict) and inventory_backup_settings.is_inventory_backup_task(task):
        rbac.require(session, "inventory_backup.open")
    return session_records.stop_session(session_id, force=bool(unset_excluded(payload).get("force", False)))


register(router, [
    ("", list_sessions, ["GET"], "session.view"),
    ("/{session_id}", get_session, ["GET"], "session.view"),
    ("/{session_id}/log", get_session_log, ["GET"], "session.view"),
    ("/{session_id}/stop", stop_session, ["POST"], "session.stop"),
])
