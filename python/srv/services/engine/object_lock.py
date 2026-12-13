# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    JOBS,
    REPOSITORIES,
    catalog_records,
    persist_backup,
)
from python.srv.core.s3_diagnosis import (
    ACCESS_CHECKS,
    CONNECTIVITY,
    describe_s3_failure,
)
from python.srv.core.storage_tool import (
    MANIFEST_BACKUP_NAME,
    StorageToolError,
    apply_repository_immutability,
    chain_retention_till,
    condense_disk_tool_message,
    disk_tool_supports_retention_till,
    extract_s3_config,
    immutability_is_enabled,
    immutability_rank,
    is_s3_repository,
    normalize_immutability_config,
    normalize_immutability_mode,
    normalize_immutability_retention_scope,
    normalize_s3_prefix,
    probe_repository_immutability,
    read_storage_backup_info,
    read_storage_folder_info,
    s3_block_generation_days,
)
from python.srv.services.api_errors import api_error
from python.srv.services.backup_mode import (
    object_lock_actual_retention_days,
    object_lock_expiry,
)
from python.srv.services.engine import (
    common,
    job_records,
    point_records,
    repository_records,
    s3_probes,
    server_time,
)
from python.srv.services.engine.constants import POINTS_LEAVING

LOGGER = logging.getLogger("python.srv.services.abr_v41")


OBJECT_LOCK_CHECK_MARGIN_SECONDS = 300
OBJECT_LOCK_UNAVAILABLE_HINT = (
    "Either this storage does not implement Object Lock at all, or the bucket was created without it - "
    "Object Lock can only be turned on when a bucket is created, never afterwards - or the credentials "
    "are not allowed to read the bucket's Object Lock configuration."
)


def repository_actual_retention_days(job: dict[str, Any] | None, immutability: dict[str, Any]) -> int:
    return object_lock_actual_retention_days(
        job, immutability, block_generation_days=s3_block_generation_days()
    )


def _s3_object_lock_snapshot(config: dict[str, Any]) -> dict[str, Any]:
    folder = read_storage_folder_info(
        {"type": "s3", "s3": config},
        normalize_s3_prefix(config.get("prefix")),
        timeout=s3_probes._s3_immutability_info_timeout(),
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
    checks.extend(s3_probes.s3_accepted_checks(config))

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
            timeout=s3_probes._s3_immutability_probe_timeout(),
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
    checks, error = s3_probes._s3_format_checks(config)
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
    for job in job_records.normalized_job_records():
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
        [point for point in point_records.normalized_backup_points() if str(point.get("repository_id") or "") == repository_id]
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
    common._ensure(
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
    floor = server_time._parse_dt(asked)
    ends = [
        max(server_time._parse_dt(result["held_until"]), floor) if isinstance(result, dict) and result.get("relocked") else floor
        for result in results
    ]
    return min(ends or [floor]).isoformat()


def extend_segment_object_lock(segment_id: str, *, expires_at: str, skip_point_ids: set[str] | None = None) -> dict[str, Any]:
    target = server_time._parse_dt(expires_at)
    remaining_days = max(int(-(-(target - server_time._now_utc()).total_seconds() // 86400)), 1)
    skip = skip_point_ids or set()
    extended: list[str] = []
    failures: list[dict[str, Any]] = []

    for point in point_records.normalized_backup_points():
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
        if stored_expiry and server_time._parse_dt(stored_expiry) >= target:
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
                        timeout=s3_probes._s3_immutability_probe_timeout(),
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
        span = (target - server_time._now_utc()).total_seconds() - OBJECT_LOCK_CHECK_MARGIN_SECONDS
        needed = max(int(-(-span // 86400)), 1)
        try:
            info = read_storage_backup_info(repository, abr_path, backup_name, timeout=s3_probes._s3_immutability_probe_timeout())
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
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    _assert_repository_supports_immutability(repository)
    config = normalize_immutability_config(extract_s3_config(repository).get("immutability"))
    common._ensure(
        immutability_is_enabled(config),
        422,
        "invalid_repository",
        "Repository immutability is disabled; enable it before applying it to stored backups",
        repository_id=record_id,
    )

    points = [
        point
        for point in point_records.normalized_backup_points()
        if str(point.get("repository_id") or "") == record_id and point.get("status") not in POINTS_LEAVING
    ]
    updated: list[str] = []
    failures: list[dict[str, Any]] = []
    applied_days: set[int] = set()
    attempted_days: set[int] = set()
    started_at = server_time._now_utc()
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
        if chain_date and stored_expiry and server_time._parse_dt(stored_expiry) > chain_date:
            chain_date = server_time._parse_dt(stored_expiry)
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
                        timeout=s3_probes._s3_immutability_probe_timeout(),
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
                    chain_date.isoformat() if retention_till else (server_time._now_utc() + timedelta(days=actual_days)).isoformat(),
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
    config = repository_records._normalize_s3_configuration(payload)
    repository_records._validate_s3_configuration(config)
    return validate_s3_immutability_config(config)


def verify_repository_immutability(record_id: str) -> dict[str, Any]:
    repository = common._find_by_id(catalog_records(REPOSITORIES), record_id, label="Repository")
    _assert_repository_supports_immutability(repository)
    config = extract_s3_config(repository)
    result = validate_s3_immutability_config(config)
    payload = repository_records.normalize_repository_record(repository)
    payload.update(result)
    immutability = normalize_immutability_config(config.get("immutability"))
    payload["immutability_effect"] = _immutability_effect_report(
        record_id, previous=immutability, current=immutability
    )
    return payload
