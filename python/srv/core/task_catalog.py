# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any

RECENT_SESSIONS_KEPT = 1000
TRIM_SLACK = 100
NEWEST_KEPT_BY = ("job_id", "resource_external_id", "task_type")

ENDED_STATUSES = ("completed", "completed_with_warnings", "failed", "stopped", "cancelled")
LEFT_BEHIND_FIELDS = (
    ("access_lock",),
    ("result", "backup_snapshot"),
    ("result", "backup_reference"),
    ("result", "left_session_data"),
    ("result", "swap_plan"),
    ("result", "staging_vm_id"),
)


def left_something(task: dict[str, Any]) -> bool:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    return any((task if len(path) == 1 else result).get(path[-1]) for path in LEFT_BEHIND_FIELDS)


def stays_whole(task: dict[str, Any]) -> bool:
    return str(task.get("status") or "") not in ENDED_STATUSES or left_something(task)


def stays_whole_query() -> dict[str, Any]:
    nothing = [None, {}, "", False]
    return {
        "$or": [
            {"status": {"$nin": list(ENDED_STATUSES)}},
            *({".".join(path): {"$nin": nothing}} for path in LEFT_BEHIND_FIELDS),
        ]
    }


def without_logs(task: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in task.items() if name != "logs"}


def created_and_id(task: dict[str, Any]) -> tuple[str, str]:
    return str(task.get("created_at") or ""), str(task.get("id") or "")


class TaskCatalog(dict[str, dict[str, Any]]):
    def __init__(self, read_stored: Callable[[str], dict[str, Any] | None]) -> None:
        super().__init__()
        self._read_stored = read_stored
        self._recent: dict[str, dict[str, Any]] = {}
        self._trim_above = RECENT_SESSIONS_KEPT
        self._change = threading.Lock()

    def __missing__(self, task_id: str) -> dict[str, Any]:
        stored = self._read_stored(task_id) if task_id else None
        if stored is None:
            raise KeyError(task_id)
        return stored

    def get(self, task_id: str, default: Any = None) -> Any:
        try:
            return self[task_id]
        except KeyError:
            return default

    def __contains__(self, task_id: object) -> bool:
        return super().__contains__(task_id) or task_id in self._recent or self.get(str(task_id)) is not None

    def __setitem__(self, task_id: str, task: dict[str, Any]) -> None:
        with self._change:
            super().__setitem__(task_id, task)

    def clear(self) -> None:
        with self._change:
            super().clear()
            self._recent.clear()

    def in_memory(self, task_id: str) -> dict[str, Any] | None:
        return super().get(task_id)

    def known(self, task_id: str) -> dict[str, Any] | None:
        with self._change:
            return super().get(task_id) or self._recent.get(task_id)

    def all_known(self) -> list[dict[str, Any]]:
        with self._change:
            return list({**self._recent, **self}.values())

    def settle(self, task_id: str, saved: dict[str, Any]) -> None:
        if stays_whole(saved):
            return
        with self._change:
            if super().get(task_id) is saved:
                self._recent[task_id] = without_logs(saved)
                super().pop(task_id)
                self._trim()

    def add_recent(self, tasks: Iterable[dict[str, Any]]) -> None:
        with self._change:
            self._recent.update((str(task["id"]), without_logs(task)) for task in tasks)
            self._trim()

    def replace_recent(self, change: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        with self._change:
            self._recent = {task_id: change(task) or task for task_id, task in self._recent.items()}

    def forget(self, task_ids: Iterable[str]) -> None:
        with self._change:
            for task_id in task_ids:
                super().pop(task_id, None)
                self._recent.pop(task_id, None)

    def _trim(self) -> None:
        if len(self._recent) <= self._trim_above:
            return
        kept: dict[str, dict[str, Any]] = {}
        seen: set[tuple[str, ...]] = set()
        for place, task in enumerate(sorted(self._recent.values(), key=created_and_id, reverse=True)):
            of_vm = tuple(str(task.get(name) or "") for name in NEWEST_KEPT_BY)
            if place < RECENT_SESSIONS_KEPT or (task.get("job_id") and of_vm not in seen):
                kept[str(task["id"])] = task
            seen.add(of_vm)
        self._recent = kept
        self._trim_above = len(kept) + TRIM_SLACK
