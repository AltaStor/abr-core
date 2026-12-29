# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import pwd
import re
import shutil
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from python.srv.core.credential_encryption import KEY_FILE_ENV, KEY_FILE_NAME
from python.srv.core.mongo_db_wrapper import REPOSITORIES, catalog_records
from python.srv.core.server_defaults import shipped_default
from python.srv.core.storage_tool import (
    IMMUTABILITY_MODES,
    IMMUTABILITY_RETENTION_SCOPES,
    added_read_only,
    build_s3_location,
    extract_s3_config,
    group_may_write,
    is_abr_repository,
    is_file_repository,
    mask_credential_fields,
    missing_s3_keys,
    normalize_immutability_config,
    normalize_immutability_mode,
    normalize_s3_prefix,
    sanitize_s3_config,
)
from python.srv.core.tls_bootstrap import _dev_tls_dir
from python.srv.core.utils import utc_now
from python.srv.services import session_lock
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    common,
    job_records,
    point_records,
    repository_storage,
)
from python.srv.services.engine.common import MAX_LONG_TEXT_LENGTH, MAX_TEXT_LENGTH
from python.srv.services.engine.constants import (
    BACKUP_READER_FOLDER_MODE,
    DEFAULT_REPOSITORY_MARK,
    INITIAL_REPOSITORY_MARK,
    MAX_IMMUTABILITY_RETENTION_DAYS,
    PRODUCT_STORAGE_MODE,
)
from python.srv.services.share_mount import (
    SMB_FILESYSTEMS,
    mount_holding,
    mount_id,
    read_mounts,
    unmounted_share_message,
)

NFS_PATTERN = re.compile(r"^[^:/]+:.+$")
SMB_PATTERN = re.compile(r"^(//|\\\\)[^/\\\\]+[/\\\\].+$")


REPOSITORY_TEXT_FIELDS = (
    ("path", "Repository path", MAX_LONG_TEXT_LENGTH, False),
    ("address", "Repository address", MAX_LONG_TEXT_LENGTH, False),
    ("server", "Repository server", MAX_TEXT_LENGTH, False),
    ("share", "Repository share", MAX_TEXT_LENGTH, False),
    ("username", "Repository username", MAX_TEXT_LENGTH, False),
    ("password", "Repository password", MAX_TEXT_LENGTH, True),
)

S3_EDIT_FIELDS = (
    "bucket",
    "prefix",
    "region",
    "endpoint_url",
    "access_key",
    "secret_key",
    "path_style",
    "verify_tls",
    "description",
    "immutability",
)

_S3_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_IPV4_ADDRESS = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _server_account_home() -> str | None:
    try:
        return pwd.getpwuid(os.geteuid()).pw_dir or None
    except KeyError:
        return None


def _credential_key_files() -> list[Path]:
    files = [_dev_tls_dir() / KEY_FILE_NAME]
    for value in (os.environ.get(KEY_FILE_ENV), shipped_default(KEY_FILE_ENV)):
        if value and value.strip():
            files.append(Path(value.strip()).expanduser())
    return files


def server_state_folder(path: str | Path) -> tuple[str, Path] | None:
    state = "the server's state folder, with its credentials key and catalog identity"
    folders = [(key_file.parent, state) for key_file in _credential_key_files()]
    home = _server_account_home()
    if home:
        folders.append((Path(home), "the home folder of the server's account"))
    try:
        candidate = Path(path).expanduser().resolve()
    except OSError:
        return None
    for folder, what in folders:
        try:
            folder = folder.resolve()
        except OSError:
            continue
        if candidate == folder:
            return f"{path} is {what}", folder
        if candidate in folder.parents:
            return f"{path} holds {folder}, {what}", folder
    return None


def is_initial_repository_metadata(metadata: dict[str, Any]) -> bool:
    # Until 26.12 the repository the server made carried only default_repository, which then meant both.
    if INITIAL_REPOSITORY_MARK in metadata:
        return bool(metadata[INITIAL_REPOSITORY_MARK])
    return bool(metadata.get(DEFAULT_REPOSITORY_MARK))


def repository_supports_synthetic(repository: dict[str, Any]) -> bool:
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    if isinstance(metadata.get("supports_synthetic_full"), bool):
        return bool(metadata["supports_synthetic_full"])
    return is_abr_repository(repository)


def repository_catalog_summary(repository_id: str, use: dict[str, dict[str, int]] | None = None) -> dict[str, int]:
    counted = point_records.catalog_use_by_repository() if use is None else use
    return dict(counted.get(repository_id) or dict.fromkeys(point_records.CATALOG_USE_FIELDS, 0))


