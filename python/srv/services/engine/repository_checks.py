# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import logging
import os
import socket
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import BACKUPS, catalog_records
from python.srv.core.storage_tool import (
    added_read_only,
    extract_s3_config,
    group_may_write,
    immutability_is_enabled,
    is_file_repository,
    keeps_group_write,
    normalize_immutability_config,
)
from python.srv.core.utils import utc_now
from python.srv.services import repository_disk, session_lock
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    chain_verify,
    common,
    object_lock,
    point_records,
    repository_records,
    s3_probes,
)
from python.srv.services.engine.constants import BACKUP_READER_FOLDER_MODE
from python.srv.services.engine.repository_records import NFS_PATTERN, SMB_PATTERN
from python.srv.services.share_mount import (
    SMB_FILESYSTEMS,
    mount_holding,
    read_mounts,
    share_mount_check,
)

LOGGER = logging.getLogger(__name__)
WRITE_REFUSED = {errno.EACCES, errno.EPERM, errno.EROFS}


def narrow_repository_folder(repository: dict[str, Any]) -> str | None:
    """Take from a repository's folder what abr-vmdk-tool refuses it for: write for the group and anything for others.

    A folder on an SMB mount takes its mode from the mount, and a world-writable one is refused or warned of with its own
    reason, so both are left alone, as is a folder this server may not change.
    A folder an admin shares over SMB by hand keeps the group's write, which the hosts may need.
    Returns what to tell the admin when the folder was changed."""
    value = str(repository.get("path") or "").strip()
    if not value or not is_file_repository(repository):
        return None
    path = Path(value)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if not path.is_dir() or mode & stat.S_IWOTH or not repository_records._reader_refuses_folder_mode(mode):
            return None
        if not os.access(path, os.R_OK | os.W_OK):
            return None
        mount = mount_holding(path.resolve(), read_mounts())
        if mount is not None and mount.fstype in SMB_FILESYSTEMS:
            return None
        excess = 0o777 & ~BACKUP_READER_FOLDER_MODE
        if keeps_group_write(repository):
            excess &= stat.S_IRWXO
        narrowed = mode & ~excess
        if narrowed == mode:
            return None
        os.chmod(path, narrowed)
    except OSError as exc:
        LOGGER.warning("The mode of %s could not be changed: %s", path, exc)
        return None
    rule = (
        "others have no access to it"
        if keeps_group_write(repository)
        else "the group may not write into it and others have no access to it"
    )
    note = (
        f"Repository path {path} had mode {mode:04o} and has {narrowed:04o} now: "
        f"abr-vmdk-tool opens a folder only when {rule}"
    )
    LOGGER.info("%s", note)
    return note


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
        if repository_records._reader_refuses_folder_mode(mode):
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


BACKUP_FILE_ENDINGS = (".abri", ".abrd", ".abrm")


def _holds_backup_files(path: Path, *, depth: int = 4, budget: int = 5000) -> bool:
    for folder, folders, names in os.walk(path):
        if ".abr-catalog" in folders or any(name.endswith(BACKUP_FILE_ENDINGS) for name in names):
            return True
        budget -= len(folders) + len(names)
        if budget <= 0:
            return False
        if len(Path(folder).relative_to(path).parts) + 1 >= depth:
            folders.clear()
    return False


def unreadable_read_only_folder(repository: dict[str, Any]) -> str | None:
    if bool((repository.get("metadata") or {}).get("managed_mount")):
        return None
    path = Path(str(repository.get("path") or ""))
    if not _holds_backup_files(path):
        return None
    return repository_records.read_only_mode_problem(
        path, repository_records._local_path_permissions(path), group_write=group_may_write(repository)
    )


def _reject_insecure_local_repository_path(path: Path, *, mounted_by_server: bool = False) -> None:
    share_problem = None if mounted_by_server else repository_records._share_folder_mode_problem(path)
    if share_problem:
        raise api_error(422, "repository_folder_mode", share_problem, path=str(path))
    permissions = repository_records._local_path_permissions(path)
    if permissions is None or not permissions["world_writable"]:
        return
    raise api_error(
        422,
        "insecure_repository_path",
        f"{repository_records._world_writable_repository_message(path, permissions)} {repository_records._tighten_mode_hint(path)}",
        path=str(path),
        mode=permissions["mode"],
        owner=permissions["owner"],
        group=permissions["group"],
    )


