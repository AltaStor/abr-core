# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .exit_codes import (
    GENERAL_ERROR,
    INVALID_STATE,
    INVALID_USAGE,
    NOT_FOUND,
    PERMISSION_DENIED,
    UNAUTHORIZED,
)


ISSUES_SHOWN = 5


def _issue_text(issue: dict[str, Any]) -> str:
    location = [str(part) for part in issue.get("location") or []]
    field_name = ".".join(location[1:] if location[:1] in (["query"], ["body"], ["path"], ["header"]) else location)
    return ": ".join(text for text in (field_name, str(issue.get("message") or "")) if text)


@dataclass(slots=True)
class CliError:
    code: str
    message: str
    exit_code: int
    details: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": {
                "code": self.code,
                "message": self.message,
            }
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_payload(), indent=2, sort_keys=True)

    def described(self) -> str:
        issues = self.details.get("issues") if self.code == "validation_error" else None
        told = [text for text in (_issue_text(issue) for issue in issues or [] if isinstance(issue, dict)) if text]
        if not told:
            return self.message
        more = len(told) - ISSUES_SHOWN
        return f"{self.message}: {'; '.join(told[:ISSUES_SHOWN])}" + (f"; and {more} more" if more > 0 else "")

    def to_text(self) -> str:
        return f"Error: {self.described()}"


class CommandStopped(KeyboardInterrupt):
    pass


class CliStructuredError(Exception):
    def __init__(self, *, code: str, message: str, exit_code: int, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = dict(details or {})


def cli_error_from_parse_message(message: str) -> CliError:
    details: dict[str, Any] = {}

    invalid_choice = re.search(r"argument (?P<argument>[^:]+): invalid choice: '(?P<value>[^']+)'", message)
    if invalid_choice:
        details = {
            "argument": invalid_choice.group("argument"),
            "value": invalid_choice.group("value"),
        }
        return CliError(code="invalid_argument", message=message, exit_code=INVALID_USAGE, details=details)

    unrecognized = re.search(r"unrecognized arguments: (?P<value>[^;]+)", message)
    if unrecognized:
        details = {"argument": unrecognized.group("value")}
        return CliError(code="invalid_argument", message=message, exit_code=INVALID_USAGE, details=details)

    required = re.search(r"the following arguments are required: (?P<value>.+)", message)
    if required:
        details = {"argument": required.group("value")}
        return CliError(code="invalid_argument", message=message, exit_code=INVALID_USAGE, details=details)

    return CliError(code="invalid_argument", message=message, exit_code=INVALID_USAGE)


def cli_error_from_response(response: Any, fallback: str) -> CliError | None:
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    detail = error if isinstance(error, dict) else body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, dict):
        return None
    status = response.status_code
    return CliError(
        code=str(detail.get("code") or "runtime_error"),
        message=str(detail.get("message") or fallback),
        exit_code=PERMISSION_DENIED
        if status == 403
        else UNAUTHORIZED
        if status == 401
        else INVALID_STATE
        if status in {409, 503}
        else NOT_FOUND
        if status == 404
        else INVALID_USAGE
        if status in {400, 422}
        else GENERAL_ERROR,
        details=detail.get("details")
        if isinstance(detail.get("details"), dict)
        else {key: value for key, value in detail.items() if key not in {"code", "message"}},
    )


def cli_error_from_exception(exc: Exception) -> CliError:
    if isinstance(exc, CliStructuredError):
        return CliError(
            code=exc.code,
            message=exc.message,
            exit_code=exc.exit_code,
            details=exc.details,
        )

    message = str(exc) or exc.__class__.__name__
    lowered = message.lower()

    if "not found" in lowered:
        return CliError(code="not_found", message=message, exit_code=NOT_FOUND)

    if any(fragment in lowered for fragment in ("does not have", "already exists", "ambiguous", "multiple ", "cancelled")):
        return CliError(code="invalid_state", message=message, exit_code=INVALID_STATE)

    if isinstance(exc, ValueError):
        return CliError(code="invalid_argument", message=message, exit_code=INVALID_USAGE)

    if isinstance(exc, TimeoutError):
        return CliError(code="timeout", message=message, exit_code=GENERAL_ERROR)

    return CliError(code="runtime_error", message=message, exit_code=GENERAL_ERROR)
