# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import re
from pathlib import PurePosixPath
from typing import Any

from .mongo_db_wrapper import REPOSITORIES, catalog_records

_OS_ERROR = re.compile(r"^\[Errno (\d+)\] ([^:]+?): '(.+?)'(?: -> '.+')?$")


def _within(path: str, folder: str) -> bool:
    if not path or not folder:
        return False
    try:
        PurePosixPath(path).relative_to(PurePosixPath(folder))
    except ValueError:
        return False
    return True


def _repository_of(path: str, parameters: dict[str, Any]) -> dict[str, Any] | None:
    named = str(parameters.get("repository_id") or "")
    records = catalog_records(REPOSITORIES)
    candidates = [record for record in records if str(record.get("id") or "") == named]
    candidates += [record for record in records if str(record.get("id") or "") != named]
    for record in candidates:
        if isinstance(record, dict) and _within(path, str(record.get("path") or "").rstrip("/")):
            return record
    return None


# The repository's folder refuses the service's writes: that stays so until someone changes the folder or the mount,
# so a backup that failed on it is not retried (ABR-705).
REFUSED_CODES = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def _repository_failure(message: str, parameters: dict[str, Any]) -> tuple[int, str, dict[str, Any]] | None:
    match = _OS_ERROR.match(str(message or "").strip())
    if not match:
        return None
    repository = _repository_of(match.group(3), parameters)
    return None if repository is None else (int(match.group(1)), match.group(2), repository)


def repository_refused(message: str, parameters: dict[str, Any]) -> bool:
    found = _repository_failure(message, parameters)
    return found is not None and found[0] in REFUSED_CODES


def describe_repository_failure(message: str, parameters: dict[str, Any]) -> tuple[str, str] | None:
    found = _repository_failure(message, parameters)
    if found is None:
        return None
    code, reason, repository = found
    name = str(repository.get("name") or parameters.get("repository_name") or "")
    folder = str(repository.get("path") or "")
    check = f"check the repository with abr repo verify --name {name}"
    if code == errno.ENOENT:
        text = (
            f"The folder of repository '{name}' ({folder}) is missing, or part of it was removed while the run wrote "
            f"to it, so the run could not be finished. Check that the repository's disk or share is mounted and the "
            f"folder is there, then {check}"
        )
    elif code in (errno.EACCES, errno.EPERM):
        text = (
            f"The backup service may not write to the folder of repository '{name}' ({folder}): permission denied. "
            f"Give the folder back to the service user (mode 750), then {check}"
        )
    elif code in (errno.ENOSPC, errno.EDQUOT):
        text = f"Repository '{name}' ({folder}) is full. Free space on its disk or share, then run the job again"
    elif code == errno.EROFS:
        text = (
            f"The disk or share of repository '{name}' ({folder}) is read-only now. Mount it writable again, then {check}"
        )
    elif code == errno.EIO:
        text = (
            f"The disk or share of repository '{name}' ({folder}) answered with an I/O error. Check the disk or the "
            f"network to the share, then {check}"
        )
    else:
        text = f"Repository '{name}' ({folder}) could not be written: {reason}. {check[0].upper()}{check[1:]}"
    return text, str(message)