def _refuse_server_state_folder(path: Path) -> None:
    found = repository_records.server_state_folder(path)
    if found is None:
        return
    reason, folder = found
    raise api_error(
        422,
        "repository_path_in_server_state",
        f"{reason}; a repository is never placed there. Choose a folder of its own, which may lie inside it",
        path=str(path),
        state_folder=str(folder),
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
    common._ensure(
        bool(str(server or "").strip()) and bool(str(share or "").strip()),
        422,
        "invalid_repository",
        "smb repositories require server and share, or address \\\\server\\share",
    )
    account = str(username or "").strip()
    previous = str(previous_username or "").strip()
    given = bool(str(password or ""))
    common._ensure(
        bool(account) or not given,
        422,
        "invalid_repository",
        "An SMB repository's password needs the account it belongs to: give username with password, or leave both "
        "out for a share mounted by hand that only vSphere jobs use (Hyper-V and Proxmox VE jobs need an account)",
    )
    keeps_stored = bool(previous) and account == previous and bool(str(stored_password or ""))
    common._ensure(
        not account or given or keeps_stored,
        422,
        "invalid_repository",
        f"The account {account} needs its own password: give password with username; the password of "
        f"{previous} is not used for another account"
        if previous and account != previous
        else "An SMB repository's account needs password with username",
    )


def _ensure_appliance_folder(repo_type: str, path: str) -> None:
    """A file repository's path is a folder of this appliance; for an SMB one,
    where the appliance mounts the share, never the share itself."""
    common._ensure(bool(path), 422, "invalid_repository", f"{repo_type} repositories require path")
    common._ensure(
        repo_type != "smb" or not SMB_PATTERN.fullmatch(path.replace("\\", "/")),
        422,
        "invalid_repository",
        "An SMB repository's path is the folder this appliance mounts the share at; "
        "give the share itself as address, or as server and share",
        path=path,
    )


def _ensure_mountable_share(server: str | None, share: str | None, username: str | None, password: str | None) -> None:
    common._ensure(
        bool(server) and bool(share),
        422,
        "invalid_repository",
        "smb repositories require address \\\\server\\share, or server and share",
    )
    common._ensure(
        bool(username) and bool(password),
        422,
        "invalid_repository",
        "A share this server mounts needs username and password: its traffic is encrypted, which needs an account. "
        "Give path for a share mounted by hand",
    )


def _repository_storage_location_mismatch(repository: dict[str, Any]) -> str | None:
    repository_id = str(repository.get("id") or "")
    current_root_raw = str(repository.get("path") or "").strip()
    if not current_root_raw:
        return None
    current_root = Path(current_root_raw).resolve()
    mismatched: set[str] = set()
    for point in point_records._repository_latest_points(repository_id):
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


def _write_probe(path: Path) -> OSError | None:
    try:
        with NamedTemporaryFile(dir=path, prefix=".abr-probe-", delete=True) as handle:
            handle.write(b"abr probe\n")
            handle.flush()
    except OSError as exc:
        return exc
    return None


def _verify_local_repository(
    repository: dict[str, Any],
    *,
    whole_chains: bool = False,
    check_backups: bool = True,
    samba: bool = False,
    read_only_ok: bool = False,
) -> dict[str, Any]:
    path = Path(str(repository.get("path") or ""))
    checks: list[dict[str, Any]] = []
    exists, is_dir, access_error = _stat_operator_path(path)
    if access_error is not None:
        return {"status": "error", "checks": [{"name": "exists", "status": "failed"}], "message": f"Path is not accessible: {path} ({access_error})"}
    # A new or edited repository takes its folder as it is; one in use has to be on its disk
    missing_disk = repository_disk.missing_disk_message(repository) if check_backups else None
    if not exists:
        message = missing_disk or f"Path does not exist: {path}"
        return {"status": "error", "checks": [{"name": "exists", "status": "failed"}], "message": message}
    checks.append({"name": "exists", "status": "ok"})
    if not is_dir:
        return {"status": "error", "checks": [*checks, {"name": "is_directory", "status": "failed"}], "message": f"Path is not a directory: {path}"}
    checks.append({"name": "is_directory", "status": "ok"})
    if missing_disk:
        return {"status": "error", "checks": [*checks, {"name": "disk_mounted", "status": "failed"}], "message": missing_disk}
    readable = os.access(path, os.R_OK)
    writable = os.access(path, os.W_OK)
    probe_error = _write_probe(path) if readable and writable else None
    refused = probe_error is not None and probe_error.errno in WRITE_REFUSED
    read_only = read_only_ok and readable and (not writable or refused)
    permissions = repository_records._local_path_permissions(path)
    mounted_by_server = bool((repository.get("metadata") or {}).get("managed_mount"))
    unreadable = (
        repository_records.read_only_mode_problem(path, permissions, group_write=group_may_write(repository))
        if read_only and not mounted_by_server
        else None
    )
    checks.append({"name": "readable", "status": "ok" if readable else "failed"})
    checks.append(
        {"name": "writable", "status": "warning" if read_only else "ok" if writable else "failed"}
        | (
            {"message": repository_records.read_only_note(path, refused=probe_error if refused else None)}
            if read_only and not unreadable
            else {}
        )
    )
    if not readable or not (writable or read_only):
        return {"status": "error", "checks": checks, "message": f"Path is not readable and writable: {path}"}
    permission_warnings = repository_records._local_repository_permission_warnings(
        path, permissions, group_write=group_may_write(repository), read_only=read_only
    )
    mode_problem = (None if mounted_by_server else repository_records._share_folder_mode_problem(path)) or _backup_folder_mode_problem(repository, path)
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
    if read_only:
        checks.append({"name": "filesystem_probe", "status": "skipped", "message": "Nothing can be written into the location"})
    elif probe_error is not None:
        checks.append({"name": "filesystem_probe", "status": "failed", "message": str(probe_error)})
        return {"status": "error", "checks": checks, "message": f"Filesystem probe failed: {probe_error}"}
    else:
        checks.append({"name": "filesystem_probe", "status": "ok"})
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

    manifests: dict[str, Any] = {}
    if check_backups:
        backup_health = chain_verify._verify_repository_backup_health(str(repository.get("id") or ""), whole_chains=whole_chains)
        manifests = chain_verify._manifest_outcomes(backup_health)
        failure, manifest_warning = _backup_checks(checks, backup_health)
        if failure and not mode_problem:
            return {"status": "error", "checks": checks, "message": failure, **manifests}
        if manifest_warning:
            permission_warnings = [*permission_warnings, manifest_warning]

    if mode_problem:
        return {"status": "error", "checks": checks, "message": mode_problem, **manifests}
    message = "Repository is available"
    if permission_warnings:
        message = f"{message}. Warning: {' '.join(permission_warnings)}"
    return {"status": "success", "checks": checks, "message": message, **manifests, **({"read_only": True} if read_only else {})}


def _verify_remote_repository(repository: dict[str, Any]) -> dict[str, Any]:
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    server = str(metadata.get("server") or "").strip()
    share = str(metadata.get("share") or "").strip()
    checks = []
    path = str(repository.get("path") or "")
    if not NFS_PATTERN.fullmatch(path):
        return {"status": "error", "checks": [{"name": "format", "status": "failed"}], "message": "NFS repositories must use host:/export/path"}
    checks.append({"name": "format", "status": "ok"})
    common._ensure(bool(server and share), 422, "invalid_repository", "Remote repository metadata is incomplete", repository_id=repository.get("id"))
    try:
        socket.getaddrinfo(server, None)
        checks.append({"name": "dns", "status": "ok"})
    except OSError as exc:
        checks.append({"name": "dns", "status": "failed", "message": str(exc)})
        return {"status": "error", "checks": checks, "message": f"Unable to resolve repository host: {server}"}
    checks.append({"name": "block_consistency", "status": "skipped", "message": "Remote block consistency is not available in mock mode"})
    return {"status": "success", "checks": checks, "message": "Repository address and connectivity checks passed"}


def _verify_s3_repository(repository: dict[str, Any], *, whole_chains: bool = False) -> dict[str, Any]:
    config = extract_s3_config(repository)
    checks, error = s3_probes._s3_connectivity_checks(config)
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
        immutability_checks, immutability_error = object_lock._s3_immutability_checks(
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

    backup_health = chain_verify._verify_repository_backup_health(str(repository.get("id") or ""), whole_chains=whole_chains)
    failure, manifest_warning = _backup_checks(checks, backup_health)
    manifests = chain_verify._manifest_outcomes(backup_health)
    if failure:
        return {"status": "error", "checks": checks, "message": failure, **manifests}

    message = f"S3 repository is available; immutability: {object_lock._immutability_summary(immutability)}"
    return {
        "status": "success",
        "checks": checks,
        "message": f"{message}. Warning: {manifest_warning}" if manifest_warning else message,
        **manifests,
    }


def _backup_checks(checks: list[dict[str, Any]], backup_health: dict[str, Any]) -> tuple[str | None, str | None]:
    checks.append(
        {
            "name": "block_consistency",
            "status": backup_health["status"],
            "message": backup_health["message"],
            **({"errors": backup_health["errors"]} if backup_health["errors"] else {}),
        }
    )
    manifest_check = backup_health.get("manifest_check")
    if manifest_check:
        checks.append(manifest_check)
    if backup_health["status"] == "failed":
        return f"Backup integrity check failed: {backup_health['message']}", None
    if manifest_check and manifest_check["status"] == "failed":
        return f"Backup integrity check failed: {manifest_check['message']}", None
    return None, manifest_check["message"] if manifest_check and manifest_check["status"] == "warning" else None


def test_s3_connection(payload: dict[str, Any]) -> dict[str, Any]:
    """Real pre-create S3 connectivity test (repository creation's "Test
    connection"): validates the given S3 settings and probes them through the
    native storage tool exactly like `/repositories/{id}/verify` does, but
    without persisting a repository record — there isn't one yet."""
    config = repository_records._normalize_s3_configuration(payload)
    repository_records._validate_s3_configuration(config)
    checks, error = s3_probes._s3_connectivity_checks(config)
    if error is not None:
        return {"status": "error", "checks": checks, "message": error}
    return {"status": "success", "checks": checks, "message": "S3 connection succeeded"}


def test_smb_connection(payload: dict[str, Any]) -> dict[str, Any]:
    path = str(payload.get("path") or "").strip()
    address = str(payload.get("address") or "").strip()
    server = str(payload.get("server") or "").strip()
    share = str(payload.get("share") or "").strip()
    if address and (not server or not share):
        parsed_server, parsed_share = repository_records._split_repository_address("smb", address)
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
        read_only_ok = added_read_only(repository)
        return _with_session_lock_check(
            _verify_local_repository(repository, whole_chains=True, samba=True, read_only_ok=read_only_ok), repository
        )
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
    record: dict[str, Any], *, create_bucket: bool = False, read_only_ok: bool = False
) -> dict[str, Any] | None:
    repo_type = str(record.get("type") or "")
    if is_file_repository(record):
        checked = _verify_local_repository(record, check_backups=False, read_only_ok=read_only_ok)
        return _with_session_lock_check(_with_share_account(checked, record), record)
    if repo_type != "s3":
        return None
    config = extract_s3_config(record)
    if immutability_is_enabled(normalize_immutability_config(config.get("immutability"))):
        checks, error = s3_probes._s3_format_checks(config)
        if error is not None:
            return {"status": "error", "checks": checks, "message": error}
        return {"status": "success", "checks": checks, "message": "S3 endpoint is reachable"}
    checks, error = s3_probes._s3_connectivity_checks(config, create_bucket=create_bucket)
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
    if result.get("status") != "success" or result.get("read_only"):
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
    record: dict[str, Any], *, create_bucket: bool = False, read_only_ok: bool = False
) -> dict[str, Any] | None:
    _assert_bucket_creation_is_sensible(record, create_bucket=create_bucket)
    result = _repository_registration_checks(record, create_bucket=create_bucket, read_only_ok=read_only_ok)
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
    summary = _verification_summary(result)
    if result.get("read_only"):
        summary.update(read_only=True, checks=result.get("checks") or [])
    return summary
