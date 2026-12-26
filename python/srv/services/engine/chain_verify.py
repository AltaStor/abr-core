# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    CATALOG_LOCK,
    JOBS,
    REPOSITORIES,
    TASK_LOCK,
    TASKS,
    persist_backup,
    persist_job,
    persist_task,
)
from python.srv.core.server_defaults import env_int
from python.srv.core.storage_tool import (
    DiskToolCorruptBackup,
    StorageToolError,
    condense_disk_tool_message,
    is_s3_repository,
    list_disk_tool_backups,
    verify_disk_tool_backup,
)
from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.core.utils import utc_now
from python.srv.services import audit_service, deleted_backups, session_manifests
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    chain_retention,
    common,
    encryption_keys,
    job_records,
    point_records,
    session_records,
)
from python.srv.services.engine.constants import (
    BACKUP_KEEPING_JOB_TYPES,
    POINT_CORRUPT,
    POINTS_LEAVING,
)
from python.srv.services.engine.job_records import DEFAULT_VERIFY_WHOLE_CHAIN_EVERY

LOGGER = logging.getLogger(__name__)

VERIFY_ARTIFACT_TIMEOUT_SECONDS = env_int("ALTASTOR_VERIFY_TIMEOUT_SECONDS")
VERIFY_CONCURRENCY = env_int("ALTASTOR_VERIFY_CONCURRENCY")

HEALTHY_POINT_STATUSES = {"available", "completed", "healthy"}

_VERIFY_RUNS: set[str] = set()
_VERIFY_RUNS_LOCK = threading.Lock()


class RunningChecks:
    """The checks of backups that run now: verify sessions, the verify runs of jobs and the checks of repositories.

    They run outside the task pool, so a server that stops asks them to stop here, and waits for them."""

    def __init__(self) -> None:
        self._ended = threading.Condition()
        self._sessions: list[str | None] = []
        self._server_stops = False

    @contextmanager
    def running(self, session_id: str | None = None) -> Iterator[None]:
        with self._ended:
            self._sessions.append(session_id)
            server_stops = self._server_stops
        try:
            if server_stops and session_id:
                session_records.stop_with_server(session_id)
            yield
        finally:
            with self._ended:
                self._sessions.remove(session_id)
                self._ended.notify_all()

    def server_stops(self) -> bool:
        return self._server_stops

    def ask_to_stop(self) -> None:
        with self._ended:
            self._server_stops = True
            sessions = [session_id for session_id in self._sessions if session_id]
        for session_id in sessions:
            session_records.stop_with_server(session_id)

    def stop_with_server(self, seconds: float) -> bool:
        """Stop the checks and wait up to these seconds for their end. Answers whether all have ended."""
        deadline = time.monotonic() + seconds
        self.ask_to_stop()
        with self._ended:
            ended = self._ended.wait_for(lambda: not self._sessions, max(0.0, deadline - time.monotonic()))
            left = [session_id for session_id in self._sessions if session_id]
            # Another server may start in the same process, as in the tests
            self._server_stops = False
        if not ended:
            LOGGER.warning("The server stops while backups are still being verified: %s", ", ".join(left) or "no session")
        return ended


RUNNING_CHECKS = RunningChecks()


