# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Configuration backups in a repository: writing one, listing them, choosing the one to take back, and keeping the
newest N.

Each is one object in the folder of its server, .abr-catalog/<server ID>, written once and never replaced, so an
export never touches the configuration backups of another server that uses the repository.

The object is JSON: the time, the server's ID and host name, the job, the product version and the counts in plain
text, so a backup can be told apart without its password, and the archive itself, encrypted with the password.

A server takes back its own configuration backup.
That of another server is taken without a word only by a server that holds no restore point, as one that replaces a
lost server, and only when the repository holds those of one server; otherwise the server to take has to be named,
because an import makes this server go on as that one.

In an S3 repository with Object Lock each object is held for the repository's retention, as its backups are.
"""

from __future__ import annotations

import base64
import json
import logging
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection

from python.srv.core.storage_tool import (
    MetadataNotFound,
    StorageToolError,
    apply_repository_immutability,
    list_repository_names,
    load_metadata_to_file,
    remove_disk_tool_backup,
    save_metadata,
)
from python.srv.services import catalog_folder, server_identity
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.catalog_folder import ConfigBackupName, server_label
from python.srv.services.object_holds import object_lock, refusal_cause, refused_by_a_hold

logger = logging.getLogger(__name__)

ENVELOPE_FORMAT = "altastor-config-backup"
ENVELOPE_VERSION = 1
# The newest and the one before it of a server; any other is asked for by its name
CURRENT = "current"
PREVIOUS = "previous"
DEFAULT_KEEP = 14
MAX_KEEP = 3650
SAVE_TIMEOUT_SECONDS = 900
LIST_TIMEOUT_SECONDS = 300
REMOVE_TIMEOUT_SECONDS = 300
# A listing reads what each object says of itself, a few objects at a time, and keeps it: an object never changes
READ_THREADS = 4
SUMMARY_CACHE_SIZE = 1024

_SUMMARIES: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
_SUMMARIES_LOCK = threading.Lock()


@dataclass
class Stored:
    """What became of one configuration backup in one repository."""

    name: str
    location: str
    written_at: datetime
    size_bytes: int
    object_lock: dict[str, Any] | None
    # Older backups that retention removed, the ones Object Lock still holds, and how many earlier ones stay
    removed: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    earlier: int = 0
    warnings: list[str] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def checked_choice(value: Any) -> str:
    """current, previous or the name of a configuration backup; 422 for anything else."""
    text = str(value or CURRENT).strip().removesuffix(".abrm")
    if text.lower() in (CURRENT, PREVIOUS):
        return text.lower()
    if not catalog_folder.is_config_backup_name(text):
        raise api_error(
            422,
            "invalid_argument",
            f"{text!r} is neither current nor previous nor the name of a configuration backup, which is "
            "config-<UTC time>-job-<job ID> as abr system config-backups lists it",
        )
    return text


# ---- writing -----------------------------------------------------------------------------------------------------


def _envelope(
    manifest: dict[str, Any], archive: bytes, repository: dict[str, Any], job: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        "format": ENVELOPE_FORMAT,
        "format_version": ENVELOPE_VERSION,
        "product": manifest.get("product"),
        "product_version": manifest.get("product_version"),
        "server_id": server_identity.server_id(),
        "server_name": server_identity.server_name(),
        "created_at": manifest.get("exported_at"),
        "job_id": (job or {}).get("id"),
        "job_name": (job or {}).get("name"),
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "counts": manifest.get("counts") or {},
        "archive_base64": base64.b64encode(archive).decode("ascii"),
    }


def write_copy(
    repository: dict[str, Any],
    manifest: dict[str, Any],
    archive: bytes,
    *,
    job: dict[str, Any] | None = None,
    keep: int = DEFAULT_KEEP,
    jobs: Collection[str] = (),
) -> Stored:
    """Store an export in this server's folder of the repository, hold it, and remove what falls out of the newest
    keep. jobs are the config-backup jobs of this server that store in the repository.

    The tool makes the folder when it is not there, so the caller makes sure that the share of an SMB repository is
    mounted, or the object would go onto the server's own disk under the mount point.
    """
    server_id = server_identity.server_id()
    folder = catalog_folder.catalog_path(repository, server_id)
    moment = _now()
    name = catalog_folder.config_backup_name(moment, str(job["id"]) if job else None)
    where = catalog_folder.location(repository, server_id, name)
    text = json.dumps(_envelope(manifest, archive, repository, job), indent=1)
    try:
        save_metadata(repository, folder, name, text, timeout=SAVE_TIMEOUT_SECONDS, create_folder=True)
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_failed",
            f"The configuration backup could not be stored in repository {repository.get('name')}: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    lock = object_lock(repository)
    held_until = _hold(repository, folder, name, where, lock) if lock else None
    stored = Stored(
        name=name,
        location=where,
        written_at=moment,
        size_bytes=len(text),
        object_lock=(
            {"mode": lock["mode"], "retention_days": lock["retention_days"], "held_until": held_until} if lock else None
        ),
    )
    _apply_retention(repository, folder, server_id, stored, str(job["id"]) if job else None, keep, set(jobs))
    logger.info(
        "Stored the configuration backup %s in repository %s (%d bytes)%s",
        name,
        repository.get("name"),
        stored.size_bytes,
        f", held under Object Lock ({lock['mode']}) until {held_until}" if lock else "",
    )
    return stored


def _hold(repository: dict[str, Any], folder: str, name: str, where: str, lock: dict[str, Any]) -> str | None:
    """Put a backup under the repository's Object Lock retention. Answers until when it is held."""
    try:
        held = apply_repository_immutability(
            repository, folder, name, retention_days=int(lock["retention_days"]), timeout=SAVE_TIMEOUT_SECONDS
        )
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_not_locked",
            f"The configuration backup was stored in repository {repository.get('name')} as {where}, but it could "
            f"not be put under the repository's Object Lock: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    return str((held or {}).get("held_until") or "") or None


