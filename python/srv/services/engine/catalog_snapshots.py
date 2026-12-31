# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import binascii
from typing import Any, Callable

from python.srv.core.mongo_db_wrapper import (
    CATALOG_LOCK,
    TASKS,
    restore_catalog,
    snapshot_catalog,
    users_replaced_by_import,
)
from python.srv.core.secure_archive import (
    ArchiveError,
    WrongPasswordError,
    decrypt_payload,
    encrypt_payload,
)
from python.srv.core.utils import utc_now
from python.srv.services import auth_service, catalog_events, config_backup_copies, config_backups
from python.srv.services.api_errors import api_error
from python.srv.services.auth_service import MIN_PASSWORD_LENGTH
from python.srv.services.engine import common, repository_records
from python.srv.services.engine import system_info as engine_system_info
from python.srv.services.engine.system_info import (
    CATALOG_SNAPSHOT_FORMAT_VERSION,
    PRODUCT_NAME,
)


def _ensure_export_password(password: Any) -> None:
    if not isinstance(password, str) or not password:
        raise api_error(422, "invalid_argument", "password is required")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise api_error(
            422,
            "invalid_argument",
            f"Export password must be at least {MIN_PASSWORD_LENGTH} characters. "
            "It is the only thing protecting the credentials and server configuration in the archive.",
        )


def catalog_snapshot_archive(password: Any, *, session_id: str | None = None) -> tuple[dict[str, Any], bytes]:
    """The catalog and the server configuration, encrypted with the password, and what the archive holds."""
    from python.srv.services import server_identity

    _ensure_export_password(password)

    other_tables: dict[str, Any] = {}
    catalog_events.catalog_exported(other_tables)
    catalog = snapshot_catalog()
    configuration = engine_system_info.snapshot_configuration()
    manifest = {
        "format_version": CATALOG_SNAPSHOT_FORMAT_VERSION,
        "product": PRODUCT_NAME,
        "product_version": engine_system_info.product_version(),
        "exported_at": utc_now(),
        "server_id": server_identity.server_id(),
        "counts": {table: len(records) for table, records in catalog.items() if table != "resources"},
        "configuration_keys": sorted(configuration.keys()),
    }
    if session_id:
        manifest["written_by_session"] = session_id
    archive = encrypt_payload(
        {
            "manifest": manifest,
            "catalog": {**other_tables, **catalog},
            "configuration": configuration,
            "server": server_identity.exported_identity(),
        },
        password,
    )
    return manifest, archive


def _snapshot_repository(payload: dict[str, Any]) -> dict[str, Any] | None:
    name = payload.get("repo") or payload.get("repository")
    record_id = payload.get("repo_id") or payload.get("repository_id")
    if not name and not record_id:
        return None
    return repository_records.stored_repository(name=name, record_id=record_id)


def export_catalog_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """The encrypted catalog export: handed back, or with a repository stored in it as a configuration backup of this
    server, beside those before it."""
    payload = payload if isinstance(payload, dict) else {}
    password = payload.get("password")
    repository = _snapshot_repository(payload)
    if repository is not None:
        _ensure_export_password(password)
        written = config_backups.write_config_backup(repository, password)
        manifest = written.pop("manifest")
        return {"manifest": manifest, "config_backup": written, "warnings": written.pop("warnings", [])}

    manifest, archive = catalog_snapshot_archive(password)
    return {
        "manifest": manifest,
        "archive_base64": base64.b64encode(archive).decode("ascii"),
    }


def list_catalog_snapshots(payload: dict[str, Any]) -> dict[str, Any]:
    """The configuration backups a repository holds, of every server that wrote some."""
    repository = _snapshot_repository(payload if isinstance(payload, dict) else {})
    common._ensure(repository is not None, 422, "invalid_argument", "Name the repository with repo or repo_id")
    return config_backups.list_config_backups(repository)


ENDED_BY_IMPORT = "ended_by_import"
ENDED_BY_IMPORT_MESSAGE = (
    "The configuration export this session was imported from was taken while it {state}, and this server has no "
    "record of how it ended, so the import recorded it as {ended}; nothing it wrote was removed"
)
WROTE_THE_IMPORT_MESSAGE = (
    "This session wrote the configuration backup that was imported, while it ran, so the import recorded it as "
    "completed"
)
_OPEN_STATES = {"queued", "running", "stopping"}
_ENDED_STATUS = {"queued": "canceled", "running": "failed", "stopping": "stopped"}
_STATE_WORDS = {"queued": "waited to start", "running": "ran", "stopping": "was being stopped"}


def _is_open(task: dict[str, Any]) -> bool:
    return common._session_state(task) in _OPEN_STATES


