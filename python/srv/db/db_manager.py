# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import logging
import random
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any
from functools import wraps

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import (
    ConnectionFailure,
    ExecutionTimeout,
    InvalidOperation,
    NetworkTimeout,
    PyMongoError,
    ServerSelectionTimeoutError,
)


logger = logging.getLogger(__name__)

_RETRYABLE = (
    ConnectionFailure,
    NetworkTimeout,
    ExecutionTimeout,
    ServerSelectionTimeoutError,
    InvalidOperation,
)

_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 0.5
_RETRY_MAX_DELAY = 30.0  # cap so backoff can never grow unbounded
OUTAGE_SINGLE_ATTEMPT_SECONDS = 60.0

_outage_since: float | None = None


def _in_outage() -> bool:
    return _outage_since is not None and time.monotonic() - _outage_since < OUTAGE_SINGLE_ATTEMPT_SECONDS


def _note_outage(name: str, exc: Exception) -> None:
    global _outage_since
    if not _in_outage():
        logger.error(
            "The catalog database did not answer %s (%s); for the next %d s every database call makes a single "
            "attempt, so requests fail fast, until it answers again",
            name, exc, OUTAGE_SINGLE_ATTEMPT_SECONDS,
        )
    _outage_since = time.monotonic()


def catalog_answers() -> bool:
    return _outage_since is None


def _note_answer() -> None:
    global _outage_since
    if _outage_since is not None:
        logger.warning("The catalog database answers again; database calls retry as usual")
        _outage_since = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _retry(attempts: int = _RETRY_ATTEMPTS, base_delay: float = _RETRY_BASE_DELAY):
    def decorator(fn):
        @wraps(fn)
        def wrapper(self: Database, *args, **kwargs):
            if attempts <= 0:
                return fn(self, *args, **kwargs)

            delay = base_delay
            last_exc: Exception | None = None
            in_outage = _in_outage()
            tries = 1 if in_outage else attempts

            for attempt in range(1, tries + 1):
                try:
                    result = fn(self, *args, **kwargs)
                except _RETRYABLE as exc:
                    last_exc = exc
                    if attempt == tries:
                        break
                    # Capped exponential backoff with full jitter: spreads retries
                    # so a DB blip across many concurrent callers can't synchronize
                    # into a reconnect storm that pins the CPU.
                    sleep_for = random.uniform(0, min(delay, _RETRY_MAX_DELAY))
                    logger.warning(
                        "Transient DB error in %s (attempt %d/%d): %s — retrying in %.2fs…",
                        fn.__name__, attempt, tries, exc, sleep_for,
                    )
                    time.sleep(sleep_for)
                    delay = min(delay * 2, _RETRY_MAX_DELAY)
                except PyMongoError as exc:
                    logger.error("Non-retryable DB error in %s: %s", fn.__name__, exc)
                    raise
                else:
                    _note_answer()
                    return result
            logger.log(
                logging.DEBUG if in_outage else logging.ERROR,
                "All %d attempts failed in %s. Last error: %s",
                tries, fn.__name__, last_exc,
            )
            if last_exc is not None:
                _note_outage(fn.__name__, last_exc)
                raise last_exc

        return wrapper
    return decorator


