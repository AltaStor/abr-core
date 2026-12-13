# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import binascii
import calendar
import json
import logging
import math
import functools
import os
import platform
import re
import shutil
import socket
import stat
import threading
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time, timedelta, timezone
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Iterable
from urllib.parse import urlencode, urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    CATALOG_LOCK,
    DATABASE_NOT_CONFIGURED,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASK_LOCK,
    TASKS,
    catalog_entries,
    catalog_records,
    database_status,
    delete_backup,
    delete_hypervisor,
    delete_job,
    delete_repository,
    load_system_state,
    persist_backup,
    persist_hypervisor,
    persist_job,
    persist_repository,
    persist_system_state,
    persist_task,
    refuse_unstorable_repository_secrets,
    replace_resources_for_hypervisor,
    restore_catalog,
    snapshot_catalog,
    update_hypervisor_fields,
    users_replaced_by_import,
)
from python.srv.core.credential_encryption import (
    KEY_REPAIR_HINT,
    credential_key_problem,
    is_encrypted,
    unreadable_encryption_key_message,
)
from python.srv.core.s3_diagnosis import ACCESS_CHECKS, CONNECTIVITY, describe_probe_failure, describe_s3_failure
from python.srv.core.server_defaults import env_int
from python.srv.core.subprocess_util import run_capped
from python.srv.core.secure_archive import (
    ArchiveError,
    WrongPasswordError,
    decrypt_payload,
    encrypt_payload,
)
from python.srv.core.storage_tool import (
    IMMUTABILITY_MODES,
    IMMUTABILITY_PROBE_FOLDER,
    IMMUTABILITY_RETENTION_SCOPES,
    MANIFEST_BACKUP_NAME,
    STORAGE_LAYOUT_BY_ID,
    STORAGE_LAYOUT_BY_NAME,
    DiskToolCorruptBackup,
    StorageToolError,
    apply_repository_immutability,
    build_s3_location,
    chain_retention_till,
    disk_tool_supports_retention_till,
    condense_disk_tool_message,
    extract_s3_config,
    immutability_is_enabled,
    immutability_rank,
    is_abr_repository,
    is_file_repository,
    is_s3_repository,
    list_disk_tool_backups,
    list_repository_names,
    SECRET_MASK,
    mask_credential_fields,
    normalize_immutability_config,
    normalize_immutability_mode,
    normalize_immutability_retention_scope,
    normalize_s3_prefix,
    probe_repository_access,
    probe_repository_immutability,
    read_storage_backup_info,
    read_storage_folder_info,
    remove_disk_tool_backup,
    s3_block_generation_days,
    s3_endpoint_connect_error,
    sanitize_s3_config,
    verify_disk_tool_backup,
)
from python.srv.core.share_accounts import missing_hosts_account
from python.srv.core.time_zones import load_zone
from python.srv.core.utils import utc_now
from python.srv.services import config_backups, repository_catalog
from python.srv.services.inventory_management import (
    INVENTORY_KIND_BY_TYPE,
    EsxHostInClusterError,
    HyperVAlreadyRegisteredError,
    InventoryProviderRegistry,
    apply_inventory_updates,
    InventoryUnreachableError,
    assert_hyperv_identity_is_new,
    assert_inventory_registrable,
    connection_fields_changed,
    creatable_inventory_types,
    default_port_for_type,
    extract_host,
    inventory_protocol,
    inventory_references,
    inventory_type_from_record,
    normalize_inventory_type,
)
from python.srv.plugins.pve import inventory as pve_inventory
from python.srv.plugins.pve.pve import vm_name_problem
from python.srv.services import audit_service, replication_service
from python.srv.services.backup_copy import (
    apply_copy_settings,
    copy_job_view,
    create_copy_sessions,
    ensure_job_not_used_by_copies,
    ensure_repository_not_used_by_copies,
    has_no_source_left,
    missing_copy_sources,
    no_source_left_message,
)
from python.srv.services.backup_mode import (
    continues_chain_message,
    object_lock_actual_retention_days,
    object_lock_expiry,
    restore_point_copied_at,
    restore_point_taken_at,
)
from python.srv.services import backup_retries, clock_guard, deleted_backups, session_lock
from python.srv.services.share_mount import (
    SMB_FILESYSTEMS,
    mount_holding,
    mount_if_managed,
    read_mounts,
    share_mount_check,
    unmounted_share_message,
)
from python.srv.plugins.hyperv.hyperv import WINRM_PORTS, log_detected_protocol, with_protocol
from python.srv.plugins.hyperv.vhdx_tool import VhdxToolError, ensure_hyperv_repository
from python.srv.plugins.vcenter import disk_transport
from python.srv.services import vsphere_access
from python.srv.plugins.vcenter.vcenter_backup import DEFAULT_COMPRESSION_LEVEL, QUIESCE_FAILURE_ACTIONS

from .api_errors import ApiError, api_error
from . import auth_service
from .auth_service import MIN_PASSWORD_LENGTH

LOGGER = logging.getLogger(__name__)

# Whether `inventory add` kicks off VM discovery in the background. Off by
# default so engine-level tests stay deterministic; the running server enables
# it during startup (see backup_server lifespan). Discovery is best-effort —
# failures are logged, and the lazy discovery inside `job create` remains as the
# safety net if the background scan has not finished or failed.
AUTO_DISCOVER_ON_INVENTORY_ADD = False

# One lock per inventory so a background add-time scan and a lazy job-create
# scan never run concurrently for the same inventory (no duplicate discovery).
_INVENTORY_DISCOVERY_REGISTRY_LOCK = threading.Lock()
_INVENTORY_DISCOVERY_LOCKS: dict[str, threading.Lock] = {}


def _inventory_discovery_lock(inventory_id: str) -> threading.Lock:
    with _INVENTORY_DISCOVERY_REGISTRY_LOCK:
        lock = _INVENTORY_DISCOVERY_LOCKS.get(inventory_id)
        if lock is None:
            lock = threading.Lock()
            _INVENTORY_DISCOVERY_LOCKS[inventory_id] = lock
        return lock


def discover_inventory_vms(inventory_id: str, *, force: bool = False) -> list[dict[str, Any]]:
    """Discover and persist an inventory's resources, idempotently.

    Serialised per-inventory: if another caller (e.g. a background add-time
    scan) already populated VMs while we waited for the lock, we skip the
    rescan instead of running it twice. Propagates ``rescan_inventory``'s
    ``502 inventory_rescan_failed`` if discovery itself fails.
    """
    lock = _inventory_discovery_lock(inventory_id)
    with lock:
        if not force and _resolve_inventory_vm_records(inventory_id):
            return _resolve_inventory_vm_records(inventory_id)
        rescan_inventory(inventory_id)
        return _resolve_inventory_vm_records(inventory_id)


def schedule_inventory_discovery(inventory_id: str, *, force: bool = False) -> threading.Thread:
    """Run discovery for an inventory in a background daemon thread.

    Best-effort: keeps `inventory add` responsive and never lets a discovery
    failure escape. Returns the thread so callers/tests can join if needed.
    ``force`` bypasses discover_inventory_vms's "already has VMs, skip"
    shortcut -- needed by callers (e.g. a completed in-place restore) that
    know the inventory is stale and must actually rescan, not just ensure
    *some* discovery has run at some point.
    """

    def _run() -> None:
        try:
            discover_inventory_vms(inventory_id, force=force)
        except Exception as exc:
            LOGGER.warning(
                "Background inventory discovery could not reach inventory %s: %s", inventory_id, exc
            )
            LOGGER.debug("Inventory discovery failure detail", exc_info=True)

    thread = threading.Thread(
        target=_run,
        name=f"inventory-discovery-{inventory_id}",
        daemon=True,
    )
    thread.start()
    return thread

PRODUCT_NAME = "AltaStor Backup & Replication"
PRODUCT_VERSION = "26.11"
SERVER_PACKAGE_NAME = "altastor-backup-server"
PACKAGE_QUERY_TIMEOUT_SECONDS = 10


def installed_package_versions() -> dict[str, str]:
    try:
        result = run_capped(
            ["dpkg-query", "-W", "-f=${Package} ${Version}\\n", "altastor-*"],
            timeout=PACKAGE_QUERY_TIMEOUT_SECONDS,
            nice=False,
        )
    except Exception:
        LOGGER.debug("Could not read the installed package versions", exc_info=True)
        return {}
    output = result.stdout
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    versions: dict[str, str] = {}
    for line in str(output or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("altastor"):
            versions[parts[0]] = parts[1]
    return versions


@functools.lru_cache(maxsize=1)
def product_version() -> str:
    installed = str(installed_package_versions().get(SERVER_PACKAGE_NAME) or "").strip()
    return installed or PRODUCT_VERSION

REPO_TYPES = ("local", "nfs", "smb", "s3")
# The repository a new backup job stores to when none is named (at most one), and the one the server made itself
# at its first start, the Initial Repo.
DEFAULT_REPOSITORY_MARK = "default_repository"
INITIAL_REPOSITORY_MARK = "initial_repository"


def is_initial_repository_metadata(metadata: dict[str, Any]) -> bool:
    # Until 26.12 the repository the server made carried only default_repository, which then meant both.
    if INITIAL_REPOSITORY_MARK in metadata:
        return bool(metadata[INITIAL_REPOSITORY_MARK])
    return bool(metadata.get(DEFAULT_REPOSITORY_MARK))

PRODUCT_STORAGE_MODE = 0o750
BACKUP_READER_FOLDER_MODE = 0o750

EXECUTION_TYPES = ("Incremental", "ActiveFull", "SyntheticFull")
EXECUTION_REASONS = (
    "FirstRun",
    "ForceFull",
    "ForceSynthetic",
    "ActiveFullWindow",
    "SyntheticFullWindow",
    "ActiveOverridesSynthetic",
    "RepositorySyntheticUnsupportedEscalatedToActive",
    "StandardIncremental",
    "EncryptionKeyChanged",
    "IncrementalFallbackToFull",
    "VmConfigurationChanged",
    "DamagedChain",
)
JOB_TYPES = ("backup", "backup-copy", "replication", "config-backup")
BACKUP_KEEPING_JOB_TYPES = ("backup", "backup-copy")
COPY_SHARED_KEYS = ("source_job", "source_job_id")
COPY_JOB_FIELDS = (
    "copy_mode",
    "source_jobs",
    "source_job_ids",
    "source_repositories",
    "source_repository_ids",
    "run_after_job",
    "run_after_job_id",
    "retry_count",
    "retry_interval_minutes",
    "copy_window",
)
TASK_TYPES = ("backup", "restore")

VERIFY_ARTIFACT_TIMEOUT_SECONDS = env_int("ALTASTOR_VERIFY_TIMEOUT_SECONDS")
VERIFY_CONCURRENCY = env_int("ALTASTOR_VERIFY_CONCURRENCY")
SESSION_STATES = (
    "queued",
    "running",
    "stopping",
    "stopped",
    "completed",
    "failed",
    "canceled",
)
# Largest page GET /sessions will hand back in one response. Sessions are the
# fastest-growing catalog (one per VM per run) and the console re-polls the
# list every few seconds, so the endpoint refuses to serve an unbounded slice
# above this -- callers walk the rest with `offset`.
SESSION_PAGE_LIMIT_MAX = 500
# Page size assumed for a `page=`-style request that names no `per_page`.
SESSION_PAGE_DEFAULT = 100

DAY_ORDER = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_TO_INDEX = {name: index for index, name in enumerate(DAY_ORDER)}
DAY_TO_LONG_NAME = {
    "Mon": "monday",
    "Tue": "tuesday",
    "Wed": "wednesday",
    "Thu": "thursday",
    "Fri": "friday",
    "Sat": "saturday",
    "Sun": "sunday",
}
LONG_TO_DAY = {value: key for key, value in DAY_TO_LONG_NAME.items()}
DAY_ALIASES = {
    "mon": "Mon",
    "monday": "Mon",
    "tue": "Tue",
    "tues": "Tue",
    "tuesday": "Tue",
    "wed": "Wed",
    "wednesday": "Wed",
    "thu": "Thu",
    "thur": "Thu",
    "thurs": "Thu",
    "thursday": "Thu",
    "fri": "Fri",
    "friday": "Fri",
    "sat": "Sat",
    "saturday": "Sat",
    "sun": "Sun",
    "sunday": "Sun",
}
CRON_WEEKDAY_NAMES = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}
TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
CRON_PATTERN = re.compile(r"^\S+\s+\S+\s+\S+\s+\S+\s+\S+$")
DURATION_PATTERN = re.compile(r"^(?P<value>[1-9]\d*)(?P<unit>[mhdMHD])$")
ASCII_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
# Free-form text fields (paths, hostnames, URLs, descriptions) are allowed any
# printable ASCII character (0x20-0x7E) -- letters, digits, spaces and
# punctuation -- but nothing outside it. This blocks Cyrillic/CJK/emoji and control
# characters (the DB-corrupting input) while still accepting dots, slashes, colons
# and symbols that names cannot use.
PRINTABLE_ASCII_PATTERN = re.compile(r"^[\x20-\x7e]*$")
# External-system credentials (inventory username/password) belong to the target
# platform's own account namespace (e.g. AD/SSO), which can legitimately contain
# Cyrillic or other non-Latin characters -- the orchestrator has no basis to police
# their charset. Only control characters are rejected, since those are what can
# corrupt DB storage; the target platform rejects genuinely invalid credentials
# itself on connect.
NO_CONTROL_CHARS_PATTERN = re.compile(r"^[^\x00-\x1f\x7f]*$")
MAX_NAME_LENGTH = 125
MAX_TEXT_LENGTH = 255
MAX_LONG_TEXT_LENGTH = 1024
MAX_IMMUTABILITY_RETENTION_DAYS = 36500
NFS_PATTERN = re.compile(r"^[^:/]+:.+$")
SMB_PATTERN = re.compile(r"^(//|\\\\)[^/\\\\]+[/\\\\].+$")
ZONEINFO_ROOT = Path("/usr/share/zoneinfo")

CATALOG_SNAPSHOT_FORMAT_VERSION = 1
CONFIGURATION_EXPORT_ALLOWLIST: tuple[str, ...] = (
    "ALTASTOR_BACKUP_APP",
    "ALTASTOR_BACKUP_HOST",
    "ALTASTOR_BACKUP_PORT",
    "ABR_HTTP_REDIRECT_PORT",
    "MONGODB_URI",
    "MONGODB_DB_NAME",
    "MONGODB_MAX_POOL_SIZE",
    "MONGODB_SERVER_SELECTION_TIMEOUT_MS",
    "MONGODB_CONNECT_TIMEOUT_MS",
    "MONGODB_SOCKET_TIMEOUT_MS",
    "BACKUPSERVER_STORAGE_ROOT",
    "BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS",
    "BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS",
    "BACKUPSERVER_VCENTER_SESSION_KEEPALIVE_SECONDS",
    "BACKUP_WORKER_COUNT",
    "MAX_CONCURRENT_BACKUPS",
    "BACKUP_TOOL_MAX_CAPTURE_BYTES",
    "BACKUP_TOOL_NICE",
    "BACKUP_TOOL_IONICE_CLASS",
    "ALTASTOR_DISK_TOOL_PATH",
    "ALTASTOR_LOG_DIR",
    "TZ",
    "ABR_BOOTSTRAP_ADMIN_USER",
    "ABR_BOOTSTRAP_ADMIN_PASSWORD",
    "ABR_SESSION_TTL_SECONDS",
    "ABR_LOGIN_MAX_ATTEMPTS",
    "ABR_LOGIN_LOCKOUT_SECONDS",
)
SERVER_DEFAULTS_FILE_ENV_VAR = "ABR_SERVER_DEFAULTS_FILE"
DEFAULT_SERVER_DEFAULTS_FILE = Path("/etc/default/altastor-backup-server")


def _now_utc() -> datetime:
    return datetime.fromisoformat(utc_now())


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return datetime.fromtimestamp(0, tz=timezone.utc)
        parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sort_key(record: dict[str, Any]) -> tuple[str, str]:
    return str(record.get("created_at") or ""), str(record.get("id") or "")


def _local_zoneinfo_name() -> str | None:
    tz_env = str(os.getenv("TZ") or "").strip()
    if tz_env:
        try:
            ZoneInfo(tz_env)
        except ZoneInfoNotFoundError:
            pass
        else:
            return tz_env

    localtime_path = Path("/etc/localtime")
    try:
        if localtime_path.exists():
            resolved = localtime_path.resolve(strict=True)
            if resolved.is_relative_to(ZONEINFO_ROOT):
                return str(resolved.relative_to(ZONEINFO_ROOT))
    except OSError:
        pass

    timezone_path = Path("/etc/timezone")
    try:
        if timezone_path.exists():
            candidate = timezone_path.read_text(encoding="utf-8").strip()
            if candidate:
                ZoneInfo(candidate)
                return candidate
    except (OSError, ZoneInfoNotFoundError):
        pass

    local_tz = datetime.now().astimezone().tzinfo
    if isinstance(local_tz, ZoneInfo) and local_tz.key:
        return local_tz.key
    return None


def _server_timezone_name() -> str:
    zone_name = _local_zoneinfo_name()
    if zone_name:
        return zone_name
    tz_name = str(datetime.now().astimezone().tzname() or "").upper()
    if tz_name in {"UTC", "GMT"}:
        return "UTC"
    return "UTC"


def _server_timezone_aliases() -> set[str]:
    try:
        server_zone = ZoneInfo(_server_timezone_name())
    except ZoneInfoNotFoundError:
        return set()
    current_year = datetime.now(timezone.utc).year
    aliases = set()
    for month in (1, 7):
        alias = datetime(current_year, month, 1, 12, 0, tzinfo=server_zone).tzname()
        if alias:
            aliases.add(str(alias).upper())
    return aliases


def _load_timezone(name: str | None) -> ZoneInfo:
    candidate = str(name or _server_timezone_name()).strip() or "UTC"
    try:
        return load_zone(candidate)
    except ZoneInfoNotFoundError:
        if candidate.upper() in _server_timezone_aliases():
            try:
                return ZoneInfo(_server_timezone_name())
            except ZoneInfoNotFoundError:
                pass
        return ZoneInfo("UTC")


def _effective_timezone_name(name: str | None) -> str:
    """The zone a schedule naming `name` actually runs on: the name itself, the
    server's zone for none or for one of its abbreviations (EDT), UTC for a
    name this server does not know (a record from before names were checked)."""
    return _load_timezone(name).key


def server_timezone() -> dict[str, Any]:
    """The appliance's own time zone, which schedules saved without one run on
    and which clients print the appliance's clock in. Read-only: it is the
    operating system's setting."""
    name = _server_timezone_name()
    offset = datetime.now(_load_timezone(name)).strftime("%z")
    return {"timezone": name, "utc_offset": f"{offset[:3]}:{offset[3:]}"}


def _title_day(value: str) -> str:
    normalized = DAY_ALIASES.get(str(value or "").strip().lower())
    if normalized is None:
        # What the refusal lists has to be what the parser takes. DAY_ALIASES
        # accepts the full day names and the short forms, in any case ("saturday"
        # is what the console sends), so a refusal naming only Mon-Sun told a
        # client its working request was invalid.
        raise api_error(
            422,
            "invalid_weekday",
            f"Unknown weekday {str(value)!r}: use a short (Mon-Sun) or full (monday-sunday) day name",
            value=value,
            valid_values=list(DAY_ORDER),
            accepted_values=sorted(DAY_ALIASES),
        )
    return normalized


def _normalize_day_list(values: Iterable[str] | None) -> list[str]:
    items = []
    for value in values or ():
        day = _title_day(str(value))
        if day not in items:
            items.append(day)
    return items


def _split_csv(raw: str | None) -> list[str]:
    if raw in {None, ""}:
        return []
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _ensure(condition: bool, status_code: int, code: str, message: str, **details: Any) -> None:
    if not condition:
        raise api_error(status_code, code, message, **details)


def _ensure_ascii_name(value: str, *, field: str, code: str) -> None:
    _ensure(
        value == value.strip(),
        400,
        code,
        f"{field} must not start or end with whitespace",
        field=field,
        value=value,
    )
    _ensure(
        len(value) <= MAX_NAME_LENGTH,
        400,
        code,
        f"{field} must be at most {MAX_NAME_LENGTH} characters",
        field=field,
        value=value,
        max_length=MAX_NAME_LENGTH,
    )
    _ensure(
        bool(ASCII_NAME_PATTERN.fullmatch(value)),
        400,
        code,
        f"{field} must use Latin letters, numbers, spaces, dots, underscores, or hyphens",
        field=field,
        value=value,
    )


def _ensure_ascii_text(
    value: str,
    *,
    field: str,
    code: str,
    max_length: int = MAX_TEXT_LENGTH,
    redact: bool = False,
    allow_unicode: bool = False,
) -> None:
    """Validate a free-form text field: reject control characters and cap length.
    Looser than :func:`_ensure_ascii_name` -- punctuation, slashes, colons and
    other printable-ASCII symbols are allowed (so paths, hostnames and URLs
    pass). By default, anything outside printable ASCII (Cyrillic, CJK, emoji,
    control characters) is also rejected; pass ``allow_unicode=True`` for
    external-system credentials, which may legitimately use any script and are
    only checked for control characters. Empty values are treated as "not
    provided" and skipped; required-ness is enforced separately by callers.
    Set ``redact`` for secrets so the offending value is not echoed in errors.
    """
    if not value:
        return
    details: dict[str, Any] = {"field": field, "max_length": max_length}
    if not redact:
        details["value"] = value
    _ensure(
        len(value) <= max_length,
        400,
        code,
        f"{field} must be at most {max_length} characters",
        **details,
    )
    if allow_unicode:
        _ensure(
            bool(NO_CONTROL_CHARS_PATTERN.fullmatch(value)),
            400,
            code,
            f"{field} must not contain control characters",
            **details,
        )
    else:
        _ensure(
            bool(PRINTABLE_ASCII_PATTERN.fullmatch(value)),
            400,
            code,
            f"{field} must use Latin letters, numbers, and standard keyboard symbols "
            f"(no Cyrillic or other non-Latin characters)",
            **details,
        )


LINE_BREAKING_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})


def _ensure_description_text(value: str | None, *, field: str, code: str) -> None:
    if not value:
        return
    details: dict[str, Any] = {"field": field, "max_length": MAX_LONG_TEXT_LENGTH, "value": value}
    _ensure(
        len(value) <= MAX_LONG_TEXT_LENGTH,
        400,
        code,
        f"{field} must be at most {MAX_LONG_TEXT_LENGTH} characters",
        **details,
    )
    _ensure(
        not any(unicodedata.category(character) in LINE_BREAKING_CATEGORIES for character in value),
        400,
        code,
        f"{field} must be one line without control characters",
        **details,
    )


def _description_value(payload: dict[str, Any]) -> str | None:
    value = payload.get("description")
    return None if value is None else str(value)


def _validate_text_fields(
    payload: dict[str, Any],
    specs: tuple[tuple[str, str, int, bool], ...] | tuple[tuple[str, str, int, bool, bool], ...],
    *,
    code: str,
) -> None:
    """Apply :func:`_ensure_ascii_text` to each present, non-null field in
    ``payload``. ``specs`` is a tuple of ``(key, label, max_length, redact)`` or
    ``(key, label, max_length, redact, allow_unicode)``."""
    for spec in specs:
        key, label, max_length, redact = spec[:4]
        allow_unicode = spec[4] if len(spec) > 4 else False
        if payload.get(key) is not None:
            _ensure_ascii_text(
                str(payload[key]),
                field=label,
                code=code,
                max_length=max_length,
                redact=redact,
                allow_unicode=allow_unicode,
            )


INVENTORY_TEXT_FIELDS = (
    ("address", "Inventory address", MAX_TEXT_LENGTH, False),
    ("username", "Inventory username", MAX_TEXT_LENGTH, False, True),
    ("password", "Inventory password", MAX_TEXT_LENGTH, True, True),
    ("token", "Inventory token", MAX_LONG_TEXT_LENGTH, True),
)

REPOSITORY_TEXT_FIELDS = (
    ("path", "Repository path", MAX_LONG_TEXT_LENGTH, False),
    ("address", "Repository address", MAX_LONG_TEXT_LENGTH, False),
    ("server", "Repository server", MAX_TEXT_LENGTH, False),
    ("share", "Repository share", MAX_TEXT_LENGTH, False),
    ("username", "Repository username", MAX_TEXT_LENGTH, False),
    ("password", "Repository password", MAX_TEXT_LENGTH, True),
)


def _get_required(mapping: dict[str, Any], key: str) -> Any:
    if key not in mapping:
        raise KeyError(key)
    return mapping[key]


def _find_by_id(items: Iterable[dict[str, Any]], record_id: str, *, label: str) -> dict[str, Any]:
    for item in items:
        if str(item.get("id") or "") == str(record_id):
            return item
    raise api_error(404, f"{label.lower()}_not_found", f"{label} not found: {record_id}", record_id=record_id)


def _find_by_name(items: Iterable[dict[str, Any]], name: str, *, label: str) -> dict[str, Any]:
    lowered = str(name).lower()
    matches = [item for item in items if str(item.get("name") or "").lower() == lowered]
    if not matches:
        raise api_error(404, f"{label.lower()}_not_found", f"{label} not found: {name}", name=name)
    if len(matches) > 1:
        raise api_error(409, f"ambiguous_{label.lower()}", f"Multiple {label.lower()} records matched the provided name", name=name)
    return matches[0]


def resolve_selector(
    items: Iterable[dict[str, Any]],
    *,
    name: str | None = None,
    record_id: str | None = None,
    label: str,
    name_option: str = "--name",
    id_option: str = "--id",
) -> dict[str, Any]:
    resolved_by_name = _find_by_name(items, name, label=label) if name else None
    resolved_by_id = _find_by_id(items, record_id, label=label) if record_id else None
    if resolved_by_name is not None and resolved_by_id is not None:
        if str(resolved_by_name.get("id")) != str(resolved_by_id.get("id")):
            raise api_error(
                409,
                "selector_mismatch",
                f"{label} selector mismatch: {name_option} and {id_option} refer to different records",
                name=name,
                record_id=record_id,
            )
        return resolved_by_id
    if resolved_by_name is not None:
        return resolved_by_name
    if resolved_by_id is not None:
        return resolved_by_id
    raise api_error(422, "missing_selector", f"{label} selection requires {name_option} or {id_option}")


def _duration_to_minutes(value: str) -> int:
    match = DURATION_PATTERN.fullmatch(str(value or "").strip())
    _ensure(bool(match), 422, "invalid_schedule", "Periodic schedules must use durations like 15m, 1h, 6h, or 1d", every=value)
    amount = int(match.group("value"))
    unit = match.group("unit").lower()
    multiplier = {"m": 1, "h": 60, "d": 1440}[unit]
    return amount * multiplier


def _format_interval_minutes(interval_minutes: int) -> str:
    _ensure(interval_minutes > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0", interval_minutes=interval_minutes)
    if interval_minutes % 1440 == 0:
        return f"{interval_minutes // 1440}d"
    if interval_minutes % 60 == 0:
        return f"{interval_minutes // 60}h"
    return f"{interval_minutes}m"


def _day_values_to_long_names(values: Iterable[str] | None) -> list[str]:
    return [DAY_TO_LONG_NAME[day] for day in _normalize_day_list(values)]


def _normalize_schedule_text(raw: str) -> dict[str, Any]:
    value = str(raw or "").strip()
    _ensure(bool(value), 422, "invalid_schedule", "Schedule must not be empty")
    timezone_name = _server_timezone_name()
    lowered = value.lower()
    if lowered.startswith("daily "):
        hhmm = value[6:].strip()
        _ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Daily schedule must use `daily HH:MM`", schedule=value)
        return {"kind": "daily", "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("weekly "):
        parts = value.split()
        _ensure(len(parts) == 3, 422, "invalid_schedule", "Weekly schedule must use `weekly DAY HH:MM`", schedule=value)
        days = _normalize_day_list(parts[1].split(","))
        _ensure(bool(days), 422, "invalid_schedule", "Weekly schedules require at least one weekday", schedule=value)
        hhmm = parts[2]
        _ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Weekly schedule must use `weekly DAY HH:MM`", schedule=value)
        return {"kind": "weekly", "weekdays": days, "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("monthly "):
        parts = value.split()
        _ensure(len(parts) == 3, 422, "invalid_schedule", "Monthly schedule must use `monthly DAY HH:MM`", schedule=value)
        _ensure(parts[1].isdigit(), 422, "invalid_schedule", "Monthly schedules require a numeric day-of-month", schedule=value)
        day_of_month = int(parts[1])
        _ensure(1 <= day_of_month <= 31, 422, "invalid_schedule", "Monthly schedules require a day-of-month between 1 and 31", schedule=value)
        hhmm = parts[2]
        _ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Monthly schedule must use `monthly DAY HH:MM`", schedule=value)
        return {"kind": "monthly", "day_of_month": day_of_month, "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("periodic "):
        parts = value.split()
        _ensure(len(parts) == 2, 422, "invalid_schedule", "Periodic schedules must use `periodic <duration>`", schedule=value)
        every = parts[1].strip().lower()
        interval_minutes = _duration_to_minutes(every)
        return {"kind": "periodic", "every": every, "interval_minutes": interval_minutes, "timezone": timezone_name, "enabled": True}
    _ensure(bool(CRON_PATTERN.fullmatch(value)), 422, "invalid_schedule", "Schedule must use a supported schedule syntax or cron expression", schedule=value)
    validate_cron_expression(value)
    return {"kind": "cron", "expression": value, "timezone": timezone_name, "enabled": True}


def normalize_schedule_payload(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        return _normalize_schedule_text(raw)

    _ensure(isinstance(raw, dict), 422, "invalid_schedule", "Schedule must be an object or a legacy schedule string")
    source = dict(raw)
    timezone_name = str(source.get("timezone") or _server_timezone_name())
    enabled = bool(source.get("enabled", True))
    requested_type = str(source.get("type") or source.get("schedule_type") or source.get("kind") or "").strip().lower()

    if requested_type in {"interval"}:
        requested_type = "periodic"

    if requested_type == "cron":
        expression = str(source.get("expression") or "").strip()
        _ensure(bool(expression), 422, "invalid_schedule", "Cron schedules require expression")
        validate_cron_expression(expression)
        return {"kind": "cron", "expression": expression, "timezone": timezone_name, "enabled": enabled}

    if requested_type == "periodic":
        every_value = str(source.get("every") or "").strip().lower()
        interval_minutes = source.get("interval_minutes")
        if every_value:
            interval_minutes = _duration_to_minutes(every_value)
        else:
            try:
                interval_minutes = int(interval_minutes)
            except (TypeError, ValueError) as exc:
                raise api_error(422, "invalid_schedule", "Periodic schedules require `every` or interval_minutes") from exc
            _ensure(interval_minutes > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0")
            every_value = _format_interval_minutes(interval_minutes)
        _ensure(source.get("time") in {None, ""} and source.get("start_time") in {None, ""}, 422, "invalid_schedule", "Periodic schedules do not accept time")
        _ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Periodic schedules do not accept weekdays")
        _ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Periodic schedules do not accept day_of_month")
        return {
            "kind": "periodic",
            "every": every_value,
            "interval_minutes": int(interval_minutes),
            "timezone": timezone_name,
            "enabled": enabled,
        }

    time_value = str(source.get("time") or source.get("start_time") or "").strip()
    _ensure(bool(TIME_PATTERN.fullmatch(time_value)), 422, "invalid_schedule", "Schedules with calendar times must use strict HH:MM", time=time_value)

    if requested_type == "daily":
        _ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Daily schedules do not accept weekdays")
        _ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Daily schedules do not accept day_of_month")
        return {"kind": "daily", "time": time_value, "timezone": timezone_name, "enabled": enabled}

    if requested_type == "weekly":
        days = source.get("days") if source.get("days") is not None else source.get("weekdays")
        if isinstance(days, str):
            days = days.split(",")
        normalized_days = _normalize_day_list(days or [])
        _ensure(bool(normalized_days), 422, "invalid_schedule", "Weekly schedules require at least one weekday")
        _ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Weekly schedules do not accept day_of_month")
        return {"kind": "weekly", "weekdays": normalized_days, "time": time_value, "timezone": timezone_name, "enabled": enabled}

    if requested_type == "monthly":
        try:
            day_of_month = int(source.get("day_of_month"))
        except (TypeError, ValueError) as exc:
            raise api_error(422, "invalid_schedule", "Monthly schedules require day_of_month") from exc
        _ensure(1 <= day_of_month <= 31, 422, "invalid_schedule", "Monthly schedules require day_of_month from 1 to 31")
        _ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Monthly schedules do not accept weekdays")
        return {"kind": "monthly", "day_of_month": day_of_month, "time": time_value, "timezone": timezone_name, "enabled": enabled}

    raise api_error(422, "invalid_schedule", "Schedule type must be one of: daily, weekly, monthly, periodic", schedule_type=requested_type or None)


def _schedule_dto(schedule: dict[str, Any] | None) -> dict[str, Any] | None:
    if not schedule:
        return None
    kind = str(schedule.get("kind") or "")
    enabled = bool(schedule.get("enabled", True))
    timezone_name = _effective_timezone_name(schedule.get("timezone"))
    if kind == "cron":
        return {
            "type": "cron",
            "expression": str(schedule.get("expression") or ""),
            "enabled": enabled,
            "timezone": timezone_name,
        }
    if kind == "daily":
        return {
            "type": "daily",
            "time": str(schedule.get("time") or ""),
            "enabled": enabled,
            "timezone": timezone_name,
        }
    if kind == "weekly":
        return {
            "type": "weekly",
            "days": _day_values_to_long_names(schedule.get("weekdays")),
            "time": str(schedule.get("time") or ""),
            "enabled": enabled,
            "timezone": timezone_name,
        }
    if kind == "monthly":
        return {
            "type": "monthly",
            "day_of_month": int(schedule.get("day_of_month") or 1),
            "time": str(schedule.get("time") or ""),
            "enabled": enabled,
            "timezone": timezone_name,
        }
    if kind == "periodic":
        interval_minutes = int(schedule.get("interval_minutes") or _duration_to_minutes(str(schedule.get("every") or "")))
        return {
            "type": "periodic",
            "every": str(schedule.get("every") or _format_interval_minutes(interval_minutes)),
            "interval_minutes": interval_minutes,
            "enabled": enabled,
            "timezone": timezone_name,
        }
    return _json_clone(schedule)


def _render_schedule_summary(schedule: dict[str, Any] | None) -> str | None:
    if not schedule:
        return None
    timezone_name = _effective_timezone_name(schedule.get("timezone"))
    kind = str(schedule.get("kind") or "")
    if kind == "cron":
        return f"Cron {schedule['expression']} ({timezone_name})"
    if kind == "daily":
        return f"Daily at {schedule['time']} ({timezone_name})"
    if kind == "weekly":
        days = ", ".join(schedule.get("weekdays", []))
        return f"Weekly on {days} at {schedule['time']} ({timezone_name})"
    if kind == "monthly":
        return f"Monthly on day {schedule['day_of_month']} at {schedule['time']} ({timezone_name})"
    if kind == "periodic":
        return f"Every {schedule.get('every') or _format_interval_minutes(int(schedule['interval_minutes']))} ({timezone_name})"
    return None


def _parse_hhmm(value: str) -> tuple[int, int]:
    _ensure(bool(TIME_PATTERN.fullmatch(value)), 422, "invalid_time", "Time must use strict HH:MM", value=value)
    hour, minute = value.split(":", 1)
    return int(hour), int(minute)


def _localize(dt_value: datetime, schedule: dict[str, Any]) -> datetime:
    return dt_value.astimezone(_load_timezone(str(schedule.get("timezone") or _server_timezone_name())))


def _cron_field_values(field: str, *, minimum: int, maximum: int, names: dict[str, int] | None = None) -> set[int]:
    result: set[int] = set()
    aliases = names or {}

    def parse_value(raw: str) -> int:
        if raw in aliases:
            return aliases[raw]
        _ensure(raw.isdigit(), 422, "invalid_schedule", "Cron field value must be numeric", field=field, value=raw)
        return int(raw)

    for part in field.split(","):
        piece = part.strip().lower()
        _ensure(bool(piece), 422, "invalid_schedule", "Invalid cron field", field=field)
        step = 1
        if "/" in piece:
            base, step_value = piece.split("/", 1)
            piece = base
            _ensure(step_value.isdigit() and int(step_value) > 0, 422, "invalid_schedule", "Cron step must be a positive integer", field=field)
            step = int(step_value)
        if piece == "*":
            start = minimum
            end = maximum
        elif "-" in piece:
            left, right = piece.split("-", 1)
            start = parse_value(left)
            end = parse_value(right)
        else:
            start = parse_value(piece)
            end = start
        if names is CRON_WEEKDAY_NAMES:
            if start == 7:
                start = 0
            if end == 7:
                end = 0
        _ensure(minimum <= start <= maximum, 422, "invalid_schedule", "Cron field value is out of range", field=field, value=start)
        _ensure(minimum <= end <= maximum or (names is CRON_WEEKDAY_NAMES and end == 0), 422, "invalid_schedule", "Cron field value is out of range", field=field, value=end)
        if names is CRON_WEEKDAY_NAMES and start > end and end == 0:
            span = list(range(start, maximum + 1, step))
            span.extend(range(minimum, end + 1, step))
        else:
            _ensure(start <= end, 422, "invalid_schedule", "Cron field range is invalid", field=field, start=start, end=end)
            span = list(range(start, end + 1, step))
        result.update(span)
    return result


def validate_cron_expression(expression: str) -> None:
    parts = expression.split()
    _ensure(len(parts) == 5, 422, "invalid_schedule", "Cron expressions must use five fields", schedule=expression)
    _cron_field_values(parts[0], minimum=0, maximum=59)
    _cron_field_values(parts[1], minimum=0, maximum=23)
    _cron_field_values(parts[2], minimum=1, maximum=31)
    _cron_field_values(parts[3], minimum=1, maximum=12)
    _cron_field_values(parts[4], minimum=0, maximum=6, names=CRON_WEEKDAY_NAMES)


def schedule_next_run(schedule: dict[str, Any], *, after: datetime) -> datetime:
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    local_after = _localize(after, schedule)
    kind = str(schedule.get("kind") or "")
    if not bool(schedule.get("enabled", True)):
        raise api_error(422, "invalid_schedule", "Disabled schedules do not have a next run")
    if kind == "daily":
        hour, minute = _parse_hhmm(str(schedule.get("time")))
        candidate = local_after.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local_after:
            candidate += timedelta(days=1)
        return candidate.astimezone(timezone.utc)
    if kind == "weekly":
        weekdays = _normalize_day_list(schedule.get("weekdays", []))
        hour, minute = _parse_hhmm(str(schedule.get("time")))
        wanted = {DAY_TO_INDEX[day] for day in weekdays}
        for offset in range(0, 8):
            candidate_date = local_after.date() + timedelta(days=offset)
            if candidate_date.weekday() not in wanted:
                continue
            candidate = datetime.combine(
                candidate_date, time(hour=hour, minute=minute, fold=local_after.fold), tzinfo=local_after.tzinfo
            )
            if candidate > local_after:
                return candidate.astimezone(timezone.utc)
        raise api_error(422, "invalid_schedule", "Unable to compute next weekly run")
    if kind == "monthly":
        hour, minute = _parse_hhmm(str(schedule.get("time")))
        try:
            day_of_month = int(schedule.get("day_of_month"))
        except (TypeError, ValueError) as exc:
            raise api_error(422, "invalid_schedule", "Monthly schedules require day_of_month") from exc
        _ensure(day_of_month >= 1, 422, "invalid_schedule", "Monthly schedules require day_of_month >= 1")
        year = local_after.year
        month = local_after.month
        for _ in range(0, 14):
            last_day = calendar.monthrange(year, month)[1]
            candidate_day = min(day_of_month, last_day)
            candidate = datetime(
                year, month, candidate_day, hour, minute, tzinfo=local_after.tzinfo, fold=local_after.fold
            )
            if candidate > local_after:
                return candidate.astimezone(timezone.utc)
            month += 1
            if month > 12:
                month = 1
                year += 1
        raise api_error(422, "invalid_schedule", "Unable to compute next monthly run")
    if kind == "periodic":
        interval_minutes = schedule.get("interval_minutes")
        try:
            interval = int(interval_minutes if interval_minutes is not None else _duration_to_minutes(str(schedule.get("every") or "")))
        except (TypeError, ValueError) as exc:
            raise api_error(422, "invalid_schedule", "Periodic schedules require interval_minutes") from exc
        _ensure(interval > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0")
        return (after.astimezone(timezone.utc) + timedelta(minutes=interval)).astimezone(timezone.utc)
    if kind == "cron":
        expression = str(schedule.get("expression") or "")
        validate_cron_expression(expression)
        minute_values, hour_values, day_values, month_values, weekday_values = (
            _cron_field_values(expression.split()[0], minimum=0, maximum=59),
            _cron_field_values(expression.split()[1], minimum=0, maximum=23),
            _cron_field_values(expression.split()[2], minimum=1, maximum=31),
            _cron_field_values(expression.split()[3], minimum=1, maximum=12),
            _cron_field_values(expression.split()[4], minimum=0, maximum=6, names=CRON_WEEKDAY_NAMES),
        )
        probe = (local_after.replace(second=0, microsecond=0) + timedelta(minutes=1)).replace(fold=local_after.fold)
        limit = probe + timedelta(days=366)
        while probe <= limit:
            cron_weekday = (probe.weekday() + 1) % 7
            if (
                probe.minute in minute_values
                and probe.hour in hour_values
                and probe.day in day_values
                and probe.month in month_values
                and cron_weekday in weekday_values
            ):
                return probe.astimezone(timezone.utc)
            probe = (probe + timedelta(minutes=1)).replace(fold=local_after.fold)
        raise api_error(422, "invalid_schedule", "Unable to compute next cron run", schedule=expression)
    raise api_error(422, "invalid_schedule", "Unsupported schedule kind", kind=kind)


def schedule_latest_next_run(schedule: dict[str, Any], *, until: datetime) -> datetime:
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    latest = schedule_next_run(schedule, after=until)
    repeat_start = _repeated_hour_start(until, schedule)
    if repeat_start is None:
        return latest
    return max(latest, schedule_next_run(schedule, after=repeat_start - timedelta(microseconds=1)))


def _repeated_hour_start(moment: datetime, schedule: dict[str, Any]) -> datetime | None:
    if _localize(moment, schedule).fold == 0:
        return None
    start = moment.astimezone(timezone.utc).replace(second=0, microsecond=0)
    for _ in range(24 * 60):
        earlier = start - timedelta(minutes=1)
        if _localize(earlier, schedule).fold == 0:
            return start
        start = earlier
    return None


def schedule_today_matches_days(job: dict[str, Any], days: list[str], *, now: datetime) -> bool:
    if not days:
        return False
    schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
    local_now = _localize(now, schedule)
    return DAY_ORDER[local_now.weekday()] in _normalize_day_list(days)


def repository_supports_synthetic(repository: dict[str, Any]) -> bool:
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    if isinstance(metadata.get("supports_synthetic_full"), bool):
        return bool(metadata["supports_synthetic_full"])
    return is_abr_repository(repository)


def repository_catalog_summary(repository_id: str) -> dict[str, int]:
    chains: set[str] = set()
    restore_points = 0
    used_bytes = 0
    pending_manifests = 0
    for point in normalized_backup_points():
        if str(point.get("repository_id") or "") != repository_id:
            continue
        chains.add(str(point.get("chain_id") or ""))
        restore_points += 1
        used_bytes += _safe_int(point.get("size_bytes")) or 0
        pending_manifests += bool(point.get("manifest_pending"))
    return {
        "backup_chains": len(chains),
        "restore_points": restore_points,
        "used_bytes": used_bytes,
        "pending_manifests": pending_manifests,
    }


def _jobs_referencing_repository_id(repository_id: str) -> list[dict[str, Any]]:
    linked_jobs = [
        {"id": job["id"], "name": job["name"]}
        for job in normalized_job_records()
        if str(job.get("repo_id") or "") == repository_id
        or repository_id in ((job.get("config_backup") or {}).get("repository_ids") or [])
    ]
    linked_jobs.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))
    return linked_jobs


def _active_sessions_for_job(job_id: str) -> list[dict[str, Any]]:
    sessions = []
    for task in catalog_records(TASKS):
        if str(task.get("job_id") or "") != job_id:
            continue
        state = _session_state(task)
        if state in {"queued", "running", "stopping"}:
            sessions.append({"id": task.get("id"), "state": state})
    sessions.sort(key=lambda item: (str(item.get("state") or ""), str(item.get("id") or "")))
    return sessions


def normalize_inventory_record(record: dict[str, Any]) -> dict[str, Any]:
    item = _json_clone(record)
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    metadata["credentials"] = credentials
    item["metadata"] = metadata
    item["type"] = inventory_type_from_record(item)
    item["status"] = str(item.get("status") or "unknown")
    item["created_at"] = str(item.get("created_at") or utc_now())
    item["updated_at"] = str(item.get("updated_at") or item["created_at"])
    item["last_scan_at"] = item.get("last_scan_at")
    item["status_checked_at"] = item.get("status_checked_at")
    item["status_error"] = item.get("status_error")
    item["discovery"] = {
        "last_scan_at": item.get("last_scan_at"),
        "last_scan_error": item.get("last_scan_error"),
        "vm_count": int(item.get("vm_count") or 0),
        "host_count": int(item.get("host_count") or 0),
        "cluster_count": int(item.get("cluster_count") or 0),
    }
    item["connection"] = {
        "address": item.get("address") or item.get("endpoint"),
        "endpoint": item.get("endpoint") or item.get("address"),
        "port": metadata.get("port"),
        "username": credentials.get("username") or item.get("username"),
        "token_present": bool(metadata.get("token")),
        "insecure": not bool(metadata.get("verify_ssl", True)),
        "protocol": metadata.get("protocol"),
    }
    if item["type"] == "vsphere":
        item.update(disk_transport.inventory_view(item))
    refs = inventory_references(str(item.get("id") or ""))
    referenced_jobs = refs["jobs"] if isinstance(refs.get("jobs"), list) else []
    active_sessions = refs["tasks"] if isinstance(refs.get("tasks"), list) else []
    item["referenced_jobs"] = referenced_jobs
    item["jobs_count"] = len(referenced_jobs)
    item["active_sessions"] = active_sessions
    item["active_session_count"] = len(active_sessions)
    item["can_delete"] = not referenced_jobs and not active_sessions
    item["delete_disabled_reason"] = (
        "Inventory is referenced by backup jobs"
        if referenced_jobs
        else "Inventory has queued or running sessions"
        if active_sessions
        else None
    )
    mask_credential_fields(metadata)
    return item


def list_inventory_records() -> list[dict[str, Any]]:
    items = [normalize_inventory_record(item) for item in catalog_records(HYPERVISORS)]
    items.sort(key=lambda entry: (str(entry.get("name") or "").lower(), str(entry.get("id") or "")))
    return items


def _inventory_record_for_update(record_id: str) -> dict[str, Any]:
    return _find_by_id(catalog_records(HYPERVISORS), record_id, label="Inventory")


def resolve_inventory(
    name: str | None = None,
    record_id: str | None = None,
    *,
    name_option: str = "--name",
    id_option: str = "--id",
) -> dict[str, Any]:
    return normalize_inventory_record(
        resolve_selector(
            list_inventory_records(),
            name=name,
            record_id=record_id,
            label="Inventory",
            name_option=name_option,
            id_option=id_option,
        )
    )


def _normalize_inventory_tree_health(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value in {"ok", "healthy", "connected", "available", "online", "poweredon", "powered_on", "running"}:
        return "healthy"
    if value in {"warning", "degraded"}:
        return "warning"
    if value in {"error", "failed", "disconnected", "offline", "invalid", "unavailable"}:
        return "error"
    return "unknown"


def _aggregate_inventory_tree_health(values: Iterable[Any]) -> str:
    normalized = {_normalize_inventory_tree_health(value) for value in values}
    if "error" in normalized:
        return "warning" if len(normalized) > 1 else "error"
    if "warning" in normalized:
        return "warning"
    if "healthy" in normalized:
        return "healthy"
    return "unknown"


def _nullable_str(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _nullable_number(value: Any) -> int | float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number.is_integer():
        return int(number)
    return number


def _new_inventory_vm_tree_node(
    *,
    node_id: str,
    kind: str,
    label: str,
    inventory_id: str | None = None,
    inventory_name: str | None = None,
    datacenter_id: str | None = None,
    datacenter_name: str | None = None,
    cluster_id: str | None = None,
    cluster_name: str | None = None,
    host_id: str | None = None,
    host_name: str | None = None,
    vm_id: str | None = None,
    guest_os: str | None = None,
    cpu_count: int | float | None = None,
    memory_mb: int | float | None = None,
    power_state: str | None = None,
    ip_address: str | None = None,
    host_status: str | None = None,
    cpu_model: str | None = None,
    health: str | None = None,
    disk_capacity_bytes: int | None = None,
    connection_state: str | None = None,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "kind": kind,
        "label": label,
        "inventory_id": inventory_id,
        "inventory_name": inventory_name,
        "datacenter_id": datacenter_id,
        "datacenter_name": datacenter_name,
        "disk_capacity_bytes": disk_capacity_bytes,
        "cluster_id": cluster_id,
        "cluster_name": cluster_name,
        "host_id": host_id,
        "host_name": host_name,
        "vm_id": vm_id,
        "guest_os": guest_os,
        "cpu_count": cpu_count,
        "memory_mb": memory_mb,
        "power_state": power_state,
        "connection_state": connection_state,
        "ip_address": ip_address,
        "host_status": host_status,
        "cpu_model": cpu_model,
        "vm_count": 0,
        "health": health or "unknown",
        "children": [],
        "_child_index": {},
    }


def _ensure_inventory_vm_tree_child(parent: dict[str, Any], key: str, factory: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    child_index = parent.setdefault("_child_index", {})
    node = child_index.get(key)
    if node is None:
        node = factory()
        child_index[key] = node
        parent.setdefault("children", []).append(node)
    return node


def _finalize_inventory_vm_tree_node(node: dict[str, Any]) -> dict[str, Any]:
    children = [_finalize_inventory_vm_tree_node(child) for child in node.get("children", [])]
    children.sort(key=lambda child: (str(child.get("label") or "").lower(), str(child.get("id") or "")))
    node["children"] = children
    node.pop("_child_index", None)

    if node["kind"] == "vm":
        node["vm_count"] = 1
        node["health"] = _normalize_inventory_tree_health(node.get("power_state") or node.get("health"))
        return node

    node["vm_count"] = sum(int(child.get("vm_count") or 0) for child in children)
    if children:
        node["health"] = _aggregate_inventory_tree_health(child.get("health") for child in children)
    else:
        node["health"] = _normalize_inventory_tree_health(node.get("health"))
    return node


def _strip_inventory_vm_tree_internal_keys(node: dict[str, Any]) -> dict[str, Any]:
    node.pop("_child_index", None)
    node["children"] = [_strip_inventory_vm_tree_internal_keys(child) for child in node.get("children", [])]
    return node


def _resource_payload(resource: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(resource, dict):
        return {}
    payload = resource.get("payload")
    return payload if isinstance(payload, dict) else {}


def _resource_label(resource: dict[str, Any] | None, fallback: str | None = None) -> str | None:
    if not isinstance(resource, dict):
        return fallback
    return _nullable_str(resource.get("name") or resource.get("external_id")) or fallback


def _inventory_is_hyperv(inventory_id: Any) -> bool:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return isinstance(record, dict) and inventory_type_from_record(record) == "hyper-v"


def _inventory_is_proxmox(inventory_id: Any) -> bool:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return isinstance(record, dict) and inventory_type_from_record(record) == "proxmox-ve"


def _proxmox_vm_details(payload: dict[str, Any], disks: list[dict[str, Any]]) -> dict[str, Any]:
    """What a backup of a Proxmox VE VM takes and leaves (ABR-741): whether the VM is a template, and each disk with
    whether vzdump backs it up (a disk marked backup=0 is left out) and whether it is a physical disk passed through by
    its path, which a backup takes like a disk but an in-place restore leaves as it is (``pve_restore.is_passthrough``)."""
    return {
        "template": bool(payload.get("template")),
        "disks": [
            {
                "name": disk["name"],
                "storage": _nullable_str(disk.get("storage")),
                "path": _nullable_str(disk.get("datastore_path")),
                "format": _nullable_str(disk.get("format")),
                "capacity_bytes": _capacity_bytes_from_disk_entry(disk),
                "backup": disk.get("backup") is not False,
                "passthrough": str(disk.get("datastore_path") or "").startswith("/"),
            }
            for disk in sorted(disks, key=lambda disk: _pve_drive_order(str(disk.get("name") or "")))
        ],
    }


def _pve_drive_order(name: str) -> tuple[int, str, int]:
    """scsi0, scsi1, ..., virtio0, sata0, ide0 and efidisk0/tpmstate0 last, as PVE lists them."""
    match = re.match(r"^([a-z]+?)(\d+)$", name)
    bus, number = (match.group(1), int(match.group(2))) if match else (name, 0)
    rank = {"scsi": 0, "virtio": 1, "sata": 2, "ide": 3}.get(bus, 4)
    return rank, bus, number


HYPERV_QUIESCE_STATE = "hyperv_quiesce_failure"


def default_quiesce_failure(job: dict[str, Any]) -> str:
    return "crash_consistent" if _inventory_is_hyperv(job.get("inventory_id")) else "fail"


def keep_hyperv_jobs_falling_back() -> list[str]:
    if load_system_state(HYPERV_QUIESCE_STATE) is not None:
        return []
    moved = []
    for job in catalog_records(JOBS):
        parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
        if str(job.get("job_type") or "backup") != "backup" or not _inventory_is_hyperv(job.get("inventory_id")):
            continue
        if str(parameters.get("on_quiesce_failure") or "") != "fail":
            continue
        _persist_canonical_job({**job, "task_parameters": {**parameters, "on_quiesce_failure": "crash_consistent"}})
        moved.append(str(job.get("name") or job.get("id")))
    persist_system_state({"id": HYPERV_QUIESCE_STATE, "fallback_kept_at": utc_now(), "jobs": moved})
    if moved:
        LOGGER.info(
            "Set on_quiesce_failure to crash_consistent on %d Hyper-V job(s), which fell back to crash-consistent "
            "checkpoints before Hyper-V honoured the setting: %s",
            len(moved),
            ", ".join(moved),
        )
    return moved


def _ensure_hosts_reach_repository(inventory_id: Any, repository: dict[str, Any]) -> None:
    """Hyper-V hosts and Proxmox VE nodes write and read the backups themselves, through the repository's share and
    with an account of the repository's own."""
    inventory = HYPERVISORS.get(str(inventory_id or ""))
    kind = inventory_type_from_record(inventory) if isinstance(inventory, dict) else None
    if kind not in {"hyper-v", "proxmox-ve"}:
        return
    stored = REPOSITORIES.get(str(repository.get("id") or "")) or repository
    if kind == "hyper-v":
        try:
            ensure_hyperv_repository(stored)
        except VhdxToolError:
            switch = (
                f", or share {repository.get('name')} over SMB (abr repo share add --name \"{repository.get('name')}\")"
                if str(stored.get("type") or "").lower() == "local"
                else ""
            )
            raise api_error(
                422,
                "hyperv_repository_unreachable",
                f"Hyper-V VMs need an S3 or SMB repository: abr-vhdx-tool writes their disks from the Hyper-V host, "
                f"which cannot reach {repository.get('name')}, a folder of this appliance. Use an S3 repository, or "
                f"an SMB repository (abr repo add --type smb --path --server --share){switch}",
                repository=repository.get("name"),
                repository_id=repository.get("id"),
            ) from None
    missing = missing_hosts_account(stored)
    _ensure(
        missing is None,
        422,
        "repository_without_account",
        str(missing),
        repository=repository.get("name"),
        repository_id=repository.get("id"),
    )


def _hyperv_vm_parts(
    resources: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """A Hyper-V inventory's discovered disks and network adapters, by VM id."""
    disks: dict[str, list[dict[str, Any]]] = {}
    nics: dict[str, list[dict[str, Any]]] = {}
    for resource in resources:
        kind = str(resource.get("resource_type") or "")
        if kind not in {"disk", "network_adapter"}:
            continue
        payload = _resource_payload(resource)
        target = disks if kind == "disk" else nics
        target.setdefault(str(payload.get("vm_id") or ""), []).append(
            {"name": str(resource.get("name") or ""), **payload}
        )
    return disks, nics


def _hyperv_vm_details(
    payload: dict[str, Any], disks: list[dict[str, Any]], nics: list[dict[str, Any]]
) -> dict[str, Any]:
    """What the console shows of a Hyper-V VM beyond the common fields: its
    configuration, and each disk and adapter as backup and recovery see them."""
    return {
        "generation": _nullable_number(payload.get("generation")),
        "configuration_version": _nullable_str(payload.get("version")),
        "firmware": _nullable_str(payload.get("firmware")),
        "checkpoint_count": int(payload.get("checkpoints") or 0),
        "clustered": bool(payload.get("clustered")),
        "owner_node": _nullable_str(payload.get("host_name")),
        "config_path": _nullable_str(payload.get("config_path")),
        "disks": sorted(
            (
                {
                    "name": disk["name"],
                    "controller": _nullable_str(disk.get("controller")),
                    "path": _nullable_str(disk.get("datastore_path")),
                    "format": _nullable_str(disk.get("source_disk_type_code")),
                    "type": _nullable_str(disk.get("source_disk_type_name")),
                    "capacity_bytes": _capacity_bytes_from_disk_entry(disk),
                    "file_bytes": _nullable_number(disk.get("file_bytes")),
                    "has_parent": bool(disk.get("parent_path")),
                }
                for disk in disks
            ),
            key=lambda disk: str(disk["controller"] or disk["name"]),
        ),
        "network_adapters": [
            {
                "name": nic["name"],
                "switch": _nullable_str(nic.get("network")),
                "mac": _nullable_str(nic.get("mac")),
                "connected": bool(nic.get("connected")),
            }
            for nic in nics
        ],
    }


def list_inventory_vm_tree() -> list[dict[str, Any]]:
    root = {"children": [], "_child_index": {}}
    inventories = list_inventory_records()

    for inventory in inventories:
        inventory_id = str(inventory.get("id") or "")
        if not inventory_id:
            continue
        inventory_name = str(inventory.get("name") or inventory_id)
        resources = list(RESOURCES_BY_HV.get(inventory_id, {}).values())
        clusters = {
            str(resource.get("external_id") or ""): resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "cluster"
        }
        hosts = {
            str(resource.get("external_id") or ""): resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "host"
        }
        hosts_by_name = {
            str(resource.get("name") or "").lower(): resource
            for resource in hosts.values()
            if str(resource.get("name") or "")
        }
        single_host = next(iter(hosts.values()), None) if len(hosts) == 1 else None

        # Sum discovered disk capacity per VM (vSphere reports real capacityInKB;
        # the generic/simulated discovery reports size_gb) so the tree can carry
        # each VM's real provisioned size instead of leaving it at 0.
        disk_capacity_by_vm: dict[str, int] = {}
        for resource in resources:
            if str(resource.get("resource_type") or "") != "disk":
                continue
            disk_payload = _resource_payload(resource)
            disk_vm_id = str(disk_payload.get("vm_id") or "")
            if not disk_vm_id:
                continue
            capacity = _capacity_bytes_from_disk_entry(disk_payload)
            if capacity is None:
                continue
            disk_capacity_by_vm[disk_vm_id] = disk_capacity_by_vm.get(disk_vm_id, 0) + capacity
        hyperv_parts = _hyperv_vm_parts(resources) if _inventory_is_hyperv(inventory_id) else None
        proxmox_disks = _hyperv_vm_parts(resources)[0] if _inventory_is_proxmox(inventory_id) else None

        inventory_node = _ensure_inventory_vm_tree_child(
            root,
            f"inventory::{inventory_id}",
            lambda: _new_inventory_vm_tree_node(
                node_id=f"inventory::{inventory_id}",
                kind="inventory",
                label=inventory_name,
                inventory_id=inventory_id,
                inventory_name=inventory_name,
                health=str(inventory.get("status") or "unknown"),
            ),
        )

        vms = [
            resource
            for resource in resources
            if str(resource.get("resource_type") or "") == "virtual_machine"
        ]
        vms.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))

        for vm in vms:
            payload = _resource_payload(vm)
            vm_id = str(vm.get("external_id") or vm.get("id") or "")
            vm_name = str(vm.get("name") or vm_id or "Virtual Machine")

            host_id = _nullable_str(payload.get("host_external_id") or payload.get("host_id"))
            host_name = _nullable_str(payload.get("host_name") or payload.get("host"))
            host_resource = (hosts.get(host_id or "") if host_id else None) or (hosts_by_name.get(host_name.lower()) if host_name else None)
            if host_resource is None and host_id is None and host_name is None:
                host_resource = single_host
            host_payload = _resource_payload(host_resource)
            host_id = _nullable_str(host_id or (host_resource or {}).get("external_id"))
            host_name = _resource_label(host_resource, host_name)

            cluster_id = _nullable_str(payload.get("cluster_external_id") or payload.get("cluster_id") or host_payload.get("cluster_external_id"))
            cluster_resource = clusters.get(cluster_id or "") if cluster_id else None
            cluster_name = _nullable_str(payload.get("cluster_name")) or _resource_label(cluster_resource, cluster_id)

            datacenter_name = _nullable_str(payload.get("datacenter_name") or payload.get("datacenter") or host_payload.get("datacenter"))
            datacenter_id = _nullable_str(payload.get("datacenter_id")) or datacenter_name

            parent = inventory_node
            if datacenter_id or datacenter_name:
                datacenter_key = f"datacenter::{inventory_id}::{datacenter_id or datacenter_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    datacenter_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=datacenter_key,
                        kind="datacenter",
                        label=datacenter_name or datacenter_id or "Unknown Datacenter",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                    ),
                )

            if cluster_id or cluster_name:
                cluster_key = f"cluster::{inventory_id}::{datacenter_id or datacenter_name or 'root'}::{cluster_id or cluster_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    cluster_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=cluster_key,
                        kind="cluster",
                        label=cluster_name or cluster_id or "Unknown Cluster",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                        cluster_id=cluster_id,
                        cluster_name=cluster_name,
                    ),
                )

            if host_id or host_name:
                host_key = f"host::{inventory_id}::{datacenter_id or datacenter_name or 'root'}::{cluster_id or cluster_name or 'root'}::{host_id or host_name}"
                parent = _ensure_inventory_vm_tree_child(
                    parent,
                    host_key,
                    lambda: _new_inventory_vm_tree_node(
                        node_id=host_key,
                        kind="host",
                        # Prefer the host's DNS name for the label; host_name stays
                        # vCenter's own name (often the IP) because that is the
                        # identity restore resolves targets by.
                        label=_nullable_str(host_payload.get("dns_name")) or host_name or host_id or "Unknown Host",
                        inventory_id=inventory_id,
                        inventory_name=inventory_name,
                        datacenter_id=datacenter_id,
                        datacenter_name=datacenter_name,
                        cluster_id=cluster_id,
                        cluster_name=cluster_name,
                        host_id=host_id,
                        host_name=host_name,
                        host_status=_nullable_str(host_payload.get("status")),
                        cpu_model=_nullable_str(host_payload.get("cpu_model")),
                    ),
                )

            memory_mb = _nullable_number(payload.get("memory_mb"))
            if memory_mb is None and payload.get("memory_gb") is not None:
                memory_gb = _nullable_number(payload.get("memory_gb"))
                memory_mb = memory_gb * 1024 if memory_gb is not None else None

            power_state = _nullable_str(payload.get("power_state") or payload.get("state") or vm.get("status"))
            vm_node = _new_inventory_vm_tree_node(
                node_id=f"vm::{inventory_id}::{vm_id or vm_name}",
                kind="vm",
                label=vm_name,
                inventory_id=inventory_id,
                inventory_name=inventory_name,
                datacenter_id=datacenter_id,
                datacenter_name=datacenter_name,
                cluster_id=cluster_id,
                cluster_name=cluster_name,
                host_id=host_id,
                host_name=host_name,
                vm_id=vm_id or vm_name,
                guest_os=_nullable_str(payload.get("guest_os") or payload.get("guest_full_name")),
                cpu_count=_nullable_number(payload.get("num_cpu") or payload.get("cpu_count") or payload.get("vcpus")),
                memory_mb=memory_mb,
                power_state=power_state,
                ip_address=_nullable_str(payload.get("ip_address") or payload.get("ip")),
                health=power_state,
                disk_capacity_bytes=disk_capacity_by_vm.get(vm_id),
                connection_state=_nullable_str(payload.get("connection_state")),
            )
            if hyperv_parts is not None:
                vm_node["hyperv"] = _hyperv_vm_details(payload, *(part.get(vm_id, []) for part in hyperv_parts))
            if proxmox_disks is not None:
                vm_node["proxmox"] = _proxmox_vm_details(payload, proxmox_disks.get(vm_id, []))
            parent.setdefault("children", []).append(vm_node)

    nodes = [_finalize_inventory_vm_tree_node(node) for node in root["children"]]
    nodes.sort(key=lambda node: (str(node.get("label") or "").lower(), str(node.get("id") or "")))
    return [_strip_inventory_vm_tree_internal_keys(node) for node in nodes]


def _inventory_endpoint_key(record: dict[str, Any]) -> tuple[str, int]:
    """(host, port) of the box a record points at, for duplicate detection.

    The host is re-derived from `address` rather than read from
    `metadata["host"]` so that records written by either inventory-create path
    compare equal regardless of how each normalized the address.
    """
    metadata = record.get("metadata")
    raw_port = metadata.get("port") if isinstance(metadata, dict) else None
    try:
        port = int(raw_port or 0)
    except (TypeError, ValueError):
        port = 0
    host = extract_host(str(record.get("address") or record.get("endpoint") or ""))
    return host.strip().lower(), port


def _inventory_api_or_422(inventory_type: str, payload: dict[str, Any]) -> str | None:
    """A hypervisor's own API from ``api`` (or ABR-495's ``transport``), or None for inherit and an empty value."""
    given = {field: payload[field] for field in ("api", "transport") if payload.get(field) is not None}
    parsed: dict[str, str | None] = {}
    for field, value in given.items():
        try:
            parsed[field] = disk_transport.parse_api(value, field=field, inherit_allowed=True)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", f"Inventory {exc}", fields={field: str(exc)}) from exc
    _ensure(
        len(set(parsed.values())) <= 1,
        422,
        "invalid_inventory",
        "api and transport name the same setting; give one of them, or the same value in both",
    )
    api = next(iter(parsed.values()), None)
    if api is not None:
        _ensure(
            inventory_type == "vsphere",
            422,
            "invalid_inventory",
            f"{next(iter(parsed))} applies to vSphere inventories (vCenter or ESXi) only",
        )
    return api


def _inventory_library_or_422(inventory_type: str, value: Any) -> str | None:
    """An inventory's own VDDK library, checked on this server, or None for inherit and an empty value."""
    text = str(value or "").strip()
    if text in ("", disk_transport.INHERIT):
        return None
    _ensure(
        inventory_type == "vsphere",
        422,
        "invalid_inventory",
        "vddk_library applies to vSphere inventories (vCenter or ESXi) only",
    )
    return vsphere_access.vddk_library_or_error(text)


def _apply_inventory_access(record: dict[str, Any], payload: dict[str, Any], *, creating: bool) -> bool:
    """Set a hypervisor's own API and VDDK library from the request; True when anything was asked for.

    ``api`` and ABR-495's ``transport`` are the same setting. The API the hypervisor ends up with must be one this
    server can use, and a VDDK library needs the VDDK.
    """
    asked = [
        key
        for key in ("api", "transport", "vddk_library")
        if key in payload and (payload[key] is not None or creating)
    ]
    if not asked:
        return False
    inventory_type = inventory_type_from_record(record)
    metadata = dict(record.get("metadata") if isinstance(record.get("metadata"), dict) else {})
    api_asked = "api" in asked or "transport" in asked
    if api_asked:
        api = _inventory_api_or_422(inventory_type, payload)
        if api:
            metadata["vsphere_transport"] = api
        else:
            metadata.pop("vsphere_transport", None)
    if "vddk_library" in asked:
        library = _inventory_library_or_422(inventory_type, payload["vddk_library"])
        if library:
            metadata["vddk_library"] = library
        else:
            metadata.pop("vddk_library", None)
    record["metadata"] = metadata
    if inventory_type != "vsphere":
        return True
    access = disk_transport.resolve_access(record)
    if "vddk_library" in asked and metadata.get("vddk_library") and access["api"] != disk_transport.VDDK:
        message = (
            "A VDDK library applies when the hypervisor uses the VDDK, and this one uses the vSphere SOAP API "
            f"({disk_transport.SOURCE_NAMES[access['api_source']]})"
        )
        raise api_error(422, "invalid_vddk_library", message, fields={"vddk_library": message})
    if api_asked and metadata.get("vsphere_transport"):
        api = access["api"]
        library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
        problem = disk_transport.transport_problem(api, library=library)
        _ensure(problem is None, 503, "transport_unavailable", str(problem), transport=api, fields={"api": str(problem)})
    return True


def create_inventory_record(payload: dict[str, Any]) -> dict[str, Any]:
    requested_type = str(payload.get("type") or "").strip()
    supported_types = ", ".join(creatable_inventory_types())
    _ensure(
        bool(requested_type),
        422,
        "invalid_inventory",
        f"Inventory type is required. Supported types: {supported_types}",
    )
    _ensure(
        requested_type.lower() in creatable_inventory_types(),
        422,
        "invalid_inventory",
        f"Unsupported inventory type: {requested_type}. Supported types: {supported_types}",
        type=requested_type,
    )
    inventory_type = normalize_inventory_type(requested_type)
    name = str(payload.get("name") or "")
    address = str(payload.get("address") or "").strip()
    port = int(payload.get("port") or 0) if payload.get("port") is not None else None
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    token = str(payload.get("token") or "").strip()
    insecure = bool(payload.get("insecure", False))
    description = str(payload.get("description") or "")
    try:
        protocol = inventory_protocol(inventory_type, payload.get("protocol"))
    except ValueError as exc:
        raise api_error(422, "invalid_inventory", str(exc)) from exc
    _ensure(bool(name.strip()), 422, "invalid_inventory", "Inventory name is required")
    _ensure_ascii_name(name, field="Inventory name", code="invalid_inventory")
    _validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    _ensure_description_text(_description_value(payload), field="Inventory description", code="invalid_inventory")
    _ensure(bool(address), 422, "invalid_inventory", "Inventory address is required")
    if inventory_type == "vsphere":
        _ensure(bool(username), 422, "invalid_inventory", "vSphere inventory requires username")
        _ensure(bool(password), 422, "invalid_inventory", "vSphere inventory requires password")
    elif inventory_type == "proxmox-ve":
        try:
            pve_inventory.check_root_user(username)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", str(exc)) from exc
        _ensure(bool(password), 422, "invalid_inventory", "Proxmox VE inventory requires root's password")
        _ensure(not token, 422, "invalid_inventory", "Proxmox VE inventory takes no token: AltaStor creates its own")
    else:
        _ensure(bool(token or (username and password)), 422, "invalid_inventory", "Inventory requires either token or username/password")
    created_at = utc_now()
    if port is not None:
        effective_port = port
    elif protocol:
        effective_port = WINRM_PORTS[protocol]
    else:
        effective_port = default_port_for_type(inventory_type)
    # Reject both a reused name and a second registration of the same box: the
    # same host under two names yields duplicate snapshots and duplicate jobs
    # racing each other on one vCenter.
    endpoint_key = (extract_host(address).strip().lower(), effective_port)
    for existing in catalog_records(HYPERVISORS):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "inventory_name_exists", "Inventory name already exists", name=name)
        if endpoint_key[0] and _inventory_endpoint_key(existing) == endpoint_key:
            existing_name = str(existing.get("name") or "")
            raise api_error(
                409,
                "inventory_address_exists",
                f"This host is already registered as inventory '{existing_name}'",
                address=address,
                port=effective_port,
                existing_id=str(existing.get("id") or ""),
                existing_name=existing_name,
            )
    record = {
        "id": str(uuid4()),
        "name": name,
        "type": inventory_type,
        "kind": INVENTORY_KIND_BY_TYPE[inventory_type],
        "address": address,
        "endpoint": address,
        "username": username or None,
        "status": "unknown",
        "description": description,
        "created_at": created_at,
        "updated_at": created_at,
        "last_scan_at": None,
        "status_checked_at": None,
        "status_error": None,
        "vm_count": 0,
        "host_count": 0,
        "cluster_count": 0,
        "metadata": {
            "host": address.split("/", 1)[0].split(":", 1)[0],
            "port": effective_port,
            "port_explicit": port is not None,
            **({"protocol": protocol} if protocol else {}),
            "verify_ssl": not insecure,
            "credentials": {
                "username": username or None,
                "password": password or None,
            },
            "token": token or None,
        },
    }
    _apply_inventory_access(record, payload, creating=True)
    try:
        proof = _proof_of_connection(assert_inventory_registrable(record))
    except EsxHostInClusterError as exc:
        raise api_error(
            409,
            "esx_host_in_cluster",
            str(exc),
            cluster=exc.cluster_name,
        ) from exc
    except InventoryUnreachableError as exc:
        raise api_error(
            422,
            "inventory_unreachable",
            str(exc),
            address=address,
            reason=exc.reason,
            **_failed_access(exc, record.get("metadata"), effective_port),
        ) from exc
    except pve_inventory.PveAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    record = pve_inventory.apply_setup(record, proof)
    try:
        record = _apply_inventory_identity(record, proof.get("identity") or {})
    except HyperVAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    if proof:
        checked_at = utc_now()
        record["status"] = "available"
        record["status_checked_at"] = checked_at
        record["status_error"] = None
        record["updated_at"] = checked_at
    persist_hypervisor(record)
    RESOURCES_BY_HV.setdefault(record["id"], {})
    if AUTO_DISCOVER_ON_INVENTORY_ADD:
        # Kick off discovery now so VM names are usable quickly, but keep `add`
        # responsive by doing it in the background. Lazy discovery in
        # `job create` still covers the case where this has not finished.
        schedule_inventory_discovery(record["id"])
    return normalize_inventory_record(record)


def _proof_of_connection(result: Any) -> dict[str, Any]:
    return result if isinstance(result, dict) else {}


def _already_registered_error(exc: HyperVAlreadyRegisteredError | pve_inventory.PveAlreadyRegisteredError) -> ApiError:
    return api_error(
        409,
        "inventory_already_registered",
        str(exc),
        scope=exc.scope,
        subject=exc.subject,
        existing_id=exc.existing_id,
        existing_name=exc.existing_name,
    )


def _record_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    updated = dict(record)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["cluster_name"] = str(identity.get("cluster") or "") or None
    metadata["computer_name"] = str(identity.get("computer") or "") or None
    protocol = str(identity.get("protocol") or "")
    if protocol and not metadata.get("protocol"):
        metadata = with_protocol(metadata, protocol)
        log_detected_protocol(str(updated.get("name") or updated.get("id") or ""), protocol)
    updated["metadata"] = metadata
    return updated


def _apply_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    assert_hyperv_identity_is_new(record, identity)
    return _record_inventory_identity(record, identity)


def _inventory_left_as_it_was(record: dict[str, Any], exc: InventoryUnreachableError) -> ApiError:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    host = str(metadata.get("host") or "")
    port = int(metadata.get("port", 443) or 443)
    message = (
        f"The TLS certificate of {host}:{port} is not trusted by this appliance, so certificate verification is not "
        f"turned on, and inventory {record.get('name')} is left as it was. Keep it --insecure, or give {host} a "
        "certificate this appliance trusts"
        if inventory_type_from_record(record) == "vsphere"
        else f"{exc}. Inventory {record.get('name')} is left as it was"
    )
    return api_error(
        422,
        "inventory_unreachable",
        message,
        address=host,
        reason=exc.reason,
        **_failed_access(exc, metadata, port),
    )


def _failed_access(exc: InventoryUnreachableError, metadata: Any, api_port: int) -> dict[str, Any]:
    if exc.service != "ssh":
        return {"port": exc.port or api_port, **({"service": exc.service} if exc.service else {})}
    pve = (metadata or {}).get("pve") if isinstance(metadata, dict) else None
    return {"port": exc.port or int((pve or {}).get("ssh_port") or 22), "service": "ssh"}


def _recheck_inventory_connection(record: dict[str, Any], *, refuse_untrusted_certificate: bool = False) -> dict[str, Any]:
    updated = dict(record)
    checked_at = utc_now()
    sets_up = inventory_type_from_record(updated) == "proxmox-ve" and bool(pve_inventory.root_password(updated))
    try:
        proof = _proof_of_connection(assert_inventory_registrable(updated))
    except (EsxHostInClusterError, InventoryUnreachableError) as exc:
        if sets_up and isinstance(exc, InventoryUnreachableError):
            raise _inventory_left_as_it_was(updated, exc) from exc
        if refuse_untrusted_certificate and getattr(exc, "reason", None) == "certificate":
            raise _inventory_left_as_it_was(updated, exc) from exc
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    except pve_inventory.PveAlreadyRegisteredError:
        raise
    except Exception as exc:
        if sets_up:
            raise
        LOGGER.warning(
            "Could not re-check inventory %s after an edit: %s", record.get("id"), exc
        )
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    if not proof:
        return updated
    updated = pve_inventory.apply_setup(updated, proof)
    updated = _apply_inventory_identity(updated, proof.get("identity") or {})
    updated["status"] = "available"
    updated["status_error"] = None
    updated["status_checked_at"] = checked_at
    updated["updated_at"] = checked_at
    return updated


def edit_inventory_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = _inventory_record_for_update(record_id)
    _validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    _ensure_description_text(_description_value(payload), field="Inventory description", code="invalid_inventory")
    normalized = dict(record)
    updates: dict[str, Any] = {}
    for field_name in ("name", "address", "port", "protocol", "username", "password", "description"):
        if field_name in payload and payload[field_name] is not None:
            updates[field_name] = payload[field_name]
    if "insecure" in payload and payload["insecure"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["verify_ssl"] = not bool(payload["insecure"])
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if _apply_inventory_access(normalized, payload, creating=False):
        normalized["updated_at"] = utc_now()
    if "token" in payload and payload["token"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["token"] = str(payload["token"] or "") or None
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if updates:
        if "name" in updates:
            new_name = str(updates["name"] or "")
            _ensure(bool(new_name.strip()), 422, "invalid_inventory", "Inventory name must not be empty")
            _ensure_ascii_name(new_name, field="Inventory name", code="invalid_inventory")
        normalized = apply_inventory_updates(normalized, updates)
    _ensure(any(key in payload for key in ("name", "address", "port", "protocol", "username", "password", "description", "token", "insecure", "api", "transport", "vddk_library")), 422, "invalid_inventory", "inventory edit requires at least one editable option")
    if connection_fields_changed(payload):
        verifies = bool((normalized.get("metadata") or {}).get("verify_ssl", True))
        endpoint_or_tls_changed = payload.get("insecure") is False or any(
            payload.get(field) is not None for field in ("address", "port", "protocol")
        )
        try:
            normalized = _recheck_inventory_connection(normalized, refuse_untrusted_certificate=verifies and endpoint_or_tls_changed)
        except (HyperVAlreadyRegisteredError, pve_inventory.PveAlreadyRegisteredError) as exc:
            raise _already_registered_error(exc) from exc
    persist_hypervisor(normalized)
    return normalize_inventory_record(normalized)


def test_inventory(record_id: str) -> dict[str, Any]:
    record = _inventory_record_for_update(record_id)
    provider = InventoryProviderRegistry.resolve(record)
    checked_at = utc_now()
    try:
        identity = provider.test_connection(record)
    except EsxHostInClusterError as exc:
        update_hypervisor_fields(
            record["id"],
            {
                "status": "unavailable",
                "status_error": str(exc),
                "status_checked_at": checked_at,
                "updated_at": checked_at,
            },
        )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "code": "esx_host_in_cluster",
            "message": str(exc),
            "cluster": exc.cluster_name,
            "error": str(exc),
        }
    except Exception as exc:
        update_hypervisor_fields(
            record["id"],
            {
                "status": "unavailable",
                "status_error": str(exc),
                "status_checked_at": checked_at,
                "updated_at": checked_at,
            },
        )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "message": "Unable to connect to virtualization environment",
            "error": str(exc),
        }
    learned = _record_inventory_identity(record, identity)
    update_hypervisor_fields(
        record["id"],
        {
            "status": "available",
            "status_error": None,
            "status_checked_at": checked_at,
            "updated_at": checked_at,
            "metadata": learned.get("metadata", record.get("metadata")),
        },
    )
    return {
        "id": record["id"],
        "name": record.get("name"),
        "type": inventory_type_from_record(record),
        "status": "success",
        "message": "Connection successful",
    }


VM_REASSIGNMENTS_KEPT = 10


def _vm_reassignment_message(entry: dict[str, Any]) -> str:
    return (
        f"Inventory rescan at {entry.get('reassigned_at')} moved this job from VM {entry.get('previous_vm_id')}, "
        f"which is no longer in the inventory, to VM {entry.get('vm_id')}, which now carries its name "
        f"'{entry.get('vm_name')}'. The job backs up that VM from now on, starting with a full backup"
    )


def _reconcile_jobs_after_vm_identity_change(
    inventory_id: str,
    previous_vm_ids_by_name: dict[str, str],
    discovered_items: list[dict[str, Any]],
) -> None:
    discovered_vms = [entry for entry in discovered_items if str(entry.get("resource_type") or "") == "virtual_machine"]
    present_ids = {str(entry.get("external_id") or "") for entry in discovered_vms}
    replaced: dict[str, tuple[str, str]] = {}
    for entry in discovered_vms:
        name = str(entry.get("name") or "")
        new_id = str(entry.get("external_id") or "")
        old_id = previous_vm_ids_by_name.get(name)
        if name and old_id and new_id and old_id != new_id and old_id not in present_ids:
            replaced[old_id] = (new_id, name)
    if not replaced:
        return
    reassigned_at = utc_now()
    for job in catalog_records(JOBS):
        if str(job.get("inventory_id") or job.get("hypervisor_id") or "") != inventory_id:
            continue
        if replication_service.is_replication_job(job):
            continue
        vm_ids = job.get("vm_ids")
        if not isinstance(vm_ids, list) or not vm_ids:
            continue
        entries = [
            {"vm_name": replaced[str(vm_id)][1], "previous_vm_id": str(vm_id), "vm_id": replaced[str(vm_id)][0], "reassigned_at": reassigned_at}
            for vm_id in vm_ids
            if str(vm_id) in replaced
        ]
        if not entries:
            continue
        for entry in entries:
            LOGGER.warning("Job %r: %s", job.get("name") or job.get("id"), _vm_reassignment_message(entry))
        kept = [entry for entry in job.get("vm_reassignments") or [] if isinstance(entry, dict)]
        _persist_canonical_job(
            {
                **job,
                "vm_ids": [replaced[str(vm_id)][0] if str(vm_id) in replaced else vm_id for vm_id in vm_ids],
                "vm_reassignments": [*kept, *entries][-VM_REASSIGNMENTS_KEPT:],
                "updated_at": utc_now(),
            }
        )


def _job_vm_reassignments(job: dict[str, Any]) -> list[dict[str, Any]]:
    current = {str(vm_id) for vm_id in job.get("vm_ids") or []}
    return [
        {**entry, "message": _vm_reassignment_message(entry)}
        for entry in job.get("vm_reassignments") or []
        if isinstance(entry, dict) and str(entry.get("vm_id") or "") in current
    ]


def note_vm_reassignment(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS:
        return task
    vm_id = str(task.get("resource_external_id") or "")
    entry = next(
        (item for item in reversed(_job_vm_reassignments(JOBS[job_id])) if str(item.get("vm_id") or "") == vm_id),
        None,
    )
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    if entry is None or any(isinstance(item, dict) and item.get("code") == "vm_reassigned" for item in warnings):
        return task
    reassigned_at = str(entry.get("reassigned_at") or "")
    created_at = str(task.get("created_at") or "")
    if any(
        str(other.get("task_type") or "") == "backup"
        and str(other.get("job_id") or "") == job_id
        and str(other.get("resource_external_id") or "") == vm_id
        and str(other.get("id") or "") != str(task.get("id") or "")
        and reassigned_at < str(other.get("created_at") or "") < created_at
        for other in catalog_records(TASKS)
    ):
        return task
    task["warnings"] = [
        *warnings,
        {"code": "vm_reassigned", "message": entry["message"], "previous_vm_id": entry.get("previous_vm_id"), "vm_id": vm_id},
    ]
    _append_task_log(task, level="warn", message=entry["message"], component="session")
    LOGGER.warning("Backup session %s of job %s: %s", task.get("id"), job_id, entry["message"])
    persist_task(task)
    return task


def rescan_inventory(record_id: str) -> dict[str, Any]:
    record = _inventory_record_for_update(record_id)
    provider = InventoryProviderRegistry.resolve(record)
    previous_vm_ids_by_name = {
        str(resource.get("name") or ""): str(resource.get("external_id") or "")
        for resource in RESOURCES_BY_HV.get(record_id, {}).values()
        if resource.get("resource_type") == "virtual_machine" and resource.get("name")
    }
    try:
        resources = provider.rescan(record)
    except Exception as exc:
        # Persisted (not just raised) so the reason survives past this one
        # response -- a later GET (page reload, background auto-discovery
        # retry) still shows *why* the environment is unavailable instead of
        # just that it is. Cleared below on the next successful rescan.
        failed_at = utc_now()
        update_hypervisor_fields(
            record_id,
            {
                "status": "unavailable",
                "last_scan_error": str(exc),
                "status_error": str(exc),
                "status_checked_at": failed_at,
                "updated_at": failed_at,
            },
        )
        raise api_error(
            502,
            "inventory_rescan_failed",
            "Unable to query virtualization environment",
            inventory_id=record_id,
            error=str(exc),
        ) from exc
    discovered_at = utc_now()
    items = []
    counts = {"vm_count": 0, "host_count": 0, "cluster_count": 0}
    for resource in resources:
        entry = dict(resource)
        entry["discovered_at"] = discovered_at
        items.append(entry)
        resource_type = str(entry.get("resource_type") or "")
        if resource_type == "virtual_machine":
            counts["vm_count"] += 1
        elif resource_type == "host":
            counts["host_count"] += 1
        elif resource_type == "cluster":
            counts["cluster_count"] += 1
    replace_resources_for_hypervisor(record_id, items)
    _reconcile_jobs_after_vm_identity_change(record_id, previous_vm_ids_by_name, items)
    updated = dict(record)
    updated.update(counts)
    updated["status"] = "available"
    updated["last_scan_at"] = discovered_at
    updated["updated_at"] = discovered_at
    updated["last_scan_error"] = None
    updated["status_error"] = None
    updated["status_checked_at"] = discovered_at
    update_hypervisor_fields(
        record_id,
        {
            **counts,
            "status": "available",
            "last_scan_at": discovered_at,
            "updated_at": discovered_at,
            "last_scan_error": None,
            "status_error": None,
            "status_checked_at": discovered_at,
        },
    )
    return {
        "id": record_id,
        "name": updated.get("name"),
        "status": updated.get("status"),
        "last_scan_at": updated.get("last_scan_at"),
        "discovery": counts,
    }


def remove_inventory_record(record_id: str) -> dict[str, Any]:
    inventory = _find_by_id(catalog_records(HYPERVISORS), record_id, label="Inventory")
    refs = inventory_references(record_id)
    if refs["jobs"] or refs["tasks"]:
        raise api_error(
            409,
            "inventory_in_use",
            "Inventory cannot be removed while jobs or active sessions still reference it",
            jobs=refs["jobs"],
            sessions=refs["tasks"],
        )
    # A Proxmox VE cluster keeps the inventory's API token and SSH key until they are taken back.
    warnings = pve_inventory.release(inventory) if inventory_type_from_record(inventory) == "proxmox-ve" else []
    delete_hypervisor(record_id)
    removed = {"id": str(inventory.get("id") or record_id), "removed": True}
    return {**removed, "warnings": warnings} if warnings else removed


def normalize_repository_record(record: dict[str, Any]) -> dict[str, Any]:
    item = _json_clone(record)
    metadata = dict(item.get("metadata") if isinstance(item.get("metadata"), dict) else {})
    repo_type = str(item.get("type") or "").strip().lower()
    item["status"] = str(item.get("status") or "available")
    item["created_at"] = str(item.get("created_at") or utc_now())
    item["updated_at"] = str(item.get("updated_at") or item["created_at"])
    item["last_scan_at"] = str(metadata.get("last_scan_at") or item.get("last_scan_at") or "") or None
    if metadata.get("address") is not None:
        item["address"] = metadata.get("address")
    if metadata.get("server") is not None:
        item["server"] = metadata.get("server")
    if metadata.get("support_hyperv") and metadata.get("share"):
        from python.srv.services.repository_shares import share_server

        try:
            item["server"] = share_server()
        except ApiError:
            pass
    if metadata.get("share") is not None:
        item["share"] = metadata.get("share")
    if metadata.get("username") is not None:
        item["username"] = metadata.get("username")
    if metadata.get("host_username"):
        item["host_username"] = metadata.get("host_username")
    item["session_lock"] = session_lock.protection_view(item)
    if metadata.get("description") is not None:
        item["description"] = metadata.get("description")
    item["default"] = bool(metadata.get(DEFAULT_REPOSITORY_MARK))
    item["initial"] = is_initial_repository_metadata(metadata)
    item["support_hyperv"] = bool(metadata.get("support_hyperv"))
    if repo_type == "s3":
        s3_config = sanitize_s3_config(extract_s3_config(item))
        item["s3"] = s3_config
        metadata["s3"] = dict(s3_config)
        item["bucket"] = s3_config.get("bucket")
        item["prefix"] = s3_config.get("prefix")
        item["region"] = s3_config.get("region")
        item["endpoint_url"] = s3_config.get("endpoint_url")
        item["path_style"] = s3_config.get("path_style")
        item["verify_tls"] = s3_config.get("verify_tls")
        item["description"] = s3_config.get("description")
        item["immutability"] = s3_config.get("immutability")
        item["path"] = s3_config.get("location")
        item["location"] = item.get("path")
    else:
        item["immutability"] = None
        item["location"] = item.get("path") or metadata.get("address")
    mask_credential_fields(metadata)
    item["metadata"] = metadata
    repository_id = str(item.get("id") or "")
    catalog = repository_catalog_summary(repository_id)
    storage: dict[str, Any] = {
        "capacity_bytes": None,
        "used_bytes": None,
        "free_bytes": None,
        "available": False,
        "error": None,
        "permissions": None,
        # What the backups in it take, from the catalog: used_bytes is the whole
        # volume's, which repositories on one disk share.
        "backup_bytes": catalog["used_bytes"],
        # Which volume it is on, so that repositories on one disk are counted
        # once in totals; None for S3 and for a folder that cannot be read.
        "volume_id": None,
    }
    warnings: list[str] = []
    if repo_type == "s3":
        # S3 buckets are elastic — there is no fixed capacity/free figure to
        # probe, unlike a local filesystem. "Used" is real, though: it's the
        # sum of every restore point this repository's catalog already
        # tracks, so the repository page reflects actual occupied space
        # instead of sitting at zero forever.
        storage["available"] = True
        storage["used_bytes"] = catalog["used_bytes"]
    else:
        path_value = str(item.get("path") or "").strip()
        if path_value and is_file_repository(item):
            permissions = _local_path_permissions(Path(path_value))
            storage["permissions"] = permissions
            warnings.extend(_local_repository_permission_warnings(Path(path_value), permissions))
        if path_value:
            try:
                usage = shutil.disk_usage(path_value)
                storage.update(
                    {
                        "capacity_bytes": int(usage.total),
                        "used_bytes": int(usage.used),
                        "free_bytes": int(usage.free),
                        "available": True,
                        "volume_id": str(os.stat(path_value).st_dev),
                    }
                )
            except OSError as exc:
                storage["error"] = str(exc)
            unmounted = unmounted_share_message(item) if storage["available"] or item_is_managed_mount(item) else None
            if unmounted:
                storage.update(
                    {
                        "available": False,
                        "error": unmounted,
                        "capacity_bytes": None,
                        "used_bytes": None,
                        "free_bytes": None,
                        "volume_id": None,
                    }
                )
        else:
            storage["error"] = "Repository path is empty"
        if not storage["available"]:
            item["status"] = "unavailable"
            item["health"] = "unavailable"
    last_verify = item.get("last_verify") if isinstance(item.get("last_verify"), dict) else None
    if last_verify is not None:
        item["last_verify_at"] = last_verify.get("checked_at")
        if str(last_verify.get("status") or "") != "success":
            storage["available"] = False
            storage["error"] = str(last_verify.get("message") or "Repository verification failed")
            item["status"] = "unavailable"
            item["health"] = "unavailable"
    item["storage"] = storage
    item["warnings"] = warnings
    item["capacity_bytes"] = storage["capacity_bytes"]
    item["used_bytes"] = storage["used_bytes"]
    item["free_bytes"] = storage["free_bytes"]
    item["capabilities"] = {
        "supports_synthetic_full": repository_supports_synthetic(item),
        "supports_immutability": repo_type == "s3",
    }
    item["catalog"] = catalog
    referenced_jobs = _jobs_referencing_repository_id(repository_id)
    item["referenced_jobs"] = referenced_jobs
    item["jobs_count"] = len(referenced_jobs)
    item["backup_chain_count"] = int(item["catalog"].get("backup_chains") or 0)
    item["restore_point_count"] = int(item["catalog"].get("restore_points") or 0)
    item["can_delete"] = not referenced_jobs and item["restore_point_count"] == 0
    item["delete_disabled_reason"] = (
        "Repository is referenced by backup jobs"
        if referenced_jobs
        else "Repository is referenced by backup records"
        if item["restore_point_count"] > 0
        else None
    )
    return item


def _split_repository_address(repo_type: str, address: str) -> tuple[str, str]:
    value = str(address or "").strip()
    _ensure(bool(value), 422, "invalid_repository", "Repository address is required")
    if repo_type == "nfs":
        _ensure(bool(NFS_PATTERN.fullmatch(value)), 422, "invalid_repository", "NFS repositories must use host:/export/path", address=value)
        server, share = value.split(":", 1)
        return server.strip(), share.strip()
    if repo_type == "smb":
        normalized = value.replace("\\", "/")
        _ensure(bool(SMB_PATTERN.fullmatch(normalized)), 422, "invalid_repository", "SMB shares must be written \\\\server\\share or //server/share", address=value)
        server, share = normalized.lstrip("/").split("/", 1)
        return server.strip(), share.strip()
    raise api_error(422, "invalid_repository", "Only NFS and SMB repositories use remote addresses", repo_type=repo_type)


def _build_repository_path(repo_type: str, server: str, share: str) -> str:
    return f"{server}:{share}" if repo_type == "nfs" else f"//{server}/{share.lstrip('/')}"


def _coerce_bool_value(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _raw_s3_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return payload.get("s3") if isinstance(payload.get("s3"), dict) else {}


S3_EDIT_FIELDS = (
    "bucket",
    "prefix",
    "region",
    "endpoint_url",
    "access_key",
    "secret_key",
    "profile",
    "path_style",
    "verify_tls",
    "description",
    "immutability",
)


def _s3_edit_given(payload: dict[str, Any]) -> bool:
    raw = _raw_s3_payload(payload)
    return any(payload.get(field) is not None or raw.get(field) is not None for field in S3_EDIT_FIELDS)


def _normalize_s3_configuration(payload: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    current = dict(existing or {})
    raw = _raw_s3_payload(payload)

    def _pick(name: str) -> Any:
        if name in raw:
            return raw.get(name)
        return payload.get(name)

    if "bucket" in raw or "bucket" in payload:
        current["bucket"] = str(_pick("bucket") or "").strip()
    else:
        current["bucket"] = str(current.get("bucket") or "").strip()

    if "prefix" in raw or "prefix" in payload:
        current["prefix"] = str(_pick("prefix") or "").strip().replace("\\", "/").strip("/")
    else:
        current["prefix"] = str(current.get("prefix") or "").strip().replace("\\", "/").strip("/")

    if "region" in raw or "region" in payload:
        current["region"] = str(_pick("region") or "").strip() or None
    else:
        current["region"] = str(current.get("region") or "").strip() or None

    if "endpoint_url" in raw or "endpoint_url" in payload:
        current["endpoint_url"] = str(_pick("endpoint_url") or "").strip() or None
    else:
        current["endpoint_url"] = str(current.get("endpoint_url") or "").strip() or None

    if "access_key" in raw or "access_key" in payload:
        current["access_key"] = str(_pick("access_key") or "").strip() or None
    else:
        current["access_key"] = str(current.get("access_key") or "").strip() or None

    if "secret_key" in raw or "secret_key" in payload:
        value = _pick("secret_key")
        current["secret_key"] = str(value) if value not in (None, "") else None
    else:
        current["secret_key"] = current.get("secret_key")

    if "profile" in raw or "profile" in payload:
        current["profile"] = str(_pick("profile") or "").strip() or None
    else:
        current["profile"] = str(current.get("profile") or "").strip() or None

    if "path_style" in raw or "path_style" in payload:
        current["path_style"] = _coerce_bool_value(_pick("path_style"), default=bool(current.get("endpoint_url")))
    else:
        current["path_style"] = _coerce_bool_value(current.get("path_style"), default=bool(current.get("endpoint_url")))

    if "verify_tls" in raw or "verify_tls" in payload:
        current["verify_tls"] = _coerce_bool_value(_pick("verify_tls"), default=True)
    else:
        current["verify_tls"] = _coerce_bool_value(current.get("verify_tls"), default=True)

    if "description" in raw or "description" in payload:
        current["description"] = str(_pick("description") or "").strip() or None
    else:
        current["description"] = str(current.get("description") or "").strip() or None

    merged_immutability = normalize_immutability_config(current.get("immutability"))
    if "immutability" in raw or "immutability" in payload:
        requested = _pick("immutability")
        requested = requested if isinstance(requested, dict) else {}
        if "mode" in requested:
            merged_immutability["mode"] = normalize_immutability_mode(requested.get("mode"))
            if merged_immutability["mode"] == "none" and "retention_days" not in requested:
                merged_immutability["retention_days"] = 0
        if "retention_days" in requested:
            merged_immutability["retention_days"] = requested.get("retention_days")
        if "retention_scope" in requested:
            scope = str(requested.get("retention_scope") or "").strip().lower().replace("-", "_")
            _ensure(
                scope in IMMUTABILITY_RETENTION_SCOPES,
                422,
                "invalid_repository",
                "S3 immutability retention scope must be one of: " + ", ".join(IMMUTABILITY_RETENTION_SCOPES),
                immutability_retention_scope=requested.get("retention_scope"),
            )
            merged_immutability["retention_scope"] = scope
    current["immutability"] = normalize_immutability_config(merged_immutability)

    return current


_S3_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_IPV4_ADDRESS = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def s3_bucket_name_problem(bucket: str) -> str | None:
    if _S3_BUCKET_NAME.fullmatch(bucket) and ".." not in bucket and not _IPV4_ADDRESS.fullmatch(bucket):
        return None
    return (
        f"S3 bucket name '{bucket}' does not follow the S3 naming rules: 3 to 63 lowercase letters, digits, dots and "
        "hyphens, starting and ending with a letter or digit, without two dots in a row and not in the form of an IP "
        "address"
    )


def s3_prefix_problem(prefix: str) -> str | None:
    if not prefix:
        return None
    if any(part in ("", ".", "..") for part in prefix.split("/")):
        return (
            f"S3 prefix '{prefix}' has an empty, '.' or '..' part; separate its parts with single slashes, like "
            "backups/site-a"
        )
    return None


def _validate_s3_configuration(config: dict[str, Any], *, previous: dict[str, Any] | None = None) -> None:
    for key, label, max_length, redact in (
        ("bucket", "S3 bucket", MAX_TEXT_LENGTH, False),
        ("prefix", "S3 prefix", MAX_LONG_TEXT_LENGTH, False),
        ("region", "S3 region", MAX_TEXT_LENGTH, False),
        ("endpoint_url", "S3 endpoint_url", MAX_LONG_TEXT_LENGTH, False),
        ("access_key", "S3 access_key", MAX_TEXT_LENGTH, True),
        ("secret_key", "S3 secret_key", MAX_TEXT_LENGTH, True),
        ("profile", "S3 profile", MAX_TEXT_LENGTH, False),
        ("description", "S3 description", MAX_LONG_TEXT_LENGTH, False),
    ):
        if config.get(key) is not None:
            _ensure_ascii_text(
                str(config[key]),
                field=label,
                code="invalid_repository",
                max_length=max_length,
                redact=redact,
            )

    bucket = str(config.get("bucket") or "").strip()
    _ensure(bool(bucket), 422, "invalid_repository", "s3 repositories require bucket")
    if previous is None or bucket != str(previous.get("bucket") or "").strip():
        problem = s3_bucket_name_problem(bucket)
        _ensure(problem is None, 422, "invalid_repository", problem or "", bucket=bucket)
    prefix = normalize_s3_prefix(config.get("prefix"))
    if previous is None or prefix != normalize_s3_prefix(previous.get("prefix")):
        problem = s3_prefix_problem(prefix)
        _ensure(problem is None, 422, "invalid_repository", problem or "", prefix=prefix)

    region = str(config.get("region") or "").strip()
    _ensure(bool(region), 422, "invalid_repository", "s3 repositories require region")

    endpoint_url = str(config.get("endpoint_url") or "").strip()
    if endpoint_url:
        parsed = urlparse(endpoint_url)
        _ensure(
            bool(parsed.scheme in {"http", "https"} and parsed.netloc),
            422,
            "invalid_repository",
            "S3 endpoint_url must be a valid http(s) URL",
        )

    access_key = str(config.get("access_key") or "").strip()
    secret_key = str(config.get("secret_key") or "")
    if bool(access_key) != bool(secret_key):
        raise api_error(
            422,
            "invalid_repository",
            "S3 access_key and secret_key must either both be provided or both be omitted",
        )

    immutability = normalize_immutability_config(config.get("immutability"))
    mode = immutability["mode"]
    retention_days = immutability["retention_days"]
    _ensure(
        mode in IMMUTABILITY_MODES,
        422,
        "invalid_repository",
        "S3 immutability mode must be one of: " + ", ".join(IMMUTABILITY_MODES),
        immutability_mode=mode,
    )
    if mode == "none":
        _ensure(
            retention_days == 0,
            422,
            "invalid_repository",
            "S3 immutability retention period requires an immutability mode of governance or compliance",
        )
    else:
        _ensure(
            retention_days >= 1,
            422,
            "invalid_repository",
            f"S3 immutability mode '{mode}' requires a retention period of at least 1 day",
        )
        _ensure(
            retention_days <= MAX_IMMUTABILITY_RETENTION_DAYS,
            422,
            "invalid_repository",
            f"S3 immutability retention period must not exceed {MAX_IMMUTABILITY_RETENTION_DAYS} days",
        )


def _build_s3_repository_path(config: dict[str, Any]) -> str:
    return build_s3_location(str(config.get("bucket") or "").strip(), config.get("prefix"))


def _service_account_name() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.geteuid()).pw_name
    except (AttributeError, ImportError, KeyError, OSError):
        return str(os.geteuid()) if hasattr(os, "geteuid") else "unknown"


def _local_path_permissions(path: Path) -> dict[str, Any] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    owner: Any = info.st_uid
    group: Any = info.st_gid
    try:
        import grp
        import pwd

        owner = pwd.getpwuid(info.st_uid).pw_name
        group = grp.getgrgid(info.st_gid).gr_name
    except (ImportError, KeyError, OSError):
        pass
    mode = stat.S_IMODE(info.st_mode)
    parent_world_writable = False
    if path.parent != path:
        try:
            parent_world_writable = bool(stat.S_IMODE(path.parent.stat().st_mode) & stat.S_IWOTH)
        except OSError:
            parent_world_writable = False
    return {
        "mode": f"{mode:04o}",
        "owner": str(owner),
        "group": str(group),
        "world_writable": bool(mode & stat.S_IWOTH),
        "sticky": bool(mode & stat.S_ISVTX),
        "parent_world_writable": parent_world_writable,
        "readable": os.access(path, os.R_OK),
        "writable": os.access(path, os.W_OK),
    }


def _world_writable_repository_message(path: Path, permissions: dict[str, Any]) -> str:
    exposure = (
        "any local account can add files to it and fill it (the sticky bit only blocks deletion)"
        if permissions["sticky"]
        else "any local account can read, replace or delete the backups in it"
    )
    return (
        f"Repository path {path} is world-writable (mode {permissions['mode']} "
        f"{permissions['owner']}:{permissions['group']}): {exposure}."
    )


def _tighten_mode_hint(path: Path) -> str:
    return f"Run: chmod {PRODUCT_STORAGE_MODE:o} {path}"


def _local_repository_permission_warnings(path: Path, permissions: dict[str, Any] | None) -> list[str]:
    if not permissions:
        return []
    warnings: list[str] = []
    if permissions["world_writable"]:
        warnings.append(f"{_world_writable_repository_message(path, permissions)} {_tighten_mode_hint(path)}")
    elif permissions["parent_world_writable"]:
        warnings.append(
            f"Repository path {path} has a world-writable parent ({path.parent}): any local account "
            f"can move the repository aside and replace it. Run: chmod o-w {path.parent}"
        )
    if (
        not permissions["world_writable"]
        and _reader_refuses_folder_mode(int(permissions["mode"], 8))
        and _share_folder_mode_problem(path) is None
    ):
        warnings.append(
            f"Repository path {path} has mode {permissions['mode']} {permissions['owner']}:{permissions['group']}, which "
            "abr-vmdk-tool refuses, so configuration backups, rescan and rebuild of this repository fail. "
            f"{_tighten_mode_hint(path)}"
        )
    if not permissions["readable"] or not permissions["writable"]:
        missing = " or ".join(
            label
            for label, granted in (("readable", permissions["readable"]), ("writable", permissions["writable"]))
            if not granted
        )
        warnings.append(
            f"Repository path {path} is not {missing} by the service account "
            f"({_service_account_name()}): it is mode {permissions['mode']} "
            f"{permissions['owner']}:{permissions['group']}, so backups into it will fail."
        )
    return warnings


def _reader_refuses_folder_mode(mode: int) -> bool:
    return bool(mode & 0o777 & ~BACKUP_READER_FOLDER_MODE)


def narrow_repository_folder(repository: dict[str, Any]) -> str | None:
    """Take from a repository's folder what abr-vmdk-tool refuses it for: write for the group and anything for others.

    A folder on an SMB mount takes its mode from the mount, and a world-writable one is refused or warned of with its own
    reason, so both are left alone, as is a folder this server may not change.
    A folder an admin shares over SMB by hand keeps the group's write, which the hosts may need.
    Returns what to tell the admin when the folder was changed."""
    from python.srv.services.repository_shares import is_shared

    value = str(repository.get("path") or "").strip()
    if not value or not is_file_repository(repository):
        return None
    path = Path(value)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if not path.is_dir() or mode & stat.S_IWOTH or not _reader_refuses_folder_mode(mode):
            return None
        if not os.access(path, os.R_OK | os.W_OK):
            return None
        mount = mount_holding(path.resolve(), read_mounts())
        if mount is not None and mount.fstype in SMB_FILESYSTEMS:
            return None
        excess = 0o777 & ~BACKUP_READER_FOLDER_MODE
        if str(repository.get("type") or "").strip().lower() == "smb" and not is_shared(repository):
            excess &= stat.S_IRWXO
        narrowed = mode & ~excess
        if narrowed == mode:
            return None
        os.chmod(path, narrowed)
    except OSError as exc:
        LOGGER.warning("The mode of %s could not be changed: %s", path, exc)
        return None
    note = (
        f"Repository path {path} had mode {mode:04o} and has {narrowed:04o} now: abr-vmdk-tool opens a folder only when "
        "the group may not write into it and others have no access to it"
    )
    LOGGER.info("%s", note)
    return note


def _share_folder_mode_problem(path: Path) -> str | None:
    try:
        mount = mount_holding(path.resolve(), read_mounts())
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    if mount is None or mount.fstype not in SMB_FILESYSTEMS or not _reader_refuses_folder_mode(mode):
        return None
    return (
        f"{path} is on the SMB share {mount.source} mounted at {mount.point}, where every folder gets mode "
        f"{mode & 0o777:04o} from the mount (dir_mode). abr-vmdk-tool reads a backup only from a folder of mode "
        f"{BACKUP_READER_FOLDER_MODE:04o} or stricter, so backups written there could not be verified or restored by this server. "
        f"Mount the share with dir_mode=0{BACKUP_READER_FOLDER_MODE:o}"
    )


def _repository_backup_folders(repository: dict[str, Any], path: Path) -> list[Path]:
    repository_id = str(repository.get("id") or "")
    root = path.resolve()
    folders: set[Path] = set()
    for point in catalog_records(BACKUPS):
        if str(point.get("repository_id") or "") != repository_id:
            continue
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        for disk in artifact.get("disks") or []:
            folder = Path(str((disk or {}).get("abr_path") or "")) if isinstance(disk, dict) else None
            if folder is not None and folder.is_absolute() and (folder == root or root in folder.parents):
                folders.add(folder)
    return sorted(folders)


def _backup_folder_mode_problem(repository: dict[str, Any], path: Path) -> str | None:
    refused: list[tuple[Path, int]] = []
    for folder in _repository_backup_folders(repository, path):
        try:
            mode = stat.S_IMODE(folder.stat().st_mode)
        except OSError:
            continue
        if _reader_refuses_folder_mode(mode):
            refused.append((folder, mode))
    if not refused:
        return None
    shown = ", ".join(f"{folder} ({mode & 0o777:04o})" for folder, mode in refused[:3])
    more = f" and {len(refused) - 3} more" if len(refused) > 3 else ""
    return (
        f"{len(refused)} backup folder(s) of this repository have a mode abr-vmdk-tool refuses: {shown}{more}. It reads "
        f"a backup only from a folder of mode {BACKUP_READER_FOLDER_MODE:04o} or stricter, so verify and restore of those "
        f"backups by this server fail. Run: find {path} -type d -exec chmod {BACKUP_READER_FOLDER_MODE:o} {{}} +"
    )


def _reject_insecure_local_repository_path(path: Path, *, mounted_by_server: bool = False) -> None:
    share_problem = None if mounted_by_server else _share_folder_mode_problem(path)
    if share_problem:
        raise api_error(422, "repository_folder_mode", share_problem, path=str(path))
    permissions = _local_path_permissions(path)
    if permissions is None or not permissions["world_writable"]:
        return
    raise api_error(
        422,
        "insecure_repository_path",
        f"{_world_writable_repository_message(path, permissions)} {_tighten_mode_hint(path)}",
        path=str(path),
        mode=permissions["mode"],
        owner=permissions["owner"],
        group=permissions["group"],
    )


def _stat_operator_path(path: Path) -> tuple[bool, bool, str | None]:
    try:
        if not path.exists():
            return False, False, None
    except OSError as exc:
        return False, False, str(exc)
    try:
        return True, path.is_dir(), None
    except OSError as exc:
        return True, False, str(exc)


def list_repository_records() -> list[dict[str, Any]]:
    items = [normalize_repository_record(item) for item in catalog_records(REPOSITORIES)]
    items.sort(key=lambda entry: (str(entry.get("name") or "").lower(), str(entry.get("id") or "")))
    return items


def resolve_repository(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    return normalize_repository_record(resolve_selector(catalog_records(REPOSITORIES), name=name, record_id=record_id, label="Repository"))


def stored_repository(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    """A repository as the catalog stores it, with the credentials the disk tool needs, which the normalized record
    leaves out."""
    return dict(resolve_selector(catalog_records(REPOSITORIES), name=name, record_id=record_id, label="Repository"))


def _default_repository_for_job() -> dict[str, Any]:
    for record in catalog_records(REPOSITORIES):
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        if metadata.get(DEFAULT_REPOSITORY_MARK):
            return normalize_repository_record(record)
    raise api_error(
        422,
        "missing_selector",
        "Name the repository the job stores to (--repository or --repository-id): no repository is set as the default",
    )


def _ensure_smb_repository_share(
    server: Any,
    share: Any,
    username: Any,
    password: Any,
    *,
    previous_username: Any = None,
    stored_password: Any = None,
) -> None:
    """An SMB repository's server and share name the share Hyper-V hosts and
    Proxmox VE nodes reach its folder by (they write the backups there
    themselves); its username and password are the account that opens it.
    Only a share mounted by hand may lack one, and then only vSphere jobs use it."""
    _ensure(
        bool(str(server or "").strip()) and bool(str(share or "").strip()),
        422,
        "invalid_repository",
        "smb repositories require server and share, or address \\\\server\\share",
    )
    account = str(username or "").strip()
    previous = str(previous_username or "").strip()
    given = bool(str(password or ""))
    _ensure(
        bool(account) or not given,
        422,
        "invalid_repository",
        "An SMB repository's password needs the account it belongs to: give username with password, or leave both "
        "out for a share mounted by hand that only vSphere jobs use (Hyper-V and Proxmox VE jobs need an account)",
    )
    keeps_stored = bool(previous) and account == previous and bool(str(stored_password or ""))
    _ensure(
        not account or given or keeps_stored,
        422,
        "invalid_repository",
        f"The account {account} needs its own password: give password with username; the password of "
        f"{previous} is not used for another account"
        if previous and account != previous
        else "An SMB repository's account needs password with username",
    )


def _refuse_local_repository_share(server: Any, share: Any) -> None:
    """Local repositories used to carry the SMB share their folder was
    exported as; that is an SMB repository now."""
    _ensure(
        not str(server or "").strip() and not str(share or "").strip(),
        422,
        "invalid_repository",
        "A local repository has no SMB share: add the folder as an SMB repository "
        "(type smb, with path, server and share) for Hyper-V hosts to reach it",
    )


def _ensure_appliance_folder(repo_type: str, path: str) -> None:
    """A file repository's path is a folder of this appliance; for an SMB one,
    where the appliance mounts the share, never the share itself."""
    _ensure(bool(path), 422, "invalid_repository", f"{repo_type} repositories require path")
    _ensure(
        repo_type != "smb" or not SMB_PATTERN.fullmatch(path.replace("\\", "/")),
        422,
        "invalid_repository",
        "An SMB repository's path is the folder this appliance mounts the share at; "
        "give the share itself as address, or as server and share",
        path=path,
    )


def _ensure_mountable_share(server: str | None, share: str | None, username: str | None, password: str | None) -> None:
    _ensure(
        bool(server) and bool(share),
        422,
        "invalid_repository",
        "smb repositories require address \\\\server\\share, or server and share",
    )
    _ensure(
        bool(username) and bool(password),
        422,
        "invalid_repository",
        "A share this server mounts needs username and password: its traffic is encrypted, which needs an account. "
        "Give path for a share mounted by hand",
    )


def _create_managed_smb_repository(
    payload: dict[str, Any], *, name: str, server: str | None, share: str | None, username: str | None, password: str | None
) -> dict[str, Any]:
    from python.srv.services import repository_mounts

    _ensure_mountable_share(server, share, username, password)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    record_id = str(uuid4())
    repository_mounts.mount_arguments(record_id, str(server), str(share), str(username), str(password))
    probe = {"id": record_id, "name": name, "type": "smb", "metadata": {"server": server, "share": share, "username": username, "password": password}}
    session_lock.apply_host_account(_json_clone(probe), payload)
    refuse_unstorable_repository_secrets(probe, None)
    repository_mounts.mount(probe)
    try:
        # The mount point is named by the repository ID, so a location with an ID of its own is mounted again under it
        adopted = repository_catalog.id_to_adopt(
            {**probe, "path": repository_mounts.mount_point(record_id)}, force=bool(payload.get("force"))
        )
        if adopted:
            repository_mounts.unmount(probe)
            record_id = probe["id"] = adopted
            repository_mounts.mount(probe)
        return create_repository_record(
            {**payload, "path": repository_mounts.mount_point(record_id), "server": server, "share": share},
            metadata_flags={repository_mounts.MANAGED_MARK: True},
            record_id=record_id,
        )
    except BaseException:
        try:
            repository_mounts.unmount(probe)
        except ApiError:
            LOGGER.exception("The share mounted for repository %s could not be unmounted after its creation failed", name)
        raise


def create_repository_record(
    payload: dict[str, Any], *, metadata_flags: dict[str, Any] | None = None, record_id: str | None = None
) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    repo_type = str(payload.get("type") or "").strip().lower()
    path = str(payload.get("path") or "").strip() or None
    address = str(payload.get("address") or "").strip() or None
    server = str(payload.get("server") or "").strip() or None
    share = str(payload.get("share") or "").strip() or None
    username = str(payload.get("username") or "").strip() or None
    password = str(payload.get("password") or "") or None
    description = str(payload.get("description") or "").strip() or None
    _ensure(bool(name.strip()), 422, "invalid_repository", "Repository name is required")
    _ensure_ascii_name(name, field="Repository name", code="invalid_repository")
    _validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    _ensure_description_text(_description_value(payload), field="Repository description", code="invalid_repository")
    _ensure(repo_type in REPO_TYPES, 422, "invalid_repository", "Repository type must be one of: local, nfs, smb, s3", repo_type=repo_type)
    s3_config: dict[str, Any] | None = None
    if repo_type == "smb" and address and (not server or not share):
        parsed_server, parsed_share = _split_repository_address(repo_type, address)
        server = server or parsed_server
        share = share or parsed_share
    elif repo_type == "local" and not path and address:
        path = address
    if repo_type == "smb" and not path and record_id is None and not (metadata_flags or {}).get("support_hyperv"):
        return _create_managed_smb_repository(payload, name=name, server=server, share=share, username=username, password=password)
    if is_file_repository({"type": repo_type}):
        _ensure_appliance_folder(repo_type, path or "")
        local_path = Path(path)
        exists, is_dir, access_error = _stat_operator_path(local_path)
        if access_error is not None:
            raise api_error(422, "invalid_repository", f"Path is not accessible: {local_path} ({access_error})", path=path)
        _ensure(exists, 422, "invalid_repository", f"Path does not exist: {local_path}", path=path)
        _ensure(is_dir, 422, "invalid_repository", f"Path is not a directory: {local_path}", path=path)
        _reject_insecure_local_repository_path(local_path, mounted_by_server=bool((metadata_flags or {}).get("managed_mount")))
        if repo_type == "smb":
            _ensure_smb_repository_share(server, share, username, password)
            password = password if username else None
        else:
            _refuse_local_repository_share(server, share)
    elif repo_type == "s3":
        s3_config = _normalize_s3_configuration(payload)
        if description and not s3_config.get("description"):
            s3_config["description"] = description
        _validate_s3_configuration(s3_config)
        path = _build_s3_repository_path(s3_config)
        description = str(s3_config.get("description") or "").strip() or None
    else:
        raw_address = address or path
        if raw_address and (not server or not share):
            parsed_server, parsed_share = _split_repository_address(repo_type, raw_address)
            server = server or parsed_server
            share = share or parsed_share
        _ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        _ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        path = _build_repository_path(repo_type, server, share)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    if repo_type == "s3":
        _refuse_overlapping_s3_repository(s3_config)
    else:
        conflict = _find_overlapping_repository(path)
        if conflict is not None:
            raise api_error(
                409,
                "repository_path_overlaps",
                "Repository path overlaps with an existing repository's storage root",
                conflicting_repository=conflict.get("name"),
                path=path,
            )
    narrowed = narrow_repository_folder({"type": repo_type, "path": path})
    now = utc_now()
    record = {
        "id": record_id or str(uuid4()),
        "name": name,
        "type": repo_type,
        "path": path,
        "status": "available",
        "created_at": now,
        "updated_at": now,
        "metadata": (
            {
                "description": description,
                "last_scan_at": None,
                "s3": {
                    "bucket": s3_config["bucket"],
                    "prefix": s3_config["prefix"],
                    "region": s3_config["region"],
                    "endpoint_url": s3_config["endpoint_url"],
                    "access_key": s3_config["access_key"],
                    "secret_key": s3_config["secret_key"],
                    "profile": s3_config["profile"],
                    "path_style": s3_config["path_style"],
                    "verify_tls": s3_config["verify_tls"],
                    "immutability": s3_config["immutability"],
                    "description": description,
                },
            }
            if repo_type == "s3"
            else {
                "server": server,
                "share": share,
                "username": username,
                "password": password,
                "description": description,
                "address": path,
                "last_scan_at": None,
                **(metadata_flags or {}),
            }
        ),
    }
    session_lock.apply_host_account(record, payload)
    create_bucket = bool(payload.get("create_bucket"))
    bucket_was_missing = (
        repo_type == "s3" and create_bucket and not s3_bucket_is_reachable(s3_config)
    )
    registration_check = _assert_repository_is_usable(record, create_bucket=create_bucket)
    if registration_check is not None:
        record["last_verify"] = registration_check
    if repo_type == "s3" and immutability_is_enabled(s3_config.get("immutability")):
        _assert_immutability_is_usable(s3_config)
    found, found_warnings = repository_catalog.look_before_adding(record, force=bool(payload.get("force")))
    if found and record_id is None:
        # The location keeps the repository ID its sessions were written under
        record["id"] = repository_catalog.adoptable_repository_id(found) or record["id"]
    persist_repository(record)
    found_warnings = [*found_warnings, *repository_catalog.mark_repository(record)]
    created = normalize_repository_record(record)
    if found:
        created["found"] = repository_catalog.found_report(found, record)
    created["warnings"] = [
        *([narrowed] if narrowed else []),
        *created.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
        *found_warnings,
    ]
    if bucket_was_missing:
        created["warnings"] = [
            *created.get("warnings", []),
            f"S3 bucket '{s3_config['bucket']}' did not exist and was created. Object Lock cannot be "
            "turned on after a bucket is created, so this bucket can never hold immutable backups.",
        ]
    if repo_type == "s3":
        created["immutability_effect"] = _immutability_effect_report(
            str(record["id"]),
            previous={"mode": "none", "retention_days": 0},
            current=s3_config.get("immutability"),
        )
    return created


def _reject_storage_location_change_if_repository_has_backups(
    record_id: str, *, original_path: str, new_path: str
) -> None:
    if new_path == original_path:
        return
    repo_points = [point for point in normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
    if repo_points:
        raise api_error(
            409,
            "repository_has_backups",
            "Repository storage location cannot be changed while backup chains still reference it",
            restore_point_count=len(repo_points),
        )


def edit_repository_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    from python.srv.services import repository_mounts
    from python.srv.services.repository_shares import refuse_managed_share_edit

    refuse_managed_share_edit(record, payload)
    repository_mounts.refuse_path_edit(record, payload)
    original_path = str(record.get("path") or "")
    _validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    _ensure_description_text(_description_value(payload), field="Repository description", code="invalid_repository")
    updated = _json_clone(record)
    changed = False
    previous_immutability: dict[str, Any] | None = None
    next_immutability: dict[str, Any] | None = None
    next_s3_config: dict[str, Any] | None = None
    if "name" in payload and payload["name"] is not None:
        new_name = str(payload["name"])
        _ensure(bool(new_name.strip()), 422, "invalid_repository", "Repository name must not be empty")
        _ensure_ascii_name(new_name, field="Repository name", code="invalid_repository")
        for existing_id, existing in catalog_entries(REPOSITORIES):
            if existing_id == record_id:
                continue
            if str(existing.get("name") or "").lower() == new_name.lower():
                raise api_error(409, "repository_name_exists", "Repository name already exists", name=new_name)
        updated["name"] = new_name
        changed = True
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    repo_type = str(updated.get("type") or "")
    if is_file_repository(updated):
        local_path = None
        if "path" in payload and payload["path"] is not None:
            local_path = str(payload["path"]).strip()
        elif repo_type == "local" and "address" in payload and payload["address"] is not None:
            local_path = str(payload["address"]).strip()
        if local_path is not None:
            updated["path"] = local_path
            changed = True
        _ensure_appliance_folder(repo_type, str(updated.get("path") or "").strip())
        if local_path is not None and local_path != original_path:
            _reject_insecure_local_repository_path(Path(local_path))
        if repo_type == "smb":
            if payload.get("address") is not None and payload.get("server") is None and payload.get("share") is None:
                metadata["server"], metadata["share"] = _split_repository_address(repo_type, str(payload["address"]))
                changed = True
            for field_name in ("server", "share"):
                if field_name in payload and payload[field_name] is not None:
                    metadata[field_name] = str(payload[field_name]).strip() or None
                    changed = True
            _ensure_smb_repository_share(
                metadata.get("server"),
                metadata.get("share"),
                payload["username"] if payload.get("username") is not None else metadata.get("username"),
                payload.get("password"),
                previous_username=metadata.get("username"),
                stored_password=metadata.get("password") if payload.get("password") is None else None,
            )
        else:
            _refuse_local_repository_share(payload.get("server"), payload.get("share"))
    elif repo_type == "s3":
        current_s3 = extract_s3_config(updated)
        next_s3 = _normalize_s3_configuration(payload, existing=current_s3)
        _validate_s3_configuration(next_s3, previous=current_s3)
        previous_immutability = normalize_immutability_config(current_s3.get("immutability"))
        next_immutability = normalize_immutability_config(next_s3.get("immutability"))
        next_s3_config = next_s3
        description = str(next_s3.get("description") or "").strip() or None
        next_metadata = dict(metadata)
        next_metadata["description"] = description
        next_metadata["s3"] = {
            "bucket": next_s3.get("bucket"),
            "prefix": next_s3.get("prefix"),
            "region": next_s3.get("region"),
            "endpoint_url": next_s3.get("endpoint_url"),
            "access_key": next_s3.get("access_key"),
            "secret_key": next_s3.get("secret_key"),
            "profile": next_s3.get("profile"),
            "path_style": next_s3.get("path_style"),
            "verify_tls": next_s3.get("verify_tls"),
            "immutability": normalize_immutability_config(next_s3.get("immutability")),
            "description": description,
        }
        next_path = _build_s3_repository_path(next_s3)
        _reject_storage_location_change_if_repository_has_backups(
            record_id, original_path=original_path, new_path=next_path
        )
        if _s3_storage_key(next_s3) != _s3_storage_key(current_s3):
            _refuse_overlapping_s3_repository(next_s3, exclude_id=record_id)
        comparable_metadata = dict(metadata)
        if isinstance(comparable_metadata.get("s3"), dict):
            comparable_s3 = dict(comparable_metadata["s3"])
            comparable_s3["immutability"] = normalize_immutability_config(comparable_s3.get("immutability"))
            comparable_metadata["s3"] = comparable_s3
        if next_path != updated.get("path") or next_metadata != comparable_metadata or _s3_edit_given(payload):
            changed = True
        updated["path"] = next_path
        updated["metadata"] = next_metadata
    else:
        parsed_address = None
        if "address" in payload and payload["address"] is not None:
            parsed_address = str(payload["address"]).strip()
        elif "path" in payload and payload["path"] is not None and "server" not in payload and "share" not in payload:
            parsed_address = str(payload["path"]).strip()
        if parsed_address is not None:
            metadata["server"], metadata["share"] = _split_repository_address(repo_type, parsed_address)
            changed = True
        if "server" in payload and payload["server"] is not None:
            metadata["server"] = str(payload["server"]).strip()
            changed = True
        if "share" in payload and payload["share"] is not None:
            metadata["share"] = str(payload["share"]).strip()
            changed = True
        server = str(metadata.get("server") or "").strip()
        share = str(metadata.get("share") or "").strip()
        _ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        _ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        updated["path"] = _build_repository_path(repo_type, server, share)
    for field_name in ("username", "password", "description"):
        if repo_type == "s3":
            continue
        if field_name in payload and payload[field_name] is not None:
            value = str(payload[field_name]).strip() if field_name != "password" else str(payload[field_name])
            metadata[field_name] = value or None
            changed = True
    if repo_type == "smb" and not metadata.get("username"):
        # A share mounted by hand without an account serves vSphere jobs only,
        # so a password left behind would only be a secret kept for nothing.
        metadata["password"] = None
    if repo_type != "s3":
        metadata["address"] = updated.get("path")
        updated["metadata"] = metadata
        new_path = str(updated.get("path") or "")

        if new_path != original_path:
            _reject_storage_location_change_if_repository_has_backups(
                record_id, original_path=original_path, new_path=new_path
            )
            conflict = _find_overlapping_repository(new_path, exclude_id=record_id)
            if conflict is not None:
                raise api_error(
                    409,
                    "repository_path_overlaps",
                    "Repository path overlaps with an existing repository's storage root",
                    conflicting_repository=conflict.get("name"),
                    path=updated.get("path"),
                )
    if session_lock.apply_host_account(updated, payload):
        changed = True
    _ensure(changed, 422, "invalid_repository", "repo edit requires at least one editable option")
    refuse_unstorable_repository_secrets(updated, record)
    repository_mounts.apply_change(record, updated)
    try:
        narrowed = narrow_repository_folder(updated) if str(updated.get("path") or "") != original_path else None
        registration_check = None
        if _repository_connection_identity(updated) != _repository_connection_identity(record):
            registration_check = _assert_repository_is_usable(
                updated, create_bucket=bool(payload.get("create_bucket"))
            )
            if registration_check is not None:
                updated["last_verify"] = registration_check
        if next_s3_config is not None and immutability_is_enabled(next_immutability):
            mode_changed = previous_immutability.get("mode") != next_immutability.get("mode")
            connection_changed = registration_check is not None
            # Only when the answer can have changed. The bucket probe reads the
            # bucket's own Object Lock configuration -- whether it has one, how
            # strong it is, what its default rule says -- and none of that depends
            # on the retention period this repository asks for. Re-reading the
            # bucket to change "lock for 1 day" into "lock for 5 days" put a
            # round trip to the object store (and its timeouts) in front of an edit
            # that only rewrites one integer in the catalog. Turning the lock on,
            # changing its mode or repointing the repository still probe, and
            # "Validate" re-runs the whole thing on demand.
            if mode_changed or connection_changed:
                _assert_immutability_is_usable(
                    next_s3_config,
                    write_probe=mode_changed or connection_changed,
                )
        updated["updated_at"] = utc_now()
        persist_repository(updated)
    except BaseException:
        repository_mounts.revert_change(record, updated)
        raise
    account_changed = session_lock.lock_account(updated) != session_lock.lock_account(record)
    if account_changed:
        session_lock.forget_locks(record_id)
    if session_lock.in_lock_mode(updated) and account_changed:
        # The sessions the repository holds already are locked in the background, as later failed locks are.
        session_lock.request_lock_pass()
    edited = normalize_repository_record(updated)
    edited["warnings"] = [
        *([narrowed] if narrowed else []),
        *edited.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
    ]
    if next_immutability is not None:
        edited["immutability_effect"] = _immutability_effect_report(
            record_id, previous=previous_immutability or {}, current=next_immutability
        )
    return edited


def _repository_storage_location_mismatch(repository: dict[str, Any]) -> str | None:
    repository_id = str(repository.get("id") or "")
    current_root_raw = str(repository.get("path") or "").strip()
    if not current_root_raw:
        return None
    current_root = Path(current_root_raw).resolve()
    mismatched: set[str] = set()
    for point in _repository_latest_points(repository_id):
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        for disk in artifact.get("disks", []):
            if not isinstance(disk, dict):
                continue
            abr_path = str(disk.get("abr_path") or "").strip()
            if not abr_path or not Path(abr_path).is_absolute():
                continue
            resolved = Path(abr_path).resolve()
            if resolved != current_root and current_root not in resolved.parents:
                mismatched.add(str(resolved))
    if not mismatched:
        return None
    example = min(mismatched)
    return (
        f"Repository path {current_root} does not match the location recorded for its existing "
        f"backups (e.g. {example}) -- it may have been repointed without moving the data"
    )


def _verify_local_repository(
    repository: dict[str, Any], *, whole_chains: bool = False, check_backups: bool = True, samba: bool = False
) -> dict[str, Any]:
    path = Path(str(repository.get("path") or ""))
    checks: list[dict[str, Any]] = []
    exists, is_dir, access_error = _stat_operator_path(path)
    if access_error is not None:
        return {"status": "error", "checks": [{"name": "exists", "status": "failed"}], "message": f"Path is not accessible: {path} ({access_error})"}
    if not exists:
        return {"status": "error", "checks": [{"name": "exists", "status": "failed"}], "message": f"Path does not exist: {path}"}
    checks.append({"name": "exists", "status": "ok"})
    if not is_dir:
        return {"status": "error", "checks": [*checks, {"name": "is_directory", "status": "failed"}], "message": f"Path is not a directory: {path}"}
    checks.append({"name": "is_directory", "status": "ok"})
    readable = os.access(path, os.R_OK)
    writable = os.access(path, os.W_OK)
    checks.append({"name": "readable", "status": "ok" if readable else "failed"})
    checks.append({"name": "writable", "status": "ok" if writable else "failed"})
    if not readable or not writable:
        return {"status": "error", "checks": checks, "message": f"Path is not readable and writable: {path}"}
    permissions = _local_path_permissions(path)
    permission_warnings = _local_repository_permission_warnings(path, permissions)
    mounted_by_server = bool((repository.get("metadata") or {}).get("managed_mount"))
    mode_problem = (None if mounted_by_server else _share_folder_mode_problem(path)) or _backup_folder_mode_problem(repository, path)
    checks.append(
        {
            "name": "permissions",
            "status": "failed" if mode_problem else "warning" if permission_warnings else "ok",
            "message": mode_problem
            or " ".join(permission_warnings)
            or (
                f"mode {permissions['mode']} {permissions['owner']}:{permissions['group']}"
                if permissions
                else "Path mode could not be read"
            ),
        }
    )
    try:
        with NamedTemporaryFile(dir=path, prefix=".abr-probe-", delete=True) as handle:
            handle.write(b"abr probe\n")
            handle.flush()
        checks.append({"name": "filesystem_probe", "status": "ok"})
    except OSError as exc:
        checks.append({"name": "filesystem_probe", "status": "failed", "message": str(exc)})
        return {"status": "error", "checks": checks, "message": f"Filesystem probe failed: {exc}"}
    share_check = share_mount_check(repository, samba=True) if samba else share_mount_check(repository)
    if share_check is not None:
        checks.append(share_check)
        if share_check["status"] == "failed":
            return {"status": "error", "checks": checks, "message": share_check["message"]}
        if share_check["status"] == "warning":
            permission_warnings = [*permission_warnings, share_check["message"]]

    location_mismatch = _repository_storage_location_mismatch(repository)
    checks.append(
        {
            "name": "storage_location_consistency",
            "status": "failed" if location_mismatch else "ok",
            **({"message": location_mismatch} if location_mismatch else {}),
        }
    )
    if location_mismatch:
        return {"status": "error", "checks": checks, "message": location_mismatch}

    if check_backups:
        backup_health = _verify_repository_backup_health(str(repository.get("id") or ""), whole_chains=whole_chains)
        checks.append(
            {
                "name": "block_consistency",
                "status": backup_health["status"],
                "message": backup_health["message"],
                **({"errors": backup_health["errors"]} if backup_health["errors"] else {}),
            }
        )
        if backup_health["status"] == "failed" and not mode_problem:
            return {"status": "error", "checks": checks, "message": f"Backup integrity check failed: {backup_health['message']}"}

    if mode_problem:
        return {"status": "error", "checks": checks, "message": mode_problem}
    message = "Repository is available"
    if permission_warnings:
        message = f"{message}. Warning: {' '.join(permission_warnings)}"
    return {"status": "success", "checks": checks, "message": message}


def _verify_remote_repository(repository: dict[str, Any]) -> dict[str, Any]:
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    server = str(metadata.get("server") or "").strip()
    share = str(metadata.get("share") or "").strip()
    checks = []
    path = str(repository.get("path") or "")
    if not NFS_PATTERN.fullmatch(path):
        return {"status": "error", "checks": [{"name": "format", "status": "failed"}], "message": "NFS repositories must use host:/export/path"}
    checks.append({"name": "format", "status": "ok"})
    _ensure(bool(server and share), 422, "invalid_repository", "Remote repository metadata is incomplete", repository_id=repository.get("id"))
    try:
        socket.getaddrinfo(server, None)
        checks.append({"name": "dns", "status": "ok"})
    except OSError as exc:
        checks.append({"name": "dns", "status": "failed", "message": str(exc)})
        return {"status": "error", "checks": checks, "message": f"Unable to resolve repository host: {server}"}
    checks.append({"name": "block_consistency", "status": "skipped", "message": "Remote block consistency is not available in mock mode"})
    return {"status": "success", "checks": checks, "message": "Repository address and connectivity checks passed"}


def _s3_format_checks(config: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    checks: list[dict[str, Any]] = []
    bucket = str(config.get("bucket") or "").strip()
    region = str(config.get("region") or "").strip()
    endpoint_url = str(config.get("endpoint_url") or "").strip()

    if not bucket:
        return [{"name": "bucket", "status": "failed"}], "S3 bucket is missing"

    if not region:
        checks.append({"name": "region", "status": "failed"})
        return checks, "S3 region is missing"

    if endpoint_url:
        parsed = urlparse(endpoint_url)
        if not (parsed.scheme in {"http", "https"} and parsed.netloc):
            checks.append({"name": "endpoint_url", "status": "failed"})
            return checks, "S3 endpoint URL is invalid"
        checks.append({"name": "endpoint_url", "status": "ok", "message": endpoint_url})

        unreachable = s3_endpoint_connect_error(endpoint_url)
        if unreachable is not None:
            checks.append({"name": "endpoint_reachable", "status": "failed", "message": unreachable})
            return checks, f"S3 endpoint is not reachable: {unreachable}"
        checks.append({"name": "endpoint_reachable", "status": "ok", "message": endpoint_url})

    return checks, None


def s3_bucket_is_reachable(config: dict[str, Any]) -> bool:
    return s3_bucket_open_error(config) is None


def s3_bucket_open_error(config: dict[str, Any]) -> str | None:
    try:
        read_storage_folder_info(
            {"type": "s3", "s3": config},
            str(config.get("prefix") or "").strip(),
            timeout=_s3_probe_timeout(),
        )
    except StorageToolError as exc:
        return str(exc)
    return None


def s3_accepted_checks(config: dict[str, Any]) -> list[dict[str, Any]]:
    bucket = str(config.get("bucket") or "").strip()
    region = str(config.get("region") or "").strip()
    return [
        {"name": "bucket", "status": "ok", "message": f"S3 bucket '{bucket}' opened"},
        {"name": "region", "status": "ok", "message": f"Region '{region}' accepted by the S3 server"},
    ]


def _s3_connectivity_checks(
    config: dict[str, Any], *, create_bucket: bool = False
) -> tuple[list[dict[str, Any]], str | None]:
    checks, error = _s3_format_checks(config)
    if error is not None:
        return checks, error
    prefix = str(config.get("prefix") or "").strip()

    if not create_bucket:
        open_error = s3_bucket_open_error(config)
        if open_error is not None:
            failure = describe_s3_failure(config, open_error)
            checks.append(failure.as_check())
            return checks, failure.message

    try:
        probe_repository_access(
            {"type": "s3", "s3": config},
            abr_path=prefix,
            backup_name=f"repo-probe-{uuid4().hex[:12]}",
            timeout=_s3_probe_timeout(),
            create_folder=create_bucket,
        )
    except StorageToolError as exc:
        failure = describe_probe_failure(config, exc)
        checks.append(failure.as_check())
        return checks, failure.message

    checks.extend(s3_accepted_checks(config))
    checks.append({"name": "connectivity", "status": "ok", "message": "Bucket/prefix access validated through native storage tool"})
    return checks, None


def _verify_s3_repository(repository: dict[str, Any], *, whole_chains: bool = False) -> dict[str, Any]:
    config = extract_s3_config(repository)
    checks, error = _s3_connectivity_checks(config)
    if error is not None and checks and checks[-1].get("name") == "bucket_exists":
        error = (
            f"S3 bucket '{config.get('bucket')}' of this repository is not on "
            f"{config.get('endpoint_url') or 'AWS S3'} any more: it was deleted, or the repository's endpoint or "
            "account now leads elsewhere. Nothing was created; its backups are not reachable until the bucket is back"
        )
        checks[-1] = {**checks[-1], "message": error}
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}

    immutability = normalize_immutability_config(config.get("immutability"))
    if immutability_is_enabled(immutability):
        immutability_checks, immutability_error = _s3_immutability_checks(
            config,
            mode=immutability["mode"],
            retention_days=immutability["retention_days"],
            write_probe=False,
        )
        passed = {check.get("name") for check in checks if check.get("status") == "ok"}
        checks.extend(
            check for check in immutability_checks if check.get("status") != "ok" or check.get("name") not in passed
        )
        if immutability_error is not None:
            return {"status": "error", "checks": checks, "message": immutability_error}
    else:
        checks.append(
            {
                "name": "immutability",
                "status": "skipped",
                "message": "Repository immutability is disabled; backups are written without Object Lock retention",
            }
        )

    backup_health = _verify_repository_backup_health(str(repository.get("id") or ""), whole_chains=whole_chains)
    checks.append(
        {
            "name": "block_consistency",
            "status": backup_health["status"],
            "message": backup_health["message"],
            **({"errors": backup_health["errors"]} if backup_health["errors"] else {}),
        }
    )
    if backup_health["status"] == "failed":
        return {"status": "error", "checks": checks, "message": f"Backup integrity check failed: {backup_health['message']}"}

    return {
        "status": "success",
        "checks": checks,
        "message": f"S3 repository is available; immutability: {_immutability_summary(immutability)}",
    }


def _s3_probe_timeout() -> int:
    return env_int("ALTASTOR_S3_PROBE_TIMEOUT_SECONDS")


def _s3_immutability_info_timeout() -> int:
    return env_int("ALTASTOR_S3_IMMUTABILITY_INFO_TIMEOUT_SECONDS")


def _s3_immutability_probe_timeout() -> int:
    return env_int("ALTASTOR_S3_IMMUTABILITY_PROBE_TIMEOUT_SECONDS")


def repository_actual_retention_days(job: dict[str, Any] | None, immutability: dict[str, Any]) -> int:
    return object_lock_actual_retention_days(
        job, immutability, block_generation_days=s3_block_generation_days()
    )


OBJECT_LOCK_CHECK_MARGIN_SECONDS = 300
OBJECT_LOCK_UNAVAILABLE_HINT = (
    "Either this storage does not implement Object Lock at all, or the bucket was created without it - "
    "Object Lock can only be turned on when a bucket is created, never afterwards - or the credentials "
    "are not allowed to read the bucket's Object Lock configuration."
)


def _s3_object_lock_snapshot(config: dict[str, Any]) -> dict[str, Any]:
    folder = read_storage_folder_info(
        {"type": "s3", "s3": config},
        normalize_s3_prefix(config.get("prefix")),
        timeout=_s3_immutability_info_timeout(),
    )
    return {
        "supported_mode": normalize_immutability_mode(folder.get("immutability_supported")),
        "default_mode": normalize_immutability_mode(folder.get("immutability")),
        "default_retention_days": int(folder.get("retention_days") or 0),
    }


def _bucket_default_rule_text(default_mode: str, default_days: int) -> str:
    if default_mode == "none" or default_days <= 0:
        return "the bucket has no default retention rule"
    return f"the bucket default retention rule is {default_mode} for {default_days} day(s)"


def _s3_immutability_checks(
    config: dict[str, Any],
    *,
    mode: str,
    retention_days: int,
    write_probe: bool = True,
) -> tuple[list[dict[str, Any]], str | None]:
    checks: list[dict[str, Any]] = []
    bucket = str(config.get("bucket") or "").strip()
    mode = normalize_immutability_mode(mode)
    retention_days = int(retention_days or 0)

    try:
        snapshot = _s3_object_lock_snapshot(config)
    except StorageToolError as exc:
        failure = describe_s3_failure(config, exc)
        if failure.check != CONNECTIVITY:
            checks.append(failure.as_check())
            return checks, failure.message
        detail = condense_disk_tool_message(exc)
        checks.append({"name": "object_lock", "status": "failed", "message": detail})
        return checks, f"Could not read the Object Lock configuration of S3 bucket '{bucket}': {detail}"
    checks.extend(s3_accepted_checks(config))

    supported_mode = snapshot["supported_mode"]
    default_mode = snapshot["default_mode"]
    default_days = snapshot["default_retention_days"]
    default_rule = _bucket_default_rule_text(default_mode, default_days)

    if immutability_rank(supported_mode) <= 0:
        checks.append(
            {
                "name": "object_lock",
                "status": "failed",
                "message": f"S3 bucket '{bucket}' reports no Object Lock configuration. {OBJECT_LOCK_UNAVAILABLE_HINT}",
            }
        )
        return checks, f"S3 bucket '{bucket}' does not support Object Lock, so it cannot hold immutable backups"
    checks.append(
        {
            "name": "object_lock",
            "status": "ok",
            "message": f"Object Lock is enabled, up to '{supported_mode}' mode; {default_rule}",
        }
    )
    versioning_check = {
        "name": "versioning",
        "status": "skipped",
        "message": (
            "Not read directly: the storage tool does not report a bucket's versioning state. Object Lock needs a "
            "versioned bucket and S3 does not allow versioning to be suspended while Object Lock is on, so "
            "versioning is implied here rather than checked. The write probe confirms it by behaviour."
        ),
    }
    checks.append(versioning_check)

    if mode == "none":
        checks.append(
            {
                "name": "immutability_mode",
                "status": "skipped",
                "message": "Repository immutability is disabled; the bucket would support it if it is enabled",
            }
        )
        return checks, None

    if immutability_rank(supported_mode) < immutability_rank(mode):
        checks.append(
            {
                "name": "immutability_mode",
                "status": "failed",
                "message": f"S3 bucket '{bucket}' supports at most '{supported_mode}' immutability, but '{mode}' was requested",
            }
        )
        return checks, f"S3 bucket '{bucket}' does not support {mode} immutability"

    if immutability_rank(default_mode) > immutability_rank(mode):
        checks.append(
            {
                "name": "immutability_mode",
                "status": "failed",
                "message": (
                    f"S3 bucket '{bucket}' applies {default_mode} immutability to new objects through its default "
                    f"retention rule, which is stronger than the requested {mode}. Request {default_mode} instead, "
                    "or relax the bucket's default retention rule."
                ),
            }
        )
        return checks, f"S3 bucket '{bucket}' applies {default_mode} immutability, stronger than the requested {mode}"
    checks.append({"name": "immutability_mode", "status": "ok", "message": f"{mode} is available on this bucket"})

    if default_days > retention_days:
        checks.append(
            {
                "name": "retention_period",
                "status": "failed",
                "message": (
                    f"S3 bucket '{bucket}' retains new objects for {default_days} day(s) through its default retention "
                    f"rule, longer than the requested {retention_days} day(s). Set the repository retention to at least "
                    f"{default_days} day(s), or relax the bucket's default retention rule."
                ),
            }
        )
        return checks, (
            f"S3 bucket '{bucket}' retains new objects for {default_days} day(s), "
            f"longer than the requested {retention_days} day(s)"
        )
    checks.append(
        {
            "name": "retention_period",
            "status": "ok",
            "message": f"{retention_days} day(s) requested; {default_rule}",
        }
    )

    if not write_probe:
        return checks, None

    try:
        probe = probe_repository_immutability(
            {"type": "s3", "s3": config},
            prefix=config.get("prefix"),
            mode=mode,
            retention_days=max(default_days, 1),
            timeout=_s3_immutability_probe_timeout(),
        )
    except StorageToolError as exc:
        detail = condense_disk_tool_message(exc)
        checks.append({"name": "write_retention", "status": "failed", "message": detail})
        return checks, f"S3 bucket '{bucket}' rejected a test backup written under {mode} Object Lock: {detail}"
    checks.append(
        {
            "name": "write_retention",
            "status": "ok",
            "message": f"A test backup was written under {mode} Object Lock retention",
        }
    )

    if immutability_rank(probe["mode"]) < immutability_rank(mode):
        checks.append(
            {
                "name": "retention_readback",
                "status": "failed",
                "message": (
                    f"The test backup reads back as '{probe['mode']}' retention instead of the requested '{mode}'"
                ),
            }
        )
        return checks, f"S3 bucket '{bucket}' did not apply the requested {mode} Object Lock retention"
    checks.append(
        {
            "name": "retention_readback",
            "status": "ok",
            "message": f"Stored retention reads back as {probe['mode']} for {probe['retention_days']} day(s)",
        }
    )

    if not probe["delete_rejected"]:
        checks.append(
            {
                "name": "worm_enforcement",
                "status": "failed",
                "message": "The locked test backup could be deleted, so Object Lock is not enforced on this bucket",
            }
        )
        return checks, f"S3 bucket '{bucket}' did not enforce Object Lock on a locked test backup"
    checks.append(
        {
            "name": "worm_enforcement",
            "status": "ok",
            "message": f"Deleting the locked test backup was refused by the storage: {probe['delete_error']}",
        }
    )
    versioning_check["status"] = "ok"
    versioning_check["message"] = (
        "Confirmed by behaviour: the storage refused to delete the locked test backup, which only a versioned "
        "bucket enforcing Object Lock can do"
    )
    return checks, None


def _immutability_summary(immutability: dict[str, Any]) -> str:
    if not immutability_is_enabled(immutability):
        return "disabled, backups stay deletable"
    return f"{immutability['mode']} for {immutability['retention_days']} day(s)"


def validate_s3_immutability_config(config: dict[str, Any], *, write_probe: bool = True) -> dict[str, Any]:
    """Check a bucket can hold backups under the configured Object Lock, and
    log the outcome: every repository add, edit and verify comes through here."""
    result = _validate_s3_immutability_config(config, write_probe=write_probe)
    immutability = normalize_immutability_config(config.get("immutability"))
    LOGGER.log(
        logging.INFO if result.get("status") == "success" else logging.WARNING,
        "Object Lock validation of S3 bucket %s (endpoint %s, %s, write probe %s): %s - %s",
        config.get("bucket"),
        config.get("endpoint_url") or "AWS",
        _immutability_summary(immutability) if immutability_is_enabled(immutability) else "immutability off",
        "on" if write_probe else "off",
        result.get("status"),
        result.get("message"),
    )
    return result


def _validate_s3_immutability_config(config: dict[str, Any], *, write_probe: bool = True) -> dict[str, Any]:
    checks, error = _s3_format_checks(config)
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}

    immutability = normalize_immutability_config(config.get("immutability"))
    immutability_checks, error = _s3_immutability_checks(
        config,
        mode=immutability["mode"],
        retention_days=immutability["retention_days"],
        write_probe=write_probe,
    )
    checks.extend(immutability_checks)
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}
    if not immutability_is_enabled(immutability):
        return {
            "status": "success",
            "checks": checks,
            "message": "S3 bucket supports immutable backups; repository immutability is currently disabled",
        }
    return {
        "status": "success",
        "checks": checks,
        "message": f"S3 repository is validated for immutable backups: {_immutability_summary(immutability)}",
    }


def _immutability_job_retention_warnings(repository_id: str, immutability: dict[str, Any]) -> list[str]:
    if not immutability_is_enabled(immutability):
        return []
    configured_days = int(immutability["retention_days"])
    scope = normalize_immutability_retention_scope(immutability.get("retention_scope"))
    warnings: list[str] = []
    for job in normalized_job_records():
        if str(job.get("repo_id") or "") != repository_id:
            continue
        job_days = int(job.get("retention_days") or 0)
        if job_days <= 0:
            continue
        lock_days = repository_actual_retention_days(job, immutability)
        if configured_days > job_days:
            warnings.append(
                f"Job '{job.get('name')}' keeps restore points for {job_days} day(s), but its backups stay locked for "
                f"{lock_days} day(s); the storage is paid for the whole lock, so keep the immutability period at or "
                "below the job retention unless the lock is what you are after."
            )
        elif scope == "minimum_only" and lock_days < job_days:
            warnings.append(
                f"Job '{job.get('name')}' keeps restore points for {job_days} day(s), but they are locked for only "
                f"{lock_days} day(s); from day {lock_days} to day {job_days} its backups are still needed but can be "
                "deleted. Switch this repository to job_retention scope, or raise the immutability period."
            )
    return warnings


def _immutability_effect_report(
    repository_id: str,
    *,
    previous: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    previous = normalize_immutability_config(previous)
    current = normalize_immutability_config(current)
    existing_points = len(
        [point for point in normalized_backup_points() if str(point.get("repository_id") or "") == repository_id]
    )

    effect: list[str] = []
    limitations: list[str] = []

    if immutability_is_enabled(current):
        if normalize_immutability_retention_scope(current.get("retention_scope")) == "job_retention":
            effect.append(
                f"Backups created from now on are written under {current['mode']} Object Lock retention. Every backup "
                "of one chain is held to the same date: its job's next full backup, plus the longer of that job's "
                f"retention and {current['retention_days']} day(s)."
            )
        else:
            effect.append(
                f"Backups created from now on are written under {current['mode']} Object Lock retention for "
                f"{current['retention_days']} day(s), counted from each backup's own creation time."
            )
    else:
        effect.append("Immutability is disabled: new backups are written without Object Lock retention and stay deletable.")

    if existing_points:
        limitations.append(
            f"{existing_points} restore point(s) are already stored in this repository. Changing this setting does "
            "not touch them; run 'repo apply-immutability' to put them under the current one."
        )
        if immutability_is_enabled(previous):
            limitations.append(
                f"Each keeps the {previous['mode']} retention it was written under, counted from its own creation "
                "and derived from the settings in force at the time. The resulting date is recorded on the restore "
                "point, and the storage holds the authoritative copy."
            )
        else:
            limitations.append(
                "They were written without Object Lock, so they stay deletable and are not protected by this configuration."
            )

    weaker_mode = immutability_rank(current["mode"]) < immutability_rank(previous["mode"])
    shorter_period = (
        immutability_is_enabled(current)
        and immutability_is_enabled(previous)
        and current["retention_days"] < previous["retention_days"]
    )
    if weaker_mode or shorter_period:
        limitations.append(
            "Object Lock retention that is already written can never be shortened or removed, so relaxing immutability "
            "only affects backups created from now on."
        )

    return {
        "previous": previous,
        "current": current,
        "changed": previous != current,
        "existing_restore_points": existing_points,
        "existing_data_protected": False,
        "effect": effect,
        "limitations": limitations,
        "warnings": _immutability_job_retention_warnings(repository_id, current),
    }


def _assert_repository_supports_immutability(repository: dict[str, Any]) -> None:
    _ensure(
        str(repository.get("type") or "").strip().lower() == "s3",
        422,
        "invalid_repository",
        "Immutability is only available for s3 repositories",
        repository_id=repository.get("id"),
        repository_type=repository.get("type"),
    )


def _assert_immutability_is_usable(config: dict[str, Any], *, write_probe: bool = True) -> None:
    result = validate_s3_immutability_config(config, write_probe=write_probe)
    if result.get("status") == "success":
        return
    access_failed = any(
        check.get("status") == "failed" and check.get("name") in ACCESS_CHECKS for check in result.get("checks") or []
    )
    raise api_error(
        422,
        "repository_validation_failed" if access_failed else "repository_immutability_unsupported",
        str(result.get("message") or "S3 repository cannot be configured for immutable backups"),
        checks=result.get("checks") or [],
    )


def _restore_point_abr_targets(point: dict[str, Any]) -> list[tuple[str, str]]:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    targets: list[tuple[str, str]] = []
    manifest_paths: set[str] = set()
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        abr_path = str(disk.get("abr_path") or "").strip()
        backup_name = str(disk.get("abr_backup_name") or "").strip()
        if not abr_path or not backup_name:
            continue
        targets.append((abr_path, backup_name))
        manifest_paths.add(abr_path)
    targets.extend((abr_path, "manifest") for abr_path in sorted(manifest_paths))
    return targets


def _lock_end_held(asked: str, results: list[dict[str, Any] | None]) -> str:
    floor = _parse_dt(asked)
    ends = [
        max(_parse_dt(result["held_until"]), floor) if isinstance(result, dict) and result.get("relocked") else floor
        for result in results
    ]
    return min(ends or [floor]).isoformat()


def extend_segment_object_lock(segment_id: str, *, expires_at: str, skip_point_ids: set[str] | None = None) -> dict[str, Any]:
    target = _parse_dt(expires_at)
    remaining_days = max(int(-(-(target - _now_utc()).total_seconds() // 86400)), 1)
    skip = skip_point_ids or set()
    extended: list[str] = []
    failures: list[dict[str, Any]] = []

    for point in normalized_backup_points():
        if str(point.get("segment_id") or "") != segment_id or str(point.get("id") or "") in skip:
            continue
        if point.get("status") in POINTS_LEAVING:
            continue
        repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
        if not isinstance(repository, dict) or not is_s3_repository(repository):
            continue
        config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
        if not immutability_is_enabled(config):
            continue
        stored_expiry = str(point.get("immutability_expires_at") or "").strip()
        if stored_expiry and _parse_dt(stored_expiry) >= target:
            continue
        point_failed = False
        results: list[dict[str, Any] | None] = []
        for abr_path, backup_name in _restore_point_abr_targets(point):
            try:
                results.append(
                    apply_repository_immutability(
                        repository,
                        abr_path,
                        backup_name,
                        retention_days=remaining_days,
                        retention_till=chain_retention_till(repository, expires_at),
                        timeout=_s3_immutability_probe_timeout(),
                    )
                )
            except StorageToolError as exc:
                point_failed = True
                failures.append(
                    {
                        "restore_point_id": str(point.get("id") or ""),
                        "backup_name": backup_name,
                        "message": condense_disk_tool_message(exc),
                    }
                )
        if point_failed:
            continue
        targets = _restore_point_abr_targets(point)
        data_absent = any(
            isinstance(result, dict) and result.get("metadata_only") and name != MANIFEST_BACKUP_NAME
            for result, (_path, name) in zip(results, targets)
        )
        if str(point.get("id") or "") == segment_id or point.get("full_backup") or data_absent:
            shortfall = _object_lock_shortfall(repository, targets, target)
            if shortfall is not None:
                failures.append({"restore_point_id": str(point.get("id") or ""), **shortfall})
                continue
        stored = BACKUPS.get(str(point.get("id") or ""))
        if isinstance(stored, dict):
            stored = dict(stored)
            stored["immutability_expires_at"] = _lock_end_held(expires_at, results)
            persist_backup(stored)
        extended.append(str(point.get("id") or ""))

    return {"extended_restore_points": extended, "failures": failures, "retention_days": remaining_days}


def _object_lock_shortfall(repository: dict[str, Any], targets: list[tuple[str, str]], target: datetime) -> dict[str, Any] | None:
    for abr_path, backup_name in targets:
        if backup_name == MANIFEST_BACKUP_NAME:
            continue
        span = (target - _now_utc()).total_seconds() - OBJECT_LOCK_CHECK_MARGIN_SECONDS
        needed = max(int(-(-span // 86400)), 1)
        try:
            info = read_storage_backup_info(repository, abr_path, backup_name, timeout=_s3_immutability_probe_timeout())
        except StorageToolError as exc:
            return {
                "backup_name": backup_name,
                "message": f"its Object Lock could not be read back after the extension: {condense_disk_tool_message(exc)}",
            }
        locked = isinstance(info, dict) and normalize_immutability_mode(info.get("immutability")) != "none"
        held = int(info.get("retention_days") or 0) if locked else 0
        if held < needed:
            return {
                "backup_name": backup_name,
                "message": (
                    f"the storage still holds it for only {held} more day(s), not the {needed} the newer backups on it need"
                    if held
                    else "the storage does not hold it under Object Lock any more"
                ),
            }
    return None


def _applied_period_text(applied_days: set[int], config: dict[str, Any]) -> str:
    configured = int(config.get("retention_days") or 0)
    if not applied_days:
        return f"for {configured} day(s)"
    low, high = min(applied_days), max(applied_days)
    span = f"{low} day(s)" if low == high else f"{low}-{high} day(s)"
    return f"for {span} (its full-backup cycle plus the longer of the job retention and the {configured} configured)"


def _apply_immutability_to_existing_backups(record_id: str) -> dict[str, Any]:
    repository = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    _assert_repository_supports_immutability(repository)
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    _ensure(
        immutability_is_enabled(config),
        422,
        "invalid_repository",
        "Repository immutability is disabled; enable it before applying it to stored backups",
        repository_id=record_id,
    )

    points = [
        point
        for point in normalized_backup_points()
        if str(point.get("repository_id") or "") == record_id and point.get("status") not in POINTS_LEAVING
    ]
    updated: list[str] = []
    failures: list[dict[str, Any]] = []
    applied_days: set[int] = set()
    attempted_days: set[int] = set()
    started_at = _now_utc()
    holds_chain_dates = config["retention_scope"] == "job_retention" and disk_tool_supports_retention_till()
    chain_dates: dict[str, datetime | None] = {}
    for point in points:
        point_failed = False
        job_id = str(point.get("job_id") or "")
        job = JOBS.get(job_id)
        actual_days = repository_actual_retention_days(job if isinstance(job, dict) else None, config)
        attempted_days.add(actual_days)
        if holds_chain_dates and job_id not in chain_dates:
            chain_dates[job_id] = object_lock_expiry(
                job if isinstance(job, dict) else None,
                config,
                block_generation_days=s3_block_generation_days(),
                now=started_at,
            )
        chain_date = chain_dates.get(job_id)
        stored_expiry = str(point.get("immutability_expires_at") or "").strip()
        if chain_date and stored_expiry and _parse_dt(stored_expiry) > chain_date:
            chain_date = _parse_dt(stored_expiry)
        retention_till = chain_retention_till(repository, chain_date.isoformat()) if chain_date else None
        results: list[dict[str, Any] | None] = []
        for abr_path, backup_name in _restore_point_abr_targets(point):
            try:
                results.append(
                    apply_repository_immutability(
                        repository,
                        abr_path,
                        backup_name,
                        retention_days=actual_days,
                        retention_till=retention_till,
                        timeout=_s3_immutability_probe_timeout(),
                    )
                )
            except StorageToolError as exc:
                point_failed = True
                failures.append(
                    {
                        "restore_point_id": str(point.get("id") or ""),
                        "backup_name": backup_name,
                        "message": condense_disk_tool_message(exc),
                    }
                )
        if not point_failed:
            updated.append(str(point.get("id") or ""))
            applied_days.add(actual_days)
            stored = BACKUPS.get(str(point.get("id") or ""))
            if isinstance(stored, dict) and actual_days > 0:
                stored = dict(stored)
                stored["immutability_expires_at"] = _lock_end_held(
                    chain_date.isoformat() if retention_till else (_now_utc() + timedelta(days=actual_days)).isoformat(),
                    results,
                )
                persist_backup(stored)

    result = {
        "id": record_id,
        "name": repository.get("name"),
        "immutability": config,
        "actual_retention_days": sorted(applied_days),
        "restore_point_count": len(points),
        "updated_restore_points": len(updated),
        "failed_restore_points": len(points) - len(updated),
        "failures": failures,
    }
    if not points:
        result["status"] = "success"
        result["message"] = "Repository holds no restore points; nothing to place under Object Lock"
        return result
    period = _applied_period_text(applied_days or attempted_days, config)
    if failures:
        result["status"] = "error"
        result["message"] = (
            f"{len(updated)} of {len(points)} restore point(s) were placed under {config['mode']} Object Lock "
            f"{period}; the storage refused the rest"
        )
        return result
    result["status"] = "success"
    result["message"] = (
        f"{len(updated)} restore point(s) are now held in {config['mode']} mode {period}, counted from now"
    )
    return result


def apply_immutability_to_existing_backups(record_id: str) -> dict[str, Any]:
    result = _apply_immutability_to_existing_backups(record_id)
    LOGGER.log(
        logging.INFO if result.get("status") == "success" else logging.WARNING,
        "Object Lock applied to existing backups of repository %s: %s of %s restore point(s) updated, "
        "%s refused - %s",
        result.get("name") or record_id,
        result.get("updated_restore_points"),
        result.get("restore_point_count"),
        result.get("failed_restore_points"),
        result.get("message"),
    )
    return result


def test_s3_immutability(payload: dict[str, Any]) -> dict[str, Any]:
    config = _normalize_s3_configuration(payload)
    _validate_s3_configuration(config)
    return validate_s3_immutability_config(config)


def verify_repository_immutability(record_id: str) -> dict[str, Any]:
    repository = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    _assert_repository_supports_immutability(repository)
    config = extract_s3_config(repository)
    result = validate_s3_immutability_config(config)
    payload = normalize_repository_record(repository)
    payload.update(result)
    immutability = normalize_immutability_config(config.get("immutability"))
    payload["immutability_effect"] = _immutability_effect_report(
        record_id, previous=immutability, current=immutability
    )
    return payload


def test_s3_connection(payload: dict[str, Any]) -> dict[str, Any]:
    """Real pre-create S3 connectivity test (repository creation's "Test
    connection"): validates the given S3 settings and probes them through the
    native storage tool exactly like `/repositories/{id}/verify` does, but
    without persisting a repository record — there isn't one yet."""
    config = _normalize_s3_configuration(payload)
    _validate_s3_configuration(config)
    checks, error = _s3_connectivity_checks(config)
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}
    return {"status": "success", "checks": checks, "message": "S3 connection succeeded"}


def test_smb_connection(payload: dict[str, Any]) -> dict[str, Any]:
    path = str(payload.get("path") or "").strip()
    address = str(payload.get("address") or "").strip()
    server = str(payload.get("server") or "").strip()
    share = str(payload.get("share") or "").strip()
    if address and (not server or not share):
        parsed_server, parsed_share = _split_repository_address("smb", address)
        server = server or parsed_server
        share = share or parsed_share
    if not path:
        return _test_mounted_smb_share(
            str(payload.get("name") or "").strip(), server, share, payload.get("username"), payload.get("password"),
            payload=payload,
        )
    _ensure_appliance_folder("smb", path)
    _ensure_smb_repository_share(server, share, payload.get("username"), payload.get("password"))
    record = {
        "id": "",
        "type": "smb",
        "path": path,
        "metadata": {"server": server, "share": share, "username": payload.get("username"), "password": payload.get("password")},
    }
    session_lock.apply_host_account(record, payload)
    result = _with_session_lock_check(
        _with_share_account(_verify_local_repository(record, check_backups=False), record), record
    )
    result.pop("lock_sids", None)
    if result.get("status") != "success":
        return {"status": "error", "checks": result.get("checks") or [], "message": result.get("message")}
    return {
        "status": "success",
        "checks": result.get("checks") or [],
        "message": str(result.get("message") or "").replace("Repository is available", "SMB folder and share match", 1),
    }


def _test_mounted_smb_share(
    name: str, server: str, share: str, username: Any, password: Any, *, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    from python.srv.services import repository_mounts

    _ensure_mountable_share(server, share, username, password)
    probe_id = str(uuid4())
    repository_mounts.mount_arguments(probe_id, server, share, str(username), str(password))
    unc = "\\\\" + server + "\\" + share.replace("/", "\\")
    probe = {
        "id": probe_id,
        "name": name or unc,
        "type": "smb",
        "metadata": {"server": server, "share": share, "username": username, "password": password, "managed_mount": True},
    }
    session_lock.apply_host_account(probe, payload or {})
    mounted = repository_mounts.mount(probe, trial=True)
    try:
        checked = {**probe, "path": str(mounted.get("mount_point") or repository_mounts.mount_point(probe_id, trial=True))}
        result = _with_session_lock_check(
            _with_share_account(_verify_local_repository(checked, check_backups=False), checked), checked
        )
        result.pop("lock_sids", None)
    finally:
        try:
            repository_mounts.unmount(probe, trial=True)
        except ApiError as exc:
            LOGGER.warning("The share %s mounted to test it could not be unmounted: %s", unc, exc.message)
    if result.get("status") != "success":
        return {"status": "error", "checks": result.get("checks") or [], "message": result.get("message")}
    return {
        "status": "success",
        "checks": result.get("checks") or [],
        "message": str(result.get("message") or "").replace(
            "Repository is available", f"{unc} was mounted with this account, written to and unmounted again", 1
        ),
    }


def _repository_verification_result(repository: dict[str, Any]) -> dict[str, Any]:
    repo_type = str(repository.get("type") or "")
    if is_file_repository(repository):
        return _with_session_lock_check(_verify_local_repository(repository, whole_chains=True, samba=True), repository)
    if repo_type == "s3":
        return _verify_s3_repository(repository, whole_chains=True)
    return _verify_remote_repository(repository)


def _repository_connection_identity(record: dict[str, Any]) -> tuple[str, ...]:
    if str(record.get("type") or "") == "s3":
        config = extract_s3_config(record)
        return tuple(
            str(config.get(key) or "")
            for key in (
                "bucket",
                "prefix",
                "region",
                "endpoint_url",
                "access_key",
                "secret_key",
                "profile",
                "path_style",
                "verify_tls",
            )
        )
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    return (
        str(record.get("path") or ""),
        str(metadata.get("server") or ""),
        str(metadata.get("share") or ""),
        str(metadata.get("username") or ""),
        str(metadata.get("password") or ""),
        str(metadata.get("host_username") or ""),
        str(metadata.get("host_password") or ""),
    )


def _verification_summary(result: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "status": str(result.get("status") or "error"),
        "message": str(result.get("message") or ""),
        "checked_at": utc_now(),
    }
    if result.get("warnings"):
        summary["warnings"] = list(result["warnings"])
    return summary


def _repository_registration_checks(
    record: dict[str, Any], *, create_bucket: bool = False
) -> dict[str, Any] | None:
    repo_type = str(record.get("type") or "")
    if is_file_repository(record):
        return _with_session_lock_check(
            _with_share_account(_verify_local_repository(record, check_backups=False), record), record
        )
    if repo_type != "s3":
        return None
    config = extract_s3_config(record)
    if immutability_is_enabled(normalize_immutability_config(config.get("immutability"))):
        checks, error = _s3_format_checks(config)
        if error is not None:
            return {"status": "error", "checks": checks, "message": error}
        return {"status": "success", "checks": checks, "message": "S3 endpoint is reachable"}
    checks, error = _s3_connectivity_checks(config, create_bucket=create_bucket)
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}
    return {
        "status": "success",
        "checks": checks,
        "message": "S3 repository is available; immutability: disabled, backups stay deletable",
    }


def _with_share_account(result: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    if result.get("status") != "success":
        return result
    from python.srv.plugins.hyperv.hyperv import check_share_account

    account = check_share_account(record)
    if account is None:
        return result
    checked = {**result, "checks": [*(result.get("checks") or []), account]}
    if account["status"] == "failed":
        return {**checked, "status": "error", "message": account["message"]}
    if account["status"] == "warning":
        checked["warnings"] = [*(result.get("warnings") or []), account["message"]]
        checked["message"] = f"{result.get('message')}. Warning: {account['message']}"
    return checked


def _with_session_lock_check(result: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """In lock mode, the probe of the share that proves sessions can be opened and locked; a probe that fails fails
    the result, and one that passes leaves the accounts' SIDs in lock_sids for the caller to keep."""
    if result.get("status") != "success":
        return result
    check = session_lock.check_share(record)
    if check is None:
        return result
    sids = check.pop("sids", None)
    checked = {**result, "checks": [*(result.get("checks") or []), check]}
    if check["status"] == "failed":
        return {**checked, "status": "error", "message": check["message"]}
    if check["status"] == "warning":
        checked["warnings"] = [*(result.get("warnings") or []), check["message"]]
        checked["message"] = f"{result.get('message')}. Warning: {check['message']}"
    if sids:
        checked["lock_sids"] = session_lock.stored_sids(record, sids)
    return checked


def _assert_bucket_creation_is_sensible(record: dict[str, Any], *, create_bucket: bool) -> None:
    if not create_bucket or str(record.get("type") or "") != "s3":
        return
    config = extract_s3_config(record)
    if not immutability_is_enabled(normalize_immutability_config(config.get("immutability"))):
        return
    raise api_error(
        422,
        "repository_bucket_cannot_be_created",
        "Object Lock can only be turned on while a bucket is being created, and --create-bucket "
        "cannot turn it on, so a bucket created that way could never hold immutable backups. Create "
        "the bucket with Object Lock enabled first, then add the repository without --create-bucket.",
        bucket=config.get("bucket"),
    )


def _assert_repository_is_usable(
    record: dict[str, Any], *, create_bucket: bool = False
) -> dict[str, Any] | None:
    _assert_bucket_creation_is_sensible(record, create_bucket=create_bucket)
    result = _repository_registration_checks(record, create_bucket=create_bucket)
    if result is None:
        return None
    if result.get("lock_sids"):
        record["metadata"] = {**(record.get("metadata") or {}), "lock_sids": result.pop("lock_sids")}
    if str(result.get("status") or "") != "success":
        raise api_error(
            422,
            "repository_validation_failed",
            str(result.get("message") or "Repository cannot be used for backups"),
            checks=result.get("checks") or [],
        )
    return _verification_summary(result)


def verify_repository(record_id: str) -> dict[str, Any]:
    repository = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    failure = mount_if_managed(repository)
    narrowed = None
    if failure:
        result = {"status": "error", "checks": [{"name": "mounted", "status": "failed"}], "message": failure}
    else:
        narrowed = narrow_repository_folder(repository)
        result = _repository_verification_result(repository)
    stored = _json_clone(repository)
    stored["last_verify"] = _verification_summary(result)
    if result.get("lock_sids"):
        stored["metadata"] = {**(stored.get("metadata") or {}), "lock_sids": result.pop("lock_sids")}
    persist_repository(stored)
    payload = normalize_repository_record(stored)
    payload.update(result)
    if narrowed:
        payload["warnings"] = [narrowed, *(payload.get("warnings") or [])]
    if not failure and result.get("status") != "error" and is_abr_repository(stored):
        problem = repository_catalog.ensure_marker(stored)
        if problem:
            payload["warnings"] = [*(payload.get("warnings") or []), f"The repository marker could not be written: {problem}"]
    return payload


def item_is_managed_mount(item: dict[str, Any]) -> bool:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return str(item.get("type") or "").lower() == "smb" and bool(metadata.get("managed_mount"))


def _ensure_share_mounted(repository: dict[str, Any] | None) -> None:
    failure = mount_if_managed(repository) if isinstance(repository, dict) else None
    _ensure(
        not failure,
        409,
        "repository_share_not_mounted",
        str(failure),
        repository=(repository or {}).get("name"),
        path=(repository or {}).get("path"),
    )
    message = unmounted_share_message(repository) if isinstance(repository, dict) else None
    _ensure(
        not message,
        409,
        "repository_share_not_mounted",
        str(message),
        repository=(repository or {}).get("name"),
        path=(repository or {}).get("path"),
    )


def _point_repository_unmounted(point: dict[str, Any]) -> str | None:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    return unmounted_share_message(repository) if isinstance(repository, dict) else None


def rescan_repository(record_id: str) -> dict[str, Any]:
    repository = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    _ensure_share_mounted(repository)
    narrowed = narrow_repository_folder(repository)
    warnings = [narrowed] if narrowed else []
    reconciled = reconcile_repository_points(repository)
    updated = _json_clone(repository)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["last_scan_at"] = utc_now()
    metadata["catalog"] = repository_catalog_summary(record_id)
    updated["metadata"] = metadata
    updated["updated_at"] = metadata["last_scan_at"]
    persist_repository(updated)
    payload = normalize_repository_record(updated)
    result = {
        "id": payload["id"],
        "name": payload["name"],
        "status": payload["status"],
        "last_scan_at": payload["last_scan_at"],
        "catalog": payload["catalog"],
        "restore_points": reconciled,
    }
    try:
        unknown = sessions_not_in_catalog(repository)
    except ApiError as exc:
        LOGGER.warning("Could not list the sessions of repository %s: %s", repository.get("name"), exc.message)
        warnings.append(f"Backup sessions the catalog does not know were not counted. {exc.message}")
        unknown = []
    if unknown:
        _, where = _import_location(repository, "")
        result["sessions_not_in_catalog"] = len(unknown)
        result["import_hint"] = (
            f"{len(unknown)} backup session folder(s) under {where} are not in the catalog; "
            f'register them under their own IDs with: abr repo rebuild --name "{payload["name"]}", after a look at '
            "what it would do with --dry-run"
        )
    from python.srv.services import session_manifests

    # Manifests the repository did not take when their sessions ended are saved from the catalog's copies
    pending = session_manifests.save_pending_manifests(repository)
    if pending["saved"] or pending["failed"]:
        result["pending_manifests"] = pending
    migrated = session_manifests.migrate_legacy_manifests(repository)
    if migrated["saved"] or migrated["failed"]:
        result["migrated_manifests"] = migrated
    if warnings:
        result["warnings"] = warnings
    return result


def remove_repository_record(record_id: str) -> dict[str, Any]:
    repository = _find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    linked_jobs = _jobs_referencing_repository_id(record_id)
    if linked_jobs:
        raise api_error(409, "repository_in_use", "Repository cannot be removed while jobs still reference it", jobs=linked_jobs)
    ensure_repository_not_used_by_copies(repository)
    repo_points = [point for point in normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
    binned = [point for point in repo_points if deleted_backups.in_bin(point)]
    if binned and len(binned) == len(repo_points):
        raise api_error(
            409,
            "repository_has_backups",
            f"Repository cannot be removed while the recycle bin holds {len(binned)} of its restore point(s), whose data "
            f"is still in it until {min(str(point.get('purge_after') or '') for point in binned)}; delete their chains "
            "for good with abr backup delete first",
            restore_point_count=len(repo_points),
            backup_ids=sorted({str(point.get("chain_id") or "") for point in binned}),
        )
    if repo_points:
        raise api_error(409, "repository_has_backups", "Repository cannot be removed while backup chains still reference it", restore_point_count=len(repo_points))
    from python.srv.services import repository_mounts
    from python.srv.services.repository_shares import remove_repository_share

    repository_mounts.remove(repository)
    remove_repository_share(repository)
    delete_repository(record_id)
    return {"id": str(repository.get("id") or record_id), "removed": True}


def _resolve_inventory_vm_records(inventory_id: str) -> list[dict[str, Any]]:
    items = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") != "virtual_machine":
            continue
        items.append(resource)
    items.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return items


def _resolve_vm_selection(
    inventory_id: str,
    vm_tokens: list[str],
    *,
    auto_discover: bool = False,
) -> tuple[list[str], list[str]]:
    vms = _resolve_inventory_vm_records(inventory_id)
    if not vms and auto_discover:
        # Lazily discover VMs the first time names need resolving so callers do
        # not have to run an explicit `inventory rescan` between `inventory add`
        # and `job create`. rescan_inventory is idempotent (it replaces the
        # discovered resource set, so no duplicate entries) and raises a
        # meaningful 502 `inventory_rescan_failed` if discovery itself fails,
        # which surfaces a real error instead of the misleading
        # "no discovered VMs" message below. discover_inventory_vms is
        # serialised per-inventory, so it coalesces with any in-flight
        # background scan from `inventory add` rather than scanning twice.
        vms = discover_inventory_vms(inventory_id)
    if not vms:
        if auto_discover:
            message = "Inventory discovery returned no virtual machines."
        else:
            message = (
                "Inventory has no discovered VMs. After inventory add, run "
                "inventory rescan before using VM names in job create."
            )
        raise api_error(
            409,
            "inventory_not_scanned",
            message,
            inventory_id=inventory_id,
        )
    vm_ids = []
    vm_names = []
    for token in vm_tokens:
        lowered = token.lower()
        matches = [
            item
            for item in vms
            if str(item.get("external_id") or "") == token
            or str(item.get("name") or "").lower() == lowered
            or (
                isinstance(item.get("payload"), dict)
                and lowered in {
                    str(item["payload"].get(key) or "").lower()
                    for key in ("path", "inventory_path", "vm_path", "vmx_path")
                    if str(item["payload"].get(key) or "").strip()
                }
            )
        ]
        if not matches:
            raise api_error(404, "vm_not_found", "VM not found in inventory", inventory_id=inventory_id, vm=token)
        if len(matches) > 1:
            raise api_error(409, "ambiguous_vm", "Multiple VMs matched the provided selector", inventory_id=inventory_id, vm=token)
        vm_ids.append(str(matches[0].get("external_id")))
        vm_names.append(str(matches[0].get("name") or matches[0].get("external_id")))
    return vm_ids, vm_names


DERIVED_FULL_SCHEDULE_TIME = "00:00"
DERIVED_FULL_SCHEDULE_TIMEZONE = "UTC"


def _time_of_day_in_schedule_timezone(created_at: Any, schedule: dict[str, Any]) -> str:
    moment = _parse_dt(created_at) if created_at else None
    if moment is None:
        return DERIVED_FULL_SCHEDULE_TIME
    return _localize(moment, schedule).strftime("%H:%M")


def _schedule_from_legacy_days(
    days: list[str], base_schedule: Any, created_at: Any = None
) -> dict[str, Any] | None:
    if not days:
        return None
    base = base_schedule if isinstance(base_schedule, dict) else None
    if base is None:
        time_value, timezone_name = DERIVED_FULL_SCHEDULE_TIME, DERIVED_FULL_SCHEDULE_TIMEZONE
    else:
        time_value = str(base.get("time") or "") or _time_of_day_in_schedule_timezone(created_at, base)
        timezone_name = base.get("timezone") or DERIVED_FULL_SCHEDULE_TIMEZONE
    return normalize_schedule_payload(
        {
            "type": "weekly",
            "days": list(days),
            "time": time_value,
            "timezone": timezone_name,
            "enabled": True,
        }
    )


def _normalize_execution_schedule(
    raw: Any, legacy_days: list[str], base_schedule: Any, created_at: Any
) -> dict[str, Any] | None:
    if raw in (None, ""):
        return _schedule_from_legacy_days(legacy_days, base_schedule, created_at)
    return normalize_schedule_payload(raw)


def normalize_job_record(record: dict[str, Any]) -> dict[str, Any]:
    item = _json_clone(record)
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    item["name"] = str(item.get("name") or metadata.get("name") or item.get("id") or "")
    raw_job_type = str(item.get("job_type") or "backup")
    if raw_job_type == "backup" and (metadata.get("copy_job") or item.get("source_job_id") or metadata.get("source_job_id")):
        raw_job_type = "backup-copy"
    item["job_type"] = raw_job_type if raw_job_type in JOB_TYPES else "backup"
    item["inventory_id"] = str(item.get("inventory_id") or item.get("hypervisor_id") or metadata.get("inventory_id") or item.get("source_inventory_id") or "")
    item["inventory_name"] = str(item.get("inventory_name") or metadata.get("inventory_name") or "")
    item["inventory_name"] = _current_name(HYPERVISORS, item["inventory_id"]) or item["inventory_name"]
    item["vm_ids"] = [
        str(value)
        for value in (
            item.get("vm_ids")
            or metadata.get("vm_ids")
            or metadata.get("vm_external_ids")
            or ([metadata.get("vm_external_id")] if metadata.get("vm_external_id") else [])
        )
        if str(value or "").strip()
    ]
    item["vm_names"] = [
        str(value)
        for value in (
            item.get("vm_names")
            or metadata.get("vm_names")
            or metadata.get("vm")
            or ([metadata.get("vm_name")] if metadata.get("vm_name") else [])
        )
        if str(value or "").strip()
    ]
    item["repo_id"] = str(item.get("repo_id") or metadata.get("repo_id") or metadata.get("repository_id") or (_split_csv(str(metadata.get("repository_ids") or ""))[0] if isinstance(metadata.get("repository_ids"), str) else (metadata.get("repository_ids") or [None])[0]) or "")
    item["repo_name"] = str(item.get("repo_name") or metadata.get("repo_name") or metadata.get("repository_name") or (_split_csv(str(metadata.get("repo") or ""))[0] if isinstance(metadata.get("repo"), str) else (metadata.get("repo") or [None])[0]) or "")
    item["repo_name"] = _repository_name_for(item["repo_id"]) or item["repo_name"]
    item["source_job_id"] = str(item.get("source_job_id") or metadata.get("source_job_id") or "")
    item["source_job_name"] = str(item.get("source_job_name") or metadata.get("source_job_name") or "")
    if item["job_type"] == "backup-copy":
        item["copy_mode"] = str(item.get("copy_mode") or "periodic")
        item["source_job_ids"] = [str(value) for value in item.get("source_job_ids") or [] if str(value or "").strip()] or (
            [item["source_job_id"]] if item["source_job_id"] else []
        )
        item["source_job_names"] = [str(value or "") for value in item.get("source_job_names") or []] or (
            [item["source_job_name"]] if item["source_job_name"] else []
        )
        item["source_repository_ids"] = [str(value) for value in item.get("source_repository_ids") or [] if str(value or "").strip()]
        item["source_repository_names"] = [str(value or "") for value in item.get("source_repository_names") or []]
        item["run_after_job_id"] = str(item.get("run_after_job_id") or "")
        item["run_after_job_name"] = str(item.get("run_after_job_name") or "")
        item["retry_count"] = item.get("retry_count")
        item["retry_interval_minutes"] = item.get("retry_interval_minutes")
        item["copy_window"] = [rule for rule in item.get("copy_window") or [] if isinstance(rule, dict)]
    if item["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        replication_service.normalize_replication_fields(item)
    if item["job_type"] == config_backups.JOB_TYPE:
        config_backups.normalize_config_backup_fields(item)
    raw_schedule = item.get("schedule") if isinstance(item.get("schedule"), dict) else None
    if raw_schedule is None and isinstance(metadata.get("schedule"), dict):
        raw_schedule = metadata.get("schedule")
    item["schedule"] = normalize_schedule_payload(raw_schedule)
    item["schedule_summary"] = item.get("schedule_summary") or _render_schedule_summary(item["schedule"])
    item["retention_days"] = int(item.get("retention_days") or metadata.get("retention_days") or 14)
    item["retention_min_fulls"] = stored_retention_min_fulls(item)
    gfs = item.get("gfs") if isinstance(item.get("gfs"), dict) else {}
    if not gfs and isinstance(item.get("gfs_policy"), dict):
        gfs = item["gfs_policy"]
    item["gfs"] = {
        "weekly": int(gfs.get("weekly") or 0),
        "monthly": int(gfs.get("monthly") or 0),
        "yearly": int(gfs.get("yearly") or 0),
        "enabled": _coerce_gfs_enabled(gfs.get("enabled")),
    }
    item["active_full_days"] = _normalize_day_list(item.get("active_full_days") or metadata.get("active_full_days") or ())
    item["synthetic_full_days"] = _normalize_day_list(item.get("synthetic_full_days") or metadata.get("synthetic_full_days") or ())
    item["active_full_schedule"] = _normalize_execution_schedule(
        item.get("active_full_schedule") or metadata.get("active_full_schedule"),
        item["active_full_days"],
        item["schedule"],
        item.get("created_at"),
    )
    item["synthetic_full_schedule"] = _normalize_execution_schedule(
        item.get("synthetic_full_schedule") or metadata.get("synthetic_full_schedule"),
        item["synthetic_full_days"],
        item["schedule"],
        item.get("created_at"),
    )
    runs = _job_is_enabled(item)
    for schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if not runs:
            item[next_run_key] = None
        elif not item.get(next_run_key):
            item[next_run_key] = _execution_schedule_next_run(item.get(schedule_key))
    item["verify_schedule"] = item.get("verify_schedule") if isinstance(item.get("verify_schedule"), dict) else None
    item["verify_whole_chain_every"] = int(item.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY)
    if not runs or not _schedule_runs(item["verify_schedule"]):
        item["verify_next_run_at"] = None
    elif not item.get("verify_next_run_at"):
        item["verify_next_run_at"] = _execution_schedule_next_run(item["verify_schedule"])
    item["description"] = str(item.get("description") or metadata.get("description") or "")
    task_parameters = item.get("task_parameters")
    if not isinstance(task_parameters, dict):
        task_parameters = metadata.get("task_parameters") if isinstance(metadata.get("task_parameters"), dict) else {}
    item["task_parameters"] = dict(task_parameters)
    item["enabled"] = _job_is_enabled(item)
    item["schedule_state"] = "disabled" if not item["enabled"] else "enabled" if item["schedule"] else "manual"
    item["vm_count"] = len(item["vm_ids"]) or len(item["vm_names"])
    if not item["enabled"]:
        item["status"] = "disabled"
    elif _job_has_a_schedule(item):
        item["status"] = "active"
    else:
        item["status"] = str(item.get("status") or "planned")
    item["created_at"] = str(item.get("created_at") or utc_now())
    item["updated_at"] = str(item.get("updated_at") or item["created_at"])
    stored_incremental = item.get("next_incremental_run_at") if "next_incremental_run_at" in item else item.get("next_run_at")
    item.pop("next_run_at", None)
    item["next_incremental_run_at"] = stored_incremental if item["enabled"] else None
    item["last_run_at"] = item.get("last_run_at") or item.get("last_scheduled_at")
    item["last_session_id"] = item.get("last_session_id") or item.get("last_task_id")
    return item


def normalized_job_records() -> list[dict[str, Any]]:
    items = [normalize_job_record(record) for record in catalog_records(JOBS)]
    items.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))
    return items


def _persist_canonical_job(job: dict[str, Any]) -> dict[str, Any]:
    canonical = normalize_job_record(job)
    persist_job(canonical)
    return canonical


def resolve_job(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    return normalize_job_record(resolve_selector(normalized_job_records(), name=name, record_id=record_id, label="Job"))


MAX_RETENTION_DAYS = 3650
DEFAULT_RETENTION_MIN_FULLS = 2
MAX_RETENTION_MIN_FULLS = 100
MAX_GFS_COUNTS = {"weekly": 520, "monthly": 120, "yearly": 99}


def stored_retention_min_fulls(job: dict[str, Any]) -> int:
    value = job.get("retention_min_fulls")
    return int(value) if value not in (None, "") else 0


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _validate_retention_days(value: Any) -> int:
    days = _whole_number(value)
    _ensure(days is not None, 422, "invalid_job", "retention-days must be a whole number", retention_days=value)
    _ensure(days > 0, 422, "invalid_job", "retention-days must be greater than 0", retention_days=value)
    _ensure(
        days <= MAX_RETENTION_DAYS,
        422,
        "invalid_job",
        f"retention-days must be at most {MAX_RETENTION_DAYS}",
        retention_days=value,
    )
    return days


def _validate_retention_min_fulls(value: Any) -> int:
    count = _whole_number(value)
    _ensure(
        count is not None and 0 <= count <= MAX_RETENTION_MIN_FULLS,
        422,
        "invalid_job",
        f"retention-min-fulls must be a whole number from 0 to {MAX_RETENTION_MIN_FULLS}",
        retention_min_fulls=value,
    )
    return count


def _validate_gfs_counts(gfs: dict[str, Any]) -> dict[str, int]:
    result = {}
    for key in ("weekly", "monthly", "yearly"):
        value = gfs.get(key)
        count = 0 if value is None else _whole_number(value)
        _ensure(count is not None, 422, "invalid_job", "GFS counts must be integers", field=key)
        _ensure(count >= 0, 422, "invalid_job", "GFS counts must be >= 0", field=key)
        _ensure(
            count <= MAX_GFS_COUNTS[key],
            422,
            "invalid_job",
            f"GFS {key} count must be at most {MAX_GFS_COUNTS[key]}",
            field=key,
        )
        result[key] = count
    return result


def _ensure_known_timezone(schedule: dict[str, Any] | None) -> dict[str, Any] | None:
    name = str((schedule or {}).get("timezone") or "").strip()
    if not name:
        return schedule
    try:
        zone = load_zone(name)
    except (ZoneInfoNotFoundError, ValueError):
        pass
    else:
        # Kept by its current name: "Europe/Kiev" from a browser is stored as
        # "Europe/Kyiv", which every appliance knows.
        schedule["timezone"] = zone.key
        return schedule
    _ensure(
        name.upper() in _server_timezone_aliases(),
        422,
        "invalid_job",
        f"Unknown time zone {name!r}: use an IANA time zone name such as Europe/Kyiv or UTC",
        timezone=name,
    )
    return schedule


def _schedule_from_request(raw: Any) -> dict[str, Any] | None:
    return _ensure_known_timezone(normalize_schedule_payload(raw))


MIN_WHOLE_RUN_MINUTES = 24 * 60
WHOLE_RUN_REASONS = {
    "synthetic_full_schedule": "A synthetic full rewrites the whole chain",
    "active_full_schedule": "An active full makes a whole new full backup",
    "verify_schedule": "A verify reads the backup chain",
}


def _daily_schedule_from_request(raw: Any, key: str) -> dict[str, Any] | None:
    schedule = _schedule_from_request(raw)
    if isinstance(schedule, dict) and schedule.get("kind") == "periodic":
        _ensure(
            int(schedule.get("interval_minutes") or 0) >= MIN_WHOLE_RUN_MINUTES,
            422,
            "invalid_schedule",
            f"{WHOLE_RUN_REASONS[key]}, so it runs at most once a day: every must be at least 1d, not {schedule.get('every')}",
            every=schedule.get("every"),
        )
    return schedule


def _ensure_unique_vms(vm_ids: list[str], vm_names: list[str]) -> None:
    seen: set[str] = set()
    for vm_id, vm_name in zip(vm_ids, vm_names):
        _ensure(
            vm_id not in seen,
            422,
            "invalid_job",
            f"VM {vm_name} is listed more than once",
            vm=vm_name,
        )
        seen.add(vm_id)


def _coerce_gfs_enabled(value: Any, *, default: bool = True) -> bool:
    """`enabled` suspends GFS protection without discarding the configured counts."""
    return default if value is None else bool(value)


MIN_ENCRYPTION_KEY_LENGTH = 12
MIN_ENCRYPTION_KEY_CLASSES = 3


def _encryption_key_classes(key: str) -> int:
    return sum(
        (
            any(character.islower() for character in key),
            any(character.isupper() for character in key),
            any(character.isdigit() for character in key),
            any(not character.isalnum() for character in key),
        )
    )


def _known_encryption_keys(task_parameters: Any) -> set[str]:
    stored = task_parameters if isinstance(task_parameters, dict) else {}
    keys = {str(entry.get("key") or "") for entry in stored.get("encryption_keys") or [] if isinstance(entry, dict)}
    keys.add(str(stored.get("encryption_key") or ""))
    return {key.strip() for key in keys if key.strip()}


def _ensure_encryption_key_strength(task_parameters: Any, known: set[str] | None = None) -> None:
    if not isinstance(task_parameters, dict):
        return
    key = task_parameters.get("encryption_key")
    if not isinstance(key, str) or not key.strip() or key.strip() in (known or set()):
        return
    _ensure(
        key == key.strip(),
        422,
        "invalid_job",
        "Encryption key must not start or end with a space: the key would be stored without it.",
    )
    _ensure(
        len(key) >= MIN_ENCRYPTION_KEY_LENGTH and _encryption_key_classes(key) >= MIN_ENCRYPTION_KEY_CLASSES,
        422,
        "invalid_job",
        f"Encryption key must be at least {MIN_ENCRYPTION_KEY_LENGTH} characters and mix at least "
        f"{MIN_ENCRYPTION_KEY_CLASSES} of: lowercase letters, uppercase letters, digits, symbols.",
    )


def _normalized_encryption_keys(raw: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        try:
            key_id = int(item.get("key_id"))
        except (TypeError, ValueError):
            continue
        if key_id < 0 or key_id in seen:
            continue
        seen.add(key_id)
        entries.append({"key_id": key_id, "key": key})
    entries.sort(key=lambda entry: entry["key_id"])
    return entries


def _record_encryption_key(keys: list[dict[str, Any]], key: str) -> tuple[list[dict[str, Any]], int]:
    for entry in keys:
        if entry["key"] == key:
            return keys, int(entry["key_id"])
    next_id = max((int(entry["key_id"]) for entry in keys), default=-1) + 1
    return [*keys, {"key_id": next_id, "key": key}], next_id


# A Proxmox VE backup's bandwidth limit, in MiB/s: 0 is none, and 1 TiB/s is beyond any link.
MAX_BANDWIDTH_LIMIT_MIB = 1 << 20

TASK_PARAMETER_CHOICES = {
    "hyperv_consistency": ("application", "crash"),
    "pve_unchanged_stopped_vm": ("skip", "full"),
}


def _validate_task_parameters(params: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    result = dict(params)
    for key, allowed in TASK_PARAMETER_CHOICES.items():
        if result.get(key) is None:
            continue
        value = str(result[key]).strip().lower()
        _ensure(
            value in allowed,
            422,
            "invalid_job",
            f"task_parameters.{key} must be one of: {', '.join(allowed)}",
        )
        result[key] = value
    if "compression_level" in result and result["compression_level"] is not None:
        level = _whole_number(result["compression_level"])
        _ensure(
            level is not None and 0 <= level <= 9,
            422,
            "invalid_job",
            "task_parameters.compression_level must be an integer between 0 and 9",
        )
        result["compression_level"] = level
    if result.get("pve_bandwidth_limit") is not None:
        limit = _whole_number(result["pve_bandwidth_limit"])
        _ensure(
            limit is not None and 0 <= limit <= MAX_BANDWIDTH_LIMIT_MIB,
            422,
            "invalid_job",
            "task_parameters.pve_bandwidth_limit must be a whole number of MiB/s between 0 and "
            f"{MAX_BANDWIDTH_LIMIT_MIB}",
        )
        result["pve_bandwidth_limit"] = limit or None

    if "vsphere_transport" in result:
        try:
            transport = disk_transport.parse_transport(result["vsphere_transport"], inventory_allowed=True)
        except ValueError as exc:
            raise api_error(422, "invalid_job", f"task_parameters.vsphere_{exc}") from exc
        if transport is None:
            result.pop("vsphere_transport")
        else:
            result["vsphere_transport"] = transport

    if "on_quiesce_failure" in result and result["on_quiesce_failure"] is not None:
        action = str(result["on_quiesce_failure"]).strip().lower().replace("-", "_")
        _ensure(
            action in QUIESCE_FAILURE_ACTIONS,
            422,
            "invalid_job",
            f"task_parameters.on_quiesce_failure must be one of: {', '.join(QUIESCE_FAILURE_ACTIONS)}",
        )
        result["on_quiesce_failure"] = action

    if result.get("encryption_enabled"):
        key = result.get("encryption_key")
        known = _normalized_encryption_keys(
            result.get("encryption_keys")
            or (previous or {}).get("encryption_keys")
        )
        if not known:
            carried = str((previous or {}).get("encryption_key") or "").strip()
            if carried:
                known = [{"key_id": 0, "key": carried}]
        _ensure(
            (isinstance(key, str) and bool(key.strip())) or bool(known),
            422,
            "encryption_key_required",
            "Turning encryption on requires an encryption key: supply one with --encryption-key",
        )
        if isinstance(key, str) and key.strip():
            result["encryption_key"] = key.strip()
        else:
            result["encryption_key"] = str(known[-1]["key"])
        known, current_id = _record_encryption_key(known, str(result["encryption_key"]))
        result["encryption_keys"] = known
        result["encryption_key_id"] = current_id
    else:
        kept = _normalized_encryption_keys(result.get("encryption_keys") or (previous or {}).get("encryption_keys"))
        if kept:
            result["encryption_keys"] = kept
        else:
            result.pop("encryption_keys", None)
        result.pop("encryption_key_id", None)
    return result


def _merge_task_parameters(current: dict[str, Any] | None, updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(current or {})
    for key, value in updates.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def job_effective_policy(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "first_run": {"type": "ActiveFull", "reason": "FirstRun"},
        "manual_force_full": {"type": "ActiveFull", "reason": "ForceFull"},
        "active_full_days": list(job.get("active_full_days") or []),
        "synthetic_full_days": list(job.get("synthetic_full_days") or []),
        "active_full_schedule": _schedule_dto(job.get("active_full_schedule")),
        "synthetic_full_schedule": _schedule_dto(job.get("synthetic_full_schedule")),
        "active_overrides_synthetic": True,
        "synthetic_requires_repository_support": True,
        "default": {"type": "Incremental", "reason": "StandardIncremental"},
    }


def stored_slot_next_run(job: dict[str, Any], next_run_key: str) -> Any:
    if next_run_key in job:
        return job.get(next_run_key)
    if next_run_key == "next_incremental_run_at":
        return job.get("next_run_at")
    return None


def _earliest_next_run(job: dict[str, Any]) -> str | None:
    earliest: tuple[datetime, str] | None = None
    for key in ("next_incremental_run_at", "active_full_next_run_at", "synthetic_full_next_run_at"):
        value = job.get(key)
        if not value:
            continue
        try:
            moment = _parse_dt(value)
        except (TypeError, ValueError):
            continue
        if earliest is None or moment < earliest[0]:
            earliest = (moment, str(value))
    return earliest[1] if earliest else None


def _job_transport_view(job: dict[str, Any]) -> dict[str, Any]:
    if str(job.get("job_type") or "backup") == replication_service.REPLICATION_JOB_TYPE:
        settings = job.get("replication") if isinstance(job.get("replication"), dict) else {}
        target = HYPERVISORS.get(str(settings.get("target_inventory_id") or ""))
        if isinstance(target, dict) and inventory_type_from_record(target) == "vsphere":
            access = disk_transport.resolve_access(target)
            return {
                "transport": disk_transport.FROM_INVENTORY,
                "effective_transport": access["api"],
                "api_source": access["api_source"],
            }
        return {}
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    if not isinstance(inventory, dict) or inventory_type_from_record(inventory) != "vsphere":
        return {}
    access = disk_transport.resolve_access(inventory, job)
    return {
        "transport": disk_transport.job_transport(job) or disk_transport.FROM_INVENTORY,
        "effective_transport": access["api"],
        "api_source": access["api_source"],
    }


def job_to_dto(job: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_job_record(job)
    active_sessions = _active_sessions_for_job(str(normalized["id"]))
    task_parameters = normalized.get("task_parameters") if isinstance(normalized.get("task_parameters"), dict) else {}
    compression_level = task_parameters.get("compression_level")
    if compression_level is None:
        compression_level = DEFAULT_COMPRESSION_LEVEL
    encryption_enabled = bool(task_parameters.get("encryption_enabled"))
    has_encryption_key = bool(str(task_parameters.get("encryption_key") or "").strip())
    encryption_keys = _normalized_encryption_keys(task_parameters.get("encryption_keys"))
    current_key_id = task_parameters.get("encryption_key_id")
    task_parameters_view = mask_credential_fields(dict(task_parameters))
    if "encryption_keys" in task_parameters_view:
        task_parameters_view["encryption_keys"] = [
            {"key_id": entry["key_id"], "key": SECRET_MASK} for entry in encryption_keys
        ]
    return {
        "id": normalized["id"],
        "name": normalized["name"],
        "job_type": normalized["job_type"],
        "description": normalized.get("description") or None,
        "inventory": {
            "id": normalized.get("inventory_id") or None,
            "name": normalized.get("inventory_name") or None,
        },
        "storage_layout": str(normalized.get("storage_layout") or STORAGE_LAYOUT_BY_NAME),
        "vm_ids": list(normalized.get("vm_ids") or []),
        "vm_names": _job_vm_current_names(normalized) if len(normalized.get("vm_ids") or []) == len(normalized.get("vm_names") or []) else list(normalized.get("vm_names") or []),
        "vm_count": int(normalized.get("vm_count") or 0),
        "vms": [
            {"id": vm_id or None, "name": vm_name or None}
            for vm_id, vm_name in zip(normalized.get("vm_ids") or [], _job_vm_current_names(normalized))
        ],
        "repository": {
            "id": normalized.get("repo_id") or None,
            "name": normalized.get("repo_name") or None,
        },
        "source_job": (copy_job_view(normalized)["source_jobs"] or [None])[0] if normalized["job_type"] == "backup-copy" else None,
        "backup_copy": copy_job_view(normalized) if normalized["job_type"] == "backup-copy" else None,
        "retry": backup_retries.retry_view(normalized) if normalized["job_type"] == "backup" else None,
        "replication": replication_service.replication_view(normalized) if normalized["job_type"] == replication_service.REPLICATION_JOB_TYPE else None,
        "config_backup": config_backups.config_backup_view(normalized) if normalized["job_type"] == config_backups.JOB_TYPE else None,
        "schedule": _schedule_dto(normalized.get("schedule")),
        "schedule_summary": normalized.get("schedule_summary"),
        "enabled": bool(normalized.get("enabled")),
        "schedule_state": normalized.get("schedule_state"),
        "retention_days": normalized.get("retention_days"),
        "retention_min_fulls": normalized.get("retention_min_fulls"),
        "gfs": normalized.get("gfs"),
        "active_full_days": normalized.get("active_full_days"),
        "synthetic_full_days": normalized.get("synthetic_full_days"),
        "active_full_schedule": _schedule_dto(normalized.get("active_full_schedule")),
        "synthetic_full_schedule": _schedule_dto(normalized.get("synthetic_full_schedule")),
        "active_full_next_run_at": normalized.get("active_full_next_run_at"),
        "synthetic_full_next_run_at": normalized.get("synthetic_full_next_run_at"),
        **verify_schedule_view(normalized),
        "compression_level": compression_level,
        "on_quiesce_failure": str(task_parameters.get("on_quiesce_failure") or default_quiesce_failure(normalized)),
        **_job_transport_view(normalized),
        "encryption": {
            "enabled": encryption_enabled,
            "key_set": has_encryption_key,
            "key_id": current_key_id,
            "key_ids": [entry["key_id"] for entry in encryption_keys],
            "key_count": len(encryption_keys),
        },
        "task_parameters": task_parameters_view,
        "backup_options": task_parameters_view,
        "effective_execution_policy": job_effective_policy(normalized),
        "status": normalized.get("status"),
        "created_at": normalized.get("created_at"),
        "updated_at": normalized.get("updated_at"),
        "next_run_at": _earliest_next_run(normalized),
        "next_incremental_run_at": normalized.get("next_incremental_run_at"),
        "last_run_at": normalized.get("last_run_at"),
        "clock_anomalies": job_clock_anomalies(normalized),
        "vm_reassignments": _job_vm_reassignments(normalized),
        "last_session_id": normalized.get("last_session_id"),
        "last_run": job_run_summary(normalized),
        "active_sessions": active_sessions,
        "active_session_count": len(active_sessions),
        "can_delete": not active_sessions,
        "delete_disabled_reason": "Job has queued or running sessions" if active_sessions else None,
    }


def job_run_record(run_id: str, *, trigger: str, started_at: str, session_ids: list[str]) -> dict[str, Any] | None:
    if not session_ids:
        return None
    return {"id": run_id, "trigger": trigger, "started_at": started_at, "session_ids": list(session_ids)}


RUN_RESULTS_WORST_FIRST = ("running", "failed", "stopped", "warning", "success")


def _session_run_result(task: dict[str, Any]) -> str:
    state = _session_state(task)
    if state == "failed":
        return "failed"
    if state in {"stopped", "canceled"}:
        return "stopped"
    if state == "completed":
        return "warning" if task.get("warnings") else "success"
    return "running"


def _worse(first: str, second: str) -> str:
    return min(first, second, key=RUN_RESULTS_WORST_FIRST.index)


def job_run_summary(job: dict[str, Any]) -> dict[str, Any] | None:
    run = job.get("last_run")
    if not isinstance(run, dict) or not run.get("id"):
        return None
    vms: dict[str, dict[str, Any]] = {}
    finished: list[str] = []
    for session_id in run.get("session_ids") or []:
        task = TASKS.get(str(session_id))
        if not isinstance(task, dict) or task.get("retried_by"):
            continue
        session = session_to_dto(task, include_logs=False)
        result = "running" if backup_retries.retry_pending(task) else _session_run_result(task)
        vm_key = str(task.get("resource_external_id") or session_id)
        entry = vms.setdefault(
            vm_key,
            {"vm_id": session.get("vm_id"), "vm_name": session.get("vm_name"), "result": result, "session_ids": [], "message": None},
        )
        entry["session_ids"].append(str(session_id))
        entry["result"] = _worse(entry["result"], result)
        if result in {"failed", "stopped"} and not entry["message"]:
            errors = session.get("errors") or []
            entry["message"] = session.get("message") or (errors[0].get("message") if errors and isinstance(errors[0], dict) else None)
        if session.get("finished_at"):
            finished.append(str(session["finished_at"]))
    if not vms and run.get("error"):
        return {
            "id": run["id"],
            "trigger": run.get("trigger"),
            "started_at": run.get("started_at"),
            "finished_at": run.get("started_at"),
            "result": "failed",
            "message": run["error"],
            "vm_count": 0,
            "succeeded": 0,
            **{name: 0 for name in ("warning", "failed", "stopped", "running")},
            "vms": [],
        }
    if not vms:
        return None
    counts = {name: sum(1 for vm in vms.values() if vm["result"] == name) for name in RUN_RESULTS_WORST_FIRST}
    result = "success"
    for vm in vms.values():
        result = _worse(result, vm["result"])
    return {
        "id": run["id"],
        "trigger": run.get("trigger"),
        "started_at": run.get("started_at"),
        "finished_at": max(finished) if result != "running" and finished else None,
        "result": result,
        "vm_count": len(vms),
        "succeeded": counts["success"] + counts["warning"],
        **{name: counts[name] for name in ("warning", "failed", "stopped", "running")},
        "vms": list(vms.values()),
    }


def job_clock_anomalies(job: dict[str, Any]) -> list[dict[str, Any]]:
    now = _now_utc()
    anomalies: list[dict[str, Any]] = []
    raw_last_run = str(job.get("last_run_at") or "")
    try:
        last_run = _parse_dt(raw_last_run) if raw_last_run else None
    except ValueError:
        last_run = None
    if last_run is not None and last_run - now > CLOCK_SKEW_TOLERANCE:
        anomalies.append(
            {
                "kind": "last_run_ahead_of_server_clock",
                "last_run_at": raw_last_run,
                "server_time": now.isoformat(),
                "message": (
                    f"The last run is dated {raw_last_run}, ahead of this server's time ({now.isoformat()}). "
                    "It was recorded while this server's clock was ahead, so the job shows a last run later "
                    "than its next run until the clock reaches that date. Check the clock on this server."
                ),
            }
        )
    return anomalies


def list_jobs() -> list[dict[str, Any]]:
    return [job_to_dto(job) for job in normalized_job_records()]


EXECUTION_SCHEDULE_FIELDS = (
    ("active_full_schedule", "active_full_days", "active_full_next_run_at"),
    ("synthetic_full_schedule", "synthetic_full_days", "synthetic_full_next_run_at"),
)
DEFAULT_VERIFY_WHOLE_CHAIN_EVERY = 4
MAX_VERIFY_WHOLE_CHAIN_EVERY = 100
VERIFY_SETTING_KEYS = ("verify_schedule", "verify_enabled", "verify_whole_chain_every")


def verify_settings_from_request(
    payload: dict[str, Any], current: dict[str, Any] | None = None, *, job_enabled: bool = True
) -> dict[str, Any]:
    stored = current or {}
    updates: dict[str, Any] = {}
    schedule = stored.get("verify_schedule") if isinstance(stored.get("verify_schedule"), dict) else None
    if "verify_schedule" in payload:
        raw = payload["verify_schedule"]
        if raw is None or (isinstance(raw, str) and raw.strip().lower() in {"", "none", "off"}):
            schedule = None
        else:
            schedule = _daily_schedule_from_request(raw, "verify_schedule")
            _ensure(
                str((schedule or {}).get("kind") or "") != "weekly" or bool(_schedule_weekdays(schedule)),
                422,
                "invalid_job",
                "A weekly verify schedule needs at least one day (--verify-days)",
            )
        updates["verify_schedule"] = schedule
    if payload.get("verify_enabled") is not None:
        _ensure(
            isinstance(schedule, dict),
            422,
            "invalid_job",
            "There is no verify schedule to switch on or off; set one with --verify-schedule",
        )
        schedule = dict(schedule, enabled=bool(payload["verify_enabled"]))
        updates["verify_schedule"] = schedule
    if payload.get("verify_whole_chain_every") is not None:
        every = _whole_number(payload["verify_whole_chain_every"])
        _ensure(
            every is not None and 1 <= every <= MAX_VERIFY_WHOLE_CHAIN_EVERY,
            422,
            "invalid_job",
            f"verify-whole-chain-every must be a whole number from 1 to {MAX_VERIFY_WHOLE_CHAIN_EVERY}",
            verify_whole_chain_every=payload["verify_whole_chain_every"],
        )
        updates["verify_whole_chain_every"] = every
    if "verify_schedule" in updates:
        updates["verify_next_run_at"] = _execution_schedule_next_run(schedule) if job_enabled else None
    return updates


def verify_schedule_view(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "verify_schedule": _schedule_dto(job.get("verify_schedule")),
        "verify_whole_chain_every": int(job.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY),
        "verify_next_run_at": job.get("verify_next_run_at"),
        "last_verify": job.get("last_verify") if isinstance(job.get("last_verify"), dict) else None,
    }


def _execution_schedule_next_run(schedule: dict[str, Any] | None) -> str | None:
    if not isinstance(schedule, dict) or not bool(schedule.get("enabled", True)):
        return None
    return schedule_next_run(schedule, after=_now_utc()).isoformat()


def _execution_schedule_state_key(schedule_key: str) -> str:
    return schedule_key.removesuffix("_schedule") + "_enabled"


def _requested_execution_schedule_state(payload: dict[str, Any], schedule_key: str) -> bool | None:
    value = payload.get(_execution_schedule_state_key(schedule_key))
    return None if value is None else bool(value)


def _execution_schedule_with_state(
    schedule_key: str,
    schedule: Any,
    state: bool | None,
    legacy_days: Any,
    base_schedule: Any,
    created_at: Any,
) -> Any:
    if state is None:
        return schedule
    if isinstance(schedule, dict):
        return dict(schedule, enabled=state)
    derived = _schedule_from_legacy_days(_normalize_day_list(legacy_days), base_schedule, created_at)
    field = _execution_schedule_state_key(schedule_key)
    _ensure(
        isinstance(derived, dict),
        422,
        "invalid_job",
        f"{field} switches the job's {schedule_key.removesuffix('_schedule').replace('_', ' ')} schedule on or off, "
        f"and the job has none: give {schedule_key} to create one",
        field=field,
    )
    return dict(derived, enabled=state)


def _has_full_backup_schedule(schedule: Any, legacy_days: Any) -> bool:
    if isinstance(schedule, dict):
        return bool(schedule.get("enabled", True))
    return bool(legacy_days)


def _ensure_full_backup_schedule(job: dict[str, Any]) -> None:
    enabled = any(
        _has_full_backup_schedule(job.get(schedule_key), job.get(days_key))
        for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS
    )
    kind = "backup copy" if job.get("job_type") == "backup-copy" else "backup"
    _ensure(
        enabled,
        422,
        "invalid_job",
        f"A {kind} job requires at least one full backup schedule so that retention can free the chain: "
        "set an active full or a synthetic full schedule",
    )


def _vm_state_warnings(inventory_id: str, vm_ids: list[str]) -> list[str]:
    from python.srv.plugins.vcenter.vcenter import vm_state_problem

    resources = RESOURCES_BY_HV.get(str(inventory_id)) or {}
    warnings = []
    for vm_id in vm_ids:
        resource = resources.get(("virtual_machine", str(vm_id))) or {}
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        problem = vm_state_problem(str(resource.get("name") or vm_id), payload.get("connection_state"))
        if problem:
            warnings.append(f"{problem}. Until then its backups fail")
    return warnings


def create_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    vm_tokens = payload.get("vms")
    repo_name = payload.get("repo")
    repo_id = payload.get("repo_id")
    inventory_name = payload.get("inventory")
    inventory_id = payload.get("inventory_id")
    raw_schedule = payload.get("schedule")
    schedule = _schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = _validate_retention_days(payload["retention_days"]) if "retention_days" in payload else 14
    retention_min_fulls = (
        _validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = _validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = _coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else None)
    active_full_days = _normalize_day_list(payload.get("active_full_days") or _split_csv(payload.get("active_full_days_csv")))
    synthetic_full_days = _normalize_day_list(payload.get("synthetic_full_days") or _split_csv(payload.get("synthetic_full_days_csv")))
    active_full_schedule = _daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = _daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not _schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not _schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = _execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        _requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = _execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        _requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else payload.get("backup_options")
    if task_parameters is None:
        task_parameters = {}
    _ensure(isinstance(task_parameters, dict), 422, "invalid_job", "task_parameters must be an object")
    _ensure_encryption_key_strength(task_parameters)
    task_parameters = _validate_task_parameters(task_parameters)
    _ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    _ensure_ascii_name(name, field="Job name", code="invalid_job")
    _ensure_description_text(description, field="Job description", code="invalid_job")
    _ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    _ensure_full_backup_schedule(
        {
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    _ensure(bool(vm_tokens), 422, "invalid_job", "Backup jobs require at least one VM")
    _ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    repository = resolve_repository(name=repo_name, record_id=repo_id) if (repo_name or repo_id) else _default_repository_for_job()
    tokens = vm_tokens if isinstance(vm_tokens, list) else _split_csv(str(vm_tokens))
    if inventory_name or inventory_id:
        inventory = resolve_inventory(name=inventory_name, record_id=inventory_id)
    else:
        candidate_inventories = []
        for item in list_inventory_records():
            try:
                _resolve_vm_selection(str(item["id"]), tokens)
                candidate_inventories.append(item)
            except ApiError:
                continue
        _ensure(
            len(candidate_inventories) == 1,
            422 if not candidate_inventories else 409,
            "inventory_required" if not candidate_inventories else "ambiguous_inventory",
            "Job create requires --inventory/--inventory-id unless VM names resolve uniquely to one inventory",
            vm_tokens=tokens,
        )
        inventory = candidate_inventories[0]
    _ensure_hosts_reach_repository(inventory["id"], repository)
    vm_ids, vm_names = _resolve_vm_selection(str(inventory["id"]), tokens, auto_discover=True)
    _ensure_unique_vms(vm_ids, vm_names)
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup",
        "inventory_id": inventory["id"],
        "inventory_name": inventory["name"],
        "vm_ids": vm_ids,
        "vm_names": vm_names,
        "repo_id": repository["id"],
        "repo_name": repository["name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": _execution_schedule_next_run(active_full_schedule) if base_is_enabled else None,
        "synthetic_full_next_run_at": _execution_schedule_next_run(synthetic_full_schedule) if base_is_enabled else None,
        **verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedule_next_run(schedule, after=_parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    _ensure_job_transport(job)
    _ensure_job_guest_consistency(job, task_parameters)
    job["retry_count"], job["retry_interval_minutes"] = backup_retries.settings_from_request(payload, {}, creating=True)
    created = job_to_dto(_persist_canonical_job(job))
    warnings = _vm_state_warnings(str(inventory["id"]), vm_ids)
    return {**created, "warnings": warnings} if warnings else created


def create_backup_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = _schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    retention_days = _validate_retention_days(payload["retention_days"]) if payload.get("retention_days") is not None else 14
    retention_min_fulls = (
        _validate_retention_min_fulls(payload["retention_min_fulls"])
        if payload.get("retention_min_fulls") is not None
        else DEFAULT_RETENTION_MIN_FULLS
    )
    raw_gfs = payload.get("gfs")
    gfs = _validate_gfs_counts(raw_gfs if isinstance(raw_gfs, dict) else payload)
    gfs["enabled"] = _coerce_gfs_enabled(raw_gfs.get("enabled") if isinstance(raw_gfs, dict) else payload.get("gfs_enabled"))
    active_full_days = _normalize_day_list(payload.get("active_full_days") or ())
    synthetic_full_days = _normalize_day_list(payload.get("synthetic_full_days") or ())
    active_full_schedule = _daily_schedule_from_request(payload.get("active_full_schedule"), "active_full_schedule")
    synthetic_full_schedule = _daily_schedule_from_request(payload.get("synthetic_full_schedule"), "synthetic_full_schedule")
    if "active_full_schedule" in payload and not _schedule_weekdays(active_full_schedule):
        active_full_days = []
    if "synthetic_full_schedule" in payload and not _schedule_weekdays(synthetic_full_schedule):
        synthetic_full_days = []
    now = utc_now()
    active_full_schedule = _execution_schedule_with_state(
        "active_full_schedule",
        active_full_schedule,
        _requested_execution_schedule_state(payload, "active_full_schedule"),
        active_full_days,
        schedule,
        now,
    )
    synthetic_full_schedule = _execution_schedule_with_state(
        "synthetic_full_schedule",
        synthetic_full_schedule,
        _requested_execution_schedule_state(payload, "synthetic_full_schedule"),
        synthetic_full_days,
        schedule,
        now,
    )
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    task_parameters = payload.get("task_parameters") if isinstance(payload.get("task_parameters"), dict) else {}
    _ensure_encryption_key_strength(task_parameters)
    task_parameters = _validate_task_parameters(task_parameters)
    _ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    _ensure_ascii_name(name, field="Job name", code="invalid_job")
    _ensure_description_text(description, field="Job description", code="invalid_job")
    _ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    _ensure_full_backup_schedule(
        {
            "job_type": "backup-copy",
            "active_full_schedule": active_full_schedule,
            "active_full_days": active_full_days,
            "synthetic_full_schedule": synthetic_full_schedule,
            "synthetic_full_days": synthetic_full_days,
        }
    )
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": "backup-copy",
        "inventory_id": "",
        "inventory_name": "",
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": gfs,
        "active_full_days": active_full_days,
        "synthetic_full_days": synthetic_full_days,
        "active_full_schedule": active_full_schedule,
        "synthetic_full_schedule": synthetic_full_schedule,
        "active_full_next_run_at": _execution_schedule_next_run(active_full_schedule) if job_enabled else None,
        "synthetic_full_next_run_at": _execution_schedule_next_run(synthetic_full_schedule) if job_enabled else None,
        **verify_settings_from_request(payload, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedule_next_run(schedule, after=_parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    apply_copy_settings(job, payload, creating=True)
    return job_to_dto(_persist_canonical_job(job))


def create_replication_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = _schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    base_is_enabled = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else base_is_enabled
    description = str(payload.get("description") or "").strip()
    _ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    _ensure_ascii_name(name, field="Job name", code="invalid_job")
    _ensure_description_text(description, field="Job description", code="invalid_job")
    _ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": replication_service.REPLICATION_JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedule_next_run(schedule, after=_parse_dt(now)).isoformat() if schedule and base_is_enabled else None
        ),
        "last_run_at": None,
        "last_session_id": None,
        "replica": {},
        "run_pending": False,
    }
    replication_service.apply_replication_settings(job, payload, creating=True)
    return job_to_dto(_persist_canonical_job(job))


def create_config_backup_job(payload: dict[str, Any]) -> dict[str, Any]:
    """A job that exports the catalog into the root of its repositories on its schedule, keeping two copies."""
    name = str(payload.get("name") or "")
    raw_schedule = payload.get("schedule")
    schedule = _schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else None
    schedule_runs = isinstance(schedule, dict) and bool(schedule.get("enabled", True))
    job_enabled = bool(payload.get("enabled", True)) if not isinstance(schedule, dict) else schedule_runs
    description = str(payload.get("description") or "").strip()
    _ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    _ensure_ascii_name(name, field="Job name", code="invalid_job")
    _ensure_description_text(description, field="Job description", code="invalid_job")
    _ensure(
        not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)),
        409,
        "job_name_exists",
        "Job name already exists",
        name=name,
    )
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": config_backups.JOB_TYPE,
        "schedule": schedule,
        "description": description,
        "task_parameters": {},
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": (
            schedule_next_run(schedule, after=_parse_dt(now)).isoformat() if schedule and schedule_runs else None
        ),
        "last_run_at": None,
        "last_session_id": None,
    }
    config_backups.apply_config_backup_settings(job, payload, creating=True)
    return job_to_dto(_persist_canonical_job(job))


def create_copy_job(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "")
    source_job = resolve_job(
        name=payload.get("source") or payload.get("source_job"),
        record_id=payload.get("source_id") or payload.get("source_job_id"),
    )
    _ensure(
        not config_backups.is_config_backup_job(source_job),
        422,
        "invalid_job",
        f"{source_job.get('name')} is a config-backup job, which is not copied: create another with "
        "abr job create-config-backup",
    )
    repository_selector_name = payload.get("repo") or payload.get("repository")
    repository_selector_id = payload.get("repo_id") or payload.get("repository_id")
    repository = resolve_repository(name=repository_selector_name, record_id=repository_selector_id) if (repository_selector_name or repository_selector_id) else None
    raw_schedule = payload.get("schedule")
    schedule = _schedule_from_request(raw_schedule) if raw_schedule not in (None, "") else _json_clone(source_job.get("schedule"))
    enabled_override = payload.get("enabled")
    if isinstance(schedule, dict) and enabled_override is not None:
        schedule["enabled"] = bool(enabled_override)
    job_enabled = bool(enabled_override) if enabled_override is not None else (
        bool(schedule.get("enabled", True)) if isinstance(schedule, dict) else True
    )
    if "retention_days" in payload:
        retention_days = _validate_retention_days(payload["retention_days"])
    else:
        raw_retention_days = source_job.get("retention_days")
        retention_days = int(raw_retention_days) if raw_retention_days is not None else 14
    if payload.get("retention_min_fulls") is not None:
        retention_min_fulls = _validate_retention_min_fulls(payload["retention_min_fulls"])
    else:
        retention_min_fulls = stored_retention_min_fulls(source_job)
    description = str(payload.get("description") or source_job.get("description") or "").strip()
    _ensure(bool(name.strip()), 422, "invalid_job", "Job name is required")
    _ensure_ascii_name(name, field="Job name", code="invalid_job")
    _ensure_description_text(description, field="Job description", code="invalid_job")
    _ensure(retention_days > 0, 422, "invalid_job", "retention-days must be greater than 0")
    _ensure(not any(str(existing.get("name") or "").lower() == name.lower() for existing in catalog_records(JOBS)), 409, "job_name_exists", "Job name already exists", name=name)
    source_gfs = source_job.get("gfs") if isinstance(source_job.get("gfs"), dict) else {"weekly": 0, "monthly": 0, "yearly": 0, "enabled": True}
    source_task_parameters = source_job.get("task_parameters") if isinstance(source_job.get("task_parameters"), dict) else {}
    now = utc_now()
    job = {
        "id": str(uuid4()),
        "name": name,
        "job_type": source_job["job_type"],
        "inventory_id": source_job["inventory_id"],
        "inventory_name": source_job["inventory_name"],
        "vm_ids": list(source_job.get("vm_ids") or []),
        "vm_names": list(source_job.get("vm_names") or []),
        "source_job_id": source_job.get("source_job_id") or (source_job["id"] if source_job["job_type"] == "backup-copy" else ""),
        "source_job_name": source_job.get("source_job_name") or (source_job["name"] if source_job["job_type"] == "backup-copy" else ""),
        "repo_id": repository["id"] if repository is not None else source_job["repo_id"],
        "repo_name": repository["name"] if repository is not None else source_job["repo_name"],
        "schedule": schedule,
        "retention_days": retention_days,
        "retention_min_fulls": retention_min_fulls,
        "gfs": {
            "weekly": int(source_gfs.get("weekly") or 0),
            "monthly": int(source_gfs.get("monthly") or 0),
            "yearly": int(source_gfs.get("yearly") or 0),
            "enabled": _coerce_gfs_enabled(source_gfs.get("enabled")),
        },
        "active_full_days": list(source_job.get("active_full_days") or []),
        "synthetic_full_days": list(source_job.get("synthetic_full_days") or []),
        "active_full_schedule": _json_clone(source_job.get("active_full_schedule")),
        "synthetic_full_schedule": _json_clone(source_job.get("synthetic_full_schedule")),
        "verify_schedule": _json_clone(source_job.get("verify_schedule")),
        "verify_whole_chain_every": int(source_job.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY),
        **verify_settings_from_request(payload, source_job, job_enabled=job_enabled),
        "description": description,
        "task_parameters": dict(source_task_parameters),
        "storage_layout": STORAGE_LAYOUT_BY_ID,
        "enabled": job_enabled,
        "status": "active" if job_enabled else "disabled",
        "created_at": now,
        "updated_at": now,
        "next_incremental_run_at": schedule_next_run(schedule, after=_parse_dt(now)).isoformat() if schedule and bool(schedule.get("enabled", True)) else None,
        "last_run_at": None,
        "last_session_id": None,
    }
    if not job["source_job_id"]:
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
    if source_job["job_type"] == "backup-copy":
        for key in (
            "copy_mode",
            "source_job_ids",
            "source_job_names",
            "source_repository_ids",
            "source_repository_names",
            "run_after_job_id",
            "run_after_job_name",
            "retry_count",
            "retry_interval_minutes",
        ):
            job[key] = _json_clone(source_job.get(key))
        job.pop("source_job_id", None)
        job.pop("source_job_name", None)
        apply_copy_settings(job, {"repo_id": job["repo_id"]}, creating=False)
    return job_to_dto(_persist_canonical_job(job))


def _schedule_weekdays(schedule: Any) -> list[str]:
    if not isinstance(schedule, dict) or str(schedule.get("kind") or "") != "weekly":
        return []
    return _normalize_day_list(schedule.get("weekdays") or [])


def _retune_weekly_schedule(schedule: Any, days: list[str]) -> dict[str, Any] | None:
    if not isinstance(schedule, dict) or str(schedule.get("kind") or "") != "weekly":
        return schedule
    if not days:
        return None
    return dict(schedule, weekdays=list(days))


def _touches_full_backup_policy(payload: dict[str, Any]) -> bool:
    if payload.get("retention_days") is not None:
        return True
    for schedule_key, days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key in payload:
            return True
        if payload.get(days_key) is not None:
            return True
        if payload.get(_execution_schedule_state_key(schedule_key)) is not None:
            return True
    return False


def _schedule_runs(schedule: Any) -> bool | None:
    if not isinstance(schedule, dict):
        return None
    return bool(schedule.get("enabled", True))


def _base_schedule_is_enabled(job: dict[str, Any]) -> bool:
    schedule = job.get("schedule")
    return isinstance(schedule, dict) and bool(schedule.get("enabled", True))


def _job_has_a_schedule(job: dict[str, Any]) -> bool:
    if isinstance(job.get("schedule"), dict):
        return True
    return any(
        isinstance(job.get(schedule_key), dict)
        for schedule_key, _days_key, _next_run_key in EXECUTION_SCHEDULE_FIELDS
    )


def _job_is_enabled(job: dict[str, Any]) -> bool:
    stored = job.get("enabled")
    if isinstance(stored, bool):
        return stored
    schedule = job.get("schedule")
    if isinstance(schedule, dict):
        return bool(schedule.get("enabled", True))
    return True


def edit_job_record(job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    current = resolve_job(record_id=job_id)
    updated = _json_clone(current)
    was_enabled = _job_is_enabled(updated)
    changed = False
    if "enabled" in payload and payload["enabled"] is not None:
        runs = bool(payload["enabled"])
        updated["enabled"] = runs
        changed = True
        if payload.get("schedule") is None and _schedule_runs(updated.get("schedule")) not in (None, runs):
            updated["schedule"] = dict(updated["schedule"], enabled=runs)
            updated["next_incremental_run_at"] = _execution_schedule_next_run(updated["schedule"])
    if payload.get("name"):
        new_name = str(payload["name"])
        _ensure(bool(new_name.strip()), 422, "invalid_job", "Job name must not be empty")
        _ensure_ascii_name(new_name, field="Job name", code="invalid_job")
        for existing_id, existing in catalog_entries(JOBS):
            if existing_id == job_id:
                continue
            if str(existing.get("name") or "").lower() == new_name.lower():
                raise api_error(409, "job_name_exists", "Job name already exists", name=new_name)
        updated["name"] = new_name
        changed = True
    if "schedule" in payload and payload["schedule"] is None:
        updated["schedule"] = None
        updated["schedule_summary"] = None
        updated["next_incremental_run_at"] = None
        changed = True
    if "schedule" in payload and payload["schedule"] is not None:
        previously_ran = _schedule_runs(updated.get("schedule"))
        updated["schedule"] = _schedule_from_request(payload["schedule"])
        updated["next_incremental_run_at"] = schedule_next_run(updated["schedule"], after=_now_utc()).isoformat() if bool(updated["schedule"].get("enabled", True)) else None
        if "enabled" not in payload and _schedule_runs(updated["schedule"]) != previously_ran:
            updated["enabled"] = bool(updated["schedule"].get("enabled", True))
        changed = True
    if "retention_days" in payload and payload["retention_days"] is not None:
        updated["retention_days"] = _validate_retention_days(payload["retention_days"])
        changed = True
    if payload.get("retention_min_fulls") is not None:
        updated["retention_min_fulls"] = _validate_retention_min_fulls(payload["retention_min_fulls"])
        changed = True
    gfs_enabled_given = payload.get("gfs_enabled") is not None
    if gfs_enabled_given or any(key in payload for key in ("gfs_weekly", "gfs_monthly", "gfs_yearly")):
        current_gfs = updated.get("gfs") if isinstance(updated.get("gfs"), dict) else {}
        new_gfs = _validate_gfs_counts(
            {
                "weekly": payload.get("gfs_weekly", current_gfs.get("weekly", 0)),
                "monthly": payload.get("gfs_monthly", current_gfs.get("monthly", 0)),
                "yearly": payload.get("gfs_yearly", current_gfs.get("yearly", 0)),
            }
        )
        # `gfs_enabled` toggles protection on/off independently of the counts
        # above — omit it to leave the job's current enabled state untouched.
        new_gfs["enabled"] = bool(payload["gfs_enabled"]) if gfs_enabled_given else _coerce_gfs_enabled(current_gfs.get("enabled"))
        updated["gfs"] = new_gfs
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if schedule_key not in payload:
            continue
        schedule_value = _daily_schedule_from_request(payload[schedule_key], schedule_key)
        updated[schedule_key] = schedule_value
        updated[next_run_key] = _execution_schedule_next_run(schedule_value)
        updated[days_key] = _schedule_weekdays(schedule_value)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        if days_key not in payload or payload[days_key] is None:
            continue
        days = _normalize_day_list(payload[days_key])
        updated[days_key] = days
        retuned = _retune_weekly_schedule(updated.get(schedule_key), days)
        if retuned != updated.get(schedule_key):
            updated[schedule_key] = retuned
            updated[next_run_key] = _execution_schedule_next_run(retuned)
        changed = True
    for schedule_key, days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
        state = _requested_execution_schedule_state(payload, schedule_key)
        if state is None:
            continue
        schedule_value = _execution_schedule_with_state(
            schedule_key,
            updated.get(schedule_key),
            state,
            updated.get(days_key),
            updated.get("schedule"),
            updated.get("created_at"),
        )
        changed = True
        if schedule_value == updated.get(schedule_key):
            continue
        updated[schedule_key] = schedule_value
        updated[next_run_key] = _execution_schedule_next_run(schedule_value)
    if "description" in payload:
        description = str(payload.get("description") or "").strip()
        _ensure_description_text(description, field="Job description", code="invalid_job")
        updated["description"] = description
        changed = True
    if updated["job_type"] == config_backups.JOB_TYPE:
        foreign = sorted(
            key
            for key, value in payload.items()
            if value is not None and key not in config_backups.EDITABLE_FIELDS
        )
        _ensure(
            not foreign,
            422,
            "invalid_job",
            f"{', '.join(foreign)} do not apply to config-backup job {updated.get('name')}: it takes a schedule, "
            "its repositories and its password",
        )
        changed = config_backups.apply_config_backup_settings(updated, payload, creating=False) or changed
        with CATALOG_LOCK:
            return _finish_job_edit(updated, payload, changed, was_enabled)
    if any(key in payload and (key == "verify_schedule" or payload[key] is not None) for key in VERIFY_SETTING_KEYS):
        _ensure(
            updated["job_type"] in BACKUP_KEEPING_JOB_TYPES,
            422,
            "invalid_job",
            f"A verify schedule applies to backup and backup copy jobs, and {updated.get('name')} is a replication job",
        )
        updated.update(verify_settings_from_request(payload, updated, job_enabled=_job_is_enabled(updated)))
        changed = True
    if "task_parameters" in payload and payload["task_parameters"] is not None:
        _ensure(isinstance(payload["task_parameters"], dict), 422, "invalid_job", "task_parameters must be an object")
        stored_parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
        _ensure_encryption_key_strength(payload["task_parameters"], _known_encryption_keys(stored_parameters))
        merged = _merge_task_parameters(stored_parameters, payload["task_parameters"])
        updated["task_parameters"] = _validate_task_parameters(merged, previous=stored_parameters)
        changed = True
    retries = ("retry_count", "retry_interval_minutes")
    if updated["job_type"] == "backup" and any(payload.get(key) is not None for key in retries):
        updated["retry_count"], updated["retry_interval_minutes"] = backup_retries.settings_from_request(payload, current, creating=False)
        changed = True
    copy_only = [
        key for key in COPY_JOB_FIELDS if payload.get(key) is not None and not (updated["job_type"] == "backup" and key in retries)
    ]
    _ensure(
        updated["job_type"] == "backup-copy" or not copy_only,
        422,
        "invalid_job",
        f"{', '.join(copy_only)} apply to backup copy jobs only, and {updated.get('name')} is a "
        f"{'replication' if updated['job_type'] == replication_service.REPLICATION_JOB_TYPE else 'backup'} job",
    )
    replication_only = [
        key for key in replication_service.SETTING_KEYS if key not in COPY_SHARED_KEYS and payload.get(key) is not None
    ]
    _ensure(
        updated["job_type"] == replication_service.REPLICATION_JOB_TYPE or not replication_only,
        422,
        "invalid_job",
        f"{', '.join(replication_only)} apply to replication jobs only, and {updated.get('name')} is a "
        f"{'backup copy' if updated['job_type'] == 'backup-copy' else 'backup'} job",
    )
    if updated["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        changed = replication_service.apply_replication_settings(updated, payload, creating=False) or changed
        with CATALOG_LOCK:
            replication_service.keep_run_state(updated)
            return _finish_job_edit(updated, payload, changed, was_enabled)
    backup_only = [key for key in ("inventory", "inventory_id") if payload.get(key) is not None]
    _ensure(
        updated["job_type"] == "backup" or not backup_only,
        422,
        "invalid_job",
        f"{', '.join(backup_only)} apply to backup jobs only: backup copy job {updated.get('name')} reads the VMs of its sources",
    )
    vm_warnings: list[str] = []
    if updated["job_type"] == "backup":
        if "repo" in payload or "repo_id" in payload:
            repository = resolve_repository(name=payload.get("repo"), record_id=payload.get("repo_id"))
            updated["repo_id"] = repository["id"]
            updated["repo_name"] = repository["name"]
            changed = True
        if "inventory" in payload or "inventory_id" in payload:
            inventory = resolve_inventory(name=payload.get("inventory"), record_id=payload.get("inventory_id"))
            updated["inventory_id"] = inventory["id"]
            updated["inventory_name"] = inventory["name"]
            changed = True
        if "vms" in payload and payload["vms"] is not None:
            tokens = payload["vms"] if isinstance(payload["vms"], list) else _split_csv(str(payload["vms"]))
            vm_ids, vm_names = _resolve_vm_selection(str(updated["inventory_id"]), tokens, auto_discover=True)
            _ensure_unique_vms(vm_ids, vm_names)
            replication_service.ensure_source_job_free(
                current,
                removed_vm_ids=[str(vm_id) for vm_id in current.get("vm_ids") or [] if str(vm_id) not in vm_ids],
            )
            updated["vm_ids"] = vm_ids
            updated["vm_names"] = vm_names
            updated["vm_reassignments"] = []
            vm_warnings = _vm_state_warnings(str(updated["inventory_id"]), vm_ids)
            changed = True
        if any(key in payload for key in ("repo", "repo_id", "inventory", "inventory_id")):
            _ensure_hosts_reach_repository(updated["inventory_id"], resolve_repository(record_id=updated["repo_id"]))
    else:
        changed = apply_copy_settings(updated, payload, creating=False) or changed
    if _touches_full_backup_policy(payload):
        _ensure_full_backup_schedule(updated)
    _ensure_job_guest_consistency(updated, payload.get("task_parameters"), current.get("task_parameters"))
    edited = _finish_job_edit(updated, payload, changed, was_enabled)
    return {**edited, "warnings": vm_warnings} if vm_warnings else edited


def session_transport_parameters(inventory: dict[str, Any] | None, job: dict[str, Any] | None = None) -> dict[str, str]:
    """The transport, VDDK library and where each comes from, as the session records them when it is created."""
    if not isinstance(inventory, dict) or inventory_type_from_record(inventory) != "vsphere":
        return {}
    return disk_transport.session_parameters(inventory, job)


def _ensure_job_transport(job: dict[str, Any]) -> None:
    override = disk_transport.job_transport(job)
    if override is None:
        return
    _ensure(
        str(job.get("job_type") or "backup") == "backup",
        422,
        "invalid_job",
        f"transport applies to backup jobs; {job.get('name')} uses the transport of its target inventory",
    )
    inventory = HYPERVISORS.get(str(job.get("inventory_id") or ""))
    _ensure(
        isinstance(inventory, dict) and inventory_type_from_record(inventory) == "vsphere",
        422,
        "invalid_job",
        f"transport applies to jobs of a vSphere inventory, and {job.get('inventory_name')} is not one",
    )
    access = disk_transport.resolve_access(inventory, job)
    library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
    problem = disk_transport.transport_problem(override, library=library)
    _ensure(problem is None, 503, "transport_unavailable", str(problem), transport=override)


def _ensure_job_guest_consistency(job: dict[str, Any], requested: Any, stored: dict[str, Any] | None = None) -> None:
    asked = requested.get("hyperv_consistency") if isinstance(requested, dict) else None
    if asked is None or _inventory_is_hyperv(job.get("inventory_id")):
        return
    kept = (stored or {}).get("hyperv_consistency")
    if kept is not None and str(asked).strip().lower() == str(kept).strip().lower():
        return
    _ensure(
        False,
        422,
        "invalid_job",
        f"guest consistency applies to jobs of a Hyper-V inventory, and {job.get('inventory_name') or job.get('name')} is not one",
    )


def recovered_job_unconfirmed(job: dict[str, Any] | None) -> bool:
    """A job a rebuild or an import recreated from the manifests or the job definitions, whose settings no admin has
    confirmed yet: it stays disabled and its retention deletes nothing until it is enabled."""
    recovered = job.get("recovered") if isinstance(job, dict) else None
    return (
        isinstance(recovered, dict)
        and recovered.get("source") in {"manifest", "job-definitions"}
        and not recovered.get("confirmed")
    )


def _recovered_from(job: dict[str, Any]) -> str:
    """Where a recovered job's settings came from, for the refusals that name it."""
    if (job.get("recovered") or {}).get("source") == "job-definitions":
        return "from the job definitions of a repository"
    return "from the manifests of its sessions"


def _confirm_recovered_job(updated: dict[str, Any], payload: dict[str, Any], was_enabled: bool) -> None:
    """Enabling a job recreated from the manifests confirms its settings, once it has what a run needs."""
    if not recovered_job_unconfirmed(updated):
        return
    recovered = dict(updated["recovered"])
    if payload.get("retention_days") is not None:
        recovered["retention_set"] = True
    updated["recovered"] = recovered
    if was_enabled or not _job_is_enabled(updated):
        return
    name = updated.get("name")
    inventory = HYPERVISORS.get(str(updated.get("inventory_id") or ""))
    _ensure(
        isinstance(inventory, dict) and str(inventory.get("status") or "") != "placeholder",
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {_recovered_from(updated)}, and its inventory is not complete: give the "
        "inventory its address and credentials with abr inventory edit first",
        inventory_id=updated.get("inventory_id"),
    )
    _ensure(
        bool(recovered.get("retention_set")),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated from the manifests of its sessions, so its retention is a default: give it with "
        "--retention-days when enabling it, so that retention keeps what it should",
    )
    parameters = updated.get("task_parameters") if isinstance(updated.get("task_parameters"), dict) else {}
    _ensure(
        not parameters.get("encryption_enabled") or bool(str(parameters.get("encryption_key") or "").strip()),
        409,
        "recovered_job_not_ready",
        f"Job {name} was recreated {_recovered_from(updated)} and encrypts its backups: give it its current "
        "encryption key first",
    )
    recovered["confirmed"] = True
    recovered["confirmed_at"] = utc_now()
    updated["recovered"] = recovered


def _finish_job_edit(updated: dict[str, Any], payload: dict[str, Any], changed: bool, was_enabled: bool) -> dict[str, Any]:
    _ensure(changed, 422, "invalid_job", "job edit requires at least one editable option")
    _confirm_recovered_job(updated, payload, was_enabled)
    if "vsphere_transport" in (payload.get("task_parameters") or {}) or payload.get("inventory") or payload.get("inventory_id"):
        _ensure_job_transport(updated)
    updated["updated_at"] = utc_now()
    if updated.get("schedule"):
        updated["schedule_summary"] = _render_schedule_summary(updated["schedule"])
        if not bool(updated["schedule"].get("enabled", True)):
            updated["next_incremental_run_at"] = None
    else:
        updated["next_incremental_run_at"] = None
    is_enabled = _job_is_enabled(updated)
    if not is_enabled:
        updated["next_incremental_run_at"] = None
    if not is_enabled:
        updated["status"] = "disabled"
    elif _job_has_a_schedule(updated):
        updated["status"] = "active"
    else:
        updated["status"] = "planned"
    if was_enabled and not is_enabled:
        for _schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = None
        updated["verify_next_run_at"] = None
    elif is_enabled and not was_enabled:
        for schedule_key, _days_key, next_run_key in EXECUTION_SCHEDULE_FIELDS:
            updated[next_run_key] = _execution_schedule_next_run(updated.get(schedule_key))
        updated["next_incremental_run_at"] = _execution_schedule_next_run(updated.get("schedule"))
        updated["verify_next_run_at"] = _execution_schedule_next_run(updated.get("verify_schedule"))
    return job_to_dto(_persist_canonical_job(updated))


def delete_job_record(job_id: str, *, delete_replica: bool = False) -> dict[str, Any]:
    job = _find_by_id(catalog_records(JOBS), job_id, label="Job")
    is_replication = str(job.get("job_type") or "") == replication_service.REPLICATION_JOB_TYPE
    _ensure(
        is_replication or not delete_replica,
        422,
        "invalid_job",
        f"--delete-replica applies to replication jobs only, and {job.get('name')} is not one",
    )
    # The same sessions the job's active_session_count counts, so the console's
    # disabled Delete and this refusal agree (a "pending" task is queued too).
    active = _active_sessions_for_job(str(job.get("id") or job_id))
    if active:
        raise api_error(
            409,
            "job_has_active_sessions",
            "Job cannot be deleted while sessions are queued or running",
            session_id=active[0]["id"],
        )
    if str(job.get("job_type") or "backup") == "backup":
        replication_service.ensure_source_job_free(job)
    ensure_job_not_used_by_copies(job)
    removed = replication_service.delete_replica(normalize_job_record(job)) if delete_replica else None
    _keep_job_name_on_sessions(job)
    delete_job(job_id)
    result: dict[str, Any] = {"id": str(job.get("id") or job_id), "deleted": True}
    if removed is not None:
        result.update(removed)
        name = removed["replica_vm_name"]
        if removed["replica_deleted"]:
            result["message"] = f"Deleted the job and its replica {name}"
        elif name:
            result["message"] = f"Deleted the job; its replica {name} was not on the target any more"
        else:
            result["message"] = "Deleted the job; it had not created a replica yet"
        if removed.get("kept_vms"):
            result["message"] += (
                f". Kept {', '.join(removed['kept_vms'])}: it carries this job's mark but is a copy of the finished "
                "replica or is powered on, so it is not removed"
            )
        if removed["files_left"]:
            result["message"] += f". Could not delete {', '.join(removed['files_left'])}; remove them by hand"
    return result


def _chain_id_for_point(job_id: str | None, vm_id: str | None, repository_id: str | None) -> str:
    return f"backup::{job_id or '-'}::{vm_id or '-'}::{repository_id or '-'}"


def _backup_points_raw() -> list[dict[str, Any]]:
    return [dict(item) for item in catalog_records(BACKUPS)]


def normalize_backup_point(record: dict[str, Any]) -> dict[str, Any]:
    point = _json_clone(record)
    origin = point.get("origin") if isinstance(point.get("origin"), dict) else {}
    source = point.get("source") if isinstance(point.get("source"), dict) else {}
    placements = point.get("placements") if isinstance(point.get("placements"), list) else []
    placement = next((item for item in placements if isinstance(item, dict)), {})
    job_id = str(point.get("job_id") or origin.get("job_id") or "")
    vm_id = str(point.get("vm_id") or source.get("vm_external_id") or source.get("resource_external_id") or "")
    repository_id = str(point.get("repository_id") or placement.get("repository_id") or "")
    execution_type = str(point.get("execution_type") or point.get("resolved_backup_type") or point.get("backup_mode") or "")
    if execution_type.lower() == "incremental":
        execution_type = "Incremental"
    elif execution_type.lower() in {"full", "activefull", "active_full", "active-full"}:
        execution_type = "ActiveFull"
    elif execution_type.lower() in {"syntheticfull", "synthetic_full", "synthetic-full"}:
        execution_type = "SyntheticFull"
    execution_reason = str(point.get("execution_reason") or point.get("resolved_backup_reason") or "")
    full_backup = execution_type in {"ActiveFull", "SyntheticFull"} or bool(point.get("full_backup"))
    point["id"] = str(point.get("id") or uuid4())
    point["job_id"] = job_id or None
    point["job_name"] = _current_name(JOBS, job_id) or str(point.get("job_name") or origin.get("job_name") or "")
    point["vm_id"] = vm_id or None
    point["vm_name"] = str(point.get("vm_name") or source.get("vm_name") or source.get("resource_name") or vm_id or "")
    point["inventory_id"] = str(point.get("inventory_id") or source.get("hypervisor_id") or "")
    point["inventory_name"] = _current_name(HYPERVISORS, point["inventory_id"]) or str(
        point.get("inventory_name") or source.get("hypervisor_name") or ""
    )
    point["repository_id"] = repository_id or None
    point["repository_name"] = _repository_name_for(repository_id) or str(
        point.get("repository_name") or placement.get("repository_name") or ""
    )
    for item in placements:
        if isinstance(item, dict):
            item["repository_name"] = _repository_name_for(str(item.get("repository_id") or "")) or item.get("repository_name")
    point["repository_type"] = str(point.get("repository_type") or placement.get("repository_type") or "")
    point["execution_type"] = execution_type or ("ActiveFull" if full_backup else "Incremental")
    point["execution_reason"] = execution_reason or ("StandardIncremental" if point["execution_type"] == "Incremental" else "")
    point["full_backup"] = full_backup
    point["created_at"] = str(point.get("created_at") or origin.get("created_at") or utc_now())
    point["status"] = str(point.get("status") or "available")
    point["gfs_marks"] = point.get("gfs_marks") if isinstance(point.get("gfs_marks"), dict) else {"weekly": False, "monthly": False, "yearly": False}
    point["gfs_protected"] = bool(point.get("gfs_protected") or any(bool(value) for value in point["gfs_marks"].values()))
    point["parent_point_id"] = point.get("parent_point_id")
    point["segment_id"] = str(point.get("segment_id") or (point["id"] if point["full_backup"] else ""))
    point["chain_id"] = str(point.get("chain_id") or _chain_id_for_point(job_id or None, vm_id or None, repository_id or None))
    point["artifact"] = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    point["placements"] = placements
    return point


def normalized_backup_points() -> list[dict[str, Any]]:
    items = [normalize_backup_point(item) for item in _backup_points_raw()]
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return items


def grouped_backup_points() -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in normalized_backup_points():
        grouped[str(point.get("chain_id") or "")].append(point)
    return grouped


def _points_for_job_vm_repo(job_id: str, vm_id: str, repository_id: str | None) -> list[dict[str, Any]]:
    chain_id = _chain_id_for_point(job_id, vm_id, repository_id)
    return [point for point in grouped_backup_points().get(chain_id, []) if point.get("status") not in POINTS_LEAVING]


def _latest_successful_point(job_id: str, vm_id: str, repository_id: str | None) -> dict[str, Any] | None:
    points = [
        point
        for point in _points_for_job_vm_repo(job_id, vm_id, repository_id)
        if str(point.get("status") or "") in {"available", "completed", "healthy"}
    ]
    return points[-1] if points else None


def _encryption_differs_from_point(job: dict[str, Any], point: dict[str, Any]) -> bool:
    parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
    current_key = str(parameters.get("encryption_key") or "").strip()
    current_enabled = bool(parameters.get("encryption_enabled")) and bool(current_key)
    previous_enabled = bool(point.get("encryption_enabled"))
    previous_key = str(point.get("encryption_key") or "").strip()
    if current_enabled != previous_enabled:
        return True
    if not current_enabled:
        return False
    if not previous_key:
        return False
    return current_key != previous_key


def _point_manifest(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    return session_manifests.point_manifest(point)


def _chain_base_mismatches(job_id: str, vm_id: str, repository_id: str | None) -> list[str]:
    from python.srv.plugins.vcenter.vcenter_backup import VCenterBackupError, _resolve_parent_disk_entry

    segments = _segment_points(_points_for_job_vm_repo(job_id, vm_id, repository_id))
    points = segments[-1] if segments else []
    by_id = {str(point.get("id") or ""): point for point in points}
    mismatched: list[str] = []
    for point in points:
        parent = by_id.get(str(point.get("parent_point_id") or ""))
        if parent is None or str(point.get("execution_type") or "") != "Incremental":
            continue
        parent_manifest = _point_manifest(parent)
        for disk in _point_manifest(point).get("disks") or []:
            if not isinstance(disk, dict):
                continue
            base = str(disk.get("previous_change_id") or "").strip()
            try:
                parent_disk = _resolve_parent_disk_entry(
                    parent_manifest,
                    datastore_path=str(disk.get("datastore_path") or ""),
                    uuid=str(disk.get("uuid") or ""),
                    index=int(disk.get("index") or 0),
                )
            except (VCenterBackupError, TypeError, ValueError):
                parent_disk = None
            expected = str((parent_disk or {}).get("change_id") or (parent_disk or {}).get("next_change_id") or "").strip()
            if base and base != "*" and expected and base != expected:
                mismatched.append(str(point.get("id") or ""))
                break
    return mismatched


def _chain_base_mismatch_message(points: list[str]) -> str:
    return (
        "This job's backup chain holds incremental backups that were taken on another job's backup of the same "
        f"VM (restore points {', '.join(points)}), so they can miss changes and restore stale or damaged data. "
        "This run is an active full that starts a clean chain."
    )


def resolve_job_execution(
    job: dict[str, Any],
    *,
    vm_id: str,
    force_full: bool,
    force_synthetic: bool = False,
    now: datetime | None = None,
    scheduled_type: str | None = None,
) -> tuple[str, str]:
    current = now or _now_utc()
    repository = resolve_repository(record_id=str(job.get("repo_id") or "")) if job.get("repo_id") else {}
    if force_synthetic:
        _ensure(
            repository_supports_synthetic(repository),
            422,
            "invalid_job",
            f"Repository '{repository.get('name') or job.get('repo_name')}' cannot merge a backup chain, "
            "so a synthetic full cannot be run against it",
            repository_id=job.get("repo_id"),
        )
        damaged = damaged_chain_points(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
        _ensure(
            not damaged,
            422,
            "chain_cannot_be_merged",
            f"Verification found damaged data in the chain of job {job.get('name')} for this VM (restore point "
            f"{', '.join(damaged)}), so a synthetic full cannot merge it. Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=vm_id,
        )
        previous = _latest_successful_point(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
        _ensure(
            previous is None or not _encryption_differs_from_point(job, previous),
            422,
            "chain_cannot_be_merged",
            f"The encryption of job {job.get('name')} changed since its last backup of this VM (restore point "
            f"{(previous or {}).get('id')}), so a synthetic full cannot merge that chain: it was written with the "
            "earlier encryption setting. Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=vm_id,
        )
        return "SyntheticFull", "ForceSynthetic"
    if force_full:
        return "ActiveFull", "ForceFull"
    if damaged_chain_points(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None):
        return "ActiveFull", "DamagedChain"
    previous = _latest_successful_point(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None)
    if previous is None:
        return "ActiveFull", "FirstRun"
    if _encryption_differs_from_point(job, previous):
        return "ActiveFull", "EncryptionKeyChanged"
    if _chain_base_mismatches(str(job["id"]), vm_id, str(job.get("repo_id") or "") or None):
        return "ActiveFull", "ChainBaseMismatch"
    if scheduled_type == "ActiveFull":
        return "ActiveFull", "ActiveFullSchedule"
    if scheduled_type == "SyntheticFull":
        if repository and not repository_supports_synthetic(repository):
            return "ActiveFull", "RepositorySyntheticUnsupportedEscalatedToActive"
        return "SyntheticFull", "SyntheticFullSchedule"
    if scheduled_type == "Incremental":
        return "Incremental", "StandardIncremental"
    active_match = schedule_today_matches_days(job, list(job.get("active_full_days") or []), now=current)
    synthetic_match = schedule_today_matches_days(job, list(job.get("synthetic_full_days") or []), now=current)
    if active_match and synthetic_match:
        return "ActiveFull", "ActiveOverridesSynthetic"
    if active_match:
        return "ActiveFull", "ActiveFullWindow"
    if synthetic_match:
        if repository and not repository_supports_synthetic(repository):
            return "ActiveFull", "RepositorySyntheticUnsupportedEscalatedToActive"
        return "SyntheticFull", "SyntheticFullWindow"
    return "Incremental", "StandardIncremental"


def damaged_chain_points(job_id: str, vm_id: str, repository_id: str | None) -> list[str]:
    points = _points_for_job_vm_repo(job_id, vm_id, repository_id)
    if not points or points[-1].get("status") != POINT_CORRUPT:
        return []
    damaged = [
        str(point.get("id") or "")
        for point in points
        if point.get("status") == POINT_CORRUPT and (point.get("corruption") or {}).get("kind") == "damaged"
    ]
    return damaged or [str(points[-1].get("id") or "")]


def execution_phases(execution_type: str, execution_reason: str) -> list[tuple[str, str]]:
    if execution_type != "SyntheticFull" or execution_reason == "ForceSynthetic":
        return [(execution_type, execution_reason)]
    return [
        ("Incremental", "SyntheticFullSourceIncrement"),
        (execution_type, execution_reason),
    ]


def refresh_queued_backup_decision(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS or parameters.get("requires_task_id"):
        return task
    queued_type = str(parameters.get("resolved_backup_type") or "")
    queued_reason = str(parameters.get("resolved_backup_reason") or "")
    if queued_reason in {"ForceFull", "ForceSynthetic"}:
        return task
    job = resolve_job(record_id=job_id)
    vm_id = str(task.get("resource_external_id") or "")
    has_point = _latest_successful_point(job_id, vm_id, str(job.get("repo_id") or "") or None) is not None
    if parameters.get("copy_job"):
        if queued_reason != "FirstRun" or not has_point:
            return task
        execution_type, execution_reason = resolve_job_execution(job, vm_id=vm_id, force_full=False)
        if execution_type == "SyntheticFull":
            execution_type, execution_reason = "Incremental", "StandardIncremental"
        return _record_refreshed_decision(task, parameters, (queued_type, queued_reason), (execution_type, execution_reason))
    if queued_reason == "FirstRun" and has_point:
        execution_type, execution_reason = resolve_job_execution(job, vm_id=vm_id, force_full=False)
        if execution_type == "SyntheticFull":
            execution_type, execution_reason = "Incremental", "StandardIncremental"
    elif queued_type in {"Incremental", "SyntheticFull"} and not has_point:
        execution_type, execution_reason = "ActiveFull", "FirstRun"
    else:
        execution_type, execution_reason = queued_type, queued_reason
    damaged = damaged_chain_points(job_id, vm_id, str(job.get("repo_id") or "") or None)
    if damaged and (execution_type != "ActiveFull" or execution_reason == "FirstRun"):
        execution_type, execution_reason = "ActiveFull", "DamagedChain"
    if damaged and execution_reason == "DamagedChain":
        warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
        if not any(isinstance(item, dict) and item.get("code") == "damaged_chain" for item in warnings):
            message = (
                f"Verification found damaged data in restore point {', '.join(damaged)} of this VM's chain, so this run "
                "takes an active full instead of building on it"
            )
            task["warnings"] = [*warnings, {"code": "damaged_chain", "message": message, "restore_point_ids": damaged}]
            _append_task_log(task, level="warn", message=message, component="session")
            LOGGER.warning("Backup session %s of job '%s', VM %s: %s", task.get("id"), job.get("name"), vm_id, message)
            if (execution_type, execution_reason) == (queued_type, queued_reason):
                persist_task(task)
    mismatched: list[str] = []
    if execution_type in {"Incremental", "SyntheticFull"} or execution_reason == "ChainBaseMismatch":
        mismatched = _chain_base_mismatches(job_id, vm_id, str(job.get("repo_id") or "") or None)
        if mismatched:
            execution_type, execution_reason = "ActiveFull", "ChainBaseMismatch"
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    if mismatched and not any(isinstance(item, dict) and item.get("code") == "chain_base_mismatch" for item in warnings):
        message = _chain_base_mismatch_message(mismatched)
        task["warnings"] = [*warnings, {"code": "chain_base_mismatch", "message": message, "restore_point_ids": mismatched}]
        _append_task_log(task, level="warn", message=message, component="session")
        LOGGER.warning("Backup session %s of job '%s', VM %s: %s", task.get("id"), job.get("name"), vm_id, message)
        if (execution_type, execution_reason) == (queued_type, queued_reason):
            persist_task(task)
    return _record_refreshed_decision(task, parameters, (queued_type, queued_reason), (execution_type, execution_reason))


def _record_refreshed_decision(
    task: dict[str, Any], parameters: dict[str, Any], queued: tuple[str, str], decided: tuple[str, str]
) -> dict[str, Any]:
    queued_type, queued_reason = queued
    execution_type, execution_reason = decided
    if decided == queued:
        return task
    parameters.update(
        {
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
            "backup_mode_request": "full" if execution_type in {"ActiveFull", "SyntheticFull"} else "auto",
            "incremental": execution_type == "Incremental",
            "synthetic_full": execution_type == "SyntheticFull",
            "active_full": execution_type == "ActiveFull",
        }
    )
    task["parameters"] = parameters
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    result.update({"resolved_backup_type": execution_type, "resolved_backup_reason": execution_reason})
    task["result"] = result
    _append_task_log(
        task,
        level="info",
        message=(
            f"Runs as {execution_type} ({execution_reason}), decided when it started: it was queued as "
            f"{queued_type} ({queued_reason}), and the backup chain has changed since"
        ),
        component="session",
    )
    persist_task(task)
    return task


def _vm_checked_by_plugin(task: dict[str, Any]) -> bool:
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or "")) or {}
    return inventory_type_from_record(hypervisor) == "proxmox-ve"


def bind_backup_parent(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS or parameters.get("copy_job"):
        return task
    binding: dict[str, Any] = {"parent_point_id": None, "parent_task_id": None, "parent_manifest_hint": None}
    previous = None
    if str(parameters.get("resolved_backup_type") or "") == "Incremental":
        job = resolve_job(record_id=job_id)
        previous = _latest_successful_point(
            job_id, str(task.get("resource_external_id") or ""), str(job.get("repo_id") or "") or None
        )
    if previous is not None:
        from python.srv.services import session_manifests

        origin = previous.get("origin") if isinstance(previous.get("origin"), dict) else {}
        artifact = previous.get("artifact") if isinstance(previous.get("artifact"), dict) else {}
        # The catalog keeps the parent's manifest from now on, recovered from the repository once if it lacks it
        session_manifests.point_manifest(previous)
        binding = {
            "parent_point_id": str(previous.get("id") or "") or None,
            "parent_task_id": str(origin.get("task_id") or "") or None,
            "parent_manifest_hint": str(artifact.get("manifest_path") or "") or None,
        }
    if all(parameters.get(key) == value for key, value in binding.items()):
        return task
    parameters.update(binding)
    task["parameters"] = parameters
    if previous is not None and not _vm_checked_by_plugin(task):
        _append_task_log(
            task,
            level="info",
            message=continues_chain_message(binding["parent_point_id"], binding["parent_task_id"]),
            component="session",
        )
    persist_task(task)
    return task


def _point_period_key(point: dict[str, Any], *, kind: str) -> str:
    created = _parse_dt(restore_point_taken_at(point))
    if kind == "weekly":
        iso_year, iso_week, _ = created.isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"
    if kind == "monthly":
        return f"{created.year:04d}-{created.month:02d}"
    return f"{created.year:04d}"


_GFS_FORCED_REASONS = {"ForceFull", "ForceSynthetic"}


def _gfs_forced(point: dict[str, Any]) -> bool:
    return str(point.get("execution_reason") or "") in _GFS_FORCED_REASONS


def _apply_gfs_marks(points: list[dict[str, Any]], gfs: dict[str, Any], *, kept_before: datetime | None = None) -> None:
    """Mark the full backups the GFS policy keeps, one a period. A period keeps the point it marked before. Where none
    is marked, a restore point a rebuild brought back that is older than kept_before, the retention window, is
    preferred: the old catalog kept it on purpose."""
    enabled = _coerce_gfs_enabled(gfs.get("enabled"))
    was_marked: dict[tuple[str, str], bool] = {}
    for point in points:
        marks = point.get("gfs_marks") if isinstance(point.get("gfs_marks"), dict) else {}
        for tier in ("weekly", "monthly", "yearly"):
            was_marked[(tier, str(point.get("id") or ""))] = bool(marks.get(tier))
        point["gfs_marks"] = {
            "weekly": bool(marks.get("weekly")),
            "monthly": bool(marks.get("monthly")),
            "yearly": bool(marks.get("yearly")),
        }
    full_points = [point for point in points if bool(point.get("full_backup"))]
    for key in ("weekly", "monthly", "yearly"):
        # A disabled policy suspends protection (counts stay configured for a later re-enable).
        count = int(gfs.get(key) or 0) if enabled else 0
        if count <= 0:
            for point in full_points:
                point["gfs_marks"][key] = False
            continue
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for point in full_points:
            grouped[_point_period_key(point, kind=key)].append(point)
        chosen = []
        for period_key, bucket in grouped.items():
            bucket.sort(key=lambda item: (str(restore_point_taken_at(item) or ""), str(item.get("id") or "")))
            candidates = [item for item in bucket if not _gfs_forced(item)] or bucket
            marked = [item for item in candidates if was_marked.get((key, str(item.get("id") or "")))]
            if not marked and kept_before is not None:
                marked = [
                    item
                    for item in reversed(candidates)
                    if item.get("recovered") and _parse_dt(restore_point_taken_at(item)) < kept_before
                ]
            chosen.append((period_key, marked[0] if marked else candidates[-1]))
        chosen.sort(key=lambda item: item[0], reverse=True)
        keep_ids = {entry["id"] for _period_key, entry in chosen[:count]}
        for point in full_points:
            point["gfs_marks"][key] = point["id"] in keep_ids
    for point in points:
        point["gfs_protected"] = any(bool(value) for value in point["gfs_marks"].values())


def _repository_storage_roots(repository: dict[str, Any] | None) -> list[Path]:
    if not isinstance(repository, dict):
        return []
    
    repo_type = str(repository.get("type") or "").strip().lower()

    if repo_type == "s3":
        return []
    
    roots: list[Path] = []
    repo_path_value = repository.get("path")

    if isinstance(repo_path_value, str) and repo_path_value:
        try:
            roots.append(Path(repo_path_value).expanduser().resolve())
        except OSError:
            pass

    return roots


def _find_overlapping_repository(candidate_path: str, *, exclude_id: str | None = None) -> dict[str, Any] | None:
    try:
        candidate = Path(candidate_path).expanduser().resolve()
    except OSError:
        return None
    
    for repo_id, repo in catalog_entries(REPOSITORIES):
        if repo_id == exclude_id:
            continue

        for root in _repository_storage_roots(repo):
            if candidate == root or root in candidate.parents or candidate in root.parents:
                return repo
    return None


def _s3_storage_key(config: dict[str, Any]) -> tuple[str, str, tuple[str, ...]]:
    endpoint = str(config.get("endpoint_url") or "").strip().rstrip("/").lower()
    prefix = str(config.get("prefix") or "").replace("\\", "/")
    return endpoint, str(config.get("bucket") or "").strip().lower(), tuple(part for part in prefix.split("/") if part)


def _find_overlapping_s3_repository(config: dict[str, Any], *, exclude_id: str | None = None) -> dict[str, Any] | None:
    endpoint, bucket, parts = _s3_storage_key(config)
    for repo_id, repo in catalog_entries(REPOSITORIES):
        if repo_id == exclude_id or str(repo.get("type") or "").lower() != "s3":
            continue
        other_endpoint, other_bucket, other_parts = _s3_storage_key(extract_s3_config(repo))
        if (other_endpoint, other_bucket) != (endpoint, bucket):
            continue
        shorter = min(len(parts), len(other_parts))
        if parts[:shorter] == other_parts[:shorter]:
            return repo
    return None


def _refuse_overlapping_s3_repository(config: dict[str, Any], *, exclude_id: str | None = None) -> None:
    conflict = _find_overlapping_s3_repository(config, exclude_id=exclude_id)
    if conflict is not None:
        raise api_error(
            409,
            "repository_path_overlaps",
            f"Bucket {config.get('bucket')} and prefix {config.get('prefix') or '(none)'} overlap with the storage of "
            f"repository {conflict.get('name')}: one is the same as or inside the other",
            conflicting_repository=conflict.get("name"),
            path=_build_s3_repository_path(config),
        )


def _resolve_owning_repository_id(path: Path) -> str | None:
    best_id: str | None = None
    best_depth = -1

    for repo_id, repo in catalog_entries(REPOSITORIES):
        for root in _repository_storage_roots(repo):
            if path == root or root in path.parents:
                depth = len(root.parts)

                if depth > best_depth:
                    best_depth = depth
                    best_id = repo_id
    return best_id


def _path_is_within_repository(path: Path, storage_roots: list[Path], repository_id: str | None) -> bool:
    if not storage_roots:
        return True
    
    if not any(path == root or root in path.parents for root in storage_roots):
        return False
    
    owner_id = _resolve_owning_repository_id(path)
    return owner_id is None or owner_id == repository_id


def _delete_backup_artifacts_from_point(point: dict[str, Any]) -> bool:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    point_repository_id = str(point.get("repository_id") or "")
    repository = REPOSITORIES.get(point_repository_id)

    if not isinstance(repository, dict):
        repository = None

    storage_roots = _repository_storage_roots(repository)
    paths = []
    manifest_abr_paths: set[str] = set()
    all_removed = True
    storage_refused = False

    for key in ("backup_root", "manifest_path"):
        value = artifact.get(key)
        if isinstance(value, str) and value:
            paths.append(Path(value))
    session_folder = _point_session_folder(point, repository)
    if session_folder is not None:
        paths.append(session_folder)
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        abr_path = str(disk.get("abr_path") or "").strip()
        abr_backup_name = str(disk.get("abr_backup_name") or "").strip()
        if repository is not None and abr_path and abr_backup_name:
            # Covers both local and S3 disks -- both are stored in the .abr
            # artifact format (see storage_tool.is_abr_repository). For local
            # disks this duplicates the backup_root rmtree below, which is
            # harmless; it's required for S3, where there is no local folder
            # to wipe.
            if not _path_is_within_repository(Path(abr_path).resolve(), storage_roots, point_repository_id):
                all_removed = False
                LOGGER.warning(
                    "Refusing to delete backup artifact outside repository storage root: point=%s repository_id=%s path=%s",
                    point.get("id"),
                    point.get("repository_id"),
                    abr_path,
                )
                continue
            manifest_abr_paths.add(abr_path)
            try:
                remove_disk_tool_backup(repository, abr_path, abr_backup_name, timeout=120)
            except StorageToolError:
                if _stored_backup_is_absent(repository, abr_path, abr_backup_name):
                    LOGGER.info(
                        "Backup artifact was already gone, counting it as deleted: point=%s path=%s name=%s",
                        point.get("id"),
                        abr_path,
                        abr_backup_name,
                    )
                else:
                    all_removed = False
                    storage_refused = True
                    LOGGER.warning(
                        "Failed to delete remote backup artifact: point=%s path=%s name=%s",
                        point.get("id"),
                        abr_path,
                        abr_backup_name,
                        exc_info=True,
                    )
            continue
        destination_path = disk.get("destination_path")
        if isinstance(destination_path, str) and destination_path:
            paths.append(Path(destination_path))

    if storage_refused and is_s3_repository(repository):
        return False

    for abr_path in manifest_abr_paths:
        try:
            remove_disk_tool_backup(repository, abr_path, "manifest", timeout=120)
        except StorageToolError:
            LOGGER.debug(
                "Ignoring manifest metadata cleanup failure for point %s path=%s",
                point.get("id"),
                abr_path,
                exc_info=True,
            )

    return _delete_local_point_paths(point, paths, storage_roots) and all_removed


def _point_session_folder(point: dict[str, Any], repository: dict[str, Any] | None) -> Path | None:
    """The session folder of a point in a file repository, from its record relative to the repository.

    None without one, so a point of a folder outside the repository never stands for the repository's own root.
    """
    from python.srv.services.session_manifests import storage_session

    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    session = str(artifact.get("session") or "").strip().strip("/")
    if not isinstance(repository, dict) or is_s3_repository(repository) or not session or ".." in session.split("/"):
        return None
    return Path(storage_session(repository, session))


def _point_chain_parent_folder(point: dict[str, Any]) -> Path | None:
    """The chain folder a restore point's session lies in, on this server."""
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    folder = _point_session_folder(point, repository)
    if folder is None:
        backup_root = str(artifact.get("backup_root") or "").strip()
        folder = Path(backup_root) if backup_root else None
    return folder.resolve().parent if folder is not None else None


def _delete_local_point_cache(point: dict[str, Any]) -> bool:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    paths = [
        Path(value)
        for value in (artifact.get("backup_root"), artifact.get("manifest_path"))
        if isinstance(value, str) and value
    ]
    session_folder = _point_session_folder(point, repository)
    if session_folder is not None:
        paths.append(session_folder)
    return _delete_local_point_paths(
        point, paths, _repository_storage_roots(repository if isinstance(repository, dict) else None)
    )


def _delete_local_point_paths(point: dict[str, Any], paths: list[Path], storage_roots: Any) -> bool:
    point_repository_id = str(point.get("repository_id") or "")
    all_removed = True
    for candidate in sorted({path.resolve() for path in paths if path.exists()}, key=lambda item: len(str(item)), reverse=True):
        if not _path_is_within_repository(candidate, storage_roots, point_repository_id):
            all_removed = False
            LOGGER.warning(
                "Refusing to delete backup artifact outside repository storage root: point=%s repository_id=%s path=%s",
                point.get("id"),
                point.get("repository_id"),
                candidate,
            )
            continue
        try:
            if candidate.is_dir():
                shutil.rmtree(candidate)
            else:
                candidate.unlink()
        except OSError:
            all_removed = False
            LOGGER.warning(
                "Failed to delete backup artifact: point=%s repository_id=%s path=%s",
                point.get("id"),
                point.get("repository_id"),
                candidate,
                exc_info=True,
            )
    return all_removed


def _stored_backup_names(repository: dict[str, Any], abr_path: str) -> set[str] | None:
    if not is_s3_repository(repository):
        location = Path(abr_path)
        if not location.exists():
            return set()
        if not os.access(location, os.R_OK | os.X_OK):
            return None
    try:
        return list_disk_tool_backups(repository, abr_path, timeout=60)
    except StorageToolError:
        return None


def _stored_backup_is_absent(repository: dict[str, Any], abr_path: str, backup_name: str) -> bool:
    names = _stored_backup_names(repository, abr_path)
    return names is not None and backup_name not in names


def _point_artifact_locations(point: dict[str, Any]) -> list[tuple[str, str]]:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    locations: list[tuple[str, str]] = []
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        abr_path = str(disk.get("abr_path") or "").strip()
        backup_name = str(disk.get("abr_backup_name") or "").strip()
        if abr_path and backup_name:
            locations.append((abr_path, backup_name))
    return locations


POINT_MISSING = "missing"
POINT_CHAIN_BROKEN = "chain_broken"
POINT_DELETING = "deleting"
POINT_CORRUPT = "corrupt"
POINTS_LEAVING = frozenset({POINT_DELETING, deleted_backups.POINT_IN_BIN})


def _missing_ancestor(point: dict[str, Any], by_id: dict[str, dict[str, Any]], gone: set[str], unknown: set[str]) -> str | None:
    seen: set[str] = set()
    parent_id = str(point.get("parent_point_id") or "")
    while parent_id and parent_id in by_id and parent_id not in seen:
        if parent_id in gone:
            return parent_id
        if parent_id in unknown:
            return None
        seen.add(parent_id)
        parent_id = str(by_id[parent_id].get("parent_point_id") or "")
    return ""


def reconcile_repository_points(repository: dict[str, Any]) -> dict[str, int]:
    repository_id = str(repository.get("id") or "")
    listings: dict[str, set[str] | None] = {}
    summary = {"checked": 0, "marked_missing": 0, "marked_chain_broken": 0, "restored": 0, "unreadable": 0}
    points = [
        point
        for point in (normalize_backup_point(record) for record in catalog_records(BACKUPS))
        if str(point.get("repository_id") or "") == repository_id
    ]
    gone: set[str] = set()
    unknown: set[str] = set()
    present: list[dict[str, Any]] = []
    for point in points:
        point_id = str(point.get("id") or "")
        status = str(point.get("status") or "available")
        if status in POINTS_LEAVING:
            continue
        locations = _point_artifact_locations(point)
        if not locations:
            if status == POINT_MISSING:
                gone.add(point_id)
            continue
        summary["checked"] += 1
        absent = False
        unreadable = False
        for abr_path, backup_name in locations:
            if abr_path not in listings:
                listings[abr_path] = _stored_backup_names(repository, abr_path)
            names = listings[abr_path]
            if names is None:
                unreadable = True
            elif backup_name not in names:
                absent = True
        if unreadable:
            summary["unreadable"] += 1
            unknown.add(point_id)
            continue
        if not absent:
            present.append(point)
            continue
        gone.add(point_id)
        if status != POINT_MISSING:
            point["status"] = POINT_MISSING
            point.pop("missing_ancestor_id", None)
            persist_backup(point)
            summary["marked_missing"] += 1
            LOGGER.warning(
                "Restore point has no stored data left; marking it missing: point=%s repository=%s",
                point_id,
                repository_id,
            )
    by_id = {str(point.get("id") or ""): point for point in points}
    for point in present:
        status = str(point.get("status") or "available")
        ancestor = _missing_ancestor(point, by_id, gone, unknown)
        if ancestor is None:
            continue
        if ancestor:
            if status == POINT_CHAIN_BROKEN and point.get("missing_ancestor_id") == ancestor:
                continue
            point["status"] = POINT_CHAIN_BROKEN
            point["missing_ancestor_id"] = ancestor
            persist_backup(point)
            summary["marked_chain_broken"] += 1
            LOGGER.warning(
                "Restore point builds on a restore point with no stored data left; marking its chain broken: "
                "point=%s missing=%s repository=%s",
                point.get("id"),
                ancestor,
                repository_id,
            )
        elif status in {POINT_MISSING, POINT_CHAIN_BROKEN}:
            point["status"] = "available"
            point.pop("missing_ancestor_id", None)
            persist_backup(point)
            summary["restored"] += 1
    return summary


CLOCK_SKEW_TOLERANCE = timedelta(seconds=60)


def _points_by_parent(points: list[dict[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for point in points:
        parent_id = str(point.get("parent_point_id") or "")
        point_id = str(point.get("id") or "")
        if parent_id and point_id:
            children[parent_id].append(point_id)
    return children


def _descendant_ids(points: list[dict[str, Any]]) -> dict[str, set[str]]:
    children = _points_by_parent(points)
    descendants: dict[str, set[str]] = {}

    def collect(point_id: str) -> set[str]:
        known = descendants.get(point_id)
        if known is not None:
            return known
        descendants[point_id] = set()
        gathered: set[str] = set()
        for child_id in children.get(point_id, []):
            gathered.add(child_id)
            gathered |= collect(child_id)
        descendants[point_id] = gathered
        return gathered

    for point in points:
        collect(str(point.get("id") or ""))
    return descendants


def _retention_dates(points: list[dict[str, Any]]) -> dict[str, datetime]:
    by_id = {str(point.get("id") or ""): point for point in points}
    descendants = _descendant_ids(points)
    dates: dict[str, datetime] = {}
    for point_id, point in by_id.items():
        candidates = [_parse_dt(restore_point_taken_at(point))]
        for child_id in descendants.get(point_id, set()):
            child = by_id.get(child_id)
            if child is not None:
                candidates.append(_parse_dt(restore_point_taken_at(child)))
        dates[point_id] = min(candidates)
    return dates


def _keep_points_others_still_need(
    to_delete: list[dict[str, Any]],
    points: list[dict[str, Any]],
    *,
    job_id: str,
) -> list[dict[str, Any]]:
    delete_ids = {str(point.get("id") or "") for point in to_delete}
    if not delete_ids:
        return to_delete
    descendants = _descendant_ids(points)
    needed = {
        point_id
        for point_id in delete_ids
        if any(child_id not in delete_ids for child_id in descendants.get(point_id, set()))
    }
    if not needed:
        return to_delete
    for point_id in sorted(needed):
        LOGGER.warning(
            "Retention kept expired restore point %s of job %s: a restore point that chains onto it is "
            "not expired. Its dates do not follow its chain, which happens when the server clock was "
            "ahead while it was written.",
            point_id,
            job_id,
        )
    return [point for point in to_delete if str(point.get("id") or "") not in needed]


def chain_clock_anomalies(chain_id: str) -> list[dict[str, Any]]:
    points = list(grouped_backup_points().get(str(chain_id or ""), []))
    if not points:
        return []
    now = _now_utc()
    by_id = {str(point.get("id") or ""): point for point in points}
    anomalies: list[dict[str, Any]] = []
    for point in points:
        point_id = str(point.get("id") or "")
        created = _parse_dt(point.get("created_at"))
        if created - now > CLOCK_SKEW_TOLERANCE:
            anomalies.append(
                {
                    "kind": "ahead_of_server_clock",
                    "point_id": point_id,
                    "created_at": str(point.get("created_at") or ""),
                    "server_time": now.isoformat(),
                }
            )
        parent = by_id.get(str(point.get("parent_point_id") or ""))
        if parent is None:
            continue
        parent_created = _parse_dt(parent.get("created_at"))
        if parent_created - created > CLOCK_SKEW_TOLERANCE:
            anomalies.append(
                {
                    "kind": "older_than_its_parent",
                    "point_id": point_id,
                    "created_at": str(point.get("created_at") or ""),
                    "parent_point_id": str(parent.get("id") or ""),
                    "parent_created_at": str(parent.get("created_at") or ""),
                }
            )
    return anomalies


def _segment_points(points: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    segments: list[list[dict[str, Any]]] = []
    current_segment: list[dict[str, Any]] = []
    for point in points:
        if point.get("full_backup") and current_segment:
            segments.append(current_segment)
            current_segment = []
        current_segment.append(point)
    if current_segment:
        segments.append(current_segment)
    return segments


_RETENTION_LOCK_REPORTED: set[str] = set()


def _point_object_lock(point: dict[str, Any], now: datetime) -> tuple[str, str] | None:
    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict) or not is_s3_repository(repository):
        return None
    stored_expiry = str(point.get("immutability_expires_at") or "").strip()
    try:
        stored_until = _parse_dt(stored_expiry) if stored_expiry else None
    except (TypeError, ValueError):
        stored_until = None
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    disk = next(
        (
            item
            for item in artifact.get("disks") or []
            if isinstance(item, dict) and item.get("abr_path") and item.get("abr_backup_name")
        ),
        None,
    )
    if disk is not None:
        try:
            info = read_storage_backup_info(repository, str(disk["abr_path"]), str(disk["abr_backup_name"]), timeout=60)
        except StorageToolError:
            LOGGER.debug("Could not read the Object Lock of restore point %s before retention", point.get("id"), exc_info=True)
        else:
            days_left = int(info.get("retention_days") or 0) if isinstance(info, dict) else 0
            if isinstance(info, dict) and str(info.get("immutability") or "none") != "none" and days_left > 0:
                if stored_until is not None and stored_until > now:
                    return stored_expiry, f"for {days_left} more day(s)"
                return (now + timedelta(days=days_left)).replace(microsecond=0).isoformat(), f"for {days_left} more day(s)"
            return None
    if stored_until is not None and stored_until > now:
        return stored_expiry, f"until {stored_expiry}"
    return None


def new_retention_report(job: dict[str, Any], vm_id: str, repository_id: str | None) -> dict[str, Any]:
    return {
        "job_id": str(job.get("id") or ""),
        "vm_id": vm_id,
        "vm_name": None,
        "repository_id": repository_id,
        "points": 0,
        "removed": [],
        "held": [],
        "failed": [],
        "kept_for_chain": [],
        "kept_min_fulls": [],
        "skipped_reason": None,
        "clock_blocked": None,
    }


def _store_gfs_marks(point: dict[str, Any]) -> None:
    marks = {"gfs_marks": point.get("gfs_marks"), "gfs_protected": point.get("gfs_protected")}
    with CATALOG_LOCK:
        current = BACKUPS.get(str(point.get("id") or ""))
        if current is None or all(current.get(key) == value for key, value in marks.items()):
            return
        persist_backup({**current, **marks})


def apply_retention_to_chain(
    job: dict[str, Any],
    *,
    vm_id: str,
    repository_id: str | None,
    report: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Remove the restore points of one chain that the job's retention lets go.

    A segment (a full and the incrementals on it) only goes once every point in
    it has expired and none is kept by GFS, newest point first, so what is left
    always restores. A point whose data is still under Object Lock is not even
    tried: it is reported as held, and so are the older points it depends on.

    ``report``, when given, is filled with what happened (or, with
    ``dry_run``, what would happen) point by point.
    """
    failures: list[dict[str, Any]] = []
    if report is None:
        report = new_retention_report(job, vm_id, repository_id)
    points = _points_for_job_vm_repo(str(job["id"]), vm_id, repository_id)
    report["points"] = len(points)
    if not points:
        return failures
    report["vm_name"] = points[-1].get("vm_name")
    if recovered_job_unconfirmed(job):
        report["skipped_reason"] = (
            f"the job was recreated {_recovered_from(job)} and its retention is not confirmed yet; its "
            "restore points are kept until an admin enables it"
        )
        return failures
    reading = replication_service.sessions_reading(str(job["id"]), vm_id)
    if reading:
        report["skipped_reason"] = (
            f"replication session {reading[0]['id']} is reading this chain; its expired restore points go once that "
            "run has finished"
        )
        return failures
    restoring = _sessions_reading_chain(points)
    if restoring:
        reader = restoring[0]
        until = "that restore has finished" if reader.get("task_type") == "restore" else "that session is closed"
        report["skipped_reason"] = (
            f"{CHAIN_READER_TYPES[str(reader.get('task_type'))].lower()} {reader['id']} is reading this chain; its "
            f"expired restore points go once {until}"
        )
        return failures
    unmounted = _point_repository_unmounted(points[-1])
    if unmounted:
        report["skipped_reason"] = unmounted
        report["repository_unavailable"] = unmounted
        LOGGER.warning(
            "Retention deleted nothing for job %s, VM %s in repository %s: %s",
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            unmounted,
        )
        return failures
    clock_block = clock_guard.retention_block()
    report["clock_blocked"] = clock_block
    if clock_block and not dry_run:
        report["skipped_reason"] = clock_block
        LOGGER.warning(
            "Retention deleted nothing for job %s, VM %s in repository %s: %s",
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            clock_block,
        )
        return failures
    now = _now_utc()
    retention_days = int(job.get("retention_days") or 0)
    cutoff = now - timedelta(days=retention_days)
    _apply_gfs_marks(points, dict(job.get("gfs") or {}), kept_before=cutoff)
    retention_dates = _retention_dates(points)

    def expired(point: dict[str, Any]) -> bool:
        return retention_dates[str(point.get("id") or "")] < cutoff

    def keep(point: dict[str, Any]) -> None:
        if not dry_run:
            _store_gfs_marks(point)

    to_delete: list[dict[str, Any]] = []
    for segment in _segment_points(points):
        full_point = segment[0]
        other_points = segment[1:]
        expired_flags = [expired(point) for point in segment]
        all_expired = all(expired_flags)
        if full_point.get("gfs_protected"):
            if other_points and all(expired(point) and not point.get("gfs_protected") for point in other_points):
                to_delete.extend(other_points)
            continue
        if all_expired and not any(point.get("gfs_protected") for point in segment):
            to_delete.extend(segment)
    min_fulls = stored_retention_min_fulls(job)
    newest_segments = _segment_points(points)[-min_fulls:] if min_fulls > 0 else []
    newest_fulls = {point["id"] for segment in newest_segments for point in segment}
    floor_kept = [point for point in to_delete if point["id"] in newest_fulls]
    if floor_kept:
        report["kept_min_fulls"] = [str(point.get("id") or "") for point in floor_kept]
        to_delete = [point for point in to_delete if point["id"] not in newest_fulls]
        LOGGER.info(
            "Retention keeps %d expired restore point(s) of job %s, VM %s, repository %s: they belong to the "
            "newest %d full backup(s) of the chain, which the job keeps whatever their age (retention-min-fulls)",
            len(floor_kept),
            job.get("id"),
            report.get("vm_name") or vm_id,
            repository_id,
            min_fulls,
        )
    to_delete = _keep_points_others_still_need(to_delete, points, job_id=str(job.get("id") or ""))
    if not to_delete:
        for point in points:
            keep(point)
        return failures
    delete_ids = {point["id"] for point in to_delete}
    removed_points: list[dict[str, Any]] = []
    for segment in _segment_points(points):
        segment_to_delete = [point for point in segment if point["id"] in delete_ids]
        if not segment_to_delete:
            for point in segment:
                keep(point)
            continue

        blocked = False
        for point in reversed(segment_to_delete):
            point_id = str(point.get("id") or "")
            if blocked:
                report["kept_for_chain"].append(point_id)
                keep(point)
                continue
            held = _point_object_lock(point, now)
            if held:
                until, remaining = held
                if point_id not in _RETENTION_LOCK_REPORTED:
                    _RETENTION_LOCK_REPORTED.add(point_id)
                    LOGGER.info(
                        "Retention keeps expired restore point %s of job %s while Object Lock holds it %s; "
                        "it is removed on the first pass after the lock expires",
                        point_id,
                        job.get("id"),
                        remaining,
                    )
                report["held"].append({"point_id": point_id, "until": until})
                keep(point)
                blocked = True
                continue
            if dry_run:
                report["removed"].append(point_id)
                continue
            _mark_for_deletion([point_id])
            if _delete_backup_artifacts_from_point(point):
                delete_backup(point["id"])
                removed_points.append(point)
                _RETENTION_LOCK_REPORTED.discard(point_id)
                report["removed"].append(point_id)
                LOGGER.info(
                    "Retention removed restore point %s (%s, created %s) of job %s, VM %s, repository %s: "
                    "it and the points that chain onto it are older than the job's retention of %d day(s) "
                    "(cutoff %s, server time %s)",
                    point_id,
                    point.get("execution_type") or "unknown",
                    point.get("created_at"),
                    job.get("id"),
                    report.get("vm_name") or vm_id,
                    repository_id,
                    retention_days,
                    cutoff.isoformat(timespec="seconds"),
                    now.isoformat(timespec="seconds"),
                )
            else:
                LOGGER.error(
                    "Retention failed to delete backup artifacts; keeping catalog entry for retry: "
                    "point=%s job=%s vm=%s repository=%s",
                    point.get("id"),
                    job.get("id"),
                    vm_id,
                    repository_id,
                )
                failures.append(
                    {
                        "point_id": point_id,
                        "job_id": str(job.get("id") or ""),
                        "vm_id": vm_id,
                        "repository_id": repository_id,
                    }
                )
                report["failed"].append(point_id)
                _unmark_for_deletion(point)
                keep(point)
                blocked = True
        for point in segment:
            if point["id"] not in delete_ids:
                keep(point)
    _remove_emptied_point_folders(removed_points)
    LOGGER.info(
        "Retention%s for job %s, %s VM %s (%s) in repository %s: %d restore point(s), %s %d, "
        "held by Object Lock %d, kept for their chain %d, failed %d",
        " preview" if dry_run else "",
        job.get("id"),
        str(points[-1].get("hypervisor_kind") or "unknown") if points else "unknown",
        report.get("vm_name") or vm_id,
        vm_id,
        repository_id,
        len(points),
        "would remove" if dry_run else "removed",
        len(report["removed"]),
        len(report["held"]),
        len(report["kept_for_chain"]),
        len(report["failed"]),
    )
    return failures


def _job_chains(job_id: str) -> list[tuple[str, str | None]]:
    chains: dict[tuple[str, str | None], None] = {}
    for point in normalized_backup_points():
        if str(point.get("job_id") or "") != job_id:
            continue
        chains[(str(point.get("vm_id") or ""), point.get("repository_id") or None)] = None
    return list(chains)


def run_job_retention(job_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Apply (or preview) a backup job's retention to every chain it wrote.

    Retention also runs after each backup, for that backup's own chain; this
    covers all of them at once, including VMs that have since left the job.
    A chain with a backup of the same VM in flight is skipped, so that the
    point the running backup chains onto cannot go from under it.
    """
    job = resolve_job(record_id=job_id)
    _ensure(
        job.get("job_type") in BACKUP_KEEPING_JOB_TYPES,
        422,
        "invalid_job",
        "Retention applies to backup and backup copy jobs; a replication job keeps no restore points of its own",
    )
    busy_vms = {
        str(task.get("resource_external_id") or "")
        for task in catalog_records(TASKS)
        if str(task.get("job_id") or "") == str(job["id"])
        and _session_state(task) in {"queued", "running", "stopping"}
    }
    chains = []
    for vm_id, repository_id in _job_chains(str(job["id"])):
        report = new_retention_report(job, vm_id, repository_id)
        if vm_id in busy_vms:
            report["skipped_reason"] = "a backup of this VM is running"
            report["points"] = len(_points_for_job_vm_repo(str(job["id"]), vm_id, repository_id))
        else:
            apply_retention_to_chain(job, vm_id=vm_id, repository_id=repository_id, report=report, dry_run=dry_run)
        report["repository_name"] = _repository_name_for(str(repository_id or "")) if repository_id else None
        report["kept"] = report["points"] - len(report["removed"])
        chains.append(report)
    summary = {
        "chains": len(chains),
        "points": sum(item["points"] for item in chains),
        "removed": sum(len(item["removed"]) for item in chains),
        "held": sum(len(item["held"]) for item in chains),
        "kept_min_fulls": sum(len(item["kept_min_fulls"]) for item in chains),
        "failed": sum(len(item["failed"]) for item in chains),
        "skipped": sum(1 for item in chains if item["skipped_reason"]),
        "unavailable": sum(1 for item in chains if item.get("repository_unavailable")),
    }
    return {
        "job_id": str(job["id"]),
        "job_name": str(job.get("name") or ""),
        "dry_run": bool(dry_run),
        "clock_blocked": clock_guard.retention_block(),
        "retention_days": int(job.get("retention_days") or 0),
        "retention_min_fulls": stored_retention_min_fulls(job),
        "gfs": dict(job.get("gfs") or {}),
        "summary": summary,
        "chains": chains,
        "ran_at": utc_now(),
    }


def _append_task_log(task: dict[str, Any], *, level: str, message: str, component: str = "engine", **extra: Any) -> None:
    logs = task.get("logs") if isinstance(task.get("logs"), list) else []
    entry = {
        "timestamp": utc_now(),
        "level": level,
        "component": component,
        "message": message,
    }
    entry.update(extra)
    logs.append(entry)
    task["logs"] = logs


def _session_state(task: dict[str, Any]) -> str:
    raw = str(task.get("status") or "queued").lower()
    if raw == "cancelled":
        return "canceled"
    if raw == "pending":
        return "queued"
    if raw in SESSION_STATES:
        return raw
    if raw in {"done", "success"}:
        return "completed"
    return raw or "queued"


def _session_vm_names(task: dict[str, Any]) -> tuple[str | None, str | None]:
    """The VM a session acts on, and (restores only) the VM it came from.

    A backup task names the VM it protects in ``parameters.vm_name``; a restore
    task names the VM it *creates* in ``parameters.target_vm_name`` and the VM
    the restore point was taken from in ``parameters.source_vm_name``. Neither
    is reachable from ``resource_external_id`` alone (that is an opaque moref),
    so the console had nothing but the job name to show in a "Virtual machine"
    column -- which is why it used to render the job name there, and "-" for a
    restore, which has no job at all.
    """
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if str(task.get("task_type") or "") == "restore":
        target = str(parameters.get("target_vm_name") or "").strip() or None
        source = str(parameters.get("source_vm_name") or "").strip() or None
        return target or source, source
    return str(parameters.get("vm_name") or "").strip() or None, None


def _current_name(catalog: dict[str, dict[str, Any]], record_id: str | None) -> str | None:
    record = catalog.get(record_id) if record_id else None
    return str(record.get("name") or "") or None if isinstance(record, dict) else None


def _repository_name_for(repository_id: str) -> str | None:
    return _current_name(REPOSITORIES, repository_id)


def _replication_report(task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """What a replication session did to its replica: ``mode`` is create,
    incremental, rebuild or up_to_date once it finished, null before."""
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    applied = result.get("applied_point_ids")
    return {
        "mode": result.get("mode") if result.get("operation") == "replication" else None,
        "source_job_id": result.get("source_job_id") or parameters.get("source_job_id"),
        "source_job_name": result.get("source_job_name") or parameters.get("source_job_name"),
        "restore_point_id": result.get("restore_point_id"),
        "restore_point_created_at": result.get("restore_point_created_at"),
        "applied_point_ids": list(applied) if isinstance(applied, list) else [],
        "target_inventory_name": result.get("target_inventory_name") or parameters.get("target_inventory_name"),
        "target_host_name": result.get("target_host_name"),
        "replica_vm_name": result.get("replica_vm_name") or parameters.get("replica_name"),
        "attempts": result.get("attempts"),
    }


def _synthetic_full_report(result: dict[str, Any]) -> dict[str, Any] | None:
    if not bool(result.get("synthetic_full")):
        return None
    merged_ids = result.get("merged_restore_point_ids")
    target_id = str(result.get("repository_id") or "")
    source_id = str(result.get("source_repository_id") or "") or target_id
    return {
        "merged_from": _safe_int(result.get("merged_from")),
        "merged_restore_point_ids": list(merged_ids) if isinstance(merged_ids, list) else [],
        "source_repository_id": source_id or None,
        "source_repository_name": _repository_name_for(source_id),
        "target_repository_id": target_id or None,
        "target_repository_name": _repository_name_for(target_id),
        "disk_count": _safe_int(result.get("disk_count")),
        "logical_bytes": _safe_int(result.get("logical_bytes")),
        "stored_bytes": _safe_int(result.get("transferred_bytes")),
    }


_JOB_LOG_LINE = re.compile(r"^Job (.+?): ")


def deleted_job_name(task: dict[str, Any]) -> str:
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if parameters.get("job_name"):
        return str(parameters["job_name"])
    for line in (task.get("logs") if isinstance(task.get("logs"), list) else [])[:10]:
        match = _JOB_LOG_LINE.match(str((line or {}).get("message") or "")) if isinstance(line, dict) else None
        if match:
            return match.group(1)
    return ""


def _keep_job_name_on_sessions(job: dict[str, Any]) -> None:
    job_id = str(job.get("id") or "")
    name = str(job.get("name") or "")
    if not job_id or not name:
        return
    owned = [task for task in catalog_records(TASKS) if str(task.get("job_id") or "") == job_id]
    for task in owned:
        parameters = dict(task.get("parameters") if isinstance(task.get("parameters"), dict) else {})
        if parameters.get("job_name") == name:
            continue
        parameters["job_name"] = name
        task["parameters"] = parameters
        persist_task(task)


def session_to_dto(task: dict[str, Any], *, include_logs: bool = True) -> dict[str, Any]:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    error = task.get("error") if isinstance(task.get("error"), dict) else {}
    job = resolve_job(record_id=str(task.get("job_id") or "")) if task.get("job_id") and str(task.get("job_id")) in JOBS else None
    job_dto: dict[str, Any] | None = {"id": job["id"], "name": job["name"]} if job else None
    if job is None and task.get("job_id"):
        job_dto = {"id": str(task.get("job_id")), "name": deleted_job_name(task) or None, "deleted": True}
    vm_name, source_vm_name = _session_vm_names(task)
    finished_at, message = _session_end(task, result)
    dto: dict[str, Any] = {
        "id": task.get("id"),
        "state": _session_state(task),
        "type": session_type_of(task),
        "job": job_dto,
        "vm_id": task.get("resource_external_id") if str(task.get("resource_type") or "") == "virtual_machine" else None,
        # The VM this session acts on, by name. For a restore this is the VM
        # being created (e.g. "testVM-restore"); source_vm_name is where the
        # restore point came from.
        "vm_name": vm_name,
        "source_vm_name": source_vm_name,
        "started_at": task.get("created_at"),
        "finished_at": finished_at,
        "resolved_backup_type": result.get("resolved_backup_type"),
        "resolved_backup_reason": result.get("resolved_backup_reason"),
        "consistency": result.get("consistency"),
        "consistency_reason": result.get("consistency_reason"),
        # "schedule" only for tasks the JobScheduler enqueued on its own; every
        # other path (Run now/Run full backup, restores, backup-copy) is a
        # human clicking a button, so default to "manual" when unset.
        "triggered_by": task.get("trigger") or "manual",
        "run_id": task.get("run_id"),
        "progress": result.get("progress"),
        "message": message,
        # Best-effort byte counters (see run_vcenter_backup) -- absent/0 for
        # non-vCenter (mock) engines and for restores, which don't track them.
        "processed_bytes": result.get("processed_bytes"),
        "transferred_bytes": result.get("transferred_bytes"),
        "errors": error
        or (
            [{"message": message, **({"detail": result["detail"]} if result.get("detail") else {})}]
            if message and _session_state(task) == "failed"
            else []
        ),
        "warnings": task.get("warnings") if isinstance(task.get("warnings"), list) else [],
    }
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    repository_id = str(parameters.get("repository_id") or result.get("repository_id") or "")
    if repository_id:
        repository = REPOSITORIES.get(repository_id)
        dto["repository"] = {
            "id": repository_id,
            "name": (repository or {}).get("name") or parameters.get("repository_name"),
            "exists": repository is not None,
        }
    if parameters.get("vsphere_transport"):
        dto["transport"] = parameters["vsphere_transport"]
        for key, field in (
            ("vsphere_api_source", "api_source"),
            ("vddk_library", "vddk_library"),
            ("vddk_library_file", "vddk_library_file"),
            ("vddk_library_source", "vddk_library_source"),
        ):
            if parameters.get(key):
                dto[field] = parameters[key]
    if result.get("failure_kind"):
        dto["failure_kind"] = result.get("failure_kind")
    if result.get("restore_point_id"):
        dto["restore_point_id"] = result.get("restore_point_id")
        dto["backup_id"] = result.get("backup_id")
    synthetic = _synthetic_full_report(result)
    if synthetic is not None:
        dto["synthetic_full"] = synthetic
    if str(task.get("task_type") or "") == "verify":
        dto["verify"] = result.get("verify")
    if str(task.get("task_type") or "") == "delete":
        dto["delete"] = result.get("delete")
    if str(task.get("task_type") or "") == "replication":
        dto["replication"] = _replication_report(task, result)
    if str(task.get("task_type") or "") == "repository-rebuild":
        dto["rebuild"] = result.get("report") if isinstance(result.get("report"), dict) else None
    if str(task.get("task_type") or "") == "file_browse":
        dto["file_browse"] = result.get("file_browse") if isinstance(result.get("file_browse"), dict) else {}
        dto["restore_point_id"] = parameters.get("point_id")
    # A session's log is the bulk of its DTO (task_pool appends a line per
    # progress update), so list callers that only need the row can drop it and
    # read GET /sessions/{id}/log on demand instead.
    if include_logs:
        dto["logs"] = task.get("logs") if isinstance(task.get("logs"), list) else []
    return dto


SESSION_TYPES = ("backup", "backup-copy", "replication", "restore", "verify", "delete", "file_browse")


def session_type_of(task: dict[str, Any]) -> str | None:
    task_type = task.get("task_type")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if task_type == "backup" and (parameters.get("copy_job") or parameters.get("copy_mode")):
        return "backup-copy"
    return task_type


def list_sessions(
    *,
    job_name: str | None = None,
    session_type: str | None = None,
    run_id: str | None = None,
    include_logs: bool = True,
) -> list[dict[str, Any]]:
    tasks = catalog_records(TASKS)
    if session_type:
        _ensure(
            session_type in SESSION_TYPES,
            422,
            "invalid_argument",
            f"type must be one of: {', '.join(SESSION_TYPES)}",
            type=session_type,
        )
        tasks = [task for task in tasks if session_type_of(task) == session_type]
    if run_id:
        tasks = [task for task in tasks if str(task.get("run_id") or "") == run_id]
    sessions = [session_to_dto(task, include_logs=include_logs) for task in tasks]
    if job_name:
        lowered = job_name.lower()
        sessions = [
            session
            for session in sessions
            if isinstance(session.get("job"), dict)
            and not session["job"].get("deleted")
            and str(session["job"].get("name") or "").lower() == lowered
        ]
    sessions.sort(key=lambda item: (str(item.get("started_at") or ""), str(item.get("id") or "")), reverse=True)
    return sessions


SESSIONS_PATH = "/api/v1/sessions"


def _sessions_link(path_params: dict[str, Any], limit: int, offset: int) -> str:
    """A ready-to-follow URL for another page of the same query."""
    query = {key: value for key, value in path_params.items() if value not in (None, "")}
    query["limit"] = limit
    query["offset"] = offset
    return f"{SESSIONS_PATH}?{urlencode(query)}"


def _started_after(session: dict[str, Any], cutoff: datetime) -> bool:
    """Whether a session row starts at or after ``cutoff``.

    A row whose timestamp cannot be parsed is kept: a ``since`` filter is there
    to shrink a response, and silently dropping records the console would
    otherwise show is the one failure mode worse than sending too many.
    """
    try:
        return _parse_dt(session.get("started_at")) >= cutoff
    except (TypeError, ValueError):
        return True


def list_sessions_page(
    *,
    job_name: str | None = None,
    session_type: str | None = None,
    run_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    since: str | None = None,
) -> dict[str, Any]:
    """One newest-first page of the session list, with the unpaged match count.

    The whole task catalog lives in memory (see mongo_db_wrapper.TASKS), so the
    page is a slice, not a query -- what it saves is the response body, which
    had grown to ~1.8 MB at a thousand sessions. Items here carry no ``logs``
    (GET /sessions/{id}/log serves those per session).

    The envelope is what lets a client fetch only what it needs rather than
    walking the whole history in chunks: ``total`` is the unpaged match count,
    ``page``/``pages`` locate this slice, and ``next``/``prev`` are ready-made
    URLs for the neighbouring pages (null at either end). ``since`` narrows the
    match set itself -- the console asks for the window it actually renders
    instead of paging back through years of runs to build a 14-day chart.
    """
    sessions = list_sessions(job_name=job_name, session_type=session_type, run_id=run_id, include_logs=False)
    if since:
        cutoff = _parse_dt(since)
        sessions = [session for session in sessions if _started_after(session, cutoff)]

    total = len(sessions)
    start = max(0, offset)
    items = sessions[start:] if limit is None else sessions[start : start + limit]

    # With no limit the whole match set is one page -- saying "page 1 of 1" is
    # truer than reporting a page size the caller never asked for.
    per_page = limit if limit is not None else total
    pages = 1 if not limit else max(1, math.ceil(total / limit))
    page = 1 if not limit else (start // limit) + 1
    has_next = start + len(items) < total
    has_prev = start > 0

    link_params = {"job": job_name, "type": session_type, "run_id": run_id, "since": since}
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": start,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "has_next": has_next,
        "has_prev": has_prev,
        "next": _sessions_link(link_params, limit, start + len(items)) if (has_next and limit) else None,
        "prev": _sessions_link(link_params, limit, max(0, start - limit)) if (has_prev and limit) else None,
    }


def get_session(session_id: str) -> dict[str, Any]:
    task = _find_by_id(catalog_records(TASKS), session_id, label="Session")
    return session_to_dto(task)


def get_session_log(session_id: str) -> dict[str, Any]:
    task = _find_by_id(catalog_records(TASKS), session_id, label="Session")
    return {
        "id": task.get("id"),
        "logs": task.get("logs") if isinstance(task.get("logs"), list) else [],
    }


STOPPED_BEFORE_START_MESSAGE = "Stopped before execution started"
_TERMINAL_SESSION_STATES = {"completed", "failed", "stopped", "canceled"}


def _session_end(task: dict[str, Any], result: dict[str, Any]) -> tuple[Any, Any]:
    finished_at = result.get("finished_at")
    message = result.get("message")
    if _session_state(task) not in _TERMINAL_SESSION_STATES:
        return finished_at, message
    if not finished_at and task.get("updated_at"):
        try:
            finished_at = _parse_dt(task.get("updated_at")).isoformat()
        except ValueError:
            finished_at = task.get("updated_at")
    logs = task.get("logs") if isinstance(task.get("logs"), list) else []
    if not message and any(
        isinstance(entry, dict) and entry.get("message") == "Session stopped before execution started" for entry in logs
    ):
        message = STOPPED_BEFORE_START_MESSAGE
    return finished_at, message


def stop_session(session_id: str, *, force: bool = False) -> dict[str, Any]:
    task = _find_by_id(catalog_records(TASKS), session_id, label="Session")
    current_state = _session_state(task)
    if current_state in _TERMINAL_SESSION_STATES:
        return {
            "id": task["id"],
            "state": current_state,
            "message": "Session is already finished",
        }
    if current_state == "queued":
        task["status"] = "stopped"
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        task["result"] = {**result, "message": STOPPED_BEFORE_START_MESSAGE, "finished_at": utc_now()}
        _append_task_log(task, level="warn", message="Session stopped before execution started", component="session")
    else:
        task["status"] = "stopping"
        task["cancel_requested"] = True
        _append_task_log(
            task,
            level="warn",
            message="Stop requested for running session" if not force else "Forced stop requested for running session",
            component="session",
            force=force,
        )
    task["updated_at"] = utc_now()
    persist_task(task)
    return {
        "id": task["id"],
        "state": _session_state(task),
        "message": "Stop requested",
    }


def _chain_name(points: list[dict[str, Any]]) -> str:
    latest = points[-1]
    return f"{latest.get('job_name') or latest.get('job_id') or 'Unknown Job'} / {latest.get('vm_name') or latest.get('vm_id') or 'Unknown VM'} / {latest.get('repository_name') or 'Unknown Repo'}"


def backup_chain_to_dto(points: list[dict[str, Any]]) -> dict[str, Any]:
    latest = points[-1]
    in_use = [point for point in points if not deleted_backups.in_bin(point)]
    shown = in_use[-1] if in_use else latest
    unhealthy = next(
        (point for point in in_use if _normalize_backup_health(point.get("status")) == "invalid" and not _corrupt_behind(point, shown)),
        None,
    )
    restore_points = [
        {
            "id": point["id"],
            "created_at": point.get("created_at"),
            "taken_at": restore_point_taken_at(point),
            "copied_at": restore_point_copied_at(point),
            "execution_type": point.get("execution_type"),
            "execution_reason": point.get("execution_reason"),
            "gfs_marks": point.get("gfs_marks"),
            "gfs_protected": point.get("gfs_protected"),
            "immutability_expires_at": point.get("immutability_expires_at"),
            "session_lock": point.get("session_lock") if isinstance(point.get("session_lock"), dict) else None,
            "parent_point_id": point.get("parent_point_id"),
            "status": point.get("status"),
            "corruption": point.get("corruption") if point.get("status") == POINT_CORRUPT and isinstance(point.get("corruption"), dict) else None,
            "deletion_requested_at": point.get("deletion_requested_at"),
            "deleted_at": point.get("deleted_at"),
            "deleted_by": point.get("deleted_by"),
            "purge_after": point.get("purge_after"),
            "vm_id": point.get("vm_id"),
            "vm_name": point.get("vm_name"),
            "repository_id": point.get("repository_id"),
            "repository_name": point.get("repository_name"),
            "repository_type": point.get("repository_type"),
            "size_bytes": _restore_point_size_bytes(point),
            # The uncompressed data behind the stored bytes, and what fraction
            # of it the repository actually holds -- both straight from what
            # the mover counted, absent on points written before it reported.
            "logical_size_bytes": point.get("logical_size_bytes"),
            "compression_ratio": point.get("compression_ratio"),
            "compression_level": point.get("compression_level"),
            "encryption_enabled": point.get("encryption_enabled"),
            "consistency": point.get("consistency"),
            "consistency_reason": point.get("consistency_reason"),
            "skipped_disks": _restore_point_artifact(point).get("skipped_disks") or [],
            "copy_source": point.get("copy_source") if isinstance(point.get("copy_source"), dict) else None,
            "session_id": (point.get("origin") or {}).get("task_id") if isinstance(point.get("origin"), dict) else None,
            "session": _restore_point_artifact(point).get("session"),
            "server_id": point.get("server_id"),
            "recovered": point.get("recovered") if isinstance(point.get("recovered"), dict) else None,
            "details": point.get("details") if isinstance(point.get("details"), dict) else None,
        }
        for point in points
    ]
    return {
        "id": latest["chain_id"],
        "name": _chain_name(points),
        "job": {"id": latest.get("job_id"), "name": latest.get("job_name")},
        "vm": {"id": latest.get("vm_id"), "name": latest.get("vm_name")},
        "inventory": {"id": latest.get("inventory_id"), "name": latest.get("inventory_name")},
        "repository": {
            "id": latest.get("repository_id"),
            "name": latest.get("repository_name"),
            "type": latest.get("repository_type"),
        },
        "status": (unhealthy or shown).get("status"),
        "restore_point_count": len(points),
        "created_at": points[0].get("created_at"),
        "last_restore_point_at": latest.get("created_at"),
        "latest_execution_type": latest.get("execution_type"),
        "latest_execution_reason": latest.get("execution_reason"),
        "gfs_protected": any(bool(point.get("gfs_protected")) for point in points),
        "pending_deletion": _pending_deletion_summary(points),
        "corrupt": _corruption_summary(points),
        "recycle_bin": deleted_backups.bin_view(points),
        "restore_points": restore_points,
    }


def _corrupt_behind(point: dict[str, Any], latest: dict[str, Any]) -> bool:
    return point.get("status") == POINT_CORRUPT and latest.get("status") != POINT_CORRUPT


def corrupt_point_message(point: dict[str, Any]) -> str:
    corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
    found = f"{corruption.get('found_by') or 'verification'} on {corruption.get('found_at')}" if corruption.get("found_at") else "verification"
    if corruption.get("kind") == "dependent":
        return (
            f"Restore point is not available for restore: it builds on restore point {corruption.get('damaged_point_id')}, "
            f"whose data {found} found damaged. Restore an earlier point; the job's next run takes an active full"
        )
    return (
        f"Restore point is not available for restore: {found} found its data damaged. Restore an earlier point; "
        "the job's next run takes an active full"
    )


def _corruption_summary(points: list[dict[str, Any]]) -> dict[str, Any] | None:
    marked = [point for point in points if point.get("status") == POINT_CORRUPT]
    if not marked:
        return None
    damaged = [point for point in marked if (point.get("corruption") or {}).get("kind") == "damaged"]
    found = [str((point.get("corruption") or {}).get("found_at") or "") for point in marked]
    return {
        "restore_point_count": len(marked),
        "damaged_point_ids": [str(point.get("id") or "") for point in damaged],
        "found_at": max(found) if any(found) else None,
    }


def _pending_deletion_summary(points: list[dict[str, Any]]) -> dict[str, Any] | None:
    pending = [point for point in points if point.get("status") == POINT_DELETING]
    if not pending:
        return None
    lock_dates = [
        _parse_dt(str(point.get("immutability_expires_at")))
        for point in pending
        if str(point.get("immutability_expires_at") or "").strip()
    ]
    requested = [str(point.get("deletion_requested_at")) for point in pending if point.get("deletion_requested_at")]
    return {
        "restore_point_count": len(pending),
        "requested_at": min(requested) if requested else None,
        "delete_after": max(lock_dates).isoformat() if lock_dates else None,
    }


def list_backup_chains(*, repo_name: str | None = None) -> list[dict[str, Any]]:
    filtered = grouped_backup_points()
    if repo_name:
        lowered = repo_name.lower()
        filtered = {
            chain_id: points
            for chain_id, points in filtered.items()
            if any(str(point.get("repository_name") or "").lower() == lowered for point in points)
        }
    chains = [backup_chain_to_dto(points) for _chain_id, points in filtered.items()]
    chains.sort(key=lambda item: (str(item.get("last_restore_point_at") or ""), str(item.get("id") or "")), reverse=True)
    return chains


def _normalize_backup_health(value: Any) -> str:
    normalized = str(value or "unknown").strip().lower()
    if normalized in {"available", "completed", "healthy", "success", "ok", "valid"}:
        return "valid"
    if normalized in {"warning", "degraded"}:
        return "warning"
    if normalized in {"missing", "chain_broken", "deleted", "failed", "corrupt", "invalid", "error", "unavailable"}:
        return "invalid"
    return "unknown"


def _aggregate_backup_health(values: list[str]) -> str:
    normalized_values = {_normalize_backup_health(value) for value in values if str(value or "").strip()}
    if not normalized_values:
        return "unknown"
    if normalized_values == {"invalid"}:
        return "invalid"
    if "invalid" in normalized_values:
        return "warning"
    if "warning" in normalized_values:
        return "warning"
    if "valid" in normalized_values:
        return "valid"
    return "unknown"


def _restore_disabled_reason_for_kind(kind: str) -> str:
    if kind == "job":
        return "Select a protected object, backup chain, or restore point to restore."
    return "Select a protected object or restore point to restore."


def _restore_candidate_from_point(point: dict[str, Any]) -> dict[str, Any] | None:
    available = _restore_point_is_available(point)
    summary = {
        "id": point.get("id"),
        "created_at": point.get("created_at"),
        "point_type": _restore_point_type(point),
        "status": point.get("status"),
        "health": _normalize_backup_health(point.get("status")),
        "available": available,
    }
    if not available:
        return None
    payload = {
        "point_id": point.get("id"),
        "backup": point.get("chain_id"),
        "backup_id": point.get("chain_id"),
        "restore_point_id": point.get("id"),
        "repository_id": point.get("repository_id"),
        "repository_name": point.get("repository_name"),
        "repository_type": point.get("repository_type"),
        "inventory_id": point.get("inventory_id"),
        "inventory_name": point.get("inventory_name"),
        "job_id": point.get("job_id"),
        "job_name": point.get("job_name"),
        "protected_object_id": point.get("vm_id"),
        "protected_object_name": point.get("vm_name"),
        "vm_id": point.get("vm_id"),
        "vm_name": point.get("vm_name"),
    }
    return {
        "point": point,
        "summary": summary,
        "payload": payload,
    }


def _new_backup_tree_node(
    *,
    node_id: str,
    kind: str,
    label: str,
    repository_id: str | None = None,
    repository_name: str | None = None,
    inventory_id: str | None = None,
    inventory_name: str | None = None,
    job_id: str | None = None,
    job_name: str | None = None,
    protected_object_id: str | None = None,
    protected_object_name: str | None = None,
    backup_id: str | None = None,
    backup_name: str | None = None,
    restore_point_id: str | None = None,
    timestamp: str | None = None,
    health: str | None = None,
    backup_type: str | None = None,
    can_restore: bool = False,
    disabled_reason: str | None = None,
    restore_payload: dict[str, Any] | None = None,
    latest_restore_point: dict[str, Any] | None = None,
    restore_points_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "kind": kind,
        "label": label,
        "repository_id": repository_id,
        "repository_name": repository_name,
        "inventory_id": inventory_id,
        "inventory_name": inventory_name,
        "job_id": job_id,
        "job_name": job_name,
        "protected_object_id": protected_object_id,
        "protected_object_name": protected_object_name,
        "backup_id": backup_id,
        "backup_name": backup_name,
        "restore_point_id": restore_point_id,
        "timestamp": timestamp,
        "last_restore_point_at": timestamp,
        "backup_type": backup_type,
        "health": health or "unknown",
        "restore_points_count": restore_points_count,
        "can_restore": can_restore,
        "disabled_reason": disabled_reason,
        "restore_payload": restore_payload,
        "latest_restore_point": latest_restore_point,
        "children": [],
        "_child_index": {},
        "_restore_candidate": None,
    }


def _ensure_backup_tree_child(parent: dict[str, Any], key: str, factory: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    child_index = parent.setdefault("_child_index", {})
    node = child_index.get(key)
    if node is None:
        node = factory()
        child_index[key] = node
        parent.setdefault("children", []).append(node)
    return node


def _finalize_backup_tree_node(node: dict[str, Any]) -> dict[str, Any]:
    children = [_finalize_backup_tree_node(child) for child in node.get("children", [])]
    children.sort(
        key=lambda child: (
            str(child.get("last_restore_point_at") or ""),
            str(child.get("label") or "").lower(),
            str(child.get("id") or ""),
        ),
        reverse=True,
    )
    node["children"] = children
    node.pop("_child_index", None)

    if node["kind"] == "restore_point":
        return node

    node["restore_points_count"] = sum(int(child.get("restore_points_count") or 0) for child in children)
    node["last_restore_point_at"] = next(
        (child.get("last_restore_point_at") for child in children if child.get("last_restore_point_at")),
        None,
    )
    node["health"] = _aggregate_backup_health([str(child.get("health") or "") for child in children])

    candidates = [child.get("_restore_candidate") for child in children if isinstance(child.get("_restore_candidate"), dict)]
    if candidates:
        latest_candidate = max(
            candidates,
            key=lambda candidate: _sort_key(candidate["point"]),
        )
        node["_restore_candidate"] = latest_candidate
        node["latest_restore_point"] = latest_candidate["summary"]
    else:
        node["_restore_candidate"] = None
        node["latest_restore_point"] = None

    if node["kind"] in {"backup_chain", "protected_object"}:
        candidate = node.get("_restore_candidate")
        if isinstance(candidate, dict):
            node["can_restore"] = True
            node["disabled_reason"] = None
            node["restore_payload"] = candidate["payload"]
        else:
            node["can_restore"] = False
            node["disabled_reason"] = "No valid restore points are available under this node."
            node["restore_payload"] = None
    else:
        node["can_restore"] = False
        node["disabled_reason"] = _restore_disabled_reason_for_kind(str(node.get("kind") or ""))
        node["restore_payload"] = None

    if node["kind"] in {"backup_chain", "protected_object"} and children:
        point_types = {str(child.get("backup_type") or "") for child in children if child.get("backup_type")}
        node["backup_type"] = "incremental" if "incremental" in point_types else "full" if point_types else None
    else:
        node["backup_type"] = None

    return node


def _strip_backup_tree_internal_keys(node: dict[str, Any]) -> dict[str, Any]:
    node.pop("_child_index", None)
    node.pop("_restore_candidate", None)
    node["children"] = [_strip_backup_tree_internal_keys(child) for child in node.get("children", [])]
    return node


def list_backup_tree() -> list[dict[str, Any]]:
    root = {"children": [], "_child_index": {}}
    for chain in list_backup_chains():
        restore_points = [
            normalize_backup_point(point)
            for point in chain.get("restore_points", [])
            if isinstance(point, dict)
        ]
        if not restore_points:
            continue

        restore_points.sort(key=_sort_key, reverse=True)
        latest_point = restore_points[0]
        repository_id = str(chain.get("repository", {}).get("id") or chain.get("repository_id") or latest_point.get("repository_id") or "") or None
        repository_name = str(chain.get("repository", {}).get("name") or chain.get("repository_name") or latest_point.get("repository_name") or "") or None
        inventory_id = str(chain.get("inventory", {}).get("id") or chain.get("inventory_id") or latest_point.get("inventory_id") or "") or None
        inventory_name = str(chain.get("inventory", {}).get("name") or chain.get("inventory_name") or latest_point.get("inventory_name") or "") or None
        job_id = str(chain.get("job", {}).get("id") or chain.get("job_id") or latest_point.get("job_id") or "") or None
        job_name = str(chain.get("job", {}).get("name") or chain.get("job_name") or latest_point.get("job_name") or "") or None
        protected_object_id = str(chain.get("vm", {}).get("id") or chain.get("vm_id") or latest_point.get("vm_id") or "") or None
        protected_object_name = str(chain.get("vm", {}).get("name") or chain.get("vm_name") or latest_point.get("vm_name") or "") or None
        backup_id = str(chain.get("id") or latest_point.get("chain_id") or "")
        backup_name = str(chain.get("name") or "")
        backup_type = "incremental" if any(_restore_point_type(point) == "incremental" for point in restore_points) else "full"

        repository_label = repository_name or repository_id or "Unassigned Repository"
        inventory_label = inventory_name or inventory_id or "Unassigned Inventory"
        job_label = job_name or job_id or "Unknown Job"
        protected_object_label = protected_object_name or protected_object_id or "Unknown Protected Object"
        chain_label = "Incremental chain" if backup_type == "incremental" else "Full chain" if backup_type == "full" else "Backup chain"

        repository_node = _ensure_backup_tree_child(
            root,
            f"repository::{repository_id or repository_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"repository::{repository_id or repository_name or backup_id}",
                kind="repository",
                label=repository_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
            ),
        )
        inventory_node = _ensure_backup_tree_child(
            repository_node,
            f"inventory::{repository_id or repository_label}::{inventory_id or inventory_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"inventory::{repository_id or repository_label}::{inventory_id or inventory_name or backup_id}",
                kind="inventory",
                label=inventory_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
            ),
        )
        job_node = _ensure_backup_tree_child(
            inventory_node,
            f"job::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"job::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_name or backup_id}",
                kind="job",
                label=job_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
            ),
        )
        protected_object_node = _ensure_backup_tree_child(
            job_node,
            f"protected_object::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_label}::{protected_object_id or protected_object_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"protected_object::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_label}::{protected_object_id or protected_object_name or backup_id}",
                kind="protected_object",
                label=protected_object_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
            ),
        )
        chain_node = _ensure_backup_tree_child(
            protected_object_node,
            f"backup_chain::{backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"backup_chain::{backup_id}",
                kind="backup_chain",
                label=chain_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
                backup_id=backup_id,
                backup_name=backup_name or chain_label,
            ),
        )

        chain_node["children"] = []
        chain_node["_child_index"] = {}
        for point in restore_points:
            point_health = _normalize_backup_health(point.get("status"))
            restore_candidate = _restore_candidate_from_point(point)
            point_label = str(point.get("created_at") or point.get("id") or "Restore point")
            point_node = _new_backup_tree_node(
                node_id=f"restore_point::{point.get('id')}",
                kind="restore_point",
                label=point_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
                backup_id=backup_id,
                backup_name=backup_name or chain_label,
                restore_point_id=str(point.get("id") or ""),
                timestamp=str(point.get("created_at") or "") or None,
                health=point_health,
                backup_type=_restore_point_type(point),
                can_restore=restore_candidate is not None,
                disabled_reason=None if restore_candidate is not None else f"Restore point status is {point.get('status') or 'unavailable'}.",
                restore_payload=restore_candidate["payload"] if restore_candidate is not None else None,
                latest_restore_point=restore_candidate["summary"] if restore_candidate is not None else {
                    "id": point.get("id"),
                    "created_at": point.get("created_at"),
                    "point_type": _restore_point_type(point),
                    "status": point.get("status"),
                    "health": point_health,
                    "available": False,
                },
                restore_points_count=1,
            )
            point_node["_restore_candidate"] = restore_candidate
            chain_node["children"].append(point_node)

    nodes = [_finalize_backup_tree_node(node) for node in root["children"]]
    nodes.sort(
        key=lambda node: (
            str(node.get("last_restore_point_at") or ""),
            str(node.get("label") or "").lower(),
            str(node.get("id") or ""),
        ),
        reverse=True,
    )
    return [_strip_backup_tree_internal_keys(node) for node in nodes]


def get_backup_chain(backup_id: str) -> dict[str, Any]:
    chains = grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    return backup_chain_to_dto(points)


class _VerifyProgressTracker:
    def __init__(self, total_items: int, on_change: Callable[[int], None] | None) -> None:
        self._total = max(int(total_items), 1)
        self._on_change = on_change
        self._lock = threading.Lock()
        self._item_percent: dict[int, int] = {}
        self._published = 0

    def report(self, item_index: int, percent: int) -> None:
        bounded = max(0, min(100, int(percent)))
        with self._lock:
            if self._item_percent.get(item_index, 0) >= bounded:
                return
            self._item_percent[item_index] = bounded
            overall = min(99, sum(self._item_percent.values()) // self._total)
            if overall <= self._published:
                return
            self._published = overall
            callback = self._on_change
        if callback is not None:
            callback(overall)

    def finish_item(self, item_index: int) -> None:
        self.report(item_index, 100)


def verify_backup_chain(
    backup_id: str,
    *,
    encryption_key: str | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    point_ids: set[str] | None = None,
    session_id: str | None = None,
    found_by: str = "backup verify",
) -> dict[str, Any]:
    points = grouped_backup_points().get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    if point_ids is not None:
        points = [point for point in points if str(point.get("id") or "") in point_ids]

    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    work_items: list[tuple[dict[str, Any], dict[str, Any], str]] = []

    for point in points:
        if point.get("status") in POINTS_LEAVING:
            warnings.append(
                {
                    "point_id": point["id"],
                    "message": (
                        f"Restore point is in the recycle bin until {point.get('purge_after')} and is not offered for restore, so it was not verified"
                        if deleted_backups.in_bin(point)
                        else "Restore point is waiting for deletion and is not offered for restore, so it was not verified"
                    ),
                }
            )
            continue
        if point["execution_type"] == "Incremental" and not point.get("parent_point_id"):
            warnings.append({"point_id": point["id"], "message": "Incremental restore point does not have a recorded parent"})

        point_key = str(encryption_key or "").strip() or _resolve_restore_encryption_key(point) or ""
        if not point_key and _point_is_encrypted(point):
            errors.append(
                {
                    "point_id": point["id"],
                    "disk_key": None,
                    "message": (
                        "Restore point is encrypted and no decryption key is available for it, so it cannot be "
                        "restored; the data itself was not checked against a key"
                    ),
                }
            )
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        for disk in artifact.get("disks", []):
            if isinstance(disk, dict):
                work_items.append((point, disk, point_key))

    def _emit(progress: int, message: str) -> None:
        if progress_callback is not None:
            progress_callback({"progress": progress, "message": message})

    total_items = len(work_items)
    checked_artifacts = 0
    canceled = False
    outcomes: dict[str, list[dict[str, Any]]] = {}
    _emit(0, f"Verifying {total_items} backup artifact(s)")

    if work_items:
        tracker = _VerifyProgressTracker(
            total_items,
            lambda overall: _emit(overall, f"Verifying backup artifacts: {overall}%"),
        )
        with ThreadPoolExecutor(max_workers=min(VERIFY_CONCURRENCY, total_items)) as pool:
            futures = {
                pool.submit(
                    _verify_disk_artifact,
                    point,
                    disk,
                    encryption_key=point_key,
                    on_progress=_verify_artifact_progress_reporter(tracker, index),
                ): (point, index)
                for index, (point, disk, point_key) in enumerate(work_items)
            }

            for future in as_completed(futures):
                point, index = futures[future]
                tracker.finish_item(index)

                if future.cancelled():
                    continue
                checked_artifacts += 1

                try:
                    result = future.result()
                except Exception as exc:
                    result = {"disk_key": None, "status": "failed", "message": str(exc)}
                outcomes.setdefault(str(point["id"]), []).append(result)

                if result["status"] != "ok":
                    errors.append(
                        {
                            "point_id": point["id"],
                            "disk_key": result.get("disk_key"),
                            "message": result["message"],
                            "damaged": result["status"] == "corrupt",
                        }
                    )

                if not canceled and should_cancel is not None and should_cancel():
                    canceled = True
                    for pending in futures:
                        pending.cancel()

    if canceled:
        result_state = "canceled"
    elif errors:
        result_state = "invalid"
    elif warnings:
        result_state = "warning"
    else:
        result_state = "valid"

    report = {
        "id": backup_id,
        "result": result_state,
        "warnings": warnings,
        "errors": errors,
        "checked_restore_points": sum(1 for point in points if point.get("status") not in POINTS_LEAVING),
        "checked_artifacts": checked_artifacts,
        "corrupt": apply_verify_marks(outcomes, session_id=session_id, found_by=found_by),
    }
    if canceled:
        report["canceled"] = True
    _emit(100, _verify_report_summary(report))
    return report


HEALTHY_POINT_STATUSES = {"available", "completed", "healthy"}


def _damaged_ancestor(point: dict[str, Any], by_id: dict[str, dict[str, Any]], damaged: set[str]) -> str | None:
    seen: set[str] = set()
    parent_id = str(point.get("parent_point_id") or "")
    while parent_id and parent_id in by_id and parent_id not in seen:
        if parent_id in damaged:
            return parent_id
        seen.add(parent_id)
        parent_id = str(by_id[parent_id].get("parent_point_id") or "")
    return None


def apply_verify_marks(
    outcomes: dict[str, list[dict[str, Any]]],
    *,
    session_id: str | None,
    found_by: str,
) -> dict[str, list[str]]:
    summary: dict[str, list[str]] = {"damaged": [], "dependent": [], "cleared": [], "corrupt_now": []}
    if not outcomes:
        return summary
    now = utc_now()
    chains = {
        str(point.get("chain_id") or "")
        for point in normalized_backup_points()
        if str(point.get("id") or "") in outcomes
    }
    for chain_id in chains:
        points = grouped_backup_points().get(chain_id, [])
        by_id = {str(point.get("id") or ""): point for point in points}
        cleared_by_check = {
            point_id
            for point_id, results in outcomes.items()
            if point_id in by_id and results and all(result.get("status") == "ok" for result in results)
        }
        found: dict[str, dict[str, Any]] = {}
        damaged: set[str] = set()
        for point_id, point in by_id.items():
            corrupt = [result for result in outcomes.get(point_id) or [] if result.get("status") == "corrupt"]
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if corrupt:
                found[point_id] = corrupt[0]
                damaged.add(point_id)
            elif point.get("status") == POINT_CORRUPT and corruption.get("kind") == "damaged" and point_id not in cleared_by_check:
                damaged.add(point_id)
        for point_id, point in by_id.items():
            status = str(point.get("status") or "available")
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if point_id in damaged:
                if point_id not in found or (status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT):
                    continue
                result = found[point_id]
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "damaged",
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                    "message": str(result.get("message") or ""),
                    "corrupt_ranges": result.get("corrupt_ranges"),
                    "data_ranges": result.get("data_ranges"),
                }
                persist_backup(point)
                summary["damaged"].append(point_id)
                LOGGER.warning(
                    "Verification found damaged data in restore point %s of chain %s (%s); it and the restore points "
                    "that build on it are marked corrupt and are not offered for restore",
                    point_id,
                    chain_id,
                    condense_disk_tool_message(str(result.get("message") or "")) or "damaged data",
                )
                continue
            ancestor = _damaged_ancestor(point, by_id, damaged)
            if ancestor:
                if status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT:
                    continue
                if status == POINT_CORRUPT and corruption.get("damaged_point_id") == ancestor:
                    continue
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "dependent",
                    "damaged_point_id": ancestor,
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                }
                persist_backup(point)
                summary["dependent"].append(point_id)
                continue
            if status != POINT_CORRUPT:
                continue
            if corruption.get("kind") == "damaged" and point_id not in cleared_by_check:
                continue
            point["status"] = "available"
            point["corruption"] = None
            persist_backup(point)
            summary["cleared"].append(point_id)
            LOGGER.info("Verification found restore point %s of chain %s intact again; it is no longer marked corrupt", point_id, chain_id)
        summary["corrupt_now"].extend(point_id for point_id, point in by_id.items() if point.get("status") == POINT_CORRUPT)
    return summary


def _verify_report_summary(report: dict[str, Any]) -> str:
    checked = int(report.get("checked_artifacts") or 0)
    if report.get("canceled"):
        return f"Verification stopped after {checked} artifact(s)"
    errors = report.get("errors") if isinstance(report.get("errors"), list) else []
    if errors:
        return f"{len(errors)} of {checked} backup artifact(s) failed verification"
    warnings = report.get("warnings") if isinstance(report.get("warnings"), list) else []
    suffix = f" with {len(warnings)} warning(s)" if warnings else ""
    return f"Verified {checked} backup artifact(s) across {report.get('checked_restore_points')} restore point(s){suffix}"


def _verify_artifact_progress_reporter(
    tracker: _VerifyProgressTracker, item_index: int
) -> Callable[[int, int], None]:
    def _report(percent: int, _block_index: int) -> None:
        tracker.report(item_index, percent)

    return _report


def _create_verify_session(
    backup_id: str,
    points: list[dict[str, Any]],
    *,
    job_id: str | None = None,
    trigger: str | None = None,
    scope: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    latest = points[-1] if points else {}
    task = {
        "id": str(uuid4()),
        "job_id": job_id,
        **({"trigger": trigger} if trigger else {}),
        **({"run_id": run_id} if run_id else {}),
        "task_type": "verify",
        "hypervisor_id": None,
        "resource_type": "virtual_machine",
        "resource_external_id": latest.get("vm_id"),
        "status": "running",
        "parameters": {
            "backup_id": backup_id,
            "vm_name": str(latest.get("vm_name") or "").strip() or None,
            "repository_id": latest.get("repository_id"),
            "repository_name": latest.get("repository_name"),
            "job_name": latest.get("job_name"),
            **({"trigger": trigger} if trigger else {}),
            **({"scope": scope} if scope else {}),
        },
        "result": {"progress": 0},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    what = {
        "newest_points": f"the newest restore point ({latest.get('id')}) and the points it builds on",
        "whole_chains": "every restore point",
    }.get(str(scope or ""), "")
    _append_task_log(
        task,
        level="info",
        message=f"Started verification of backup {backup_id}" + (f": {what}, {trigger} run of its job's verify schedule" if what else ""),
        component="session",
    )
    persist_task(task)
    return task


def _update_session_result(task_id: str, update: dict[str, Any], *, status: str | None = None) -> None:
    with TASK_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        if status is not None:
            task["status"] = status
        fields = dict(update)
        as_log_entry = bool(fields.pop("log_entry", True))
        current_result = task.get("result") if isinstance(task.get("result"), dict) else {}
        current_result.update(fields)
        task["result"] = current_result
        if as_log_entry and fields.get("message"):
            _append_task_log(task, level="info", message=str(fields["message"]), component="engine")
        task["updated_at"] = utc_now()
        try:
            persist_task(dict(task))
        except Exception as exc:
            LOGGER.warning("Failed to persist verify session progress for '%s': %s", task_id, exc)


def _verify_session_cancel_requested(task_id: str) -> bool:
    with TASK_LOCK:
        task = TASKS.get(task_id)
        return bool(task and task.get("cancel_requested"))


def _run_verify_session(
    backup_id: str,
    task_id: str,
    *,
    encryption_key: str | None = None,
    point_ids: set[str] | None = None,
    found_by: str = "backup verify",
) -> dict[str, Any]:
    try:
        report = verify_backup_chain(
            backup_id,
            encryption_key=encryption_key,
            progress_callback=lambda update: _update_session_result(
                task_id,
                {**update, "log_entry": False},
            ),
            should_cancel=lambda: _verify_session_cancel_requested(task_id),
            point_ids=point_ids,
            session_id=task_id,
            found_by=found_by,
        )
    except ApiError as exc:
        _update_session_result(
            task_id,
            {"progress": 100, "message": str(exc.message), "finished_at": utc_now()},
            status="failed",
        )
        raise
    except Exception as exc:
        LOGGER.exception("Verification of backup '%s' failed", backup_id)
        _update_session_result(
            task_id,
            {"progress": 100, "message": str(exc), "finished_at": utc_now()},
            status="failed",
        )
        raise

    if report.get("canceled"):
        status = "stopped"
    elif report["result"] == "invalid":
        status = "failed"
    else:
        status = "completed"
    _update_session_result(
        task_id,
        {
            "progress": 100,
            "message": _verify_report_summary(report),
            "verify": report,
            "finished_at": utc_now(),
        },
        status=status,
    )
    from . import notification_detectors

    notification_detectors.verify_finished(dict(TASKS.get(task_id) or {"id": task_id}), report)
    return report


_VERIFY_RUNS: set[str] = set()
_VERIFY_RUNS_LOCK = threading.Lock()


def job_verify_running(job_id: str) -> bool:
    with _VERIFY_RUNS_LOCK:
        return job_id in _VERIFY_RUNS


def _job_verify_targets(job_id: str) -> list[tuple[str, list[dict[str, Any]]]]:
    targets = []
    for vm_id, repository_id in _job_chains(job_id):
        chain_id = _chain_id_for_point(job_id, vm_id, repository_id)
        points = [point for point in grouped_backup_points().get(chain_id, []) if point.get("status") not in POINTS_LEAVING]
        if points:
            targets.append((chain_id, points))
    return targets


def _record_job_verify(job_id: str, run: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        stored = JOBS.get(job_id)
        if not stored:
            return
        fresh = dict(stored)
        fresh["last_verify"] = {**run, "session_ids": list(run.get("session_ids") or [])}
        persist_job(fresh)


def run_job_verify(job_id: str, *, trigger: str = "schedule") -> dict[str, Any] | None:
    job = resolve_job(record_id=job_id)
    _ensure(
        job.get("job_type") in BACKUP_KEEPING_JOB_TYPES,
        422,
        "invalid_job",
        f"{job.get('name')} keeps no restore points of its own to verify",
    )
    with _VERIFY_RUNS_LOCK:
        if job_id in _VERIFY_RUNS:
            return None
        _VERIFY_RUNS.add(job_id)
    try:
        with CATALOG_LOCK:
            fresh = dict(JOBS.get(job_id) or job)
            run_number = int(fresh.get("verify_runs") or 0) + 1
            every = int(fresh.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY)
            run = {
                "id": str(uuid4()),
                "run": run_number,
                "scope": "whole_chains" if run_number % every == 0 else "newest_points",
                "trigger": trigger,
                "started_at": utc_now(),
                "finished_at": None,
                "result": "running",
                "session_ids": [],
            }
            fresh["verify_runs"] = run_number
            fresh["last_verify"] = dict(run)
            persist_job(fresh)
        threading.Thread(target=_run_job_verify, args=(job_id, run), name=f"job-verify-{job_id}", daemon=True).start()
    except Exception:
        with _VERIFY_RUNS_LOCK:
            _VERIFY_RUNS.discard(job_id)
        raise
    LOGGER.info(
        "Job %s starts verify run %d (%s, %s): %s",
        job.get("name"),
        run["run"],
        run["scope"].replace("_", " "),
        trigger,
        "every restore point of each chain" if run["scope"] == "whole_chains" else "the newest restore point of each chain and the points it builds on",
    )
    return run


def newest_restore_path(points: list[dict[str, Any]]) -> set[str]:
    if not points:
        return set()
    by_id = {str(point.get("id") or ""): point for point in points}
    path: list[str] = []
    current: dict[str, Any] | None = points[-1]
    while current is not None and str(current.get("id") or "") not in path:
        path.append(str(current.get("id") or ""))
        if current.get("full_backup") or str(current.get("execution_type") or "") != "Incremental":
            return set(path)
        current = by_id.get(str(current.get("parent_point_id") or ""))
    fulls = [index for index, point in enumerate(points) if point.get("full_backup") or str(point.get("execution_type") or "") != "Incremental"]
    return {str(point.get("id") or "") for point in points[fulls[-1] if fulls else 0 :]}


def _run_job_verify(job_id: str, run: dict[str, Any]) -> None:
    results: list[str] = []
    try:
        name = str((JOBS.get(job_id) or {}).get("name") or job_id)
        for chain_id, points in _job_verify_targets(job_id):
            point_ids = None if run["scope"] == "whole_chains" else newest_restore_path(points)
            task = _create_verify_session(
                chain_id, points, job_id=job_id, trigger=str(run["trigger"]), scope=str(run["scope"]), run_id=str(run["id"])
            )
            run["session_ids"].append(task["id"])
            _record_job_verify(job_id, run)
            audit_service.record_server_start(
                function_id="backup.verify",
                target=audit_service.target_from_path({"backup_id": chain_id}),
                trigger=str(run["trigger"]),
                session_ids=[task["id"]],
                details={"job": audit_service.job_target(JOBS.get(job_id) or {"id": job_id})},
            )
            try:
                report = _run_verify_session(
                    chain_id, str(task["id"]), point_ids=point_ids, found_by=f"the verify schedule of job {name}"
                )
                results.append(str(report.get("result") or ""))
            except Exception:
                LOGGER.exception("Scheduled verify of chain %s of job %s failed", chain_id, name)
                results.append("invalid")
        if not results:
            run["result"] = "nothing_to_verify"
        elif "invalid" in results:
            run["result"] = "failed"
        elif "canceled" in results:
            run["result"] = "stopped"
        elif "warning" in results:
            run["result"] = "warning"
        else:
            run["result"] = "success"
    except Exception:
        LOGGER.exception("Verify run %s of job %s failed", run.get("id"), job_id)
        run["result"] = "failed"
    finally:
        run["finished_at"] = utc_now()
        _record_job_verify(job_id, run)
        with _VERIFY_RUNS_LOCK:
            _VERIFY_RUNS.discard(job_id)
        LOGGER.info("Verify run %d of job %s finished: %s", run.get("run"), job_id, run.get("result"))


def verify_backup_chain_request(
    backup_id: str, *, wait: bool = True, encryption_key: str | None = None
) -> dict[str, Any]:
    points = grouped_backup_points().get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)

    task = _create_verify_session(backup_id, points)
    task_id = str(task["id"])

    if wait:
        report = _run_verify_session(backup_id, task_id, encryption_key=encryption_key)
        return {**report, "session_id": task_id}

    thread = threading.Thread(
        target=_run_verify_session,
        args=(backup_id, task_id),
        kwargs={"encryption_key": encryption_key},
        name=f"verify-{task_id}",
        daemon=True,
    )
    thread.start()
    return {
        "id": backup_id,
        "session_id": task_id,
        "state": _session_state(task),
        "result": "running",
        "checked_restore_points": 0,
        "checked_artifacts": 0,
        "warnings": [],
        "errors": [],
    }


def _create_delete_session(backup_id: str, points: list[dict[str, Any]]) -> dict[str, Any]:
    latest = points[-1] if points else {}
    task = {
        "id": str(uuid4()),
        "job_id": None,
        "task_type": "delete",
        "hypervisor_id": None,
        "resource_type": "virtual_machine",
        "resource_external_id": latest.get("vm_id"),
        "status": "running",
        "parameters": {
            "backup_id": backup_id,
            "vm_name": str(latest.get("vm_name") or "").strip() or None,
            "repository_id": latest.get("repository_id"),
            "repository_name": latest.get("repository_name"),
        },
        "result": {"progress": 0},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    _append_task_log(task, level="info", message=f"Started deletion of backup {backup_id}", component="session")
    persist_task(task)
    return task


def _run_delete_session(
    backup_id: str,
    task_id: str,
    *,
    segment_id: str | None,
    force: bool,
    permanently: bool = False,
    user: str | None = None,
    point_ids: set[str] | None = None,
) -> dict[str, Any]:
    try:
        report = delete_backup_chain(
            backup_id,
            segment_id=segment_id,
            force=force,
            progress_callback=lambda update: _update_session_result(task_id, {**update, "log_entry": False}),
            permanently=permanently,
            user=user,
            point_ids=point_ids,
        )
    except ApiError as exc:
        _update_session_result(
            task_id,
            {"progress": 100, "message": str(exc.message), "finished_at": utc_now()},
            status="failed",
        )
        raise
    except Exception as exc:
        LOGGER.exception("Deletion of backup '%s' failed", backup_id)
        _update_session_result(
            task_id, {"progress": 100, "message": str(exc), "finished_at": utc_now()}, status="failed"
        )
        raise

    _update_session_result(
        task_id,
        {
            "progress": 100,
            "message": report.get("message") or "Backup chain deleted",
            "finished_at": utc_now(),
            "delete": report,
        },
        status="completed" if report.get("deleted") else "failed",
    )
    return report


# Sessions that read a restore point's chain while they are active: restores, and file-level restore sessions while
# they are open.
CHAIN_READER_TYPES = {"restore": "Restore session", "file_browse": "File-level restore session"}


def _sessions_reading_chain(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The restore and file-level restore sessions that are active for a restore point of the chain these points
    make up: the chain must keep its data until they have finished."""
    point_ids = {str(point.get("id") or "") for point in points} - {""}
    return [
        task
        for task in catalog_records(TASKS)
        if isinstance(task, dict)
        and str(task.get("task_type") or "") in CHAIN_READER_TYPES
        and _session_state(task) in _ACTIVE_SESSION_STATES
        and str((task.get("parameters") if isinstance(task.get("parameters"), dict) else {}).get("point_id") or "")
        in point_ids
    ]


def _ensure_chain_not_read(points: list[dict[str, Any]], backup_id: str, segment_id: str | None) -> None:
    what = "segment" if segment_id is not None else "chain"
    reading = replication_service.sessions_reading(str(points[0].get("job_id") or ""), str(points[0].get("vm_id") or ""))
    _ensure(
        not reading,
        409,
        "backup_chain_in_use",
        f"Replication session {reading[0]['id'] if reading else ''} is reading the restore points of this backup "
        f"chain to update its replica; delete the {what} once that run has finished",
        backup_id=backup_id,
        session_id=reading[0]["id"] if reading else None,
    )
    restoring = _sessions_reading_chain(points)
    if restoring:
        reader = restoring[0]
        until = "that restore has finished" if reader.get("task_type") == "restore" else "that session is closed"
        raise api_error(
            409,
            "backup_chain_in_use",
            f"{CHAIN_READER_TYPES[str(reader.get('task_type'))]} {reader['id']} is reading the restore points of this "
            f"backup chain; delete the {what} once {until}",
            backup_id=backup_id,
            session_id=reader["id"],
        )


def delete_backup_chain_request(
    backup_id: str, *, segment_id: str | None = None, force: bool = False, wait: bool = True, user: str | None = None
) -> dict[str, Any]:
    chains = grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    _ensure_chain_not_read(points, backup_id, segment_id)

    task = _create_delete_session(backup_id, points)
    task_id = str(task["id"])

    if wait:
        report = _run_delete_session(backup_id, task_id, segment_id=segment_id, force=force, user=user)
        return {**report, "session_id": task_id}

    thread = threading.Thread(
        target=_run_delete_session,
        args=(backup_id, task_id),
        kwargs={"segment_id": segment_id, "force": force, "user": user},
        name=f"delete-{task_id}",
        daemon=True,
    )
    thread.start()
    return {
        "id": backup_id,
        "session_id": task_id,
        "state": _session_state(task),
        "deleted": False,
        "restore_point_count": len(points),
        "artifacts_removed": False,
    }


def _point_repository_holds_immutable_backups(point: dict[str, Any]) -> bool:
    repository_id = str(point.get("repository_id") or "")
    if not repository_id:
        return False
    try:
        repository = _find_by_id(catalog_records(REPOSITORIES), repository_id, label="Repository")
    except ApiError:
        return False
    if not is_s3_repository(repository):
        return False
    return immutability_is_enabled(extract_s3_config(repository).get("immutability"))


_ACTIVE_SESSION_STATES = {"queued", "running", "stopping"}


def _chain_leftover_sessions(job_id: str, vm_id: str, repository: dict[str, Any]) -> list[dict[str, Any]]:
    from python.srv.services.backup_catalog import (
        _interrupted_task_output_location,
        _task_output_is_registered,
    )

    leftovers: list[dict[str, Any]] = []
    for task in catalog_records(TASKS):
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        if (
            str(task.get("task_type") or "") != "backup"
            or str(task.get("job_id") or "") != job_id
            or str(task.get("resource_external_id") or "") != vm_id
            or str(parameters.get("repository_id") or "") != str(repository.get("id") or "")
            or str(task.get("status") or "") in _ACTIVE_SESSION_STATES
        ):
            continue
        if is_s3_repository(repository):
            if result.get("failure_kind") != "interrupted":
                continue
        else:
            location = _interrupted_task_output_location(task)
            if location is None or not Path(location[1]).exists():
                continue
        if not _task_output_is_registered(str(task.get("id") or "")):
            leftovers.append(task)
    return leftovers


def _remove_empty_chain_folders(folders: set[Path], repository: dict[str, Any]) -> None:
    roots = _repository_storage_roots(repository)
    for folder in sorted(folders, key=lambda item: len(item.parts), reverse=True):
        current = folder
        while any(root in current.parents for root in roots):
            try:
                if not current.is_dir() or any(current.iterdir()):
                    break
                current.rmdir()
            except OSError:
                break
            LOGGER.info("Removed the empty folder %s that the deleted backup chain left in the repository.", current)
            current = current.parent


def _remove_emptied_point_folders(points: list[dict[str, Any]]) -> None:
    folders: dict[str, set[Path]] = {}
    for point in points:
        chain_folder = _point_chain_parent_folder(point)
        if chain_folder is not None:
            folders.setdefault(str(point.get("repository_id") or ""), set()).add(chain_folder)

    for repository_id, chain_folders in folders.items():
        repository = REPOSITORIES.get(repository_id)
        if isinstance(repository, dict) and not is_s3_repository(repository):
            _remove_empty_chain_folders(chain_folders, repository)


def _discard_chain_leftovers(points: list[dict[str, Any]]) -> None:
    from python.srv.services.backup_catalog import (
        _interrupted_task_output_location,
        discard_unregistered_output,
    )

    first = points[0] if points else {}
    repository = REPOSITORIES.get(str(first.get("repository_id") or ""))
    job_id, vm_id = str(first.get("job_id") or ""), str(first.get("vm_id") or "")
    if not isinstance(repository, dict) or not job_id or not vm_id:
        return

    folders: set[Path] = set()
    for point in points:
        chain_folder = _point_chain_parent_folder(point)
        if chain_folder is not None:
            folders.add(chain_folder)

    for task in _chain_leftover_sessions(job_id, vm_id, repository):
        location = _interrupted_task_output_location(task)
        if location is not None and not is_s3_repository(repository):
            folders.add(Path(location[1]).resolve().parent)
        LOGGER.info(
            "Discarding what session %s left in the repository: no restore point of the deleted chain records it.",
            task.get("id"),
        )
        try:
            discard_unregistered_output(task)
        except Exception:
            LOGGER.warning("Could not discard what session %s left in the repository.", task.get("id"), exc_info=True)

    if not is_s3_repository(repository):
        _remove_empty_chain_folders(folders, repository)


def _mark_for_deletion(point_ids: list[str]) -> str | None:
    requested_at = utc_now()
    lock_dates: list[datetime] = []
    for point_id in point_ids:
        record = BACKUPS.get(point_id)
        if not isinstance(record, dict):
            continue
        marked = dict(record)
        marked["status"] = POINT_DELETING
        marked["deletion_requested_at"] = record.get("deletion_requested_at") or requested_at
        persist_backup(marked)
        expires_at = str(marked.get("immutability_expires_at") or "").strip()
        try:
            if expires_at:
                lock_dates.append(_parse_dt(expires_at))
        except (TypeError, ValueError):
            continue
    return max(lock_dates).isoformat() if lock_dates else None


def _unmark_for_deletion(point: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        current = BACKUPS.get(str(point.get("id") or ""))
        if current is None or current.get("status") != POINT_DELETING:
            return
        persist_backup(
            {
                **current,
                "status": point.get("status") or "available",
                "deletion_requested_at": point.get("deletion_requested_at"),
            }
        )


def _deleting_point_message(point: dict[str, Any]) -> str:
    requested = point.get("deletion_requested_at")
    if not str(point.get("immutability_expires_at") or "").strip():
        return (
            f"Restore point is being deleted: its removal started on {requested} and part of its data may already "
            "be gone; the server finishes removing it"
        )
    return (
        f"Restore point is waiting for deletion: abr backup delete asked for it on {requested}, and it is "
        f"removed once its Object Lock expires ({point.get('immutability_expires_at')})"
    )


def _deletion_due(point: dict[str, Any], now: datetime) -> bool:
    try:
        return _parse_dt(str(point.get("immutability_expires_at") or "")) <= now
    except (TypeError, ValueError):
        return True


def sweep_deletions() -> None:
    try:
        purge_recycle_bin()
    except Exception:
        LOGGER.exception("Could not delete the restore points whose time in the recycle bin is up")
    retry_pending_deletions()


def retry_pending_deletions(now: datetime | None = None) -> int:
    current = now or _now_utc()
    removed = 0
    for chain_id, points in grouped_backup_points().items():
        pending = [point for point in points if point.get("status") == POINT_DELETING]
        if not pending:
            continue
        unmounted = _point_repository_unmounted(pending[-1])
        if unmounted:
            LOGGER.warning("Restore point(s) of backup chain %s waiting for deletion are kept: %s", chain_id, unmounted)
            continue
        removed_here = 0
        held: list[str] = []
        gone: list[dict[str, Any]] = []
        for segment in _segment_points(pending):
            for point in reversed(segment):
                point_id = str(point.get("id") or "")
                if not _deletion_due(point, current):
                    held.append(point_id)
                    break
                try:
                    if _delete_backup_artifacts_from_point(point):
                        delete_backup(point_id)
                    elif _point_repository_holds_immutable_backups(point):
                        held.append(point_id)
                        break
                    else:
                        _delete_local_point_cache(point)
                        delete_backup(point_id)
                except Exception:
                    LOGGER.exception("Could not remove restore point %s, which is waiting for deletion", point_id)
                    held.append(point_id)
                    break
                gone.append(point)
                removed_here += 1
        _remove_emptied_point_folders(gone)
        removed += removed_here
        if removed_here:
            LOGGER.info(
                "Removed %d restore point(s) of backup chain %s that were waiting for deletion: their Object Lock "
                "has expired",
                removed_here,
                chain_id,
            )
        refused = [point_id for point_id in held if _deletion_due(BACKUPS.get(point_id) or {}, current)]
        if refused:
            LOGGER.warning(
                "Restore point(s) %s of backup chain %s are waiting for deletion, but the storage still refuses to "
                "delete their data; they are tried again in %d s",
                ", ".join(refused),
                chain_id,
                env_int("BACKUPSERVER_DELETE_RETRY_SECONDS"),
            )
    return removed


_RECYCLE_BIN_LOCK = threading.RLock()


def _move_to_recycle_bin(
    backup_id: str,
    points: list[dict[str, Any]],
    days: int,
    *,
    segment_id: str | None,
    gfs_overridden: bool,
    user: str | None,
    progress_callback: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    with _RECYCLE_BIN_LOCK:
        purge_after = deleted_backups.move_to_bin(points, days, user=user)
    LOGGER.info(
        "Moved %d restore point(s) of backup chain %s to the recycle bin; they are deleted for good after %s",
        len(points),
        backup_id,
        purge_after,
    )
    if progress_callback is not None:
        progress_callback({"progress": 100, "message": f"Moved {len(points)} restore point(s) to the recycle bin"})
    result: dict[str, Any] = {
        "id": backup_id,
        "deleted": True,
        "restore_point_count": len(points),
        "artifacts_removed": False,
        "recycle_bin": {"restore_points": len(points), "keep_days": days, "purge_after": purge_after},
        "message": (
            f"Moved {len(points)} restore point(s) to the recycle bin. Their data stays in the repository until "
            f"{purge_after}, when the server deletes it for good; until then they are not restored, copied, verified "
            f"or used by a job. abr backup undelete --id {backup_id} brings them back; abr backup delete --id "
            f"{backup_id} run again deletes them now."
        ),
    }
    if segment_id is not None:
        result["segment_id"] = segment_id
    if gfs_overridden:
        result["gfs_protection_overridden"] = True
    return result


def _undelete_conflicts(points: list[dict[str, Any]], binned: list[dict[str, Any]]) -> list[str]:
    ids = {str(point.get("id") or "") for point in binned}

    def misplaced(chosen: list[dict[str, Any]]) -> set[str]:
        found: set[str] = set()
        for segment in _segment_points(chosen):
            members = {str(point.get("id") or "") for point in segment}
            found.update(
                str(point.get("id") or "")
                for point in segment
                if str(point.get("execution_type") or "") == "Incremental"
                and str(point.get("parent_point_id") or "")
                and str(point.get("parent_point_id") or "") not in members
            )
        return found

    live = [point for point in points if not deleted_backups.in_bin(point)]
    after = [point for point in points if not deleted_backups.in_bin(point) or str(point.get("id") or "") in ids]
    return sorted(misplaced(after) - misplaced(live) - ids)


def undelete_backup_chain(backup_id: str, *, segment_id: str | None = None) -> dict[str, Any]:
    with _RECYCLE_BIN_LOCK:
        points = grouped_backup_points().get(backup_id)
        if not points:
            raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
        binned = [point for point in points if deleted_backups.in_bin(point)]
        if segment_id is not None:
            binned = next(
                (segment for segment in _segment_points(binned) if str(segment[0].get("id") or "") == segment_id), []
            )
        _ensure(
            bool(binned),
            409,
            "backup_not_in_recycle_bin",
            (
                f"Restore point {segment_id} does not start a segment of backup chain {backup_id} in the recycle bin"
                if segment_id is not None
                else f"Backup chain {backup_id} has no restore point in the recycle bin: it was deleted for good, "
                "or it was never deleted"
            ),
            backup_id=backup_id,
            segment_id=segment_id,
        )
        conflicts = _undelete_conflicts(points, binned)
        _ensure(
            not conflicts,
            409,
            "backup_undelete_conflict",
            f"Restore point(s) {', '.join(conflicts)} were taken after these restore points were deleted and build "
            "on older ones; bringing these back would put them into one segment with those, which retention and "
            "segment deletes then cut wrongly, so they stay in the recycle bin",
            backup_id=backup_id,
            restore_point_ids=conflicts,
        )
        brought = deleted_backups.bring_back(binned)
    LOGGER.info("Brought %d restore point(s) of backup chain %s back from the recycle bin", brought, backup_id)
    return {
        "id": backup_id,
        "undeleted_restore_points": brought,
        "message": (
            f"Brought {brought} restore point(s) back from the recycle bin: they can be restored again, and the job's "
            "retention counts them again"
        ),
        "backup": backup_chain_to_dto(grouped_backup_points()[backup_id]),
    }


def purge_recycle_bin(now: datetime | None = None) -> int:
    moment = now or _now_utc()
    due: dict[str, set[str]] = {}
    for chain_id, points in grouped_backup_points().items():
        for point in points:
            if deleted_backups.purge_due(point, moment):
                due.setdefault(chain_id, set()).add(str(point.get("id") or ""))
    if not due:
        return 0
    block = clock_guard.retention_block()
    if block:
        LOGGER.warning("The recycle bin deleted nothing: %s", block)
        return 0
    purged = 0
    for chain_id, point_ids in due.items():
        with _RECYCLE_BIN_LOCK:
            current = {
                str(point.get("id") or "")
                for point in grouped_backup_points().get(chain_id) or []
                if deleted_backups.purge_due(point, moment)
            }
            ids = point_ids & current
            if not ids:
                continue
            chain_points = [point for point in grouped_backup_points()[chain_id] if point["id"] in ids]
            unmounted = _point_repository_unmounted(chain_points[-1])
            if unmounted:
                LOGGER.warning("Restore point(s) of backup chain %s due to leave the recycle bin are kept: %s", chain_id, unmounted)
                continue
            task = _create_delete_session(chain_id, chain_points)
            persist_task({**task, "trigger": "recycle_bin"})
            audit_service.record_server_start(
                function_id="backup.delete",
                target=audit_service.target_from_path({"backup_id": chain_id}),
                trigger="recycle_bin",
                session_ids=[task["id"]],
                details={"restore_point_ids": sorted(ids)},
            )
            try:
                report = _run_delete_session(
                    chain_id, str(task["id"]), segment_id=None, force=True, permanently=True, point_ids=ids
                )
            except Exception:
                LOGGER.exception("The recycle bin could not delete restore point(s) of backup chain %s", chain_id)
                continue
        purged += len(ids)
        LOGGER.info(
            "The recycle bin deleted %d restore point(s) of backup chain %s for good: %s",
            len(ids),
            chain_id,
            report.get("message") or "their time in the recycle bin is up",
        )
    return purged


def delete_backup_chain(
    backup_id: str,
    *,
    segment_id: str | None = None,
    force: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    permanently: bool = False,
    user: str | None = None,
    point_ids: set[str] | None = None,
) -> dict[str, Any]:
    chains = grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    if point_ids is not None:
        points = [point for point in points if str(point.get("id") or "") in point_ids]
        if not points:
            raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    elif segment_id is not None:
        # A segment is one full backup and the incrementals chained onto it —
        # the same grouping `apply_retention_to_chain` uses, keyed by the id of
        # the segment's oldest point (normally the full backup).
        segment = next((seg for seg in _segment_points(points) if seg[0]["id"] == segment_id), None)
        if segment is None:
            raise api_error(
                404, "backup_segment_not_found", "Backup segment not found",
                backup_id=backup_id, segment_id=segment_id,
            )
        points = segment
    _ensure_chain_not_read(points, backup_id, segment_id)
    in_use = [point for point in points if point.get("status") not in POINTS_LEAVING]
    gfs_protected_point_ids = [point["id"] for point in in_use if bool(point.get("gfs_protected"))]
    if gfs_protected_point_ids and not force:
        raise api_error(409, "gfs_protected_backup", "Backup delete would violate GFS protection", backup_id=backup_id)
    if gfs_protected_point_ids:
        LOGGER.warning(
            "Force-deleting GFS-protected backup chain: backup_id=%s segment_id=%s protected_points=%s",
            backup_id,
            segment_id,
            gfs_protected_point_ids,
        )
    inconsistent = [
        point["id"]
        for point in points
        if point["execution_type"] == "Incremental" and not point.get("parent_point_id")
    ]
    if inconsistent:
        raise api_error(409, "inconsistent_backup_chain", "Repository/catalog state is inconsistent", restore_point_ids=inconsistent)
    keep_days = 0 if permanently else deleted_backups.keep_days()
    if keep_days and in_use:
        return _move_to_recycle_bin(
            backup_id,
            in_use,
            keep_days,
            segment_id=segment_id,
            gfs_overridden=bool(gfs_protected_point_ids),
            user=user,
            progress_callback=progress_callback,
        )
    for repository_id in dict.fromkeys(str(point.get("repository_id") or "") for point in points):
        _ensure_share_mounted(REPOSITORIES.get(repository_id))

    artifacts_removed = True
    retained_points: list[str] = []

    def _emit(progress: int, message: str) -> None:
        if progress_callback is not None:
            progress_callback({"progress": progress, "message": message})

    kept_for_chain: list[str] = []
    deleted_points: list[dict[str, Any]] = []
    total_points = len(points)
    _emit(0, f"Deleting {total_points} restore point(s)")
    position = 0
    for segment in _segment_points(points):
        held_point_id: str | None = None
        for point in reversed(segment):
            position += 1
            _emit(
                int((position - 1) * 100 / total_points) if total_points else 100,
                f"Deleting restore point {position}/{total_points}",
            )
            point_id = str(point.get("id") or "")
            if held_point_id is not None:
                LOGGER.info(
                    "Keeping restore point %s: restore point %s, which needs it to restore, is still held "
                    "under Object Lock",
                    point_id,
                    held_point_id,
                )
                kept_for_chain.append(point_id)
                continue
            _mark_for_deletion([point_id])
            if _delete_backup_artifacts_from_point(point):
                delete_backup(point["id"])
                deleted_points.append(point)
                continue
            artifacts_removed = False
            if _point_repository_holds_immutable_backups(point):
                LOGGER.error(
                    "Object Lock refused the deletion of backup artifacts; keeping catalog entry for retry: "
                    "point=%s repository=%s",
                    point.get("id"),
                    point.get("repository_id"),
                )
                retained_points.append(point_id)
                held_point_id = point_id
                continue
            _delete_local_point_cache(point)
            delete_backup(point["id"])

    _remove_emptied_point_folders(deleted_points)
    if segment_id is None and len(points) == len(chains.get(backup_id) or []):
        _discard_chain_leftovers(points)

    kept_points = len(retained_points) + len(kept_for_chain)
    delete_after = _mark_for_deletion(retained_points + kept_for_chain) if retained_points else None
    _emit(100, f"Deleted {total_points - kept_points} of {total_points} restore point(s)")
    immutable_points = len(retained_points)
    result = {
        "id": backup_id,
        "deleted": not kept_points,
        "restore_point_count": len(points),
        "artifacts_removed": artifacts_removed,
    }
    if segment_id is not None:
        result["segment_id"] = segment_id
    if gfs_protected_point_ids:
        result["gfs_protection_overridden"] = True
    if not artifacts_removed:
        if immutable_points:
            result["immutable_restore_points"] = immutable_points
            result["retained_restore_point_ids"] = retained_points
            result["pending_deletion_restore_point_ids"] = retained_points + kept_for_chain
            result["delete_after"] = delete_after
        if kept_for_chain:
            result["kept_for_chain_restore_point_ids"] = kept_for_chain
        result["message"] = (
            (
                f"{immutable_points} restore point(s) are still held under S3 Object Lock"
                + (f" until {delete_after}" if delete_after else "")
                + ", so the storage refused to delete their data. They are marked for deletion and removed "
                "automatically once the lock expires; until then they cannot be restored or used by a job."
                + (
                    f" {len(kept_for_chain)} older restore point(s) they need to restore are marked with them."
                    if kept_for_chain
                    else ""
                )
            )
            if immutable_points
            else (
                "Catalog entry removed. Some backup files were outside this repository's storage root "
                "(e.g. an imported/reference chain) and were left untouched to avoid deleting another "
                "repository's data."
            )
        )
    return result


# ---- importing session folders --------------------------------------------------------------------------------------
#
# Sessions are found and read through the disk tool alone, in file and S3 repositories alike: list --recursive
# --metadata names every backup and metadata object under a folder, and a session is a folder that holds a manifest
# or a disk backup. Its manifest is manifest.abrm, or the manifest.json of a session written by 26.11 and earlier
# when the tool reports that there is no manifest.abrm.

# Folders that hold no backup session: the server's own metadata, and the probes of repository checks
_NOT_SESSION_FOLDERS = (".abr-catalog", IMMUTABILITY_PROBE_FOLDER)
_LOCK_PROBE_PREFIX = "abr-lock-check-"


class _ImportSession:
    """One session folder found under the import path, with its manifest once it is read."""

    def __init__(self, relative: str, abr_path: str, label: str) -> None:
        self.relative = relative
        self.abr_path = abr_path
        self.label = label
        self.manifest: dict[str, Any] | None = None
        self.legacy_path = ""
        self.error = ""

    @property
    def created_at(self) -> str:
        return str((self.manifest or {}).get("created_at") or "")


def _import_location(repository: dict[str, Any], path_value: str) -> tuple[str, str]:
    """Where to look for sessions: the folder the disk tool takes, and how to name it in messages.

    A file repository takes a folder of this server, a path relative to the repository or an absolute one. An S3
    repository takes a key prefix relative to the repository's own prefix; an empty path is the whole repository.
    """
    value = str(path_value or "").strip()
    for name in ("manifest.json", f"{MANIFEST_BACKUP_NAME}.abrm"):
        if value.rstrip("/").endswith(f"/{name}") or value == name:
            value = value.rstrip("/")[: -len(name)].rstrip("/")
    if is_s3_repository(repository):
        relative = value.replace("\\", "/").strip("/")
        prefix = normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
        if prefix and (relative == prefix or relative.startswith(f"{prefix}/")):
            relative = relative[len(prefix) :].strip("/")
        abr_path = "/".join(part for part in (prefix, relative) if part)
        bucket = str(extract_s3_config(repository).get("bucket") or "")
        return abr_path, f"s3://{bucket}/{abr_path}".rstrip("/")
    root = str(repository.get("path") or "")
    folder = Path(value).expanduser() if value else Path(root)
    if not folder.is_absolute():
        folder = Path(root) / folder
    return str(folder), str(folder)


def _is_session_folder_name(relative: str) -> bool:
    parts = [part for part in relative.split("/") if part]
    if any(part in _NOT_SESSION_FOLDERS for part in parts):
        return False
    return not any(part.startswith(_LOCK_PROBE_PREFIX) for part in parts)


def _sessions_under(repository: dict[str, Any], abr_path: str, label: str) -> list[_ImportSession]:
    """The session folders the disk tool lists under abr_path: those that hold a manifest or a disk backup."""
    try:
        backups, metadata = list_repository_names(repository, abr_path, recursive=True)
    except StorageToolError as exc:
        raise api_error(
            422, "invalid_import", f"The sessions under {label} cannot be listed: {exc}", path=label
        ) from exc
    folders: set[str] = set()
    for name in [*backups, *metadata]:
        folder, _, leaf = name.rpartition("/")
        if name in metadata and leaf != MANIFEST_BACKUP_NAME and name not in backups:
            # Metadata of its own, such as diagnostics, a marker or a configuration backup, makes no session
            continue
        if _is_session_folder_name(folder):
            folders.add(folder)
    sessions = []
    for relative in sorted(folders):
        session_path = f"{abr_path.rstrip('/')}/{relative}" if relative else abr_path
        session_label = f"{label.rstrip('/')}/{relative}" if relative else label
        sessions.append(_ImportSession(relative, session_path, session_label))
    return sessions


def _read_import_manifest(
    repository: dict[str, Any], session: _ImportSession, blobs: dict[str, str | StorageToolError] | None = None
) -> None:
    from python.srv.services import session_manifests

    try:
        session.manifest = session_manifests.load_repository_manifest(
            repository, session.abr_path, fetched=session_manifests.fetched_manifest(blobs, session.relative)
        )
    except session_manifests.ManifestNotFound:
        session.error = f"{session.label} holds disk backups but no manifest, so it cannot be imported"
        return
    except session_manifests.ManifestUnreadable as exc:
        session.error = str(exc)
        return
    if not is_s3_repository(repository) and not session.manifest.get("point_id"):
        legacy = Path(session.abr_path) / "manifest.json"
        if session.manifest.get("format_version") in (None, 1) and legacy.is_file():
            session.legacy_path = str(legacy)


def _same_folder(repository: dict[str, Any], first: str, second: str) -> bool:
    if not first or not second:
        return False
    if is_s3_repository(repository):
        return normalize_s3_prefix(first) == normalize_s3_prefix(second)
    try:
        return Path(first).resolve() == Path(second).resolve()
    except OSError:
        return first.rstrip("/") == second.rstrip("/")


def _imported_point_at(repository: dict[str, Any], abr_path: str) -> dict[str, Any] | None:
    from python.srv.services.session_manifests import point_storage_folder

    for point in normalized_backup_points():
        if str(point.get("repository_id") or "") != str(repository.get("id") or ""):
            continue
        if point.get("status") in POINTS_LEAVING:
            continue
        if _same_folder(repository, point_storage_folder(point, repository), abr_path):
            return point
    return None


def _manifest_parent_folder(repository: dict[str, Any], session: _ImportSession) -> str:
    """The folder of the session an incremental names as its parent, where the import found it."""
    manifest = session.manifest or {}
    chain_folder = session.abr_path.rstrip("/").rpartition("/")[0]
    parent_session = str(manifest.get("parent_session") or "").strip("/")
    if parent_session:
        own = str(manifest.get("session") or "").strip("/")
        # A session written into the same tree names its parent relative to the same root
        if own and session.abr_path.rstrip("/").endswith(own):
            root = session.abr_path.rstrip("/")[: -len(own)].rstrip("/")
            return f"{root}/{parent_session}" if root else parent_session
        return f"{chain_folder}/{parent_session.rpartition('/')[2]}"
    candidates = [manifest.get("parent_manifest_path")]
    candidates += [disk.get("parent_manifest_path") for disk in manifest.get("disks") or [] if isinstance(disk, dict)]
    recorded = next((str(value).strip() for value in candidates if str(value or "").strip()), "")
    if recorded:
        return f"{chain_folder}/{PurePosixPath(recorded.replace(chr(92), '/')).parent.name}"
    return ""


def _previous_session_in_chain(
    repository: dict[str, Any], session: _ImportSession, found: dict[str, _ImportSession]
) -> str:
    """The newest earlier session next to an incremental, for a manifest that names no parent."""
    chain_folder = session.abr_path.rstrip("/").rpartition("/")[0]
    siblings = [item for item in found.values() if item.abr_path.rstrip("/").rpartition("/")[0] == chain_folder]
    if len(siblings) <= 1:
        siblings = _sessions_under(repository, chain_folder, chain_folder)
        for sibling in siblings:
            if sibling.abr_path != session.abr_path:
                _read_import_manifest(repository, sibling)
    earlier = [
        (item.created_at, item.abr_path)
        for item in siblings
        if item.abr_path != session.abr_path and item.manifest and item.created_at and item.created_at < session.created_at
    ]
    return max(earlier)[1] if earlier else ""


def _imported_parent_point(
    repository: dict[str, Any], session: _ImportSession, vm_id: str, found: dict[str, _ImportSession]
) -> dict[str, Any]:
    parent_folder = _manifest_parent_folder(repository, session) or _previous_session_in_chain(repository, session, found)
    _ensure(
        bool(parent_folder),
        422,
        "invalid_import",
        f"{session.label} is an incremental backup, and no backup it builds on is found next to it, so it cannot be "
        "imported",
        path=session.label,
    )
    parent = _imported_point_at(repository, parent_folder)
    if parent is not None and str(parent.get("vm_id") or "") == vm_id:
        return parent
    raise api_error(
        409,
        "import_parent_missing",
        f"{session.label} is an incremental backup on {parent_folder}, which is not imported into repository "
        f"{repository.get('name')}; import {parent_folder} first",
        path=session.label,
        parent_path=parent_folder,
    )


def _import_session(
    repository: dict[str, Any], session: _ImportSession, found: dict[str, _ImportSession]
) -> dict[str, Any]:
    """Register one session folder as a restore point under the IDs its manifest names.

    The point keeps the restore point ID, the job ID and the session ID of its manifest, or for a manifest of 26.11
    and earlier an ID derived from the repository and the session, and a job or inventory the catalog lacks is
    recreated from the manifest, disabled, as the rebuild does.
    """
    # Imported at call time: catalog_rebuild imports this module, so a top-level import here would close the cycle.
    from python.srv.services import catalog_rebuild, session_manifests

    if session.manifest is None:
        raise api_error(422, "invalid_import", session.error or f"{session.label} cannot be read", path=session.label)
    already = _imported_point_at(repository, session.abr_path)
    if already is not None:
        raise api_error(
            409,
            "import_already_done",
            f"{session.label} is already in repository {repository.get('name')} as restore point {already['id']}",
            path=session.label,
            point_id=already["id"],
        )
    payload = session.manifest
    if not payload.get("vm_name") and not payload.get("name"):
        payload = {**payload, "vm_name": PurePosixPath(session.relative or session.label).name}
    vm_id = catalog_rebuild.manifest_vm_id(payload)
    if not vm_id:
        payload = {**payload, "vm_external_id": f"imported-{uuid4()}"}
        vm_id = payload["vm_external_id"]
    task_id = str(payload.get("task_id") or "") or PurePosixPath(session.abr_path.rstrip("/")).name
    point_id, how = catalog_rebuild.recovered_point_id(payload, str(repository["id"]), task_id, set(BACKUPS))
    incremental = catalog_rebuild.manifest_execution_type(payload) == "Incremental"
    parent = None
    if incremental:
        named = BACKUPS.get(str(payload.get("parent_point_id") or ""))
        if (
            isinstance(named, dict)
            and str(named.get("repository_id") or "") == str(repository["id"])
            and str(named.get("vm_id") or "") == vm_id
            and named.get("status") not in POINTS_LEAVING
        ):
            parent = normalize_backup_point(named)
        else:
            parent = _imported_parent_point(repository, session, vm_id, found)
    recovered = {"by": "import", "at": utc_now(), "repository_id": repository["id"], "source": "manifest", "point_id_from": how}
    point = catalog_rebuild.point_from_manifest(
        payload,
        repository=repository,
        session_abr_path=session.abr_path,
        point_id=point_id,
        task_id=task_id,
        parent=parent,
        legacy_path=session.legacy_path,
        recovered=recovered,
    )
    if incremental and parent is not None:
        # The incremental continues the chain its parent is in, also one imported before jobs were kept
        point["chain_id"] = parent.get("chain_id") or point["chain_id"]
    records = catalog_rebuild.recreate_missing_records([(point, payload)], repository, recovered)
    for job in records["jobs"]:
        point["job_name"] = job.get("name") or point.get("job_name")
    session_manifests.store_manifest(point["id"], payload)
    persist_backup(point)
    if task_id and task_id not in TASKS:
        persist_task(catalog_rebuild.recovered_task(point, payload, session.label, recovered))
    session_manifests.request_migration()
    session_lock.request_lock_pass_for(point)
    return point


def import_backup_request(*, path_value: str, repo_name: str | None = None, repo_id: str | None = None) -> dict[str, Any]:
    """Import the backup sessions of a folder this server did not write, in file and S3 repositories alike.

    A session folder imports that session and answers its chain. Any other folder, a repository root or a job's or
    VM's folder, imports every session under it, oldest first, so each incremental joins its full's chain.
    """
    from python.srv.services import session_manifests

    repository = stored_repository(name=repo_name, record_id=repo_id)
    abr_path, label = _import_location(repository, path_value)
    _ensure(
        is_s3_repository(repository) or Path(abr_path).exists(),
        404,
        "import_path_not_found",
        "Import path not found",
        path=label,
    )
    sessions = _sessions_under(repository, abr_path, label)
    _ensure(
        bool(sessions),
        422,
        "invalid_import",
        f"No backup session is found under {label}: a session is a folder that holds a manifest or a disk backup",
        path=label,
    )
    blobs = session_manifests.fetch_repository_manifests(repository, abr_path) if len(sessions) > 1 else None
    for session in sessions:
        _read_import_manifest(repository, session, blobs)
    single = len(sessions) == 1 and sessions[0].relative == ""
    found = {session.abr_path: session for session in sessions}
    if single:
        point = _import_session(repository, sessions[0], found)
        return get_backup_chain(point["chain_id"])

    ordered = sorted(sessions, key=lambda session: (session.created_at, session.label))
    results: list[dict[str, Any]] = []
    for session in ordered:
        entry: dict[str, Any] = {"path": session.label}
        try:
            point = _import_session(repository, session, found)
            entry.update({"result": "imported", "restore_point_id": point.get("id"), "backup_id": point.get("chain_id")})
        except ApiError as exc:
            entry["result"] = "already_imported" if exc.code == "import_already_done" else "failed"
            entry["message"] = exc.message
            known = _imported_point_at(repository, session.abr_path) if entry["result"] == "already_imported" else None
            if known is not None:
                entry.update({"restore_point_id": known.get("id"), "backup_id": known.get("chain_id")})
        results.append(entry)

    counts = {result: sum(1 for entry in results if entry["result"] == result) for result in ("imported", "already_imported", "failed")}
    LOGGER.info(
        "Imported %d backup session(s) from %s into repository %s (%d already there, %d failed)",
        counts["imported"],
        label,
        repository.get("name"),
        counts["already_imported"],
        counts["failed"],
    )
    return {
        "path": label,
        "repository_id": repository["id"],
        "repository_name": repository["name"],
        "sessions_found": len(results),
        **counts,
        "backup_ids": sorted({str(entry["backup_id"]) for entry in results if entry.get("backup_id")}),
        "sessions": results,
    }


def import_backup_chain(*, path_value: str, repo_name: str | None = None, repo_id: str | None = None) -> dict[str, Any]:
    """Import one session folder and answer its chain."""
    repository = stored_repository(name=repo_name, record_id=repo_id)
    abr_path, label = _import_location(repository, path_value)
    session = _ImportSession("", abr_path, label)
    _read_import_manifest(repository, session)
    if session.manifest is None and "holds disk backups but no manifest" in session.error:
        raise api_error(404, "import_path_not_found", "Import path not found", path=label)
    point = _import_session(repository, session, {session.abr_path: session})
    return get_backup_chain(point["chain_id"])


def sessions_not_in_catalog(repository: dict[str, Any]) -> list[str]:
    """The session folders of a repository the catalog does not hold, as the disk tool lists them."""
    from python.srv.services.session_manifests import point_storage_folder

    abr_path, label = _import_location(repository, "")
    if not abr_path:
        return []
    sessions = _sessions_under(repository, abr_path, label)
    known = [
        point_storage_folder(point, repository)
        for point in normalized_backup_points()
        if str(point.get("repository_id") or "") == str(repository.get("id") or "")
    ]
    return [
        session.label
        for session in sessions
        if session.relative and not any(_same_folder(repository, folder, session.abr_path) for folder in known)
    ]


def _inventory_host_records(inventory_id: str) -> list[dict[str, Any]]:
    hosts = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") == "host":
            hosts.append(resource)
    hosts.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return hosts


def _host_selector_aliases(value: Any) -> set[str]:
    raw = str(value or "").strip()
    if not raw:
        return set()
    aliases = {raw.lower()}
    candidate = raw if "://" in raw else f"//{raw}"
    parsed = urlparse(candidate)
    if parsed.hostname:
        aliases.add(str(parsed.hostname).lower())
    return aliases


def _inventory_label(inventory_id: Any) -> str:
    record = HYPERVISORS.get(str(inventory_id or ""))
    return str((record or {}).get("name") or inventory_id or "")


def _inventory_selector_aliases(inventory_id: str) -> set[str]:
    record = HYPERVISORS.get(inventory_id, {})
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    aliases: set[str] = set()
    for value in (
        record.get("address"),
        record.get("endpoint"),
        metadata.get("host"),
    ):
        aliases.update(_host_selector_aliases(value))
    return aliases


def _resolve_host(inventory_id: str, identifier: str) -> dict[str, Any]:
    lowered = identifier.lower()
    host_records = _inventory_host_records(inventory_id)
    matches = []
    for resource in host_records:
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        resource_aliases = {
            str(resource.get("external_id") or "").lower(),
            str(resource.get("name") or "").lower(),
        }
        resource_aliases.update(_host_selector_aliases(payload.get("management_ip")))
        resource_aliases.update(_host_selector_aliases(payload.get("address")))
        if lowered in resource_aliases:
            matches.append(resource)
    if not matches:
        inventory_aliases = _inventory_selector_aliases(inventory_id)
        if lowered in inventory_aliases:
            if len(host_records) == 1:
                return host_records[0]
            if len(host_records) > 1:
                raise api_error(
                    409,
                    "ambiguous_host",
                    "Target host matched the inventory endpoint, but the inventory contains multiple hosts. Use the discovered host name.",
                    inventory_id=inventory_id,
                    host=identifier,
                    available_hosts=[str(resource.get("name") or "") for resource in host_records],
                )
        raise api_error(404, "host_not_found", f"Target host not found in inventory {_inventory_label(inventory_id)}: {identifier}", inventory_id=inventory_id, host=identifier)
    if len(matches) > 1:
        raise api_error(409, "ambiguous_host", "Multiple hosts matched the provided selector", inventory_id=inventory_id, host=identifier)
    return matches[0]


def _validate_datastore_on_host(host: dict[str, Any], datastore: str) -> None:
    payload = host.get("payload") if isinstance(host.get("payload"), dict) else {}
    datastores = payload.get("datastores") if isinstance(payload.get("datastores"), list) else []
    lowered = datastore.lower()
    if not any(str(item).lower() == lowered for item in datastores):
        raise api_error(404, "datastore_not_found", "Target datastore is not available on the selected host", host=host.get("name"), datastore=datastore)


def _restore_point_artifact(point: dict[str, Any]) -> dict[str, Any]:
    return point.get("artifact") if isinstance(point.get("artifact"), dict) else {}


def _restore_point_placements(point: dict[str, Any]) -> list[dict[str, Any]]:
    placements = point.get("placements") if isinstance(point.get("placements"), list) else []
    return [item for item in placements if isinstance(item, dict)]


def _find_restore_point_placement(point: dict[str, Any], repo: dict[str, Any] | None) -> dict[str, Any] | None:
    placements = _restore_point_placements(point)
    if repo is None:
        return placements[0] if placements else None

    repo_id = str(repo.get("id") or "")
    for placement in placements:
        if str(placement.get("repository_id") or "") == repo_id:
            return placement

    point_repo_id = str(point.get("repository_id") or "")
    point_repo_name = str(point.get("repository_name") or "")
    matches_point_repository = bool(repo_id) and repo_id == point_repo_id
    matches_point_name = bool(point_repo_name) and str(repo.get("name") or "").lower() == point_repo_name.lower()
    if matches_point_repository or matches_point_name:
        artifact = _restore_point_artifact(point)
        return {
            "repository_id": repo.get("id"),
            "repository_name": repo.get("name"),
            "manifest_path": artifact.get("manifest_path"),
            "backup_root": artifact.get("backup_root"),
        }
    return None


def _select_restore_point_placement(point: dict[str, Any], repo: dict[str, Any] | None) -> dict[str, Any] | None:
    placement = _find_restore_point_placement(point, repo)
    if placement is None and repo is not None:
        raise api_error(
            404,
            "restore_point_not_in_repository",
            "Restore point is not available in the selected repository",
            point_id=point.get("id"),
            repository_id=repo.get("id"),
        )
    return placement


def _resolve_restore_manifest_path(point: dict[str, Any], placement: dict[str, Any] | None) -> str:
    """The manifest.json a restore point of 26.11 or earlier recorded, for the sessions without manifest.abrm.

    Empty for a newer point: the restore reads its manifest.abrm through the disk tool.
    """
    artifact = _restore_point_artifact(point)
    candidates = []
    if isinstance(placement, dict):
        candidates.append(placement.get("manifest_path"))
    candidates.append(artifact.get("manifest_path"))
    for value in candidates:
        path_value = str(value or "").strip()
        if path_value:
            return path_value
    return ""


def _restore_point_is_available(point: dict[str, Any]) -> bool:
    return str(point.get("status") or "available").lower() in {"available", "completed", "healthy"}


def _restore_point_size_bytes(point: dict[str, Any]) -> int | None:
    for field_name in ("size_bytes", "data_size_bytes"):
        raw = point.get(field_name)
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass

    artifact = _restore_point_artifact(point)
    total = 0
    found_any = False
    for disk in artifact.get("disks", []):
        if not isinstance(disk, dict):
            continue
        destination_path = str(disk.get("destination_path") or "").strip()
        if not destination_path:
            continue
        try:
            candidate = Path(destination_path)
            if candidate.is_file():
                total += candidate.stat().st_size
                found_any = True
        except OSError:
            continue
    manifest_path = str(artifact.get("manifest_path") or "").strip()
    if manifest_path:
        try:
            candidate = Path(manifest_path)
            if candidate.is_file():
                total += candidate.stat().st_size
                found_any = True
        except OSError:
            pass
    return total if found_any else None


def _restore_point_type(point: dict[str, Any]) -> str:
    return "full" if bool(point.get("full_backup")) or str(point.get("execution_type") or "") != "Incremental" else "incremental"


def restore_point_to_dto(point: dict[str, Any]) -> dict[str, Any]:
    return {
        "copy_source": point.get("copy_source") if isinstance(point.get("copy_source"), dict) else None,
        "id": point.get("id"),
        "restore_point_id": point.get("id"),
        "backup_id": point.get("chain_id"),
        "job_id": point.get("job_id"),
        "job_name": point.get("job_name"),
        "vm_id": point.get("vm_id"),
        "vm_name": point.get("vm_name"),
        "inventory_id": point.get("inventory_id"),
        "inventory_name": point.get("inventory_name"),
        "repository_id": point.get("repository_id"),
        "repository_name": point.get("repository_name"),
        "repository_type": point.get("repository_type"),
        "inventory": {
            "id": point.get("inventory_id"),
            "name": point.get("inventory_name"),
        },
        "repository": {
            "id": point.get("repository_id"),
            "name": point.get("repository_name"),
            "type": point.get("repository_type"),
        },
        "created_at": point.get("created_at"),
        "taken_at": restore_point_taken_at(point),
        "copied_at": restore_point_copied_at(point),
        "point_type": _restore_point_type(point),
        "execution_type": point.get("execution_type"),
        "execution_reason": point.get("execution_reason"),
        "size_bytes": _restore_point_size_bytes(point),
        "consistency_state": point.get("consistency_state") or point.get("consistency"),
        "consistency": point.get("consistency"),
        "consistency_reason": point.get("consistency_reason"),
        "status": point.get("status"),
        "available": _restore_point_is_available(point),
        "corruption": point.get("corruption") if point.get("status") == POINT_CORRUPT and isinstance(point.get("corruption"), dict) else None,
        "gfs_marks": point.get("gfs_marks"),
        "skipped_disks": _restore_point_artifact(point).get("skipped_disks") or [],
        "immutability_expires_at": point.get("immutability_expires_at"),
        "session_id": (point.get("origin") or {}).get("task_id") if isinstance(point.get("origin"), dict) else None,
        "session": _restore_point_artifact(point).get("session"),
        "server_id": point.get("server_id"),
        "job_type": point.get("job_type"),
        "manifest_pending": bool(point.get("manifest_pending")),
        "manifest_error": point.get("manifest_error") if point.get("manifest_pending") else None,
        "recovered": point.get("recovered") if isinstance(point.get("recovered"), dict) else None,
        "details": point.get("details") if isinstance(point.get("details"), dict) else None,
    }


def _restore_point_matches_vm(point: dict[str, Any], selector: str) -> bool:
    lowered = selector.lower()
    return str(point.get("vm_id") or "") == selector or str(point.get("vm_name") or "").lower() == lowered


def _restore_point_matches_backup(point: dict[str, Any], selector: str) -> bool:
    return str(point.get("chain_id") or "") == selector


def _restore_point_matches_inventory(point: dict[str, Any], selector: str) -> bool:
    lowered = selector.lower()
    return str(point.get("inventory_id") or "") == selector or str(point.get("inventory_name") or "").lower() == lowered


def list_restore_points(
    *, vm: str | None = None, backup_id: str | None = None, inventory: str | None = None, job: str | None = None
) -> list[dict[str, Any]]:
    vm_selector = str(vm or "").strip()
    backup_selector = str(backup_id or "").strip()
    inventory_selector = str(inventory or "").strip()
    job_selector = str(job or "").strip()
    points = normalized_backup_points()
    if job_selector:
        points = [
            point
            for point in points
            if str(point.get("job_id") or "") == job_selector
            or str(point.get("job_name") or "").lower() == job_selector.lower()
        ]
    if vm_selector:
        points = [point for point in points if _restore_point_matches_vm(point, vm_selector)]
    if backup_selector:
        points = [point for point in points if _restore_point_matches_backup(point, backup_selector)]
    if inventory_selector:
        points = [point for point in points if _restore_point_matches_inventory(point, inventory_selector)]
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [restore_point_to_dto(point) for point in points]


def _safe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _capacity_bytes_from_disk_entry(disk: dict[str, Any]) -> int | None:
    direct = _safe_int(disk.get("capacity_bytes"))
    if direct is not None and direct >= 0:
        return direct

    # "capacity_gb" is vCenter's field name; "size_gb" is what the generic /
    # simulated hypervisor discovery uses for the same value.
    capacity_gb = disk.get("capacity_gb", disk.get("size_gb"))
    if capacity_gb not in (None, ""):
        try:
            return int(float(capacity_gb) * 1024 * 1024 * 1024)
        except (TypeError, ValueError):
            return None

    capacity_mb = disk.get("capacity_mb")
    if capacity_mb not in (None, ""):
        try:
            return int(float(capacity_mb) * 1024 * 1024)
        except (TypeError, ValueError):
            return None
    return None


_PLATFORM_LABELS = {"vsphere": "VMware", "hyper-v": "Hyper-V", "proxmox-ve": "Proxmox VE", "xcp-ng": "XCP-ng"}
_POINT_KIND_TO_INVENTORY_TYPE = {"vcenter": "vsphere", "hyper-v": "hyper-v", "proxmox-ve": "proxmox-ve"}


def _point_inventory_type(point: dict[str, Any]) -> str | None:
    kind = str(point.get("hypervisor_kind") or "").strip().lower()
    return _POINT_KIND_TO_INVENTORY_TYPE.get(kind)


def _point_platform_label(point: dict[str, Any]) -> str:
    return _PLATFORM_LABELS.get(_point_inventory_type(point) or "", "source platform")


def _inventory_platform_label(inventory: dict[str, Any]) -> str:
    return _PLATFORM_LABELS.get(inventory_type_from_record(inventory), str(inventory.get("type") or "another platform"))


def _target_inventory_unavailable(inventory: dict[str, Any]) -> ApiError:
    name = inventory.get("name") or inventory.get("id")
    recorded = inventory.get("status_error")
    reason = str(recorded if recorded is not None else inventory.get("last_scan_error") or "").strip()
    if not reason:
        return api_error(
            409,
            "target_inventory_unavailable",
            f'Target inventory {name} is not reachable; abr inventory rescan --name "{name}" checks it again and says why',
            inventory_id=inventory.get("id"),
        )
    return api_error(
        409,
        "target_inventory_unavailable",
        f"Target inventory {name} is not reachable: {reason}",
        inventory_id=inventory.get("id"),
        error=reason,
    )


def _restore_target_kind_matches(point: dict[str, Any], inventory: dict[str, Any]) -> bool:
    """A restore point goes back to the platform it came from: nothing here
    converts a VM between hypervisors. Points of unknown origin (imported,
    mock) keep the old behaviour and may go anywhere except Hyper-V, whose
    restore needs a Hyper-V manifest."""
    expected = _point_inventory_type(point)
    actual = inventory_type_from_record(inventory)
    if expected:
        return actual == expected
    return actual != "hyper-v"


_CSV_PATH = re.compile(r"^([A-Za-z]:\\ClusterStorage\\[^\\]+)(?:\\(.*))?$", re.IGNORECASE)
_DRIVE_PATH = re.compile(r"^([A-Za-z]:)(?:\\(.*))?$")
_UNC_PATH = re.compile(r"^(\\\\[^\\]+\\[^\\]+)(?:\\(.*))?$")
# A Proxmox VE volume ID: a storage of two characters or more, which a Windows drive letter is not, and its volume.
_PVE_VOLUME = re.compile(r"^([A-Za-z][A-Za-z0-9_.-]*[A-Za-z0-9]):([^/\\:]\S*)$")


def _parse_windows_storage_path(raw: str) -> tuple[str | None, str | None, str | None]:
    """A Hyper-V disk path as (datastore, folder, file name): the datastore is
    the Cluster Shared Volume, drive or share the file lives on, which is
    what Hyper-V hosts report as their storage."""
    value = raw.replace("/", "\\")
    for pattern in (_CSV_PATH, _UNC_PATH, _DRIVE_PATH):
        match = pattern.match(value)
        if not match:
            continue
        datastore = match.group(1)
        if pattern is not _UNC_PATH:
            datastore = datastore[0].upper() + datastore[1:]
        rest = (match.group(2) or "").strip("\\")
        if not rest:
            return datastore, None, None
        parts = rest.split("\\")
        folder = "\\".join(parts[:-1]) or None
        return datastore, folder, parts[-1] or None
    return None, None, None


def _parse_datastore_path_parts(datastore_path: str | None) -> tuple[str | None, str | None, str | None]:
    raw = str(datastore_path or "").strip()
    volume = _PVE_VOLUME.match(raw)
    if volume:
        return volume.group(1), None, volume.group(2)
    if not raw.startswith("["):
        return _parse_windows_storage_path(raw) if raw else (None, None, None)
    if "]" not in raw:
        return None, None, None
    datastore, relative_path = raw.split("]", 1)
    datastore_name = datastore[1:].strip() or None
    relative = relative_path.strip()
    if not relative:
        return datastore_name, None, None
    folder = str(Path(relative).parent)
    if folder == ".":
        folder = ""
    return datastore_name, folder or None, Path(relative).name or None


def _load_restore_manifest_record(point: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import session_manifests

    try:
        return session_manifests.restore_manifest(point)
    except session_manifests.ManifestNotFound:
        LOGGER.debug("No manifest of restore point %s is found; falling back to discovered metadata", point.get("id"))
    except session_manifests.ManifestUnreadable as exc:
        LOGGER.warning("Unable to load the restore manifest of point %s: %s", point.get("id"), exc)
    return {}


def _inventory_resources_by_type(inventory_id: str, resource_type: str) -> list[dict[str, Any]]:
    resources = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") == resource_type:
            resources.append(resource)
    resources.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return resources


def _find_inventory_resource(
    inventory_id: str,
    resource_type: str,
    *,
    external_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any] | None:
    external_selector = str(external_id or "").strip()
    name_selector = str(name or "").strip().lower()
    for resource in _inventory_resources_by_type(inventory_id, resource_type):
        if external_selector and str(resource.get("external_id") or "") == external_selector:
            return resource
        if name_selector and str(resource.get("name") or "").strip().lower() == name_selector:
            return resource
    return None


def _source_disk_id(vm_id: str | None, index: int, disk: dict[str, Any], discovered: dict[str, Any] | None = None) -> str:
    for value in (
        disk.get("id"),
        disk.get("uuid"),
        disk.get("disk_id"),
        discovered.get("external_id") if isinstance(discovered, dict) else None,
    ):
        token = str(value or "").strip()
        if token:
            return token
    return f"{str(vm_id or 'vm').strip() or 'vm'}::disk::{index}"


def _source_nic_id(vm_id: str | None, index: int, adapter: dict[str, Any], discovered: dict[str, Any] | None = None) -> str:
    for value in (
        adapter.get("id"),
        adapter.get("nic_id"),
        discovered.get("external_id") if isinstance(discovered, dict) else None,
    ):
        token = str(value or "").strip()
        if token:
            return token
    return f"{str(vm_id or 'vm').strip() or 'vm'}::nic::{index}"


def _source_network_fallbacks(manifest_vm_config: dict[str, Any], discovered_nics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    manifest_adapters = manifest_vm_config.get("network_adapters") if isinstance(manifest_vm_config.get("network_adapters"), list) else []
    nic_count = max(len(manifest_adapters), len(discovered_nics))
    adapters = []
    for index in range(nic_count):
        manifest_adapter = manifest_adapters[index] if index < len(manifest_adapters) and isinstance(manifest_adapters[index], dict) else {}
        discovered = discovered_nics[index] if index < len(discovered_nics) else None
        payload = discovered.get("payload") if isinstance(discovered, dict) and isinstance(discovered.get("payload"), dict) else {}
        recorded_mac = str(manifest_adapter.get("mac_address") or manifest_adapter.get("mac") or "").strip()
        inventory_mac = str(payload.get("mac") or "").strip()
        adapters.append(
            {
                "id": _source_nic_id(manifest_vm_config.get("instance_uuid") or manifest_vm_config.get("name"), index + 1, manifest_adapter, discovered),
                "label": str(manifest_adapter.get("label") or (discovered or {}).get("name") or f"Network adapter {index + 1}"),
                "source_network": str(manifest_adapter.get("network") or payload.get("network") or "").strip() or None,
                "mac_address": recorded_mac or inventory_mac or None,
                "mac_address_source": "restore_point" if recorded_mac else "inventory" if inventory_mac else None,
                "model": str(manifest_adapter.get("model") or "").strip() or None,
                "connected": bool(manifest_adapter.get("connected", payload.get("connected", True))),
            }
        )
    return adapters


def _preserve_mac_problem(point: dict[str, Any], manifest: dict[str, Any]) -> str | None:
    point_id = str(point.get("id") or "")
    if _point_inventory_type(point) != "vsphere":
        return f"Keeping the MAC addresses is not supported for {_point_platform_label(point)} restore points yet"
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    adapters = [adapter for adapter in vm_config.get("network_adapters") or [] if isinstance(adapter, dict)]
    if not adapters:
        return f"Restore point {point_id} records no network adapters, so there are no MAC addresses to keep"
    without = [str(adapter.get("label") or f"Network adapter {index}") for index, adapter in enumerate(adapters, start=1) if not str(adapter.get("mac") or "").strip()]
    if without and any("model" in adapter for adapter in adapters):
        return (
            f"Restore point {point_id} records no MAC address for {', '.join(without)} (the VM had not been powered on "
            "with it), so it cannot keep them; restore it without keeping the MAC addresses"
        )
    if without:
        return (
            f"Restore point {point_id} was made before MAC addresses were recorded in backups, so it cannot keep "
            "them; restore it without keeping the MAC addresses"
        )
    return None


def _build_restore_source_vm(point: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    inventory_id = str(point.get("inventory_id") or "").strip()
    vm_id = str(manifest.get("vm_external_id") or point.get("vm_id") or "").strip() or None
    vm_name = str(manifest.get("vm_name") or point.get("vm_name") or "").strip() or "Restored VM"
    manifest_vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}

    vm_resource = None
    if inventory_id:
        vm_resource = _find_inventory_resource(inventory_id, "virtual_machine", external_id=vm_id, name=vm_name)
    vm_payload = vm_resource.get("payload") if isinstance(vm_resource, dict) and isinstance(vm_resource.get("payload"), dict) else {}

    disk_resources = []
    nic_resources = []
    if inventory_id and vm_id:
        disk_resources = [
            resource
            for resource in _inventory_resources_by_type(inventory_id, "disk")
            if isinstance(resource.get("payload"), dict) and str(resource["payload"].get("vm_id") or "") == vm_id
        ]
        nic_resources = [
            resource
            for resource in _inventory_resources_by_type(inventory_id, "network_adapter")
            if isinstance(resource.get("payload"), dict) and str(resource["payload"].get("vm_id") or "") == vm_id
        ]

    manifest_disks = manifest.get("disks") if isinstance(manifest.get("disks"), list) else []
    artifact_disks = _restore_point_artifact(point).get("disks") if isinstance(_restore_point_artifact(point).get("disks"), list) else []
    disk_entries = [entry for entry in manifest_disks if isinstance(entry, dict)] or [entry for entry in artifact_disks if isinstance(entry, dict)]

    disks = []
    original_datastore = None
    original_folder = None
    for index, disk_entry in enumerate(disk_entries, start=1):
        datastore_path = (
            str(disk_entry.get("datastore_path") or "").strip()
            or str(disk_entry.get("current_datastore_path") or "").strip()
            or None
        )
        discovered = None
        for candidate in disk_resources:
            payload = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else {}
            if str(disk_entry.get("uuid") or "").strip() and str(payload.get("uuid") or "").strip() == str(disk_entry.get("uuid") or "").strip():
                discovered = candidate
                break
            if datastore_path and str(payload.get("datastore_path") or "").strip() == datastore_path:
                discovered = candidate
                break
        discovered_payload = discovered.get("payload") if isinstance(discovered, dict) and isinstance(discovered.get("payload"), dict) else {}
        effective_path = datastore_path or str(discovered_payload.get("datastore_path") or "").strip() or None
        host_bytes = _restore_disk_host_bytes(artifact_disks, disk_entry)
        datastore_name, folder_name, _filename = _parse_datastore_path_parts(effective_path)
        if original_datastore is None and datastore_name:
            original_datastore = datastore_name
        if original_folder is None and folder_name:
            original_folder = folder_name
        disks.append(
            {
                "id": _source_disk_id(vm_id, index, disk_entry, discovered),
                "label": str(disk_entry.get("disk_label") or (discovered or {}).get("name") or f"Hard disk {index}"),
                "capacity_bytes": _capacity_bytes_from_disk_entry(disk_entry) or _capacity_bytes_from_disk_entry(discovered_payload),
                "used_bytes": host_bytes or _restore_disk_used_bytes(manifest, disk_entry),
                "used_bytes_on_host": bool(host_bytes),
                "provisioning": str(disk_entry.get("source_disk_type_name") or discovered_payload.get("source_disk_type_name") or "").strip() or None,
                "controller_type": str(disk_entry.get("controller_type") or discovered_payload.get("bus") or "scsi").strip() or None,
                "datastore_path": effective_path,
            }
        )

    adapters = _source_network_fallbacks(manifest_vm_config, nic_resources)
    host_name = str(manifest_vm_config.get("source_host") or "").strip() or None
    if host_name is None and isinstance(vm_payload, dict):
        host_id = str(vm_payload.get("host_external_id") or "").strip()
        if inventory_id and host_id:
            host_resource = _find_inventory_resource(inventory_id, "host", external_id=host_id, name=host_id)
            host_name = str((host_resource or {}).get("name") or host_id).strip() or None

    firmware = str(manifest_vm_config.get("firmware") or vm_payload.get("firmware") or "").strip().lower() or None
    if firmware not in {None, "bios", "efi"}:
        firmware = None

    return {
        "id": vm_id,
        "instance_uuid": str(manifest_vm_config.get("instance_uuid") or "").strip() or None,
        "name": vm_name,
        "guest_id": str(manifest_vm_config.get("guest_id") or "").strip() or None,
        "guest_os": str(manifest_vm_config.get("guest_os") or vm_payload.get("guest_os") or "").strip() or None,
        "firmware": firmware,
        "cpu_count": _safe_int(manifest_vm_config.get("num_cpu")) or _safe_int(vm_payload.get("num_cpu")) or _safe_int(vm_payload.get("vcpus")),
        "cores_per_socket": _safe_int(manifest_vm_config.get("cores_per_socket")),
        "tpm_enabled": manifest_vm_config.get("tpm_enabled") if isinstance(manifest_vm_config.get("tpm_enabled"), bool) else None,
        "memory_mb": _safe_int(manifest_vm_config.get("memory_mb")) or _safe_int(vm_payload.get("memory_mb")),
        "original_host": host_name,
        "original_datastore": original_datastore,
        "folder": str(manifest_vm_config.get("folder") or vm_payload.get("folder") or original_folder or "").strip() or None,
        "resource_pool": str(manifest_vm_config.get("resource_pool") or vm_payload.get("resource_pool") or "").strip() or None,
        "disks": disks,
        "nics": adapters,
    }


def _restore_target_datastore_id(inventory_id: str, datastore_name: str) -> str:
    return f"{inventory_id}::datastore::{datastore_name}"


def _restore_target_network_id(inventory_id: str, network_name: str) -> str:
    return f"{inventory_id}::network::{network_name}"


def _automatic_restore_host_id(hosts: list[dict[str, Any]], original_host: Any) -> str | None:
    """The host a restore without a chosen one lands on, among the hosts of
    one target environment: the source VM's own host when that environment
    has a host by its name, otherwise its first host."""
    original = str(original_host or "").strip().lower()
    return next(
        (item["id"] for item in hosts if original and str(item.get("name") or "").strip().lower() == original),
        hosts[0]["id"] if hosts else None,
    )


def _build_restore_target_hosts(inventory_id: str) -> list[dict[str, Any]]:
    hosts = []
    inventory = HYPERVISORS.get(inventory_id, {})
    inventory_status = str(inventory.get("status") or "unknown").strip().lower()
    default_status = "connected" if inventory_status in {"available", "ok", "connected", "unknown"} else inventory_status or "unknown"
    for resource in _inventory_host_records(inventory_id):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        host_id = str(resource.get("external_id") or resource.get("name") or "").strip()
        if not host_id:
            continue
        hosts.append(
            {
                "id": host_id,
                "inventory_id": inventory_id,
                "name": str(resource.get("name") or host_id),
                "status": str(payload.get("status") or default_status or "unknown"),
                "datastore_ids": [
                    _restore_target_datastore_id(inventory_id, str(item))
                    for item in (payload.get("datastores") if isinstance(payload.get("datastores"), list) else [])
                    if str(item).strip()
                ],
                "network_ids": [
                    _restore_target_network_id(inventory_id, str(item))
                    for item in (payload.get("networks") if isinstance(payload.get("networks"), list) else [])
                    if str(item).strip()
                ],
            }
        )
    return hosts


def _build_restore_target_datastores(inventory_id: str) -> list[dict[str, Any]]:
    # Walks host *records* directly (same source `_build_restore_target_hosts`
    # reads) rather than that function's already-flattened output, so it can
    # reach each host's `datastore_capacity` payload — capacity is per
    # datastore, not per host, so it's merged in here rather than carried on
    # the hosts DTO.
    datastore_index: dict[str, dict[str, Any]] = {}
    for resource in _inventory_host_records(inventory_id):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        host_id = str(resource.get("external_id") or resource.get("name") or "").strip()
        if not host_id:
            continue
        capacity_by_name = payload.get("datastore_capacity") if isinstance(payload.get("datastore_capacity"), dict) else {}
        for name in (payload.get("datastores") if isinstance(payload.get("datastores"), list) else []):
            name = str(name).strip()
            if not name:
                continue
            datastore_id = _restore_target_datastore_id(inventory_id, name)
            entry = datastore_index.setdefault(
                datastore_id,
                {
                    "id": datastore_id,
                    "inventory_id": inventory_id,
                    "name": name,
                    "free_bytes": None,
                    "capacity_bytes": None,
                    "host_ids": [],
                    "inactive_host_ids": [],
                },
            )
            if host_id not in entry["host_ids"]:
                entry["host_ids"].append(host_id)
            capacity = capacity_by_name.get(name) if isinstance(capacity_by_name, dict) else None
            if isinstance(capacity, dict) and capacity.get("active") is False and host_id not in entry["inactive_host_ids"]:
                entry["inactive_host_ids"].append(host_id)
            if isinstance(capacity, dict):
                if entry["capacity_bytes"] is None and capacity.get("capacity_bytes") is not None:
                    entry["capacity_bytes"] = _safe_int(capacity.get("capacity_bytes"))
                if capacity.get("free_bytes") is not None:
                    # A shared datastore's free space can drift slightly between
                    # hosts' cached views of it — take the most recently seen
                    # host's figure rather than freezing on the first.
                    entry["free_bytes"] = _safe_int(capacity.get("free_bytes"))
    return sorted(datastore_index.values(), key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))


def _build_restore_target_networks(inventory_id: str, *, fallback_names: list[str] | None = None) -> list[dict[str, Any]]:
    """Networks a restored VM's NICs can land on, each scoped to the hosts that
    actually expose it.

    ``host_ids`` comes from host discovery (a standard virtual switch, and so its
    port groups, belongs to one host). Names only known from VM NICs or from the
    source VM's own adapters get an empty ``host_ids``: their scope is unknown,
    and callers read that as "offer everywhere" rather than hiding them — an
    inventory discovered before per-host networks were collected must keep
    working instead of presenting an empty list.
    """
    network_index: dict[str, dict[str, Any]] = {}

    def _entry(name: str) -> dict[str, Any]:
        network_id = _restore_target_network_id(inventory_id, name)
        return network_index.setdefault(
            network_id,
            {
                "id": network_id,
                "inventory_id": inventory_id,
                "name": name,
                "host_ids": [],
            },
        )

    for host in _build_restore_target_hosts(inventory_id):
        for network_id in host.get("network_ids", []):
            network_name = network_id.split("::network::", 1)[1] if "::network::" in network_id else network_id
            entry = _entry(network_name)
            if host["id"] not in entry["host_ids"]:
                entry["host_ids"].append(host["id"])

    for resource in _inventory_resources_by_type(inventory_id, "network_adapter"):
        payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
        network_name = str(payload.get("network") or "").strip()
        if network_name:
            _entry(network_name)
    for fallback_name in fallback_names or []:
        if str(fallback_name).strip():
            _entry(str(fallback_name).strip())

    return sorted(network_index.values(), key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))


def _restore_network_available_on_host(network: dict[str, Any], host_id: str) -> bool:
    """Whether a target network can be used on a given host. A network with no
    known host scope stays available on every host (see
    :func:`_build_restore_target_networks`)."""
    host_ids = network.get("host_ids") if isinstance(network.get("host_ids"), list) else []
    return not host_ids or not host_id or host_id in host_ids


def _restore_host_identifier(host: dict[str, Any] | None) -> str:
    if not isinstance(host, dict):
        return ""
    return str(host.get("external_id") or host.get("id") or host.get("name") or "").strip()


def _build_restore_existing_vms(inventory_id: str) -> list[dict[str, Any]]:
    items = []
    for resource in _resolve_inventory_vm_records(inventory_id):
        vm_id = str(resource.get("external_id") or "").strip()
        vm_name = str(resource.get("name") or "").strip()
        if not vm_name:
            continue
        items.append(
            {
                "id": vm_id or vm_name,
                "inventory_id": inventory_id,
                "name": vm_name,
            }
        )
    return items


def _default_target_vm_name(inventory_id: str | None, source_vm_name: str, existing_vms: list[dict[str, Any]]) -> str:
    base_name = str(source_vm_name or "").strip() or "restored-vm"
    preferred = f"{base_name}-restored" if not base_name.endswith("-restored") else base_name
    relevant_names = {
        str(item.get("name") or "").strip().lower()
        for item in existing_vms
        if inventory_id is None or str(item.get("inventory_id") or "") == inventory_id
    }
    if preferred.lower() not in relevant_names:
        return preferred
    suffix = 2
    while f"{preferred}-{suffix}".lower() in relevant_names:
        suffix += 1
    return f"{preferred}-{suffix}"


def get_restore_context(restore_point_id: str) -> dict[str, Any]:
    point = _resolve_restore_source_point({"point_id": restore_point_id})
    manifest = _load_restore_manifest_record(point)
    source_vm = _build_restore_source_vm(point, manifest)
    inventories = [item for item in list_inventory_records() if _restore_target_kind_matches(point, item)]
    target_inventories = [
        {
            "id": str(item.get("id") or ""),
            "name": str(item.get("name") or ""),
            "type": str(item.get("type") or ""),
            "kind": str(item.get("kind") or ""),
            "status": str(item.get("status") or "unknown"),
        }
        for item in inventories
        if str(item.get("id") or "").strip()
    ]

    source_network_names = [str(item.get("source_network") or "").strip() for item in source_vm.get("nics", []) if str(item.get("source_network") or "").strip()]
    hosts = []
    datastores = []
    networks = []
    existing_vms = []
    for inventory in target_inventories:
        inventory_id = str(inventory["id"])
        hosts.extend(_build_restore_target_hosts(inventory_id))
        datastores.extend(_build_restore_target_datastores(inventory_id))
        networks.extend(
            _build_restore_target_networks(
                inventory_id,
                fallback_names=source_network_names if inventory_id == str(point.get("inventory_id") or "") else None,
            )
        )
        existing_vms.extend(_build_restore_existing_vms(inventory_id))

    default_inventory_id = next(
        (
            inventory["id"]
            for inventory in target_inventories
            if inventory["id"] == str(point.get("inventory_id") or "")
        ),
        target_inventories[0]["id"] if target_inventories else None,
    )
    default_hosts = [item for item in hosts if item.get("inventory_id") == default_inventory_id]
    default_host_id = _automatic_restore_host_id(default_hosts, source_vm.get("original_host"))
    default_datastores = [item for item in datastores if item.get("inventory_id") == default_inventory_id]
    default_datastore_id = next(
        (
            item["id"]
            for item in default_datastores
            if item.get("name") == source_vm.get("original_datastore") and (default_host_id is None or default_host_id in item.get("host_ids", []))
        ),
        next(
            (
                item["id"]
                for item in default_datastores
                if default_host_id is None or default_host_id in item.get("host_ids", [])
            ),
            default_datastores[0]["id"] if default_datastores else None,
        ),
    )
    # Only networks the default host can actually reach may be auto-paired —
    # pre-filling a port group that lives on another host's switch would hand the
    # user a mapping that fails at restore time.
    default_networks = [
        item
        for item in networks
        if item.get("inventory_id") == default_inventory_id
        and (default_host_id is None or _restore_network_available_on_host(item, default_host_id))
    ]
    default_network_index = {str(item.get("name") or ""): str(item.get("id") or "") for item in default_networks}
    default_network_mappings = []
    for nic in source_vm.get("nics", []):
        source_network = str(nic.get("source_network") or "").strip()
        default_network_mappings.append(
            {
                "source_nic_id": nic.get("id"),
                "target_network_id": default_network_index.get(source_network) or None,
            }
        )

    source_datastore_names: list[str] = []
    for disk in source_vm.get("disks", []):
        if not isinstance(disk, dict):
            continue
        name = _source_disk_datastore(disk)
        if name and name not in source_datastore_names:
            source_datastore_names.append(name)
    default_datastore_mappings = [
        {"source_datastore": name, "target_datastore_id": default_datastore_id}
        for name in source_datastore_names
    ]

    source_firmware = str(source_vm.get("firmware") or "").strip().lower()
    supports_disk_provisioning = any(
        str(disk.get("provisioning") or "").strip()
        for disk in source_vm.get("disks", [])
    )
    # In-place restore replaces the still-live source VM (create a fully
    # verified replacement at its original host/datastore, then retire the
    # original and rename the replacement into place) — it only makes sense
    # when that original placement is actually known.
    supports_in_place_restore = bool(source_vm.get("original_host")) and bool(source_vm.get("original_datastore"))
    preserve_mac_problem = _preserve_mac_problem(point, manifest)

    return {
        "restore_point": {
            "id": str(point.get("id") or ""),
            "backup_id": str(point.get("chain_id") or "") or None,
            "timestamp": point.get("created_at"),
            "type": _restore_point_type(point),
            "health": _normalize_backup_health(point.get("status")),
            "status": point.get("status"),
            "available": _restore_point_is_available(point),
            "repository_id": point.get("repository_id"),
            "repository": point.get("repository_name"),
            "repository_type": point.get("repository_type"),
            "inventory_id": point.get("inventory_id"),
            "inventory": point.get("inventory_name"),
            "job_id": point.get("job_id"),
            "job_name": point.get("job_name"),
        },
        "source_vm": source_vm,
        "targets": {
            "inventories": target_inventories,
            "hosts": hosts,
            "datastores": datastores,
            "networks": networks,
            "folders": [],
            "resource_pools": [],
            "existing_vms": existing_vms,
        },
        "defaults": {
            "restore_mode": "new_vm",
            "target_inventory_id": default_inventory_id,
            "target_host_id": default_host_id,
            "target_datastore_id": default_datastore_id,
            "target_vm_name": _default_target_vm_name(default_inventory_id, str(source_vm.get("name") or ""), existing_vms),
            "power_on_after_restore": False,
            "preserve_mac_addresses": False,
            "preserve_firmware": bool(source_firmware in {"bios", "efi"}),
            "connect_nics": True,
            "disk_provisioning": "original" if supports_disk_provisioning else None,
            "network_mappings": default_network_mappings,
            "datastore_mappings": default_datastore_mappings,
        },
        "capabilities": {
            "supports_in_place_restore": supports_in_place_restore,
            "supports_network_mapping": bool(source_vm.get("nics")),
            "supports_datastore_mapping": len(source_datastore_names) > 1,
            "supports_preserve_mac": preserve_mac_problem is None,
            "preserve_mac_unavailable_reason": preserve_mac_problem,
            "supports_power_on_after_restore": True,
            "supports_folder_selection": False,
            "supports_resource_pool_selection": False,
            "supports_connect_nics": True,
            "supports_disk_provisioning": supports_disk_provisioning,
        },
    }


def _resolve_restore_target_datastore(inventory_id: str, datastore_identifier: str, *, host: dict[str, Any]) -> dict[str, Any]:
    identifier = str(datastore_identifier or "").strip()
    _ensure(bool(identifier), 422, "invalid_restore", "Restore target datastore is required")
    host_payload = host.get("payload") if isinstance(host.get("payload"), dict) else {}
    _ensure(
        str(host_payload.get("status") or "").strip().lower() != "unavailable",
        409,
        "host_unavailable",
        f"Target host {host.get('name')} is unavailable: it did not answer the last inventory scan. Pick another "
        "host, or run abr inventory rescan once it is back",
        host=host.get("name"),
    )
    for datastore in _build_restore_target_datastores(inventory_id):
        datastore_id = str(datastore.get("id") or "")
        datastore_name = str(datastore.get("name") or "")
        if identifier == datastore_id or identifier.lower() == datastore_name.lower():
            host_id = str(host.get("external_id") or host.get("name") or "")
            _ensure(
                host_id in set(datastore.get("host_ids") or []),
                404,
                "datastore_not_found",
                "Target datastore is not available on the selected host",
                host=host.get("name"),
                datastore=identifier,
            )
            _ensure(
                host_id not in set(datastore.get("inactive_host_ids") or []),
                409,
                "datastore_inactive",
                f"Storage {datastore_name} is not active on node {host.get('name')}: mount or enable it there, run abr "
                "inventory rescan, or pick another storage",
                host=host.get("name"),
                datastore=datastore_name,
            )
            return datastore
    raise api_error(
        404,
        "datastore_not_found",
        f"Target datastore not found in inventory {_inventory_label(inventory_id)}: {identifier}",
        inventory_id=inventory_id,
        datastore=identifier,
    )


# Hyper-V's "dynamic" VHDX (and a differencing chain, restored as one dynamic
# disk) grows with its data the way a thin VMDK does.
_THIN_PROVISIONING_REQUESTS = {"thin", "thin-provisioned", "thin_provisioned", "vmfs_thin", "dynamic"}

_THIN_SOURCE_DISK_TYPES = {"vmfs_thin", "vmfs_sparse", "monolithic_sparse", "split_sparse", "dynamic", "differencing"}

_WHOLE_DISK_BACKUP_MODES = {"full", "incremental-full-fallback"}


def _restore_disk_host_bytes(artifact_disks: list[Any], disk_entry: dict[str, Any]) -> int | None:
    slot = str(disk_entry.get("slot") or disk_entry.get("disk_label") or "").strip()
    recorded = [
        disk
        for disk in artifact_disks
        if isinstance(disk, dict) and slot and str(disk.get("slot") or disk.get("disk_label") or "").strip() == slot
    ]
    for disk in (*recorded, disk_entry):
        allocated = _safe_int(disk.get("allocated_bytes"))
        if allocated:
            return allocated
    return None


def _restore_disk_used_bytes(manifest: dict[str, Any], disk_entry: dict[str, Any]) -> int | None:
    store_mode = str(disk_entry.get("store_mode") or "").strip().lower()
    backup_mode = str(manifest.get("backup_mode") or "").strip().lower()
    holds_whole_disk = store_mode == "full" or (
        not store_mode and backup_mode in _WHOLE_DISK_BACKUP_MODES
    )
    if not holds_whole_disk:
        return None
    used = _safe_int(disk_entry.get("logical_bytes"))
    return used if used is not None and used >= 0 else None


def _restore_disk_target_is_thin(disk: dict[str, Any], disk_provisioning: str | None) -> bool:
    requested = str(disk_provisioning or "").strip().lower()
    if requested and requested != "original":
        return requested in _THIN_PROVISIONING_REQUESTS
    return str(disk.get("provisioning") or "").strip().lower() in _THIN_SOURCE_DISK_TYPES


def _gib(value: int | None) -> str:
    if value is None:
        return "unknown"
    return f"{value / (1024 ** 3):.2f} GiB"


def _ensure_restore_target_capacity(
    disks: list[dict[str, Any]],
    datastore: dict[str, Any],
    restore_mode: str,
    disk_provisioning: str | None = None,
    *,
    original_removed_first: bool = False,
) -> None:
    requirements: list[int | None] = []
    thin_target = False
    host_measured = False
    for disk in disks:
        if not isinstance(disk, dict):
            continue
        if _restore_disk_target_is_thin(disk, disk_provisioning):
            thin_target = True
            host_measured = host_measured or bool(disk.get("used_bytes_on_host"))
            requirements.append(_safe_int(disk.get("used_bytes")))
        else:
            requirements.append(_safe_int(disk.get("capacity_bytes")))
    required = (
        sum(requirements) if requirements and all(value is not None for value in requirements) else None
    )
    second_copy = restore_mode == "in_place" and not original_removed_first
    required_total = None if required is None else required * (2 if second_copy else 1)
    free_bytes = _safe_int(datastore.get("free_bytes"))
    _ensure(
        required_total is None or free_bytes is None or free_bytes >= required_total,
        409,
        "insufficient_datastore_space",
        f"Datastore '{datastore.get('name')}' does not have enough free space for the disks that land on it: "
        f"{_gib(required_total)} required, {_gib(free_bytes)} free"
        + (
            " — a dynamic disk is measured by what it took on the host when the backup was made, "
            "not by its provisioned size"
            if host_measured
            else " — thin-provisioned disks are measured by the data the backup holds, "
            "not by their provisioned size"
            if thin_target
            else ""
        )
        + (
            " — an in-place restore needs room for a full second copy of the VM's disks "
            "while the original stays live during the swap"
            if second_copy
            else " — Proxmox VE removes the VM's disks before it writes the restored ones, so an in-place restore "
            "needs room for them once"
            if restore_mode == "in_place"
            else ""
        ),
        datastore=datastore.get("name"),
        free_bytes=free_bytes,
        required_bytes=required_total,
    )


def _source_disk_datastore(disk: dict[str, Any]) -> str:
    datastore_name, _folder, _filename = _parse_datastore_path_parts(disk.get("datastore_path"))
    return str(datastore_name or "").strip()


def _collect_restore_mapping(
    mappings: dict[str, str], source: str, target: str, *, flag: str, case_sensitive: bool = False
) -> None:
    def same(left: str, right: str) -> bool:
        return left == right if case_sensitive else left.lower() == right.lower()

    for existing_source, existing_target in mappings.items():
        if not same(existing_source, source):
            continue
        _ensure(
            same(existing_target, target),
            422,
            "invalid_restore",
            f"{flag} maps the same source twice, to different targets",
            source=existing_source,
            targets=[existing_target, target],
        )
        return
    mappings[source] = target


def _parse_restore_identifier_map(value: Any, *, flag: str, source_key: str, target_key: str) -> dict[str, str]:
    form = f"Each {flag} value must use the form <source>=<target> or <source>:<target>"
    if isinstance(value, dict):
        pairs = list(value.items())
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get(source_key), raw.get(target_key)))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            _ensure(separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()), 422, "invalid_restore", form, value=text)
            pairs.append((left, right))
    else:
        raise api_error(422, "invalid_restore", form)
    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_text = str(source or "").strip()
        target_text = str(target or "").strip()
        _ensure(bool(source_text) and bool(target_text), 422, "invalid_restore", form)
        _collect_restore_mapping(mappings, source_text, target_text, flag=flag)
    return mappings


def _restore_disk_identities(source_vm: dict[str, Any]) -> list[dict[str, Any]]:
    return [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]


def _carried_items(items: list[dict[str, Any]]) -> str:
    names = []
    for item in items:
        label, identifier = str(item.get("label") or "").strip(), str(item.get("id") or "").strip()
        names.append(f"{label} ({identifier})" if label and identifier else label or identifier)
    return ", ".join(name for name in names if name) or "none"


def _resolve_restore_disk_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--disk-datastore", source_key="source_disk", target_key="target_datastore"
    )
    if not overrides:
        return [], {}
    _ensure(
        restore_mode != "in_place",
        422,
        "invalid_restore",
        "In-place restore keeps every disk on its own datastore and cannot take a disk placement",
    )
    disks = _restore_disk_identities(source_vm)
    position_by_identifier: dict[str, int] = {}
    for position, disk in enumerate(disks, start=1):
        for identifier in (str(disk.get("id") or ""), str(disk.get("label") or "")):
            if identifier:
                position_by_identifier.setdefault(identifier.lower(), position)
    targets: list[dict[str, Any]] = []
    resolved: dict[str, dict[str, Any]] = {}
    for requested_disk, target_identifier in overrides.items():
        position = position_by_identifier.get(requested_disk.lower())
        _ensure(
            position is not None,
            422,
            "invalid_restore",
            f"Disk placement names a disk this restore point does not carry: {requested_disk} "
            f"(the point carries: {_carried_items(disks)})",
            disk=requested_disk,
            disks=[{"id": disk.get("id"), "label": disk.get("label")} for disk in disks],
        )
        datastore = _resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        disk = disks[position - 1]
        targets.append(
            {
                "index": position,
                "disk_id": disk.get("id"),
                "label": disk.get("label"),
                "target_datastore": target_name,
            }
        )
        resolved[target_name] = datastore
    return sorted(targets, key=lambda item: int(item["index"])), resolved


def _restore_disk_target_name(
    disk: dict[str, Any],
    position: int,
    disk_targets: dict[int, str],
    placement: dict[str, str],
    default_name: str,
) -> str:
    override = str(disk_targets.get(position) or "").strip()
    if override:
        return override
    return str(placement.get(_source_disk_datastore(disk)) or default_name).strip() or default_name


def _resolve_restore_nic_network_mappings(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any] | None,
    requested: Any,
) -> list[dict[str, Any]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--nic-network", source_key="source_nic", target_key="target_network"
    )
    if not overrides:
        return []
    nics = [nic for nic in (source_vm.get("nics") or []) if isinstance(nic, dict)]
    nic_by_identifier: dict[str, dict[str, Any]] = {}
    for nic in nics:
        for identifier in (str(nic.get("id") or ""), str(nic.get("label") or "")):
            if identifier:
                nic_by_identifier.setdefault(identifier.lower(), nic)
    source_networks = [
        str(nic.get("source_network") or "").strip() for nic in nics if str(nic.get("source_network") or "").strip()
    ]
    mappings: list[dict[str, Any]] = []
    for requested_nic, target_identifier in overrides.items():
        nic = nic_by_identifier.get(requested_nic.lower())
        _ensure(
            nic is not None,
            422,
            "invalid_restore",
            f"Adapter placement names an adapter this restore point does not carry: {requested_nic} "
            f"(the point carries: {_carried_items(nics)})",
            adapter=requested_nic,
            adapters=[{"id": item.get("id"), "label": item.get("label")} for item in nics],
        )
        network = _resolve_restore_target_network(
            inventory_id, target_identifier, source_networks=source_networks, host=host
        )
        mappings.append({"source_nic_id": nic.get("id"), "target_network_id": str(network.get("id") or "")})
    return mappings


def _resolve_restore_datastore_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    default_datastore: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    disks = [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]
    source_names: list[str] = []
    for disk in disks:
        name = _source_disk_datastore(disk)
        if name and name not in source_names:
            source_names.append(name)

    default_name = str(default_datastore.get("name") or "").strip()
    placement = {name: default_name for name in source_names}
    resolved = {default_name: default_datastore} if default_name else {}

    overrides = _parse_restore_datastore_map(requested)
    if restore_mode == "in_place":
        _ensure(
            not overrides,
            422,
            "invalid_restore",
            "In-place restore keeps every disk on its own datastore and cannot take a datastore mapping",
        )
        overrides = {name: name for name in source_names}

    by_lowercase = {name.lower(): name for name in source_names}
    for requested_source, target_identifier in overrides.items():
        source_name = by_lowercase.get(requested_source.lower(), "")
        _ensure(
            bool(source_name),
            422,
            "invalid_restore",
            "Datastore mapping names a datastore this VM does not use",
            source_datastore=requested_source,
            source_datastores=source_names,
        )
        datastore = _resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        placement[source_name] = target_name
        resolved[target_name] = datastore

    return placement, resolved


def _resolve_restore_target_network(
    inventory_id: str,
    network_identifier: str,
    *,
    source_networks: list[str],
    host: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identifier = str(network_identifier or "").strip()
    if not identifier:
        raise api_error(422, "invalid_restore", "Target network is required")
    networks = _build_restore_target_networks(inventory_id, fallback_names=source_networks)
    host_id = _restore_host_identifier(host)
    for network in networks:
        network_id = str(network.get("id") or "")
        network_name = str(network.get("name") or "")
        if identifier == network_id or identifier.lower() == network_name.lower():
            _ensure(
                _restore_network_available_on_host(network, host_id),
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                host=(host or {}).get("name"),
                network=identifier,
            )
            return network
    raise api_error(
        404,
        "network_not_found",
        f"Target network not found in inventory {_inventory_label(inventory_id)}: {identifier}",
        inventory_id=inventory_id,
        network=identifier,
    )


def _normalize_restore_mode(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in {"new_vm", "new-vm", "new"}:
        return "new_vm"
    if normalized in {"in_place", "in-place", "overwrite"}:
        return "in_place"
    raise api_error(
        422,
        "invalid_restore",
        "Restore mode must be one of: new_vm, in_place",
        restore_mode=value,
    )


def _normalize_restore_request_payload(payload: dict[str, Any], point: dict[str, Any]) -> dict[str, Any]:
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    network_mappings = payload.get("network_mappings") if isinstance(payload.get("network_mappings"), list) else []

    restore_mode = _normalize_restore_mode(payload.get("restore_mode"))
    target_inventory_id = str(target.get("inventory_id") or payload.get("target_inventory_id") or "").strip() or None
    target_inventory_name = str(target.get("inventory") or payload.get("target_inventory") or "").strip() or None
    target_host_identifier = str(target.get("host_id") or payload.get("target_host_id") or payload.get("target_host") or "").strip() or None
    target_datastore_identifier = (
        str(target.get("datastore_id") or payload.get("target_datastore_id") or payload.get("target_datastore") or "").strip() or None
    )
    target_vm_name = str(target.get("vm_name") or payload.get("target_vm_name") or payload.get("name") or "").strip() or None
    repository_id = str(payload.get("repository_id") or payload.get("repo_id") or "").strip() or None
    repository_name = str(payload.get("repository") or payload.get("repo") or "").strip() or None
    backup_id = str(payload.get("backup_id") or payload.get("backup") or "").strip() or None
    source_inventory_id = str(payload.get("inventory_id") or "").strip() or None
    force = bool(payload.get("force", False))

    has_explicit_target_block = bool(target)
    has_legacy_target_values = any([target_inventory_id, target_inventory_name, target_host_identifier, target_datastore_identifier, target_vm_name])
    if restore_mode is None:
        restore_mode = "new_vm" if has_explicit_target_block or has_legacy_target_values or not force else "in_place"

    return {
        "restore_point_id": str(payload.get("restore_point_id") or payload.get("point_id") or point.get("id") or "").strip(),
        "backup_id": backup_id,
        "repository_id": repository_id,
        "repository_name": repository_name,
        "source_inventory_id": source_inventory_id,
        "restore_mode": restore_mode,
        "target_inventory_id": target_inventory_id,
        "target_inventory_name": target_inventory_name,
        "target_host_identifier": target_host_identifier,
        "target_datastore_identifier": target_datastore_identifier,
        "target_vm_name": target_vm_name,
        "target_folder_id": str(target.get("folder_id") or "").strip() or None,
        "target_resource_pool_id": str(target.get("resource_pool_id") or "").strip() or None,
        "power_on_after_restore": bool(options.get("power_on_after_restore", payload.get("power_on", payload.get("power_on_after_restore", False)))),
        "preserve_mac_addresses": bool(options.get("preserve_mac_addresses", payload.get("preserve_mac_addresses", False))),
        "preserve_firmware": options.get("preserve_firmware") if "preserve_firmware" in options else payload.get("preserve_firmware"),
        "connect_nics": bool(options.get("connect_nics", payload.get("connect_nics", True))),
        "disk_provisioning": str(options.get("disk_provisioning") or payload.get("disk_provisioning") or payload.get("disk_type") or "").strip() or None,
        "network_mappings": [item for item in network_mappings if isinstance(item, dict)],
        "legacy_network_map": payload.get("network_map"),
        "datastore_map": payload.get("datastore_map") or payload.get("datastore_mappings"),
        "disk_datastore_map": payload.get("disk_datastore_map") or payload.get("disk_datastore_mappings"),
        "nic_network_map": payload.get("nic_network_map") or payload.get("nic_network_mappings"),
        "force": force,
    }


def _validate_restore_request_matches_point(payload: dict[str, Any], point: dict[str, Any]) -> None:
    restore_point_id = str(payload.get("restore_point_id") or "").strip()
    backup_id = str(payload.get("backup_id") or "").strip()
    source_inventory_id = str(payload.get("source_inventory_id") or "").strip()

    if restore_point_id and restore_point_id != str(point.get("id") or ""):
        raise api_error(
            409,
            "restore_point_mismatch",
            "Restore point selector does not match the selected restore point",
            requested_restore_point_id=restore_point_id,
            restore_point_id=point.get("id"),
        )
    if backup_id and backup_id != str(point.get("chain_id") or ""):
        raise api_error(
            409,
            "backup_mismatch",
            "Restore point does not belong to the selected backup chain",
            requested_backup_id=backup_id,
            backup_id=point.get("chain_id"),
        )
    if source_inventory_id and source_inventory_id != str(point.get("inventory_id") or ""):
        raise api_error(
            409,
            "inventory_mismatch",
            "Restore point does not belong to the selected inventory",
            requested_inventory_id=source_inventory_id,
            inventory_id=point.get("inventory_id"),
        )


def _resolve_restore_network_selection(
    *,
    point: dict[str, Any],
    manifest: dict[str, Any],
    target_inventory_id: str,
    mappings: list[dict[str, Any]],
    legacy_network_map: Any,
    host: dict[str, Any] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Resolve where the restored VM's network adapters go.

    Returns the source-network-name map every path produces, plus -- for
    per-adapter ``mappings`` -- one entry per mapped adapter, by its position in
    the manifest's ``network_adapters``. The name map alone cannot tell two
    adapters on the same source network apart (a distributed switch's port
    groups used to be recorded under one name, too), so it sent them all to
    whichever target was listed last; the engine applies the per-adapter
    entries first.
    """
    source_vm = _build_restore_source_vm(point, manifest)
    source_nics = [item for item in source_vm.get("nics", []) if isinstance(item, dict)]
    if not source_nics:
        return _parse_restore_network_map(legacy_network_map), []

    source_networks = [str(item.get("source_network") or "").strip() for item in source_nics if str(item.get("source_network") or "").strip()]
    # A port group on another host's virtual switch is not a valid destination
    # for this restore, so scope every lookup below to the selected host.
    host_id = _restore_host_identifier(host)
    all_networks = _build_restore_target_networks(target_inventory_id, fallback_names=source_networks)
    target_networks = [item for item in all_networks if _restore_network_available_on_host(item, host_id)]
    off_host_ids = {str(item.get("id") or "") for item in all_networks} - {str(item.get("id") or "") for item in target_networks}
    off_host_names = {str(item.get("name") or "") for item in all_networks} - {str(item.get("name") or "") for item in target_networks}
    target_network_ids = {str(item.get("id") or ""): item for item in target_networks}
    target_network_names = {str(item.get("name") or ""): item for item in target_networks}

    legacy = _parse_restore_network_map(legacy_network_map)
    _ensure_restore_network_map_targets(
        legacy,
        source_networks=source_networks,
        target_networks=target_networks,
        off_host_names=off_host_names,
        target_inventory_id=target_inventory_id,
        host=host,
    )

    if mappings:
        resolved: dict[str, str] = {}
        adapter_targets: dict[int, dict[str, Any]] = {}
        # _source_network_fallbacks builds one NIC per manifest adapter, in the
        # manifest's order, so a NIC's position here is its adapter's position
        # in vm_config.network_adapters -- which is what the engine indexes.
        source_index = {str(item.get("id") or ""): (position, item) for position, item in enumerate(source_nics)}
        requested_targets: dict[str, str] = {}
        for entry in mappings:
            source_nic_id = str(entry.get("source_nic_id") or "").strip()
            target_network_id = str(entry.get("target_network_id") or "").strip()
            if not source_nic_id and not target_network_id:
                continue
            _ensure(bool(source_nic_id and target_network_id), 422, "invalid_restore", "Each network mapping requires source_nic_id and target_network_id")
            _collect_restore_mapping(requested_targets, source_nic_id, target_network_id, flag="--nic-network")
            position, source_nic = source_index.get(source_nic_id) or (None, None)
            _ensure(source_nic is not None, 422, "invalid_restore", "Source network adapter not found", source_nic_id=source_nic_id)
            source_network = str(source_nic.get("source_network") or "").strip()
            _ensure(bool(source_network), 422, "invalid_restore", "Source network adapter is missing a source network", source_nic_id=source_nic_id)
            target_network = target_network_ids.get(target_network_id)
            _ensure(
                target_network is not None or target_network_id not in off_host_ids,
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                target_network_id=target_network_id,
                host=(host or {}).get("name"),
                inventory_id=target_inventory_id,
            )
            _ensure(
                target_network is not None,
                404,
                "network_not_found",
                f"Target network not found in inventory {_inventory_label(target_inventory_id)}: {target_network_id}",
                target_network_id=target_network_id,
                inventory_id=target_inventory_id,
            )
            target_network_name = str(target_network.get("name") or "")
            resolved[source_network] = target_network_name
            adapter_targets[position] = {
                "index": position,
                "label": source_nic.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
        for position, item in enumerate(source_nics):
            if position in adapter_targets:
                continue
            source_network = str(item.get("source_network") or "").strip()
            target_network_name = legacy.get(source_network) or (source_network if source_network in target_network_names else "")
            if not source_network or not target_network_name:
                continue
            adapter_targets[position] = {
                "index": position,
                "label": item.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
            resolved.setdefault(source_network, target_network_name)
        missing = [
            str(item.get("label") or item.get("id") or "network adapter")
            for position, item in enumerate(source_nics)
            if str(item.get("source_network") or "").strip() and position not in adapter_targets
        ]
        _ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", adapters=missing)
        return resolved, [adapter_targets[position] for position in sorted(adapter_targets)]

    if legacy:
        legacy = {
            **{
                source_network: source_network
                for source_network in source_networks
                if source_network not in legacy and source_network in target_network_names
            },
            **legacy,
        }
        missing = [source_network for source_network in source_networks if source_network not in legacy]
        _ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", networks=missing)
        return legacy, []

    automatic = {
        source_network: source_network
        for source_network in source_networks
        if source_network in target_network_names
    }
    missing = [source_network for source_network in source_networks if source_network and source_network not in automatic]
    _ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for the selected restore target", networks=missing)
    return automatic, []


def _ensure_restore_network_map_targets(
    legacy: dict[str, str],
    *,
    source_networks: list[str],
    target_networks: list[dict[str, Any]],
    off_host_names: set[str],
    target_inventory_id: str,
    host: dict[str, Any] | None,
) -> None:
    source_network_set = set(source_networks)
    target_network_names = {str(item.get("name") or "") for item in target_networks}
    for source_network, target_network_name in legacy.items():
        _ensure(
            source_network in source_network_set,
            422,
            "invalid_restore",
            f"Network map names a source network this restore point does not carry: {source_network} "
            f"(the point carries: {', '.join(sorted(source_network_set)) or 'none'})",
            source_network=source_network,
            networks=sorted(source_network_set),
        )
        if target_networks and target_network_name not in target_network_names:
            raise api_error(
                404,
                "network_not_found",
                (
                    "Target network is not available on the selected host"
                    if target_network_name in off_host_names
                    else f"Target network not found in inventory {_inventory_label(target_inventory_id)}: {target_network_name}"
                ),
                inventory_id=target_inventory_id,
                host=(host or {}).get("name"),
                network=target_network_name,
            )


def _parse_restore_network_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        mappings: dict[str, str] = {}
        for source, target in value.items():
            source_name = str(source or "").strip()
            target_name = str(target or "").strip()
            if source_name and target_name:
                mappings[source_name] = target_name
        return mappings
    if not value:
        return {}
    if not isinstance(value, list):
        raise api_error(
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
        )
    mappings: dict[str, str] = {}
    for raw in value:
        text = str(raw or "")
        left, separator, right = text.partition("=")
        if separator != "=":
            left, separator, right = text.partition(":")
        source_name = left.strip()
        target_name = right.strip()
        _ensure(
            separator in {"=", ":"} and bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
            value=text,
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--network-map", case_sensitive=True)
    return mappings


def _parse_restore_datastore_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        pairs = [(source, target) for source, target in value.items()]
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get("source_datastore"), raw.get("target_datastore") or raw.get("target_datastore_id")))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            _ensure(
                separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()),
                422,
                "invalid_restore",
                "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
                value=text,
            )
            pairs.append((left, right))
    else:
        raise api_error(
            422,
            "invalid_restore",
            "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
        )

    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_name = str(source or "").strip()
        target_name = str(target or "").strip()
        _ensure(
            bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each datastore mapping requires a source datastore and a target datastore",
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--datastore-map")
    return mappings


def restore_vm_list(*, inventory_name: str | None = None) -> list[dict[str, Any]]:
    points = normalized_backup_points()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in points:
        grouped[str(point.get("vm_id") or point.get("vm_name") or "")].append(point)
    items = []
    for vm_id, bucket in grouped.items():
        bucket.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
        latest = bucket[-1]
        items.append(
            {
                "vm_id": vm_id,
                "vm_name": latest.get("vm_name"),
                "inventory": {
                    "id": latest.get("inventory_id"),
                    "name": latest.get("inventory_name"),
                },
                "restore_available": True,
                "latest_restore_point": {
                    "id": latest.get("id"),
                    "created_at": latest.get("created_at"),
                    "repository": {
                        "id": latest.get("repository_id"),
                        "name": latest.get("repository_name"),
                    },
                },
            }
        )
    if inventory_name:
        lowered = inventory_name.lower()
        items = [item for item in items if isinstance(item.get("inventory"), dict) and str(item["inventory"].get("name") or "").lower() == lowered]
    items.sort(key=lambda item: (str(item["latest_restore_point"]["created_at"]), str(item["vm_id"])), reverse=True)
    return items


def restore_point_list(vm_id: str) -> list[dict[str, Any]]:
    _ensure(bool(vm_id), 422, "invalid_restore", "restore point list requires --vm-id")
    points = [point for point in normalized_backup_points() if str(point.get("vm_id") or "") == vm_id]
    if not points:
        raise api_error(404, "restore_points_not_found", "Restore points not found for VM", vm_id=vm_id)
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [restore_point_to_dto(point) for point in points]


def _create_backup_session(
    job: dict[str, Any],
    *,
    vm_id: str,
    vm_name: str,
    execution_type: str,
    execution_reason: str,
    target_repository: dict[str, Any] | None = None,
    run_id: str | None = None,
    requires_task_id: str | None = None,
) -> dict[str, Any]:
    task_parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
    parameters = dict(task_parameters)
    parameters.update(
        {
            "repository_id": (target_repository or {}).get("id") or job.get("repo_id"),
            "repository_name": (target_repository or {}).get("name") or job.get("repo_name"),
            "source_repository_id": job.get("repo_id") if target_repository else None,
            "vm_name": vm_name,
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
            "backup_mode_request": "full" if execution_type in {"ActiveFull", "SyntheticFull"} else "auto",
            "incremental": execution_type == "Incremental",
            "synthetic_full": execution_type == "SyntheticFull",
            "active_full": execution_type == "ActiveFull",
        }
    )
    for key in disk_transport.SESSION_KEYS:
        parameters.pop(key, None)
    parameters.update(session_transport_parameters(HYPERVISORS.get(str(job.get("inventory_id") or "")), job))
    if requires_task_id:
        parameters["requires_task_id"] = requires_task_id
    task = {
        "id": str(uuid4()),
        "job_id": job["id"],
        "task_type": "backup",
        "hypervisor_id": job.get("inventory_id"),
        "resource_type": "virtual_machine",
        "resource_external_id": vm_id,
        "status": "queued",
        "trigger": "manual",
        "run_id": run_id,
        "parameters": parameters,
        "result": {
            "progress": 0,
            "resolved_backup_type": execution_type,
            "resolved_backup_reason": execution_reason,
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    _append_task_log(task, level="info", message=f"Queued backup session for {vm_name}", component="session")
    _append_task_log(
        task,
        level="info",
        message=(
            f"Job {job.get('name')}: {execution_type} ({execution_reason}) of {vm_name} from inventory "
            f"{job.get('inventory_name')} to repository {parameters.get('repository_name')}"
        ),
        component="session",
    )
    LOGGER.info(
        "Backup session %s queued: job %s, VM %s (%s) of inventory %s, %s (%s), repository %s",
        task["id"],
        job.get("name"),
        vm_name,
        vm_id,
        job.get("inventory_name"),
        execution_type,
        execution_reason,
        parameters.get("repository_name"),
    )
    persist_task(task)
    return session_to_dto(task)


def _ensure_chain_can_be_merged(job: dict[str, Any]) -> None:
    from python.srv.services.synthetic_full import (
        SyntheticFullValidationError,
        resolve_source_chain,
        validate_chain,
    )

    repository_id = str(job.get("repo_id") or "") or None
    for vm_id, vm_name in zip(job.get("vm_ids") or [], job.get("vm_names") or []):
        try:
            validate_chain(resolve_source_chain(str(job["id"]), str(vm_id), repository_id))
        except SyntheticFullValidationError as exc:
            raise api_error(
                422,
                "chain_cannot_be_merged",
                str(exc),
                job_id=str(job.get("id") or ""),
                vm_id=str(vm_id),
                vm_name=str(vm_name),
            ) from exc
        mismatched = _chain_base_mismatches(str(job["id"]), str(vm_id), repository_id)
        _ensure(
            not mismatched,
            422,
            "chain_cannot_be_merged",
            f"The backup chain of {vm_name} holds incremental backups that were taken on another job's backup of "
            f"the same VM (restore points {', '.join(mismatched)}), so a synthetic full would merge their gaps. "
            "Run an active full instead (abr job start --full).",
            job_id=str(job.get("id") or ""),
            vm_id=str(vm_id),
            vm_name=str(vm_name),
            restore_point_ids=mismatched,
        )


def _job_vm_current_names(job: dict[str, Any]) -> list[str]:
    discovered = RESOURCES_BY_HV.get(str(job.get("inventory_id") or ""), {})
    names: list[str] = []
    for vm_id, stored_name in zip(job.get("vm_ids") or [], job.get("vm_names") or []):
        resource = discovered.get(("virtual_machine", str(vm_id)))
        names.append(str((resource or {}).get("name") or stored_name))
    return names


def start_job_record(
    job_id: str,
    *,
    force_full: bool = False,
    force_synthetic: bool = False,
    target_repository_id: str | None = None,
) -> dict[str, Any]:
    job = resolve_job(record_id=job_id)
    _ensure(
        not (force_full and force_synthetic),
        422,
        "invalid_job",
        "A run is either an active full or a synthetic full, not both",
    )
    _ensure(
        not recovered_job_unconfirmed(job),
        409,
        "recovered_job_not_ready",
        f"Job {job.get('name')} was recreated {_recovered_from(job)}: complete its inventory, give it its "
        "retention and enable it with abr job edit --enabled before it runs",
    )
    target_repository = None
    if target_repository_id:
        _ensure(
            force_synthetic,
            422,
            "invalid_job",
            "A target repository is only used by a synthetic full",
        )
        target_repository = _find_by_id(catalog_records(REPOSITORIES), target_repository_id, label="Repository")
        _ensure_hosts_reach_repository(job.get("inventory_id"), target_repository)
        _ensure(
            repository_supports_synthetic(normalize_repository_record(target_repository)),
            422,
            "invalid_job",
            f"Repository '{target_repository.get('name')}' cannot hold a merged backup",
            repository_id=target_repository_id,
        )
    if job["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        _ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a replication job: it keeps no backups of its own, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        active = _active_sessions_for_job(str(job["id"]))
        _ensure(
            not active,
            409,
            "job_already_running",
            f"Replication job {job.get('name')} is already running (session {active[0]['id'] if active else ''})",
            session_id=active[0]["id"] if active else None,
        )
    if job["job_type"] == config_backups.JOB_TYPE:
        _ensure(
            not (force_full or force_synthetic or target_repository_id),
            422,
            "invalid_job",
            f"{job.get('name')} is a config-backup job: it exports the catalog, so there is no active or synthetic "
            "full to start; abr job start runs it without options",
        )
        active = _active_sessions_for_job(str(job["id"]))
        _ensure(
            not active,
            409,
            "job_already_running",
            f"Config-backup job {job.get('name')} is already running (session {active[0]['id'] if active else ''})",
            session_id=active[0]["id"] if active else None,
        )
    if force_synthetic and job["job_type"] not in ("backup-copy", replication_service.REPLICATION_JOB_TYPE):
        _ensure_chain_can_be_merged(job)
    if job["job_type"] == "backup-copy":
        active = _active_sessions_for_job(str(job["id"]))
        _ensure(
            not active,
            409,
            "job_already_running",
            f"Backup copy job {job.get('name')} already has a session queued or running (session "
            f"{active[0]['id'] if active else ''}); start it again once that ends",
            session_id=active[0]["id"] if active else None,
        )
        missing = missing_copy_sources(job)
        _ensure(
            not has_no_source_left(job, missing),
            409,
            "backup_copy_no_source",
            no_source_left_message(job, missing),
            missing_source_jobs=missing["source_jobs"],
            missing_source_repositories=missing["source_repositories"],
        )
    sessions = []
    run_id = str(uuid4())
    run_started_at = utc_now()
    if job["job_type"] == replication_service.REPLICATION_JOB_TYPE:
        sessions.append(replication_service.create_replication_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == config_backups.JOB_TYPE:
        sessions.append(config_backups.create_config_backup_session(job, trigger="manual", run_id=run_id))
    elif job["job_type"] == "backup-copy":
        sessions.extend(
            create_copy_sessions(
                job,
                trigger="manual",
                run_id=run_id,
                force_full=force_full,
                force_synthetic=force_synthetic,
                include_idle=True,
            )
        )
    else:
        for vm_id, vm_name in zip(job.get("vm_ids") or [], _job_vm_current_names(job)):
            execution_type, execution_reason = resolve_job_execution(
                job, vm_id=vm_id, force_full=force_full, force_synthetic=force_synthetic
            )
            requires_task_id = None
            for phase_type, phase_reason in execution_phases(execution_type, execution_reason):
                session = _create_backup_session(
                    job,
                    vm_id=vm_id,
                    vm_name=vm_name,
                    execution_type=phase_type,
                    execution_reason=phase_reason,
                    target_repository=target_repository,
                    run_id=run_id,
                    requires_task_id=requires_task_id,
                )
                sessions.append(session)
                requires_task_id = session["id"]
    schedule = job.get("schedule")
    # A manual "Run now"/"Run full backup" must push next_incremental_run_at forward the
    # same way the scheduler does after its own dispatch (_dispatch_due_jobs
    # in job_scheduler.py) — otherwise a job whose scheduled time has already
    # arrived (or was already due when triggered manually) keeps a stale,
    # now-past next_incremental_run_at, and the scheduler's next poll (every 5s) sees it
    # as still due and fires it again right behind the manual run, which
    # looks like the job running twice.
    next_incremental_run_at = (
        schedule_next_run(schedule, after=_now_utc()).isoformat()
        if isinstance(schedule, dict) and bool(schedule.get("enabled", True))
        else job.get("next_incremental_run_at")
    )
    persisted = _persist_canonical_job(
        {
            **job,
            "last_run_at": utc_now(),
            "last_session_id": sessions[-1]["id"] if sessions else None,
            "last_run": job_run_record(run_id, trigger="manual", started_at=run_started_at, session_ids=[s["id"] for s in sessions]),
            "next_incremental_run_at": next_incremental_run_at,
            "updated_at": utc_now(),
        }
    )
    return {
        "job": {"id": persisted["id"], "name": persisted["name"], "job_type": persisted["job_type"]},
        "items": sessions,
    }


def _resolve_restore_source_point(payload: dict[str, Any]) -> dict[str, Any]:
    point_id = str(payload.get("point_id") or payload.get("restore_point_id") or "").strip()
    backup_id = str(payload.get("backup") or payload.get("backup_id") or "").strip()
    vm_selector = str(payload.get("vm") or "").strip()

    if point_id:
        points = {point["id"]: point for point in normalized_backup_points()}
        point = points.get(point_id)
        if point is None:
            raise api_error(404, "restore_point_not_found", "Restore point not found", point_id=point_id)
        return point

    _ensure(bool(backup_id), 422, "invalid_restore", "restore start requires --point-id/--restore-point or --backup")
    matching = _backup_points_newest_first(backup_id, vm_selector)
    if not matching:
        raise api_error(
            404,
            "restore_point_not_found",
            "Restore point not found for the selected backup",
            backup_id=backup_id,
            vm=vm_selector or None,
        )
    available = [point for point in matching if _restore_point_is_available(point)]
    return available[0] if available else matching[0]


def _backup_points_newest_first(backup_id: str, vm_selector: str) -> list[dict[str, Any]]:
    matching = [point for point in normalized_backup_points() if _restore_point_matches_backup(point, backup_id)]
    if vm_selector:
        matching = [point for point in matching if _restore_point_matches_vm(point, vm_selector)]
    return sorted(matching, key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)


def _skipped_newer_points(payload: dict[str, Any], point: dict[str, Any]) -> list[dict[str, Any]]:
    if str(payload.get("point_id") or payload.get("restore_point_id") or "").strip():
        return []
    backup_id = str(payload.get("backup") or payload.get("backup_id") or "").strip()
    newest_first = _backup_points_newest_first(backup_id, str(payload.get("vm") or "").strip())
    ids = [str(item.get("id") or "") for item in newest_first]
    point_id = str(point.get("id") or "")
    return newest_first[: ids.index(point_id)] if point_id in ids else []


def _unavailable_reason(point: dict[str, Any]) -> str:
    status = str(point.get("status") or "")
    corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
    if status == POINT_CORRUPT and corruption.get("kind") == "dependent":
        return f"it builds on restore point {corruption.get('damaged_point_id')}, whose data is damaged"
    if status == POINT_CORRUPT:
        found = f"{corruption.get('found_by') or 'verification'} on {corruption.get('found_at')}" if corruption.get("found_at") else "verification"
        return f"{found} found its data damaged"
    if status == POINT_CHAIN_BROKEN:
        return f"it builds on restore point {point.get('missing_ancestor_id')}, whose data is missing from the repository"
    if status == POINT_DELETING:
        return "it is being deleted"
    if status == deleted_backups.POINT_IN_BIN:
        return f"it is in the recycle bin until {point.get('purge_after')}"
    return f"its status is {status or 'unknown'}"


def newer_points_warning(skipped: list[dict[str, Any]], point: dict[str, Any]) -> dict[str, Any]:
    details = "; ".join(f"{item.get('id')} ({item.get('created_at')}): {_unavailable_reason(item)}" for item in skipped)
    return {
        "code": "newer_points_unavailable",
        "message": (
            f"Restoring restore point {point.get('id')} ({point.get('created_at')}), the newest of this backup that can "
            f"be restored; {len(skipped)} newer restore point(s) cannot be restored: {details}"
        ),
        "restore_point_ids": [str(item.get("id") or "") for item in skipped],
    }


def _inventory_vm_name_exists(inventory_id: str, vm_name: str) -> bool:
    lowered = vm_name.lower()
    return any(str(resource.get("name") or "").lower() == lowered for resource in _resolve_inventory_vm_records(inventory_id))


def _point_is_encrypted(point: dict[str, Any]) -> bool:
    if point.get("encryption_enabled") is not None:
        return bool(point.get("encryption_enabled"))
    job_id = str(point.get("job_id") or "")
    if not job_id or job_id not in JOBS:
        return False
    task_parameters = resolve_job(record_id=job_id).get("task_parameters")
    return bool(isinstance(task_parameters, dict) and task_parameters.get("encryption_enabled"))


def _job_key_by_id(job_id: str, key_id: Any) -> str | None:
    if key_id is None or not job_id or job_id not in JOBS:
        return None
    source_job = resolve_job(record_id=job_id)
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
    source_job = resolve_job(record_id=job_id)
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
    _ensure(
        key_problem is None,
        503,
        "credential_key_unavailable",
        f"{key_problem}. The encryption key given for this restore is not stored. {KEY_REPAIR_HINT}, then repeat "
        "the restore.",
        point_id=point_id,
    )
    own_key = _point_own_key(point) if given_key and _point_is_encrypted(point) else None
    _ensure(
        own_key is None or own_key == given_key,
        409,
        "encryption_key_mismatch",
        f"The encryption key given does not decrypt restore point {point_id}: the point was written with another key. "
        "Repeat the restore without an encryption key to use the stored one, or give the key the point was written with.",
        point_id=point_id,
    )
    encryption_key = given_key or _resolve_restore_encryption_key(point)
    _ensure(
        bool(encryption_key) or not _point_is_encrypted(point),
        409,
        "encryption_key_unavailable",
        "This restore point is encrypted and no decryption key is stored for it. Repeat the restore with an "
        "explicit encryption key.",
        point_id=point_id,
    )
    _ensure(
        not is_encrypted(encryption_key),
        409,
        "encryption_key_unreadable",
        unreadable_encryption_key_message("of this restore point"),
        point_id=point_id,
    )
    return encryption_key or None


def ensure_restore_point_available(point: dict[str, Any]) -> None:
    """Refuses a restore point whose data cannot be read, with the reason: a missing parent, a deletion, the recycle
    bin or corruption."""
    point_id = str(point.get("id") or "")
    missing_ancestor = str(point.get("missing_ancestor_id") or "") if point.get("status") == POINT_CHAIN_BROKEN else ""
    _ensure(
        _restore_point_is_available(point),
        409,
        "restore_point_unavailable",
        (
            f"Restore point is not available for restore: it builds on restore point {missing_ancestor}, whose data "
            "repo rescan found missing from the repository. Bring that data back and run repo rescan again, or "
            "restore an earlier point"
        )
        if missing_ancestor
        else _deleting_point_message(point)
        if point.get("status") == POINT_DELETING
        else deleted_backups.restore_refusal(point)
        if deleted_backups.in_bin(point)
        else corrupt_point_message(point)
        if point.get("status") == POINT_CORRUPT
        else "Restore point is not available for restore",
        point_id=point_id,
        status=point.get("status"),
        **({"missing_point_id": missing_ancestor} if missing_ancestor else {}),
    )


def plan_restore_session(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    point = _resolve_restore_source_point(payload)
    point_id = str(point.get("id") or "")
    ensure_restore_point_available(point)

    _ensure_share_mounted(REPOSITORIES.get(str(point.get("repository_id") or "")))
    request = _normalize_restore_request_payload(payload, point)
    _validate_restore_request_matches_point(request, point)

    restore_context = get_restore_context(point_id)
    manifest = _load_restore_manifest_record(point)
    source_vm = restore_context.get("source_vm") if isinstance(restore_context.get("source_vm"), dict) else {}
    defaults = restore_context.get("defaults") if isinstance(restore_context.get("defaults"), dict) else {}
    capabilities = restore_context.get("capabilities") if isinstance(restore_context.get("capabilities"), dict) else {}

    restore_mode = str(request.get("restore_mode") or "new_vm")
    force = bool(request.get("force"))
    if restore_mode == "in_place":
        _ensure(
            bool(capabilities.get("supports_in_place_restore")),
            422,
            "restore_mode_unsupported",
            "In-place VM restore is not currently supported by this backend",
        )
        _ensure(force, 422, "force_required", "--force is required to authorize an in-place restore")
    else:
        _ensure(not force, 422, "invalid_restore", "--force is only valid for in-place restore")

    _ensure(
        not request.get("target_folder_id"),
        422,
        "restore_option_unsupported",
        "Folder selection is not currently supported by this backend",
    )
    _ensure(
        not request.get("target_resource_pool_id"),
        422,
        "restore_option_unsupported",
        "Resource pool selection is not currently supported by this backend",
    )
    preserve_mac_addresses = bool(request.get("preserve_mac_addresses"))
    if preserve_mac_addresses:
        mac_problem = capabilities.get("preserve_mac_unavailable_reason") or (
            None if capabilities.get("supports_preserve_mac") else "Keeping the MAC addresses is not supported for this restore point"
        )
        _ensure(mac_problem is None, 422, "restore_option_unsupported", str(mac_problem), point_id=point_id, option="preserve_mac_addresses")

    repo = None
    if request.get("repository_id") or request.get("repository_name"):
        repo = resolve_repository(name=request.get("repository_name"), record_id=request.get("repository_id"))
        requested_repository_id = str(request.get("repository_id") or "").strip()
        if requested_repository_id and _find_restore_point_placement(point, repo) is None:
            raise api_error(
                404,
                "repository_mismatch",
                "Restore point does not belong to the selected repository",
                point_id=point.get("id"),
                requested_repository_id=requested_repository_id,
                repository_id=point.get("repository_id"),
            )
    placement = _select_restore_point_placement(point, repo)
    manifest_path = _resolve_restore_manifest_path(point, placement)

    target_inventory_id = str(request.get("target_inventory_id") or "").strip()
    target_inventory_name = str(request.get("target_inventory_name") or "").strip() or None
    if not target_inventory_id and not target_inventory_name:
        target_inventory_id = str(defaults.get("target_inventory_id") or "").strip()
    _ensure(bool(target_inventory_id or target_inventory_name), 422, "invalid_restore", "Restore target inventory is required")
    target_inventory = resolve_inventory(
        name=target_inventory_name,
        record_id=target_inventory_id or None,
        name_option="--target-inventory",
        id_option="--target-inventory-id",
    )
    _ensure(
        _restore_target_kind_matches(point, target_inventory),
        422,
        "restore_option_unsupported",
        f"A {_point_platform_label(point)} restore point can only be restored to a {_point_platform_label(point)} "
        f"inventory; '{target_inventory.get('name')}' is {_inventory_platform_label(target_inventory)}",
        inventory_id=target_inventory.get("id"),
    )
    if str(target_inventory.get("status") or "unknown").strip().lower() == "unavailable":
        raise _target_inventory_unavailable(target_inventory)
    _ensure(
        bool(_inventory_host_records(str(target_inventory["id"]))),
        409,
        "inventory_not_scanned",
        "Target inventory does not expose any discovered hosts. Run inventory rescan first.",
        inventory_id=target_inventory["id"],
    )

    # In-place restore has no user-chosen placement — it always targets the
    # source VM's own current host, datastore and name, enforced here rather
    # than merely by omission from the wizard, since the API can be called
    # directly (CLI, scripts) bypassing any UI-level restriction.
    if restore_mode == "in_place":
        target_host = str(source_vm.get("original_host") or "").strip()
        _ensure(
            bool(target_host),
            422,
            "invalid_restore",
            "In-place restore requires the source VM's original host to be known",
        )
    else:
        target_host = str(request.get("target_host_identifier") or "").strip()
        if not target_host:
            # No host chosen: a host of the TARGET environment. The context's
            # default is one of the restore point's own environment, which
            # another environment does not have (404 host_not_found).
            if str(defaults.get("target_inventory_id") or "") == str(target_inventory["id"]):
                target_host = str(defaults.get("target_host_id") or "").strip()
            else:
                target_host = str(
                    _automatic_restore_host_id(
                        _build_restore_target_hosts(str(target_inventory["id"])), source_vm.get("original_host")
                    )
                    or ""
                ).strip()
    _ensure(bool(target_host), 422, "invalid_restore", "Restore target host is required")
    host = _resolve_host(str(target_inventory["id"]), target_host)
    resolved_target_host_id = str(host.get("external_id") or host.get("name") or "").strip() or None
    resolved_target_host_name = str(host.get("name") or target_host).strip() or target_host

    if restore_mode == "in_place":
        target_datastore_identifier = str(source_vm.get("original_datastore") or "").strip()
        _ensure(
            bool(target_datastore_identifier),
            422,
            "invalid_restore",
            "In-place restore requires the source VM's original datastore to be known",
        )
    else:
        target_datastore_identifier = str(
            request.get("target_datastore_identifier") or defaults.get("target_datastore_id") or ""
        ).strip()
    _ensure(bool(target_datastore_identifier), 422, "invalid_restore", "Restore target datastore is required")
    datastore = _resolve_restore_target_datastore(str(target_inventory["id"]), target_datastore_identifier, host=host)
    resolved_target_datastore_id = str(datastore.get("id") or "").strip() or None
    target_datastore_name = str(datastore.get("name") or "").strip()
    datastore_placement, placement_datastores = _resolve_restore_datastore_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        default_datastore=datastore,
        requested=request.get("datastore_map"),
        restore_mode=restore_mode,
    )
    disk_targets, disk_target_datastores = _resolve_restore_disk_placement(
        source_vm,
        inventory_id=str(target_inventory["id"]),
        host=host,
        requested=request.get("disk_datastore_map"),
        restore_mode=restore_mode,
    )
    disk_target_by_index = {int(item["index"]): str(item["target_datastore"]) for item in disk_targets}
    disk_provisioning = str(request.get("disk_provisioning") or "").strip() or None
    for target_name, target_datastore in {**placement_datastores, **disk_target_datastores}.items():
        landing = [
            disk
            for position, disk in enumerate(source_vm.get("disks") or [], start=1)
            if isinstance(disk, dict)
            and _restore_disk_target_name(disk, position, disk_target_by_index, datastore_placement, target_datastore_name) == target_name
        ]
        if landing:
            _ensure_restore_target_capacity(
                landing,
                target_datastore,
                restore_mode,
                disk_provisioning,
                original_removed_first=str(target_inventory.get("kind") or "") == "proxmox-ve",
            )

    if restore_mode == "in_place":
        target_vm_name = str(source_vm.get("name") or point.get("vm_name") or "").strip()
    else:
        target_vm_name = str(request.get("target_vm_name") or defaults.get("target_vm_name") or point.get("vm_name") or "").strip()
    _ensure(bool(target_vm_name), 422, "invalid_restore", "Restore target VM name is required")
    _ensure_ascii_text(target_vm_name, field="Restore target VM name", code="invalid_restore", max_length=MAX_NAME_LENGTH)
    pve_name_problem = (
        vm_name_problem(target_vm_name)
        if restore_mode != "in_place" and str(target_inventory.get("kind") or "") == "proxmox-ve"
        else None
    )
    _ensure(pve_name_problem is None, 422, "invalid_restore", str(pve_name_problem))
    if restore_mode == "in_place":
        _ensure(
            _inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            404,
            "in_place_source_vm_not_found",
            "Source VM not found at its original location for in-place restore",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )
    else:
        _ensure(
            not _inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            409,
            "target_vm_exists",
            "VM with target name already exists",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )

    _ensure(
        restore_mode != "in_place"
        or not (
            request.get("network_mappings")
            or _parse_restore_network_map(request.get("legacy_network_map"))
            or request.get("nic_network_map")
        ),
        422,
        "invalid_restore",
        "In-place restore keeps every network adapter on its own network and cannot take a network mapping",
    )
    requested_network_mappings = [
        *(request.get("network_mappings") if isinstance(request.get("network_mappings"), list) else []),
        *_resolve_restore_nic_network_mappings(
            source_vm,
            inventory_id=str(target_inventory["id"]),
            host=host,
            requested=request.get("nic_network_map"),
        ),
    ]
    network_map, network_adapter_map = _resolve_restore_network_selection(
        point=point,
        manifest=manifest,
        target_inventory_id=str(target_inventory["id"]),
        mappings=requested_network_mappings,
        legacy_network_map=request.get("legacy_network_map"),
        host=host,
    )

    preserve_firmware_raw = request.get("preserve_firmware")
    if preserve_firmware_raw is None:
        preserve_firmware = bool(defaults.get("preserve_firmware"))
    else:
        preserve_firmware = bool(preserve_firmware_raw)
    source_firmware = str(source_vm.get("firmware") or "").strip().lower()
    if source_firmware == "efi" and not preserve_firmware:
        raise api_error(
            422,
            "firmware_preservation_required",
            "EFI restore points must preserve EFI firmware to avoid boot failure",
            restore_point_id=point_id,
        )
    requested_firmware = source_firmware if preserve_firmware and source_firmware in {"bios", "efi"} else None

    scenario = "backup_copy" if repo is not None and str(repo.get("id") or "") != str(point.get("repository_id") or "") else "out_of_place"
    power_on = bool(request.get("power_on_after_restore"))
    connect_nics = bool(request.get("connect_nics"))
    encryption_key = restore_point_key(point, str(payload.get("encryption_key") or ""))
    transport_parameters = session_transport_parameters(target_inventory)
    if transport_parameters:
        problem = disk_transport.transport_problem(
            transport_parameters["vsphere_transport"], library=disk_transport.parameters_library(transport_parameters)
        )
        _ensure(problem is None, 503, "transport_unavailable", str(problem), transport=transport_parameters["vsphere_transport"])
    task = {
        "id": str(uuid4()),
        "job_id": None,
        "task_type": "restore",
        "hypervisor_id": target_inventory["id"],
        "resource_type": "virtual_machine",
        "resource_external_id": point.get("vm_id") or point_id,
        "source_resource_available": bool(point.get("inventory_id")),
        "status": "queued",
        "parameters": {
            "point_id": point_id,
            "scenario": scenario,
            "restore_mode": restore_mode,
            "target_inventory_id": target_inventory["id"],
            "target_inventory_name": target_inventory["name"],
            "target_host": target_host,
            "target_host_id": resolved_target_host_id,
            "target_host_name": resolved_target_host_name,
            "target_datastore_id": resolved_target_datastore_id,
            "target_datastore_name": target_datastore_name,
            "datastore_map": datastore_placement or None,
            "disk_datastore_map": disk_targets or None,
            "target_vm_name": target_vm_name,
            # The VM the restore point was taken from -- kept alongside the
            # target so a restore session can name both ends (see
            # _session_vm_names); the point itself may be deleted later.
            "source_vm_name": str(point.get("vm_name") or "").strip() or None,
            "repository_id": (placement or {}).get("repository_id") if isinstance(placement, dict) else (repo["id"] if repo else point.get("repository_id")),
            "repository_name": (placement or {}).get("repository_name") if isinstance(placement, dict) else (repo["name"] if repo else point.get("repository_name")),
            "manifest_path": manifest_path,
            "backup_root": (placement or {}).get("backup_root") if isinstance(placement, dict) else _restore_point_artifact(point).get("backup_root"),
            "network_map": network_map,
            "network_adapter_map": network_adapter_map or None,
            "force": force,
            "power_on": power_on,
            "connect_nics": connect_nics,
            "preserve_mac_addresses": preserve_mac_addresses,
            "firmware": requested_firmware,
            **({"disk_type": disk_provisioning} if disk_provisioning else {}),
            **({"encryption_key": encryption_key} if encryption_key else {}),
            **session_transport_parameters(target_inventory),
        },
        "result": {
            "progress": 0,
            "scenario": scenario,
        },
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    skipped = _skipped_newer_points(payload, point)
    if skipped:
        task["warnings"] = [newer_points_warning(skipped, point)]
    mode_label = "In-place" if restore_mode == "in_place" else "Out-of-place"
    placement_text = ", ".join(f"{source} -> {target}" for source, target in sorted((datastore_placement or {}).items()))
    network_text = ", ".join(f"{source} -> {target}" for source, target in sorted((network_map or {}).items()))
    restore_summary = (
        f"{mode_label} recovery of {point.get('vm_name') or point.get('vm_id')} from restore point {point_id} "
        f"({restore_point_taken_at(point)}, {_restore_point_type(point)}"
        + (f", copied {restore_point_copied_at(point)}" if restore_point_copied_at(point) else "")
        + f") to {target_vm_name} on "
        f"{target_inventory['name']}/{resolved_target_host_name}, storage {target_datastore_name}"
        + (f", datastore mapping {placement_text}" if placement_text and restore_mode != "in_place" else "")
        + (f", network mapping {network_text}" if network_text and restore_mode != "in_place" else "")
        + (", power on afterwards" if power_on else "")
    )
    return task, point, restore_summary


_RESTORE_START_LOCK = threading.Lock()


def _restore_onto_same_new_vm(parameters: dict[str, Any]) -> dict[str, Any] | None:
    if parameters.get("restore_mode") == "in_place":
        return None
    name = str(parameters.get("target_vm_name") or "").casefold()
    inventory_id = str(parameters.get("target_inventory_id") or "")
    for other in catalog_records(TASKS):
        other_parameters = other.get("parameters") if isinstance(other.get("parameters"), dict) else {}
        if (
            other.get("task_type") == "restore"
            and _session_state(other) in _ACTIVE_SESSION_STATES
            and other_parameters.get("restore_mode") != "in_place"
            and str(other_parameters.get("target_inventory_id") or "") == inventory_id
            and str(other_parameters.get("target_vm_name") or "").casefold() == name
        ):
            return other
    return None


def restore_start(payload: dict[str, Any]) -> dict[str, Any]:
    task, point, restore_summary = plan_restore_session(payload)
    parameters = task["parameters"]
    _append_task_log(
        task, level="info", message=f"Queued restore session for restore point {parameters['point_id']}", component="session"
    )
    _append_task_log(task, level="info", message=restore_summary, component="session")
    LOGGER.info("Restore session %s queued: %s", task["id"], restore_summary)
    for warning in task.get("warnings") or []:
        _append_task_log(task, level="warn", message=warning["message"], component="session")
        LOGGER.warning("Restore session %s: %s", task["id"], warning["message"])
    with _RESTORE_START_LOCK:
        running = _restore_onto_same_new_vm(parameters)
        _ensure(
            running is None,
            409,
            "restore_target_busy",
            f"A restore onto {parameters.get('target_vm_name')} is already running (session {(running or {}).get('id')}): "
            "wait for it to end, or restore under another name",
            vm_name=parameters.get("target_vm_name"),
            session_id=(running or {}).get("id"),
        )
        persist_task(task)
    session = session_to_dto(task)
    return {
        **session,
        "status": "started",
        "restore_session_id": session.get("id"),
        "session_state": session.get("state"),
        "restore_point_id": parameters["point_id"],
        "backup_id": point.get("chain_id"),
        "source_inventory_id": point.get("inventory_id"),
        "source_inventory_name": point.get("inventory_name"),
        "source_vm_id": point.get("vm_id"),
        "source_vm_name": point.get("vm_name"),
        "target_inventory_id": parameters.get("target_inventory_id"),
        "target_inventory_name": parameters.get("target_inventory_name"),
        "target_host_id": parameters.get("target_host_id"),
        "target_host_name": parameters.get("target_host_name"),
        "target_datastore_id": parameters.get("target_datastore_id"),
        "datastore_name": parameters.get("target_datastore_name"),
        "new_name": parameters.get("target_vm_name"),
        "restore_mode": parameters.get("restore_mode"),
    }


def system_version() -> dict[str, Any]:
    return {
        "product": PRODUCT_NAME,
        "version": product_version(),
        "cli_binary": "abr",
    }


def _linux_os_pretty_name() -> str | None:
    """Distro display name from /etc/os-release (e.g. "Debian GNU/Linux 12").

    Falls back to the bare platform name/release on anything without that file
    (non-Linux, a minimal container) rather than failing the whole probe.
    """
    try:
        fields: dict[str, str] = {}
        with open("/etc/os-release", encoding="utf-8") as handle:
            for line in handle:
                key, sep, value = line.strip().partition("=")
                if sep:
                    fields[key] = value.strip('"')
        pretty = fields.get("PRETTY_NAME")
        if pretty:
            return pretty
    except OSError:
        pass
    fallback = f"{platform.system()} {platform.release()}".strip()
    return fallback or None


def _system_uptime_seconds() -> float | None:
    try:
        with open("/proc/uptime", encoding="utf-8") as handle:
            return float(handle.readline().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _system_memory_gb() -> float | None:
    """Installed RAM, in GB. /proc/meminfo first (has a value even for memory
    reserved by the kernel); os.sysconf as a fallback for non-Linux POSIX."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    kib = int(line.split()[1])
                    return round(kib / (1024 * 1024), 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return round((pages * page_size) / (1024**3), 1)
    except (ValueError, OSError, AttributeError):
        pass
    return None


def system_info() -> dict[str, Any]:
    """Live identity/hardware facts for the About tab — read from the host the
    server process is actually running on, not stored configuration. A field
    that can't be determined comes back as None; callers show that as unknown
    rather than a plausible-looking placeholder."""
    return {
        "product": PRODUCT_NAME,
        "version": product_version(),
        "hostname": socket.gethostname() or None,
        "os": _linux_os_pretty_name(),
        "kernel": platform.release() or None,
        "uptime_sec": _system_uptime_seconds(),
        "cpu_cores": os.cpu_count(),
        "memory_gb": _system_memory_gb(),
        **server_timezone(),
    }


def system_health() -> dict[str, Any]:
    """Per-component health. Always answers, including while a dependency is
    down — an operator polling this endpoint needs it to name the broken
    component, not to fail alongside it.

    Overall `status` is "ok" only while every component is; anything else
    degrades it, so a caller can branch on one field and read `components` for
    the detail."""
    database = database_status()
    components = {
        "api": "ok",
        "database": database,
        "repositories": "ok",
        "inventories": "ok",
        "scheduler": "ok",
        "task_pool": "ok",
        "clock": "jump_detected" if clock_guard.retention_block() else "ok",
    }
    # "not_configured" is the in-memory mode (no MONGODB_URI); it is a
    # deployment choice, not a fault, so it does not degrade the overall status.
    unhealthy = [
        name for name, state in components.items()
        if state not in ("ok", DATABASE_NOT_CONFIGURED)
    ]
    return {
        "status": "degraded" if unhealthy else "ok",
        "components": components,
        "counts": {
            "repositories": len(REPOSITORIES),
            "inventories": len(HYPERVISORS),
            "jobs": len(JOBS),
            "sessions": len(TASKS),
            "restore_points": len(BACKUPS),
        },
    }


def _read_env_defaults_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return values

    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[len("export "):].strip()

        if "=" not in line:
            continue

        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        if key:
            values[key] = value

    return values


def _server_defaults_file_candidates() -> list[Path]:
    override = os.environ.get(SERVER_DEFAULTS_FILE_ENV_VAR)
    
    if override:
        return [Path(override)]

    return [Path("/etc/altastor-backup/server.conf"), DEFAULT_SERVER_DEFAULTS_FILE]


def snapshot_configuration() -> dict[str, str]:
    from_file: dict[str, str] = {}

    for candidate in _server_defaults_file_candidates():
        if candidate.is_file():
            from_file = _read_env_defaults_file(candidate)
            break

    configuration = {
        key: value for key, value in from_file.items() if key in CONFIGURATION_EXPORT_ALLOWLIST
    }

    configuration.update(
        {key: os.environ[key] for key in CONFIGURATION_EXPORT_ALLOWLIST if key in os.environ}
    )
    return configuration


SECRET_CONFIGURATION_KEY_PARTS = ("PASSWORD", "SECRET", "TOKEN", "PASSPHRASE")
_URI_CREDENTIALS_PATTERN = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/]*@", re.IGNORECASE)


def configuration_without_secrets(configuration: dict[str, Any]) -> dict[str, Any]:
    shown: dict[str, Any] = {}
    for key, value in configuration.items():
        if any(part in str(key).upper() for part in SECRET_CONFIGURATION_KEY_PARTS):
            shown[key] = SECRET_MASK if value not in (None, "") else value
        elif isinstance(value, str):
            shown[key] = _URI_CREDENTIALS_PATTERN.sub(rf"\g<1>{SECRET_MASK}@", value)
        else:
            shown[key] = value
    return shown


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


def catalog_snapshot_archive(password: Any) -> tuple[dict[str, Any], bytes]:
    """The catalog and the server configuration, encrypted with the password, and what the archive holds."""
    from python.srv.services import server_identity

    _ensure_export_password(password)

    catalog = snapshot_catalog()
    configuration = snapshot_configuration()
    manifest = {
        "format_version": CATALOG_SNAPSHOT_FORMAT_VERSION,
        "product": PRODUCT_NAME,
        "product_version": product_version(),
        "exported_at": utc_now(),
        "server_id": server_identity.server_id(),
        "counts": {table: len(records) for table, records in catalog.items() if table != "resources"},
        "configuration_keys": sorted(configuration.keys()),
    }
    archive = encrypt_payload(
        {
            "manifest": manifest,
            "catalog": catalog,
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
    return stored_repository(name=name, record_id=record_id)


def export_catalog_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """The encrypted catalog export: handed back, or with a repository stored as the configuration backup in its
    root, where the copy it replaces is kept as the previous one."""
    payload = payload if isinstance(payload, dict) else {}
    password = payload.get("password")
    repository = _snapshot_repository(payload)
    if repository is not None:
        _ensure_export_password(password)
        written = config_backups.write_config_backup(repository, password)
        manifest = written.pop("manifest")
        return {"manifest": manifest, "config_backup": written}

    manifest, archive = catalog_snapshot_archive(password)
    return {
        "manifest": manifest,
        "archive_base64": base64.b64encode(archive).decode("ascii"),
    }


def list_catalog_snapshots(payload: dict[str, Any]) -> dict[str, Any]:
    """The configuration backups a repository holds: the current and the previous one."""
    repository = _snapshot_repository(payload if isinstance(payload, dict) else {})
    _ensure(repository is not None, 422, "invalid_argument", "Name the repository with repo or repo_id")
    return config_backups.list_config_backups(repository)


def import_catalog_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    from python.srv.services import server_identity

    password = payload.get("password") if isinstance(payload, dict) else None
    archive_base64 = payload.get("archive_base64") if isinstance(payload, dict) else None
    repository = _snapshot_repository(payload) if isinstance(payload, dict) and not archive_base64 else None
    if repository is not None:
        _ensure(isinstance(password, str) and bool(password), 422, "invalid_argument", "password is required")
        which = str(payload.get("which") or "current").strip().lower()
        return config_backups.restore_config_backup(repository, password, which)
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

    configuration = export_payload.get("configuration")
    if not isinstance(configuration, dict):
        configuration = {}

    replaced = users_replaced_by_import(catalog)
    auth_service.ensure_import_keeps_an_administrator(catalog, replaced)
    replaced_users = sorted(str(user.get("name") or "") for user in replaced)
    counts = restore_catalog(catalog)
    exported_server = export_payload.get("server") if isinstance(export_payload.get("server"), dict) else None
    if exported_server:
        # The server goes on as the one the catalog belongs to, so the manifests it wrote stay its own
        server_identity.adopt_server_id(exported_server)
    return {
        "manifest": manifest,
        "restored": counts,
        "replaced_users": replaced_users,
        "configuration": configuration_without_secrets(configuration),
    }


def _imported_disk_folder(point: dict[str, Any], abr_path: str) -> str:
    from python.srv.services import session_manifests

    if not abr_path:
        return abr_path
    # The catalog's copy alone: a verify reads no manifest from the repository
    manifest = session_manifests.stored_manifest(str(point.get("id") or ""))
    return session_manifests.relocated_disk_folder(manifest, point, abr_path) if manifest else abr_path


def _verify_disk_artifact(
    point: dict[str, Any],
    disk: dict[str, Any],
    *,
    encryption_key: str = "",
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    disk_key = disk.get("disk_key") or disk.get("index")

    abr_backup_name = str(disk.get("abr_backup_name") or "").strip()
    abr_path = str(disk.get("abr_path") or "").strip()

    if not abr_backup_name:
        destination_path = str(disk.get("destination_path") or "").strip()

        if not destination_path:
            return {"disk_key": disk_key, "status": "failed", "message": "No backup artifact recorded for this disk"}
        
        if not Path(destination_path).is_file():
            return {"disk_key": disk_key, "status": "failed", "message": f"Backup file is missing: {destination_path}"}
        
        return {
            "disk_key": disk_key,
            "status": "ok",
            "message": "Backup file present (existence check only; disk is not stored in .abr format)",
        }

    repository = REPOSITORIES.get(str(disk.get("repository_id") or "")) or REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict):
        return {"disk_key": disk_key, "status": "failed", "message": "Repository not found for backup artifact"}
    if not is_s3_repository(repository):
        abr_path = _imported_disk_folder(point, abr_path)

    # Cheap existence pre-check: skip the expensive block-level verify read
    # entirely when the artifact is provably absent. A listing failure is
    # inconclusive (not the same as "missing"), so it falls through to the
    # normal verify attempt rather than being reported as a failure here.
    try:
        names = list_disk_tool_backups(repository, abr_path, timeout=30)
    except StorageToolError:
        names = None
    if names is not None and abr_backup_name not in names:
        return {"disk_key": disk_key, "status": "failed", "message": "Backup artifact not found in storage"}

    try:
        verify_disk_tool_backup(
            repository,
            abr_path,
            abr_backup_name,
            encryption_key=encryption_key,
            timeout=VERIFY_ARTIFACT_TIMEOUT_SECONDS,
            on_progress=on_progress,
        )
    except DiskToolCorruptBackup as exc:
        return {
            "disk_key": disk_key,
            "status": "corrupt",
            "message": str(exc),
            "corrupt_ranges": exc.corrupt_ranges,
            "data_ranges": exc.data_ranges,
        }
    except StorageToolError as exc:
        return {"disk_key": disk_key, "status": "failed", "message": str(exc)}

    return {"disk_key": disk_key, "status": "ok", "message": "Verified"}


def _repository_latest_points(repository_id: str) -> list[dict[str, Any]]:
    latest_points: list[dict[str, Any]] = []

    for points in grouped_backup_points().values():
        if not points:
            continue

        latest = points[-1]
        if str(latest.get("repository_id") or "") == repository_id:
            latest_points.append(latest)

    return latest_points


def _repository_chain_points(repository_id: str) -> list[list[dict[str, Any]]]:
    chains: list[list[dict[str, Any]]] = []
    for points in grouped_backup_points().values():
        held = [point for point in points if str(point.get("repository_id") or "") == repository_id]
        if held:
            chains.append(held)
    return chains


def _verify_repository_backup_health(repository_id: str, *, whole_chains: bool = False) -> dict[str, Any]:
    from python.srv.services import session_manifests

    repository_record = REPOSITORIES.get(repository_id)
    pending = (
        session_manifests.save_pending_manifests(repository_record)
        if isinstance(repository_record, dict)
        else {"saved": [], "failed": []}
    )
    migrated = (
        session_manifests.migrate_legacy_manifests(repository_record)
        if isinstance(repository_record, dict)
        else {"saved": [], "failed": []}
    )
    health = _verified_backup_health(repository_id, whole_chains=whole_chains)
    if pending["saved"] or pending["failed"]:
        health["pending_manifests"] = pending
    if migrated["saved"] or migrated["failed"]:
        health["migrated_manifests"] = migrated
    return health


def _verified_backup_health(repository_id: str, *, whole_chains: bool = False) -> dict[str, Any]:
    if whole_chains:
        chains = _repository_chain_points(repository_id)
        checked_points = [point for chain in chains for point in chain]
        chain_count = len(chains)
    else:
        checked_points = _repository_latest_points(repository_id)
        chain_count = len(checked_points)
    work_items: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for point in checked_points:
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}

        for disk in artifact.get("disks", []):
            if isinstance(disk, dict):
                work_items.append((point, disk))

    if not work_items:
        return {
            "status": "skipped",
            "checked_chains": chain_count,
            "checked_restore_points": len(checked_points),
            "checked_artifacts": 0,
            "errors": [],
            "message": "No backup artifacts to verify",
        }

    errors: list[dict[str, Any]] = []
    outcomes: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=min(VERIFY_CONCURRENCY, len(work_items))) as pool:
        futures = {pool.submit(_verify_disk_artifact, point, disk): 
                   point for point, disk in work_items}

        for future in as_completed(futures):
            point = futures[future]

            try:
                result = future.result()
            except Exception as exc:
                result = {"disk_key": None, "status": "failed", "message": str(exc)}
            outcomes.setdefault(str(point.get("id") or ""), []).append(result)

            if result["status"] != "ok":
                errors.append(
                    {
                        "chain_id": point.get("chain_id"),
                        "point_id": point.get("id"),
                        "disk_key": result.get("disk_key"),
                        "message": result["message"],
                        "damaged": result["status"] == "corrupt",
                    }
                )
    corrupt = apply_verify_marks(outcomes, session_id=None, found_by="repo verify")

    status = "failed" if errors else "ok"
    covered = f"{len(checked_points)} restore point(s) across {chain_count} chain(s)"
    if not whole_chains:
        covered = f"the newest restore point of each of {chain_count} chain(s)"
    message = (
        f"{len(errors)} of {len(work_items)} backup artifact(s) of {covered} failed verification"
        if errors
        else f"Verified {len(work_items)} backup artifact(s) of {covered}"
    )
    health = {
        "status": status,
        "checked_chains": chain_count,
        "checked_restore_points": len(checked_points),
        "checked_artifacts": len(work_items),
        "errors": errors,
        "corrupt": corrupt,
        "message": message,
    }
    from . import notification_detectors

    notification_detectors.repository_verify_failed(REPOSITORIES.get(repository_id) or {"id": repository_id}, health)
    return health
