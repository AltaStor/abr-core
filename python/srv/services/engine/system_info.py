# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import functools
import logging
import os
import platform
import re
import socket
from pathlib import Path
from typing import Any

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    DATABASE_NOT_CONFIGURED,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    database_status,
)
from python.srv.core.storage_tool import SECRET_MASK
from python.srv.core.subprocess_util import run_capped
from python.srv.services import clock_guard
from python.srv.services.engine import server_time

LOGGER = logging.getLogger(__name__)

PRODUCT_NAME = "AltaStor Backup & Replication"
PRODUCT_VERSION = "26.11"
SERVER_PACKAGE_NAME = "altastor-backup-server"
PACKAGE_QUERY_TIMEOUT_SECONDS = 10

# The build of the appliance image adds this empty file. No package owns it, so a server installed from packages has none.
APPLIANCE_MARK = Path("/etc/altastor-backup/appliance")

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
    "BACKUPSERVER_VCENTER_SESSION_KEEPALIVE_SECONDS",
    "BACKUP_WORKER_COUNT",
    "MAX_CONCURRENT_BACKUPS",
    "ALTASTOR_VSPHERE_PARALLEL_DISKS",
    "ALTASTOR_VSPHERE_BACKUPS_PER_HOST",
    "ALTASTOR_VSPHERE_DISKS_PER_DATASTORE",
    "ALTASTOR_VSPHERE_DISKS_PER_SERVER",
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
    "ABR_LOGIN_ADDRESS_MAX_ATTEMPTS",
    "ABR_LOGIN_NAME_MAX_ATTEMPTS",
    "ABR_LOGIN_NAME_MAX_CODES",
    "ABR_LOGIN_PARALLEL_CHECKS",
    "ABR_MAX_REQUEST_BYTES",
    "ABR_MAX_IMPORT_BYTES",
)
SERVER_DEFAULTS_FILE_ENV_VAR = "ABR_SERVER_DEFAULTS_FILE"
DEFAULT_SERVER_DEFAULTS_FILE = Path("/etc/default/altastor-backup-server")

SECRET_CONFIGURATION_KEY_PARTS = ("PASSWORD", "SECRET", "TOKEN", "PASSPHRASE")
_URI_CREDENTIALS_PATTERN = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/]*@", re.IGNORECASE)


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


def installation_kind() -> str:
    """How this server was installed: "appliance" from the appliance image, "package" from packages on a host."""
    try:
        return "appliance" if APPLIANCE_MARK.exists() else "package"
    except OSError:
        return "package"


def system_info() -> dict[str, Any]:
    """Live identity/hardware facts for the About tab — read from the host the
    server process is actually running on, not stored configuration. A field
    that can't be determined comes back as None; callers show that as unknown
    rather than a plausible-looking placeholder."""
    return {
        "product": PRODUCT_NAME,
        "version": product_version(),
        "installation": installation_kind(),
        "hostname": socket.gethostname() or None,
        "os": _linux_os_pretty_name(),
        "kernel": platform.release() or None,
        "uptime_sec": _system_uptime_seconds(),
        "cpu_cores": os.cpu_count(),
        "memory_gb": _system_memory_gb(),
        **server_time.server_timezone(),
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
            "sessions": task_history.count(),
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