class Database:
    def __init__(
        self,
        client: MongoClient,
        db_name: str,
        *,
        uri: str,
        client_options: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._uri = uri
        self._db_name = db_name
        self._client_options = dict(client_options or {})
        self._db = client[db_name]

    @classmethod
    def connect(
        cls,
        uri: str = "mongodb://localhost:27017",
        db_name: str = "backup_db",
        *,
        server_selection_timeout_ms: int = 3000,
        connect_timeout_ms: int = 3000,
        socket_timeout_ms: int = 10000,
        max_pool_size: int = 50,
    ) -> Database:
        logger.info("Connecting to MongoDB at %s (db=%s)…", uri, db_name)
        client_options = {
            "serverSelectionTimeoutMS": server_selection_timeout_ms,
            "connectTimeoutMS": connect_timeout_ms,
            "socketTimeoutMS": socket_timeout_ms,
            "maxPoolSize": max_pool_size,
            "tz_aware": True,
            "tzinfo": timezone.utc,
        }
        client = MongoClient(uri, **client_options)
        client.admin.command("ping")
        logger.info("MongoDB connection established.")

        instance = cls(client, db_name, uri=uri, client_options=client_options)
        instance._ensure_indexes()
        return instance

    def _ensure_indexes(self) -> None:
        specs = {
            "nodes": "node_id",
            "vms": "vm_id",
            "disks": "disk_id",
            "storages": "stor_id",
            "repositories": "id",
            "jobs": "id",
            "backups": "id",
            "tasks": "id",
            "users": "id",
            "roles": "id",
            "sessions": "token",
            "hypervisors": "id",
            "resources": "resource_key",
            "system_state": "id",
            "manifests": "id",
        }
        for collection, field in specs.items():
            self._db[collection].create_index([(field, ASCENDING)], unique=True, name=f"uq_{field}")
        self._db["users"].create_index([("name", ASCENDING)], unique=True, name="uq_name")
        # The task pool looks for the queued sessions, oldest first, twice a second
        self._db["tasks"].create_index([("status", ASCENDING), ("created_at", ASCENDING)], name="ix_status_created_at")
        newest_first = [("created_at", DESCENDING), ("id", DESCENDING)]
        self._db["tasks"].create_index(newest_first, name="ix_created_at_id")
        for field in ("job_id", "task_type"):
            self._db["tasks"].create_index([(field, ASCENDING), *newest_first], name=f"ix_{field}_created_at_id")
        self._db["tasks"].create_index(
            [("job_id", ASCENDING), ("resource_external_id", ASCENDING), ("task_type", ASCENDING), ("created_at", DESCENDING)],
            name="ix_job_vm_type_created_at",
        )
        self._db["tasks"].create_index([("run_id", ASCENDING)], name="ix_run_id")
        self._db["tasks"].create_index([("result.finished_at", ASCENDING)], name="ix_finished_at")
        self._db["tasks"].create_index([("result.pve_run.vmid", ASCENDING)], name="ix_pve_vmid", sparse=True)
        self._db["sessions"].create_index([("user_id", ASCENDING)], name="ix_user_id")
        self._db["vms"].create_index("node_id")
        self._db["disks"].create_index("vm_id")
        self._db["resources"].create_index("hypervisor_id")
        self._db["resources"].create_index([("hypervisor_id", ASCENDING), ("resource_type", ASCENDING)])
        self._db["audit"].create_index([("id", ASCENDING)], unique=True, name="uq_id")
        self._db["audit"].create_index([("timestamp", DESCENDING)], name="ix_timestamp")
        logger.debug("Indexes verified for %d collections.", len(specs))

    @_retry()
    def upsert(
        self, collection: str, id_field: str, document: dict[str, Any], *, unset: tuple[str, ...] = ()
    ) -> None:
        doc_id = document.get(id_field)
        if not doc_id:
            return
        now = _utc_now()
        payload = copy.deepcopy(document)
        created_at = payload.pop("created_at", now)
        payload["updated_at"] = now
        update: dict[str, Any] = {"$set": payload, "$setOnInsert": {"created_at": created_at}}
        if unset:
            update["$unset"] = dict.fromkeys(unset, "")
        self._db[collection].update_one({id_field: doc_id}, update, upsert=True)
        logger.debug("Upserted '%s' in '%s'.", doc_id, collection)

    @_retry()
    def update_if(
        self,
        collection: str,
        match: dict[str, Any],
        fields: dict[str, Any],
        *,
        unset: tuple[str, ...] = (),
        added: dict[str, list[Any]] | None = None,
    ) -> bool:
        """Change the document that matches, and answer whether there is one. added holds new entries for its lists.

        Name the sizes of those lists in match: a repeated attempt then finds no document instead of adding twice."""
        update: dict[str, Any] = {"$set": {**fields, "updated_at": _utc_now()}}
        if unset:
            update["$unset"] = dict.fromkeys(unset, "")
        if added:
            update["$push"] = {name: {"$each": entries} for name, entries in added.items()}
        return self._db[collection].update_one(match, update).matched_count == 1

    @_retry()
    def get(self, collection: str, id_field: str, doc_id: str) -> dict[str, Any] | None:
        doc = self._db[collection].find_one({id_field: doc_id}, {"_id": 0})
        return doc if isinstance(doc, dict) else None

    @_retry()
    def find(self, collection: str, query: dict[str, Any]) -> list[dict[str, Any]]:
        return list(self._db[collection].find(query, {"_id": 0}))

    @_retry()
    def select(
        self,
        collection: str,
        query: dict[str, Any],
        *,
        fields: dict[str, int] | None = None,
        sort: list[tuple[str, int]] | None = None,
        skip: int = 0,
        limit: int = 0,
    ) -> list[dict[str, Any]]:
        cursor = self._db[collection].find(query, {**(fields or {}), "_id": 0}, skip=skip, limit=limit)
        return list(cursor.sort(sort) if sort else cursor)

    def stream(
        self,
        collection: str,
        query: dict[str, Any],
        *,
        fields: dict[str, int] | None = None,
        sort: list[tuple[str, int]] | None = None,
        skip: int = 0,
        limit: int = 0,
    ) -> Iterator[dict[str, Any]]:
        cursor = self._db[collection].find(query, {**(fields or {}), "_id": 0}, skip=skip, limit=limit)
        try:
            with cursor.sort(sort) if sort else cursor as records:
                yield from records
        except _RETRYABLE as exc:
            _note_outage("stream", exc)
            raise

    @_retry()
    def newest_ids(self, collection: str, query: dict[str, Any], group_by: tuple[str, ...]) -> list[str]:
        pipeline: list[dict[str, Any]] = [
            {"$match": {**query, group_by[0]: {"$gt": ""}}},
            {"$sort": {**dict.fromkeys(group_by, ASCENDING), "created_at": DESCENDING}},
            {"$group": {"_id": [f"${field}" for field in group_by], "id": {"$first": "$id"}}},
        ]
        return [str(group["id"]) for group in self._db[collection].aggregate(pipeline)]

    @_retry()
    def set_where(self, collection: str, query: dict[str, Any], fields: dict[str, Any]) -> int:
        return int(self._db[collection].update_many(query, {"$set": fields}).modified_count)

    @_retry()
    def rehash_legacy_session_tokens(self, digest: Callable[[str], str]) -> int:
        sessions = self._db["sessions"]
        rehashed = 0
        for document in sessions.find({"token": {"$not": {"$regex": "^[0-9a-f]{64}$"}}}, {"_id": 1, "token": 1}):
            token = document.get("token")
            if not isinstance(token, str) or not token:
                continue
            sessions.update_one({"_id": document["_id"]}, {"$set": {"token": digest(token)}})
            rehashed += 1
        return rehashed

    @_retry()
    def find_ids(self, collection: str, query: dict[str, Any], id_field: str = "id") -> list[str]:
        return [
            str(document[id_field])
            for document in self._db[collection].find(query, {"_id": 0, id_field: 1})
            if document.get(id_field)
        ]

    @_retry()
    def insert(self, collection: str, document: dict[str, Any]) -> None:
        self._db[collection].insert_one(copy.deepcopy(document))

    @_retry()
    def find_page(
        self, collection: str, query: dict[str, Any], *, sort_field: str, skip: int, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        cursor = (
            self._db[collection].find(query, {"_id": 0}).sort(sort_field, DESCENDING).skip(skip).limit(limit)
        )
        return list(cursor), self._db[collection].count_documents(query)

    @_retry()
    def delete(self, collection: str, id_field: str, doc_id: str) -> bool:
        result = self._db[collection].delete_one({id_field: doc_id})
        deleted = result.deleted_count > 0
        if deleted:
            logger.debug("Deleted '%s' from '%s'.", doc_id, collection)
        return deleted

    @_retry()
    def delete_many(self, collection: str, query: dict[str, Any]) -> int:
        return int(self._db[collection].delete_many(query).deleted_count)

    @_retry()
    def delete_batch(self, collection: str, query: dict[str, Any], limit: int) -> int:
        ids = [document["_id"] for document in self._db[collection].find(query, {"_id": 1}).limit(limit)]
        if not ids:
            return 0
        return int(self._db[collection].delete_many({"_id": {"$in": ids}}).deleted_count)

    @_retry()
    def count(self, collection: str, query: dict[str, Any]) -> int:
        return int(self._db[collection].count_documents(query))

    @_retry()
    def value_at_rank(self, collection: str, field: str, rank: int, *, descending: bool) -> Any:
        order = DESCENDING if descending else ASCENDING
        cursor = self._db[collection].find({field: {"$gte": ""}}, {"_id": 0, field: 1})
        for document in cursor.sort(field, order).skip(rank).limit(1):
            return document.get(field)
        return None

    def get_pending_jobs(self) -> list[dict[str, Any]]:
        return self.find("jobs", {"status": "active"})

    def get_disks_for_vm(self, vm_id: str) -> list[dict[str, Any]]:
        return self.find("disks", {"vm_id": vm_id})

    @_retry()
    def update_job_status(self, job_id: str, status: str) -> None:
        self._db["jobs"].update_one(
            {"job_id": job_id},
            {"$set": {"status": status, "updated_at": _utc_now()}}
        )
        logger.debug("Job '%s' status → '%s'.", job_id, status)

    @_retry()
    def replace_hypervisor_resources(self, hypervisor_id: str, resources: list[dict[str, Any]]) -> None:
        self._db["resources"].delete_many({"hypervisor_id": hypervisor_id})
        now = _utc_now()
        payload: list[dict[str, Any]] = []
        for resource in resources:
            item = copy.deepcopy(resource)
            item["hypervisor_id"] = hypervisor_id
            item["resource_key"] = f"{hypervisor_id}:{resource['resource_type']}:{resource['external_id']}"
            item["updated_at"] = now
            item.setdefault("created_at", now)
            payload.append(item)
        if payload:
            self._db["resources"].insert_many(payload, ordered=False)
        logger.debug(
            "Replaced %d resource(s) for hypervisor '%s'.", len(payload), hypervisor_id
        )

    @_retry()
    def get_hypervisor_resources(self, hypervisor_id: str) -> list[dict[str, Any]]:
        return list(
            self._db["resources"].find(
                {"hypervisor_id": hypervisor_id},
                {"_id": 0, "hypervisor_id": 0, "resource_key": 0},
            )
        )

    @_retry()
    def delete_hypervisor_resources(self, hypervisor_id: str) -> None:
        self._db["resources"].delete_many({"hypervisor_id": hypervisor_id})
        logger.debug("Deleted resources for hypervisor '%s'.", hypervisor_id)

    @_retry()
    def get_queued_tasks(self, limit: int | None = None) -> list[dict[str, Any]]:
        cursor = self._db["tasks"].find(
            {"status": "queued"},
            {"_id": 0},
        ).sort("created_at", ASCENDING)
        if limit is not None:
            cursor = cursor.limit(limit)
        return list(cursor)

    @_retry()
    def claim_task(self, task_id: str) -> dict[str, Any] | None:
        now = _utc_now()
        doc = self._db["tasks"].find_one_and_update(
            {"id": task_id, "status": "queued"},
            {"$set": {"status": "running", "updated_at": now}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if not isinstance(doc, dict):
            return None
        doc["status"] = "running"
        doc["updated_at"] = now
        return doc

    def ping(self) -> None:
        self._client.admin.command("ping")

    def close(self) -> None:
        self._client.close()
        logger.info("MongoDB connection closed.")

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *_) -> None:
        self.close()
