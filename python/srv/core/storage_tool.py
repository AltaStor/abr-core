# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
from uuid import uuid4

from .credential_encryption import is_encrypted, unreadable_encryption_key_message
from .server_defaults import env_int
from .subprocess_util import CompletedProcess, DataPathStalled, ProcessCancelled, describe_process_end, run_capped

logger = logging.getLogger(__name__)

APP_ROOT = Path("/opt/altastor-backup")
DISK_TOOL_LAUNCHER = "abr-vmdk-tool.sh"
REPO_ROOT = Path(__file__).resolve().parents[3]
CREDENTIAL_FIELD_NAMES = frozenset({"password", "host_password", "token", "encryption_key", "ssh_key"})
SECRET_MASK = "********"
STDIN_KEYS_FLAG = "--stdin-keys"
STDIN_SECRET_NAMES = {
    "--key": "key",
    "-k": "key",
    "--secret-key": "secret-key",
    "--source-key": "source-key",
    "--source-secret-key": "source-secret-key",
    "--password": "password",
}
_SAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
VERIFY_PROGRESS_POLL_SECONDS = 0.25
IMMUTABILITY_MODES = ("none", "governance", "compliance")
IMMUTABILITY_RETENTION_SCOPES = ("job_retention", "minimum_only")
_IMMUTABILITY_RANKS = {"none": 0, "governance": 1, "compliance": 2}
IMMUTABILITY_PROBE_FOLDER = ".abr-immutability-probe"
# The folder of a repository that holds its inventory backups, which no session is in
INVENTORY_BACKUP_FOLDER = ".abr-inventory"
IMMUTABILITY_PROBE_NAME_PREFIX = "immutability-probe-"
_IMMUTABILITY_PROBE_CLOCK_MARGIN_SECONDS = 3600
_IMMUTABILITY_PROBE_UNDATED_SWEEP_LIMIT = 3
IMMUTABILITY_PROBE_RETENTION_DAYS = 1
RETENTION_TILL_OPTION = "--retention-till"
# Has the tool open a folder its group may write into; others must still have no access.
GROUP_WRITE_OPTION = "--group-write"
RETENTION_TILL_KEY = "immutability_retention_till"
SOURCE_NAMES_OPTION = "--source-names"

QUICK_OPTION = "--quick"

INDEX_DIGEST_OPTION = "--index-digest"
# What stands in that option for a backup whose digest is not recorded
UNKNOWN_INDEX_DIGEST = "-"

# A disk's manifest entry: the digest the tool reported for the index of its backup, and the restore point whose entry
# it was recorded in, since a merge or a copy starts from the entries of the points it reads.
INDEX_DIGEST_KEY = "index_digest"
INDEX_DIGEST_POINT_KEY = "index_digest_point"
MANIFEST_BACKUP_NAME = "manifest"
# Room for the names of some 200,000 sessions in one listing
LISTING_CAPTURE_BYTES = 64 * 1024 * 1024
# One run of the tool reads every name of a repository, so it gets far longer than a single read
BULK_READ_TIMEOUT_SECONDS = 3600
_ABSENT_DATA_OBJECT_EXTENSIONS = (".abrd", ".abri")
_CORRUPT_RANGE_LINE = re.compile(r"^(?:error:\s*)?data range \d+ at offset \d+ \(\d+ bytes\) is corrupt$", re.IGNORECASE)
_DATA_READ_FAILURE = "failed to read from data file!"
_S3_READ_ERROR = re.compile(r"^error getting object:\s*(?P<reason>.+)$", re.IGNORECASE)
_NO_SUCH_KEY = "the specified key does not exist."
_FILE_READ_ERROR = re.compile(r"^(?:error:\s*)?reading \d+ bytes at \d+ of '.*' failed, after \d+ bytes:\s*(?P<reason>.+)$", re.IGNORECASE)
_FILE_ENDS_THERE = "the file ends there"
_RETENTION_REFUSAL = re.compile(r"^(?:error:\s*)?putObjectRetention: '(?P<key>[^']*)': (?P<code>[A-Za-z]+):", re.IGNORECASE)
_RETENTION_SUMMARY = re.compile(r"^(?:error:\s*)?failed to update the retention of backup ", re.IGNORECASE)
STORAGE_LAYOUT_BY_NAME = "by_name"
STORAGE_LAYOUT_BY_ID = "by_id"


class StorageToolError(RuntimeError):
    result_stdout: str = ""


class DiskToolCorruptBackup(StorageToolError):
    def __init__(self, message: str, *, corrupt_ranges: int, data_ranges: int, unread_object: bool = False) -> None:
        super().__init__(message)
        self.corrupt_ranges = corrupt_ranges
        self.data_ranges = data_ranges
        self.unread_object = unread_object


class DiskToolUnreadData(StorageToolError):
    pass


class DiskToolStalled(StorageToolError):
    """The tool was stopped, since it had moved no data for too long."""


def _coerce_bool(value: Any, *, default: bool) -> bool:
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


def normalize_s3_prefix(value: Any) -> str:
    prefix = str(value or "").strip().replace("\\", "/")
    return prefix.strip("/")


def join_s3_prefix(*parts: Any) -> str:
    normalized = [normalize_s3_prefix(part) for part in parts if str(part or "").strip()]
    return "/".join(part for part in normalized if part)


def build_s3_location(bucket: str, prefix: Any = None) -> str:
    normalized_prefix = normalize_s3_prefix(prefix)
    return f"s3://{bucket}/{normalized_prefix}" if normalized_prefix else f"s3://{bucket}"


def normalize_immutability_mode(value: Any) -> str:
    return str(value or "none").strip().lower() or "none"


def immutability_rank(mode: Any) -> int:
    return _IMMUTABILITY_RANKS.get(normalize_immutability_mode(mode), 0)


def normalize_immutability_retention_scope(value: Any) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    return normalized if normalized in IMMUTABILITY_RETENTION_SCOPES else IMMUTABILITY_RETENTION_SCOPES[0]


def normalize_immutability_config(raw: Any) -> dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    try:
        retention_days = int(source.get("retention_days") or 0)
    except (TypeError, ValueError):
        retention_days = 0
    return {
        "mode": normalize_immutability_mode(source.get("mode")),
        "retention_days": max(retention_days, 0),
        "retention_scope": normalize_immutability_retention_scope(source.get("retention_scope")),
    }


def immutability_is_enabled(config: Any) -> bool:
    normalized = normalize_immutability_config(config)
    return normalized["mode"] != "none" and normalized["retention_days"] > 0


def mask_access_key(value: Any) -> str | None:
    token = str(value or "").strip()
    if not token:
        return None
    if len(token) <= 4:
        return "*" * len(token)
    if len(token) <= 8:
        return f"{token[:2]}{'*' * max(len(token) - 4, 1)}{token[-2:]}"
    return f"{token[:4]}{'*' * max(len(token) - 6, 4)}{token[-2:]}"


def mask_credential_fields(data: dict[str, Any]) -> dict[str, Any]:
    for key, value in data.items():
        if key in CREDENTIAL_FIELD_NAMES:
            if value:
                data[key] = SECRET_MASK
        elif isinstance(value, dict):
            mask_credential_fields(value)
    return data


