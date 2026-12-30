# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import os
import re
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timezone
from typing import Any, TypeVar

import pymongo
from pymongo.errors import DuplicateKeyError, PyMongoError

from python.srv.db.db_manager import Database
from python.srv.services.api_errors import api_error

from .credential_encryption import (
    KEY_REPAIR_HINT,
    CredentialKeyUnavailable,
    credential_key_path,
    credential_key_problem,
    decrypt_secret,
    encrypt_secret,
    is_encrypted,
    is_token_digest,
    token_digest,
)
from .server_defaults import env_int
from .storage_tool import with_smb_type
from .task_catalog import (
    ENDED_STATUSES,
    NEWEST_KEPT_BY,
    RECENT_SESSIONS_KEPT,
    TaskCatalog,
    stays_whole,
    stays_whole_query,
)
from .utils import utc_now

HYPERVISORS: dict[str, dict[str, Any]] = {}
RESOURCES_BY_HV: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
JOBS: dict[str, dict[str, Any]] = {}
TASKS = TaskCatalog(lambda task_id: _stored_task(task_id))
REPOSITORIES: dict[str, dict[str, Any]] = {}
BACKUPS: dict[str, dict[str, Any]] = {}
USERS: dict[str, dict[str, Any]] = {}
# Custom roles by ID; the built-in ones live in services/rbac.py.
CUSTOM_ROLES: dict[str, dict[str, Any]] = {}
SESSIONS: dict[str, dict[str, Any]] = {}
_SESSION_USES: Counter[str] = Counter()
_SESSION_USES_LOCK = threading.Lock()
# Audit records when there is no catalog database, newest last.
AUDIT_RECORDS: deque[dict[str, Any]] = deque(maxlen=10_000)
SYSTEM_STATE: dict[str, dict[str, Any]] = {}

# A stored record is never changed, only replaced by a new one, so whoever holds one can read it without a lock.
# TASK_LOCK guards every change of a session that starts from its stored record. Whoever needs both takes it first.
TASK_LOCK = threading.Lock()
CATALOG_LOCK = threading.RLock()

LOGGER = logging.getLogger(__name__)
_DATABASE: Database | None = None

_T = TypeVar("_T")


CATALOG_UNAVAILABLE_MESSAGE = "The catalog database is unavailable. Retry once it recovers."
CATALOG_WRITE_FAILED_MESSAGE = "The catalog database is unavailable; the change was not applied. Retry once it recovers."
REMOVAL_BATCH = 1000


def _run_db_write(write: Callable[[], _T]) -> _T:
    try:
        return write()
    except DuplicateKeyError as exc:
        key_value = exc.details.get("keyValue") if isinstance(exc.details, dict) else None
        detail = ", ".join(f"{key}={value!r}" for key, value in (key_value or {}).items())
        raise api_error(
            409,
            "catalog_conflict",
            f"This change conflicts with an existing catalog record{f' ({detail})' if detail else ''}.",
        ) from exc
    except PyMongoError as exc:
        raise api_error(
            503,
            "catalog_unavailable",
            CATALOG_WRITE_FAILED_MESSAGE,
        ) from exc