def _apply_retention(
    repository: dict[str, Any],
    folder: str,
    server_id: str,
    stored: Stored,
    job_id: str | None,
    keep: int,
    jobs: set[str],
) -> None:
    """Remove the backups of this job, or those made by hand, that fall out of the newest keep.

    A backup of a job that stores here no longer, such as a deleted one, counts for the job when it is the only one
    of this server that stores here, so that such backups do not stay for ever; otherwise it stays.
    """
    try:
        _, listed = list_repository_names(repository, folder, recursive=False, timeout=LIST_TIMEOUT_SECONDS)
    except StorageToolError as exc:
        stored.warnings.append(f"The older configuration backups cannot be listed, so none is removed: {exc}")
        return
    found = [parsed for name in listed if (parsed := catalog_folder.parse_config_backup_name(server_id, name))]
    if stored.name not in {item.name for item in found}:
        # The listing does not show what was just written, so it cannot be trusted to say what is old
        stored.warnings.append(
            "The new configuration backup is not in the repository's listing, so no older one is removed"
        )
        return
    alone = job_id is not None and jobs <= {job_id}
    counted = [
        item
        for item in found
        if item.job_id == job_id or (alone and item.job_id is not None and item.job_id not in jobs)
    ]
    counted.sort(key=lambda item: item.written_at, reverse=True)
    # Only backups made before this one are removed: after a clock that ran wrong, a later time is not an older backup
    for item in counted[max(1, keep) :]:
        if item.written_at >= stored.written_at:
            continue
        try:
            remove_disk_tool_backup(repository, folder, item.name, timeout=REMOVE_TIMEOUT_SECONDS)
        except StorageToolError as exc:
            if refused_by_a_hold(repository, object_lock(repository), item.written_at, str(exc), _now()):
                stored.held.append(item.name)
            else:
                stored.warnings.append(
                    f"The older configuration backup {item.name} could not be removed: {refusal_cause(repository, exc)}"
                )
            continue
        stored.removed.append(item.name)
    stored.earlier = len(found) - 1 - len(stored.removed)


# ---- reading -----------------------------------------------------------------------------------------------------


def stored_copies(repository: dict[str, Any]) -> dict[str, list[ConfigBackupName]]:
    """The configuration backups of a repository, newest first, by the server that wrote them."""
    folder = catalog_folder.catalog_path(repository)
    if catalog_folder.no_folder(repository, folder):
        return {}
    try:
        _, listed = list_repository_names(repository, folder, recursive=True, timeout=LIST_TIMEOUT_SECONDS)
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_unreadable",
            f"The configuration backups of repository {repository.get('name')} cannot be listed: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    return catalog_folder.config_backups_in_listing(
        (f"{catalog_folder.CATALOG_FOLDER}/{name}" for name in listed), _now()
    )