class _VerifyProgressTracker:
    def __init__(self, total_items: int, on_change: Callable[[int], None] | None) -> None:
        self._total = max(int(total_items), 1)
        self._on_change = on_change
        self._lock = threading.Lock()
        self._item_percent: dict[int, int] = {}
        self._published = 0

    def report(self, item_index: int, percent: int) -> None:
        bounded = max(0, min(100, int(percent)))
        with self._lock:
            if self._item_percent.get(item_index, 0) >= bounded:
                return
            self._item_percent[item_index] = bounded
            overall = min(99, sum(self._item_percent.values()) // self._total)
            if overall <= self._published:
                return
            self._published = overall
            callback = self._on_change
        if callback is not None:
            callback(overall)

    def finish_item(self, item_index: int) -> None:
        self.report(item_index, 100)


def verify_backup_chain(
    backup_id: str,
    *,
    encryption_key: str | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    point_ids: set[str] | None = None,
    session_id: str | None = None,
    found_by: str = "backup verify",
) -> dict[str, Any]:
    points = point_records.grouped_backup_points().get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    if point_ids is not None:
        points = [point for point in points if str(point.get("id") or "") in point_ids]
    chain_retention.ensure_points_mounted(points)

    errors, warnings = session_manifests.manifest_findings([point for point in points if point.get("status") not in POINTS_LEAVING])
    work_items: list[tuple[dict[str, Any], dict[str, Any], str]] = []

    for point in points:
        if point.get("status") in POINTS_LEAVING:
            warnings.append(
                {
                    "point_id": point["id"],
                    "message": (
                        f"Restore point is in the recycle bin until {point.get('purge_after')} and is not offered for restore, so it was not verified"
                        if deleted_backups.in_bin(point)
                        else "Restore point is waiting for deletion and is not offered for restore, so it was not verified"
                    ),
                }
            )
            continue
        if point["execution_type"] == "Incremental" and not point.get("parent_point_id"):
            warnings.append({"point_id": point["id"], "message": "Incremental restore point does not have a recorded parent"})

        point_key = str(encryption_key or "").strip() or encryption_keys._resolve_restore_encryption_key(point) or ""
        if not point_key and encryption_keys._point_is_encrypted(point):
            errors.append(
                {
                    "point_id": point["id"],
                    "disk_key": None,
                    "message": (
                        "Restore point is encrypted and no decryption key is available for it, so it cannot be "
                        "restored; the data itself was not checked against a key"
                    ),
                }
            )
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        for disk in artifact.get("disks", []):
            if isinstance(disk, dict):
                work_items.append((point, disk, point_key))

    def _emit(progress: int, message: str) -> None:
        if progress_callback is not None:
            progress_callback({"progress": progress, "message": message})

    total_items = len(work_items)
    checked_artifacts = 0
    canceled = False
    outcomes: dict[str, list[dict[str, Any]]] = {}
    _emit(0, f"Verifying {total_items} backup artifact(s)")

    if work_items:
        tracker = _VerifyProgressTracker(
            total_items,
            lambda overall: _emit(overall, f"Verifying backup artifacts: {overall}%"),
        )
        with ThreadPoolExecutor(max_workers=min(VERIFY_CONCURRENCY, total_items)) as pool:
            futures = {
                pool.submit(
                    _verify_disk_artifact,
                    point,
                    disk,
                    encryption_key=point_key,
                    on_progress=_verify_artifact_progress_reporter(tracker, index),
                    should_cancel=should_cancel,
                ): (point, index)
                for index, (point, disk, point_key) in enumerate(work_items)
            }

            for future in as_completed(futures):
                point, index = futures[future]
                if not canceled and should_cancel is not None and should_cancel():
                    canceled = True
                    for pending in futures:
                        pending.cancel()
                if future.cancelled():
                    continue

                try:
                    result = future.result()
                except ProcessCancelled:
                    canceled = True
                    continue
                except Exception as exc:
                    result = {"disk_key": None, "status": "failed", "message": str(exc)}
                tracker.finish_item(index)
                checked_artifacts += 1
                outcomes.setdefault(str(point["id"]), []).append(result)

                if result["status"] != "ok":
                    errors.append(
                        {
                            "point_id": point["id"],
                            "disk_key": result.get("disk_key"),
                            "message": result["message"],
                            "damaged": result["status"] == "corrupt",
                        }
                    )

    canceled = canceled and checked_artifacts < total_items
    if canceled:
        result_state = "canceled"
    elif errors:
        result_state = "invalid"
    elif warnings:
        result_state = "warning"
    else:
        result_state = "valid"

    report = {
        "id": backup_id,
        "result": result_state,
        "warnings": warnings,
        "errors": errors,
        "checked_restore_points": sum(1 for point in points if point.get("status") not in POINTS_LEAVING),
        "checked_artifacts": checked_artifacts,
        "corrupt": apply_verify_marks(outcomes, session_id=session_id, found_by=found_by),
    }
    if canceled:
        report["canceled"] = True
    _emit(100, _verify_report_summary(report))
    return report


def _damaged_ancestor(point: dict[str, Any], by_id: dict[str, dict[str, Any]], damaged: set[str]) -> str | None:
    seen: set[str] = set()
    parent_id = str(point.get("parent_point_id") or "")
    while parent_id and parent_id in by_id and parent_id not in seen:
        if parent_id in damaged:
            return parent_id
        seen.add(parent_id)
        parent_id = str(by_id[parent_id].get("parent_point_id") or "")
    return None


def apply_verify_marks(
    outcomes: dict[str, list[dict[str, Any]]],
    *,
    session_id: str | None,
    found_by: str,
) -> dict[str, list[str]]:
    summary: dict[str, list[str]] = {"damaged": [], "dependent": [], "cleared": [], "corrupt_now": []}
    if not outcomes:
        return summary
    now = utc_now()
    chains = {
        str(point.get("chain_id") or "")
        for point in point_records.normalized_backup_points()
        if str(point.get("id") or "") in outcomes
    }
    for chain_id in chains:
        points = point_records.grouped_backup_points().get(chain_id, [])
        by_id = {str(point.get("id") or ""): point for point in points}
        cleared_by_check = {
            point_id
            for point_id, results in outcomes.items()
            if point_id in by_id and results and all(result.get("status") == "ok" for result in results)
        }
        found: dict[str, dict[str, Any]] = {}
        damaged: set[str] = set()
        for point_id, point in by_id.items():
            corrupt = [result for result in outcomes.get(point_id) or [] if result.get("status") == "corrupt"]
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if corrupt:
                found[point_id] = corrupt[0]
                damaged.add(point_id)
            elif point.get("status") == POINT_CORRUPT and corruption.get("kind") == "damaged" and point_id not in cleared_by_check:
                damaged.add(point_id)
        for point_id, point in by_id.items():
            status = str(point.get("status") or "available")
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if point_id in damaged:
                if point_id not in found or (status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT):
                    continue
                result = found[point_id]
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "damaged",
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                    "message": str(result.get("message") or ""),
                    "corrupt_ranges": result.get("corrupt_ranges"),
                    "data_ranges": result.get("data_ranges"),
                    **({"foreign_files": True} if result.get("foreign_files") else {}),
                }
                persist_backup(point)
                summary["damaged"].append(point_id)
                LOGGER.warning(
                    "Verification found damaged data in restore point %s of chain %s (%s); it and the restore points "
                    "that build on it are marked corrupt and are not offered for restore",
                    point_id,
                    chain_id,
                    condense_disk_tool_message(str(result.get("message") or "")) or "damaged data",
                )
                continue
            ancestor = _damaged_ancestor(point, by_id, damaged)
            if ancestor:
                if status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT:
                    continue
                if status == POINT_CORRUPT and corruption.get("damaged_point_id") == ancestor:
                    continue
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "dependent",
                    "damaged_point_id": ancestor,
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                }
                persist_backup(point)
                summary["dependent"].append(point_id)
                continue
            if status != POINT_CORRUPT:
                continue
            if corruption.get("kind") == "damaged" and point_id not in cleared_by_check:
                continue
            point["status"] = "available"
            point["corruption"] = None
            persist_backup(point)
            summary["cleared"].append(point_id)
            LOGGER.info("Verification found restore point %s of chain %s intact again; it is no longer marked corrupt", point_id, chain_id)
        summary["corrupt_now"].extend(point_id for point_id, point in by_id.items() if point.get("status") == POINT_CORRUPT)
    return summary