def catalog_records(mapping: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return list(mapping.values())


def catalog_entries(mapping: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    return list(mapping.items())


def mongodb_uri() -> str | None:
    # Read lazily (not at import time) so callers can set MONGODB_URI after this
    # module is imported — e.g. the server entry point defaulting it before the
    # app's startup hook loads persisted records.
    return os.getenv("MONGODB_URI") or None


def mongodb_db_name() -> str:
    return os.environ["MONGODB_DB_NAME"]


def mongodb_client_options() -> dict[str, int]:
    # Bounded pool + sane timeouts so the co-located MongoDB can't be overwhelmed
    # by a burst of connections (and a blip fails fast instead of hanging workers).
    return {
        "max_pool_size": env_int("MONGODB_MAX_POOL_SIZE"),
        "server_selection_timeout_ms": env_int("MONGODB_SERVER_SELECTION_TIMEOUT_MS"),
        "connect_timeout_ms": env_int("MONGODB_CONNECT_TIMEOUT_MS"),
        "socket_timeout_ms": env_int("MONGODB_SOCKET_TIMEOUT_MS"),
    }


def _normalize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _normalize_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    return value


def _normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    return {key: _normalize_value(value) for key, value in record.items()}


def get_database() -> Database | None:
    global _DATABASE
    if _DATABASE is not None:
        return _DATABASE
    uri = mongodb_uri()
    if not uri:
        return None

    try:
        _DATABASE = Database.connect(
            uri=uri,
            db_name=mongodb_db_name(),
            **mongodb_client_options(),
        )
    except Exception as exc:
        LOGGER.warning("MongoDB persistence disabled: %s", exc)
        _DATABASE = None

    return _DATABASE


DATABASE_OK = "ok"
DATABASE_UNAVAILABLE = "unavailable"
DATABASE_NOT_CONFIGURED = "not_configured"
DATABASE_ANSWER_SECONDS = 4.0


def database_status() -> str:
    if not mongodb_uri():
        return DATABASE_NOT_CONFIGURED

    try:
        db = get_database()
        if db is None:
            return DATABASE_UNAVAILABLE
        db.ping()
    except Exception as exc:
        LOGGER.warning("Catalog database is unreachable: %s", exc)
        return DATABASE_UNAVAILABLE

    return DATABASE_OK


def database_answers() -> bool:
    db = get_database()
    if db is None:
        return False
    try:
        with pymongo.timeout(DATABASE_ANSWER_SECONDS):
            db.ping()
    except PyMongoError:
        return False
    return True


def close_database() -> None:
    global _DATABASE
    if _DATABASE is not None:
        _DATABASE.close()
        _DATABASE = None


# A Proxmox VE inventory keeps its API token in metadata.token and its SSH key in metadata.pve.ssh_key.
HYPERVISOR_SECRET_PATHS = (
    ("metadata", "credentials", "password"),
    ("metadata", "token"),
    ("metadata", "pve", "ssh_key"),
)


def _hypervisor_secret_holders(record: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    holders: list[tuple[dict[str, Any], str]] = []
    for path in HYPERVISOR_SECRET_PATHS:
        holder: Any = record
        for key in path[:-1]:
            holder = holder.get(key) if isinstance(holder, dict) else None
        if isinstance(holder, dict) and path[-1] in holder:
            holders.append((holder, path[-1]))
    return holders


def _with_hypervisor_secrets(record: dict[str, Any], convert: Callable[[Any], Any]) -> dict[str, Any]:
    converted = _normalize_record(record)
    for holder, key in _hypervisor_secret_holders(converted):
        holder[key] = convert(holder[key])
    return converted


def _hypervisor_secret_values(record: dict[str, Any] | None) -> list[tuple[str, Any]]:
    return [(key, holder[key]) for holder, key in _hypervisor_secret_holders(record or {})]


def _hypervisor_for_storage(normalized: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return _with_hypervisor_secrets(normalized, encrypt_secret)
    except CredentialKeyUnavailable as exc:
        if _hypervisor_secret_values(normalized) != _hypervisor_secret_values(previous):
            raise api_error(
                503,
                "credential_key_unavailable",
                f"{exc}. The new password is not stored. {KEY_REPAIR_HINT}, then enter the password again.",
                inventory_id=normalized.get("id"),
            ) from exc
        return normalized


def _hypervisor_holds_a_clear_secret(record: dict[str, Any]) -> bool:
    return any(
        isinstance(holder[key], str) and holder[key] and not is_encrypted(holder[key])
        for holder, key in _hypervisor_secret_holders(record)
    )


def load_registered_hypervisors() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    key_problem = credential_key_problem()
    loaded: dict[str, dict[str, Any]] = {}
    unreadable: list[str] = []
    for item in db.find("hypervisors", {}):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        record = _normalize_record(item)
        name = str(record.get("name") or record["id"])
        if key_problem is None and _hypervisor_holds_a_clear_secret(record):
            stored = _with_hypervisor_secrets(record, encrypt_secret)
            _run_db_write(lambda stored=stored: db.upsert("hypervisors", "id", stored))
            LOGGER.info("Encrypted the stored credentials of inventory %s.", name)
        loaded[record["id"]] = _with_hypervisor_secrets(record, decrypt_secret)
        if any(is_encrypted(value) for _key, value in _hypervisor_secret_values(loaded[record["id"]])):
            unreadable.append(name)
            if key_problem is None:
                LOGGER.error(
                    "The stored password of inventory %s cannot be decrypted with the credential key at %s: it "
                    "was encrypted with another key. The inventory cannot connect until its password is entered "
                    "again: abr inventory edit --name %s --password",
                    name,
                    credential_key_path(),
                    name,
                )
    if key_problem is not None:
        LOGGER.error(
            "%s. Stored inventory credentials are left as they are until it is fixed: none is encrypted%s. "
            "%s, or move it away and enter each inventory's password again.",
            key_problem,
            f", and inventories {', '.join(unreadable)} cannot connect" if unreadable else "",
            KEY_REPAIR_HINT,
        )
    return loaded


def persist_hypervisor(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            stored = _hypervisor_for_storage(normalized, HYPERVISORS.get(record["id"]))
            _run_db_write(lambda: db.upsert("hypervisors", "id", stored))
        HYPERVISORS[record["id"]] = normalized


def delete_hypervisor(hypervisor_id: str) -> bool:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            def _delete() -> bool:
                deleted = db.delete("hypervisors", "id", hypervisor_id)
                db.delete_hypervisor_resources(hypervisor_id)
                return deleted

            deleted = _run_db_write(_delete)
        else:
            deleted = True
        HYPERVISORS.pop(hypervisor_id, None)
        RESOURCES_BY_HV.pop(hypervisor_id, None)
        return deleted


ENCRYPTION_KEY_FIELDS = ("encryption_key", "source_encryption_key")
ENCRYPTION_KEY_LISTS = ("encryption_keys",)


def _encryption_key_holders(value: Any) -> list[tuple[dict[str, Any], str]]:
    holders: list[tuple[dict[str, Any], str]] = []
    if isinstance(value, dict):
        for name, item in value.items():
            if name in ENCRYPTION_KEY_FIELDS and isinstance(item, str):
                holders.append((value, name))
            elif name in ENCRYPTION_KEY_LISTS and isinstance(item, list):
                holders.extend(
                    (entry, "key") for entry in item if isinstance(entry, dict) and isinstance(entry.get("key"), str)
                )
            else:
                holders.extend(_encryption_key_holders(item))
    elif isinstance(value, list):
        for item in value:
            holders.extend(_encryption_key_holders(item))
    return holders


def _with_encryption_keys(record: dict[str, Any], convert: Callable[[Any], Any]) -> dict[str, Any]:
    converted = _normalize_record(record)
    for holder, key in _encryption_key_holders(converted):
        holder[key] = convert(holder[key])
    return converted


def _clear_encryption_keys(record: dict[str, Any] | None) -> set[str]:
    return {
        holder[key]
        for holder, key in _encryption_key_holders(record or {})
        if holder[key] and not is_encrypted(holder[key])
    }


def _encryption_keys_for_storage(normalized: dict[str, Any]) -> dict[str, Any]:
    try:
        return _with_encryption_keys(normalized, encrypt_secret)
    except CredentialKeyUnavailable:
        return normalized


def _job_for_storage(normalized: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return _with_encryption_keys(normalized, encrypt_secret)
    except CredentialKeyUnavailable as exc:
        if _clear_encryption_keys(normalized) - _clear_encryption_keys(previous):
            raise api_error(
                503,
                "credential_key_unavailable",
                f"{exc}. The new encryption key is not stored. {KEY_REPAIR_HINT}, then give the key again.",
                job_id=normalized.get("id"),
            ) from exc
        return normalized


def _load_with_encryption_keys(db: Database, collection: str, label: str) -> dict[str, dict[str, Any]]:
    return dict(_read_with_encryption_keys(db, collection, label, db.find(collection, {})))


def _read_with_encryption_keys(
    db: Database, collection: str, label: str, records: Iterable[dict[str, Any]]
) -> Iterator[tuple[str, dict[str, Any]]]:
    key_problem = credential_key_problem()
    encrypted = 0
    left_clear = 0
    unreadable: list[str] = []
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        record = _normalize_record(item)
        if _clear_encryption_keys(record):
            if key_problem is None:
                stored = _with_encryption_keys(record, encrypt_secret)
                _run_db_write(lambda stored=stored: db.upsert(collection, "id", stored))
                encrypted += 1
            else:
                left_clear += 1
        readable = _with_encryption_keys(record, decrypt_secret)
        if any(is_encrypted(holder[key]) for holder, key in _encryption_key_holders(readable)):
            unreadable.append(str(record.get("name") or record["id"]))
        yield record["id"], readable
    if encrypted:
        LOGGER.info("Encrypted the stored encryption keys of %d %s.", encrypted, label)
    if left_clear:
        LOGGER.error(
            "%s. The stored encryption keys of %d %s stay as they are until it is fixed: none is encrypted. %s.",
            key_problem,
            left_clear,
            label,
            KEY_REPAIR_HINT,
        )
    if unreadable and collection == "jobs":
        LOGGER.error(
            "The stored encryption keys of jobs %s cannot be decrypted with the credential key at %s%s. Their "
            "backups are refused, and so is a restore that needs those keys, until it is fixed: %s, or give the key "
            "again with abr job edit --set-encryption, and abr restore start --encryption-key for a restore.",
            ", ".join(unreadable),
            credential_key_path(),
            f" ({key_problem})" if key_problem else ": they were encrypted with another key",
            KEY_REPAIR_HINT,
        )
    elif unreadable:
        LOGGER.warning(
            "The stored encryption keys of %d %s cannot be decrypted with the credential key at %s.",
            len(unreadable),
            label,
            credential_key_path(),
        )


def load_jobs() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    return _load_with_encryption_keys(db, "jobs", "jobs")


def persist_job(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            stored = _job_for_storage(normalized, JOBS.get(record["id"]))
            _run_db_write(lambda: db.upsert("jobs", "id", stored))
        JOBS[record["id"]] = normalized


def update_job(job_id: str, change: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any] | None:
    """Save what change makes of the job as it is stored now, so that an edit and a run that end together both stay.

    Answers the saved job, or None when change answered None or the job is gone: a late save must not bring it back."""
    with CATALOG_LOCK:
        stored = JOBS.get(job_id)
        changed = change(dict(stored)) if isinstance(stored, dict) else None
        if changed is None:
            return None
        persist_job(changed)
        return JOBS[job_id]


def delete_job(job_id: str) -> bool:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            deleted = _run_db_write(lambda: db.delete("jobs", "id", job_id))
        else:
            deleted = True
        JOBS.pop(job_id, None)
        return deleted


REPOSITORY_SECRET_PATHS = (("metadata", "password"), ("metadata", "host_password"), ("metadata", "s3", "secret_key"))


def _repository_secret_holders(record: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    holders: list[tuple[dict[str, Any], str]] = []
    for path in REPOSITORY_SECRET_PATHS:
        holder: Any = record
        for key in path[:-1]:
            holder = holder.get(key) if isinstance(holder, dict) else None
        if isinstance(holder, dict) and path[-1] in holder:
            holders.append((holder, path[-1]))
    return holders


def _with_repository_secrets(record: dict[str, Any], convert: Callable[[Any], Any]) -> dict[str, Any]:
    converted = _normalize_record(record)
    for holder, key in _repository_secret_holders(converted):
        holder[key] = convert(holder[key])
    return converted


def _repository_secret_values(record: dict[str, Any] | None) -> list[tuple[str, Any]]:
    return [(key, holder[key]) for holder, key in _repository_secret_holders(record or {})]


def _repository_holds_a_clear_secret(record: dict[str, Any]) -> bool:
    return any(
        isinstance(value, str) and value and not is_encrypted(value)
        for _key, value in _repository_secret_values(record)
    )


def _repository_for_storage(normalized: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return _with_repository_secrets(normalized, encrypt_secret)
    except CredentialKeyUnavailable as exc:
        if _repository_secret_values(normalized) != _repository_secret_values(previous):
            raise api_error(
                503,
                "credential_key_unavailable",
                f"{exc}. The new password or secret key of repository {normalized.get('name') or normalized.get('id')} "
                f"is not stored. {KEY_REPAIR_HINT}, then enter it again.",
                repository_id=normalized.get("id"),
            ) from exc
        return normalized


def refuse_unstorable_repository_secrets(record: dict[str, Any], previous: dict[str, Any] | None) -> None:
    _repository_for_storage(_normalize_record(record), previous)


def load_repositories() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    key_problem = credential_key_problem()
    loaded: dict[str, dict[str, Any]] = {}
    unreadable: list[str] = []
    for item in db.find("repositories", {}):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        record = _normalize_record(item)
        name = str(record.get("name") or record["id"])
        if key_problem is None and _repository_holds_a_clear_secret(record):
            stored = _with_repository_secrets(record, encrypt_secret)
            _run_db_write(lambda stored=stored: db.upsert("repositories", "id", stored))
            LOGGER.info("Encrypted the stored password or secret key of repository %s.", name)
        loaded[record["id"]] = _with_repository_secrets(record, decrypt_secret)
        if any(is_encrypted(value) for _key, value in _repository_secret_values(loaded[record["id"]])):
            unreadable.append(name)
            if key_problem is None:
                LOGGER.error(
                    "The stored password or secret key of repository %s cannot be decrypted with the credential key "
                    "at %s: it was encrypted with another key. Enter it again: abr repo edit --name %s --password, "
                    "or --secret-key for an S3 repository.",
                    name,
                    credential_key_path(),
                    name,
                )
    if key_problem is not None and any(_repository_secret_values(record) for record in loaded.values()):
        LOGGER.error(
            "%s. Stored repository passwords and secret keys are left as they are until it is fixed: none is "
            "encrypted%s. %s.",
            key_problem,
            f", and repositories {', '.join(unreadable)} cannot use theirs" if unreadable else "",
            KEY_REPAIR_HINT,
        )
    return loaded


def persist_repository(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            stored = _repository_for_storage(normalized, REPOSITORIES.get(record["id"]))
            _run_db_write(lambda: db.upsert("repositories", "id", stored))
        REPOSITORIES[record["id"]] = normalized


def delete_repository(repository_id: str) -> bool:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            deleted = _run_db_write(lambda: db.delete("repositories", "id", repository_id))
        else:
            deleted = True
        REPOSITORIES.pop(repository_id, None)
        return deleted


def load_backups() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    return _load_with_encryption_keys(db, "backups", "restore points")


BACKUP_DROPPABLE_FIELDS = ("manifest_pending", "manifest_error", "missing_ancestor_id")


def persist_backup(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            stored = _encryption_keys_for_storage(normalized)
            before = BACKUPS.get(record["id"]) or {}
            dropped = tuple(field for field in BACKUP_DROPPABLE_FIELDS if field in before and field not in stored)
            if dropped:
                _run_db_write(lambda: db.upsert("backups", "id", stored, unset=dropped))
            else:
                _run_db_write(lambda: db.upsert("backups", "id", stored))
        BACKUPS[record["id"]] = normalized


def delete_backup(backup_id: str) -> bool:
    from python.srv.services import session_manifests

    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            deleted = _run_db_write(lambda: db.delete("backups", "id", backup_id))
        else:
            deleted = True
        BACKUPS.pop(backup_id, None)
    # The manifest stays in the repository with the session; the catalog's copy goes with the point
    session_manifests.drop_manifest(backup_id)
    return deleted


def load_system_state(state_id: str) -> dict[str, Any] | None:
    db = get_database()
    if db is not None:
        try:
            record = db.get("system_state", "id", state_id)
        except PyMongoError as exc:
            with CATALOG_LOCK:
                known = SYSTEM_STATE.get(state_id)
            if known is None:
                raise api_error(503, "catalog_unavailable", CATALOG_UNAVAILABLE_MESSAGE) from exc
            return dict(known)
        normalized = _normalize_record(record) if isinstance(record, dict) else None
        with CATALOG_LOCK:
            if normalized is None:
                SYSTEM_STATE.pop(state_id, None)
            else:
                SYSTEM_STATE[state_id] = dict(normalized)
        return normalized
    with CATALOG_LOCK:
        record = SYSTEM_STATE.get(state_id)
        return dict(record) if record else None


def persist_system_state(record: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            _run_db_write(lambda: db.upsert("system_state", "id", record))
        SYSTEM_STATE[str(record["id"])] = dict(record)


# The authenticator secret in use, and one being enrolled.
USER_SECRET_FIELDS = ("totp_secret", "totp_pending_secret")
USER_DROPPABLE_FIELDS = ("passwd_name",)


def load_users() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    loaded: dict[str, dict[str, Any]] = {}
    for item in db.find("users", {}):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        record = _normalize_record(item)
        for field in USER_SECRET_FIELDS:
            if record.get(field):
                record[field] = decrypt_secret(record[field])
        if is_encrypted(record.get("totp_secret")):
            LOGGER.error(
                "The authenticator secret of user %s cannot be decrypted with the credential key at %s. "
                "The user signs in with a recovery code, or an Administrator resets their two-factor sign-in.",
                record.get("name"),
                credential_key_path(),
            )
        loaded[record["id"]] = record
    return loaded


def _user_for_storage(normalized: dict[str, Any]) -> dict[str, Any]:
    """In memory the authenticator secrets are in clear, like an inventory's
    password, so a catalog export carries them inside its own password-protected
    file and an import encrypts them again with this server's key."""
    try:
        return {
            **normalized,
            **{field: encrypt_secret(normalized[field]) for field in USER_SECRET_FIELDS if normalized.get(field)},
        }
    except CredentialKeyUnavailable as exc:
        raise api_error(
            503,
            "credential_key_unavailable",
            f"{exc}. The authenticator secret is not stored. {KEY_REPAIR_HINT}, then set up two-factor sign-in again.",
            user_id=normalized.get("id"),
        ) from exc


def persist_user(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            stored = _user_for_storage(normalized)
            before = USERS.get(record["id"]) or {}
            dropped = tuple(field for field in USER_DROPPABLE_FIELDS if field in before and field not in stored)
            if dropped:
                _run_db_write(lambda: db.upsert("users", "id", stored, unset=dropped))
            else:
                _run_db_write(lambda: db.upsert("users", "id", stored))
        USERS[record["id"]] = normalized


def replace_user_password(user_id: str, verified: str, passwd: str) -> bool:
    with CATALOG_LOCK:
        current = USERS.get(user_id)
        if current is None or current.get("passwd") != verified:
            return False
        db = get_database()
        if db is not None and not _run_db_write(
            lambda: db.update_if("users", {"id": user_id, "passwd": verified}, {"passwd": passwd}, unset=("passwd_name",))
        ):
            return False
        updated = {**current, "passwd": passwd}
        updated.pop("passwd_name", None)
        USERS[user_id] = updated
        return True


def delete_user(user_id: str) -> bool:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            deleted = _run_db_write(lambda: db.delete("users", "id", user_id))
        else:
            deleted = True
        USERS.pop(user_id, None)
        return deleted


def load_custom_roles() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    return {
        item["id"]: _normalize_record(item)
        for item in db.find("roles", {})
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def persist_custom_role(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            _run_db_write(lambda: db.upsert("roles", "id", normalized))
        CUSTOM_ROLES[record["id"]] = normalized


def delete_custom_role(role_id: str) -> bool:
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            deleted = _run_db_write(lambda: db.delete("roles", "id", role_id))
        else:
            deleted = True
        CUSTOM_ROLES.pop(role_id, None)
        return deleted


def session_key(token: str) -> str:
    return token_digest(token)


def get_session(token: str) -> dict[str, Any] | None:
    return SESSIONS.get(session_key(token))


def _moment_of(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def begin_session_use(token: str) -> None:
    with _SESSION_USES_LOCK:
        _SESSION_USES[session_key(token)] += 1


def end_session_use(token: str) -> None:
    key = session_key(token)
    with _SESSION_USES_LOCK:
        _SESSION_USES[key] -= 1
        if _SESSION_USES[key] <= 0:
            del _SESSION_USES[key]


def login_session_expired(session: dict[str, Any], now: datetime) -> bool:
    expires_at = _moment_of(session.get("expires_at"))
    absolute_expires_at = _moment_of(session.get("absolute_expires_at"))
    if expires_at is None or (absolute_expires_at is not None and absolute_expires_at <= now):
        return True
    return expires_at <= now and session.get("token") not in _SESSION_USES


def load_sessions() -> dict[str, dict[str, Any]]:
    db = get_database()
    if db is None:
        return {}

    rehashed = db.rehash_legacy_session_tokens(token_digest)
    if rehashed:
        LOGGER.info("Replaced %d stored session token(s) with their digests.", rehashed)
    now = datetime.now(timezone.utc)
    loaded: dict[str, dict[str, Any]] = {}
    expired: list[str] = []
    for item in db.find("sessions", {}):
        if not isinstance(item, dict) or not is_token_digest(item.get("token")):
            continue
        if login_session_expired(item, now):
            expired.append(item["token"])
        else:
            loaded[item["token"]] = _normalize_record(item)
    try:
        for start in range(0, len(expired), REMOVAL_BATCH):
            db.delete_many("sessions", {"token": {"$in": expired[start : start + REMOVAL_BATCH]}})
    except PyMongoError as exc:
        LOGGER.warning("Could not remove the expired login sessions from the catalog; the history clean-up retries: %s", exc)
    else:
        if expired:
            LOGGER.info("Removed %d expired login session(s) from the catalog.", len(expired))
    return loaded


def persist_session(record: dict[str, Any]) -> None:
    stored = dict(record)
    if isinstance(stored.get("token"), str) and not is_token_digest(stored["token"]):
        stored["token"] = session_key(stored["token"])
    normalized = _normalize_record(stored)
    with CATALOG_LOCK:
        db = get_database()
        if db is not None:
            _run_db_write(lambda: db.upsert("sessions", "token", normalized))
        SESSIONS[normalized["token"]] = normalized


def renew_session(token: str, fields: dict[str, Any], *, keep_unsaved: bool = False) -> dict[str, Any] | None:
    """Set fields of a login session, in the catalog and in memory.

    keep_unsaved has them hold in memory although the catalog cannot be written, as a renewal must, so that an outage of
    the database signs nobody out. The failure of the write is raised either way."""
    key = session_key(token)
    with CATALOG_LOCK:
        current = SESSIONS.get(key)
        if current is None:
            return None
        merged = dict(current)
        merged.update(fields)
        normalized = _normalize_record(merged)
        if keep_unsaved:
            SESSIONS[key] = normalized
        db = get_database()
        if db is not None:
            _run_db_write(lambda: db.upsert("sessions", "token", normalized))
        SESSIONS[key] = normalized
        return normalized


def delete_session(token: str) -> bool:
    key = session_key(token)
    with CATALOG_LOCK:
        SESSIONS.pop(key, None)
        db = get_database()
        if db is not None:
            return db.delete("sessions", "token", key)
    return True


def delete_sessions_for_user(user_id: str) -> None:
    with CATALOG_LOCK:
        for token in [tok for tok, session in SESSIONS.items() if session.get("user_id") == user_id]:
            SESSIONS.pop(token, None)
        db = get_database()
        if db is not None:
            for session in db.find("sessions", {"user_id": user_id}):
                token = session.get("token")
                if isinstance(token, str):
                    db.delete("sessions", "token", token)


def delete_other_sessions_for_user(user_id: str, keep_token: str) -> None:
    keep_key = session_key(keep_token)
    with CATALOG_LOCK:
        for token in [
            tok for tok, session in SESSIONS.items() if session.get("user_id") == user_id and tok != keep_key
        ]:
            SESSIONS.pop(token, None)
        db = get_database()
        if db is not None:
            for session in db.find("sessions", {"user_id": user_id}):
                token = session.get("token")
                if isinstance(token, str) and token != keep_key:
                    db.delete("sessions", "token", token)


def remove_tasks(chosen: dict[str, dict[str, Any]]) -> int:
    removed = 0
    ids = list(chosen)
    for start in range(0, len(ids), REMOVAL_BATCH):
        with CATALOG_LOCK:
            db = get_database()
            batch = _unchanged_tasks(db, chosen, ids[start : start + REMOVAL_BATCH])
            if not batch:
                continue
            if db is not None:
                _run_db_write(lambda db=db, batch=batch: db.delete_many("tasks", {"id": {"$in": batch}}))
            TASKS.forget(batch)
            removed += len(batch)
    return removed


def _unchanged_tasks(db: Database | None, chosen: dict[str, dict[str, Any]], task_ids: list[str]) -> list[str]:
    unchanged = [task_id for task_id in task_ids if TASKS.in_memory(task_id) is chosen[task_id]]
    stored = [task_id for task_id in task_ids if TASKS.in_memory(task_id) is None]
    if db is not None and stored:
        for record in db.select("tasks", {"id": {"$in": stored}}, fields={"id": 1, "updated_at": 1}):
            if _normalize_value(record.get("updated_at")) == chosen[record["id"]].get("updated_at"):
                unchanged.append(record["id"])
    return unchanged


def remove_audit_records_before(cutoff: str) -> int:
    db = get_database()
    if db is not None:
        removed = 0
        while True:
            batch = _run_db_write(lambda: db.delete_batch("audit", {"timestamp": {"$lt": cutoff}}, REMOVAL_BATCH))
            removed += batch
            if not batch:
                return removed
    with CATALOG_LOCK:
        kept = [record for record in AUDIT_RECORDS if str(record.get("timestamp") or "") >= cutoff]
        removed = len(AUDIT_RECORDS) - len(kept)
        AUDIT_RECORDS.clear()
        AUDIT_RECORDS.extend(kept)
    return removed


def count_audit_records(before: str | None = None) -> int:
    query = {"timestamp": {"$lt": before} if before is not None else {"$gte": ""}}
    db = get_database()
    if db is not None:
        return db.count("audit", query)
    with CATALOG_LOCK:
        return sum(1 for record in AUDIT_RECORDS if before is None or str(record.get("timestamp") or "") < before)


def audit_timestamp_at(rank: int, *, newest: bool) -> str | None:
    db = get_database()
    if db is not None:
        value = db.value_at_rank("audit", "timestamp", rank, descending=newest)
        return str(value) if value is not None else None
    with CATALOG_LOCK:
        stamps = sorted((str(record.get("timestamp") or "") for record in AUDIT_RECORDS), reverse=newest)
    return stamps[rank] if 0 <= rank < len(stamps) else None


def remove_login_sessions(expired: Callable[[dict[str, Any]], bool]) -> int:
    with CATALOG_LOCK:
        db = get_database()
        stored = db.find("sessions", {}) if db is not None else catalog_records(SESSIONS)
        tokens = [str(item["token"]) for item in stored if isinstance(item.get("token"), str) and expired(item)]
        for start in range(0, len(tokens), REMOVAL_BATCH):
            batch = tokens[start : start + REMOVAL_BATCH]
            if db is not None:
                _run_db_write(lambda batch=batch: db.delete_many("sessions", {"token": {"$in": batch}}))
        for token in tokens:
            SESSIONS.pop(token, None)
    return len(tokens)


def append_audit_record(record: dict[str, Any]) -> None:
    db = get_database()
    if db is not None:
        _run_db_write(lambda: db.insert("audit", record))
        return
    with CATALOG_LOCK:
        AUDIT_RECORDS.append(dict(record))


def _matches_audit_query(record: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, wanted in query.items():
        value = record.get(key)
        if isinstance(wanted, dict):
            if "$gte" in wanted and not (isinstance(value, str) and value >= wanted["$gte"]):
                return False
            if "$lte" in wanted and not (isinstance(value, str) and value <= wanted["$lte"]):
                return False
            if "$regex" in wanted and not (isinstance(value, str) and re.search(wanted["$regex"], value)):
                return False
        elif value != wanted:
            return False
    return True


def query_audit_records(query: dict[str, Any], *, offset: int, limit: int) -> tuple[list[dict[str, Any]], int]:
    """Newest-first page of audit records matching ``query``: exact values, a
    ``{"$gte"/"$lte": ...}`` range on a timestamp, or a ``{"$regex": "^prefix"}``
    on a function ID."""
    db = get_database()
    if db is not None:
        return db.find_page("audit", query, sort_field="timestamp", skip=offset, limit=limit)
    with CATALOG_LOCK:
        matches = [dict(record) for record in reversed(AUDIT_RECORDS) if _matches_audit_query(record, query)]
    return matches[offset : offset + limit], len(matches)


class _SavedSession:
    """A running session as the database holds it, so that an update can write only what changed since.

    sure is False from the start of a write until it succeeded: a failed one may have reached the database.
    The lock keeps the writes of the session in order. Whoever holds it takes no lock of the catalog."""

    __slots__ = ("lock", "record", "sure")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.record: dict[str, Any] | None = None
        self.sure = False


_SAVED_SESSIONS: dict[str, _SavedSession] = {}
_RUNNING_STATES = ("running", "stopping")
# The lists of a session that only grow while it runs
_GROWING_LISTS = ("logs", "warnings")
_FIELDS_LEFT_OUT = ("id", "created_at", "updated_at")


_STORED_KEYS_QUERY = {
    "$or": [
        {"parameters.encryption_key": {"$gt": ""}},
        {"parameters.source_encryption_key": {"$gt": ""}},
        {"parameters.encryption_keys": {"$gt": []}},
    ]
}


def readable_task(record: dict[str, Any]) -> dict[str, Any]:
    return _with_encryption_keys(record, decrypt_secret)


def _stored_task(task_id: str) -> dict[str, Any] | None:
    db = get_database()
    record = db.get("tasks", "id", task_id) if db is not None else None
    return readable_task(record) if isinstance(record, dict) else None


def load_tasks() -> None:
    _SAVED_SESSIONS.clear()
    TASKS.clear()
    db = get_database()
    if db is None:
        return

    for _session in _read_with_encryption_keys(db, "tasks", "sessions", db.stream("tasks", _STORED_KEYS_QUERY)):
        pass
    whole = map(readable_task, db.stream("tasks", stays_whole_query()))
    TASKS.update((task["id"], task) for task in whole if stays_whole(task))
    newest_first = [("created_at", pymongo.DESCENDING), ("id", pymongo.DESCENDING)]
    recent = db.select("tasks", {}, fields={"logs": 0}, sort=newest_first, limit=RECENT_SESSIONS_KEPT)
    known = {record["id"] for record in recent}
    ended = {"status": {"$in": list(ENDED_STATUSES)}}
    newest_of_vms = [task_id for task_id in db.newest_ids("tasks", ended, NEWEST_KEPT_BY) if task_id not in known]
    for start in range(0, len(newest_of_vms), REMOVAL_BATCH):
        chosen = {"id": {"$in": newest_of_vms[start : start + REMOVAL_BATCH]}}
        recent.extend(db.select("tasks", chosen, fields={"logs": 0}))
    TASKS.add_recent(readable_task(record) for record in recent if TASKS.in_memory(record["id"]) is None)


def name_job_on_stored_tasks(job_id: str, name: str) -> None:
    db = get_database()
    if db is not None:
        query = {"job_id": job_id, "parameters": {"$type": "object"}, "parameters.job_name": {"$ne": name}}
        _run_db_write(lambda: db.set_where("tasks", query, {"parameters.job_name": name}))


def persist_task(record: dict[str, Any]) -> None:
    normalized = _normalize_record(record)
    task_id = record["id"]
    with CATALOG_LOCK:
        db = get_database()
        if db is None:
            TASKS[task_id] = normalized
            return
        stored = _encryption_keys_for_storage(normalized)
        saved = _SAVED_SESSIONS.setdefault(task_id, _SavedSession())
        with saved.lock:
            saved.sure = False
            _run_db_write(lambda: db.upsert("tasks", "id", stored))
            saved.record, saved.sure = normalized, True
            TASKS[task_id] = normalized
        if normalized.get("status") not in _RUNNING_STATES:
            _SAVED_SESSIONS.pop(task_id, None)
            TASKS.settle(task_id, normalized)


def _write_session_changes(db: Database, saved: _SavedSession, task: dict[str, Any]) -> bool:
    """Write what changed in a session since it was saved. False when that is not known or not what the database holds."""
    known = saved.record
    if known is None:
        return False
    match: dict[str, Any] = {"id": task["id"]}
    added: dict[str, Any] = {}
    fields: dict[str, Any] = {}
    for name, value in task.items():
        before = known.get(name)
        if name in _FIELDS_LEFT_OUT:
            continue
        if name in _GROWING_LISTS and isinstance(before, list) and isinstance(value, list):
            if value[: len(before)] != before:
                return False
            match[name] = {"$size": len(before)}
            if len(value) > len(before):
                added[name] = value[len(before) :]
        elif not saved.sure or name not in known or (value is not before and value != before):
            fields[name] = value
    stored = _encryption_keys_for_storage({"fields": fields, "added": added})
    saved.sure = False
    written = _run_db_write(lambda: db.update_if("tasks", match, stored["fields"], added=stored["added"]))
    if written:
        saved.record, saved.sure = task, True
    return written


def save_progress(task_id: str) -> None:
    """Save the stored record of a running session after an update of it.

    The database is asked without the locks of the catalog, so while it is slow or away the other sessions go on.
    What a failed save left out goes with the next one."""
    db = get_database()
    if db is None:
        return
    saved = _SAVED_SESSIONS.setdefault(task_id, _SavedSession())
    with saved.lock:
        task = TASKS.get(task_id)
        written = task is None or (task is saved.record and saved.sure) or _write_session_changes(db, saved, task)
    if written:
        if task is None or task.get("status") not in _RUNNING_STATES:
            _SAVED_SESSIONS.pop(task_id, None)
            if task is not None:
                TASKS.settle(task_id, task)
        return
    with TASK_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            persist_task(task)


def load_queued_tasks(limit: int | None = None) -> list[dict[str, Any]]:
    """The queued sessions, oldest first. One that was stopped since the database was read is left out."""
    db = get_database()
    if db is not None:
        records = db.get_queued_tasks(limit=limit)
        queued: list[dict[str, Any]] = []
        with TASK_LOCK:
            for item in records:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    continue
                task = TASKS.get(item["id"])
                if task is not None and task.get("status") == "queued":
                    TASKS[item["id"]] = task
                    queued.append(task)
        return queued

    with TASK_LOCK:
        queued = [
            dict(task) for task in TASKS.values() if task.get("status") == "queued"
        ]
    queued.sort(key=lambda item: str(item.get("created_at", "")))
    if limit is not None:
        queued = queued[:limit]
    return queued


def claim_task(task_id: str) -> dict[str, Any] | None:
    """Mark a queued session as running and answer its record, a copy for the worker to change, or None if it no longer
    waits."""
    db = get_database()
    if db is not None:
        # The database and the memory change in one step, so that neither a stop nor a save falls between them
        with TASK_LOCK, CATALOG_LOCK:
            claimed = db.claim_task(task_id)
            if not isinstance(claimed, dict):
                return None
            TASKS[task_id] = _with_encryption_keys(claimed, decrypt_secret)
            return _normalize_record(TASKS[task_id])

    with TASK_LOCK:
        task = TASKS.get(task_id)
        if not task or task.get("status") != "queued":
            return None
        TASKS[task_id] = _normalize_record({**task, "status": "running", "updated_at": utc_now()})
        return _normalize_record(TASKS[task_id])


def load_resources() -> dict[str, dict[tuple[str, str], dict[str, Any]]]:
    db = get_database()
    if db is None:
        return {}

    grouped: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for hypervisor_id in HYPERVISORS:
        bucket: dict[tuple[str, str], dict[str, Any]] = {}
        for resource in db.get_hypervisor_resources(hypervisor_id):
            normalized = _normalize_record(resource)
            bucket[(normalized["resource_type"], normalized["external_id"])] = (
                normalized
            )
        grouped[hypervisor_id] = bucket
    return grouped


def replace_resources_for_hypervisor(
    hypervisor_id: str, resources: list[dict[str, Any]]
) -> None:
    bucket: dict[tuple[str, str], dict[str, Any]] = {}
    for resource in resources:
        normalized = _normalize_record(resource)
        bucket[(normalized["resource_type"], normalized["external_id"])] = normalized

    with CATALOG_LOCK:
        if hypervisor_id not in HYPERVISORS:
            return

        db = get_database()
        if db is not None:
            _run_db_write(lambda: db.replace_hypervisor_resources(hypervisor_id, list(bucket.values())))
        RESOURCES_BY_HV[hypervisor_id] = bucket


def snapshot_catalog() -> dict[str, Any]:
    """The catalog as it is now. Its records are the stored ones, which later changes replace, so only read them."""
    from python.srv.core.task_history import AllTasks

    with CATALOG_LOCK:
        db = get_database()
        return {
            "hypervisors": dict(HYPERVISORS),
            "repositories": dict(REPOSITORIES),
            "jobs": dict(JOBS),
            "backups": dict(BACKUPS),
            "tasks": dict(TASKS) if db is None else AllTasks(db),
            "users": dict(USERS),
            "roles": dict(CUSTOM_ROLES),
            "resources": {hypervisor_id: list(bucket.values()) for hypervisor_id, bucket in RESOURCES_BY_HV.items()},
        }


def users_replaced_by_import(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    incoming: dict[str, dict[str, Any]] = {}
    for user in (snapshot.get("users") or {}).values():
        name = str(user.get("name") or "")
        if name in incoming and incoming[name].get("id") != user.get("id"):
            raise api_error(422, "invalid_export", f"The export holds two different users named {name!r}.")
        incoming[name] = user
    return [
        existing
        for existing in USERS.values()
        if str(existing.get("name") or "") in incoming
        and incoming[str(existing.get("name") or "")].get("id") != existing.get("id")
    ]


def _role_name_key(record: dict[str, Any]) -> str:
    return re.sub(r"[\s_-]+", "_", str(record.get("name") or "").strip().lower())


def roles_replaced_by_import(snapshot: dict[str, Any]) -> dict[str, str]:
    """Current custom roles an import replaces with a same-named one of another
    ID, as {current ID: imported ID}; their users move to the imported role."""
    incoming = {
        _role_name_key(role): str(role.get("id"))
        for role in (snapshot.get("roles") or {}).values()
        if isinstance(role, dict) and role.get("id")
    }
    return {
        str(existing["id"]): incoming[_role_name_key(existing)]
        for existing in CUSTOM_ROLES.values()
        if _role_name_key(existing) in incoming and incoming[_role_name_key(existing)] != existing.get("id")
    }


def restore_catalog(snapshot: dict[str, Any]) -> dict[str, int]:
    from python.srv.services.rbac import ROLES_BY_ID, with_default_role

    counts: dict[str, int] = {}
    with CATALOG_LOCK:
        replaced = users_replaced_by_import(snapshot)
        replaced_roles = roles_replaced_by_import(snapshot)
        if get_database() is not None:
            for hypervisor in (snapshot.get("hypervisors") or {}).values():
                _hypervisor_for_storage(_normalize_record(hypervisor), HYPERVISORS.get(hypervisor.get("id")))
            for repository in (snapshot.get("repositories") or {}).values():
                _repository_for_storage(_normalize_record(repository), REPOSITORIES.get(repository.get("id")))
            for user in (snapshot.get("users") or {}).values():
                _user_for_storage(_normalize_record(user))

        # A custom role can never stand in for a built-in one, whatever the
        # export says.
        roles = [
            role for role in (snapshot.get("roles") or {}).values()
            if isinstance(role, dict) and isinstance(role.get("id"), str) and role["id"] not in ROLES_BY_ID
        ]
        for role in roles:
            persist_custom_role(role)
        for current_id in replaced_roles:
            delete_custom_role(current_id)
            LOGGER.info("Import replaces custom role %s with the same-named one from the export.", current_id)
        counts["roles"] = len(roles)

        for existing in replaced:
            delete_sessions_for_user(str(existing["id"]))
            delete_user(str(existing["id"]))
            LOGGER.info("Import replaces user %s with the one from the export.", existing.get("name"))
        for existing in list(USERS.values()):
            if existing.get("role") in replaced_roles:
                persist_user({**existing, "role": replaced_roles[existing["role"]]})
        for user in (snapshot.get("users") or {}).values():
            with_default_role(user)
            if user.get("role") in replaced_roles:
                user["role"] = replaced_roles[user["role"]]
            persist_user(user)
        counts["users"] = len(snapshot.get("users") or {})

        for hypervisor in (snapshot.get("hypervisors") or {}).values():
            persist_hypervisor(hypervisor)
        counts["hypervisors"] = len(snapshot.get("hypervisors") or {})

        for repository in (snapshot.get("repositories") or {}).values():
            with_smb_type(repository)
            persist_repository(repository)
        counts["repositories"] = len(snapshot.get("repositories") or {})

        for job in (snapshot.get("jobs") or {}).values():
            persist_job(job)
        counts["jobs"] = len(snapshot.get("jobs") or {})

        for backup in (snapshot.get("backups") or {}).values():
            persist_backup(backup)
        counts["backups"] = len(snapshot.get("backups") or {})

        for task in (snapshot.get("tasks") or {}).values():
            persist_task(task)
        counts["tasks"] = len(snapshot.get("tasks") or {})

        resource_count = 0
        for hypervisor_id, resources in (snapshot.get("resources") or {}).items():
            replace_resources_for_hypervisor(hypervisor_id, resources)
            resource_count += len(resources)
        counts["resources"] = resource_count

    return counts


def update_hypervisor_unless_reconnected(record: dict[str, Any], fields: dict[str, Any]) -> bool:
    with CATALOG_LOCK:
        if not hypervisor_connection_is_current(record):
            return False
        update_hypervisor_fields(str(record.get("id") or ""), fields)
        return True


def hypervisor_connection_is_current(record: dict[str, Any]) -> bool:
    current = HYPERVISORS.get(str(record.get("id") or ""))
    return isinstance(current, dict) and current.get("connection_revision") == record.get("connection_revision")


def update_hypervisor_fields(
    hypervisor_id: str, fields: dict[str, Any]
) -> dict[str, Any] | None:
    with CATALOG_LOCK:
        current = HYPERVISORS.get(hypervisor_id)
        if current is None:
            return None
        
        merged = dict(current)
        merged.update(fields)

        normalized = _normalize_record(merged)

        db = get_database()
        if db is not None:
            stored = _hypervisor_for_storage(normalized, current)
            _run_db_write(lambda: db.upsert("hypervisors", "id", stored))

        HYPERVISORS[hypervisor_id] = normalized
        return normalized
