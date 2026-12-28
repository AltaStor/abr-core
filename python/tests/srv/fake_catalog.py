# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import operator
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

from pymongo.errors import ServerSelectionTimeoutError

_ORDER = {"$gt": operator.gt, "$gte": operator.ge, "$lt": operator.lt, "$lte": operator.le}
_TYPES = {"object": dict, "string": str}


def _values(document: Any, path: list[str]) -> list[Any]:
    if not path:
        return [document]
    if isinstance(document, list):
        return [value for item in document for value in _values(item, path)]
    return _values(document[path[0]], path[1:]) if isinstance(document, dict) and path[0] in document else []


def _holds(values: list[Any], wanted: Any) -> bool:
    if not isinstance(wanted, dict) or not any(name.startswith("$") for name in wanted):
        return wanted in values if values else wanted is None
    checks = {
        "$in": lambda given: any(_holds(values, item) for item in given),
        "$nin": lambda given: not any(_holds(values, item) for item in given),
        "$ne": lambda given: not _holds(values, given),
        "$type": lambda given: any(isinstance(value, _TYPES[given]) for value in values),
        "$size": lambda given: any(isinstance(value, list) and len(value) == given for value in values),
        **{
            name: lambda given, compare=compare: any(type(value) is type(given) and compare(value, given) for value in values)
            for name, compare in _ORDER.items()
        },
    }
    return all(checks[name](given) for name, given in wanted.items())


def matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    return all(
        any(matches(document, item) for item in wanted) if name == "$or" else _holds(_values(document, name.split(".")), wanted)
        for name, wanted in query.items()
    )


def _with_fields(document: dict[str, Any], fields: dict[str, int] | None) -> dict[str, Any]:
    chosen = copy.deepcopy(document)
    if not fields:
        return chosen
    if not any(fields.values()):
        return {name: value for name, value in chosen.items() if name not in fields}
    shown: dict[str, Any] = {}
    for path in fields:
        *parents, last = path.split(".")
        source, target = chosen, shown
        for name in parents:
            source = source.get(name) if isinstance(source, dict) else None
            target = target.setdefault(name, {})
        if isinstance(source, dict) and last in source:
            target[last] = source[last]
    return shown


class FakeCatalog:
    def __init__(self, *tasks: dict[str, Any]) -> None:
        self.collections: dict[str, dict[str, dict[str, Any]]] = {}
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.away = False
        for task in tasks:
            self.collection("tasks")[task["id"]] = copy.deepcopy(task)

    def collection(self, name: str) -> dict[str, dict[str, Any]]:
        if self.away:
            raise ServerSelectionTimeoutError("127.0.0.1:27017: connection refused")
        return self.collections.setdefault(name, {})

    @property
    def tasks(self) -> dict[str, dict[str, Any]]:
        return self.collections.setdefault("tasks", {})

    def stream(self, name: str, query: dict, *, fields=None, sort=None, skip: int = 0, limit: int = 0) -> Iterator[dict]:
        self.asked.append((name, query))
        found = [document for document in self.collection(name).values() if matches(document, query)]
        for field, direction in reversed(sort or []):
            found.sort(key=lambda document, field=field: str(document.get(field) or ""), reverse=direction < 0)
        yield from (_with_fields(document, fields) for document in found[skip : skip + limit if limit else None])

    def select(self, name: str, query: dict, **options: Any) -> list[dict]:
        return list(self.stream(name, query, **options))

    def find(self, name: str, query: dict) -> list[dict]:
        return self.select(name, query)

    def get(self, name: str, id_field: str, doc_id: str) -> dict | None:
        return next(iter(self.select(name, {id_field: doc_id})), None)

    def count(self, name: str, query: dict) -> int:
        return len(self.select(name, query))

    def newest_ids(self, name: str, query: dict, group_by: tuple[str, ...]) -> list[str]:
        newest: dict[tuple, dict] = {}
        for document in sorted(self.collection(name).values(), key=lambda document: str(document.get("created_at") or "")):
            if document.get(group_by[0]) and matches(document, query):
                newest[tuple(document.get(field) for field in group_by)] = document
        return [document["id"] for document in newest.values()]

    def upsert(self, name: str, id_field: str, document: dict, *, unset: tuple[str, ...] = ()) -> None:
        stored = self.collection(name).setdefault(document[id_field], {})
        created_at = stored.get("created_at", document.get("created_at"))
        stored.update(copy.deepcopy(document), created_at=created_at, updated_at=datetime.now(timezone.utc))
        for field in unset:
            stored.pop(field, None)

    def update_if(self, name: str, match: dict, fields: dict, *, unset=(), added=None) -> bool:
        found = next((document for document in self.collection(name).values() if matches(document, match)), None)
        if found is None:
            return False
        found.update(copy.deepcopy(fields), updated_at=datetime.now(timezone.utc))
        for field, entries in (added or {}).items():
            found.setdefault(field, []).extend(copy.deepcopy(entries))
        return True

    def set_where(self, name: str, query: dict, fields: dict) -> int:
        found = [document for document in self.collection(name).values() if matches(document, query)]
        for document in found:
            for path, value in fields.items():
                *parents, last = path.split(".")
                holder = document
                for parent in parents:
                    holder = holder[parent]
                holder[last] = value
        return len(found)

    def delete(self, name: str, id_field: str, doc_id: str) -> bool:
        return self.delete_many(name, {id_field: doc_id}) > 0

    def delete_many(self, name: str, query: dict) -> int:
        gone = [key for key, document in self.collection(name).items() if matches(document, query)]
        for key in gone:
            del self.collections[name][key]
        return len(gone)

    def get_queued_tasks(self, limit: int | None = None) -> list[dict]:
        return self.select("tasks", {"status": "queued"}, sort=[("created_at", 1)], limit=limit or 0)

    def claim_task(self, task_id: str) -> dict | None:
        claimed = self.update_if("tasks", {"id": task_id, "status": "queued"}, {"status": "running"})
        return self.get("tasks", "id", task_id) if claimed else None

    def ping(self) -> None:
        self.collection("tasks")
