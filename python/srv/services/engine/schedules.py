# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable
from datetime import datetime, time, timedelta, timezone
from typing import Any

from python.srv.services.api_errors import api_error
from python.srv.services.engine import common, server_time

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
# A cron schedule for 29 February waits eight years for its next run at most, around a century year without one.
CRON_SEARCH_DAYS = 8 * 366
DURATION_PATTERN = re.compile(r"^(?P<value>[1-9]\d*)(?P<unit>[mhdMHD])$")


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


def _duration_to_minutes(value: str) -> int:
    match = DURATION_PATTERN.fullmatch(str(value or "").strip())
    common._ensure(bool(match), 422, "invalid_schedule", "Periodic schedules must use durations like 15m, 1h, 6h, or 1d", every=value)
    amount = int(match.group("value"))
    unit = match.group("unit").lower()
    multiplier = {"m": 1, "h": 60, "d": 1440}[unit]
    return amount * multiplier


def _format_interval_minutes(interval_minutes: int) -> str:
    common._ensure(interval_minutes > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0", interval_minutes=interval_minutes)
    if interval_minutes % 1440 == 0:
        return f"{interval_minutes // 1440}d"
    if interval_minutes % 60 == 0:
        return f"{interval_minutes // 60}h"
    return f"{interval_minutes}m"


def _day_values_to_long_names(values: Iterable[str] | None) -> list[str]:
    return [DAY_TO_LONG_NAME[day] for day in _normalize_day_list(values)]


def _normalize_schedule_text(raw: str) -> dict[str, Any]:
    value = str(raw or "").strip()
    common._ensure(bool(value), 422, "invalid_schedule", "Schedule must not be empty")
    timezone_name = server_time._server_timezone_name()
    lowered = value.lower()
    if lowered.startswith("daily "):
        hhmm = value[6:].strip()
        common._ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Daily schedule must use `daily HH:MM`", schedule=value)
        return {"kind": "daily", "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("weekly "):
        parts = value.split()
        common._ensure(len(parts) == 3, 422, "invalid_schedule", "Weekly schedule must use `weekly DAY HH:MM`", schedule=value)
        days = _normalize_day_list(parts[1].split(","))
        common._ensure(bool(days), 422, "invalid_schedule", "Weekly schedules require at least one weekday", schedule=value)
        hhmm = parts[2]
        common._ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Weekly schedule must use `weekly DAY HH:MM`", schedule=value)
        return {"kind": "weekly", "weekdays": days, "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("monthly "):
        parts = value.split()
        common._ensure(len(parts) == 3, 422, "invalid_schedule", "Monthly schedule must use `monthly DAY HH:MM`", schedule=value)
        common._ensure(parts[1].isdigit(), 422, "invalid_schedule", "Monthly schedules require a numeric day-of-month", schedule=value)
        day_of_month = int(parts[1])
        common._ensure(1 <= day_of_month <= 31, 422, "invalid_schedule", "Monthly schedules require a day-of-month between 1 and 31", schedule=value)
        hhmm = parts[2]
        common._ensure(bool(TIME_PATTERN.fullmatch(hhmm)), 422, "invalid_schedule", "Monthly schedule must use `monthly DAY HH:MM`", schedule=value)
        return {"kind": "monthly", "day_of_month": day_of_month, "time": hhmm, "timezone": timezone_name, "enabled": True}
    if lowered.startswith("periodic "):
        parts = value.split()
        common._ensure(len(parts) == 2, 422, "invalid_schedule", "Periodic schedules must use `periodic <duration>`", schedule=value)
        every = parts[1].strip().lower()
        interval_minutes = _duration_to_minutes(every)
        return {"kind": "periodic", "every": every, "interval_minutes": interval_minutes, "timezone": timezone_name, "enabled": True}
    common._ensure(bool(CRON_PATTERN.fullmatch(value)), 422, "invalid_schedule", "Schedule must use a supported schedule syntax or cron expression", schedule=value)
    validate_cron_expression(value)
    return {"kind": "cron", "expression": value, "timezone": timezone_name, "enabled": True}


def normalize_schedule_payload(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        return _normalize_schedule_text(raw)

    common._ensure(isinstance(raw, dict), 422, "invalid_schedule", "Schedule must be an object or a legacy schedule string")
    source = dict(raw)
    timezone_name = str(source.get("timezone") or server_time._server_timezone_name())
    enabled = bool(source.get("enabled", True))
    requested_type = str(source.get("type") or source.get("schedule_type") or source.get("kind") or "").strip().lower()

    if requested_type in {"interval"}:
        requested_type = "periodic"

    if requested_type == "cron":
        expression = str(source.get("expression") or "").strip()
        common._ensure(bool(expression), 422, "invalid_schedule", "Cron schedules require expression")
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
            common._ensure(interval_minutes > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0")
            every_value = _format_interval_minutes(interval_minutes)
        common._ensure(source.get("time") in {None, ""} and source.get("start_time") in {None, ""}, 422, "invalid_schedule", "Periodic schedules do not accept time")
        common._ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Periodic schedules do not accept weekdays")
        common._ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Periodic schedules do not accept day_of_month")
        return {
            "kind": "periodic",
            "every": every_value,
            "interval_minutes": int(interval_minutes),
            "timezone": timezone_name,
            "enabled": enabled,
        }

    time_value = str(source.get("time") or source.get("start_time") or "").strip()
    common._ensure(bool(TIME_PATTERN.fullmatch(time_value)), 422, "invalid_schedule", "Schedules with calendar times must use strict HH:MM", time=time_value)

    if requested_type == "daily":
        common._ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Daily schedules do not accept weekdays")
        common._ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Daily schedules do not accept day_of_month")
        return {"kind": "daily", "time": time_value, "timezone": timezone_name, "enabled": enabled}

    if requested_type == "weekly":
        days = source.get("days") if source.get("days") is not None else source.get("weekdays")
        if isinstance(days, str):
            days = days.split(",")
        normalized_days = _normalize_day_list(days or [])
        common._ensure(bool(normalized_days), 422, "invalid_schedule", "Weekly schedules require at least one weekday")
        common._ensure(source.get("day_of_month") in {None, ""}, 422, "invalid_schedule", "Weekly schedules do not accept day_of_month")
        return {"kind": "weekly", "weekdays": normalized_days, "time": time_value, "timezone": timezone_name, "enabled": enabled}

    if requested_type == "monthly":
        try:
            day_of_month = int(source.get("day_of_month"))
        except (TypeError, ValueError) as exc:
            raise api_error(422, "invalid_schedule", "Monthly schedules require day_of_month") from exc
        common._ensure(1 <= day_of_month <= 31, 422, "invalid_schedule", "Monthly schedules require day_of_month from 1 to 31")
        common._ensure(not source.get("days") and not source.get("weekdays"), 422, "invalid_schedule", "Monthly schedules do not accept weekdays")
        return {"kind": "monthly", "day_of_month": day_of_month, "time": time_value, "timezone": timezone_name, "enabled": enabled}

    raise api_error(422, "invalid_schedule", "Schedule type must be one of: daily, weekly, monthly, periodic", schedule_type=requested_type or None)


def _schedule_dto(schedule: dict[str, Any] | None) -> dict[str, Any] | None:
    if not schedule:
        return None
    kind = str(schedule.get("kind") or "")
    enabled = bool(schedule.get("enabled", True))
    timezone_name = server_time._effective_timezone_name(schedule.get("timezone"))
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
    return common._json_clone(schedule)


def _render_schedule_summary(schedule: dict[str, Any] | None) -> str | None:
    if not schedule:
        return None
    timezone_name = server_time._effective_timezone_name(schedule.get("timezone"))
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
    common._ensure(bool(TIME_PATTERN.fullmatch(value)), 422, "invalid_time", "Time must use strict HH:MM", value=value)
    hour, minute = value.split(":", 1)
    return int(hour), int(minute)


def _localize(dt_value: datetime, schedule: dict[str, Any]) -> datetime:
    return dt_value.astimezone(server_time._load_timezone(str(schedule.get("timezone") or server_time._server_timezone_name())))


def _cron_field_values(field: str, *, minimum: int, maximum: int, names: dict[str, int] | None = None) -> set[int]:
    result: set[int] = set()
    aliases = names or {}

    def parse_value(raw: str) -> int:
        if raw in aliases:
            return aliases[raw]
        common._ensure(raw.isdigit(), 422, "invalid_schedule", "Cron field value must be numeric", field=field, value=raw)
        return int(raw)

    for part in field.split(","):
        piece = part.strip().lower()
        common._ensure(bool(piece), 422, "invalid_schedule", "Invalid cron field", field=field)
        step = 1
        if "/" in piece:
            base, step_value = piece.split("/", 1)
            piece = base
            common._ensure(step_value.isdigit() and int(step_value) > 0, 422, "invalid_schedule", "Cron step must be a positive integer", field=field)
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
        common._ensure(minimum <= start <= maximum, 422, "invalid_schedule", "Cron field value is out of range", field=field, value=start)
        common._ensure(minimum <= end <= maximum or (names is CRON_WEEKDAY_NAMES and end == 0), 422, "invalid_schedule", "Cron field value is out of range", field=field, value=end)
        if names is CRON_WEEKDAY_NAMES and start > end and end == 0:
            span = list(range(start, maximum + 1, step))
            span.extend(range(minimum, end + 1, step))
        else:
            common._ensure(start <= end, 422, "invalid_schedule", "Cron field range is invalid", field=field, start=start, end=end)
            span = list(range(start, end + 1, step))
        result.update(span)
    return result


def validate_cron_expression(expression: str) -> None:
    parts = expression.split()
    common._ensure(len(parts) == 5, 422, "invalid_schedule", "Cron expressions must use five fields", schedule=expression)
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
        for offset in range(8):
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
        common._ensure(day_of_month >= 1, 422, "invalid_schedule", "Monthly schedules require day_of_month >= 1")
        year = local_after.year
        month = local_after.month
        for _ in range(14):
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
        common._ensure(interval > 0, 422, "invalid_schedule", "Periodic schedules require interval_minutes > 0")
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
        limit = probe + timedelta(days=CRON_SEARCH_DAYS)
        while probe <= limit:
            cron_weekday = (probe.weekday() + 1) % 7
            if probe.day not in day_values or probe.month not in month_values or cron_weekday not in weekday_values:
                probe = (probe + timedelta(days=1)).replace(hour=0, minute=0, fold=local_after.fold)
                continue
            if probe.minute in minute_values and probe.hour in hour_values:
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
