# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The folder .abr-catalog of a repository: where the server's own objects lie in it, and what their names say.

The marker lies in the folder itself.
Each server has a folder of its own under it, named by its server ID, with its job definitions, jobs-<UTC time>, and
its configuration backups, config-<UTC time>-job-<job ID>, or config-<UTC time> of an export made by hand.
So two servers that use one repository never write over each other's objects, and a listing alone says which servers
wrote there and when.

This module imports nothing of the server's catalog or engine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from python.srv.core.storage_tool import (
    extract_s3_config,
    is_s3_repository,
    join_s3_prefix,
    normalize_s3_prefix,
)

CATALOG_FOLDER = ".abr-catalog"
MARKER_NAME = "repository"
DEFINITIONS_PREFIX = "jobs-"
CONFIG_BACKUP_PREFIX = "config-"
STAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"
_STAMP = r"\d{8}T\d{6,12}Z"
_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_DEFINITIONS_NAME = re.compile(rf"^\.abr-catalog/(?P<server>[^/]+)/(?P<name>jobs-{_STAMP})$")
_CONFIG_BACKUP_NAME = re.compile(rf"^config-(?P<stamp>{_STAMP})(?:-job-(?P<job>{_ID}))?$")


@dataclass(frozen=True)
class ConfigBackupName:
    """What the place and the name of a configuration backup say: its server, its time and the job that made it."""

    server_id: str
    name: str
    written_at: datetime
    # None for an export made by hand
    job_id: str | None


def catalog_path(repository: dict[str, Any], *parts: str) -> str:
    """The folder under .abr-catalog as the disk tool takes it: a folder of this server, or a key prefix."""
    if is_s3_repository(repository):
        return join_s3_prefix(normalize_s3_prefix(extract_s3_config(repository).get("prefix")), CATALOG_FOLDER, *parts)
    root = str(repository.get("path") or "").rstrip("/")
    return "/".join([root, CATALOG_FOLDER, *parts])


def no_folder(repository: dict[str, Any], folder: str) -> bool:
    """Whether a folder of a file repository is not there, which the tool refuses to open rather than finding empty."""
    return not is_s3_repository(repository) and not Path(folder).is_dir()


def location(repository: dict[str, Any], server_id: str, name: str) -> str:
    """Where a server's object is, for messages: a path in a file repository, an s3:// address in an S3 one."""
    folder = catalog_path(repository, server_id)
    if is_s3_repository(repository):
        return f"s3://{extract_s3_config(repository).get('bucket') or ''}/{folder}/{name}.abrm"
    return f"{folder}/{name}.abrm"


def server_label(server_id: Any, server_name: Any = None) -> str:
    """A server for a person: its host name with its ID, or the ID alone when the name is not known."""
    return f"{server_name} ({server_id})" if server_name else str(server_id or "unknown")


def config_backup_name(moment: datetime, job_id: str | None = None) -> str:
    """The name of a configuration backup made at a moment, by a job or by hand."""
    name = f"{CONFIG_BACKUP_PREFIX}{moment.strftime(STAMP_FORMAT)}" + (f"-job-{job_id}" if job_id else "")
    if not _CONFIG_BACKUP_NAME.match(name):
        raise ValueError(f"{job_id!r} cannot be part of an object name")
    return name


def is_config_backup_name(name: Any) -> bool:
    return bool(_CONFIG_BACKUP_NAME.match(str(name or "")))


def parse_config_backup_name(server_id: str, name: str) -> ConfigBackupName | None:
    """What the name of a configuration backup in a server's folder says, or None for any other object."""
    found = _CONFIG_BACKUP_NAME.match(name.removesuffix(".abrm"))
    written = _parse_stamp(found["stamp"]) if found else None
    if found is None or written is None:
        return None
    return ConfigBackupName(server_id, name.removesuffix(".abrm"), written, found["job"])


def _parse_stamp(stamp: str) -> datetime | None:
    for pattern in (STAMP_FORMAT, "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(stamp, pattern).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def definitions_time(name: str) -> datetime | None:
    """When a document of job definitions was written, by its name."""
    return _parse_stamp(name.removeprefix(DEFINITIONS_PREFIX))


def read_order(written: datetime, now: datetime) -> tuple[bool, datetime]:
    """The order to read objects in, newest last: one dated later than the clock, as after the clock was set back,
    comes before all the others."""
    return written <= now, written


def definitions_in_listing(metadata: Iterable[str], now: datetime) -> dict[str, list[str]]:
    """The job definitions a listing of a repository's root names, newest first, by the server that wrote them."""
    found: dict[str, list[tuple[datetime, str]]] = {}
    for listed in metadata:
        match = _DEFINITIONS_NAME.match(listed)
        written = definitions_time(match["name"]) if match else None
        if match and written is not None:
            found.setdefault(match["server"], []).append((written, match["name"]))
    return {
        server: [name for _, name in sorted(items, key=lambda item: read_order(item[0], now), reverse=True)]
        for server, items in found.items()
    }


def config_backups_in_listing(metadata: Iterable[str], now: datetime) -> dict[str, list[ConfigBackupName]]:
    """The configuration backups a listing of a repository's root names, newest first, by the server that wrote them."""
    found: dict[str, list[ConfigBackupName]] = {}
    for listed in metadata:
        folder, _, rest = listed.partition("/")
        server, _, name = rest.partition("/")
        parsed = parse_config_backup_name(server, name) if folder == CATALOG_FOLDER and server else None
        if parsed is not None:
            found.setdefault(server, []).append(parsed)
    return {
        server: sorted(names, key=lambda item: read_order(item.written_at, now), reverse=True)
        for server, names in found.items()
    }
