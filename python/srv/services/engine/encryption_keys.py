# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from python.srv.core.credential_encryption import (
    KEY_REPAIR_HINT,
    credential_key_problem,
    is_encrypted,
    unreadable_encryption_key_message,
)
from python.srv.core.mongo_db_wrapper import JOBS
from python.srv.services.engine import common, job_records


def _point_is_encrypted(point: dict[str, Any]) -> bool:
    if point.get("encryption_enabled") is not None:
        return bool(point.get("encryption_enabled"))
    job_id = str(point.get("job_id") or "")
    if not job_id or job_id not in JOBS:
        return False
    task_parameters = job_records.resolve_job(record_id=job_id).get("task_parameters")
    return bool(isinstance(task_parameters, dict) and task_parameters.get("encryption_enabled"))


def _job_key_by_id(job_id: str, key_id: Any) -> str | None:
    if key_id is None or not job_id or job_id not in JOBS:
        return None
    source_job = job_records.resolve_job(record_id=job_id)
    task_parameters = source_job.get("task_parameters") if isinstance(source_job.get("task_parameters"), dict) else {}
    try:
        wanted = int(key_id)
    except (TypeError, ValueError):
        return None
    for entry in task_parameters.get("encryption_keys") or []:
        if not isinstance(entry, dict):
            continue
        try:
            entry_id = int(entry.get("key_id"))
        except (TypeError, ValueError):
            continue
        if entry_id == wanted:
            return str(entry.get("key") or "").strip() or None
    return None


def _job_current_key(job_id: str) -> str | None:
    if not job_id or job_id not in JOBS:
        return None
    source_job = job_records.resolve_job(record_id=job_id)
    task_parameters = source_job.get("task_parameters") if isinstance(source_job.get("task_parameters"), dict) else {}
    if not task_parameters.get("encryption_enabled"):
        return None
    return str(task_parameters.get("encryption_key") or "").strip() or None


def _point_own_key(point: dict[str, Any]) -> str | None:
    for key in (str(point.get("encryption_key") or "").strip(), _job_key_by_id(str(point.get("job_id") or ""), point.get("encryption_key_id"))):
        if key and not is_encrypted(key):
            return key
    return None


def _resolve_restore_encryption_key(point: dict[str, Any]) -> str | None:
    job_id = str(point.get("job_id") or "")
    found = []
    for lookup in (
        lambda: str(point.get("encryption_key") or "").strip() or None,
        lambda: _job_key_by_id(job_id, point.get("encryption_key_id")),
        lambda: _job_current_key(job_id),
    ):
        key = lookup()
        if key and not is_encrypted(key):
            return key
        if key:
            found.append(key)
    return found[0] if found else None


def restore_point_key(point: dict[str, Any], given_key: str = "") -> str | None:
    """The key that decrypts a restore point for a restore of it: the key given with the request, which has to be
    the one the point was written with, or else the stored one. Raises an API error when there is none to use."""
    point_id = str(point.get("id") or "")
    given_key = given_key.strip()
    key_problem = credential_key_problem() if given_key else None
    common._ensure(
        key_problem is None,
        503,
        "credential_key_unavailable",
        f"{key_problem}. The encryption key given for this restore is not stored. {KEY_REPAIR_HINT}, then repeat "
        "the restore.",
        point_id=point_id,
    )
    own_key = _point_own_key(point) if given_key and _point_is_encrypted(point) else None
    common._ensure(
        own_key is None or own_key == given_key,
        409,
        "encryption_key_mismatch",
        f"The encryption key given does not decrypt restore point {point_id}: the point was written with another key. "
        "Repeat the restore without an encryption key to use the stored one, or give the key the point was written with.",
        point_id=point_id,
    )
    encryption_key = given_key or _resolve_restore_encryption_key(point)
    common._ensure(
        bool(encryption_key) or not _point_is_encrypted(point),
        409,
        "encryption_key_unavailable",
        "This restore point is encrypted and no decryption key is stored for it. Repeat the restore with an "
        "explicit encryption key.",
        point_id=point_id,
    )
    common._ensure(
        not is_encrypted(encryption_key),
        409,
        "encryption_key_unreadable",
        unreadable_encryption_key_message("of this restore point"),
        point_id=point_id,
    )
    return encryption_key or None
