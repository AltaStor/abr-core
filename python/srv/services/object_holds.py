# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Object Lock on the objects the server keeps in a repository besides the sessions: inventory backups and
configuration backups.

A repository with Object Lock holds them for its retention, as its backups are.
Retention of these objects then meets refusals to delete, and has to tell a hold, which a later run outlives, from
any other cause, which an administrator must know of.

This module imports nothing of the server's catalog or engine.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from python.srv.core.s3_diagnosis import describe_delete_failure, tool_detail
from python.srv.core.storage_tool import (
    StorageToolError,
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    normalize_immutability_config,
)

# How storages word a delete that a hold refuses: MinIO says WORM, AWS names the object lock
_HOLD_WORDS = re.compile(r"WORM|object lock|locked|retention|legal hold", re.IGNORECASE)
# The hold starts when the object is stored, a while after the time in its name
HOLD_START_MARGIN = timedelta(days=1)


def object_lock(repository: dict[str, Any]) -> dict[str, Any] | None:
    """The Object Lock the repository holds its backups under, or None when it has none."""
    if not is_s3_repository(repository):
        return None
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    return config if immutability_is_enabled(config) else None


def refused_by_a_hold(
    repository: dict[str, Any], lock: dict[str, Any] | None, made_at: datetime | None, reason: str, now: datetime
) -> bool:
    """Whether the repository refused to delete because Object Lock still holds the object: the storage names a hold,
    or the object is still within the hold the repository's lock gave it when it was stored.

    Only a repository with a lock, or an S3 one whose bucket may hold by its own default, has holds.
    A refusal outside the hold, such as one of an access key that may not delete, is not taken for one, or the
    objects would pile up without a word.
    """
    if lock is None and not is_s3_repository(repository):
        return False
    if _HOLD_WORDS.search(reason):
        return True
    if lock is None or made_at is None:
        return False
    return now < made_at + timedelta(days=int(lock["retention_days"])) + HOLD_START_MARGIN


def refusal_cause(repository: dict[str, Any], exc: StorageToolError) -> str:
    """Why a repository refused to delete, as abr repo verify words it for an S3 one."""
    if is_s3_repository(repository):
        return describe_delete_failure(extract_s3_config(repository), str(exc)).message
    return tool_detail(exc) or "the storage gave no reason"