def _jobs_referencing_repository_id(repository_id: str, jobs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    linked_jobs = [
        {"id": job["id"], "name": job["name"]}
        for job in (job_records.normalized_job_records() if jobs is None else jobs)
        if str(job.get("repo_id") or "") == repository_id
        or repository_id in ((job.get("config_backup") or {}).get("repository_ids") or [])
        or repository_id in ((job.get("inventory_backup") or {}).get("repository_ids") or [])
    ]
    linked_jobs.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("id") or "")))
    return linked_jobs


def start_folder_reading(record: dict[str, Any]) -> repository_storage.StorageReading | None:
    path_value = str(record.get("path") or "").strip()
    if not path_value or str(record.get("type") or "").strip().lower() == "s3":
        return None
    return repository_storage.start_reading(
        "folder", str(record.get("id") or ""), path_value, mount_id(path_value), lambda: _read_folder(record, path_value)
    )


def _read_folder(record: dict[str, Any], path_value: str) -> tuple[dict[str, Any], list[str]]:
    found: dict[str, Any] = {}
    warnings: list[str] = []
    if is_file_repository(record):
        permissions = _local_path_permissions(Path(path_value))
        found["permissions"] = permissions
        warnings.extend(
            _local_repository_permission_warnings(
                Path(path_value), permissions, group_write=group_may_write(record), read_only=added_read_only(record)
            )
        )

    try:
        usage = shutil.disk_usage(path_value)
        found.update(
            {
                "capacity_bytes": int(usage.total),
                "used_bytes": int(usage.used),
                "free_bytes": int(usage.free),
                "available": True,
                "volume_id": str(os.stat(path_value).st_dev),
            }
        )
    except OSError as exc:
        found["error"] = str(exc)
    unmounted = unmounted_share_message(record)
    if unmounted:
        found.update(
            {
                "available": False,
                "error": unmounted,
                "capacity_bytes": None,
                "used_bytes": None,
                "free_bytes": None,
                "volume_id": None,
            }
        )
    return found, warnings


def normalize_repository_record(
    record: dict[str, Any],
    *,
    use: dict[str, dict[str, int]] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    folder: repository_storage.StorageReading | None = None,
) -> dict[str, Any]:
    """A stored repository with its storage, its use and the jobs that name it.

    A caller with many repositories reads the use of all and the jobs once, and gives them here."""
    item = common._json_clone(record)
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
    catalog = repository_catalog_summary(repository_id, use)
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
    without_keys = missing_s3_keys(record)
    if repo_type == "s3":
        # S3 buckets are elastic — there is no fixed capacity/free figure to
        # probe, unlike a local filesystem. "Used" is real, though: it's the
        # sum of every restore point this repository's catalog already
        # tracks, so the repository page reflects actual occupied space
        # instead of sitting at zero forever.
        storage["available"] = without_keys is None
        storage["error"] = without_keys
        storage["used_bytes"] = catalog["used_bytes"]
    else:
        folder = folder or start_folder_reading(record)
        if folder is None:
            storage["error"] = "Repository path is empty"
        else:
            try:
                found, warnings = folder.result()
                storage.update(found)
            except repository_storage.StorageNotAnswering as exc:
                storage["error"] = str(exc)
    if not storage["available"]:
        item["status"] = "unavailable"
        item["health"] = "unavailable"
    last_verify = item.get("last_verify") if isinstance(item.get("last_verify"), dict) else None
    if last_verify is not None:
        item["last_verify_at"] = last_verify.get("checked_at")
        if str(last_verify.get("status") or "") != "success":
            storage["available"] = False
            storage["error"] = without_keys or str(last_verify.get("message") or "Repository verification failed")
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
    referenced_jobs = _jobs_referencing_repository_id(repository_id, jobs)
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
    common._ensure(bool(value), 422, "invalid_repository", "Repository address is required")
    if repo_type == "nfs":
        common._ensure(bool(NFS_PATTERN.fullmatch(value)), 422, "invalid_repository", "NFS repositories must use host:/export/path", address=value)
        server, share = value.split(":", 1)
        return server.strip(), share.strip()
    if repo_type == "smb":
        normalized = value.replace("\\", "/")
        common._ensure(bool(SMB_PATTERN.fullmatch(normalized)), 422, "invalid_repository", "SMB shares must be written \\\\server\\share or //server/share", address=value)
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

    # Earlier versions took a profile, and their web console sends an empty one with every request
    common._ensure(
        not str(_pick("profile") or "").strip(),
        422,
        "invalid_repository",
        "S3 repositories sign in with an access key and a secret key only: give access_key and secret_key in place of "
        "the AWS profile",
    )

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
            common._ensure(
                scope in IMMUTABILITY_RETENTION_SCOPES,
                422,
                "invalid_repository",
                "S3 immutability retention scope must be one of: " + ", ".join(IMMUTABILITY_RETENTION_SCOPES),
                immutability_retention_scope=requested.get("retention_scope"),
            )
            merged_immutability["retention_scope"] = scope
    current["immutability"] = normalize_immutability_config(merged_immutability)

    return current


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


