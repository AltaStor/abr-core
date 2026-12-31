# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    REPOSITORIES,
    catalog_entries,
    catalog_records,
    delete_repository,
    persist_repository,
    refuse_unstorable_repository_secrets,
)
from python.srv.core.storage_tool import (
    added_read_only,
    extract_s3_config,
    immutability_is_enabled,
    is_abr_repository,
    is_file_repository,
    normalize_immutability_config,
)
from python.srv.core.utils import utc_now
from python.srv.services import deleted_backups, repository_catalog, repository_disk, session_lock
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.backup_copy import ensure_repository_not_used_by_copies
from python.srv.services.engine import (
    chain_import,
    chain_retention,
    common,
    object_lock,
    point_records,
    point_storage,
    repository_checks,
    repository_records,
    s3_probes,
    session_records,
)
from python.srv.services.engine.constants import NFS_UNSUPPORTED, REPO_TYPES
from python.srv.services.engine.repository_records import REPOSITORY_TEXT_FIELDS
from python.srv.services.share_mount import mount_if_managed

LOGGER = logging.getLogger(__name__)


def _refuse_local_repository_share(server: Any, share: Any) -> None:
    """Local repositories used to carry the SMB share their folder was
    exported as; that is an SMB repository now."""
    common._ensure(
        not str(server or "").strip() and not str(share or "").strip(),
        422,
        "invalid_repository",
        "A local repository has no SMB share: add the folder as an SMB repository "
        "(type smb, with path, server and share) for Hyper-V hosts to reach it",
    )


def _create_managed_smb_repository(
    payload: dict[str, Any], *, name: str, server: str | None, share: str | None, username: str | None, password: str | None
) -> dict[str, Any]:
    from python.srv.services import repository_mounts

    repository_checks._ensure_mountable_share(server, share, username, password)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    record_id = str(uuid4())
    repository_mounts.mount_arguments(record_id, str(server), str(share), str(username), str(password))
    probe = {"id": record_id, "name": name, "type": "smb", "metadata": {"server": server, "share": share, "username": username, "password": password}}
    session_lock.apply_host_account(common._json_clone(probe), payload)
    refuse_unstorable_repository_secrets(probe, None)
    repository_mounts.mount(probe)
    try:
        # The mount point is named by the repository ID, so a location with an ID of its own is mounted again under it
        contents = repository_catalog.look_before_adding(
            {**probe, "path": repository_mounts.mount_point(record_id)}, force=bool(payload.get("force"))
        )
        adopted = repository_catalog.adoptable_repository_id(contents[0]) if contents[0] else None
        if adopted:
            repository_mounts.unmount(probe)
            record_id = probe["id"] = adopted
            repository_mounts.mount(probe)
        return create_repository_record(
            {**payload, "path": repository_mounts.mount_point(record_id), "server": server, "share": share},
            metadata_flags={repository_mounts.MANAGED_MARK: True},
            record_id=record_id,
            contents=contents,
        )
    except BaseException:
        try:
            repository_mounts.unmount(probe)
        except ApiError:
            LOGGER.exception("The share mounted for repository %s could not be unmounted after its creation failed", name)
        raise


