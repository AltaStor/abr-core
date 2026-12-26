# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from itertools import batched
from typing import Any, TypeVar

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import (
    TASK_LOCK,
    TASKS,
    catalog_records,
    persist_task,
)
from python.srv.core.task_catalog import created_and_id
from python.srv.db.db_manager import Database, catalog_answers

LOGGER = logging.getLogger(__name__)

NO_LOGS = {"logs": 0}
NEWEST_FIRST = [("created_at", DESCENDING), ("id", DESCENDING)]
_BATCH = 500

_T = TypeVar("_T")
_last_count: dict[str, int] = {}


def _readable(record: dict[str, Any]) -> dict[str, Any]:
    task_id = str(record.get("id") or "")
    held = TASKS.in_memory(task_id) if "logs" in record else TASKS.known(task_id)
    return held or mongo_db_wrapper.readable_task(record)


def _ask(read: Callable[[Database], _T], otherwise: Callable[[], _T]) -> _T:
    db = mongo_db_wrapper.get_database()
    if db is not None and catalog_answers():
        try:
            return read(db)
        except PyMongoError as exc:
            LOGGER.warning("The catalog database did not answer; the sessions in the server's memory are used: %s", exc)
    return otherwise()


def candidates(query: dict[str, Any], fields: dict[str, int] = NO_LOGS) -> Iterator[dict[str, Any]]:
    held = catalog_records(TASKS)
    yield from held
    db = mongo_db_wrapper.get_database()
    if db is None:
        return
    known = {str(task.get("id") or "") for task in held}
    for record in db.stream("tasks", query, fields=fields):
        if str(record.get("id") or "") not in known:
            yield mongo_db_wrapper.readable_task(record)


def whole(task_ids: Iterable[str]) -> Iterator[dict[str, Any]]:
    db = mongo_db_wrapper.get_database()
    for batch in batched(task_ids, _BATCH):
        held = {task_id: task for task_id in batch if (task := TASKS.in_memory(task_id)) is not None}
        yield from held.values()
        missing = [task_id for task_id in batch if task_id not in held]
        if db is not None and missing:
            records = db.select("tasks", {"id": {"$in": missing}}, fields=NO_LOGS)
            yield from (mongo_db_wrapper.readable_task(record) for record in records)


def candidates_or_known(query: dict[str, Any], fields: dict[str, int] = NO_LOGS) -> list[dict[str, Any]]:
    return _ask(lambda _db: list(candidates(query, fields)), TASKS.all_known)


def by_id(task_ids: Iterable[str], fields: dict[str, int] = NO_LOGS) -> dict[str, dict[str, Any]]:
    wanted = list(dict.fromkeys(task_ids))
    found = {task_id: task for task_id in wanted if (task := TASKS.known(task_id)) is not None}
    missing = [task_id for task_id in wanted if task_id and task_id not in found]
    for batch in batched(missing, _BATCH):
        query = {"id": {"$in": list(batch)}}
        records = _ask(lambda db, query=query: db.select("tasks", query, fields=fields), list)
        found.update((str(record["id"]), mongo_db_wrapper.readable_task(record)) for record in records)
    return found


def backups_between(job_id: str, vm_id: str, after: str, before: str) -> set[str]:
    of_vm = {"job_id": job_id, "resource_external_id": vm_id, "task_type": "backup"}
    query = {**of_vm, "created_at": {"$gt": after, "$lt": before}}
    return {
        str(task.get("id") or "")
        for task in candidates_or_known(query, dict.fromkeys(("id", *query), 1))
        if all(str(task.get(name) or "") == value for name, value in of_vm.items())
        and after < str(task.get("created_at") or "") < before
    }


def of_run(run_id: str) -> list[dict[str, Any]]:
    stored = _ask(lambda db: db.select("tasks", {"run_id": run_id}, fields=NO_LOGS), list)
    tasks = {str(record["id"]): mongo_db_wrapper.readable_task(record) for record in stored}
    tasks.update((str(task["id"]), task) for task in TASKS.all_known() if str(task.get("run_id") or "") == run_id)
    return sorted(tasks.values(), key=created_and_id)


def logs_of(task_ids: list[str], *, with_message: str | None = None) -> dict[str, list[Any]]:
    if not task_ids:
        return {}
    query = {"id": {"$in": task_ids}, **({"logs.message": with_message} if with_message else {})}
    records = _ask(lambda db: db.select("tasks", query, fields={"id": 1, "logs": 1}), list)
    return {str(record["id"]): record["logs"] for record in records if isinstance(record.get("logs"), list)}


def page(
    query: dict[str, Any],
    *,
    skip: int,
    limit: int | None,
    fields: dict[str, int],
    build: Callable[[list[dict[str, Any]]], list[_T]],
    otherwise: Callable[[], tuple[list[_T], int]],
) -> tuple[list[_T], int]:
    def read(db: Database) -> tuple[list[_T], int]:
        built: list[_T] = []
        for batch in batched(db.stream("tasks", query, fields=fields, sort=NEWEST_FIRST, skip=skip, limit=limit or 0), _BATCH):
            built.extend(build([_readable(record) for record in batch]))
        if limit is None or 0 < len(built) < limit:
            return built, skip + len(built) if built or not skip else db.count("tasks", query)
        return built, db.count("tasks", query)

    return _ask(read, otherwise)


def count() -> int:
    def read(db: Database) -> int:
        _last_count["sessions"] = db.count("tasks", {})
        return _last_count["sessions"]

    return _ask(read, lambda: _last_count.get("sessions") or len(TASKS.all_known()))


def oldest() -> list[dict[str, Any]]:
    db = mongo_db_wrapper.get_database()
    if db is None:
        return catalog_records(TASKS)
    return db.select("tasks", {}, fields={"id": 1, "created_at": 1}, sort=[("created_at", ASCENDING)], limit=1)


def keep_job_name(job_id: str, name: str) -> None:
    def named(task: dict[str, Any]) -> dict[str, Any] | None:
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        if str(task.get("job_id") or "") != job_id or parameters.get("job_name") == name:
            return None
        return {**task, "parameters": {**parameters, "job_name": name}}

    with TASK_LOCK:
        for task in catalog_records(TASKS):
            if (renamed := named(task)) is not None:
                persist_task(renamed)
        mongo_db_wrapper.name_job_on_stored_tasks(job_id, name)
        TASKS.replace_recent(named)


class AllTasks(Mapping[str, dict[str, Any]]):
    def __init__(self, db: Database) -> None:
        self._held = dict(TASKS)
        stored = (str(record["id"]) for record in db.stream("tasks", {}, fields={"id": 1}))
        self._ids = [*self._held, *(task_id for task_id in stored if task_id not in self._held)]
        self._db = db

    def __len__(self) -> int:
        return len(self._ids)

    def __iter__(self) -> Iterator[str]:
        return iter(self._ids)

    def __getitem__(self, task_id: str) -> dict[str, Any]:
        return self._held.get(task_id) or TASKS[task_id]

    def items(self) -> Iterator[tuple[str, dict[str, Any]]]:  # type: ignore[override]
        yield from self._held.items()
        for batch in batched(self._ids[len(self._held) :], _BATCH):
            for record in self._db.select("tasks", {"id": {"$in": list(batch)}}):
                yield str(record["id"]), mongo_db_wrapper.readable_task(record)

    def values(self) -> Iterator[dict[str, Any]]:  # type: ignore[override]
        return (task for _task_id, task in self.items())
