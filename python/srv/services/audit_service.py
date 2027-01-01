# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The audit log: one record for every executed command and every user or
role change, whatever interface it came from (Web UI, CLI, `--output json`
automation or a direct API call), and whether it was allowed, denied or
failed.

Records go to the catalog's ``audit`` collection (memory without a catalog
database) and, one line each, to the server log. Credentials never reach
either: parameters are masked by key and every text is redacted.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cache
from typing import Any
from uuid import uuid4

from bson.errors import BSONError

from python.srv.core.credential_encryption import token_digest
from python.srv.core.logger_conf import redact_text
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    USERS,
    append_audit_record,
    catalog_records,
    query_audit_records,
)

from . import rbac
from .api_errors import api_error
from .engine import server_time

LOGGER = logging.getLogger(__name__)

ALLOWED = "allowed"
DENIED = "denied"
FAILED = "failed"
RESULTS = (ALLOWED, DENIED, FAILED)
KEEP_ALIVE_FUNCTIONS = frozenset({"auth.touch_session"})
SYSTEM_USER = "system"
SERVER_INTERFACE = "scheduler"

MASK = "********"
MAX_TEXT_LENGTH = 256
MAX_ERROR_LENGTH = 1024
MAX_ITEMS = 50
MAX_DEPTH = 6
LIST_LIMIT_DEFAULT = 100
LIST_LIMIT_MAX = 1000

_SENSITIVE_KEY = re.compile(
    r"password|passwd|passphrase|secret|token|accesskey|privatekey|encryptionkey|apikey|credential|"
    r"authorization|cookie|scriptcontent|webhook"
)
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")
_COMMAND_PATTERN = re.compile(r"^[a-z][a-z -]{0,63}$")
# Denials that name an account rather than a function still deny the request.
_DENIAL_CODES = {"permission_denied", "account_disabled", "role_invalid"}
_PATH_TARGETS: dict[str, tuple[str, dict[str, dict[str, Any]] | None]] = {
    "job_id": ("job", JOBS),
    "repository_id": ("repository", REPOSITORIES),
    "inventory_id": ("inventory", HYPERVISORS),
    "backup_id": ("backup", BACKUPS),
    "session_id": ("session", None),
    "user_id": ("user", USERS),
    "role_id": ("role", None),
    "vm_id": ("vm", None),
}


@dataclass(slots=True)
class AuditContext:
    """What the authorization step knows about a request, kept on
    ``request.state.audit`` until the record is written."""

    function_id: str
    user: str | None = None
    user_id: str | None = None
    role: str | None = None
    auth_session_id: str | None = None
    target: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)


