# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import importlib
import logging
import sys
import threading
import types
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
    catalog_entries,
    catalog_records,
    delete_repository,
    persist_repository,
    persist_task,
    refuse_unstorable_repository_secrets,
)
from python.srv.core.storage_tool import (
    extract_s3_config,
    immutability_is_enabled,
    is_abr_repository,
    is_file_repository,
    normalize_immutability_config,
)
from python.srv.core.utils import utc_now
from python.srv.services import repository_catalog
from python.srv.plugins.pve.pve import vm_name_problem
from python.srv.services.backup_copy import (
    ensure_repository_not_used_by_copies,
)
from python.srv.services.backup_mode import (
    restore_point_copied_at,
    restore_point_taken_at,
)
from python.srv.services import deleted_backups, session_lock
from python.srv.services.share_mount import (
    mount_if_managed,
)
from python.srv.plugins.vcenter import disk_transport
from python.srv.services.engine import (
    backup_tree,
    chain_deletion,
    chain_import,
    chain_retention,
    common,
    encryption_keys,
    inventory_records,
    job_records,
    object_lock,
    point_records,
    point_storage,
    repository_checks,
    repository_records,
    s3_probes,
    session_records,
    vm_platforms,
)
from python.srv.services.engine.chain_deletion import _ACTIVE_SESSION_STATES
from python.srv.services.engine.common import MAX_NAME_LENGTH
from python.srv.services.engine.constants import POINT_CHAIN_BROKEN, POINT_CORRUPT, POINT_DELETING, REPO_TYPES
from python.srv.services.engine.repository_records import REPOSITORY_TEXT_FIELDS

from .api_errors import ApiError, api_error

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
    common._ensure(bool(name.strip()), 422, "invalid_repository", "Repository name is required")
    common._ensure_ascii_name(name, field="Repository name", code="invalid_repository")
    common._validate_text_fields(payload, REPOSITORY_TEXT_FIELDS, code="invalid_repository")
    common._ensure_description_text(common._description_value(payload), field="Repository description", code="invalid_repository")
    common._ensure(repo_type in REPO_TYPES, 422, "invalid_repository", "Repository type must be one of: local, nfs, smb, s3", repo_type=repo_type)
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
        if access_error is not None:
            raise api_error(422, "invalid_repository", f"Path is not accessible: {local_path} ({access_error})", path=path)
        common._ensure(exists, 422, "invalid_repository", f"Path does not exist: {local_path}", path=path)
        common._ensure(is_dir, 422, "invalid_repository", f"Path is not a directory: {local_path}", path=path)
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
        conflict = point_storage._find_overlapping_repository(path)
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
        repo_type == "s3" and create_bucket and not s3_probes.s3_bucket_is_reachable(s3_config)
    )
    registration_check = repository_checks._assert_repository_is_usable(record, create_bucket=create_bucket)
    if registration_check is not None:
        record["last_verify"] = registration_check
    if repo_type == "s3" and immutability_is_enabled(s3_config.get("immutability")):
        object_lock._assert_immutability_is_usable(s3_config)
    found, found_warnings = repository_catalog.look_before_adding(record, force=bool(payload.get("force")))
    if found and record_id is None:
        # The location keeps the repository ID its sessions were written under
        record["id"] = repository_catalog.adoptable_repository_id(found) or record["id"]
    persist_repository(record)
    found_warnings = [*found_warnings, *repository_catalog.mark_repository(record)]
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