def extract_s3_config(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    raw = record.get("s3") if isinstance(record.get("s3"), dict) else {}
    if not raw:
        raw = metadata.get("s3") if isinstance(metadata.get("s3"), dict) else {}

    bucket = str(raw.get("bucket") or record.get("bucket") or "").strip()
    prefix = normalize_s3_prefix(raw.get("prefix") if "prefix" in raw else record.get("prefix"))
    endpoint_url = str(raw.get("endpoint_url") or record.get("endpoint_url") or "").strip() or None
    region = str(raw.get("region") or record.get("region") or "").strip() or None
    access_key = str(raw.get("access_key") or "").strip() or None
    secret_key = str(raw.get("secret_key") or "") or None
    path_style = _coerce_bool(
        raw.get("path_style") if "path_style" in raw else record.get("path_style"),
        default=bool(endpoint_url),
    )
    verify_tls = _coerce_bool(
        raw.get("verify_tls") if "verify_tls" in raw else record.get("verify_tls"),
        default=True,
    )
    description = str(raw.get("description") or metadata.get("description") or record.get("description") or "").strip() or None
    immutability = normalize_immutability_config(
        raw.get("immutability") if isinstance(raw.get("immutability"), dict) else record.get("immutability")
    )

    return {
        "bucket": bucket,
        "prefix": prefix,
        "region": region,
        "endpoint_url": endpoint_url,
        "access_key": access_key,
        "secret_key": secret_key,
        "path_style": path_style,
        "verify_tls": verify_tls,
        "description": description,
        "immutability": immutability,
        "location": build_s3_location(bucket, prefix) if bucket else None,
    }


def sanitize_s3_config(config: dict[str, Any]) -> dict[str, Any]:
    sanitized = {
        "bucket": config.get("bucket"),
        "prefix": normalize_s3_prefix(config.get("prefix")),
        "region": config.get("region"),
        "endpoint_url": config.get("endpoint_url"),
        "path_style": bool(config.get("path_style")),
        "verify_tls": bool(config.get("verify_tls", True)),
        "description": config.get("description"),
        "access_key_masked": mask_access_key(config.get("access_key")),
        "has_secret_key": bool(str(config.get("secret_key") or "").strip()),
        "immutability": normalize_immutability_config(config.get("immutability")),
    }
    sanitized["location"] = build_s3_location(
        str(sanitized.get("bucket") or ""),
        sanitized.get("prefix"),
    ) if sanitized.get("bucket") else None
    return sanitized


def is_s3_repository(repository: dict[str, Any] | None) -> bool:
    if not isinstance(repository, dict):
        return False
    return str(repository.get("type") or "").strip().lower() == "s3"


def missing_s3_keys(repository: dict[str, Any] | None) -> str | None:
    """Why an S3 repository cannot be used: this server signs in to S3 storage with the access key and secret key of
    the repository, and with nothing else. None when it has both, and for other repositories."""
    if not isinstance(repository, dict) or not is_s3_repository(repository):
        return None
    config = extract_s3_config(repository)
    if config["access_key"] and config["secret_key"]:
        return None
    name = str(repository.get("name") or repository.get("id") or "").strip()
    return (
        f"S3 repository {name} has no access key and secret key, and an AWS profile or the AWS sign-in of this server's "
        f'host is not used in their place: give it both with abr repo edit --name "{name}" --access-key <key> '
        "--secret-key"
    )


def repository_root(repository: dict[str, Any]) -> str:
    """The root of a repository as the disk tool takes it: its folder, or its prefix in the bucket."""
    if is_s3_repository(repository):
        return normalize_s3_prefix(extract_s3_config(repository).get("prefix"))
    return str(repository.get("path") or "")


def inventory_backup_folder(repository: dict[str, Any]) -> str:
    """The folder of a repository's inventory backups as the disk tool takes it: a folder, or a key prefix."""
    root = repository_root(repository)
    if is_s3_repository(repository):
        return join_s3_prefix(root, INVENTORY_BACKUP_FOLDER)
    return f"{root.rstrip('/')}/{INVENTORY_BACKUP_FOLDER}"


# Repositories that are a folder of the appliance: a local one, or an SMB one,
# whose path is where the appliance mounts the share its hosts reach.
FILE_REPOSITORY_TYPES = frozenset({"local", "smb"})
LOST_AND_FOUND = "lost+found"


def is_file_repository(repository: dict[str, Any] | None) -> bool:
    if not isinstance(repository, dict):
        return False
    return str(repository.get("type") or "").strip().lower() in FILE_REPOSITORY_TYPES


def added_read_only(repository: dict[str, Any] | None) -> bool:
    metadata = (repository or {}).get("metadata")
    return isinstance(metadata, dict) and metadata.get("read_only") is True


def read_only_now(repository: dict[str, Any] | None) -> bool:
    path = str((repository or {}).get("path") or "").strip()
    if not added_read_only(repository) or not path:
        return False
    if not os.access(path, os.W_OK):
        return True
    try:
        with tempfile.NamedTemporaryFile(dir=path, prefix=".abr-probe-"):
            return False
    except OSError:
        return True


def keeps_group_write(repository: dict[str, Any] | None) -> bool:
    """Whether the folder of a repository keeps the group's write: an SMB repository whose folder an admin shares by
    hand, for the hosts that write into it. A folder this server shares itself never does."""
    if not isinstance(repository, dict):
        return False
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    return str(repository.get("type") or "").strip().lower() == "smb" and not metadata.get("support_hyperv")


def is_abr_repository(repository: dict[str, Any] | None) -> bool:
    """Repositories backed by the .abr format (folders and S3)."""
    return is_file_repository(repository) or is_s3_repository(repository)


def with_smb_type(repository: dict[str, Any]) -> bool:
    """A local repository that names an SMB share, which is how SMB
    repositories were kept before they had a type of their own, becomes one.
    Answers whether it changed."""
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    if str(repository.get("type") or "").strip().lower() != "local":
        return False
    if not str(metadata.get("server") or "").strip() or not str(metadata.get("share") or "").strip():
        return False
    repository["type"] = "smb"
    return True


def s3_block_generation_days() -> int:
    return env_int("ALTASTOR_S3_BLOCK_GENERATION_DAYS")


READ_THREADS_OPTION = "--read-threads"
READ_AHEAD_OPTION = "--read-ahead"

# The most threads and blocks ahead the tools and the nbdkit plugin take.
MAX_READ_THREADS = 64
MAX_READ_AHEAD = 256


def s3_chain_read_settings() -> tuple[int, int]:
    """Threads and blocks fetched ahead for reading a chain on S3, from the server settings."""
    threads = min(env_int("ALTASTOR_S3_READ_THREADS", minimum=0), MAX_READ_THREADS)
    ahead = min(env_int("ALTASTOR_S3_READ_AHEAD", minimum=0), MAX_READ_AHEAD)
    return threads, ahead


def chain_read_args(repository: dict[str, Any] | None, *, supported: bool) -> list[str]:
    """--read-threads and --read-ahead for a tool that reads a chain from the repository.

    Only for S3, whose requests wait for the endpoint's latency; a tool reads a local or SMB chain with its own
    defaults. Nothing when the tool is older than the options.
    """
    if not supported or not is_s3_repository(repository):
        return []
    threads, ahead = s3_chain_read_settings()
    return [READ_THREADS_OPTION, str(threads), READ_AHEAD_OPTION, str(ahead)]


def s3_endpoint_connect_timeout() -> int:
    return env_int("ALTASTOR_S3_CONNECT_TIMEOUT_SECONDS")


def s3_endpoint_connect_error(endpoint_url: str) -> str | None:
    parsed = urlparse(endpoint_url)
    host = parsed.hostname
    if not host:
        return "endpoint URL has no host"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "endpoint URL has an invalid port"

    deadline = time.monotonic() + s3_endpoint_connect_timeout()
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return f"cannot resolve {host} ({exc})"

    last_error = "no usable address"
    for family, socket_type, proto, _canonical, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with socket.socket(family, socket_type, proto) as probe:
                probe.settimeout(remaining)
                probe.connect(address)
            return None
        except OSError as exc:
            last_error = str(exc) or exc.__class__.__name__
    return f"{host}:{port} ({last_error})"


def safe_path_component(value: Any, *, fallback: str = "item") -> str:
    cleaned = _SAFE_PATH_CHARS.sub("-", str(value or "").strip()).strip(".-")
    return cleaned or fallback


def filesystem_free_bytes(path: str | Path) -> int | None:
    candidate = Path(str(path))
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    try:
        return int(shutil.disk_usage(str(candidate)).free)
    except OSError:
        return None


def describe_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(size) < 1024 or unit == "GiB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(value)} B"


def ensure_private_directory(path: Path) -> None:
    for attempt in range(3):
        try:
            _create_private_directories(path)
            return
        except FileNotFoundError:
            if attempt == 2:
                raise


def _create_private_directories(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        try:
            os.chmod(directory, 0o750)
        except OSError:
            pass


def remove_empty_parents(folder: Path, *, below: Path) -> None:
    boundary = Path(below)
    current = Path(folder)
    while current != boundary and boundary in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _fsync_path(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_file_durably(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_path(path.parent)


def make_durable(root: Path, *, up_to: Path | None = None) -> None:
    if not root.is_dir():
        return
    directories = [root]
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            directories.append(entry)
        elif entry.is_file():
            _fsync_path(entry)
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _fsync_path(directory)
    if up_to is None:
        return
    stop = up_to.resolve()
    current = root.resolve().parent
    while current != current.parent and (current == stop or stop in current.parents):
        _fsync_path(current)
        if current == stop:
            break
        current = current.parent


def repository_cache_root(base_root: Path, repository: dict[str, Any]) -> Path:
    repo_id = safe_path_component(repository.get("id"), fallback="unknown-repository")
    return base_root / ".catalog" / "repositories" / repo_id


def default_disk_tool_path() -> Path:
    """Locate the abr-vmdk-tool launcher.

    Always the wrapper script, never the binary beside it: the wrapper is what
    puts the VDDK on the library search path and supplies a writable TMPDIR.
    """
    candidates = []
    configured = os.environ.get("ALTASTOR_DISK_TOOL_PATH")
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.append(APP_ROOT / "tools" / "abr-vmdk-tool" / DISK_TOOL_LAUNCHER)
    candidates.append(REPO_ROOT / "tools" / "abr-vmdk-tool" / DISK_TOOL_LAUNCHER)
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return candidates[-1]


def disk_tool_storage_args(
    repository: dict[str, Any],
    *,
    abr_path: str | None = None,
    create_folder: bool = False,
) -> list[str]:
    """Backup-storage options for abr-vmdk-tool (the --folder/--mode/--path form)."""
    repo_type = str(repository.get("type") or "").strip().lower()
    if repo_type in FILE_REPOSITORY_TYPES:
        folder = str(abr_path if abr_path is not None else repository.get("path") or "").strip()
        if not folder:
            raise StorageToolError(f"{repo_type} repository is missing a path")
        # File-mode .abr backend: the mover writes backups directly under that
        # folder as <name>.abri/.abrd/.abrm, so the whole location is --folder
        # and there is no --path/credentials/region to pass.
        args = ["--mode", "file", "--folder", folder]
        if create_folder:
            args.append("--create-folder")
        if group_may_write(repository, folder):
            args.append(GROUP_WRITE_OPTION)
        return args
    if repo_type != "s3":
        raise StorageToolError(f"Unsupported ABR storage repository type: {repo_type or 'unknown'}")

    config = extract_s3_config(repository)
    bucket = str(config.get("bucket") or "").strip()
    if not bucket:
        raise StorageToolError("S3 repository is missing bucket configuration")
    without_keys = missing_s3_keys(repository)
    if without_keys:
        raise StorageToolError(without_keys)

    effective_path = normalize_s3_prefix(abr_path if abr_path is not None else config.get("prefix"))
    args = ["--mode", "s3", "--folder", bucket, "--path", effective_path]
    if create_folder:
        args.append("--create-folder")
    if config.get("region"):
        args.extend(["--region", str(config["region"])])
    if config.get("endpoint_url"):
        args.extend(["--endpoint", str(config["endpoint_url"])])
    args.extend(["--access-key", str(config["access_key"]), "--secret-key", str(config["secret_key"])])
    if bool(config.get("path_style")):
        args.append("--path-style")
    if not bool(config.get("verify_tls", True)):
        args.append("--no-verify-tls")
    return args


def disk_tool_immutability_args(
    repository: dict[str, Any], *, takes_retention_till: Callable[[], bool] | None = None
) -> list[str]:
    if not is_s3_repository(repository):
        return []
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    if not immutability_is_enabled(config):
        return []
    retention_till = str(repository.get(RETENTION_TILL_KEY) or "")
    if retention_till and takes_retention_till is not None and takes_retention_till():
        return ["--immutable", config["mode"], RETENTION_TILL_OPTION, retention_till]
    return ["--immutable", config["mode"], "--retention", str(config["retention_days"])]


def retention_till_text(moment: datetime) -> str:
    utc = moment.astimezone(timezone.utc)
    whole = utc.replace(microsecond=0)
    if whole < utc:
        whole += timedelta(seconds=1)
    return whole.strftime("%Y-%m-%dT%H:%M:%SZ")


def chain_retention_till(repository: dict[str, Any], expires_at: Any) -> str | None:
    if not is_s3_repository(repository):
        return None
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    if not immutability_is_enabled(config) or config["retention_scope"] != "job_retention":
        return None
    text = str(expires_at or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return retention_till_text(moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))


_tool_help_answers: dict[tuple[str, int, int, str, str], bool] = {}


def _disk_tool_help_mentions(tool_path: Path | None, subcommand: str, option: str) -> bool:
    launcher = (tool_path or default_disk_tool_path()).expanduser()
    try:
        stat = launcher.stat()
    except OSError:
        return False
    binary = launcher.with_suffix("")
    binary_stat = binary.stat() if binary != launcher and binary.is_file() else stat
    key = (str(launcher), binary_stat.st_size, binary_stat.st_mtime_ns, subcommand, option)
    if key not in _tool_help_answers:
        try:
            completed = subprocess.run(
                [str(launcher), subcommand, "--help"], capture_output=True, text=True, timeout=60, check=False
            )
            _tool_help_answers[key] = option in f"{completed.stdout}{completed.stderr}"
        except (OSError, subprocess.SubprocessError):
            logger.warning("Could not ask %s whether %s takes %s", launcher, subcommand, option, exc_info=True)
            return False
    return _tool_help_answers[key]


def disk_tool_supports_retention_till(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "retention", RETENTION_TILL_OPTION)


def disk_tool_restores_chains(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "restore", SOURCE_NAMES_OPTION)


def disk_tool_reads_with_threads(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "restore", READ_THREADS_OPTION)


def disk_tool_has_soap_api(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "backup", "'soap'")


def disk_tool_takes_group_write(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "list", GROUP_WRITE_OPTION)


def disk_tool_takes_index_digests(tool_path: Path | None = None) -> bool:
    """Whether the tools report the digest of a backup's index and compare it with the one they are given.
    nbdkit-abr-plugin comes from the same build."""
    return _disk_tool_help_mentions(tool_path, "restore", INDEX_DIGEST_OPTION)


def reported_index_digest(result: dict[str, Any] | None) -> dict[str, Any]:
    """The fields of a disk's manifest entry for the index digest a tool reported with its backup, copy or empty.

    Both are always there, so that they replace those of an entry the new one starts from. The manifest binds the
    digest to its restore point when it is written.
    """
    digest = str((result or {}).get(INDEX_DIGEST_KEY) or "").strip().lower()
    known = re.fullmatch(r"[0-9a-f]{64}", digest) is not None
    return {INDEX_DIGEST_KEY: digest if known else None, INDEX_DIGEST_POINT_KEY: None}


def refused_index_digest(error: StorageToolError) -> str:
    """The digest of an index the disk tool read and refused to open, or an empty string for any other failure."""
    try:
        document = parse_disk_tool_json(error.result_stdout)
    except StorageToolError:
        return ""
    return reported_index_digest(document)[INDEX_DIGEST_KEY] or ""


def index_digest_args(digests: Iterable[str | None] | None, *, supported: bool) -> list[str]:
    """--index-digest for the backups a tool reads, in their order. Nothing when none of them has a digest, or when
    the tool is older than the option."""
    wanted = [str(digest or "") or UNKNOWN_INDEX_DIGEST for digest in digests or []]
    if not supported or all(digest == UNKNOWN_INDEX_DIGEST for digest in wanted):
        return []
    return [INDEX_DIGEST_OPTION, ",".join(wanted)]


def group_may_write(repository: dict[str, Any] | None, folder: str | None = None) -> bool:
    """Whether the disk tool is told to open a folder of a repository although the group may write into it.
    Only the repository's own folder, where its objects are stored, is one: the folders of its backups are read by the
    NBD plugin too, which takes nothing but 750. A tool that does not know the option refuses such a folder as before."""
    if not keeps_group_write(repository):
        return False
    root = str((repository or {}).get("path") or "").strip().rstrip("/")
    return (root if folder is None else folder.strip().rstrip("/")) == root and disk_tool_takes_group_write()


def common_storage_path(paths: list[str]) -> str:
    if not paths:
        return ""
    absolute = all(path.startswith("/") for path in paths)
    split = [path.strip("/").split("/") for path in paths]
    common: list[str] = []
    for segments in zip(*split):
        if len(set(segments)) != 1:
            break
        common.append(segments[0])
    joined = "/".join(common)
    return f"/{joined}" if absolute and joined else joined


def session_data_folder(manifest: dict[str, Any], manifest_path: str, recorded: str) -> str:
    if str(manifest.get("storage_mode") or manifest.get("repository_type") or "").strip().lower() == "s3":
        return recorded
    written = {str(manifest.get(key) or "").strip() for key in ("backup_root", "repository_storage_path")} - {""}
    if not recorded or not manifest_path or recorded not in written:
        return recorded
    return str(Path(manifest_path).expanduser().parent)


def chain_source_names(paths: list[str], names: list[str]) -> tuple[str, list[str]]:
    source_path = common_storage_path(paths)
    base = source_path.strip("/")
    qualified: list[str] = []
    for path, name in zip(paths, names):
        relative = path.strip("/")
        if base and relative.startswith(base):
            relative = relative[len(base):]
        relative = relative.strip("/")
        qualified.append(f"{relative}/{name}" if relative else name)
    return source_path, qualified


_SOURCE_STORAGE_FLAGS = {
    "--mode": "--source-mode",
    "--folder": "--source-folder",
    "--path": "--source-path",
    "--region": "--source-region",
    "--endpoint": "--source-endpoint",
    "--access-key": "--source-access-key",
    "--secret-key": "--source-secret-key",
    "--path-style": "--source-path-style",
    "--no-verify-tls": "--source-no-verify-tls",
}
_VALUELESS_STORAGE_FLAGS = frozenset({"--path-style", "--no-verify-tls", "--create-folder"})


def disk_tool_source_storage_args(repository: dict[str, Any], *, abr_path: str | None = None) -> list[str]:
    # A chain is read from the folder of a backup, which the tool opens only at 750 or stricter
    args = [arg for arg in disk_tool_storage_args(repository, abr_path=abr_path) if arg != GROUP_WRITE_OPTION]
    renamed: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        mapped = _SOURCE_STORAGE_FLAGS.get(token, token)
        renamed.append(mapped)
        if token in _VALUELESS_STORAGE_FLAGS:
            index += 1
            continue
        renamed.append(args[index + 1])
        index += 2
    if "--source-path" not in renamed:
        renamed.extend(["--source-path", ""])
    return renamed


def copy_disk_tool_chain(
    *,
    source_repository: dict[str, Any],
    source_abr_path: str | None,
    source_names: list[str],
    source_digests: list[str] | None = None,
    destination_repository: dict[str, Any],
    destination_abr_path: str | None,
    backup_name: str,
    compression_level: int | None = None,
    encryption_key: str = "",
    source_encryption_key: str = "",
    retention_days: int | None = None,
    retention_till: str | None = None,
    stall_seconds: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if not source_names:
        raise StorageToolError("a synthetic full needs at least one source backup")
    command = [
        "copy",
        "--json",
        "--name",
        backup_name,
        *disk_tool_storage_args(
            destination_repository,
            abr_path=destination_abr_path,
            create_folder=not is_s3_repository(destination_repository),
        ),
        *disk_tool_source_storage_args(source_repository, abr_path=source_abr_path),
        "--source-names",
        ",".join(source_names),
        *index_digest_args(source_digests, supported=disk_tool_takes_index_digests()),
        *chain_read_args(source_repository, supported=disk_tool_reads_with_threads()),
    ]
    if compression_level is not None:
        command.extend(["--compression", str(compression_level)])
    if encryption_key:
        command.extend(["--key", encryption_key])
    if source_encryption_key:
        command.extend(["--source-key", source_encryption_key])
    immutability = disk_tool_immutability_args(destination_repository)
    if immutability and retention_till and disk_tool_supports_retention_till():
        immutability = [immutability[0], immutability[1], RETENTION_TILL_OPTION, retention_till]
    elif immutability and retention_days is not None:
        immutability = [immutability[0], immutability[1], "--retention", str(int(retention_days))]
    command.extend(immutability)

    completed = run_disk_tool(
        command,
        stall_seconds=stall_seconds,
        on_progress=on_progress,
        progress_poll_seconds=VERIFY_PROGRESS_POLL_SECONDS if on_progress else None,
        should_cancel=should_cancel,
    )
    return parse_disk_tool_result(completed, command)


def redact_disk_tool_command(command: list[str]) -> list[str]:
    redacted = list(command)
    for index, value in enumerate(redacted[:-1]):
        if value in STDIN_SECRET_NAMES:
            redacted[index + 1] = SECRET_MASK
        if value in {"--access-key", "--source-access-key"}:
            redacted[index + 1] = mask_access_key(redacted[index + 1]) or SECRET_MASK
    return redacted


def hydrate_manifest_via_disk_tool(
    repository: dict[str, Any],
    abr_path: str,
    manifest_path: Path,
    *,
    backup_name: str = "manifest",
    timeout: int = 30,
) -> bool:
    """Pull the manifest blob stored beside a backup back onto local disk."""
    try:
        run_disk_tool(
            [
                "meta_load",
                "--name",
                backup_name,
                *disk_tool_storage_args(repository, abr_path=abr_path),
                "--target",
                str(manifest_path),
            ],
            timeout=timeout,
        )
    except StorageToolError:
        return False
    return manifest_path.is_file()


def list_disk_tool_backups(
    repository: dict[str, Any],
    abr_path: str,
    *,
    timeout: int = 30,
) -> set[str]:
    """Names of the backups stored under abr_path.

    The tool prints a header line and then one indented name per backup, or a
    "No backups found" line when the location is empty; anything that is not
    indented is chatter, not a name.
    """
    listed = run_disk_tool(
        ["list", *disk_tool_storage_args(repository, abr_path=abr_path)],
        timeout=timeout,
    )
    return {
        line.strip()
        for line in listed.stdout.splitlines()
        if line.startswith((" ", "\t")) and line.strip()
    }


class MetadataNotFound(StorageToolError):
    """The repository holds no metadata blob under the name, as the tool tells apart from one it cannot read."""


def disk_tool_lists_metadata(tool_path: Path | None = None) -> bool:
    """Whether the tool lists names that hold metadata and tells a missing blob from an unreadable one."""
    return _disk_tool_help_mentions(tool_path, "list", "--metadata")


def save_metadata(
    repository: dict[str, Any],
    abr_path: str | None,
    name: str,
    text: str,
    *,
    timeout: int = 60,
    tool_path: Path | None = None,
    create_folder: bool = False,
    source: Path | None = None,
) -> None:
    """Store text, or the content of the file source which the tool reads itself, as the metadata blob name in the
    folder abr_path of a repository.

    The text goes to the tool on standard input, after the secrets, so the server writes no file of its own into
    the repository for it. create_folder has the tool make a folder of a file repository that is not there yet.
    """
    create = create_folder and not is_s3_repository(repository)
    command = ["meta_save", "--name", name, *disk_tool_storage_args(repository, abr_path=abr_path, create_folder=create)]
    if source is not None:
        command.extend(["--source", str(source)])
    run_disk_tool(command, tool_path=tool_path, timeout=timeout, input_text=None if source is not None else text)


def _not_found_answer(error: StorageToolError) -> bool:
    try:
        document = parse_disk_tool_json(str(getattr(error, "result_stdout", "") or ""))
    except StorageToolError:
        return False
    return bool(document.get("not_found"))


def load_metadata(
    repository: dict[str, Any],
    abr_path: str | None,
    name: str,
    *,
    timeout: int = 60,
    tool_path: Path | None = None,
) -> str:
    """The metadata blob name in the folder abr_path of a repository.

    Raises MetadataNotFound when the repository holds no such blob, and StorageToolError when it cannot be read. A
    tool too old to tell the two apart has every failure count as not found, as the server took it before.
    """
    command = ["meta_load", "--json", "--name", name, *disk_tool_storage_args(repository, abr_path=abr_path)]
    try:
        completed = run_disk_tool(command, tool_path=tool_path, timeout=timeout, quiet_failure=True)
    except StorageToolError as exc:
        if _not_found_answer(exc) or not disk_tool_lists_metadata(tool_path):
            raise MetadataNotFound(str(exc)) from exc
        raise
    document = parse_disk_tool_result(completed, command)
    metadata = document.get("metadata")
    if not isinstance(metadata, str):
        raise StorageToolError(f"the backup tool returned no metadata for {name}")
    return metadata


def load_metadata_to_file(
    repository: dict[str, Any],
    abr_path: str | None,
    name: str,
    target: Path,
    *,
    timeout: int = 300,
) -> None:
    """Write the metadata blob name into target, a file of the server's own, for a blob too large to pass back on
    the tool's standard output."""
    command = [
        "meta_load",
        "--json",
        "--name",
        name,
        *disk_tool_storage_args(repository, abr_path=abr_path),
        "--target",
        str(target),
    ]
    try:
        run_disk_tool(command, timeout=timeout, quiet_failure=True)
    except StorageToolError as exc:
        if _not_found_answer(exc):
            raise MetadataNotFound(str(exc)) from exc
        raise


def list_repository_names(
    repository: dict[str, Any],
    abr_path: str | None = None,
    *,
    recursive: bool = True,
    timeout: int = 600,
    subfolder: str = "",
) -> tuple[list[str], list[str]]:
    """The names under abr_path that hold a backup, and those that hold metadata, as paths relative to it.

    Needs a tool that lists metadata; an older one is refused, since a listing of backups alone misses every
    manifest.
    """
    if not disk_tool_lists_metadata():
        raise StorageToolError(
            "the backup tool is too old to list the sessions of a repository: it does not take list --metadata. "
            "Install the disk tools of this server version"
        )
    folders = _folders_beside_lost_and_found(repository, abr_path) if recursive and not subfolder else None
    if folders is not None:
        backups, metadata = list_repository_names(repository, abr_path, recursive=False, timeout=timeout)
        for folder in folders:
            inner_backups, inner_metadata = list_repository_names(
                repository, abr_path, recursive=True, timeout=timeout, subfolder=folder
            )
            backups.extend(f"{folder}/{name}" for name in inner_backups)
            metadata.extend(f"{folder}/{name}" for name in inner_metadata)
        return backups, metadata
    command = ["list", "--json", "--metadata", *disk_tool_storage_args(repository, abr_path=abr_path)]
    if subfolder:
        command.extend(["--path", subfolder])
    if recursive:
        command.insert(2, "--recursive")
    # The listing of a large repository is far longer than the tail kept of a tool's output
    completed = run_disk_tool(command, timeout=timeout, max_capture_bytes=LISTING_CAPTURE_BYTES)
    document = parse_disk_tool_result(completed, command)
    backups = [str(name) for name in document.get("backups") or [] if str(name)]
    metadata = [str(name) for name in document.get("metadata") or [] if str(name)]
    return backups, metadata


def _folders_beside_lost_and_found(repository: dict[str, Any], abr_path: str | None) -> list[str] | None:
    if str(repository.get("type") or "").strip().lower() not in FILE_REPOSITORY_TYPES:
        return None
    root = str(abr_path if abr_path is not None else repository.get("path") or "").strip()
    lost = os.path.join(root, LOST_AND_FOUND)
    if not root or not os.path.ismount(root) or os.path.islink(lost) or not os.path.isdir(lost):
        return None
    if os.access(lost, os.R_OK | os.X_OK):
        return None
    try:
        with os.scandir(root) as entries:
            names = sorted(
                entry.name for entry in entries if entry.name != LOST_AND_FOUND and entry.is_dir(follow_symlinks=False)
            )
    except OSError:
        return None
    logger.debug("Listing %s without %s, which belongs to its file system and cannot be opened", root, LOST_AND_FOUND)
    return names


def disk_tool_reads_recursively(tool_path: Path | None = None) -> bool:
    """Whether meta_load and info take --recursive and answer for every name under a folder in one run."""
    return _disk_tool_help_mentions(tool_path, "meta_load", "--recursive") and _disk_tool_help_mentions(
        tool_path, "info", "--recursive"
    )


def _read_entries(
    args: list[str],
    *,
    timeout: int,
    on_progress: Callable[[int], None] | None,
    tool_path: Path | None,
) -> list[dict[str, Any]]:
    """The entries of a --recursive command, which writes one JSON object a line into a file of the server's own."""
    with tempfile.TemporaryDirectory(prefix="abr-entries-") as folder:
        target = Path(folder) / "entries.jsonl"
        command = [args[0], "--json", "--recursive", *args[1:], "--target", str(target)]
        completed = run_disk_tool(
            command,
            tool_path=tool_path,
            timeout=timeout,
            on_progress=(lambda percent, _block: on_progress(percent)) if on_progress else None,
            progress_poll_seconds=VERIFY_PROGRESS_POLL_SECONDS if on_progress else None,
        )
        document = parse_disk_tool_result(completed, command)
        entries: list[dict[str, Any]] = []
        try:
            with target.open(encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    entries.append(json.loads(line))
        except (OSError, ValueError) as exc:
            raise StorageToolError(f"the entries the backup tool wrote cannot be read: {exc}") from exc
    if len(entries) != document.get("count") or not all(isinstance(entry, dict) for entry in entries):
        raise StorageToolError(f"the backup tool wrote {len(entries)} of {document.get('count')} entries")
    return entries


def _tree_entries(
    repository: dict[str, Any],
    abr_path: str | None,
    head: list[str],
    *,
    timeout: int,
    on_progress: Callable[[int], None] | None,
    tool_path: Path | None,
) -> list[dict[str, Any]]:
    folders = _folders_beside_lost_and_found(repository, abr_path)
    if folders is not None and any(list_repository_names(repository, abr_path, recursive=False, timeout=timeout)):
        folders = None
    if folders is None:
        return _read_entries(
            [*head, *disk_tool_storage_args(repository, abr_path=abr_path)],
            timeout=timeout,
            on_progress=on_progress,
            tool_path=tool_path,
        )
    entries: list[dict[str, Any]] = []
    for position, folder in enumerate(folders):
        done = position * 100
        for entry in _read_entries(
            [*head, *disk_tool_storage_args(repository, abr_path=abr_path), "--path", folder],
            timeout=timeout,
            on_progress=(lambda percent, done=done: on_progress((done + percent) // len(folders)))
            if on_progress
            else None,
            tool_path=tool_path,
        ):
            entry["name"] = f"{folder}/{entry.get('name') or ''}"
            entries.append(entry)
    return entries


def load_metadata_tree(
    repository: dict[str, Any],
    abr_path: str | None,
    name: str,
    *,
    timeout: int = BULK_READ_TIMEOUT_SECONDS,
    on_progress: Callable[[int], None] | None = None,
    tool_path: Path | None = None,
) -> dict[str, str | StorageToolError]:
    """The metadata blobs called name in every folder under abr_path, read in one run of the tool.

    Answers by folder, relative to abr_path, the text of the blob, or MetadataNotFound for one that is gone since the
    listing, or StorageToolError for one that cannot be read.
    """
    blobs: dict[str, str | StorageToolError] = {}
    for entry in _tree_entries(
        repository,
        abr_path,
        ["meta_load", "--name", name],
        timeout=timeout,
        on_progress=on_progress,
        tool_path=tool_path,
    ):
        folder = str(entry.get("name") or "").rpartition("/")[0]
        metadata = entry.get("metadata")
        if entry.get("status") == "ok" and isinstance(metadata, str):
            blobs[folder] = metadata
        elif entry.get("status") == "not_found":
            blobs[folder] = MetadataNotFound(f"no metadata called {name} is stored in {folder or 'the folder'}")
        else:
            blobs[folder] = StorageToolError(str(entry.get("error") or "it cannot be read"))
    return blobs


def read_backup_info_tree(
    repository: dict[str, Any],
    abr_path: str | None,
    *,
    timeout: int = BULK_READ_TIMEOUT_SECONDS,
    on_progress: Callable[[int], None] | None = None,
    tool_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """What info says of every backup under abr_path, by its name relative to abr_path, from one run of the tool.

    A backup that cannot be read has the reason under error and no other field of its own.
    """
    entries = _tree_entries(
        repository, abr_path, ["info"], timeout=timeout, on_progress=on_progress, tool_path=tool_path
    )
    return {str(entry.get("name") or ""): entry for entry in entries}


def disk_tool_checks_keys(tool_path: Path | None = None) -> bool:
    """Whether info takes --key and tells whether it decrypts a backup."""
    return _disk_tool_help_mentions(tool_path, "info", "--key")


def check_backup_key(
    repository: dict[str, Any], abr_path: str | None, backup_name: str, key: str, *, timeout: int = 120
) -> bool | None:
    """Whether a key decrypts a stored backup, tried on its first chunk. None for a backup that stored no data.

    The key goes to the tool on standard input with the other secrets.
    """
    document = run_disk_tool_json(
        ["info", "--json", "--name", backup_name, "--key", key, *disk_tool_storage_args(repository, abr_path=abr_path)],
        timeout=timeout,
    )
    if not document.get("key_checked"):
        return None
    return bool(document.get("key_matches"))


def verify_disk_tool_backup(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    encryption_key: str = "",
    timeout: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> None:
    """Check a stored backup. When should_cancel answers true, the tool is ended and ProcessCancelled raised.

    Without a timeout the check may take as long as it reads data. When it has read none for as long as a disk tool may
    stand still, it is stopped and DiskToolUnreadData raised: that says nothing about the backup.
    """
    limits: dict[str, Any] = {"timeout": timeout}
    if timeout is None:
        limits = {
            "stall_seconds": env_int("BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS"),
            # A new percentage counts as data read too, so the tool has to report it
            "on_progress": lambda _percent, _block: None,
        }
    if on_progress is not None:
        limits["on_progress"] = on_progress
    try:
        run_disk_tool(
            [
                "verify",
                "--name",
                backup_name,
                *(["--key", encryption_key] if encryption_key else []),
                *disk_tool_storage_args(repository, abr_path=abr_path),
                "--json",
            ],
            progress_poll_seconds=VERIFY_PROGRESS_POLL_SECONDS,
            should_cancel=should_cancel,
            **limits,
        )
    except DiskToolCorruptBackup:
        raise
    except DiskToolStalled as exc:
        raise DiskToolUnreadData(
            f"Backup {backup_name} in {abr_path or 'the repository'} was not checked in full: the {exc}. "
            "Verify it again once the storage that holds it answers"
        ) from exc
    except StorageToolError as exc:
        try:
            document = parse_disk_tool_json(exc.result_stdout)
        except StorageToolError:
            raise exc from None
        if document.get("intact") is False:
            corrupt_ranges = int(document.get("corrupt_ranges") or 0)
            data_ranges = int(document.get("data_ranges") or 0)
            message = str(exc)
            unread = _unread_data_object(repository, abr_path, backup_name, message, corrupt_ranges, data_ranges)
            if not is_s3_repository(repository):
                message, corrupt_ranges = _damage_that_was_read(abr_path, backup_name, message, corrupt_ranges, data_ranges)
            raise DiskToolCorruptBackup(
                unread or message,
                corrupt_ranges=corrupt_ranges,
                data_ranges=data_ranges,
                unread_object=unread is not None,
            ) from exc
        if encryption_key:
            try:
                verify_disk_tool_backup(repository, abr_path, backup_name, timeout=timeout, should_cancel=should_cancel)
            except DiskToolCorruptBackup as damaged:
                if damaged.unread_object:
                    raise damaged from exc
                raise DiskToolCorruptBackup(
                    f"{damaged}\n(with the key the check stopped at: {condense_disk_tool_message(str(exc)) or exc})",
                    corrupt_ranges=damaged.corrupt_ranges,
                    data_ranges=damaged.data_ranges,
                ) from exc
            except DiskToolUnreadData as unread_data:
                if _file_read_error(str(exc).splitlines()):
                    raise unread_data from exc
            except StorageToolError:
                pass
        raise


def disk_tool_verifies_quickly(tool_path: Path | None = None) -> bool:
    return _disk_tool_help_mentions(tool_path, "verify", QUICK_OPTION)


def quick_verify_disk_tool_backup(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    encryption_key: str = "",
    timeout: int | None = None,
) -> str | None:
    """Check a stored backup without reading its data: the index, and with the checksum an S3 storage took when the
    data was uploaded, that it was given the data the index describes. That does not tell whether it still holds the
    data intact.

    Answers None when the data was compared, or why it was not. Raises DiskToolCorruptBackup when the storage holds
    other data.
    """
    command = [
        "verify",
        QUICK_OPTION,
        "--name",
        backup_name,
        *(["--key", encryption_key] if encryption_key else []),
        *disk_tool_storage_args(repository, abr_path=abr_path),
        "--json",
    ]
    try:
        document = parse_disk_tool_result(run_disk_tool(command, timeout=timeout), command)
    except StorageToolError as exc:
        try:
            document = parse_disk_tool_json(exc.result_stdout)
        except StorageToolError:
            raise exc from None
        if document.get("data_file") != "differs":
            raise
        raise DiskToolCorruptBackup(
            str(document.get("error") or exc), corrupt_ranges=0, data_ranges=0, unread_object=False
        ) from exc
    if document.get("data_file") == "matches":
        return None
    return str(document.get("reason") or "the storage keeps no checksum of it")


def _failed_ranges(message: str) -> list[list[str]]:
    ranges: list[list[str]] = []
    lines: list[str] = []
    for raw_line in message.splitlines():
        line = raw_line.strip()
        if line:
            lines.append(line)
        if _CORRUPT_RANGE_LINE.match(line):
            ranges.append(lines)
            lines = []
    return ranges


def _file_read_error(lines: list[str]) -> str | None:
    reasons = [match.group("reason").strip() for match in (_FILE_READ_ERROR.match(line.strip()) for line in lines) if match]
    return next((reason for reason in reasons if reason.lower() != _FILE_ENDS_THERE), None)


def _damage_that_was_read(
    abr_path: str | None, backup_name: str, message: str, failed: int, data_ranges: int
) -> tuple[str, int]:
    ranges = _failed_ranges(message)
    at_least = ""
    if len(ranges) < failed:
        ranges = ranges[1:]
        at_least = "at least "
    read_errors = [error for error in map(_file_read_error, ranges) if error]
    if not read_errors:
        return message, failed
    unread = f"{at_least}{len(read_errors)} of its {data_ranges} data ranges could not be read ({'; '.join(dict.fromkeys(read_errors))})"
    damaged = [lines for lines in ranges if not _file_read_error(lines)]
    if not damaged:
        raise DiskToolUnreadData(
            f"The data file {backup_name}.abrd in {abr_path or 'the repository'} was not checked in full: {unread}. "
            "Verify it again once the file server or the disk that holds it reads the file"
        )
    return "\n".join([f"Besides the damage, {unread}", *(line for lines in damaged for line in lines)]), len(damaged)


def _unread_data_object(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    message: str,
    corrupt_ranges: int,
    data_ranges: int,
) -> str | None:
    if not is_s3_repository(repository) or data_ranges <= 0 or corrupt_ranges != data_ranges:
        return None
    ranges = _failed_ranges(message)
    if len(ranges) < data_ranges:
        ranges = ranges[1:]
    if not ranges or not all(_DATA_READ_FAILURE in (line.lower() for line in lines) for lines in ranges):
        return None
    s3_errors = [match.group("reason").strip() for lines in ranges for match in map(_S3_READ_ERROR.match, lines) if match]
    config = extract_s3_config(repository)
    key = join_s3_prefix(abr_path if abr_path is not None else config.get("prefix"), f"{backup_name}.abrd")
    bucket = str(config.get("bucket") or "").strip()
    if any(error.lower() == _NO_SUCH_KEY for error in s3_errors):
        return (
            f"The data object '{key}' is missing from bucket '{bucket}': S3 answers that the key does not exist, "
            f"so none of its {data_ranges} data ranges can be read"
        )
    answers = "; ".join(dict.fromkeys(s3_errors)) or "no reason given"
    return f"The data object '{key}' in bucket '{bucket}' cannot be read: none of its {data_ranges} data ranges could be read ({answers})"


def remove_disk_tool_backup(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    timeout: int | None = None,
    quiet_failure: bool | Callable[[str], bool] = False,
) -> None:
    """Delete one stored backup. quiet_failure, or its answer to the reason of a refusal, keeps an expected refusal out
    of the warnings of the log."""
    run_disk_tool(
        [
            "remove",
            "--name",
            backup_name,
            # Without --force the tool stops for a y/N on stdin, which a
            # subprocess with no stdin can never answer.
            "--force",
            *disk_tool_storage_args(repository, abr_path=abr_path),
        ],
        timeout=timeout,
        quiet_failure=quiet_failure,
    )


class ProbeStepError(StorageToolError):
    def __init__(self, step: str, backup_name: str, cause: StorageToolError) -> None:
        super().__init__(str(cause))
        self.step = step
        self.backup_name = backup_name


def probe_repository_access(
    repository: dict[str, Any],
    *,
    abr_path: str | None = None,
    backup_name: str,
    timeout: int = 120,
    create_folder: bool = True,
) -> None:
    """Prove read/write/delete access by round-tripping a throwaway backup.

    abr-vmdk-tool has no single validate command, so this is the sequence that
    stands in for it: back up a small probe file (creating the folder/bucket if
    it is missing), read every block back through verify, then delete it. Raises
    ProbeStepError, a StorageToolError naming the step, on the first step that
    fails, and leaves nothing behind unless the run dies between backup and remove
    or the remove itself is refused.
    """
    with tempfile.NamedTemporaryFile(prefix="abr-probe-", suffix=".bin") as probe:
        # A non-zero pattern: an all-zero probe is elided as an empty block and
        # produces a backup with no index records to verify.
        probe.write(b"\xa5" * 512)
        probe.flush()
        try:
            run_disk_tool(
                [
                    "backup",
                    "--name",
                    backup_name,
                    *disk_tool_storage_args(repository, abr_path=abr_path, create_folder=create_folder),
                    "--source",
                    probe.name,
                ],
                timeout=timeout,
            )
        except StorageToolError as exc:
            raise ProbeStepError("write", backup_name, exc) from exc

    try:
        verify_disk_tool_backup(repository, abr_path, backup_name, timeout=timeout)
    except StorageToolError as exc:
        # The read-back failure is the diagnostic worth reporting, so the
        # cleanup runs on a best-effort basis and does not mask it.
        try:
            remove_disk_tool_backup(repository, abr_path, backup_name, timeout=timeout)
        except StorageToolError:
            pass
        raise ProbeStepError("read", backup_name, exc) from exc

    try:
        remove_disk_tool_backup(repository, abr_path, backup_name, timeout=timeout)
    except StorageToolError as exc:
        raise ProbeStepError("delete", backup_name, exc) from exc


DISK_TOOL_NAME = "abr-vmdk-tool"
TOOL_ENDED_UNEXPECTEDLY = "the backup tool ended unexpectedly"
DISK_TOOL_INTERRUPTED = "Interrupted, releasing the disk and the VM"
OUT_OF_MEMORY_HINT = (
    "SIGKILL usually comes from the kernel's out-of-memory killer; journalctl -k on the backup server shows it"
)
_PROGRESS_ONLY_LINE = re.compile(r"^\s*(\d{1,3})%(?:\s*\(\d+\))?\s*$")


def without_progress_lines(text: Any) -> str:
    return "\n".join(line for line in str(text or "").splitlines() if line.strip() and not _PROGRESS_ONLY_LINE.match(line)).strip()


def _with_progress_and_detail(message: str, output: Any) -> str:
    progress = [match.group(1) for match in (_PROGRESS_ONLY_LINE.match(line) for line in str(output or "").splitlines()) if match]
    detail = without_progress_lines(output)
    if progress:
        message += f" with the disk {progress[-1]}% done"
    return message + (f": {detail}" if detail else "")


def timed_out_message(timeout: Any, output: Any) -> str:
    return _with_progress_and_detail(f"backup tool timed out after {timeout}s", output)


def stalled_message(idle_seconds: float, output: Any) -> str:
    return _with_progress_and_detail(f"backup tool was stopped after moving no data for {int(idle_seconds)}s", output)


def disk_tool_failure_text(returncode: int, stderr: Any, stdout: Any) -> str:
    output = without_progress_lines(stderr) or without_progress_lines(stdout)
    if returncode > 0 and output:
        return output
    message = f"{TOOL_ENDED_UNEXPECTEDLY}: {describe_process_end(DISK_TOOL_NAME, returncode)}"
    if returncode == -signal.SIGKILL:
        message += f" ({OUT_OF_MEMORY_HINT})"
    last_line = output.splitlines()[-1].strip() if output else ""
    return message + (f". Its last output: {last_line}" if last_line else ". It printed no error")


def condense_disk_tool_message(text: Any) -> str:
    lines: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if line.lower().startswith("error:"):
            line = line[len("error:"):].strip()
        if line and line not in lines:
            lines.append(line)
    return "; ".join(lines)


def parse_disk_tool_json(stdout: str) -> dict[str, Any]:
    start = stdout.find("{")
    if start < 0:
        raise StorageToolError("backup tool returned no JSON result document")
    try:
        document = json.loads(stdout[start:])
    except ValueError as exc:
        raise StorageToolError(f"backup tool returned a malformed JSON result document: {exc}") from exc
    if not isinstance(document, dict):
        raise StorageToolError("backup tool returned an unexpected JSON result document")
    return document


_UNREADABLE_RESULT_TAIL = 2000


def split_disk_tool_secrets(command: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    argv: list[str] = []
    secrets: list[tuple[str, str]] = []
    index = 0
    while index < len(command):
        name = STDIN_SECRET_NAMES.get(command[index])
        value = str(command[index + 1]) if name and index + 1 < len(command) else ""
        if not value:
            argv.append(command[index])
            index += 1
            continue
        if "\n" in value or "\r" in value:
            raise StorageToolError(f"The {name} given to the backup tool must not contain a line break")
        if is_encrypted(value):
            raise StorageToolError(
                unreadable_encryption_key_message("for this run")
                if name in ("key", "source-key")
                else f"The stored {name} for this run cannot be decrypted with this server's credential key"
            )
        secrets.append((name, value))
        index += 2
    return ([*argv, STDIN_KEYS_FLAG] if secrets else argv), secrets


def stdin_keys_text(secrets: list[tuple[str, str]]) -> str | None:
    if not secrets:
        return None
    return "".join(f"{name}={value}\n" for name, value in secrets) + "\n"


def mask_secret_values(text: Any, secrets: list[str]) -> str:
    masked = str(text or "")
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            masked = masked.replace(secret, SECRET_MASK)
    return masked


def _mask_stream(stream: Any, secrets: list[str]) -> Any:
    if isinstance(stream, bytes):
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                stream = stream.replace(secret.encode("utf-8"), SECRET_MASK.encode("utf-8"))
        return stream
    if isinstance(stream, str):
        return mask_secret_values(stream, secrets)
    return stream


def run_disk_tool_process(
    run: Callable[..., CompletedProcess], command: list[str], *, input_text: str | None = None, **kwargs: Any
) -> CompletedProcess:
    argv, pairs = split_disk_tool_secrets(list(command))
    secrets = [value for _, value in pairs]
    # What a command reads after the secrets, such as the blob of meta_save, follows the empty line that ends them.
    stdin_text = stdin_keys_text(pairs)
    if input_text is not None:
        stdin_text = (stdin_text or "") + input_text
    try:
        completed = run(argv, stdin_text=stdin_text, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise subprocess.TimeoutExpired(
            argv, exc.timeout, output=_mask_stream(exc.output, secrets), stderr=_mask_stream(exc.stderr, secrets)
        ) from None
    except DataPathStalled as exc:
        raise DataPathStalled(
            exc.idle_seconds,
            stdout=_mask_stream(exc.stdout, secrets),
            stderr=_mask_stream(exc.stderr, secrets),
            on_storage=exc.on_storage,
        ) from None
    if secrets:
        completed.stdout = _mask_stream(completed.stdout, secrets)
        completed.stderr = _mask_stream(completed.stderr, secrets)
    return completed


def _masked_tail(text: Any, secrets: list[str]) -> str:
    return mask_secret_values(str(text or "")[-_UNREADABLE_RESULT_TAIL:], secrets).strip()


def parse_disk_tool_result(completed: Any, command: list[str]) -> dict[str, Any]:
    try:
        return parse_disk_tool_json(str(getattr(completed, "stdout", "") or ""))
    except StorageToolError as exc:
        secrets = [value for _, value in split_disk_tool_secrets(list(command))[1]]
        returncode = getattr(completed, "returncode", None)
        stderr_tail = _masked_tail(getattr(completed, "stderr", ""), secrets)
        stdout_tail = _masked_tail(getattr(completed, "stdout", ""), secrets)
        logger.error(
            "Backup tool command %s exited with code %s but its result could not be read (%s). "
            "stderr tail: %r. stdout tail: %r",
            " ".join(redact_disk_tool_command(list(command))),
            returncode,
            exc,
            stderr_tail,
            stdout_tail,
        )
        last_line = next((line.strip() for line in reversed(stderr_tail.splitlines()) if line.strip()), "")
        detail = f"exit code {returncode}; " + (
            f"the tool said: {last_line[:300]}" if last_line else "the tool wrote nothing to stderr; what it wrote to stdout is in the server log"
        )
        raise StorageToolError(f"{exc} ({detail})") from exc


def run_disk_tool_json(args: list[str], *, timeout: int | None = None, quiet_failure: bool = False) -> dict[str, Any]:
    command = [args[0], "--json", *args[1:]] if args else ["--json"]
    return parse_disk_tool_result(run_disk_tool(command, timeout=timeout, quiet_failure=quiet_failure), command)


def read_storage_folder_info(
    repository: dict[str, Any],
    abr_path: str | None = None,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    return run_disk_tool_json(
        ["info", *disk_tool_storage_args(repository, abr_path=abr_path)],
        timeout=timeout,
    )


def read_storage_backup_info(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    return run_disk_tool_json(
        ["info", "--name", backup_name, *disk_tool_storage_args(repository, abr_path=abr_path)],
        timeout=timeout,
    )


def _retention_command(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    mode: str,
    retention_days: int,
    retention_till: str | None = None,
) -> list[str]:
    normalized_mode = normalize_immutability_mode(mode)
    if normalized_mode == "none":
        raise StorageToolError("Object Lock cannot release a backup that is already held")
    if int(retention_days) < 1:
        raise StorageToolError("Object Lock retention must be at least 1 day")
    period = [RETENTION_TILL_OPTION, retention_till] if retention_till else ["--retention", str(int(retention_days))]
    return [
        "retention",
        "--name",
        backup_name,
        *disk_tool_storage_args(repository, abr_path=abr_path),
        "--immutable",
        normalized_mode,
        *period,
    ]


def set_disk_tool_backup_retention(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    mode: str,
    retention_days: int,
    retention_till: str | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    return run_disk_tool_json(
        _retention_command(
            repository, abr_path, backup_name, mode=mode, retention_days=retention_days, retention_till=retention_till
        ),
        timeout=timeout,
    )


def _is_absent_data_object_error(message: str, backup_name: str) -> bool:
    lowered = message.lower()
    return "nosuchkey" in lowered and f"{backup_name}.abrd" in lowered


def _retention_refusals(message: str) -> list[tuple[str, str]] | None:
    refusals: list[tuple[str, str]] = []
    for raw_line in message.splitlines():
        line = raw_line.strip()
        if not line or _RETENTION_SUMMARY.match(line):
            continue
        refusal = _RETENTION_REFUSAL.match(line)
        if refusal is None:
            return None
        refusals.append((refusal.group("key"), refusal.group("code")))
    return refusals or None


def _only_data_objects_absent(message: str, backup_name: str) -> bool:
    refusals = _retention_refusals(message)
    absent = {f"{backup_name}{extension}" for extension in _ABSENT_DATA_OBJECT_EXTENSIONS}
    return refusals is not None and all(
        code.lower() == "nosuchkey" and key.rsplit("/", 1)[-1] in absent for key, code in refusals
    )


def _days_from_now(moment: str) -> int:
    span = datetime.fromisoformat(moment.replace("Z", "+00:00")) - datetime.now(timezone.utc)
    return max(int(-(-span.total_seconds() // 86400)), 1)


def _days_from_now_text(days: int) -> str:
    return retention_till_text(datetime.now(timezone.utc) + timedelta(days=days))


def _lock_left(
    repository: dict[str, Any], abr_path: str | None, backup_name: str, *, timeout: int
) -> tuple[str, int] | None:
    try:
        info = read_storage_backup_info(repository, abr_path, backup_name, timeout=timeout)
    except StorageToolError:
        return None
    mode = normalize_immutability_mode(info.get("immutability"))
    days_left = int(info.get("retention_days") or 0)
    return (mode, days_left) if mode != "none" and days_left > 0 else None


def _keep_a_longer_lock(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    mode: str,
    asked_days: int,
    timeout: int,
) -> dict[str, Any] | None:
    relocks = normalize_immutability_mode(mode) == "governance"
    if backup_name == MANIFEST_BACKUP_NAME:
        relock_days = asked_days + 1
    else:
        held = _lock_left(repository, abr_path, backup_name, timeout=timeout)
        if held is None or held[1] < asked_days:
            return None
        held_mode, days_left = held
        if days_left > asked_days and immutability_rank(held_mode) >= immutability_rank(mode):
            return {"held_longer": True, "retention_days": days_left, "relocked": False}
        relock_days = days_left
    if not relocks:
        return None
    try:
        run_disk_tool_json(
            _retention_command(repository, abr_path, backup_name, mode=mode, retention_days=relock_days),
            timeout=timeout,
            quiet_failure=True,
        )
    except StorageToolError:
        return None
    return {
        "held_longer": True,
        "retention_days": relock_days,
        "relocked": True,
        "held_until": _days_from_now_text(relock_days),
    }


def with_immutability_retention_days(
    repository: dict[str, Any], retention_days: int, *, retention_till: str | None = None
) -> dict[str, Any]:
    if not is_s3_repository(repository):
        return repository
    config = extract_s3_config(repository)
    if not immutability_is_enabled(config.get("immutability")):
        return repository
    effective = dict(repository)
    config["immutability"] = dict(config["immutability"], retention_days=max(int(retention_days), 1))
    effective["s3"] = config
    if retention_till:
        effective[RETENTION_TILL_KEY] = retention_till
    return effective


def apply_repository_immutability(
    repository: dict[str, Any],
    abr_path: str | None,
    backup_name: str,
    *,
    retention_days: int | None = None,
    retention_till: str | None = None,
    timeout: int = 120,
) -> dict[str, Any] | None:
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    if not immutability_is_enabled(config):
        return None
    if retention_till is None and retention_days is None:
        retention_till = str(repository.get(RETENTION_TILL_KEY) or "") or None
    if retention_till and not disk_tool_supports_retention_till():
        retention_till = None
    days = config["retention_days"] if retention_days is None else retention_days
    command = _retention_command(
        repository, abr_path, backup_name, mode=config["mode"], retention_days=days, retention_till=retention_till
    )
    held_until = retention_till or _days_from_now_text(int(days))
    held = {
        "command": "retention",
        "status": "ok",
        "name": backup_name,
        "immutability": config["mode"],
        "retention_days": days,
        "held_until": held_until,
    }
    operation = _storage_operation_label(command)
    started = time.monotonic()
    try:
        return {**run_disk_tool_json(command, timeout=timeout, quiet_failure=True), "held_until": held_until}
    except StorageToolError as exc:
        message = str(exc)

        if backup_name == MANIFEST_BACKUP_NAME and _only_data_objects_absent(message, backup_name):
            logger.info(
                "Storage operation %s done in %.1fs: a manifest is stored as its metadata object only, which "
                "is held; it has no data or index object to hold",
                operation,
                time.monotonic() - started,
            )
            return {**held, "metadata_only": True}

        kept = (
            _keep_a_longer_lock(
                repository,
                abr_path,
                backup_name,
                mode=config["mode"],
                asked_days=_days_from_now(retention_till) if retention_till else int(days),
                timeout=timeout,
            )
            if _retention_refusals(message)
            else None
        )
        if kept is not None:
            logger.info(
                "Storage operation %s %s after %.1fs: it is already held past the date asked, and a lock is "
                "never shortened",
                operation,
                f"held the backup for {kept['retention_days']} day(s) from now" if kept["relocked"]
                else f"left the backup as it is, held for {kept['retention_days']} more day(s),",
                time.monotonic() - started,
            )
            return {**held, **kept}

        logger.warning(
            "Storage operation %s failed after %.1fs: %s",
            operation,
            time.monotonic() - started,
            condense_disk_tool_message(message) or "backup tool failed",
        )
        if not _is_absent_data_object_error(message, backup_name):
            raise
        return {**held, "metadata_only": True}


def immutability_probe_path(prefix: Any) -> str:
    return join_s3_prefix(prefix, IMMUTABILITY_PROBE_FOLDER)


def immutability_probe_name(retention_days: int, *, now: float | None = None) -> str:
    moment = int(now if now is not None else time.time())
    unlocks_at = (
        moment
        + max(int(retention_days), 1) * 86400
        + _IMMUTABILITY_PROBE_CLOCK_MARGIN_SECONDS
    )
    return f"{IMMUTABILITY_PROBE_NAME_PREFIX}{unlocks_at}-{uuid4().hex[:12]}"


def immutability_probe_unlocks_at(name: str) -> int | None:
    if not name.startswith(IMMUTABILITY_PROBE_NAME_PREFIX):
        return None
    head, separator, tail = name[len(IMMUTABILITY_PROBE_NAME_PREFIX):].partition("-")
    if not separator or not tail or not head.isdigit():
        return None
    return int(head)


def sweep_immutability_probes(
    repository: dict[str, Any],
    probe_path: str,
    *,
    timeout: int = 60,
    now: float | None = None,
) -> int:
    try:
        leftovers = list_disk_tool_backups(repository, probe_path, timeout=timeout)
    except StorageToolError:
        return 0
    moment = int(now if now is not None else time.time())
    unlocked: list[str] = []
    undated: list[str] = []
    for name in sorted(leftovers):
        if not name.startswith(IMMUTABILITY_PROBE_NAME_PREFIX):
            continue
        unlocks_at = immutability_probe_unlocks_at(name)
        if unlocks_at is None:
            undated.append(name)
        elif unlocks_at <= moment:
            unlocked.append(name)
    swept = 0
    for name in unlocked + undated[:_IMMUTABILITY_PROBE_UNDATED_SWEEP_LIMIT]:
        try:
            remove_disk_tool_backup(repository, probe_path, name, timeout=timeout)
        except StorageToolError:
            continue
        swept += 1
    return swept


def probe_repository_immutability(
    repository: dict[str, Any],
    *,
    prefix: Any,
    mode: str,
    retention_days: int,
    timeout: int = 180,
) -> dict[str, Any]:
    probe_path = immutability_probe_path(prefix)
    sweep_immutability_probes(repository, probe_path, timeout=timeout)
    backup_name = immutability_probe_name(retention_days)

    with tempfile.NamedTemporaryFile(prefix="abr-immutability-probe-", suffix=".bin") as probe:
        probe.write(b"\xa5" * 512)
        probe.flush()
        run_disk_tool(
            [
                "backup",
                "--name",
                backup_name,
                *disk_tool_storage_args(repository, abr_path=probe_path),
                "--source",
                probe.name,
                "--immutable",
                mode,
                "--retention",
                str(max(int(retention_days), 1)),
            ],
            timeout=timeout,
        )

    stored = read_storage_backup_info(repository, probe_path, backup_name, timeout=timeout)

    delete_rejected = True
    delete_error: str | None = None
    try:
        remove_disk_tool_backup(repository, probe_path, backup_name, timeout=timeout)
        delete_rejected = False
    except StorageToolError as exc:
        delete_error = str(exc)

    return {
        "backup_name": backup_name,
        "path": probe_path,
        "mode": normalize_immutability_mode(stored.get("immutability")),
        "retention_days": int(stored.get("retention_days") or 0),
        "supported_mode": normalize_immutability_mode(stored.get("immutability_supported")),
        "delete_rejected": delete_rejected,
        "delete_error": condense_disk_tool_message(delete_error) if delete_error else None,
    }


# Subcommands that change what a repository holds; the rest only read it.
_MUTATING_SUBCOMMANDS = frozenset({"backup", "copy", "remove", "retention", "meta_save"})


_ABSENT_BACKUP_MARKERS = ("failed to open backup", "directory does not exist", "nosuchkey")


_MISSING_DIRECTORY_REPORT = re.compile(r"Directory does not exist '(?P<path>[^'\n]+)'!?")


def _reports_absent_backup(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _ABSENT_BACKUP_MARKERS)


def _directory_read_error(path: str) -> str | None:
    try:
        with os.scandir(path) as entries:
            next(entries, None)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def _name_unreadable_directories(message: str) -> str:
    def read_error_instead(match: re.Match[str]) -> str:
        path = match.group("path")
        reason = _directory_read_error(path)
        return f"cannot read {path}: {reason}" if reason else match.group(0)

    return _MISSING_DIRECTORY_REPORT.sub(read_error_instead, message)


def _storage_operation_label(args: list[str]) -> str:
    """'remove 01-disk.vmdk on s3 bucket b, path p' -- the operation and where
    it went, from the arguments, with nothing secret in it."""

    def option(name: str) -> str:
        try:
            return str(args[args.index(name) + 1])
        except (ValueError, IndexError):
            return ""

    subcommand = args[0] if args else "?"
    target = option("--name") or option("--source-names")
    mode = option("--mode") or "file"
    folder = option("--folder")
    path = option("--path")
    where = f"s3 bucket {folder}, path {path}" if mode == "s3" else f"folder {folder}"
    immutable = option("--immutable")
    period = f"until {option(RETENTION_TILL_OPTION)}" if option(RETENTION_TILL_OPTION) else f"{option('--retention')} day(s)"
    lock = f", Object Lock {immutable} {period}" if immutable and immutable != "none" else ""
    return f"{subcommand}{f' {target}' if target else ''} on {where}{lock}"


def run_disk_tool(
    args: list[str],
    *,
    tool_path: Path | None = None,
    timeout: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    progress_poll_seconds: float | None = None,
    should_cancel: Callable[[], bool] | None = None,
    quiet_failure: bool | Callable[[str], bool] = False,
    input_text: str | None = None,
    max_capture_bytes: int | None = None,
    stall_seconds: float | None = None,
) -> CompletedProcess:
    """Run abr-vmdk-tool; args start with the subcommand, e.g. ["list", ...]."""
    resolved_tool_path = (tool_path or default_disk_tool_path()).expanduser()
    if not resolved_tool_path.is_file():
        raise StorageToolError(f"Backup tool not found: {resolved_tool_path}")
    operation = _storage_operation_label(args)
    mutating = bool(args) and args[0] in _MUTATING_SUBCOMMANDS
    started = time.monotonic()

    try:
        progress_options: dict[str, Any] = {}
        if on_progress is not None:
            progress_options["on_progress"] = on_progress
            if progress_poll_seconds is not None:
                progress_options["progress_poll_seconds"] = progress_poll_seconds
        if should_cancel is not None:
            progress_options["should_cancel"] = should_cancel
        if max_capture_bytes is not None:
            progress_options["max_capture_bytes"] = max_capture_bytes
        if stall_seconds is not None:
            progress_options["stall_seconds"] = stall_seconds
        completed = run_disk_tool_process(
            run_capped,
            [str(resolved_tool_path), *args],
            input_text=input_text,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **progress_options,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or exc.output or "").strip() if isinstance(exc.stderr, str) else ""
        logger.warning("Storage operation %s timed out after %ss", operation, timeout)
        raise StorageToolError(timed_out_message(timeout, stderr)) from exc
    except DataPathStalled as exc:
        logger.warning("Storage operation %s moved no data for %ds and was stopped", operation, int(exc.idle_seconds))
        raise DiskToolStalled(stalled_message(exc.idle_seconds, f"{exc.stdout}\n{exc.stderr}")) from exc

    elapsed = time.monotonic() - started
    if completed.returncode != 0:
        stderr = _name_unreadable_directories(disk_tool_failure_text(completed.returncode, completed.stderr, completed.stdout))
        # Removing what was never written (cleanup after a failed run) is
        # not a storage problem worth a warning.
        absent = args[:1] == ["remove"] and _reports_absent_backup(stderr)
        quiet = quiet_failure(stderr) if callable(quiet_failure) else quiet_failure
        logger.log(
            logging.WARNING if mutating and not absent and not quiet else logging.DEBUG,
            "Storage operation %s failed after %.1fs: %s",
            operation,
            elapsed,
            condense_disk_tool_message(stderr) or f"exit code {completed.returncode}",
        )
        error = StorageToolError(stderr)
        error.result_stdout = str(completed.stdout or "")
        raise error

    logger.log(logging.INFO if mutating else logging.DEBUG, "Storage operation %s done in %.1fs", operation, elapsed)
    return completed