def _ended_by_import(task: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    result = dict(task.get("result") if isinstance(task.get("result"), dict) else {})
    if str(task.get("id") or "") == str(manifest.get("written_by_session") or "-"):
        status, message = "completed", WROTE_THE_IMPORT_MESSAGE
        result.update(progress=100, finished_at=str(manifest.get("exported_at") or now))
    else:
        state = common._session_state(task)
        status = _ENDED_STATUS[state]
        message = ENDED_BY_IMPORT_MESSAGE.format(state=_STATE_WORDS[state], ended=status)
        result.update(finished_at=now, failure_kind=ENDED_BY_IMPORT)
    result["message"] = message
    logs = task.get("logs") if isinstance(task.get("logs"), list) else []
    level = "info" if status == "completed" else "warn"
    entry = {"timestamp": now, "level": level, "component": "session", "message": message}
    return {**task, "status": status, "result": result, "updated_at": now, "logs": [*logs, entry]}


def _settle_tasks(catalog: dict[str, Any], manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    tasks = catalog.get("tasks")
    if not isinstance(tasks, dict):
        return [], []
    kept: list[str] = []
    ended: list[str] = []
    settled: dict[str, Any] = {}
    for key, task in tasks.items():
        if not isinstance(task, dict):
            settled[key] = task
            continue
        task_id = str(task.get("id") or key)
        current = TASKS.get(task_id)
        if isinstance(current, dict) and (_is_open(task) or _is_open(current)):
            kept.append(task_id)
            continue
        if _is_open(task):
            task = _ended_by_import(task, manifest)
            ended.append(task_id)
        settled[key] = task
    catalog["tasks"] = settled
    return kept, ended


def import_catalog_snapshot(
    payload: dict[str, Any], *, check_server: Callable[[Any], None] | None = None
) -> dict[str, Any]:
    """Import an export given in the request, or the configuration backup of a repository.

    check_server is asked about the server ID in the archive before anything is imported, and raises to refuse it.
    """
    from python.srv.services import server_identity

    password = payload.get("password") if isinstance(payload, dict) else None
    archive_base64 = payload.get("archive_base64") if isinstance(payload, dict) else None
    repository = _snapshot_repository(payload) if isinstance(payload, dict) and not archive_base64 else None
    if repository is not None:
        common._ensure(isinstance(password, str) and bool(password), 422, "invalid_argument", "password is required")
        which = config_backup_copies.checked_choice(payload.get("which"))
        return config_backups.restore_config_backup(
            repository, password, which, from_server=str(payload.get("from_server") or "")
        )
    if (
        not isinstance(password, str)
        or not password
        or not isinstance(archive_base64, str)
        or not archive_base64
    ):
        raise api_error(422, "invalid_argument", "password and archive_base64 are required")

    try:
        archive = base64.b64decode(archive_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise api_error(422, "invalid_export", "archive_base64 is not valid base64") from exc

    try:
        export_payload = decrypt_payload(archive, password)
    except WrongPasswordError as exc:
        raise api_error(422, "wrong_password", str(exc)) from exc
    except ArchiveError as exc:
        raise api_error(422, "invalid_export", str(exc)) from exc

    manifest = export_payload.get("manifest") if isinstance(export_payload, dict) else None
    catalog = export_payload.get("catalog") if isinstance(export_payload, dict) else None

    if not isinstance(manifest, dict) or not isinstance(catalog, dict):
        raise api_error(422, "invalid_export", "This is not system export payload")

    format_version = manifest.get("format_version")
    if format_version != CATALOG_SNAPSHOT_FORMAT_VERSION:
        raise api_error(
            422,
            "incompatible_export",
            f"Export format version {format_version!r} is not supported by this server "
            f"(expects {CATALOG_SNAPSHOT_FORMAT_VERSION}). Restore onto a matching version",
        )

    exported_server = export_payload.get("server") if isinstance(export_payload.get("server"), dict) else None
    if check_server is not None:
        check_server((exported_server or {}).get("server_id"))

    configuration = export_payload.get("configuration")
    if not isinstance(configuration, dict):
        configuration = {}

    replaced = users_replaced_by_import(catalog)
    auth_service.ensure_import_keeps_an_administrator(catalog, replaced)
    replaced_users = sorted(str(user.get("name") or "") for user in replaced)
    with CATALOG_LOCK:
        sessions_kept, sessions_ended = _settle_tasks(catalog, manifest)
        counts = restore_catalog(catalog)
        catalog_events.points_restored(catalog)
    if exported_server:
        # The server goes on as the one the catalog belongs to, so the manifests it wrote stay its own
        server_identity.adopt_server_id(exported_server)
    return {
        "manifest": manifest,
        "restored": counts,
        "replaced_users": replaced_users,
        "sessions_kept": sessions_kept,
        "sessions_ended": sessions_ended,
        "configuration": engine_system_info.configuration_without_secrets(configuration),
    }