def edit_repository_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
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
            "profile": next_s3.get("profile"),
            "path_style": next_s3.get("path_style"),
            "verify_tls": next_s3.get("verify_tls"),
            "immutability": normalize_immutability_config(next_s3.get("immutability")),
            "description": description,
        }
        next_path = repository_records._build_s3_repository_path(next_s3)
        _reject_storage_location_change_if_repository_has_backups(
            record_id, original_path=original_path, new_path=next_path
        )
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
    if repo_type != "s3":
        metadata["address"] = updated.get("path")
        updated["metadata"] = metadata
        new_path = str(updated.get("path") or "")

        if new_path != original_path:
            _reject_storage_location_change_if_repository_has_backups(
                record_id, original_path=original_path, new_path=new_path
            )
            conflict = point_storage._find_overlapping_repository(new_path, exclude_id=record_id)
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
        narrowed = repository_checks.narrow_repository_folder(updated) if str(updated.get("path") or "") != original_path else None
        registration_check = None
        if repository_checks._repository_connection_identity(updated) != repository_checks._repository_connection_identity(record):
            registration_check = repository_checks._assert_repository_is_usable(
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
    edited = repository_records.normalize_repository_record(updated)
    edited["warnings"] = [
        *([narrowed] if narrowed else []),
        *edited.get("warnings", []),
        *((registration_check or {}).get("warnings") or []),
    ]
    if next_immutability is not None:
        edited["immutability_effect"] = object_lock._immutability_effect_report(
            record_id, previous=previous_immutability or {}, current=next_immutability
        )
    return edited


def verify_repository(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    failure = mount_if_managed(repository)
    narrowed = None
    if failure:
        result = {"status": "error", "checks": [{"name": "mounted", "status": "failed"}], "message": failure}
    else:
        narrowed = repository_checks.narrow_repository_folder(repository)
        result = repository_checks._repository_verification_result(repository)
    stored = common._json_clone(repository)
    stored["last_verify"] = repository_checks._verification_summary(result)
    if result.get("lock_sids"):
        stored["metadata"] = {**(stored.get("metadata") or {}), "lock_sids": result.pop("lock_sids")}
    persist_repository(stored)
    payload = repository_records.normalize_repository_record(stored)
    payload.update(result)
    if narrowed:
        payload["warnings"] = [narrowed, *(payload.get("warnings") or [])]
    if not failure and result.get("status") != "error" and is_abr_repository(stored):
        problem = repository_catalog.ensure_marker(stored)
        if problem:
            payload["warnings"] = [*(payload.get("warnings") or []), f"The repository marker could not be written: {problem}"]
    return payload


def rescan_repository(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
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
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    linked_jobs = repository_records._jobs_referencing_repository_id(record_id)
    if linked_jobs:
        raise api_error(409, "repository_in_use", "Repository cannot be removed while jobs still reference it", jobs=linked_jobs)
    ensure_repository_not_used_by_copies(repository)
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


def list_restore_points(
    *, vm: str | None = None, backup_id: str | None = None, inventory: str | None = None, job: str | None = None
) -> list[dict[str, Any]]:
    vm_selector = str(vm or "").strip()
    backup_selector = str(backup_id or "").strip()
    inventory_selector = str(inventory or "").strip()
    job_selector = str(job or "").strip()
    points = point_records.normalized_backup_points()
    if job_selector:
        points = [
            point
            for point in points
            if str(point.get("job_id") or "") == job_selector
            or str(point.get("job_name") or "").lower() == job_selector.lower()
        ]
    if vm_selector:
        points = [point for point in points if point_records._restore_point_matches_vm(point, vm_selector)]
    if backup_selector:
        points = [point for point in points if point_records._restore_point_matches_backup(point, backup_selector)]
    if inventory_selector:
        points = [point for point in points if point_records._restore_point_matches_inventory(point, inventory_selector)]
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [point_records.restore_point_to_dto(point) for point in points]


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
    if vm_platforms._point_inventory_type(point) != "vsphere":
        return f"Keeping the MAC addresses is not supported for {vm_platforms._point_platform_label(point)} restore points yet"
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
    artifact_disks = point_records._restore_point_artifact(point).get("disks") if isinstance(point_records._restore_point_artifact(point).get("disks"), list) else []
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
        datastore_name, folder_name, _filename = vm_platforms._parse_datastore_path_parts(effective_path)
        if original_datastore is None and datastore_name:
            original_datastore = datastore_name
        if original_folder is None and folder_name:
            original_folder = folder_name
        disks.append(
            {
                "id": _source_disk_id(vm_id, index, disk_entry, discovered),
                "label": str(disk_entry.get("disk_label") or (discovered or {}).get("name") or f"Hard disk {index}"),
                "capacity_bytes": vm_platforms._capacity_bytes_from_disk_entry(disk_entry) or vm_platforms._capacity_bytes_from_disk_entry(discovered_payload),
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
        "cpu_count": common._safe_int(manifest_vm_config.get("num_cpu")) or common._safe_int(vm_payload.get("num_cpu")) or common._safe_int(vm_payload.get("vcpus")),
        "cores_per_socket": common._safe_int(manifest_vm_config.get("cores_per_socket")),
        "tpm_enabled": manifest_vm_config.get("tpm_enabled") if isinstance(manifest_vm_config.get("tpm_enabled"), bool) else None,
        "memory_mb": common._safe_int(manifest_vm_config.get("memory_mb")) or common._safe_int(vm_payload.get("memory_mb")),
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
                    entry["capacity_bytes"] = common._safe_int(capacity.get("capacity_bytes"))
                if capacity.get("free_bytes") is not None:
                    # A shared datastore's free space can drift slightly between
                    # hosts' cached views of it — take the most recently seen
                    # host's figure rather than freezing on the first.
                    entry["free_bytes"] = common._safe_int(capacity.get("free_bytes"))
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
    for resource in inventory_records._resolve_inventory_vm_records(inventory_id):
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
    point = point_records._resolve_restore_source_point({"point_id": restore_point_id})
    manifest = _load_restore_manifest_record(point)
    source_vm = _build_restore_source_vm(point, manifest)
    inventories = [item for item in inventory_records.list_inventory_records() if vm_platforms._restore_target_kind_matches(point, item)]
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
            "type": point_records._restore_point_type(point),
            "health": backup_tree._normalize_backup_health(point.get("status")),
            "status": point.get("status"),
            "available": point_records._restore_point_is_available(point),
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
    common._ensure(bool(identifier), 422, "invalid_restore", "Restore target datastore is required")
    host_payload = host.get("payload") if isinstance(host.get("payload"), dict) else {}
    common._ensure(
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
            common._ensure(
                host_id in set(datastore.get("host_ids") or []),
                404,
                "datastore_not_found",
                "Target datastore is not available on the selected host",
                host=host.get("name"),
                datastore=identifier,
            )
            common._ensure(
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
        allocated = common._safe_int(disk.get("allocated_bytes"))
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
    used = common._safe_int(disk_entry.get("logical_bytes"))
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
            requirements.append(common._safe_int(disk.get("used_bytes")))
        else:
            requirements.append(common._safe_int(disk.get("capacity_bytes")))
    required = (
        sum(requirements) if requirements and all(value is not None for value in requirements) else None
    )
    second_copy = restore_mode == "in_place" and not original_removed_first
    required_total = None if required is None else required * (2 if second_copy else 1)
    free_bytes = common._safe_int(datastore.get("free_bytes"))
    common._ensure(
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
    datastore_name, _folder, _filename = vm_platforms._parse_datastore_path_parts(disk.get("datastore_path"))
    return str(datastore_name or "").strip()


def _collect_restore_mapping(
    mappings: dict[str, str], source: str, target: str, *, flag: str, case_sensitive: bool = False
) -> None:
    def same(left: str, right: str) -> bool:
        return left == right if case_sensitive else left.lower() == right.lower()

    for existing_source, existing_target in mappings.items():
        if not same(existing_source, source):
            continue
        common._ensure(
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
            common._ensure(separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()), 422, "invalid_restore", form, value=text)
            pairs.append((left, right))
    else:
        raise api_error(422, "invalid_restore", form)
    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_text = str(source or "").strip()
        target_text = str(target or "").strip()
        common._ensure(bool(source_text) and bool(target_text), 422, "invalid_restore", form)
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
    common._ensure(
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
        common._ensure(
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
        common._ensure(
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
        common._ensure(
            not overrides,
            422,
            "invalid_restore",
            "In-place restore keeps every disk on its own datastore and cannot take a datastore mapping",
        )
        overrides = {name: name for name in source_names}

    by_lowercase = {name.lower(): name for name in source_names}
    for requested_source, target_identifier in overrides.items():
        source_name = by_lowercase.get(requested_source.lower(), "")
        common._ensure(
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
            common._ensure(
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
            common._ensure(bool(source_nic_id and target_network_id), 422, "invalid_restore", "Each network mapping requires source_nic_id and target_network_id")
            _collect_restore_mapping(requested_targets, source_nic_id, target_network_id, flag="--nic-network")
            position, source_nic = source_index.get(source_nic_id) or (None, None)
            common._ensure(source_nic is not None, 422, "invalid_restore", "Source network adapter not found", source_nic_id=source_nic_id)
            source_network = str(source_nic.get("source_network") or "").strip()
            common._ensure(bool(source_network), 422, "invalid_restore", "Source network adapter is missing a source network", source_nic_id=source_nic_id)
            target_network = target_network_ids.get(target_network_id)
            common._ensure(
                target_network is not None or target_network_id not in off_host_ids,
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                target_network_id=target_network_id,
                host=(host or {}).get("name"),
                inventory_id=target_inventory_id,
            )
            common._ensure(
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
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", adapters=missing)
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
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", networks=missing)
        return legacy, []

    automatic = {
        source_network: source_network
        for source_network in source_networks
        if source_network in target_network_names
    }
    missing = [source_network for source_network in source_networks if source_network and source_network not in automatic]
    common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for the selected restore target", networks=missing)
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
        common._ensure(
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
        common._ensure(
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
            common._ensure(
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
        common._ensure(
            bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each datastore mapping requires a source datastore and a target datastore",
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--datastore-map")
    return mappings


def restore_vm_list(*, inventory_name: str | None = None) -> list[dict[str, Any]]:
    points = point_records.normalized_backup_points()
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
    common._ensure(bool(vm_id), 422, "invalid_restore", "restore point list requires --vm-id")
    points = [point for point in point_records.normalized_backup_points() if str(point.get("vm_id") or "") == vm_id]
    if not points:
        raise api_error(404, "restore_points_not_found", "Restore points not found for VM", vm_id=vm_id)
    points.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
    return [point_records.restore_point_to_dto(point) for point in points]


def _skipped_newer_points(payload: dict[str, Any], point: dict[str, Any]) -> list[dict[str, Any]]:
    if str(payload.get("point_id") or payload.get("restore_point_id") or "").strip():
        return []
    backup_id = str(payload.get("backup") or payload.get("backup_id") or "").strip()
    newest_first = point_records._backup_points_newest_first(backup_id, str(payload.get("vm") or "").strip())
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


def ensure_restore_point_available(point: dict[str, Any]) -> None:
    """Refuses a restore point whose data cannot be read, with the reason: a missing parent, a deletion, the recycle
    bin or corruption."""
    point_id = str(point.get("id") or "")
    missing_ancestor = str(point.get("missing_ancestor_id") or "") if point.get("status") == POINT_CHAIN_BROKEN else ""
    common._ensure(
        point_records._restore_point_is_available(point),
        409,
        "restore_point_unavailable",
        (
            f"Restore point is not available for restore: it builds on restore point {missing_ancestor}, whose data "
            "repo rescan found missing from the repository. Bring that data back and run repo rescan again, or "
            "restore an earlier point"
        )
        if missing_ancestor
        else chain_deletion._deleting_point_message(point)
        if point.get("status") == POINT_DELETING
        else deleted_backups.restore_refusal(point)
        if deleted_backups.in_bin(point)
        else backup_tree.corrupt_point_message(point)
        if point.get("status") == POINT_CORRUPT
        else "Restore point is not available for restore",
        point_id=point_id,
        status=point.get("status"),
        **({"missing_point_id": missing_ancestor} if missing_ancestor else {}),
    )


def plan_restore_session(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    point = point_records._resolve_restore_source_point(payload)
    point_id = str(point.get("id") or "")
    ensure_restore_point_available(point)

    point_storage._ensure_share_mounted(REPOSITORIES.get(str(point.get("repository_id") or "")))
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
        common._ensure(
            bool(capabilities.get("supports_in_place_restore")),
            422,
            "restore_mode_unsupported",
            "In-place VM restore is not currently supported by this backend",
        )
        common._ensure(force, 422, "force_required", "--force is required to authorize an in-place restore")
    else:
        common._ensure(not force, 422, "invalid_restore", "--force is only valid for in-place restore")

    common._ensure(
        not request.get("target_folder_id"),
        422,
        "restore_option_unsupported",
        "Folder selection is not currently supported by this backend",
    )
    common._ensure(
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
        common._ensure(mac_problem is None, 422, "restore_option_unsupported", str(mac_problem), point_id=point_id, option="preserve_mac_addresses")

    repo = None
    if request.get("repository_id") or request.get("repository_name"):
        repo = repository_records.resolve_repository(name=request.get("repository_name"), record_id=request.get("repository_id"))
        requested_repository_id = str(request.get("repository_id") or "").strip()
        if requested_repository_id and point_records._find_restore_point_placement(point, repo) is None:
            raise api_error(
                404,
                "repository_mismatch",
                "Restore point does not belong to the selected repository",
                point_id=point.get("id"),
                requested_repository_id=requested_repository_id,
                repository_id=point.get("repository_id"),
            )
    placement = point_records._select_restore_point_placement(point, repo)
    manifest_path = point_records._resolve_restore_manifest_path(point, placement)

    target_inventory_id = str(request.get("target_inventory_id") or "").strip()
    target_inventory_name = str(request.get("target_inventory_name") or "").strip() or None
    if not target_inventory_id and not target_inventory_name:
        target_inventory_id = str(defaults.get("target_inventory_id") or "").strip()
    common._ensure(bool(target_inventory_id or target_inventory_name), 422, "invalid_restore", "Restore target inventory is required")
    target_inventory = inventory_records.resolve_inventory(
        name=target_inventory_name,
        record_id=target_inventory_id or None,
        name_option="--target-inventory",
        id_option="--target-inventory-id",
    )
    common._ensure(
        vm_platforms._restore_target_kind_matches(point, target_inventory),
        422,
        "restore_option_unsupported",
        f"A {vm_platforms._point_platform_label(point)} restore point can only be restored to a {vm_platforms._point_platform_label(point)} "
        f"inventory; '{target_inventory.get('name')}' is {vm_platforms._inventory_platform_label(target_inventory)}",
        inventory_id=target_inventory.get("id"),
    )
    if str(target_inventory.get("status") or "unknown").strip().lower() == "unavailable":
        raise _target_inventory_unavailable(target_inventory)
    common._ensure(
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
        common._ensure(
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
    common._ensure(bool(target_host), 422, "invalid_restore", "Restore target host is required")
    host = _resolve_host(str(target_inventory["id"]), target_host)
    resolved_target_host_id = str(host.get("external_id") or host.get("name") or "").strip() or None
    resolved_target_host_name = str(host.get("name") or target_host).strip() or target_host

    if restore_mode == "in_place":
        target_datastore_identifier = str(source_vm.get("original_datastore") or "").strip()
        common._ensure(
            bool(target_datastore_identifier),
            422,
            "invalid_restore",
            "In-place restore requires the source VM's original datastore to be known",
        )
    else:
        target_datastore_identifier = str(
            request.get("target_datastore_identifier") or defaults.get("target_datastore_id") or ""
        ).strip()
    common._ensure(bool(target_datastore_identifier), 422, "invalid_restore", "Restore target datastore is required")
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
    common._ensure(bool(target_vm_name), 422, "invalid_restore", "Restore target VM name is required")
    common._ensure_ascii_text(target_vm_name, field="Restore target VM name", code="invalid_restore", max_length=MAX_NAME_LENGTH)
    pve_name_problem = (
        vm_name_problem(target_vm_name)
        if restore_mode != "in_place" and str(target_inventory.get("kind") or "") == "proxmox-ve"
        else None
    )
    common._ensure(pve_name_problem is None, 422, "invalid_restore", str(pve_name_problem))
    if restore_mode == "in_place":
        common._ensure(
            inventory_records._inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            404,
            "in_place_source_vm_not_found",
            "Source VM not found at its original location for in-place restore",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )
    else:
        common._ensure(
            not inventory_records._inventory_vm_name_exists(str(target_inventory["id"]), target_vm_name),
            409,
            "target_vm_exists",
            "VM with target name already exists",
            inventory_id=target_inventory["id"],
            vm_name=target_vm_name,
        )

    common._ensure(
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
    encryption_key = encryption_keys.restore_point_key(point, str(payload.get("encryption_key") or ""))
    transport_parameters = job_records.session_transport_parameters(target_inventory)
    if transport_parameters:
        problem = disk_transport.transport_problem(
            transport_parameters["vsphere_transport"], library=disk_transport.parameters_library(transport_parameters)
        )
        common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=transport_parameters["vsphere_transport"])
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
            "backup_root": (placement or {}).get("backup_root") if isinstance(placement, dict) else point_records._restore_point_artifact(point).get("backup_root"),
            "network_map": network_map,
            "network_adapter_map": network_adapter_map or None,
            "force": force,
            "power_on": power_on,
            "connect_nics": connect_nics,
            "preserve_mac_addresses": preserve_mac_addresses,
            "firmware": requested_firmware,
            **({"disk_type": disk_provisioning} if disk_provisioning else {}),
            **({"encryption_key": encryption_key} if encryption_key else {}),
            **job_records.session_transport_parameters(target_inventory),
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
        f"({restore_point_taken_at(point)}, {point_records._restore_point_type(point)}"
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
            and common._session_state(other) in _ACTIVE_SESSION_STATES
            and other_parameters.get("restore_mode") != "in_place"
            and str(other_parameters.get("target_inventory_id") or "") == inventory_id
            and str(other_parameters.get("target_vm_name") or "").casefold() == name
        ):
            return other
    return None


def restore_start(payload: dict[str, Any]) -> dict[str, Any]:
    task, point, restore_summary = plan_restore_session(payload)
    parameters = task["parameters"]
    session_records._append_task_log(
        task, level="info", message=f"Queued restore session for restore point {parameters['point_id']}", component="session"
    )
    session_records._append_task_log(task, level="info", message=restore_summary, component="session")
    LOGGER.info("Restore session %s queued: %s", task["id"], restore_summary)
    for warning in task.get("warnings") or []:
        session_records._append_task_log(task, level="warn", message=warning["message"], component="session")
        LOGGER.warning("Restore session %s: %s", task["id"], warning["message"])
    with _RESTORE_START_LOCK:
        running = _restore_onto_same_new_vm(parameters)
        common._ensure(
            running is None,
            409,
            "restore_target_busy",
            f"A restore onto {parameters.get('target_vm_name')} is already running (session {(running or {}).get('id')}): "
            "wait for it to end, or restore under another name",
            vm_name=parameters.get("target_vm_name"),
            session_id=(running or {}).get("id"),
        )
        persist_task(task)
    session = session_records.session_to_dto(task)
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


_MOVED_TO = {
    "python.srv.services.engine.constants": (
        "BACKUP_KEEPING_JOB_TYPES",
        "BACKUP_READER_FOLDER_MODE",
        "CHAIN_READER_TYPES",
        "COPY_JOB_FIELDS",
        "COPY_SHARED_KEYS",
        "DEFAULT_REPOSITORY_MARK",
        "EXECUTION_REASONS",
        "EXECUTION_TYPES",
        "INITIAL_REPOSITORY_MARK",
        "JOB_TYPES",
        "MAX_IMMUTABILITY_RETENTION_DAYS",
        "POINTS_LEAVING",
        "POINT_CHAIN_BROKEN",
        "POINT_CORRUPT",
        "POINT_DELETING",
        "POINT_MISSING",
        "PRODUCT_STORAGE_MODE",
        "REPO_TYPES",
        "SESSION_PAGE_DEFAULT",
        "SESSION_PAGE_LIMIT_MAX",
        "SESSION_STATES",
        "TASK_TYPES",
    ),
    "python.srv.services.engine.server_time": (
        "ZONEINFO_ROOT",
        "_effective_timezone_name",
        "_load_timezone",
        "_local_zoneinfo_name",
        "_now_utc",
        "_parse_dt",
        "_server_timezone_aliases",
        "_server_timezone_name",
        "server_timezone",
    ),
    "python.srv.services.engine.common": (
        "ASCII_NAME_PATTERN",
        "LINE_BREAKING_CATEGORIES",
        "MAX_LONG_TEXT_LENGTH",
        "MAX_NAME_LENGTH",
        "MAX_TEXT_LENGTH",
        "NO_CONTROL_CHARS_PATTERN",
        "PRINTABLE_ASCII_PATTERN",
        "_current_name",
        "_description_value",
        "_ensure",
        "_ensure_ascii_name",
        "_ensure_ascii_text",
        "_ensure_description_text",
        "_find_by_id",
        "_find_by_name",
        "_get_required",
        "_json_clone",
        "_repository_name_for",
        "_safe_int",
        "_session_state",
        "_sort_key",
        "_split_csv",
        "_validate_text_fields",
        "resolve_selector",
    ),
    "python.srv.services.engine.schedules": (
        "CRON_PATTERN",
        "CRON_WEEKDAY_NAMES",
        "DAY_ALIASES",
        "DAY_ORDER",
        "DAY_TO_INDEX",
        "DAY_TO_LONG_NAME",
        "DURATION_PATTERN",
        "LONG_TO_DAY",
        "TIME_PATTERN",
        "_cron_field_values",
        "_day_values_to_long_names",
        "_duration_to_minutes",
        "_format_interval_minutes",
        "_localize",
        "_normalize_day_list",
        "_normalize_schedule_text",
        "_parse_hhmm",
        "_render_schedule_summary",
        "_repeated_hour_start",
        "_schedule_dto",
        "_title_day",
        "normalize_schedule_payload",
        "schedule_latest_next_run",
        "schedule_next_run",
        "schedule_today_matches_days",
        "validate_cron_expression",
    ),
    "python.srv.services.engine.system_info": (
        "CATALOG_SNAPSHOT_FORMAT_VERSION",
        "CONFIGURATION_EXPORT_ALLOWLIST",
        "DEFAULT_SERVER_DEFAULTS_FILE",
        "PACKAGE_QUERY_TIMEOUT_SECONDS",
        "PRODUCT_NAME",
        "PRODUCT_VERSION",
        "SECRET_CONFIGURATION_KEY_PARTS",
        "SERVER_DEFAULTS_FILE_ENV_VAR",
        "SERVER_PACKAGE_NAME",
        "_URI_CREDENTIALS_PATTERN",
        "_linux_os_pretty_name",
        "_read_env_defaults_file",
        "_server_defaults_file_candidates",
        "_system_memory_gb",
        "_system_uptime_seconds",
        "configuration_without_secrets",
        "installed_package_versions",
        "product_version",
        "snapshot_configuration",
        "system_health",
        "system_info",
        "system_version",
    ),
    "python.srv.services.engine.vm_platforms": (
        "_CSV_PATH",
        "_DRIVE_PATH",
        "_PLATFORM_LABELS",
        "_POINT_KIND_TO_INVENTORY_TYPE",
        "_PVE_VOLUME",
        "_UNC_PATH",
        "_capacity_bytes_from_disk_entry",
        "_inventory_platform_label",
        "_parse_datastore_path_parts",
        "_parse_windows_storage_path",
        "_point_inventory_type",
        "_point_platform_label",
        "_restore_target_kind_matches",
    ),
    "python.srv.services.engine.inventory_records": (
        "INVENTORY_TEXT_FIELDS",
        "_inventory_record_for_update",
        "_inventory_vm_name_exists",
        "_resolve_inventory_vm_records",
        "list_inventory_records",
        "normalize_inventory_record",
        "resolve_inventory",
    ),
    "python.srv.services.engine.job_records": (
        "DEFAULT_RETENTION_MIN_FULLS",
        "DEFAULT_VERIFY_WHOLE_CHAIN_EVERY",
        "DERIVED_FULL_SCHEDULE_TIME",
        "DERIVED_FULL_SCHEDULE_TIMEZONE",
        "EXECUTION_SCHEDULE_FIELDS",
        "MAX_BANDWIDTH_LIMIT_MIB",
        "MAX_GFS_COUNTS",
        "MAX_RETENTION_DAYS",
        "MAX_RETENTION_MIN_FULLS",
        "MAX_VERIFY_WHOLE_CHAIN_EVERY",
        "MIN_ENCRYPTION_KEY_CLASSES",
        "MIN_ENCRYPTION_KEY_LENGTH",
        "MIN_WHOLE_RUN_MINUTES",
        "TASK_PARAMETER_CHOICES",
        "VERIFY_SETTING_KEYS",
        "WHOLE_RUN_REASONS",
        "_coerce_gfs_enabled",
        "_daily_schedule_from_request",
        "_earliest_next_run",
        "_encryption_key_classes",
        "_ensure_encryption_key_strength",
        "_ensure_full_backup_schedule",
        "_ensure_known_timezone",
        "_ensure_unique_vms",
        "_execution_schedule_next_run",
        "_execution_schedule_state_key",
        "_execution_schedule_with_state",
        "_has_full_backup_schedule",
        "_job_has_a_schedule",
        "_job_is_enabled",
        "_known_encryption_keys",
        "_merge_task_parameters",
        "_normalize_execution_schedule",
        "_normalized_encryption_keys",
        "_persist_canonical_job",
        "_record_encryption_key",
        "_recovered_from",
        "_requested_execution_schedule_state",
        "_schedule_from_legacy_days",
        "_schedule_from_request",
        "_schedule_runs",
        "_schedule_weekdays",
        "_time_of_day_in_schedule_timezone",
        "_validate_gfs_counts",
        "_validate_retention_days",
        "_validate_retention_min_fulls",
        "_validate_task_parameters",
        "_whole_number",
        "job_effective_policy",
        "job_run_record",
        "normalize_job_record",
        "normalized_job_records",
        "recovered_job_unconfirmed",
        "resolve_job",
        "session_transport_parameters",
        "stored_retention_min_fulls",
        "stored_slot_next_run",
        "verify_schedule_view",
        "verify_settings_from_request",
    ),
    "python.srv.services.engine.point_records": (
        "CLOCK_SKEW_TOLERANCE",
        "_GFS_FORCED_REASONS",
        "_apply_gfs_marks",
        "_backup_points_newest_first",
        "_backup_points_raw",
        "_chain_base_mismatch_message",
        "_chain_base_mismatches",
        "_chain_id_for_point",
        "_descendant_ids",
        "_encryption_differs_from_point",
        "_find_restore_point_placement",
        "_gfs_forced",
        "_latest_successful_point",
        "_point_manifest",
        "_point_period_key",
        "_points_by_parent",
        "_points_for_job_vm_repo",
        "_repository_chain_points",
        "_repository_latest_points",
        "_resolve_restore_manifest_path",
        "_resolve_restore_source_point",
        "_restore_point_artifact",
        "_restore_point_is_available",
        "_restore_point_matches_backup",
        "_restore_point_matches_inventory",
        "_restore_point_matches_vm",
        "_restore_point_placements",
        "_restore_point_size_bytes",
        "_restore_point_type",
        "_segment_points",
        "_select_restore_point_placement",
        "damaged_chain_points",
        "grouped_backup_points",
        "normalize_backup_point",
        "normalized_backup_points",
        "restore_point_to_dto",
    ),
    "python.srv.services.engine.repository_records": (
        "NFS_PATTERN",
        "REPOSITORY_TEXT_FIELDS",
        "S3_EDIT_FIELDS",
        "SMB_PATTERN",
        "_IPV4_ADDRESS",
        "_S3_BUCKET_NAME",
        "_build_repository_path",
        "_build_s3_repository_path",
        "_coerce_bool_value",
        "_default_repository_for_job",
        "_jobs_referencing_repository_id",
        "_local_path_permissions",
        "_local_repository_permission_warnings",
        "_normalize_s3_configuration",
        "_raw_s3_payload",
        "_reader_refuses_folder_mode",
        "_s3_edit_given",
        "_service_account_name",
        "_share_folder_mode_problem",
        "_split_repository_address",
        "_tighten_mode_hint",
        "_validate_s3_configuration",
        "_world_writable_repository_message",
        "is_initial_repository_metadata",
        "item_is_managed_mount",
        "list_repository_records",
        "normalize_repository_record",
        "repository_catalog_summary",
        "repository_supports_synthetic",
        "resolve_repository",
        "s3_bucket_name_problem",
        "s3_prefix_problem",
        "stored_repository",
    ),
    "python.srv.services.engine.encryption_keys": (
        "_job_current_key",
        "_job_key_by_id",
        "_point_is_encrypted",
        "_point_own_key",
        "_resolve_restore_encryption_key",
        "restore_point_key",
    ),
    "python.srv.services.engine.session_records": (
        "SESSIONS_PATH",
        "SESSION_TYPES",
        "STOPPED_BEFORE_START_MESSAGE",
        "_JOB_LOG_LINE",
        "_TERMINAL_SESSION_STATES",
        "_active_sessions_for_job",
        "_append_task_log",
        "_keep_job_name_on_sessions",
        "_replication_report",
        "_session_end",
        "_session_vm_names",
        "_sessions_link",
        "_started_after",
        "_synthetic_full_report",
        "_update_session_result",
        "deleted_job_name",
        "get_session",
        "get_session_log",
        "list_sessions",
        "list_sessions_page",
        "session_to_dto",
        "session_type_of",
        "stop_session",
    ),
    "python.srv.services.engine.catalog_snapshots": (
        "_ensure_export_password",
        "_snapshot_repository",
        "catalog_snapshot_archive",
        "export_catalog_snapshot",
        "import_catalog_snapshot",
        "list_catalog_snapshots",
    ),
    "python.srv.services.engine.s3_probes": (
        "_s3_connectivity_checks",
        "_s3_format_checks",
        "_s3_immutability_info_timeout",
        "_s3_immutability_probe_timeout",
        "_s3_probe_timeout",
        "s3_accepted_checks",
        "s3_bucket_is_reachable",
        "s3_bucket_open_error",
    ),
    "python.srv.services.engine.object_lock": (
        "OBJECT_LOCK_CHECK_MARGIN_SECONDS",
        "OBJECT_LOCK_UNAVAILABLE_HINT",
        "_applied_period_text",
        "_apply_immutability_to_existing_backups",
        "_assert_immutability_is_usable",
        "_assert_repository_supports_immutability",
        "_bucket_default_rule_text",
        "_immutability_effect_report",
        "_immutability_job_retention_warnings",
        "_immutability_summary",
        "_lock_end_held",
        "_object_lock_shortfall",
        "_restore_point_abr_targets",
        "_s3_immutability_checks",
        "_s3_object_lock_snapshot",
        "_validate_s3_immutability_config",
        "apply_immutability_to_existing_backups",
        "extend_segment_object_lock",
        "repository_actual_retention_days",
        "test_s3_immutability",
        "validate_s3_immutability_config",
        "verify_repository_immutability",
    ),
    "python.srv.services.engine.point_storage": (
        "_delete_backup_artifacts_from_point",
        "_delete_local_point_cache",
        "_delete_local_point_paths",
        "_ensure_share_mounted",
        "_find_overlapping_repository",
        "_find_overlapping_s3_repository",
        "_path_is_within_repository",
        "_point_artifact_locations",
        "_point_chain_parent_folder",
        "_point_repository_unmounted",
        "_point_session_folder",
        "_refuse_overlapping_s3_repository",
        "_repository_storage_roots",
        "_resolve_owning_repository_id",
        "_s3_storage_key",
        "_stored_backup_is_absent",
        "_stored_backup_names",
    ),
    "python.srv.services.engine.backup_tree": (
        "_aggregate_backup_health",
        "_chain_name",
        "_corrupt_behind",
        "_corruption_summary",
        "_ensure_backup_tree_child",
        "_finalize_backup_tree_node",
        "_new_backup_tree_node",
        "_normalize_backup_health",
        "_pending_deletion_summary",
        "_restore_candidate_from_point",
        "_restore_disabled_reason_for_kind",
        "_strip_backup_tree_internal_keys",
        "backup_chain_to_dto",
        "corrupt_point_message",
        "get_backup_chain",
        "list_backup_chains",
        "list_backup_tree",
    ),
    "python.srv.services.engine.chain_deletion": (
        "_ACTIVE_SESSION_STATES",
        "_RECYCLE_BIN_LOCK",
        "_chain_leftover_sessions",
        "_create_delete_session",
        "_deleting_point_message",
        "_deletion_due",
        "_discard_chain_leftovers",
        "_ensure_chain_not_read",
        "_mark_for_deletion",
        "_move_to_recycle_bin",
        "_point_repository_holds_immutable_backups",
        "_remove_emptied_point_folders",
        "_remove_empty_chain_folders",
        "_run_delete_session",
        "_sessions_reading_chain",
        "_undelete_conflicts",
        "_unmark_for_deletion",
        "delete_backup_chain",
        "delete_backup_chain_request",
        "purge_recycle_bin",
        "retry_pending_deletions",
        "sweep_deletions",
        "undelete_backup_chain",
    ),
    "python.srv.services.engine.chain_retention": (
        "_RETENTION_LOCK_REPORTED",
        "_job_chains",
        "_keep_points_others_still_need",
        "_missing_ancestor",
        "_point_object_lock",
        "_retention_dates",
        "_store_gfs_marks",
        "apply_retention_to_chain",
        "chain_clock_anomalies",
        "new_retention_report",
        "reconcile_repository_points",
        "run_job_retention",
    ),
    "python.srv.services.engine.chain_verify": (
        "HEALTHY_POINT_STATUSES",
        "VERIFY_ARTIFACT_TIMEOUT_SECONDS",
        "VERIFY_CONCURRENCY",
        "_VERIFY_RUNS",
        "_VERIFY_RUNS_LOCK",
        "_VerifyProgressTracker",
        "_create_verify_session",
        "_damaged_ancestor",
        "_imported_disk_folder",
        "_job_verify_targets",
        "_record_job_verify",
        "_run_job_verify",
        "_run_verify_session",
        "_verified_backup_health",
        "_verify_artifact_progress_reporter",
        "_verify_disk_artifact",
        "_verify_report_summary",
        "_verify_repository_backup_health",
        "_verify_session_cancel_requested",
        "apply_verify_marks",
        "job_verify_running",
        "newest_restore_path",
        "run_job_verify",
        "verify_backup_chain",
        "verify_backup_chain_request",
    ),
    "python.srv.services.engine.repository_checks": (
        "_assert_bucket_creation_is_sensible",
        "_assert_repository_is_usable",
        "_backup_folder_mode_problem",
        "_ensure_appliance_folder",
        "_ensure_mountable_share",
        "_ensure_smb_repository_share",
        "_reject_insecure_local_repository_path",
        "_repository_backup_folders",
        "_repository_connection_identity",
        "_repository_registration_checks",
        "_repository_storage_location_mismatch",
        "_repository_verification_result",
        "_stat_operator_path",
        "_test_mounted_smb_share",
        "_verification_summary",
        "_verify_local_repository",
        "_verify_remote_repository",
        "_verify_s3_repository",
        "_with_session_lock_check",
        "_with_share_account",
        "narrow_repository_folder",
        "test_s3_connection",
        "test_smb_connection",
    ),
    "python.srv.services.engine.chain_import": (
        "_ImportSession",
        "_LOCK_PROBE_PREFIX",
        "_NOT_SESSION_FOLDERS",
        "_import_location",
        "_import_session",
        "_imported_parent_point",
        "_imported_point_at",
        "_is_session_folder_name",
        "_manifest_parent_folder",
        "_previous_session_in_chain",
        "_read_import_manifest",
        "_same_folder",
        "_sessions_under",
        "import_backup_chain",
        "import_backup_request",
        "sessions_not_in_catalog",
    ),
    "python.srv.services.engine.inventory_tree": (
        "HYPERV_QUIESCE_STATE",
        "_aggregate_inventory_tree_health",
        "_ensure_hosts_reach_repository",
        "_ensure_inventory_vm_tree_child",
        "_finalize_inventory_vm_tree_node",
        "_hyperv_vm_details",
        "_hyperv_vm_parts",
        "_inventory_is_hyperv",
        "_inventory_is_proxmox",
        "_new_inventory_vm_tree_node",
        "_normalize_inventory_tree_health",
        "_nullable_number",
        "_nullable_str",
        "_proxmox_vm_details",
        "_pve_drive_order",
        "_resource_label",
        "_resource_payload",
        "_strip_inventory_vm_tree_internal_keys",
        "default_quiesce_failure",
        "keep_hyperv_jobs_falling_back",
        "list_inventory_vm_tree",
    ),
    "python.srv.services.engine.inventory_admin": (
        "AUTO_DISCOVER_ON_INVENTORY_ADD",
        "VM_REASSIGNMENTS_KEPT",
        "_INVENTORY_DISCOVERY_LOCKS",
        "_INVENTORY_DISCOVERY_REGISTRY_LOCK",
        "_already_registered_error",
        "_apply_inventory_access",
        "_apply_inventory_identity",
        "_failed_access",
        "_inventory_api_or_422",
        "_inventory_discovery_lock",
        "_inventory_endpoint_key",
        "_inventory_left_as_it_was",
        "_inventory_library_or_422",
        "_job_vm_reassignments",
        "_proof_of_connection",
        "_recheck_inventory_connection",
        "_reconcile_jobs_after_vm_identity_change",
        "_record_inventory_identity",
        "_vm_reassignment_message",
        "create_inventory_record",
        "discover_inventory_vms",
        "edit_inventory_record",
        "note_vm_reassignment",
        "remove_inventory_record",
        "rescan_inventory",
        "schedule_inventory_discovery",
        "test_inventory",
    ),
    "python.srv.services.engine.job_start": (
        "_create_backup_session",
        "_ensure_chain_can_be_merged",
        "_job_vm_current_names",
        "_record_refreshed_decision",
        "_vm_checked_by_plugin",
        "bind_backup_parent",
        "execution_phases",
        "refresh_queued_backup_decision",
        "resolve_job_execution",
        "start_job_record",
    ),
    "python.srv.services.engine.job_views": (
        "RUN_RESULTS_WORST_FIRST",
        "_job_transport_view",
        "_session_run_result",
        "_worse",
        "job_clock_anomalies",
        "job_run_summary",
        "job_to_dto",
        "list_jobs",
    ),
    "python.srv.services.engine.job_create": (
        "_ensure_job_guest_consistency",
        "_ensure_job_transport",
        "_resolve_vm_selection",
        "_vm_state_warnings",
        "create_backup_copy_job",
        "create_backup_job",
        "create_config_backup_job",
        "create_copy_job",
        "create_replication_job",
    ),
    "python.srv.services.engine.job_admin": (
        "_base_schedule_is_enabled",
        "_confirm_recovered_job",
        "_finish_job_edit",
        "_retune_weekly_schedule",
        "_touches_full_backup_policy",
        "delete_job_record",
        "edit_job_record",
    ),
    "python.srv.core.credential_encryption": (
        "credential_key_problem",
    ),
    "python.srv.core.mongo_db_wrapper": (
        "BACKUPS",
        "delete_backup",
        "delete_job",
        "persist_backup",
    ),
    "python.srv.core.storage_tool": (
        "StorageToolError",
        "apply_repository_immutability",
        "disk_tool_supports_retention_till",
        "list_disk_tool_backups",
        "list_repository_names",
        "probe_repository_access",
        "read_storage_backup_info",
        "remove_disk_tool_backup",
        "s3_endpoint_connect_error",
        "verify_disk_tool_backup",
    ),
    "python.srv.core.subprocess_util": (
        "run_capped",
    ),
    "python.srv.services": (
        "audit_service",
        "clock_guard",
    ),
    "python.srv.services.inventory_management": (
        "InventoryProviderRegistry",
        "assert_inventory_registrable",
    ),
    "python.srv.services.share_mount": (
        "read_mounts",
        "share_mount_check",
        "unmounted_share_message",
    ),
}
_OWNER_OF = {name: owner for owner, names in _MOVED_TO.items() for name in names}


def __getattr__(name: str) -> Any:
    owner = _OWNER_OF.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(owner), name)


class _ForwardingModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _OWNER_OF:
            raise AttributeError(f"{name} moved to {_OWNER_OF[name]}; set or patch it there")
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in _OWNER_OF:
            raise AttributeError(f"{name} moved to {_OWNER_OF[name]}; delete or patch it there")
        super().__delattr__(name)


sys.modules[__name__].__class__ = _ForwardingModule