def _verify_report_summary(report: dict[str, Any]) -> str:
    checked = int(report.get("checked_artifacts") or 0)
    if report.get("canceled"):
        return f"Verification stopped after {checked} artifact(s)"
    errors = report.get("errors") if isinstance(report.get("errors"), list) else []
    manifests = sum(1 for error in errors if error.get("manifest"))
    if errors and manifests == len(errors):
        return f"The manifest of {manifests} restore point(s) cannot be used by a restore"
    if errors:
        return f"{len(errors) - manifests} of {checked} backup artifact(s) failed verification" + (f", and the manifest of {manifests} restore point(s) cannot be used" if manifests else "")
    warnings = report.get("warnings") if isinstance(report.get("warnings"), list) else []
    suffix = f" with {len(warnings)} warning(s)" if warnings else ""
    return f"Verified {checked} backup artifact(s) across {report.get('checked_restore_points')} restore point(s){suffix}"


def _verify_artifact_progress_reporter(
    tracker: _VerifyProgressTracker, item_index: int
) -> Callable[[int, int], None]:
    def _report(percent: int, _block_index: int) -> None:
        tracker.report(item_index, percent)

    return _report


def _create_verify_session(
    backup_id: str,
    points: list[dict[str, Any]],
    *,
    job_id: str | None = None,
    trigger: str | None = None,
    scope: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    latest = points[-1] if points else {}
    task = {
        "id": str(uuid4()),
        "job_id": job_id,
        **({"trigger": trigger} if trigger else {}),
        **({"run_id": run_id} if run_id else {}),
        "task_type": "verify",
        "hypervisor_id": None,
        "resource_type": "virtual_machine",
        "resource_external_id": latest.get("vm_id"),
        "status": "running",
        "parameters": {
            "backup_id": backup_id,
            "vm_name": str(latest.get("vm_name") or "").strip() or None,
            "repository_id": latest.get("repository_id"),
            "repository_name": latest.get("repository_name"),
            "job_name": latest.get("job_name"),
            **({"trigger": trigger} if trigger else {}),
            **({"scope": scope} if scope else {}),
        },
        "result": {"progress": 0},
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "logs": [],
    }
    what = {
        "newest_points": f"the newest restore point ({latest.get('id')}) and the points it builds on",
        "whole_chains": "every restore point",
    }.get(str(scope or ""), "")
    session_records._append_task_log(
        task,
        level="info",
        message=f"Started verification of backup {backup_id}" + (f": {what}, {trigger} run of its job's verify schedule" if what else ""),
        component="session",
    )
    persist_task(task)
    return task


def _verify_session_cancel_requested(task_id: str) -> bool:
    with TASK_LOCK:
        task = TASKS.get(task_id)
        return bool(task and task.get("cancel_requested"))


def _run_verify_session(
    backup_id: str,
    task_id: str,
    *,
    encryption_key: str | None = None,
    point_ids: set[str] | None = None,
    found_by: str = "backup verify",
) -> dict[str, Any]:
    with RUNNING_CHECKS.running(task_id):
        return _verify_in_session(backup_id, task_id, encryption_key=encryption_key, point_ids=point_ids, found_by=found_by)


def _verify_in_session(
    backup_id: str, task_id: str, *, encryption_key: str | None, point_ids: set[str] | None, found_by: str
) -> dict[str, Any]:
    try:
        report = verify_backup_chain(
            backup_id,
            encryption_key=encryption_key,
            progress_callback=lambda update: session_records._update_session_result(
                task_id,
                {**update, "log_entry": False},
            ),
            should_cancel=lambda: _verify_session_cancel_requested(task_id),
            point_ids=point_ids,
            session_id=task_id,
            found_by=found_by,
        )
    except ApiError as exc:
        session_records._update_session_result(
            task_id,
            {"progress": 100, "message": str(exc.message), "finished_at": utc_now()},
            status="failed",
        )
        from python.srv.services import notification_detectors

        notification_detectors.verify_refused(dict(TASKS.known(task_id) or {"id": task_id}), backup_id, exc.code, str(exc.message))
        raise
    except Exception as exc:
        LOGGER.exception("Verification of backup '%s' failed", backup_id)
        session_records._update_session_result(
            task_id,
            {"progress": 100, "message": str(exc), "finished_at": utc_now()},
            status="failed",
        )
        raise

    result = {
        "progress": 100,
        "message": _verify_report_summary(report),
        "verify": report,
        "finished_at": utc_now(),
    }
    if report.get("canceled") and session_records.stops_with_server(TASKS.get(task_id) or {}):
        status = "failed"
        session_records.say_server_stopped(result)
    elif report.get("canceled"):
        status = "stopped"
    elif report["result"] == "invalid":
        status = "failed"
    else:
        status = "completed"
    session_records._update_session_result(task_id, result, status=status)
    from python.srv.services import notification_detectors

    notification_detectors.verify_finished(dict(TASKS.known(task_id) or {"id": task_id}), report)
    return report


def job_verify_running(job_id: str) -> bool:
    with _VERIFY_RUNS_LOCK:
        return job_id in _VERIFY_RUNS


def _job_verify_targets(job_id: str) -> list[tuple[str, list[dict[str, Any]]]]:
    targets = []
    for vm_id, repository_id in chain_retention._job_chains(job_id):
        chain_id = point_records._chain_id_for_point(job_id, vm_id, repository_id)
        points = [point for point in point_records.grouped_backup_points().get(chain_id, []) if point.get("status") not in POINTS_LEAVING]
        if points:
            targets.append((chain_id, points))
    return targets


def _record_job_verify(job_id: str, run: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        stored = JOBS.get(job_id)
        if not stored:
            return
        fresh = dict(stored)
        fresh["last_verify"] = {**run, "session_ids": list(run.get("session_ids") or [])}
        persist_job(fresh)


def run_job_verify(job_id: str, *, trigger: str = "schedule") -> dict[str, Any] | None:
    job = job_records.resolve_job(record_id=job_id)
    common._ensure(
        job.get("job_type") in BACKUP_KEEPING_JOB_TYPES,
        422,
        "invalid_job",
        f"{job.get('name')} keeps no restore points of its own to verify",
    )
    with _VERIFY_RUNS_LOCK:
        if job_id in _VERIFY_RUNS:
            return None
        _VERIFY_RUNS.add(job_id)
    try:
        with CATALOG_LOCK:
            stored = JOBS.get(job_id)
            common._ensure(isinstance(stored, dict), 404, "job_not_found", f"Job not found: {job_id}", record_id=job_id)
            fresh = dict(stored)
            run_number = int(fresh.get("verify_runs") or 0) + 1
            every = int(fresh.get("verify_whole_chain_every") or DEFAULT_VERIFY_WHOLE_CHAIN_EVERY)
            run = {
                "id": str(uuid4()),
                "run": run_number,
                "scope": "whole_chains" if run_number % every == 0 else "newest_points",
                "trigger": trigger,
                "started_at": utc_now(),
                "finished_at": None,
                "result": "running",
                "session_ids": [],
            }
            fresh["verify_runs"] = run_number
            fresh["last_verify"] = dict(run)
            persist_job(fresh)
        threading.Thread(target=_run_job_verify, args=(job_id, run), name=f"job-verify-{job_id}", daemon=True).start()
    except Exception:
        with _VERIFY_RUNS_LOCK:
            _VERIFY_RUNS.discard(job_id)
        raise
    LOGGER.info(
        "Job %s starts verify run %d (%s, %s): %s",
        job.get("name"),
        run["run"],
        run["scope"].replace("_", " "),
        trigger,
        "every restore point of each chain" if run["scope"] == "whole_chains" else "the newest restore point of each chain and the points it builds on",
    )
    return run


def newest_restore_path(points: list[dict[str, Any]]) -> set[str]:
    if not points:
        return set()
    by_id = {str(point.get("id") or ""): point for point in points}
    path: list[str] = []
    current: dict[str, Any] | None = points[-1]
    while current is not None and str(current.get("id") or "") not in path:
        path.append(str(current.get("id") or ""))
        if current.get("full_backup") or str(current.get("execution_type") or "") != "Incremental":
            return set(path)
        current = by_id.get(str(current.get("parent_point_id") or ""))
    fulls = [index for index, point in enumerate(points) if point.get("full_backup") or str(point.get("execution_type") or "") != "Incremental"]
    return {str(point.get("id") or "") for point in points[fulls[-1] if fulls else 0 :]}


def _run_job_verify(job_id: str, run: dict[str, Any]) -> None:
    with RUNNING_CHECKS.running():
        _verify_job_chains(job_id, run)


def _verify_job_chains(job_id: str, run: dict[str, Any]) -> None:
    results: list[str] = []
    try:
        name = str((JOBS.get(job_id) or {}).get("name") or job_id)
        for chain_id, points in _job_verify_targets(job_id):
            if RUNNING_CHECKS.server_stops():
                results.append("canceled")
                break
            point_ids = None if run["scope"] == "whole_chains" else newest_restore_path(points)
            task = _create_verify_session(
                chain_id, points, job_id=job_id, trigger=str(run["trigger"]), scope=str(run["scope"]), run_id=str(run["id"])
            )
            run["session_ids"].append(task["id"])
            _record_job_verify(job_id, run)
            audit_service.record_server_start(
                function_id="backup.verify",
                target=audit_service.target_from_path({"backup_id": chain_id}),
                trigger=str(run["trigger"]),
                session_ids=[task["id"]],
                details={"job": audit_service.job_target(JOBS.get(job_id) or {"id": job_id})},
            )
            try:
                report = _run_verify_session(chain_id, str(task["id"]), point_ids=point_ids, found_by=f"the verify schedule of job {name}")
                results.append(str(report.get("result") or ""))
            except ApiError as exc:
                LOGGER.warning("Scheduled verify of chain %s of job %s could not run: %s", chain_id, name, exc.message)
                results.append("invalid")
            except Exception:
                LOGGER.exception("Scheduled verify of chain %s of job %s failed", chain_id, name)
                results.append("invalid")
        if not results:
            run["result"] = "nothing_to_verify"
        elif "invalid" in results:
            run["result"] = "failed"
        elif "canceled" in results:
            run["result"] = "stopped"
        elif "warning" in results:
            run["result"] = "warning"
        else:
            run["result"] = "success"
    except Exception:
        LOGGER.exception("Verify run %s of job %s failed", run.get("id"), job_id)
        run["result"] = "failed"
    finally:
        run["finished_at"] = utc_now()
        _record_job_verify(job_id, run)
        with _VERIFY_RUNS_LOCK:
            _VERIFY_RUNS.discard(job_id)
        LOGGER.info("Verify run %d of job %s finished: %s", run.get("run"), job_id, run.get("result"))


def verify_backup_chain_request(
    backup_id: str, *, wait: bool = True, encryption_key: str | None = None
) -> dict[str, Any]:
    points = point_records.grouped_backup_points().get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)

    chain_retention.ensure_points_mounted(points)
    task = _create_verify_session(backup_id, points)
    task_id = str(task["id"])

    if wait:
        report = _run_verify_session(backup_id, task_id, encryption_key=encryption_key)
        return {**report, "session_id": task_id}

    thread = threading.Thread(
        target=_run_verify_session,
        args=(backup_id, task_id),
        kwargs={"encryption_key": encryption_key},
        name=f"verify-{task_id}",
        daemon=True,
    )
    thread.start()
    return {
        "id": backup_id,
        "session_id": task_id,
        "state": common._session_state(task),
        "result": "running",
        "checked_restore_points": 0,
        "checked_artifacts": 0,
        "warnings": [],
        "errors": [],
    }


def _imported_disk_folder(point: dict[str, Any], abr_path: str) -> str:
    if not abr_path:
        return abr_path
    manifest = session_manifests.stored_manifest(str(point.get("id") or ""))
    return session_manifests.relocated_disk_folder(manifest, point, abr_path) if manifest else abr_path


def _verify_disk_artifact(
    point: dict[str, Any],
    disk: dict[str, Any],
    *,
    encryption_key: str = "",
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if should_cancel is not None and should_cancel():
        raise ProcessCancelled("cancellation requested")
    disk_key = disk.get("disk_key") or disk.get("index")

    abr_backup_name = str(disk.get("abr_backup_name") or "").strip()
    abr_path = str(disk.get("abr_path") or "").strip()

    if not abr_backup_name:
        destination_path = str(disk.get("destination_path") or "").strip()
        if not destination_path:
            return {"disk_key": disk_key, "status": "failed", "message": "No backup artifact recorded for this disk"}
        if not Path(destination_path).is_file():
            return {"disk_key": disk_key, "status": "failed", "message": f"Backup file is missing: {destination_path}"}
        return {
            "disk_key": disk_key,
            "status": "ok",
            "message": "Backup file present (existence check only; disk is not stored in .abr format)",
        }

    repository = REPOSITORIES.get(str(disk.get("repository_id") or "")) or REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict):
        return {"disk_key": disk_key, "status": "failed", "message": "Repository not found for backup artifact"}
    if not is_s3_repository(repository):
        abr_path = _imported_disk_folder(point, abr_path)

    # Cheap existence pre-check: skip the expensive block-level verify read
    # entirely when the artifact is provably absent. A listing failure is
    # inconclusive (not the same as "missing"), so it falls through to the
    # normal verify attempt rather than being reported as a failure here.
    try:
        names = list_disk_tool_backups(repository, abr_path, timeout=30)
    except StorageToolError:
        names = None
    if names is not None and abr_backup_name not in names:
        return {"disk_key": disk_key, "status": "failed", "message": "Backup artifact not found in storage"}
    if not is_s3_repository(repository) and (found := session_manifests.foreign_files_finding(point, disk, abr_path)):
        return {"disk_key": disk_key, **found}

    try:
        verify_disk_tool_backup(
            repository,
            abr_path,
            abr_backup_name,
            encryption_key=encryption_key,
            timeout=VERIFY_ARTIFACT_TIMEOUT_SECONDS,
            on_progress=on_progress,
            should_cancel=should_cancel,
        )
    except DiskToolCorruptBackup as exc:
        return {
            "disk_key": disk_key,
            "status": "corrupt",
            "message": str(exc),
            "corrupt_ranges": exc.corrupt_ranges,
            "data_ranges": exc.data_ranges,
        }
    except StorageToolError as exc:
        return {"disk_key": disk_key, "status": "failed", "message": str(exc)}

    return {"disk_key": disk_key, "status": "ok", "message": "Verified"}


def _verify_repository_backup_health(repository_id: str, *, whole_chains: bool = False) -> dict[str, Any]:
    repository_record = REPOSITORIES.get(repository_id)
    pending = (
        session_manifests.save_pending_manifests(repository_record)
        if isinstance(repository_record, dict)
        else {"saved": [], "failed": []}
    )
    migrated = (
        session_manifests.migrate_legacy_manifests(repository_record)
        if isinstance(repository_record, dict)
        else {"saved": [], "failed": []}
    )
    health = _verified_backup_health(repository_id, whole_chains=whole_chains)
    if pending["saved"] or pending["failed"]:
        health["pending_manifests"] = pending
    if migrated["saved"] or migrated["failed"]:
        health["migrated_manifests"] = migrated
    return health


def _manifest_outcomes(health: dict[str, Any]) -> dict[str, Any]:
    """What a verify did about manifests the repository did not hold, for its answer."""
    return {key: health[key] for key in ("pending_manifests", "migrated_manifests") if key in health}


def _verified_backup_health(repository_id: str, *, whole_chains: bool = False) -> dict[str, Any]:
    with RUNNING_CHECKS.running():
        try:
            return _check_repository_backups(repository_id, whole_chains=whole_chains)
        except ProcessCancelled as exc:
            # Backups that were not checked say nothing about the repository, so there is no verdict to keep
            message = "The server is being stopped, so the check of the repository ended before it was done"
            raise api_error(503, "server_stopping", message) from exc


def _check_repository_backups(repository_id: str, *, whole_chains: bool) -> dict[str, Any]:
    if whole_chains:
        chains = point_records._repository_chain_points(repository_id)
        checked_points = [point for chain in chains for point in chain]
        chain_count = len(chains)
    else:
        checked_points = point_records._repository_latest_points(repository_id)
        chain_count = len(checked_points)
    manifest_check = session_manifests.manifest_check([point for point in checked_points if point.get("status") not in POINTS_LEAVING])
    work_items: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for point in checked_points:
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}

        for disk in artifact.get("disks", []):
            if isinstance(disk, dict):
                work_items.append((point, disk))

    if not work_items:
        return {
            "status": "skipped",
            "checked_chains": chain_count,
            "checked_restore_points": len(checked_points),
            "checked_artifacts": 0,
            "errors": [],
            "message": "No backup artifacts to verify",
            "manifest_check": manifest_check,
        }

    errors: list[dict[str, Any]] = []
    outcomes: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=min(VERIFY_CONCURRENCY, len(work_items))) as pool:
        futures = {
            pool.submit(_verify_disk_artifact, point, disk, should_cancel=RUNNING_CHECKS.server_stops): point
            for point, disk in work_items
        }

        for future in as_completed(futures):
            point = futures[future]

            try:
                result = future.result()
            except ProcessCancelled:
                raise
            except Exception as exc:
                result = {"disk_key": None, "status": "failed", "message": str(exc)}
            outcomes.setdefault(str(point.get("id") or ""), []).append(result)

            if result["status"] != "ok":
                errors.append(
                    {
                        "chain_id": point.get("chain_id"),
                        "point_id": point.get("id"),
                        "disk_key": result.get("disk_key"),
                        "message": result["message"],
                        "damaged": result["status"] == "corrupt",
                    }
                )
    corrupt = apply_verify_marks(outcomes, session_id=None, found_by="repo verify")

    status = "failed" if errors else "ok"
    covered = f"{len(checked_points)} restore point(s) across {chain_count} chain(s)"
    if not whole_chains:
        covered = f"the newest restore point of each of {chain_count} chain(s)"
    message = (
        f"{len(errors)} of {len(work_items)} backup artifact(s) of {covered} failed verification"
        if errors
        else f"Verified {len(work_items)} backup artifact(s) of {covered}"
    )
    health = {
        "status": status,
        "checked_chains": chain_count,
        "checked_restore_points": len(checked_points),
        "checked_artifacts": len(work_items),
        "errors": errors,
        "corrupt": corrupt,
        "message": message,
        "manifest_check": manifest_check,
    }
    from python.srv.services import notification_detectors

    notification_detectors.repository_verify_failed(REPOSITORIES.get(repository_id) or {"id": repository_id}, health)
    return health
