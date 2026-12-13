# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Keys given back to encrypted restore points that have none, as after a rebuild of the catalog.

Each point is tried with every key the admin gives, by having the disk tool decrypt the first stored chunk of one of
its disks. A point that a key opens keeps it, encrypted with the server's credential key, and the job notes it under
the number the point's manifest names, so a later key of the job never takes that number. A point no key opens is
named. Keys are never answered, logged or stored for a point they do not open.
"""

from __future__ import annotations

import logging
from typing import Any

from python.srv.core.credential_encryption import credential_key_problem, is_encrypted
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    JOBS,
    REPOSITORIES,
    persist_backup,
    persist_job,
)
from python.srv.core.storage_tool import (
    StorageToolError,
    check_backup_key,
    disk_tool_checks_keys,
)
from python.srv.services import session_manifests
from python.srv.services.api_errors import api_error

logger = logging.getLogger(__name__)

MAX_KEYS = 32
REPORT_LIMIT = 500


def _given_keys(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("encryption_keys")
    if raw is None:
        raw = [payload.get("encryption_key")]
    keys = [str(key).strip() for key in raw if isinstance(key, str) and key.strip()] if isinstance(raw, list) else []
    keys = list(dict.fromkeys(keys))
    if not keys or len(keys) > MAX_KEYS:
        raise api_error(422, "invalid_argument", f"Give between 1 and {MAX_KEYS} encryption keys in encryption_keys")
    if any("\n" in key or "\r" in key for key in keys):
        raise api_error(422, "invalid_argument", "An encryption key must not contain a line break")
    return keys


def _lacks_key(point: dict[str, Any]) -> bool:
    if not point.get("encryption_enabled"):
        return False
    stored = str(point.get("encryption_key") or "").strip()
    return not stored or is_encrypted(stored)


def _try_keys(point: dict[str, Any], keys: list[str]) -> str | None:
    """The key that opens a restore point, or None when none does. Raises LookupError for a point that stored nothing
    a key could be tried on, and StorageToolError when its backups cannot be read."""
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict):
        raise StorageToolError("the repository of the restore point is not in the catalog")
    folder = session_manifests.point_storage_folder(point, repository)
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    disks = [
        (folder or str(disk.get("abr_path") or ""), str(disk.get("abr_backup_name") or ""))
        for disk in artifact.get("disks") or []
        if isinstance(disk, dict) and disk.get("abr_backup_name")
    ]
    failure: StorageToolError | None = None
    for abr_path, name in disks:
        try:
            for key in keys:
                matches = check_backup_key(repository, abr_path, name, key)
                if matches is None:
                    break
                if matches:
                    return key
            else:
                return None
        except StorageToolError as exc:
            failure = exc
    if failure is not None:
        raise failure
    raise LookupError("the restore point stored no data a key could be tried on")


def _keep_key(point_id: str, key: str) -> None:
    with CATALOG_LOCK:
        point = BACKUPS.get(point_id)
        if not isinstance(point, dict):
            return
        persist_backup({**point, "encryption_key": key})


def _note_job_key(point: dict[str, Any], key: str) -> None:
    """Keep the key in the job's key list under the number the point's manifest names, when that number is free."""
    from python.srv.services.engine import job_records

    try:
        key_id = int(point.get("encryption_key_id"))
    except (TypeError, ValueError):
        return
    with CATALOG_LOCK:
        job = JOBS.get(str(point.get("job_id") or ""))
        if not isinstance(job, dict) or key_id < 0:
            return
        parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
        keys = job_records._normalized_encryption_keys(parameters.get("encryption_keys"))
        if any(entry["key_id"] == key_id for entry in keys):
            return
        keys = sorted([*keys, {"key_id": key_id, "key": key}], key=lambda entry: entry["key_id"])
        persist_job({**job, "task_parameters": {**parameters, "encryption_keys": keys}})


def add_keys(points: list[dict[str, Any]], payload: dict[str, Any]) -> dict[str, Any]:
    """Try the given keys on the encrypted restore points that have none, and keep those that open one."""
    keys = _given_keys(payload)
    problem = credential_key_problem()
    if problem:
        raise api_error(503, "credential_key_unavailable", f"{problem}. No key can be stored until it is fixed")
    if not disk_tool_checks_keys():
        raise api_error(
            409,
            "disk_tool_too_old",
            "The backup tool cannot check a key: it does not take info --key. Install the disk tools of this server "
            "version",
        )
    lacking = sorted(
        (point for point in points if _lacks_key(point)), key=lambda point: str(point.get("created_at") or "")
    )
    report: dict[str, Any] = {
        "restore_points": len(points),
        "already_keyed": sum(1 for point in points if point.get("encryption_enabled") and not _lacks_key(point)),
        "keyed": [],
        "unmatched": [],
        "errors": [],
    }
    found: dict[tuple[str, Any], str] = {}
    untried: list[dict[str, Any]] = []
    last: str | None = None
    for point in lacking:
        point_id = str(point.get("id") or "")
        # The key that opened the point before is the likeliest one for this point too
        ordered = [last, *(key for key in keys if key != last)] if last else keys
        try:
            key = _try_keys(point, ordered)
        except LookupError:
            untried.append(point)
            continue
        except StorageToolError as exc:
            report["errors"].append({"restore_point_id": point_id, "message": str(exc)})
            continue
        if key is None:
            report["unmatched"].append(point_id)
            continue
        last = key
        found[(str(point.get("job_id") or ""), point.get("encryption_key_id"))] = key
        _keep_key(point_id, key)
        _note_job_key(point, key)
        report["keyed"].append({"restore_point_id": point_id, "key": keys.index(key) + 1})
    for point in untried:
        # A point without data of its own, such as an incremental without changes, takes the key of the points its
        # job wrote with the same key number
        point_id = str(point.get("id") or "")
        number = point.get("encryption_key_id")
        key = found.get((str(point.get("job_id") or ""), number)) if number is not None else None
        if key is None:
            report["unmatched"].append(point_id)
            continue
        _keep_key(point_id, key)
        report["keyed"].append({"restore_point_id": point_id, "key": keys.index(key) + 1})
    logger.info(
        "Keys tried on %d restore point(s) without one: %d opened, %d by no key, %d not readable",
        len(lacking),
        len(report["keyed"]),
        len(report["unmatched"]),
        len(report["errors"]),
    )
    for name in ("keyed", "unmatched", "errors"):
        report[f"{name}_count"] = len(report[name])
        report[name] = report[name][:REPORT_LIMIT]
    return report


def add_chain_keys(backup_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services.engine import point_records

    points = point_records.grouped_backup_points().get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    return {"backup_id": backup_id, **add_keys(points, payload)}


def add_job_keys(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services.engine import job_records, point_records

    job = job_records.resolve_job(record_id=job_id)
    points = [point for point in point_records.normalized_backup_points() if str(point.get("job_id") or "") == job["id"]]
    report = add_keys(points, payload)
    parameters = (JOBS.get(job["id"]) or {}).get("task_parameters") or {}
    return {
        "job_id": job["id"],
        "job_name": job.get("name"),
        # An encrypted job still writes nothing until it has the key of its next backups
        "needs_current_key": bool(parameters.get("encryption_enabled"))
        and not str(parameters.get("encryption_key") or "").strip(),
        **report,
    }