def read_copy(repository: dict[str, Any], copy: ConfigBackupName) -> dict[str, Any]:
    """A configuration backup with its archive, and its size as _size_bytes."""
    where = catalog_folder.location(repository, copy.server_id, copy.name)
    try:
        with tempfile.TemporaryDirectory(prefix="abr-config-backup-") as folder:
            target = Path(folder) / "object.json"
            load_metadata_to_file(
                repository,
                catalog_folder.catalog_path(repository, copy.server_id),
                copy.name,
                target,
                timeout=SAVE_TIMEOUT_SECONDS,
            )
            text = target.read_text(encoding="utf-8")
    except MetadataNotFound as exc:
        raise api_error(
            404,
            "config_backup_not_found",
            f"Repository {repository.get('name')} no longer holds the configuration backup {where}",
            repository_id=repository.get("id"),
        ) from exc
    except StorageToolError as exc:
        raise api_error(
            502,
            "config_backup_unreadable",
            f"The configuration backup {where} cannot be read: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    try:
        envelope = json.loads(text)
    except ValueError as exc:
        raise api_error(422, "invalid_config_backup", f"{where} is not a configuration backup: {exc}") from exc
    if not isinstance(envelope, dict) or envelope.get("format") != ENVELOPE_FORMAT:
        raise api_error(422, "invalid_config_backup", f"{where} is not a configuration backup")
    if not isinstance(envelope.get("archive_base64"), str):
        raise api_error(422, "invalid_config_backup", f"{where} holds no archive")
    envelope["_size_bytes"] = len(text)
    return envelope


def ensure_written_by(copy: ConfigBackupName, server_id: Any) -> None:
    """Refuse an archive of another server than the one whose folder holds it: whoever can write into the repository
    could put it there, and the import would make this server go on as a server nobody chose."""
    if str(server_id or "") != copy.server_id:
        raise api_error(
            422,
            "invalid_config_backup",
            f"The configuration backup {copy.name} lies in the folder of server {copy.server_id}, but its archive is "
            f"of server {server_id or 'unknown'}",
        )


def summary(
    repository: dict[str, Any], copy: ConfigBackupName, envelope: dict[str, Any], which: str | None = None
) -> dict[str, Any]:
    """What a configuration backup says of itself, without its archive."""
    return {
        "copy": which,
        "name": copy.name,
        "location": catalog_folder.location(repository, copy.server_id, copy.name),
        "created_at": envelope.get("created_at") or copy.written_at.isoformat(),
        "server_id": copy.server_id,
        "server_name": envelope.get("server_name") or None,
        "this_server": copy.server_id == server_identity.server_id(),
        "job_id": copy.job_id,
        "job_name": envelope.get("job_name") or None,
        "product_version": envelope.get("product_version"),
        "repository_id": envelope.get("repository_id"),
        "repository_name": envelope.get("repository_name"),
        "counts": envelope.get("counts") or {},
        "size_bytes": int(envelope.get("_size_bytes") or 0),
    }


def _described(repository: dict[str, Any], copy: ConfigBackupName) -> dict[str, Any]:
    """The summary of a stored backup, read once and then kept; one that cannot be read says why."""
    key = (str(repository.get("id") or ""), copy.server_id, copy.name)
    with _SUMMARIES_LOCK:
        if key in _SUMMARIES:
            _SUMMARIES.move_to_end(key)
            return dict(_SUMMARIES[key])
    try:
        described = summary(repository, copy, read_copy(repository, copy))
    except ApiError as exc:
        return {
            "copy": None,
            "name": copy.name,
            "location": catalog_folder.location(repository, copy.server_id, copy.name),
            "created_at": copy.written_at.isoformat(),
            "server_id": copy.server_id,
            "this_server": copy.server_id == server_identity.server_id(),
            "job_id": copy.job_id,
            "error": exc.message,
        }
    with _SUMMARIES_LOCK:
        _SUMMARIES[key] = described
        while len(_SUMMARIES) > SUMMARY_CACHE_SIZE:
            _SUMMARIES.popitem(last=False)
    return dict(described)


def forget_summaries() -> None:
    with _SUMMARIES_LOCK:
        _SUMMARIES.clear()


def _servers(repository: dict[str, Any], stored: dict[str, list[ConfigBackupName]]) -> list[dict[str, Any]]:
    """The servers whose configuration backups a repository holds, this one first and then by their newest backup."""
    own = server_identity.server_id()
    servers = [
        {
            "server_id": server,
            "server_name": _described(repository, copies[0]).get("server_name"),
            "this_server": server == own,
            "count": len(copies),
            "newest_at": copies[0].written_at.isoformat(),
        }
        for server, copies in stored.items()
    ]
    servers.sort(key=lambda server: server["newest_at"], reverse=True)
    servers.sort(key=lambda server: not server["this_server"])
    return servers


def _default_server(stored: dict[str, list[ConfigBackupName]], *, fresh: bool) -> str | None:
    """The server whose configuration backup is meant when none is named."""
    own = server_identity.server_id()
    if own in stored:
        return own
    return next(iter(stored)) if fresh and len(stored) == 1 else None


def list_copies(repository: dict[str, Any], *, fresh: bool) -> dict[str, Any]:
    """The configuration backups a repository holds, without their archives: first those of the server meant when none
    is named, whose newest two are marked current and previous, then those of the others by time.

    fresh says that this server holds no restore point.
    """
    stored = stored_copies(repository)
    default = _default_server(stored, fresh=fresh)
    ordered = [copy for server, copies in stored.items() if server == default for copy in copies]
    marks = dict(zip((copy.name for copy in ordered), (CURRENT, PREVIOUS)))
    others = [copy for server, copies in stored.items() if server != default for copy in copies]
    ordered += sorted(others, key=lambda copy: copy.written_at, reverse=True)
    with ThreadPoolExecutor(max_workers=READ_THREADS) as pool:
        copies = list(pool.map(lambda copy: _described(repository, copy), ordered))
    for copy in copies:
        copy["copy"] = marks.get(copy["name"]) if copy["server_id"] == default else None
    return {
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "servers": _servers(repository, stored),
        "copies": copies,
        "missing": [which for which in (CURRENT, PREVIOUS) if which not in marks.values()],
    }


# ---- choosing ----------------------------------------------------------------------------------------------------


def _named_servers(servers: list[dict[str, Any]]) -> str:
    """The servers for a message, each with its ID, how many configuration backups it has and when it wrote last."""
    named = []
    for server in servers:
        whose = ", this server" if server["this_server"] else ""
        label = server_label(server["server_id"], server["server_name"])
        named.append(f"{label}{whose}, {server['count']} of them, the newest of {server['newest_at']}")
    return "; ".join(named)


def _server_asked_for(repository: dict[str, Any], stored: dict[str, list[ConfigBackupName]], asked: str) -> str:
    """The server a request names by its ID or its host name."""
    if asked in stored:
        return asked
    servers = _servers(repository, stored)
    matching = [server for server in servers if str(server["server_name"] or "").lower() == asked.lower()]
    if len(matching) == 1:
        return str(matching[0]["server_id"])
    if matching:
        raise api_error(
            409,
            "config_backup_server_needed",
            f"Several servers named {asked} have configuration backups in repository {repository.get('name')}: "
            f"{_named_servers(matching)}. Name the one to take by its ID",
            repository_id=repository.get("id"),
            servers=matching,
        )
    raise api_error(
        404,
        "config_backup_not_found",
        f"Repository {repository.get('name')} holds no configuration backup of server {asked}. It holds those of: "
        f"{_named_servers(servers)}",
        repository_id=repository.get("id"),
        servers=servers,
    )


def choose_copy(
    repository: dict[str, Any], which: str = CURRENT, *, from_server: str = "", fresh: bool = False
) -> ConfigBackupName:
    """The configuration backup a request means: the current or the previous one of a server, or one by its name.

    from_server names the server by its ID or host name. Without it this server's own are meant, and those of the
    only other server when this one holds no restore point (fresh).
    """
    which = checked_choice(which)
    stored = stored_copies(repository)
    if not stored:
        raise api_error(
            404,
            "config_backup_not_found",
            f"Repository {repository.get('name')} holds no configuration backup",
            repository_id=repository.get("id"),
        )
    asked = str(from_server or "").strip()
    by_name = which not in (CURRENT, PREVIOUS)
    server = _server_asked_for(repository, stored, asked) if asked else _default_server(stored, fresh=fresh)
    if by_name and not asked:
        # The name of another server's backup says which one is meant, but only a server without restore points takes
        # it without naming that server as well
        holding = [holder for holder, copies in stored.items() if any(copy.name == which for copy in copies)]
        if holding and server not in holding:
            server = holding[0] if fresh and len(holding) == 1 else None
    if server is None:
        servers = _servers(repository, stored)
        raise api_error(
            409,
            "config_backup_server_needed",
            f"The configuration backup asked for is not one of this server. Repository {repository.get('name')} holds "
            f"those of: {_named_servers(servers)}. With one of another server this server goes on as that one, so "
            "name the server (--from-server)",
            repository_id=repository.get("id"),
            servers=servers,
        )
    copies = stored[server]
    position = {CURRENT: 0, PREVIOUS: 1}.get(which)
    chosen = (
        next((copy for copy in copies if copy.name == which), None)
        if position is None
        else next(iter(copies[position:]), None)
    )
    if chosen is None:
        raise api_error(
            404,
            "config_backup_not_found",
            f"Repository {repository.get('name')} holds no "
            f"{f'configuration backup {which}' if by_name else f'{which} configuration backup'} of server {server}. It "
            f"holds {len(copies)} of that server, the newest of {copies[0].written_at.isoformat()}",
            repository_id=repository.get("id"),
        )
    return chosen
