# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Events of the catalog that other parts of the server act on, without the catalog knowing them.

The catalog and the engine tell what happened here; the server installs the handlers when it starts. This module
imports nothing of the server, so whoever tells an event adds no import cycle. Without a handler an event does nothing,
as in a process that is not the server.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

_POINT_REGISTERED: list[Callable[[dict[str, Any], dict[str, Any]], None]] = []
_CHAIN_OR_JOB_GONE: list[Callable[[str], None]] = []
_SESSION_LEFT_OPEN: list[Callable[[dict[str, Any]], dict[str, Any] | None]] = []
_CATALOG_EXPORTED: list[Callable[[dict[str, Any]], None]] = []
_POINTS_RESTORED: list[Callable[[dict[str, Any]], None]] = []


def on_point_registered(handler: Callable[[dict[str, Any], dict[str, Any]], None]) -> None:
    """Calls the handler with the task and the restore point each time a backup's point enters the catalog."""
    if handler not in _POINT_REGISTERED:
        _POINT_REGISTERED.append(handler)


def on_protection_changed(handler: Callable[[str], None]) -> None:
    """Calls the handler with an inventory ID when a job, a chain or a VM's place in a job went, or after a rescan."""
    if handler not in _CHAIN_OR_JOB_GONE:
        _CHAIN_OR_JOB_GONE.append(handler)


def on_session_left_open(handler: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
    """Calls the handler with a backup session that an earlier run of the server left open, before anything the
    session wrote is removed."""
    if handler not in _SESSION_LEFT_OPEN:
        _SESSION_LEFT_OPEN.append(handler)


def on_catalog_exported(handler: Callable[[dict[str, Any]], None]) -> None:
    if handler not in _CATALOG_EXPORTED:
        _CATALOG_EXPORTED.append(handler)


def on_points_restored(handler: Callable[[dict[str, Any]], None]) -> None:
    if handler not in _POINTS_RESTORED:
        _POINTS_RESTORED.append(handler)


def remove_handlers() -> None:
    """Forgets every handler, for tests."""
    _POINT_REGISTERED.clear()
    _CHAIN_OR_JOB_GONE.clear()
    _SESSION_LEFT_OPEN.clear()
    _CATALOG_EXPORTED.clear()
    _POINTS_RESTORED.clear()


def point_registered(task: dict[str, Any], point: dict[str, Any]) -> None:
    for handler in list(_POINT_REGISTERED):
        try:
            handler(task, point)
        except Exception:
            logger.exception("A handler of the registration of restore point %s failed", point.get("id"))


def session_left_open(task: dict[str, Any]) -> dict[str, Any] | None:
    """Asks whether the repository holds the finished backup of a session an earlier run of the server left open.

    Answers what the first handler that knows says: the session's result under result once its restore point is
    registered, or the reason under unknown when the repository could not tell. None means the backup is not
    finished there, and what the session wrote may go. A handler that fails counts as unknown, so nothing is removed.
    """
    for handler in list(_SESSION_LEFT_OPEN):
        try:
            answer = handler(task)
        except Exception as exc:
            logger.exception("A handler of session %s, which the server left open, failed", task.get("id"))
            return {"unknown": str(exc).rstrip(". ") or type(exc).__name__}
        if answer is not None:
            return answer
    return None


def protection_changed(inventory_id: str) -> None:
    for handler in list(_CHAIN_OR_JOB_GONE):
        try:
            handler(inventory_id)
        except Exception:
            logger.exception("A handler of a change of what inventory %s protects failed", inventory_id)


def catalog_exported(catalog: dict[str, Any]) -> None:
    for handler in list(_CATALOG_EXPORTED):
        try:
            handler(catalog)
        except Exception:
            logger.exception("A handler of the export of the catalog failed")


def points_restored(catalog: dict[str, Any]) -> None:
    for handler in list(_POINTS_RESTORED):
        try:
            handler(catalog)
        except Exception:
            logger.exception("A handler of the return of restore points to the catalog failed")