def timestamp(moment: datetime | None = None) -> str:
    """UTC, fixed width, so records sort and filter as text."""
    moment = (moment or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def auth_session_ref(token: str | None) -> str | None:
    """A reference to a sign-in session that cannot be used to sign in."""
    return token_digest(token)[:16] if token else None


def _is_sensitive(key: str) -> bool:
    normalized = re.sub(r"[^a-z]", "", key.lower())
    return normalized == "key" or bool(_SENSITIVE_KEY.search(normalized))


def mask(value: Any, *, depth: int = 0) -> Any:
    """``value`` with every credential replaced by a mask: the value of any key
    that names one, and anything in a text that reads like one. Long texts and
    lists are cut short."""
    if depth > MAX_DEPTH:
        return "…"
    if isinstance(value, dict):
        return {
            str(key): MASK if _is_sensitive(str(key)) and item not in (None, "") else mask(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        items = [mask(item, depth=depth + 1) for item in value[:MAX_ITEMS]]
        if len(value) > MAX_ITEMS:
            items.append(f"… {len(value) - MAX_ITEMS} more")
        return items
    if isinstance(value, str):
        text = _URL_CREDENTIALS.sub(rf"\1{MASK}@", redact_text(value))
        return text if len(text) <= MAX_TEXT_LENGTH else f"{text[:MAX_TEXT_LENGTH]}… ({len(text)} characters)"
    return value


def target_from_path(path_params: dict[str, Any]) -> dict[str, Any] | None:
    for param, (kind, records) in _PATH_TARGETS.items():
        value = path_params.get(param)
        if not value:
            continue
        target = {"type": kind, "id": str(value)}
        if kind == "role":
            role = rbac.resolve_role(str(value))
            target["name"] = role.name if role else None
        elif records is not None:
            record = records.get(str(value))
            name = record.get("name") or record.get("job_name") or record.get("vm_name") if record else None
            target["name"] = str(name) if name else None
        return target
    return None


def _target_from_body(
    function_id: str, body: dict[str, Any], answer: Callable[[], dict[str, Any]]
) -> dict[str, Any] | None:
    area, _, action = function_id.partition(".")
    if function_id in ("restore.start", "restore.cross_platform"):
        point = body.get("restore_point_id") or body.get("point_id") or body.get("backup_id") or body.get("backup")
        name = body.get("target_vm_name") or body.get("name")
        return {"type": "restore_point", "id": str(point) if point else None, "name": str(name) if name else None}
    if function_id == "restore.files_browse" and (body.get("restore_point_id") or body.get("point_id")):
        point = body.get("restore_point_id") or body.get("point_id")
        return {"type": "restore_point", "id": str(point), "name": None}
    if action == "create" or function_id == "backup.import":
        item_id = answer().get("id")
        name = answer().get("name") or body.get("name")
        if item_id or name:
            return {"type": area, "id": str(item_id) if item_id else None, "name": str(name) if name else None}
    return None


def session_ids_from(response: dict[str, Any]) -> list[str]:
    for key in ("session_id", "restore_session_id"):
        if isinstance(response.get(key), str) and response[key]:
            return [response[key]]
    items = response.get("items")
    if isinstance(items, list):
        return [str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")]
    return [str(response["id"])] if response.get("id") else []


def interface_of(client_type: str | None) -> str:
    client = (client_type or "").strip().lower()
    return client if client in {"web", "cli"} else "api"


def _error_of(exc: BaseException | None, status: int) -> dict[str, Any] | None:
    if exc is None and status < 400:
        return None
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        inner = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        code = code or inner.get("code")
        message = message or inner.get("message")
    elif detail:
        message = message or str(detail)
    if code is None and exc is not None and exc.__class__.__name__ == "RequestValidationError":
        code, message = "validation_error", "Request validation failed"
    if not message:
        message = exc.__class__.__name__ if exc is not None else f"HTTP {status}"
    return {"code": str(code or ("internal_error" if exc is not None else "http_error")), "message": _error_text(str(message))}


def _error_text(message: str) -> str:
    text = " ".join(_URL_CREDENTIALS.sub(rf"\1{MASK}@", redact_text(message)).split())
    return text if len(text) <= MAX_ERROR_LENGTH else f"{text[:MAX_ERROR_LENGTH]}… ({len(text)} characters)"


def _log_level(function_id: str, result: str) -> int:
    if result == DENIED:
        return logging.WARNING
    function = rbac.FUNCTIONS_BY_ID.get(function_id)
    if result == FAILED and (function is None or function.category != rbac.READ):
        return logging.WARNING
    return logging.INFO


def _error_suffix(status: int | None, error: dict[str, Any] | None) -> str:
    if not error:
        return ""
    status_text = f" status={status}" if status is not None else ""
    return f"{status_text} error={error.get('code')}: {' '.join(str(error.get('message') or '').split())}"


def record(
    *,
    function_id: str,
    result: str,
    user: str | None,
    user_id: str | None = None,
    role: str | None = None,
    target: dict[str, Any] | None = None,
    session_id: str | None = None,
    auth_session_id: str | None = None,
    interface: str = "api",
    command: str | None = None,
    client: str | None = None,
    status: int | None = None,
    error: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write one audit record. Never raises: a catalog that cannot take it
    still gets the server-log line."""
    entry: dict[str, Any] = {
        "id": str(uuid4()),
        "timestamp": timestamp(),
        "user": user,
        "user_id": user_id,
        "role": role,
        "function_id": function_id,
        "target": mask(target) if target else None,
        "result": result,
        "session_id": session_id,
        "auth_session_id": auth_session_id,
        "interface": interface,
        "command": command,
        "client": client,
        "status": status,
        "error": error,
        "parameters": mask(parameters) if parameters else None,
        "details": mask(details) if details else None,
    }
    entry = {key: value for key, value in entry.items() if value is not None}
    try:
        try:
            append_audit_record(entry)
        except (ValueError, OverflowError, TypeError, BSONError) as exc:
            kept = {key: value for key, value in entry.items() if key != "parameters"}
            entry = {**kept, "details": {**entry.get("details", {}), "parameters_not_kept": str(exc)[:MAX_TEXT_LENGTH]}}
            append_audit_record(entry)
    except Exception as exc:
        LOGGER.warning("Could not write audit record %s to the catalog: %s", entry["id"], exc)
    target_text = ""
    if target:
        target_text = f" target={target.get('type')}:{target.get('name') or target.get('id')}"
    LOGGER.log(
        _log_level(function_id, result),
        "Audit: %s user=%s role=%s function=%s%s result=%s%s%s",
        entry["interface"],
        user or "-",
        role or "-",
        function_id,
        mask(target_text),
        result,
        f" session={session_id}" if session_id else "",
        _error_suffix(status, error) if result != ALLOWED else "",
    )
    return entry


def job_target(job: dict[str, Any]) -> dict[str, Any]:
    name = job.get("name")
    return {"type": "job", "id": str(job.get("id") or ""), "name": str(name) if name else None}


def record_server_start(
    *,
    function_id: str,
    target: dict[str, Any] | None,
    trigger: str,
    session_ids: list[str] | None = None,
    error: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    ids = [str(session_id) for session_id in session_ids or [] if session_id]
    if not ids and error is None:
        return None
    extra: dict[str, Any] = {"trigger": trigger, **(details or {})}
    if len(ids) > 1:
        extra["session_ids"] = ids
    return record(
        function_id=function_id,
        result=FAILED if error is not None else ALLOWED,
        user=SYSTEM_USER,
        target=target,
        session_id=ids[0] if ids else None,
        interface=SERVER_INTERFACE,
        error={"code": str(error.get("code") or "internal_error"), "message": mask(str(error.get("message") or ""))} if error else None,
        details=extra,
    )


_HIGH, _LOW = rb"\\u[dD][89abAB][0-9a-fA-F]{2}", rb"\\u[dD][c-fC-F]"
_LONE_SURROGATE = re.compile(rb"%b(?!%b)|(?<!%b)%b|\xed[\xa0-\xbf]" % (_HIGH, _LOW, _HIGH, _LOW))


def may_hold_surrogates(raw: bytes) -> bool:
    return bool(_LONE_SURROGATE.search(raw)) or rb"\\u" in raw or not json.detect_encoding(raw).startswith("utf-8")


def _json_body(raw: bytes | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if may_hold_surrogates(raw):
            parsed = json.loads(json.dumps(parsed, ensure_ascii=False).encode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _shown_name(name: str) -> str:
    text = "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in name[:MAX_TEXT_LENGTH])
    return text if len(name) <= MAX_TEXT_LENGTH else f"{text}… ({len(name)} characters)"


def record_request(
    *,
    function_id: str,
    context: AuditContext | None,
    headers: Any,
    client: str | None,
    query: dict[str, Any],
    body: bytes | None,
    status: int,
    response_body: bytes | None,
    exc: BaseException | None,
    method: str | None = None,
) -> dict[str, Any] | None:
    """The audit record of one API request, from what the request handler saw.
    Requests without a signed-in user are not recorded, except sign-ins.
    Only a read can be a background refresh: a POST is recorded whatever its headers say."""
    function = rbac.FUNCTIONS_BY_ID.get(function_id)
    if function is None:
        return None
    request_body = _json_body(body)

    @cache
    def answer() -> dict[str, Any]:
        """The answer of the request, read only for a record that needs something of it: a list can be long."""
        return _json_body(response_body) if exc is None else {}

    if function_id == "auth.login":
        # Only the first step of a sign-in with a code: the second request says
        # how it ended, and every ordinary sign-in would read as a failure.
        if getattr(exc, "code", None) == "totp_required":
            return None
        name = str(request_body.get("name") or "").strip()
        response = answer()
        user = response.get("user") if isinstance(response.get("user"), dict) else _user_named(name)
        context = AuditContext(
            function_id,
            user=_shown_name(name) or None,
            user_id=(user or {}).get("id"),
            role=(user or {}).get("role"),
            auth_session_id=auth_session_ref(response.get("token")),
            details={"recovery_codes_left": response["recovery_codes_left"]} if "recovery_codes_left" in response else {},
        )
    if context is None or not context.user:
        return None

    code = getattr(exc, "code", None)
    if exc is None and status < 400:
        result = ALLOWED
    elif code in _DENIAL_CODES:
        result = DENIED
    else:
        result = FAILED
    refresh = is_background_refresh(headers) and (method or "GET").upper() in ("GET", "HEAD")
    if result == ALLOWED and function.category == rbac.READ and refresh:
        return None
    if result == ALLOWED and function_id in KEEP_ALIVE_FUNCTIONS:
        return None

    target = context.target
    if target is None:
        target = _target_from_body(function_id, request_body, answer)
    elif not target.get("name") and answer().get("name"):
        target = {**target, "name": answer().get("name")}

    session_ids = session_ids_from(answer()) if function.starts_session and result == ALLOWED else []
    details = dict(context.details)
    if len(session_ids) > 1:
        details["session_ids"] = session_ids

    parameters = None
    if function.category not in (rbac.READ, rbac.SELF_SERVICE):
        parameters = {**({"query": query} if query else {}), **({"body": request_body} if request_body else {})}

    command = str(headers.get("x-abr-command") or "").strip().lower()
    entry = record(
        function_id=function_id,
        result=result,
        user=context.user,
        user_id=context.user_id,
        role=context.role,
        target=target,
        session_id=session_ids[0] if session_ids else None,
        auth_session_id=context.auth_session_id,
        interface=interface_of(headers.get("x-client-type")),
        command=command if _COMMAND_PATTERN.fullmatch(command) else None,
        client=client,
        status=status,
        error=_error_of(exc, status) if result != ALLOWED else None,
        parameters=parameters or None,
        details=details or None,
    )
    if result == ALLOWED:
        try:
            from python.srv.services.notification_detectors import privileged_action

            privileged_action(entry)
        except Exception:
            LOGGER.exception("Could not report %s to the notifications", function_id)
    return entry


def _user_named(name: str) -> dict[str, Any] | None:
    lowered = name.lower()
    return next((user for user in catalog_records(USERS) if str(user.get("name") or "").lower() == lowered), None)


def is_background_refresh(headers: Any) -> bool:
    """A read the client repeats on its own (the Web UI's background refresh,
    the CLI's progress polling) rather than one a user asked for."""
    return str(headers.get("x-abr-refresh") or "").strip().lower() in {"1", "true", "yes"}


def list_records(
    *,
    limit: int | None = None,
    offset: int = 0,
    user: str | None = None,
    function: str | None = None,
    result: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Newest-first page of the audit log. ``function`` is a function ID, or an
    area with a trailing dot (``job.``) for all of its functions."""
    limit = max(1, min(limit or LIST_LIMIT_DEFAULT, LIST_LIMIT_MAX))
    query: dict[str, Any] = {}
    if user:
        query["user"] = user.strip()
    if function:
        function = function.strip()
        query["function_id"] = {"$regex": f"^{re.escape(function)}"} if function.endswith(".") else function
    if result:
        if result not in RESULTS:
            raise api_error(422, "invalid_argument", f"result must be one of {', '.join(RESULTS)}.")
        query["result"] = result
    bounds = {
        operator: timestamp(bound)
        for operator, bound in (("$gte", server_time.time_bound(since, "since")), ("$lte", server_time.time_bound(until, "until")))
        if bound
    }
    if bounds:
        query["timestamp"] = bounds
    items, total = query_audit_records(query, offset=offset, limit=limit)
    return {"items": items, "total": total, "limit": limit, "offset": offset}
