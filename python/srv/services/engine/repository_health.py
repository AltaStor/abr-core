# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Which repositories cannot be used now, for a page that is asked for again and again.

The check runs in the background: a file server that does not answer can hold it for minutes, and no request waits so long."""

from __future__ import annotations

import logging
import threading
import time

from python.srv.core.mongo_db_wrapper import REPOSITORIES, catalog_records
from python.srv.services.engine import repository_records

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 15
WAIT_SECONDS = 2
NO_ANSWER_SECONDS = 30


class RepositoryHealth:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._check: threading.Thread | None = None
        self._checked_at = float("-inf")
        self._checking: tuple[str, float] | None = None
        self._problems: dict[str, str] = {}

    def problems(self) -> dict[str, str]:
        """The ID of each repository that cannot be used and why, as of the last check."""
        started = None
        with self._lock:
            running = self._check is not None and self._check.is_alive()
            if not running and time.monotonic() - self._checked_at >= CHECK_EVERY_SECONDS:
                started = self._check = threading.Thread(target=self._check_all, name="repository-health", daemon=True)
                started.start()
        if started is not None:
            started.join(timeout=WAIT_SECONDS)
        with self._lock:
            problems = dict(self._problems)
            if self._checking and time.monotonic() - self._checking[1] >= NO_ANSWER_SECONDS:
                problems[self._checking[0]] = "its storage does not answer"
        return {repository_id: reason for repository_id, reason in problems.items() if repository_id in REPOSITORIES}

    def _check_all(self) -> None:
        for record in catalog_records(REPOSITORIES):
            repository_id = str(record.get("id") or "")
            with self._lock:
                self._checking = (repository_id, time.monotonic())
            try:
                repository = repository_records.normalize_repository_record(record, use={}, jobs=[])
                storage = repository["storage"]
                reason = None if storage["available"] else str(storage["error"] or "its storage is not available")
            except Exception as exc:
                logger.exception("Could not check the health of repository '%s'", repository_id)
                reason = str(getattr(exc, "message", "") or exc)
            with self._lock:
                self._checking = None
                if reason is None:
                    self._problems.pop(repository_id, None)
                else:
                    self._problems[repository_id] = reason
        with self._lock:
            self._checked_at = time.monotonic()


REPOSITORY_HEALTH = RepositoryHealth()
