# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from python.srv.core.time_zones import load_zone
from python.srv.core.utils import utc_now
from python.srv.services.api_errors import api_error

ZONEINFO_ROOT = Path("/usr/share/zoneinfo")


def _now_utc() -> datetime:
    return datetime.fromisoformat(utc_now())


def time_bound(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise api_error(422, "invalid_argument", f"{name} must be an ISO 8601 timestamp, got {value!r}.") from exc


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
