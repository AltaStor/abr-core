# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from python.srv.core.s3_diagnosis import describe_probe_failure, describe_s3_failure
from python.srv.core.server_defaults import env_int
from python.srv.core.storage_tool import (
    StorageToolError,
    probe_repository_access,
    read_storage_folder_info,
    s3_endpoint_connect_error,
)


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
        failure = describe_probe_failure(config, exc, create_bucket=create_bucket)
        checks.append(failure.as_check())
        return checks, failure.message

    checks.extend(s3_accepted_checks(config))
    checks.append({"name": "connectivity", "status": "ok", "message": "Bucket/prefix access validated through native storage tool"})
    return checks, None


def _s3_probe_timeout() -> int:
    return env_int("ALTASTOR_S3_PROBE_TIMEOUT_SECONDS")


def _s3_immutability_info_timeout() -> int:
    return env_int("ALTASTOR_S3_IMMUTABILITY_INFO_TIMEOUT_SECONDS")


def _s3_immutability_probe_timeout() -> int:
    return env_int("ALTASTOR_S3_IMMUTABILITY_PROBE_TIMEOUT_SECONDS")