def _only_description_differs(config: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Whether an edit leaves the S3 settings as they were. A repository that an earlier version added without keys can
    still be renamed and described."""
    if previous is None:
        return False
    return {**config, "description": None} == {**previous, "description": None}


def _validate_s3_configuration(config: dict[str, Any], *, previous: dict[str, Any] | None = None) -> None:
    for key, label, max_length, redact in (
        ("bucket", "S3 bucket", MAX_TEXT_LENGTH, False),
        ("prefix", "S3 prefix", MAX_LONG_TEXT_LENGTH, False),
        ("region", "S3 region", MAX_TEXT_LENGTH, False),
        ("endpoint_url", "S3 endpoint_url", MAX_LONG_TEXT_LENGTH, False),
        ("access_key", "S3 access_key", MAX_TEXT_LENGTH, True),
        ("secret_key", "S3 secret_key", MAX_TEXT_LENGTH, True),
        ("description", "S3 description", MAX_LONG_TEXT_LENGTH, False),
    ):
        if config.get(key) is not None:
            common._ensure_ascii_text(
                str(config[key]),
                field=label,
                code="invalid_repository",
                max_length=max_length,
                redact=redact,
            )

    bucket = str(config.get("bucket") or "").strip()
    common._ensure(bool(bucket), 422, "invalid_repository", "s3 repositories require bucket")
    if previous is None or bucket != str(previous.get("bucket") or "").strip():
        problem = s3_bucket_name_problem(bucket)
        common._ensure(problem is None, 422, "invalid_repository", problem or "", bucket=bucket)
    prefix = normalize_s3_prefix(config.get("prefix"))
    if previous is None or prefix != normalize_s3_prefix(previous.get("prefix")):
        problem = s3_prefix_problem(prefix)
        common._ensure(problem is None, 422, "invalid_repository", problem or "", prefix=prefix)

    region = str(config.get("region") or "").strip()
    common._ensure(bool(region), 422, "invalid_repository", "s3 repositories require region")

    endpoint_url = str(config.get("endpoint_url") or "").strip()
    if endpoint_url:
        parsed = urlparse(endpoint_url)
        common._ensure(
            bool(parsed.scheme in {"http", "https"} and parsed.netloc),
            422,
            "invalid_repository",
            "S3 endpoint_url must be a valid http(s) URL",
        )

    has_keys = bool(str(config.get("access_key") or "").strip()) and bool(str(config.get("secret_key") or ""))
    common._ensure(
        has_keys or _only_description_differs(config, previous),
        422,
        "invalid_repository",
        "S3 repositories require access_key and secret_key",
    )

    immutability = normalize_immutability_config(config.get("immutability"))
    mode = immutability["mode"]
    retention_days = immutability["retention_days"]
    common._ensure(
        mode in IMMUTABILITY_MODES,
        422,
        "invalid_repository",
        "S3 immutability mode must be one of: " + ", ".join(IMMUTABILITY_MODES),
        immutability_mode=mode,
    )
    if mode == "none":
        common._ensure(
            retention_days == 0,
            422,
            "invalid_repository",
            "S3 immutability retention period requires an immutability mode of governance or compliance",
        )
    else:
        common._ensure(
            retention_days >= 1,
            422,
            "invalid_repository",
            f"S3 immutability mode '{mode}' requires a retention period of at least 1 day",
        )
        common._ensure(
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


def _mounted_read_only(path: Path) -> bool:
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except OSError:
        return False


def read_only_note(path: Path, *, refused: OSError | None = None) -> str:
    if _mounted_read_only(path):
        cause = "is on a file system mounted read-only"
    elif not os.access(path, os.W_OK):
        permissions = _local_path_permissions(path)
        mode = f", mode {permissions['mode']} {permissions['owner']}:{permissions['group']}" if permissions else ""
        cause = f"cannot be written by the service account ({_service_account_name()}{mode})"
    elif refused is not None:
        cause = f"refuses the server's writes ({refused.strerror or refused})"
    else:
        cause = "was added read-only, as it refused the server's writes"
    return (
        f"Repository path {path} {cause}: its sessions can be rebuilt, restored and browsed, but nothing can be "
        "written into it (no backups, no manifests for older sessions, no repository marker)"
    )


def _narrow_command(path: Path, *, group_write: bool = False) -> str:
    chmod = f"chmod {'g=rwx' if group_write else 'g=rx'},o= {path}"
    try:
        info = path.stat()
    except OSError:
        return chmod
    if info.st_uid == os.geteuid() or info.st_gid in {os.getegid(), *os.getgroups()}:
        return chmod
    try:
        import grp

        group = grp.getgrgid(os.getegid()).gr_name
    except (ImportError, KeyError):
        group = str(os.getegid())
    return f"chgrp {group} {path} && {chmod}"


def read_only_mode_problem(path: Path, permissions: dict[str, Any] | None, *, group_write: bool = False) -> str | None:
    if (
        not permissions
        or permissions["world_writable"]
        or not _reader_refuses_folder_mode(int(permissions["mode"], 8), group_write=group_write)
        or _share_folder_mode_problem(path) is not None
    ):
        return None
    narrow = _narrow_command(path, group_write=group_write)
    if _mounted_read_only(path):
        cause = "it is on a file system mounted read-only, where the server cannot narrow it"
        step = (
            f"Narrow it while its file system can be written ({narrow}), then mount it read-only again and add it, or "
            "copy the repository into a folder the server can write and add the copy"
        )
    else:
        cause = f"the service account ({_service_account_name()}) cannot write into it, so the server does not narrow it"
        step = f"Narrow it: {narrow}"
    return (
        f"Repository path {path} has mode {permissions['mode']} {permissions['owner']}:{permissions['group']}, which "
        f"abr-vmdk-tool refuses, so any sessions it holds cannot be listed or rebuilt, and {cause}. {step}"
    )


def _local_repository_permission_warnings(
    path: Path, permissions: dict[str, Any] | None, *, group_write: bool = False, read_only: bool = False
) -> list[str]:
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
    unreadable = read_only_mode_problem(path, permissions, group_write=group_write) if read_only else None
    if unreadable:
        warnings.append(f"{unreadable}.")
    elif (
        not permissions["world_writable"]
        and _reader_refuses_folder_mode(int(permissions["mode"], 8), group_write=group_write)
        and _share_folder_mode_problem(path) is None
    ):
        warnings.append(
            f"Repository path {path} has mode {permissions['mode']} {permissions['owner']}:{permissions['group']}, which "
            "abr-vmdk-tool refuses, so configuration backups, rescan and rebuild of this repository fail. "
            f"{_tighten_mode_hint(path)}"
        )
    if permissions["readable"] and read_only:
        if not unreadable:
            warnings.append(f"{read_only_note(path)}.")
    elif not permissions["readable"] or not permissions["writable"]:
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


def _reader_refuses_folder_mode(mode: int, *, group_write: bool = False) -> bool:
    """Whether abr-vmdk-tool refuses a folder of this mode; group_write is a folder it is told the group may write into."""
    return bool(mode & 0o777 & ~(BACKUP_READER_FOLDER_MODE | (stat.S_IWGRP if group_write else 0)))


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


def list_repository_records() -> list[dict[str, Any]]:
    use = point_records.catalog_use_by_repository()
    jobs = job_records.normalized_job_records()
    folders = [(record, start_folder_reading(record)) for record in catalog_records(REPOSITORIES)]
    items = [normalize_repository_record(record, use=use, jobs=jobs, folder=folder) for record, folder in folders]
    items.sort(key=lambda entry: (str(entry.get("name") or "").lower(), str(entry.get("id") or "")))
    return items


def resolve_repository(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    return normalize_repository_record(common.resolve_selector(catalog_records(REPOSITORIES), name=name, record_id=record_id, label="Repository"))


def selected_repositories(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The repositories a job request names with repo, repos, repo_id or repo_ids, each once; None when it names none."""
    names = payload.get("repos") if payload.get("repos") is not None else payload.get("repo")
    ids = payload.get("repo_ids") if payload.get("repo_ids") is not None else payload.get("repo_id")
    if names is None and ids is None:
        return None
    chosen: list[dict[str, Any]] = []
    for value in [names] if isinstance(names, str) else names or []:
        if str(value or "").strip():
            chosen.append(resolve_repository(name=str(value).strip()))
    for value in [ids] if isinstance(ids, str) else ids or []:
        if str(value or "").strip():
            chosen.append(resolve_repository(record_id=str(value).strip()))
    unique: dict[str, dict[str, Any]] = {}
    for repository in chosen:
        unique.setdefault(str(repository["id"]), repository)
    return list(unique.values())


def stored_repository(name: str | None = None, record_id: str | None = None) -> dict[str, Any]:
    """A repository as the catalog stores it, with the credentials the disk tool needs, which the normalized record
    leaves out."""
    return dict(common.resolve_selector(catalog_records(REPOSITORIES), name=name, record_id=record_id, label="Repository"))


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


def item_is_managed_mount(item: dict[str, Any]) -> bool:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return str(item.get("type") or "").lower() == "smb" and bool(metadata.get("managed_mount"))