def create_repository_record(
    payload: dict[str, Any],
    *,
    metadata_flags: dict[str, Any] | None = None,
    record_id: str | None = None,
    contents: tuple[dict[str, Any] | None, list[str]] | None = None,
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
    common._ensure(bool(name.strip()), 422, "invalid_repository", "Repository name is required")
    common._ensure_ascii_name(name, field="Repository name", code="invalid_repository")
    common._validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    common._ensure_description_text(common._description_value(payload), field="Repository description", code="invalid_repository")
    common._ensure(repo_type != "nfs", 422, "invalid_repository", NFS_UNSUPPORTED, repo_type=repo_type)
    common._ensure(repo_type in REPO_TYPES, 422, "invalid_repository", "Repository type must be one of: local, smb, s3", repo_type=repo_type)
    s3_config: dict[str, Any] | None = None
    if repo_type == "smb" and address and (not server or not share):
        parsed_server, parsed_share = repository_records._split_repository_address(repo_type, address)
        server = server or parsed_server
        share = share or parsed_share
    elif repo_type == "local" and not path and address:
        path = address
    if repo_type == "smb" and not path and record_id is None and not (metadata_flags or {}).get("support_hyperv"):
        return _create_managed_smb_repository(payload, name=name, server=server, share=share, username=username, password=password)
    if is_file_repository({"type": repo_type}):
        repository_checks._ensure_appliance_folder(repo_type, path or "")
        local_path = Path(path)
        exists, is_dir, access_error = repository_checks._stat_operator_path(local_path)
        no_folder = [{"name": "exists", "status": "failed"}]
        if access_error is not None:
            message = f"Path is not accessible: {local_path} ({access_error})"
            raise api_error(422, "invalid_repository", message, path=path, checks=no_folder)
        common._ensure(exists, 422, "invalid_repository", f"Path does not exist: {local_path}", path=path, checks=no_folder)
        common._ensure(is_dir, 422, "invalid_repository", f"Path is not a directory: {local_path}", path=path)
        repository_checks._refuse_server_state_folder(local_path)
        repository_checks._reject_insecure_local_repository_path(local_path, mounted_by_server=bool((metadata_flags or {}).get("managed_mount")))
        if repo_type == "smb":
            repository_checks._ensure_smb_repository_share(server, share, username, password)
            password = password if username else None
        else:
            _refuse_local_repository_share(server, share)
    elif repo_type == "s3":
        s3_config = repository_records._normalize_s3_configuration(payload)
        if description and not s3_config.get("description"):
            s3_config["description"] = description
        repository_records._validate_s3_configuration(s3_config)
        path = repository_records._build_s3_repository_path(s3_config)
        description = str(s3_config.get("description") or "").strip() or None
    else:
        raw_address = address or path
        if raw_address and (not server or not share):
            parsed_server, parsed_share = repository_records._split_repository_address(repo_type, raw_address)
            server = server or parsed_server
            share = share or parsed_share
        common._ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        common._ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        path = repository_records._build_repository_path(repo_type, server, share)
    for existing in catalog_records(REPOSITORIES):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "repository_name_exists", "Repository name already exists", name=name)
    if repo_type == "s3":
        point_storage._refuse_overlapping_s3_repository(s3_config)
    else:
        conflict = point_storage._find_overlapping_repository(path, repository_type=repo_type)
        if conflict is not None:
            raise api_error(
                409,
                "repository_path_overlaps",
                "Repository path overlaps with an existing repository's storage root",
                conflicting_repository=conflict.get("name"),
                path=path,
            )
    narrowed = repository_checks.narrow_repository_folder({"type": repo_type, "path": path})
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
                **_mount_point_field(repo_type, path, metadata_flags),
            }
        ),
    }
    session_lock.apply_host_account(record, payload)
    create_bucket = bool(payload.get("create_bucket"))
    bucket_was_missing = (
        repo_type == "s3" and create_bucket and not s3_probes.s3_bucket_is_reachable(s3_config)
    )
    registration_check = repository_checks._assert_repository_is_usable(record, create_bucket=create_bucket, read_only_ok=True)
    read_only = bool((registration_check or {}).pop("read_only", False))
    read_only_checks = (registration_check or {}).pop("checks", None)
    if registration_check is not None:
        record["last_verify"] = registration_check
    if repo_type == "s3" and immutability_is_enabled(s3_config.get("immutability")):
        object_lock._assert_immutability_is_usable(s3_config)
    if contents is None:
        contents = repository_catalog.look_before_adding(record, force=bool(payload.get("force")))
    found, found_warnings = contents
    if read_only:
        holds_sessions = bool(found and found.get("sessions"))
        unreadable = None if holds_sessions else repository_checks.unreadable_read_only_folder(record)
        common._ensure(
            holds_sessions,
            422,
            "repository_validation_failed",
            unreadable
            or (
                f"Path is not readable and writable: {path}. A location that cannot be written is added only when it "
                "holds backup sessions, so that they can be rebuilt, restored and browsed"
            ),
            checks=[
                {"name": "writable", "status": "failed"}
                if check.get("name") == "writable"
                else {"name": "permissions", "status": "failed", "message": unreadable}
                if unreadable and check.get("name") == "permissions"
                else check
                for check in read_only_checks or []
            ],
        )
        record["metadata"]["read_only"] = True
    if found and record_id is None:
        # The location keeps the repository ID its sessions were written under
        record["id"] = repository_catalog.adoptable_repository_id(found) or record["id"]
    persist_repository(record)
    found_warnings = [*found_warnings, *([] if read_only else repository_catalog.mark_repository(record))]
    created = repository_records.normalize_repository_record(record)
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
        created["immutability_effect"] = object_lock._immutability_effect_report(
            str(record["id"]),
            previous={"mode": "none", "retention_days": 0},
            current=s3_config.get("immutability"),
        )
    return created


