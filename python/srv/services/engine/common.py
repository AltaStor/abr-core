# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from python.srv.core.mongo_db_wrapper import REPOSITORIES
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine.constants import SESSION_STATES

ASCII_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
# Free-form text fields (paths, hostnames, URLs, descriptions) are allowed any
# printable ASCII character (0x20-0x7E) -- letters, digits, spaces and
# punctuation -- but nothing outside it. This blocks Cyrillic/CJK/emoji and control
# characters (the DB-corrupting input) while still accepting dots, slashes, colons
# and symbols that names cannot use.
PRINTABLE_ASCII_PATTERN = re.compile(r"^[\x20-\x7e]*$")
# External-system credentials (inventory username/password) belong to the target
# platform's own account namespace (e.g. AD/SSO), which can legitimately contain
# Cyrillic or other non-Latin characters -- the orchestrator has no basis to police
# their charset. Only control characters are rejected, since those are what can
# corrupt DB storage; the target platform rejects genuinely invalid credentials
# itself on connect.
NO_CONTROL_CHARS_PATTERN = re.compile(r"^[^\x00-\x1f\x7f]*$")
MAX_NAME_LENGTH = 125
MAX_TEXT_LENGTH = 255
MAX_LONG_TEXT_LENGTH = 1024

LINE_BREAKING_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})


def _sort_key(record: dict[str, Any]) -> tuple[str, str]:
    return str(record.get("created_at") or ""), str(record.get("id") or "")


def _split_csv(raw: str | None) -> list[str]:
    if raw in {None, ""}:
        return []
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _ensure(condition: bool, status_code: int, code: str, message: str, **details: Any) -> None:
    if not condition:
        raise api_error(status_code, code, message, **details)


def _ensure_ascii_name(value: str, *, field: str, code: str) -> None:
    _ensure(
        value == value.strip(),
        400,
        code,
        f"{field} must not start or end with whitespace",
        field=field,
        value=value,
    )
    _ensure(
        len(value) <= MAX_NAME_LENGTH,
        400,
        code,
        f"{field} must be at most {MAX_NAME_LENGTH} characters",
        field=field,
        value=value,
        max_length=MAX_NAME_LENGTH,
    )
    _ensure(
        bool(ASCII_NAME_PATTERN.fullmatch(value)),
        400,
        code,
        f"{field} must use Latin letters, numbers, spaces, dots, underscores, or hyphens",
        field=field,
        value=value,
    )


def _ensure_ascii_text(
    value: str,
    *,
    field: str,
    code: str,
    max_length: int = MAX_TEXT_LENGTH,
    redact: bool = False,
    allow_unicode: bool = False,
) -> None:
    """Validate a free-form text field: reject control characters and cap length.
    Looser than :func:`_ensure_ascii_name` -- punctuation, slashes, colons and
    other printable-ASCII symbols are allowed (so paths, hostnames and URLs
    pass). By default, anything outside printable ASCII (Cyrillic, CJK, emoji,
    control characters) is also rejected; pass ``allow_unicode=True`` for
    external-system credentials, which may legitimately use any script and are
    only checked for control characters. Empty values are treated as "not
    provided" and skipped; required-ness is enforced separately by callers.
    Set ``redact`` for secrets so the offending value is not echoed in errors.
    """
    if not value:
        return
    details: dict[str, Any] = {"field": field, "max_length": max_length}
    if not redact:
        details["value"] = value
    _ensure(
        len(value) <= max_length,
        400,
        code,
        f"{field} must be at most {max_length} characters",
        **details,
    )
    if allow_unicode:
        _ensure(
            bool(NO_CONTROL_CHARS_PATTERN.fullmatch(value)),
            400,
            code,
            f"{field} must not contain control characters",
            **details,
        )
    else:
        _ensure(
            bool(PRINTABLE_ASCII_PATTERN.fullmatch(value)),
            400,
            code,
            f"{field} must use Latin letters, numbers, and standard keyboard symbols "
            f"(no Cyrillic or other non-Latin characters)",
            **details,
        )


