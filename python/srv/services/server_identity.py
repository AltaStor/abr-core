# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The identity of this server's catalog, and the check that keeps the server from starting without it.

The catalog database holds a server ID, created once, which the manifests and the configuration backups name.
A marker file next to the credentials key repeats it. A server whose marker names a catalog while the database is
unreachable, missing or empty refuses to start, instead of starting over with an empty catalog that would forget
every job, inventory and restore point. The admin lets it start empty once, to recover the catalog from a
configuration backup or the repositories, with ALTASTOR_START_WITH_EMPTY_CATALOG=1.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core import systemd_status
from python.srv.core.credential_encryption import credential_key_path
from python.srv.core.mongo_db_wrapper import (
    DATABASE_OK,
    database_status,
    get_database,
    load_system_state,
    mongodb_db_name,
    mongodb_uri,
    persist_system_state,
)
from python.srv.core.utils import utc_now

logger = logging.getLogger(__name__)

STATE_ID = "server_identity"
MARKER_NAME = "catalog-identity.json"
EMPTY_CATALOG_ENV = "ALTASTOR_START_WITH_EMPTY_CATALOG"
DATABASE_WAIT_ENV = "ALTASTOR_DATABASE_WAIT_SECONDS"
DEFAULT_DATABASE_WAIT_SECONDS = 120

# Collections whose records make a catalog: a database without any of them is empty
CATALOG_COLLECTIONS = ("hypervisors", "repositories", "jobs", "backups", "tasks", "users")

_LOCK = threading.Lock()
_SERVER_ID: str | None = None


class CatalogDatabaseMissing(RuntimeError):
    """The catalog database this server had cannot be reached, or is missing or empty."""

    def __init__(self, message: str, *, status: str = systemd_status.MISSING) -> None:
        super().__init__(message)
        self.status = status


def marker_path() -> Path:
    return credential_key_path().parent / MARKER_NAME


def _read_marker() -> dict[str, Any] | None:
    path = marker_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CatalogDatabaseMissing(
            f"The catalog marker {path} cannot be read ({exc}). Fix or remove it, then start the server again.",
            status=systemd_status.MARKER_UNREADABLE,
        ) from exc
    return payload if isinstance(payload, dict) and payload.get("server_id") else None


def _write_marker(identity: dict[str, Any]) -> None:
    path = marker_path()
    marker = {
        "server_id": identity["server_id"],
        "created_at": identity.get("created_at"),
        "database": mongodb_db_name() if mongodb_uri() else "",
    }
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        logger.warning("Could not write the catalog marker %s", path, exc_info=True)


def _new_identity(server_id: str | None = None) -> dict[str, Any]:
    return {"id": STATE_ID, "server_id": server_id or str(uuid4()), "created_at": utc_now()}


def server_id() -> str:
    """This server's ID, created with its catalog."""
    global _SERVER_ID
    with _LOCK:
        if _SERVER_ID:
            return _SERVER_ID
        identity = load_system_state(STATE_ID)
        if not identity or not identity.get("server_id"):
            identity = _new_identity()
            persist_system_state(identity)
        _SERVER_ID = str(identity["server_id"])
        return _SERVER_ID


def server_name() -> str | None:
    """The host name of this server, which what it writes into a repository gives beside its ID."""
    return socket.gethostname() or None


def adopt_server_id(identity: dict[str, Any]) -> None:
    """Take the server ID of a catalog that an import brought back, so the server goes on as the one it was."""
    global _SERVER_ID
    adopted = str(identity.get("server_id") or "")
    if not adopted:
        return
    record = {"id": STATE_ID, "server_id": adopted, "created_at": identity.get("created_at") or utc_now()}
    persist_system_state(record)
    with _LOCK:
        _SERVER_ID = adopted
    if mongodb_uri():
        _write_marker(record)


def exported_identity() -> dict[str, Any]:
    identity = load_system_state(STATE_ID) or {}
    return {"server_id": server_id(), "created_at": identity.get("created_at")}


def _wait_for_database() -> None:
    try:
        wait = max(0, int(os.environ.get(DATABASE_WAIT_ENV) or DEFAULT_DATABASE_WAIT_SECONDS))
    except ValueError:
        wait = DEFAULT_DATABASE_WAIT_SECONDS
    deadline = time.monotonic() + wait
    systemd_status.report(systemd_status.WAITING)
    while True:
        if database_status() == DATABASE_OK:
            return
        if time.monotonic() >= deadline:
            raise CatalogDatabaseMissing(
                f"The catalog database cannot be reached at {mongodb_uri()} after {wait} seconds. The server does not "
                "start without it, so that it never runs with an empty catalog. Start MongoDB, or repair it as "
                "doc/ServerStateRecovery.md tells. The service is started again until the database answers.",
                status=systemd_status.UNAVAILABLE,
            )
        logger.warning("The catalog database is not reachable yet; waiting for it to start")
        time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))


def _holds_a_catalog(db: Any) -> bool:
    return any(db.count(collection, {}) for collection in CATALOG_COLLECTIONS)


def check_catalog_database() -> None:
    """Refuse to start without the catalog this server had.

    A server without a configured database, as in tests, keeps its catalog in memory and is not checked.
    """
    global _SERVER_ID
    if not mongodb_uri():
        return
    _wait_for_database()
    db = get_database()
    if db is None:
        raise CatalogDatabaseMissing(
            f"The catalog database cannot be opened at {mongodb_uri()}.", status=systemd_status.UNAVAILABLE
        )
    marker = _read_marker()
    identity = db.get("system_state", "id", STATE_ID)
    empty_allowed = os.environ.get(EMPTY_CATALOG_ENV, "").strip().lower() in {"1", "true", "yes"}
    database = mongodb_db_name()

    if identity and identity.get("server_id"):
        if marker and marker["server_id"] != identity["server_id"] and not empty_allowed:
            raise CatalogDatabaseMissing(
                f"The catalog database {database} holds the catalog of server {identity['server_id']}, but this "
                f"server had catalog {marker['server_id']} (marker {marker_path()}). Point MONGODB_URI and "
                f"MONGODB_DB_NAME at this server's database, or set {EMPTY_CATALOG_ENV}=1 for one start to take the "
                "database as it is."
            )
    elif marker and not _holds_a_catalog(db) and not empty_allowed:
        raise CatalogDatabaseMissing(
            f"The catalog database {database} is missing or empty, but this server had catalog {marker['server_id']} "
            f"since {marker.get('created_at') or 'its first start'} (marker {marker_path()}). The server does not "
            "start with an empty catalog on its own, which would forget its jobs, inventories and restore points. "
            "Restore the database, or start the server once with "
            f"{EMPTY_CATALOG_ENV}=1 and import the newest configuration backup from a repository "
            "(abr system import --repo NAME), as doc/ServerStateRecovery.md tells."
        )
    else:
        # A first start, a database of an earlier version, or an empty start the admin asked for: the catalog
        # goes on under the ID the marker names, or a new one.
        identity = _new_identity(str((marker or {}).get("server_id") or "") or None)
        persist_system_state(identity)
        if marker is not None and empty_allowed and not _holds_a_catalog(db):
            logger.warning(
                "Starting with an empty catalog database %s as %s asks; import a configuration backup to bring the "
                "catalog of server %s back.",
                database,
                EMPTY_CATALOG_ENV,
                identity["server_id"],
            )
    with _LOCK:
        _SERVER_ID = str(identity["server_id"])
    if marker is None or marker.get("server_id") != identity["server_id"] or marker.get("database") != database:
        _write_marker(identity)