def _mount_point_field(repo_type: str, path: str | None, metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Where the disk of a repository is mounted, for the metadata of a repository in a folder of this server."""
    if not is_file_repository({"type": repo_type}) or (metadata or {}).get("managed_mount"):
        return {}
    return {repository_disk.MOUNT_POINT: repository_disk.mount_point_of(str(path))}


def _reject_storage_location_change_if_repository_has_backups(
    record_id: str, *, original_path: str, new_path: str
) -> None:
    if new_path == original_path:
        return
    repo_points = [point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
    if repo_points:
        raise api_error(
            409,
            "repository_has_backups",
            "Repository storage location cannot be changed while backup chains still reference it",
            restore_point_count=len(repo_points),
        )


def _refuse_while_sessions_write(repository: dict[str, Any], action: str) -> None:
    busy = [str(task.get("id") or "") for task in session_records.sessions_of_repository(str(repository.get("id") or ""))]
    common._ensure(
        not busy,
        409,
        "repository_in_use",
        f"Repository {repository.get('name')} cannot be {action} while {len(busy)} session(s) use it or wait to; try "
        "again when they have finished, or stop them with abr session stop",
        sessions=busy,
    )


def _ensure_disk_can_be_replaced(repository: dict[str, Any]) -> None:
    name, path = repository.get("name"), str(repository.get("path") or "")
    common._ensure(
        repository_disk.is_own_folder(repository),
        422,
        "invalid_repository",
        f"Repository {name} is not a folder on a disk of this server, so it has no disk to replace",
    )
    common._ensure(
        Path(path).is_dir(),
        422,
        "invalid_repository",
        f"The folder {path} of repository {name} does not exist. Mount the new disk and make the folder first",
        path=path,
    )


def _take_new_disk(repository: dict[str, Any]) -> list[str]:
    """Mark the new disk of a repository, and in the catalog the restore points that are not on it, so that no backup
    builds on them. Answers what to tell the admin."""
    warnings = [] if added_read_only(repository) else repository_catalog.mark_repository(repository)
    missing = chain_retention.reconcile_repository_points(repository)["marked_missing"]
    if missing:
        warnings.append(
            f"{missing} restore point(s) of repository {repository.get('name')} are not on this disk and are marked "
            "missing. The next backup of their VMs is a full one"
        )
    return warnings


def edit_repository_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = common.stored_record(REPOSITORIES, record_id, label="Repository")
    from python.srv.services import repository_mounts
    from python.srv.services.repository_shares import refuse_managed_share_edit

    refuse_managed_share_edit(record, payload)
    repository_mounts.refuse_path_edit(record, payload)
    original_path = str(record.get("path") or "")
    common._validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    common._ensure_description_text(common._description_value(payload), field="Repository description", code="invalid_repository")
    updated = common._json_clone(record)
    changed = False
    previous_immutability: dict[str, Any] | None = None
    next_immutability: dict[str, Any] | None = None
    next_s3_config: dict[str, Any] | None = None
    if "name" in payload and payload["name"] is not None:
        new_name = str(payload["name"])
        common._ensure(bool(new_name.strip()), 422, "invalid_repository", "Repository name must not be empty")
        common._ensure_ascii_name(new_name, field="Repository name", code="invalid_repository")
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
        repository_checks._ensure_appliance_folder(repo_type, str(updated.get("path") or "").strip())
        if local_path is not None and local_path != original_path:
            repository_checks._refuse_server_state_folder(Path(local_path))
            repository_checks._reject_insecure_local_repository_path(Path(local_path))
        if repo_type == "smb":
            if payload.get("address") is not None and payload.get("server") is None and payload.get("share") is None:
                metadata["server"], metadata["share"] = repository_records._split_repository_address(repo_type, str(payload["address"]))
                changed = True
            for field_name in ("server", "share"):
                if field_name in payload and payload[field_name] is not None:
                    metadata[field_name] = str(payload[field_name]).strip() or None
                    changed = True
            repository_checks._ensure_smb_repository_share(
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
        next_s3 = repository_records._normalize_s3_configuration(payload, existing=current_s3)
        repository_records._validate_s3_configuration(next_s3, previous=current_s3)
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
            "path_style": next_s3.get("path_style"),
            "verify_tls": next_s3.get("verify_tls"),
            "immutability": normalize_immutability_config(next_s3.get("immutability")),
            "description": description,
        }
        next_path = repository_records._build_s3_repository_path(next_s3)
        _reject_storage_location_change_if_repository_has_backups(
            record_id, original_path=original_path, new_path=next_path
        )
        if next_s3.get("bucket") != current_s3.get("bucket"):
            _refuse_while_sessions_write(record, "moved to another bucket")
        if point_storage._s3_storage_key(next_s3) != point_storage._s3_storage_key(current_s3):
            point_storage._refuse_overlapping_s3_repository(next_s3, exclude_id=record_id)
        comparable_metadata = dict(metadata)
        if isinstance(comparable_metadata.get("s3"), dict):
            comparable_s3 = dict(comparable_metadata["s3"])
            comparable_s3["immutability"] = normalize_immutability_config(comparable_s3.get("immutability"))
            comparable_metadata["s3"] = comparable_s3
        if next_path != updated.get("path") or next_metadata != comparable_metadata or repository_records._s3_edit_given(payload):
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
            metadata["server"], metadata["share"] = repository_records._split_repository_address(repo_type, parsed_address)
            changed = True
        if "server" in payload and payload["server"] is not None:
            metadata["server"] = str(payload["server"]).strip()
            changed = True
        if "share" in payload and payload["share"] is not None:
            metadata["share"] = str(payload["share"]).strip()
            changed = True
        server = str(metadata.get("server") or "").strip()
        share = str(metadata.get("share") or "").strip()
        common._ensure(bool(server), 422, "invalid_repository", f"{repo_type} repositories require server")
        common._ensure(bool(share), 422, "invalid_repository", f"{repo_type} repositories require share")
        updated["path"] = repository_records._build_repository_path(repo_type, server, share)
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
    new_disk = bool(payload.get("new_disk"))
    if new_disk:
        _ensure_disk_can_be_replaced(updated)
        changed = True
    if repo_type != "s3":
        metadata["address"] = updated.get("path")
        new_path = str(updated.get("path") or "")
        if new_disk or new_path != original_path:
            metadata.update(_mount_point_field(repo_type, new_path, metadata))
        updated["metadata"] = metadata

        if new_path != original_path:
            _reject_storage_location_change_if_repository_has_backups(
                record_id, original_path=original_path, new_path=new_path
            )
            _refuse_while_sessions_write(record, "moved to another folder")
            conflict = point_storage._find_overlapping_repository(new_path, repository_type=repo_type, exclude_id=record_id)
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
    common._ensure(changed, 422, "invalid_repository", "repo edit requires at least one editable option")
    refuse_unstorable_repository_secrets(updated, record)
    repository_mounts.apply_change(record, updated)
    try:
        moved = new_disk or str(updated.get("path") or "") != original_path
        narrowed = repository_checks.narrow_repository_folder(updated) if moved else None
        registration_check = None
        if new_disk or (
            repository_checks._repository_connection_identity(updated) != repository_checks._repository_connection_identity(record)
        ):
            registration_check = repository_checks._assert_repository_is_usable(
                updated, create_bucket=bool(payload.get("create_bucket")), read_only_ok=added_read_only(record)
            )
            if registration_check is not None:
                registration_check.pop("checks", None)
                if added_read_only(record) and not registration_check.pop("read_only", False):
                    updated["metadata"] = {**(updated.get("metadata") or {}), "read_only": False}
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
                object_lock._assert_immutability_is_usable(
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
    taken = _take_new_disk(updated) if new_disk else []
    edited = repository_records.normalize_repository_record(updated)
    edited["warnings"] = [
        *([narrowed] if narrowed else []),
        *edited.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
        *taken,
    ]
    if next_immutability is not None:
        edited["immutability_effect"] = object_lock._immutability_effect_report(
            record_id, previous=previous_immutability or {}, current=next_immutability
        )
    return edited


def verify_repository(record_id: str) -> dict[str, Any]:
    repository = common.stored_record(REPOSITORIES, record_id, label="Repository")
    failure = mount_if_managed(repository)
    narrowed = None
    if failure:
        result = {"status": "error", "checks": [{"name": "mounted", "status": "failed"}], "message": failure}
    else:
        narrowed = repository_checks.narrow_repository_folder(repository)
        result = repository_checks._repository_verification_result(repository)
    stored = common._json_clone(repository)
    # A disk that is not mounted is found at every look at the repository, so this verdict is not kept: it would
    # outlast the mount
    if not failure and repository_disk.missing_disk_message(repository) is None:
        stored["last_verify"] = repository_checks._verification_summary(result)
    if result.get("lock_sids"):
        stored["metadata"] = {**(stored.get("metadata") or {}), "lock_sids": result.pop("lock_sids")}
    read_only = bool(result.pop("read_only", False))
    writable_again = added_read_only(stored) and not read_only and result.get("status") == "success"
    if writable_again:
        stored["metadata"] = {**(stored.get("metadata") or {}), "read_only": False}
    persist_repository(stored)
    if result.get("status") == "success":
        repository_disk.remember_mount(stored)
    payload = repository_records.normalize_repository_record(stored)
    payload.update(result)
    if narrowed:
        payload["warnings"] = [narrowed, *(payload.get("warnings") or [])]
    if writable_again:
        payload["warnings"] = [
            *(payload.get("warnings") or []),
            f"{stored.get('path')} can be written again, so the repository takes backups again",
        ]
    if not failure and not read_only and result.get("status") != "error" and is_abr_repository(stored):
        problem = repository_catalog.ensure_marker(stored)
        if problem:
            payload["warnings"] = [*(payload.get("warnings") or []), f"The repository marker could not be written: {problem}"]
        shared = repository_catalog.shared_with_other_servers(stored)
        if shared:
            payload["warnings"] = [*(payload.get("warnings") or []), *shared]
    return payload


def rescan_repository(record_id: str) -> dict[str, Any]:
    repository = common.stored_record(REPOSITORIES, record_id, label="Repository")
    point_storage._ensure_share_mounted(repository)
    narrowed = repository_checks.narrow_repository_folder(repository)
    warnings = [narrowed] if narrowed else []
    reconciled = chain_retention.reconcile_repository_points(repository)
    updated = common._json_clone(repository)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["last_scan_at"] = utc_now()
    metadata["catalog"] = repository_records.repository_catalog_summary(record_id)
    updated["metadata"] = metadata
    updated["updated_at"] = metadata["last_scan_at"]
    persist_repository(updated)
    payload = repository_records.normalize_repository_record(updated)
    result = {
        "id": payload["id"],
        "name": payload["name"],
        "status": payload["status"],
        "last_scan_at": payload["last_scan_at"],
        "catalog": payload["catalog"],
        "restore_points": reconciled,
    }
    try:
        unknown = chain_import.sessions_not_in_catalog(repository)
    except ApiError as exc:
        LOGGER.warning("Could not list the sessions of repository %s: %s", repository.get("name"), exc.message)
        warnings.append(f"Backup sessions the catalog does not know were not counted. {exc.message}")
        unknown = []
    if unknown:
        _, where = chain_import._import_location(repository, "")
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
    repository = common.stored_record(REPOSITORIES, record_id, label="Repository")
    linked_jobs = repository_records._jobs_referencing_repository_id(record_id)
    if linked_jobs:
        raise api_error(409, "repository_in_use", "Repository cannot be removed while jobs still reference it", jobs=linked_jobs)
    ensure_repository_not_used_by_copies(repository)
    _refuse_while_sessions_write(repository, "removed")
    repo_points = [point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == record_id]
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