def _ensure_description_text(value: str | None, *, field: str, code: str) -> None:
    if not value:
        return
    details: dict[str, Any] = {"field": field, "max_length": MAX_LONG_TEXT_LENGTH, "value": value}
    _ensure(
        len(value) <= MAX_LONG_TEXT_LENGTH,
        400,
        code,
        f"{field} must be at most {MAX_LONG_TEXT_LENGTH} characters",
        **details,
    )
    _ensure(
        not any(unicodedata.category(character) in LINE_BREAKING_CATEGORIES for character in value),
        400,
        code,
        f"{field} must be one line without control characters",
        **details,
    )


def _description_value(payload: dict[str, Any]) -> str | None:
    value = payload.get("description")
    return None if value is None else str(value)


def _validate_text_fields(
    payload: dict[str, Any],
    specs: tuple[tuple[str, str, int, bool], ...] | tuple[tuple[str, str, int, bool, bool], ...],
    *,
    code: str,
) -> None:
    """Apply :func:`_ensure_ascii_text` to each present, non-null field in
    ``payload``. ``specs`` is a tuple of ``(key, label, max_length, redact)`` or
    ``(key, label, max_length, redact, allow_unicode)``."""
    for spec in specs:
        key, label, max_length, redact = spec[:4]
        allow_unicode = spec[4] if len(spec) > 4 else False
        if payload.get(key) is not None:
            _ensure_ascii_text(
                str(payload[key]),
                field=label,
                code=code,
                max_length=max_length,
                redact=redact,
                allow_unicode=allow_unicode,
            )


def _get_required(mapping: dict[str, Any], key: str) -> Any:
    if key not in mapping:
        raise KeyError(key)
    return mapping[key]


def _not_found(record_id: str, label: str) -> ApiError:
    return api_error(404, f"{label.lower()}_not_found", f"{label} not found: {record_id}", record_id=record_id)


def stored_record(store: Mapping[str, dict[str, Any]], record_id: str, *, label: str) -> dict[str, Any]:
    """A record of the catalog, which keeps each record under its ID."""
    record = store.get(str(record_id))
    if record is None:
        raise _not_found(record_id, label)
    return record


def _find_by_id(items: Iterable[dict[str, Any]], record_id: str, *, label: str) -> dict[str, Any]:
    for item in items:
        if str(item.get("id") or "") == str(record_id):
            return item
    raise _not_found(record_id, label)


def _find_by_name(items: Iterable[dict[str, Any]], name: str, *, label: str) -> dict[str, Any]:
    lowered = str(name).lower()
    matches = [item for item in items if str(item.get("name") or "").lower() == lowered]
    if not matches:
        raise api_error(404, f"{label.lower()}_not_found", f"{label} not found: {name}", name=name)
    if len(matches) > 1:
        raise api_error(409, f"ambiguous_{label.lower()}", f"Multiple {label.lower()} records matched the provided name", name=name)
    return matches[0]


def resolve_selector(
    items: Iterable[dict[str, Any]],
    *,
    name: str | None = None,
    record_id: str | None = None,
    label: str,
    name_option: str = "--name",
    id_option: str = "--id",
) -> dict[str, Any]:
    resolved_by_name = _find_by_name(items, name, label=label) if name else None
    resolved_by_id = _find_by_id(items, record_id, label=label) if record_id else None
    if resolved_by_name is not None and resolved_by_id is not None:
        if str(resolved_by_name.get("id")) != str(resolved_by_id.get("id")):
            raise api_error(
                409,
                "selector_mismatch",
                f"{label} selector mismatch: {name_option} and {id_option} refer to different records",
                name=name,
                record_id=record_id,
            )
        return resolved_by_id
    if resolved_by_name is not None:
        return resolved_by_name
    if resolved_by_id is not None:
        return resolved_by_id
    raise api_error(422, "missing_selector", f"{label} selection requires {name_option} or {id_option}")


def _session_state(task: dict[str, Any]) -> str:
    raw = str(task.get("status") or "queued").lower()
    if raw == "cancelled":
        return "canceled"
    if raw == "pending":
        return "queued"
    if raw in SESSION_STATES:
        return raw
    if raw in {"done", "success"}:
        return "completed"
    return raw or "queued"


def _current_name(catalog: dict[str, dict[str, Any]], record_id: str | None) -> str | None:
    record = catalog.get(record_id) if record_id else None
    return str(record.get("name") or "") or None if isinstance(record, dict) else None


def _repository_name_for(repository_id: str) -> str | None:
    return _current_name(REPOSITORIES, repository_id)


def _safe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
