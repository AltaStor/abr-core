# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import calendar
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from python.srv.plugins.vcenter import disk_transport
from python.srv.services import (
    audit_service,
    clock_guard,
    config_backups,
    notification_detectors,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.inventory_backup import job_settings as inventory_backup_settings
from python.srv.services.backup_copy import (
    create_copy_sessions,
    has_no_source_left,
    missing_copy_sources,
    no_source_left_message,
)
from python.srv.services.engine import (
    chain_verify,
    job_records,
    job_start,
    job_views,
    replication_session,
    replication_settings,
    schedules,
    session_records,
)

from .mongo_db_wrapper import (
    HYPERVISORS,
    JOBS,
    RESOURCES_BY_HV,
    TASK_LOCK,
    TASKS,
    catalog_records,
    persist_task,
    update_job,
)
from .server_defaults import env_int
from .time_zones import load_zone
from .utils import utc_now

logger = logging.getLogger(__name__)
WEEKDAY_INDEX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _default_running_task_timeout_seconds() -> int:
    return env_int("BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS")


MIGRATION_SECONDS = 86400
MIGRATION_DELAY_SECONDS = 60


class JobScheduler:
    def __init__(self, poll_interval_seconds: float = 5.0) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        self._poll_interval_seconds = poll_interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._access_lock_sweep: threading.Thread | None = None
        self._access_lock_sweep_at = time.monotonic()
        self._deletion_sweep: threading.Thread | None = None
        self._deletion_sweep_at = float("-inf")
        self._definitions_writer: threading.Thread | None = None
        self._definitions_at = time.monotonic()
        self._migration: threading.Thread | None = None
        # The first pass over the older sessions runs shortly after the start, then once a day
        self._migration_at = time.monotonic() - MIGRATION_SECONDS + MIGRATION_DELAY_SECONDS
        self._history_sweep: threading.Thread | None = None
        self._history_sweep_seconds = env_int("BACKUPSERVER_HISTORY_PURGE_SECONDS")
        self._history_sweep_at = (
            time.monotonic() + env_int("BACKUPSERVER_HISTORY_PURGE_DELAY_SECONDS", minimum=0) - self._history_sweep_seconds
        )
        self._reported_clock_anomalies: dict[str, str] = {}
        self._job_errors: dict[str, str] = {}
        # The open sessions of each job, as the pass found them
        self._open_sessions: dict[str, list[dict[str, Any]]] = {}
        self._skipped_schedules: set[tuple[str | None, str]] = set()

    def start(self) -> None:
        if self._thread is not None:
            logger.debug("JobScheduler is already running.")
            return
        logger.info("Starting JobScheduler with %.1fs poll interval.", self._poll_interval_seconds)
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="job-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        logger.info("Stopping JobScheduler...")
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self._poll_interval_seconds * 2, 1.0))
            self._thread = None
        logger.info("JobScheduler stopped successfully.")

    def _poll_loop(self) -> None:
        logger.debug("Job scheduler thread started.")
        while not self._stop_event.is_set():
            try:
                clock_guard.tick()
            except Exception as exc:
                logger.exception("Could not check the server clock: %s", exc)
            try:
                self._dispatch_due_jobs()
            except Exception as exc:
                logger.exception("Unexpected error in job scheduler loop: %s", exc)
            try:
                from python.srv.services.backup_retries import start_due_retries

                start_due_retries()
            except Exception:
                logger.exception("Could not start the due retries of failed backups")
            try:
                self._retry_access_locks()
            except Exception as exc:
                logger.exception("Could not start the relocation block retry: %s", exc)
            try:
                self._retry_pending_deletions()
            except Exception:
                logger.exception("Could not start the retry of restore points waiting for deletion")
            try:
                self._write_job_definitions()
            except Exception:
                logger.exception("Could not start the writing of the job definitions")
            try:
                self._migrate_manifests()
            except Exception:
                logger.exception("Could not start the migration of older sessions")
            try:
                self._clean_history()
            except Exception:
                logger.exception("Could not start the clean-up of old history")
            finally:
                self._stop_event.wait(self._poll_interval_seconds)
        logger.debug("Job scheduler thread exiting.")

    def _retry_access_locks(self) -> None:
        now = time.monotonic()
        if now - self._access_lock_sweep_at < env_int("BACKUPSERVER_ACCESS_LOCK_RETRY_SECONDS"):
            return
        if self._access_lock_sweep is not None and self._access_lock_sweep.is_alive():
            return
        self._access_lock_sweep_at = now
        from python.srv.services.backup_catalog import release_pending_access_locks

        self._access_lock_sweep = threading.Thread(
            target=release_pending_access_locks,
            name="access-lock-retry",
            daemon=True,
        )
        self._access_lock_sweep.start()

    def _retry_pending_deletions(self) -> None:
        now = time.monotonic()
        if now - self._deletion_sweep_at < env_int("BACKUPSERVER_DELETE_RETRY_SECONDS"):
            return
        if self._deletion_sweep is not None and self._deletion_sweep.is_alive():
            return
        self._deletion_sweep_at = now
        from python.srv.services.engine import chain_deletion

        self._deletion_sweep = threading.Thread(
            target=chain_deletion.sweep_deletions,
            name="pending-deletion-retry",
            daemon=True,
        )
        self._deletion_sweep.start()

    def _write_job_definitions(self) -> None:
        """Look once a minute whether the job definitions are due in a repository, and write them in the background."""
        now = time.monotonic()
        if now - self._definitions_at < env_int("BACKUPSERVER_JOB_DEFINITIONS_CHECK_SECONDS"):
            return
        if self._definitions_writer is not None and self._definitions_writer.is_alive():
            return
        self._definitions_at = now
        from python.srv.services import repository_catalog

        if not repository_catalog.due_repositories():
            return
        self._definitions_writer = threading.Thread(
            target=repository_catalog.write_due_job_definitions, name="job-definitions", daemon=True
        )
        self._definitions_writer.start()

    def _migrate_manifests(self) -> None:
        """Give sessions written by older servers their manifest.abrm: daily, and soon after a rebuild or import."""
        from python.srv.services import session_manifests

        if self._migration is not None and self._migration.is_alive():
            return
        now = time.monotonic()
        if not session_manifests.MIGRATION_REQUESTED.is_set() and now - self._migration_at < MIGRATION_SECONDS:
            return
        self._migration_at = now
        self._migration = threading.Thread(
            target=session_manifests.migrate_all_repositories, name="manifest-migration", daemon=True
        )
        self._migration.start()

    def _clean_history(self) -> None:
        from python.srv.services import history_retention

        if self._history_sweep is not None and self._history_sweep.is_alive():
            return
        now = time.monotonic()
        if not history_retention.sweep_requested() and now - self._history_sweep_at < self._history_sweep_seconds:
            return
        history_retention.take_sweep_request()
        self._history_sweep_at = now
        self._history_sweep = threading.Thread(
            target=history_retention.sweep_history, name="history-clean-up", daemon=True
        )
        self._history_sweep.start()

    def _dispatch_due_jobs(self) -> None:
        now = datetime.fromisoformat(utc_now())
        jobs = sorted(catalog_records(JOBS), key=lambda item: str(item.get("created_at", "")))
        self._report_clock_anomalies(jobs)
        self._open_sessions = session_records.open_sessions_by_job()
        for listed in jobs:
            # Starting the jobs before this one takes time, in which it may have been edited or removed
            job = dict(JOBS.get(str(listed.get("id") or "")) or {})
            if not job:
                continue
            try:
                self._dispatch_due_job(job, now)
            except Exception as exc:
                self._note_job_error(job, exc)
            else:
                self._note_job_error(job, None)
        self._job_errors = {job_id: error for job_id, error in self._job_errors.items() if job_id in JOBS}

    def _note_job_error(self, job: dict[str, Any], exc: Exception | None) -> None:
        """Keep on the job why it could not be handled, and log it once. The other jobs go on."""
        job_id = str(job["id"])
        error = f"{getattr(exc, 'message', '') or exc}" or type(exc).__name__ if exc is not None else None
        if error != self._job_errors.get(job_id):
            if error is not None:
                logger.error("The scheduler could not handle job '%s' (%s): %s", job.get("name"), job_id, error, exc_info=exc)
                self._job_errors[job_id] = error
            else:
                logger.info("The scheduler handles job '%s' (%s) again.", job.get("name"), job_id)
                self._job_errors.pop(job_id, None)
        if job.get("last_scheduler_error") == error:
            return
        try:
            update_job(job_id, lambda current: {**current, "last_scheduler_error": error})
        except Exception as save_error:
            logger.debug("Could not keep the scheduler error of job '%s': %s", job_id, save_error)

    def _dispatch_due_job(self, job: dict[str, Any], now: datetime) -> None:
        if str(job.get("job_type") or "") == replication_settings.REPLICATION_JOB_TYPE:
            self._dispatch_replication(job, now)
            return
        if config_backups.is_config_backup_job(job):
            self._dispatch_config_backup(job, now)
            return
        if inventory_backup_settings.is_inventory_backup_job(job):
            self._dispatch_inventory_backup(job, now)
            return
        if not self._is_supported_backup_job(job):
            return

        if self._has_pending_task(job, now) or chain_verify.job_verify_running(str(job["id"])):
            return

        normalized_job = job_records.normalize_job_record(job)
        due_slots = self._due_slots(normalized_job, job, now)
        if due_slots and self._started_meanwhile(job, now):
            return
        if not due_slots:
            self._dispatch_due_verify(job, normalized_job, now)
            return

        run_id = str(uuid4())
        if normalized_job.get("job_type") == "backup-copy":
            missing = missing_copy_sources(normalized_job)
            if has_no_source_left(normalized_job, missing):
                message = no_source_left_message(normalized_job, missing)
                now_text = utc_now()
                self._record_run(
                    job,
                    due_slots,
                    {
                        "last_run_at": now_text,
                        "last_run": {"id": run_id, "trigger": "schedule", "started_at": now_text, "session_ids": [], "error": message},
                        "updated_at": now_text,
                    },
                )
                logger.warning("Scheduled run of backup copy job '%s' failed: %s", job["id"], message)
                audit_service.record_server_start(
                    function_id="job.start",
                    target=audit_service.job_target(normalized_job),
                    trigger="schedule",
                    error={"code": "backup_copy_no_source", "message": message},
                    details={"schedule": due_slots[0][1]},
                )
                return
            tasks = create_copy_sessions(
                normalized_job, trigger="schedule", run_id=run_id, scheduled_type=due_slots[0][1], include_idle=True
            )
        else:
            tasks = self._create_scheduled_tasks(normalized_job, scheduled_type=due_slots[0][1], run_id=run_id)
        if not tasks:
            self._record_run(job, due_slots, {"updated_at": utc_now()})
            return

        self._record_run(job, due_slots, self._run_fields(tasks, run_id, "schedule"))
        audit_service.record_server_start(
            function_id="job.start",
            target=audit_service.job_target(normalized_job),
            trigger="schedule",
            session_ids=[task["id"] for task in tasks],
            details={"schedule": due_slots[0][1]},
        )
        logger.info(
            "Scheduled job '%s' enqueued %d task(s); last task is '%s'.",
            job["id"],
            len(tasks),
            tasks[-1]["id"],
        )

    def _dispatch_due_verify(self, job: dict[str, Any], normalized_job: dict[str, Any], now: datetime) -> None:
        schedule = normalized_job.get("verify_schedule")
        if not isinstance(schedule, dict) or not bool(schedule.get("enabled", True)):
            return
        job_id = str(job["id"])
        due_at = _parse_timestamp(job.get("verify_next_run_at"))
        if due_at is not None and now < due_at:
            return

        def advance(current: dict[str, Any]) -> dict[str, Any] | None:
            if current.get("verify_next_run_at") != job.get("verify_next_run_at") or current.get("verify_schedule") != job.get("verify_schedule"):
                return None
            if due_at is None:
                planned = normalized_job.get("verify_next_run_at")
            else:
                planned = schedules.schedule_next_run(schedule, after=now).isoformat()
            return {**current, "verify_next_run_at": planned} if planned else None

        if update_job(job_id, advance) is None or due_at is None:
            return
        try:
            run = chain_verify.run_job_verify(job_id, trigger="schedule")
        except Exception:
            logger.exception("Job '%s' could not start its scheduled verify run", job_id)
            return
        if run is not None:
            logger.info("Job '%s' started scheduled verify run %s (%s).", job_id, run["run"], run["scope"])

    def _dispatch_replication(self, job: dict[str, Any], now: datetime) -> None:
        job_id = str(job["id"])
        normalized_job = job_records.normalize_job_record(job)
        request = replication_session.pending_request(normalized_job)
        if not normalized_job.get("enabled"):
            if request is not None:
                replication_session.drop_request(job_id, "the replication job is disabled")
            return
        if self._has_pending_task(job, now):
            return
        due_slots = self._due_slots(normalized_job, job, now) if self._schedule_can_fire(normalized_job.get("schedule")) else []
        if (not due_slots and request is None) or self._started_meanwhile(job, now):
            return
        run_id = str(uuid4())
        trigger = "schedule" if due_slots else str(request.get("trigger") or "pending")
        task = replication_session.create_replication_session(normalized_job, trigger=trigger, run_id=run_id)
        self._record_run(job, due_slots, self._run_fields([task], run_id, trigger))
        audit_service.record_server_start(
            function_id="job.start",
            target=audit_service.job_target(normalized_job),
            trigger=trigger,
            session_ids=[task["id"]],
            details={"schedule": due_slots[0][1]} if due_slots else None,
        )
        logger.info("Replication job '%s' started session '%s' (trigger %s).", job_id, task["id"], trigger)

    def _dispatch_config_backup(self, job: dict[str, Any], now: datetime) -> None:
        self._dispatch_catalog_job(job, now, config_backups.create_config_backup_session, "Config-backup")

    def _dispatch_inventory_backup(self, job: dict[str, Any], now: datetime) -> None:
        from python.srv.services.inventory_backup import job as inventory_backup_job

        self._dispatch_catalog_job(job, now, inventory_backup_job.create_inventory_backup_session, "Inventory-backup")

    def _dispatch_catalog_job(self, job: dict[str, Any], now: datetime, create_session: Any, label: str) -> None:
        """Start a job that has one session and no VM of its own, once for each due slot."""
        job_id = str(job["id"])
        normalized_job = job_records.normalize_job_record(job)
        if not normalized_job.get("enabled") or self._has_pending_task(job, now):
            return
        if not self._schedule_can_fire(normalized_job.get("schedule")):
            return
        due_slots = self._due_slots(normalized_job, job, now)
        if not due_slots or self._started_meanwhile(job, now):
            return
        run_id = str(uuid4())
        task = create_session(normalized_job, trigger="schedule", run_id=run_id)
        self._record_run(job, due_slots, self._run_fields([task], run_id, "schedule"))
        audit_service.record_server_start(
            function_id="job.start",
            target=audit_service.job_target(normalized_job),
            trigger="schedule",
            session_ids=[task["id"]],
            details={"schedule": due_slots[0][1]},
        )
        logger.info("%s job '%s' started session '%s'.", label, job_id, task["id"])

    EXECUTION_SLOTS = (
        ("active_full_schedule", "ActiveFull", "active_full_next_run_at"),
        ("synthetic_full_schedule", "SyntheticFull", "synthetic_full_next_run_at"),
        ("schedule", "Incremental", "next_incremental_run_at"),
    )

    def _due_slots(
        self, normalized_job: dict[str, Any], job: dict[str, Any], now: datetime
    ) -> list[tuple[str, str, str, dict[str, Any]]]:
        due: list[tuple[str, str, str, dict[str, Any]]] = []
        for schedule_key, execution_type, next_run_key in self.EXECUTION_SLOTS:
            schedule = normalized_job.get(schedule_key)
            if not isinstance(schedule, dict) or not bool(schedule.get("enabled", True)):
                continue
            next_run_at = self._slot_next_run_at(job, schedule, next_run_key, now)
            if next_run_at is None or now < next_run_at:
                continue
            due.append((schedule_key, execution_type, next_run_key, schedule))
        return due

    def _slot_next_run_at(
        self, job: dict[str, Any], schedule: dict[str, Any], next_run_key: str, now: datetime
    ) -> datetime | None:
        stored = _parse_timestamp(job_records.stored_slot_next_run(job, next_run_key))
        if stored is not None:
            return self._trusted_slot_next_run(job, schedule, next_run_key, stored, now)
        base = _parse_timestamp(job.get("last_scheduled_at")) or _parse_timestamp(job.get("created_at"))
        if base is None:
            return None
        try:
            computed = self._compute_next_run_after(schedule, base)
        except (ApiError, ValueError) as exc:
            if (job.get("id"), next_run_key) not in self._skipped_schedules:
                self._skipped_schedules.add((job.get("id"), next_run_key))
                logger.warning("Skipping schedule of job '%s': %s", job.get("id"), getattr(exc, "message", "") or exc)
            return None
        self._skipped_schedules.discard((job.get("id"), next_run_key))
        self._save_next_run(job, next_run_key, computed)
        return computed

    def _trusted_slot_next_run(
        self,
        job: dict[str, Any],
        schedule: dict[str, Any],
        next_run_key: str,
        stored: datetime,
        now: datetime,
    ) -> datetime:
        try:
            soonest = self._compute_next_run_after(schedule, now)
            latest = schedules.schedule_latest_next_run(schedule, until=now)
        except (ApiError, ValueError):
            return stored
        if stored <= latest:
            return stored
        logger.warning(
            "Job '%s' had %s set to %s, later than the next run its schedule allows from %s. That value was "
            "written while this server's clock was ahead, so it is recomputed to %s; the runs due in between "
            "did not happen.",
            job.get("id"),
            next_run_key,
            stored.isoformat(),
            now.isoformat(),
            soonest.isoformat(),
        )
        self._save_next_run(job, next_run_key, soonest)
        return soonest

    def _save_next_run(self, job: dict[str, Any], next_run_key: str, moment: datetime) -> None:
        """Set the next run of a slot in job, and in the stored job unless an edit has changed it there since."""
        seen = job_records.stored_slot_next_run(job, next_run_key)
        job[next_run_key] = moment.isoformat()

        def change(current: dict[str, Any]) -> dict[str, Any] | None:
            if not job_records._job_is_enabled(current) or job_records.stored_slot_next_run(current, next_run_key) != seen:
                return None
            return {**current, next_run_key: job[next_run_key], "status": "active", "updated_at": utc_now()}

        update_job(str(job["id"]), change)

    @staticmethod
    def _run_fields(tasks: list[dict[str, Any]], run_id: str, trigger: str) -> dict[str, Any]:
        last = tasks[-1]
        return {
            "last_task_id": last["id"],
            "last_session_id": last["id"],
            "last_run_at": last["created_at"],
            "last_run": job_records.job_run_record(
                run_id, trigger=trigger, started_at=tasks[0]["created_at"], session_ids=[task["id"] for task in tasks]
            ),
            "updated_at": last["created_at"],
            "last_scheduler_error": None,
        }

    def _record_run(
        self, job: dict[str, Any], due_slots: list[tuple[str, str, str, dict[str, Any]]], fields: dict[str, Any]
    ) -> None:
        """Save a run the scheduler started from job, on top of an edit made while it was starting."""

        def change(current: dict[str, Any]) -> dict[str, Any]:
            changed = {**current, **self._advanced_slots(current, job, due_slots), **fields}
            if due_slots and fields.get("last_task_id"):
                changed["last_scheduled_at"] = fields["last_run_at"]
            if due_slots and job_records._job_is_enabled(current):
                changed["status"] = "active"
            return changed

        update_job(str(job["id"]), change)

    def _advanced_slots(
        self, current: dict[str, Any], started_from: dict[str, Any], due_slots: list[tuple[str, str, str, dict[str, Any]]]
    ) -> dict[str, str | None]:
        """The next runs of the slots that fired, from the schedules the job has now.

        A slot whose next run is no longer the one that fired was edited since, and keeps what the edit gave it."""
        fired_at = datetime.fromisoformat(utc_now())
        schedules_now = job_records.normalize_job_record(current)
        advanced: dict[str, str | None] = {}
        for schedule_key, _execution_type, next_run_key, _schedule in due_slots:
            fired = job_records.stored_slot_next_run(started_from, next_run_key)
            if job_records.stored_slot_next_run(current, next_run_key) != fired:
                continue
            schedule = schedules_now.get(schedule_key)
            try:
                runs = job_records._schedule_runs(schedule)
                advanced[next_run_key] = self._compute_next_run_after(schedule, fired_at).isoformat() if runs else None
            except (ApiError, ValueError):
                advanced[next_run_key] = None
        return advanced

    SCHEDULE_KINDS = frozenset({"cron", "daily", "weekly", "monthly", "periodic"})

    @classmethod
    def _schedule_can_fire(cls, schedule: Any) -> bool:
        if not isinstance(schedule, dict):
            return False
        if not bool(schedule.get("enabled", True)):
            return False
        return schedule.get("kind") in cls.SCHEDULE_KINDS

    def _report_clock_anomalies(self, jobs: list[dict[str, Any]]) -> None:
        reported: dict[str, str] = {}
        for job in jobs:
            job_id = str(job.get("id") or "")
            anomalies = job_views.job_clock_anomalies(job)
            if not job_id or not anomalies:
                continue
            reported[job_id] = str(job.get("last_run_at") or "")
            if self._reported_clock_anomalies.get(job_id) == reported[job_id]:
                continue
            for anomaly in anomalies:
                logger.warning("Job '%s' (%s): %s", job.get("name"), job_id, anomaly.get("message"))
        self._reported_clock_anomalies = reported

    def _is_supported_backup_job(self, job: dict[str, Any]) -> bool:
        normalized_job = job_records.normalize_job_record(job)
        if normalized_job.get("job_type") not in ("backup", "backup-copy"):
            return False
        if normalized_job.get("job_type") == "backup" and not normalized_job.get("inventory_id"):
            return False
        if not normalized_job.get("enabled"):
            return False
        return any(
            self._schedule_can_fire(normalized_job.get(schedule_key))
            for schedule_key, _execution_type, _next_run_key in self.EXECUTION_SLOTS
        ) or self._schedule_can_fire(normalized_job.get("verify_schedule"))

    def _get_interval_minutes(self, job: dict[str, Any]) -> int:
        schedule = job.get("schedule", {})
        interval = schedule.get("interval_minutes")
        if not isinstance(interval, int) or interval <= 0:
            raise ValueError(f"Scheduled job {job.get('id')} is missing a valid interval_minutes value")
        return interval

    def _schedule_timezone(self, schedule: dict[str, Any]) -> ZoneInfo:
        name = str(schedule.get("timezone") or "UTC")
        try:
            return load_zone(name)
        except ZoneInfoNotFoundError:
            logger.warning("Unknown schedule timezone %r; falling back to UTC.", name)
            return ZoneInfo("UTC")

    def _parse_start_time(self, schedule: dict[str, Any]) -> tuple[int, int]:
        value = schedule.get("start_time")
        if not isinstance(value, str) or ":" not in value:
            raise ValueError("Scheduled job is missing a valid start_time")
        hour, minute = value.split(":", 1)
        return int(hour), int(minute)

    def _next_daily_after(self, schedule: dict[str, Any], base: datetime) -> datetime:
        tz = self._schedule_timezone(schedule)
        hour, minute = self._parse_start_time(schedule)
        base_local = base.astimezone(tz)
        candidate = base_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= base_local:
            candidate += timedelta(days=1)
        return candidate.astimezone(timezone.utc)

    def _next_weekly_after(self, schedule: dict[str, Any], base: datetime) -> datetime:
        tz = self._schedule_timezone(schedule)
        hour, minute = self._parse_start_time(schedule)
        weekdays = schedule.get("weekdays")
        if not isinstance(weekdays, list) or not weekdays:
            raise ValueError("Weekly schedule is missing weekdays")
        wanted = sorted(WEEKDAY_INDEX[str(day)] for day in weekdays if str(day) in WEEKDAY_INDEX)
        if not wanted:
            raise ValueError("Weekly schedule has no valid weekdays")
        base_local = base.astimezone(tz)
        for offset in range(0, 8):
            candidate_date = base_local.date() + timedelta(days=offset)
            if candidate_date.weekday() not in wanted:
                continue
            candidate = datetime.combine(candidate_date, datetime.min.time(), tzinfo=tz).replace(
                hour=hour,
                minute=minute,
            )
            if candidate > base_local:
                return candidate.astimezone(timezone.utc)
        raise ValueError("Unable to compute next weekly run")

    def _next_monthly_after(self, schedule: dict[str, Any], base: datetime) -> datetime:
        tz = self._schedule_timezone(schedule)
        hour, minute = self._parse_start_time(schedule)
        day_of_month = schedule.get("day_of_month")
        if not isinstance(day_of_month, int) or day_of_month < 1:
            raise ValueError("Monthly schedule is missing day_of_month")
        base_local = base.astimezone(tz)
        year = base_local.year
        month = base_local.month
        for _ in range(0, 14):
            last_day = calendar.monthrange(year, month)[1]
            day = min(day_of_month, last_day)
            candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
            if candidate > base_local:
                return candidate.astimezone(timezone.utc)
            month += 1
            if month > 12:
                month = 1
                year += 1
        raise ValueError("Unable to compute next monthly run")

    def _compute_next_run_after(self, schedule: dict[str, Any], base: datetime) -> datetime:
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        else:
            base = base.astimezone(timezone.utc)
        return schedules.schedule_next_run(schedule, after=base)

    def _resolve_running_task_timeout_seconds(self, job: dict[str, Any]) -> int:
        parameters = self._build_task_parameters(job)
        raw_value = parameters.get("tool_timeout_seconds")
        if raw_value in (None, ""):
            return _default_running_task_timeout_seconds()
        try:
            timeout_seconds = int(raw_value)
        except (TypeError, ValueError):
            logger.warning(
                "Scheduled job '%s' has invalid task_parameters.tool_timeout_seconds=%r; using default.",
                job.get("id"),
                raw_value,
            )
            return _default_running_task_timeout_seconds()
        if timeout_seconds <= 0:
            logger.warning(
                "Scheduled job '%s' has non-positive task_parameters.tool_timeout_seconds=%r; using default.",
                job.get("id"),
                raw_value,
            )
            return _default_running_task_timeout_seconds()
        return timeout_seconds

    def _mark_stale_task_failed(
        self,
        job: dict[str, Any],
        task: dict[str, Any],
        *,
        now: datetime,
        reason: str,
    ) -> None:
        with TASK_LOCK:
            stored = TASKS.get(str(task.get("id") or ""))
            if not isinstance(stored, dict) or stored.get("status") != "running":
                return
            result = {**(stored.get("result") if isinstance(stored.get("result"), dict) else {})}
            result.update(message=reason, finished_at=now.isoformat())
            failed = {**stored, "status": "failed", "result": result, "updated_at": now.isoformat()}
            persist_task(failed)
        logger.warning("Marked stale task '%s' from job '%s' as failed: %s", failed.get("id"), job.get("id"), reason)
        notification_detectors.task_finished(failed)

    def _started_meanwhile(self, job: dict[str, Any], now: datetime) -> bool:
        """Whether a job that is due now has got a session since the pass looked at all of them."""
        self._open_sessions = session_records.open_sessions_by_job()
        return self._has_pending_task(job, now)

    def _has_pending_task(self, job: dict[str, Any], now: datetime) -> bool:
        from python.srv.core.task_pool import task_in_flight

        found = self._open_sessions.get(str(job["id"]))
        if not found:
            return False
        running_timeout_seconds = self._resolve_running_task_timeout_seconds(job)
        for listed in found:
            task = TASKS.get(str(listed.get("id") or "")) or {}
            status = task.get("status")
            if status == "queued":
                return True
            if status != "running":
                continue
            if task_in_flight(str(task.get("id") or "")):
                return True

            updated_at = _parse_timestamp(task.get("updated_at")) or _parse_timestamp(task.get("created_at"))
            if updated_at is None:
                self._mark_stale_task_failed(
                    job,
                    task,
                    now=now,
                    reason="Task had invalid timestamps and was recovered by the scheduler.",
                )
                continue

            age_seconds = max((now - updated_at).total_seconds(), 0.0)
            if age_seconds > running_timeout_seconds:
                self._mark_stale_task_failed(
                    job,
                    task,
                    now=now,
                    reason=(
                        f"Task exceeded the scheduler running timeout of {running_timeout_seconds} seconds "
                        f"without progress and was marked failed."
                    ),
                )
                continue
            return True
        return False

    def _resolve_task_targets(self, job: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
        normalized_job = job_records.normalize_job_record(job)
        hypervisor_id = str(normalized_job.get("inventory_id") or "")
        metadata = job.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}

        resource_type = str(metadata.get("resource_type") or "virtual_machine")
        if resource_type != "virtual_machine":
            logger.warning(
                "Skipping scheduled job '%s': only virtual_machine backup schedules are supported right now.",
                job["id"],
            )
            return []

        raw_targets = normalized_job.get("vm_ids") or metadata.get("vm_external_ids")
        if isinstance(raw_targets, list):
            resource_external_ids = [str(item) for item in raw_targets if str(item)]
        else:
            resource_external_id = metadata.get("resource_external_id") or metadata.get("vm_external_id")
            resource_external_ids = [str(resource_external_id)] if isinstance(resource_external_id, str) and resource_external_id else []
        if not resource_external_ids:
            logger.warning(
                "Skipping scheduled job '%s': metadata.vm_external_ids, metadata.vm_external_id, or metadata.resource_external_id is required.",
                job["id"],
            )
            return []

        if hypervisor_id not in HYPERVISORS:
            logger.warning("Skipping scheduled job '%s': hypervisor '%s' not found.", job["id"], hypervisor_id)
            return []

        discovered = RESOURCES_BY_HV.get(hypervisor_id, {})
        stored_names = {
            str(vm_id): str(vm_name)
            for vm_id, vm_name in zip(normalized_job.get("vm_ids") or [], normalized_job.get("vm_names") or [])
        }
        targets: list[tuple[str, str, dict[str, Any]]] = []
        for resource_external_id in resource_external_ids:
            resource = discovered.get((resource_type, resource_external_id))
            if not resource:
                vm_name = stored_names.get(resource_external_id) or resource_external_id
                logger.warning(
                    "Scheduled job '%s': %s %s (%s) is not in the inventory of hypervisor '%s' since its last "
                    "rescan; its session of this run will fail and say why.",
                    job["id"],
                    resource_type,
                    resource_external_id,
                    vm_name,
                    hypervisor_id,
                )
                resource = {"name": vm_name}
            targets.append((resource_type, resource_external_id, resource))

        return targets

    def _build_task_parameters(
        self,
        job: dict[str, Any],
        *,
        vm_name: str = "",
        execution_type: str = "",
        execution_reason: str = "",
        requires_task_id: str | None = None,
    ) -> dict[str, Any]:
        # task_parameters lives at the top level of the job record (see
        # create_backup_job/normalize_job_record in engine/job_create.py and engine/job_records.py) -- metadata is
        # only a fallback for legacy records that predate that field moving
        # out of metadata. Checking metadata alone (the old behavior here)
        # meant every schedule-triggered task silently got parameters={},
        # dropping compression/encryption settings for auto-run backups.
        parameters = job.get("task_parameters")
        if isinstance(parameters, dict):
            parameters = dict(parameters)
        else:
            metadata = job.get("metadata")
            parameters = (
                dict(metadata["task_parameters"])
                if isinstance(metadata, dict) and isinstance(metadata.get("task_parameters"), dict)
                else {}
            )

        if not execution_type:
            return parameters

        parameters.update(
            {
                "repository_id": job.get("repo_id"),
                "repository_name": job.get("repo_name"),
                "vm_name": vm_name,
                "resolved_backup_type": execution_type,
                "resolved_backup_reason": execution_reason,
                "backup_mode_request": (
                    "full" if execution_type in {"ActiveFull", "SyntheticFull"} else "auto"
                ),
                "incremental": execution_type == "Incremental",
                "synthetic_full": execution_type == "SyntheticFull",
                "active_full": execution_type == "ActiveFull",
            }
        )
        for key in disk_transport.SESSION_KEYS:
            parameters.pop(key, None)
        parameters.update(job_records.session_transport_parameters(HYPERVISORS.get(str(job.get("inventory_id") or "")), job))
        if requires_task_id:
            parameters["requires_task_id"] = requires_task_id
        return parameters

    def _create_scheduled_tasks(
        self, job: dict[str, Any], *, scheduled_type: str = "", run_id: str | None = None
    ) -> list[dict[str, Any]]:
        resolved_targets = self._resolve_task_targets(job)
        if not resolved_targets:
            return []

        tasks: list[dict[str, Any]] = []
        for resource_type, resource_external_id, resource in resolved_targets:
            execution_type, execution_reason = job_start.resolve_job_execution(
                job,
                vm_id=resource_external_id,
                force_full=False,
                scheduled_type=scheduled_type or None,
            )
            vm_name = str(resource.get("name") or resource_external_id)
            requires_task_id: str | None = None
            for phase_type, phase_reason in job_start.execution_phases(execution_type, execution_reason):
                now = utc_now()
                task = {
                    "id": str(uuid4()),
                    "job_id": str(job["id"]),
                    "task_type": "backup",
                    "hypervisor_id": str(job.get("inventory_id") or job.get("hypervisor_id")),
                    "resource_type": resource_type,
                    "resource_external_id": resource_external_id,
                    "status": "queued",
                    "trigger": "schedule",
                    "run_id": run_id,
                    "parameters": self._build_task_parameters(
                        job,
                        vm_name=vm_name,
                        execution_type=phase_type,
                        execution_reason=phase_reason,
                        requires_task_id=requires_task_id,
                    ),
                    "result": {
                        "progress": 0,
                        "resolved_backup_type": phase_type,
                        "resolved_backup_reason": phase_reason,
                    },
                    "created_at": now,
                    "updated_at": now,
                    "note": (
                        "Task was enqueued automatically from the job schedule template for "
                        f"{vm_name}."
                    ),
                }
                persist_task(task)
                tasks.append(task)
                requires_task_id = task["id"]
        return tasks
