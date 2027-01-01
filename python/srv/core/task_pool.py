# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from pymongo.errors import ConnectionFailure, PyMongoError

from python.srv.services.engine import replication_session, session_records

from ..db import db_manager
from ..services import backup_copy, backup_retries, notification_detectors
from ..services.backup_catalog import (
    BackupNotRecorded,
    discard_unregistered_output,
    register_backup_from_completed_task,
)
from .mongo_db_wrapper import (
    HYPERVISORS,
    RESOURCES_BY_HV,
    TASK_LOCK,
    TASKS,
    _normalize_record,
    claim_task,
    load_queued_tasks,
    persist_task,
    save_progress,
)
from .repository_failure import describe_repository_failure, repository_refused
from .server_defaults import env_int
from .task_executor import TaskStopRequested, run_task
from .utils import utc_now

logger = logging.getLogger(__name__)

CATALOG_UNAVAILABLE = "catalog_unavailable"
UNRECORDED_RETRY_SECONDS = 30
_FINISHED_FIELDS = ("status", "result", "updated_at", "logs", "warnings")


def _catalog_unavailable(exc: BaseException) -> bool:
    return getattr(exc, "code", None) == CATALOG_UNAVAILABLE


def _catalog_unreachable(exc: BaseException) -> bool:
    return isinstance(exc, ConnectionFailure) or _catalog_unavailable(exc)


def _refresh_backup_decision(task: dict[str, object]) -> dict[str, object]:
    from python.srv.services.engine import inventory_admin, job_start

    try:
        task = job_start.refresh_queued_backup_decision(task)
    except Exception:
        logger.exception("Could not re-check the backup type of task '%s' at start; it runs as queued", task.get("id"))
    try:
        task = inventory_admin.note_vm_reassignment(task)
    except Exception:
        logger.exception("Could not check whether task '%s' backs up a VM its job was moved to", task.get("id"))
    try:
        return job_start.bind_backup_parent(task)
    except Exception:
        logger.exception(
            "Could not find the restore point task '%s' continues from; an incremental refuses to guess one", task.get("id")
        )
        parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
        parameters.update({"parent_point_id": None, "parent_task_id": None, "parent_manifest_hint": None})
        task["parameters"] = parameters
        return task


def vm_key_for_task(task: dict[str, object]) -> tuple[str, str] | None:
    """Identity of the live VM a backup reads from, or ``None`` if unknown.

    Two backups of the *same* VM must never run at once. Each one creates a
    VMware snapshot, holds an NFC/NBD lease on the VM's disks while reading, and
    removes the snapshot at the end. Run concurrently they fight over the VM's
    snapshot tree and per-VM lease limits, and both jobs hang — the field
    incident where "two sessions on one VM get stuck". We serialize them on
    ``(hypervisor, vm external id)``, the stable target identity carried on every
    backup session (see ``_create_backup_session`` in ``engine/job_start``).
    """
    external_id = str(task.get("resource_external_id") or "")
    if not external_id:
        return None
    return (str(task.get("hypervisor_id") or ""), external_id)


# Platforms whose backups are counted by the host that holds the VM.
COUNTED_PER_HOST_KINDS = ("hyper-v", "proxmox-ve", "vcenter")


def host_key_for_task(task: dict[str, object]) -> tuple[str, str] | None:
    """The host a backup keeps busy, or ``None`` when it counts against MAX_CONCURRENT_BACKUPS.

    A Hyper-V backup runs abr-vhdx-tool on the node that owns the VM, and a Proxmox VE backup runs vzdump and its data
    mover on the VM's node, so the server only follows them. A vSphere backup reads the disks through the VM's ESXi
    host, which limits the memory of such transfers, and the disks that move through this server at a time have a limit
    of their own (ALTASTOR_VSPHERE_DISKS_PER_SERVER). Such backups are counted per host, as the inventory's last scan
    placed the VM, against backups_per_host. A VM the scan placed on no host is counted with the inventory as its host.
    A backup copy moves its data through this server.
    """
    inventory_id = str(task.get("hypervisor_id") or "")
    kind = str((HYPERVISORS.get(inventory_id) or {}).get("kind") or "")
    if not inventory_id or kind not in COUNTED_PER_HOST_KINDS or backup_copy.is_backup_copy_task(task):
        return None
    vm = (RESOURCES_BY_HV.get(inventory_id) or {}).get(("virtual_machine", str(task.get("resource_external_id") or "")))
    payload = (vm or {}).get("payload") or {}
    return (inventory_id, str(payload.get("host_name") or "").lower())


def backups_per_host(host_key: tuple[str, str]) -> int:
    """How many backups run at a time on one host: Proxmox VE allows one VM backup at a time on a node."""
    kind = str((HYPERVISORS.get(host_key[0]) or {}).get("kind") or "")
    if kind == "proxmox-ve":
        return 1
    return env_int("ALTASTOR_VSPHERE_BACKUPS_PER_HOST" if kind == "vcenter" else "ALTASTOR_HYPERV_BACKUPS_PER_HOST")


def _keep_unfinished_run_facts(result: dict[str, object], previous_result: dict[str, object], task: dict[str, object]) -> None:
    for field in ("processed_bytes", "transferred_bytes"):
        if not result.get(field) and previous_result.get(field):
            result[field] = previous_result[field]
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    message = str(result.get("message") or "")
    if repository_refused(message, parameters) and result.get("failure_kind") in (None, "runtime"):
        result["failure_kind"] = backup_retries.REFUSED
    described = describe_repository_failure(message, parameters)
    if described is not None:
        result["message"], result["detail"] = described


def _keep_backup_snapshot(result: dict[str, object], previous_result: dict[str, object]) -> None:
    # pve_run keeps a Proxmox VE run's task and whether vzdump succeeded: PVE moved the VM's dirty bitmaps on with a
    # successful run also when the session failed afterwards, so the next backup must not chain onto them.
    # conversion keeps the stages of a restore to another platform, of which the last one says where it failed.
    for field in ("backup_snapshot", "backup_reference", "left_session_data", "swap_plan", "pve_run", "conversion"):
        if field not in result and isinstance(previous_result.get(field), dict):
            result[field] = previous_result[field]
    if "replica_touched" not in result and previous_result.get("replica_touched") is True:
        result["replica_touched"] = True


def _fail_unusable_backup(finished: dict[str, Any], reason: BackupNotRecorded) -> None:
    message = str(reason)
    if reason.data_is_removed:
        removed = False
        try:
            removed = discard_unregistered_output(finished)
        except Exception:
            logger.exception("Could not remove the data of backup task '%s', which keeps no restore point", finished.get("id"))
        message += (
            ". Its data was removed from the repository"
            if removed
            else ". Its data stays in the repository until it is removed by hand"
        )
    logger.error("Backup task '%s' failed: %s", finished.get("id"), message)
    ended = str(finished["result"].get("message") or "Task completed")
    logs = [entry for entry in finished["logs"] if entry.get("level") != "info" or entry.get("message") != ended]
    finished["status"] = "failed"
    finished["result"].update({"message": message, "failure_kind": "runtime"})
    finished["logs"] = [*logs, {"timestamp": utc_now(), "level": "error", "component": "engine", "message": message}]


_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


def task_in_flight(task_id: str) -> bool:
    with _IN_FLIGHT_LOCK:
        return task_id in _IN_FLIGHT


def _written_names(known: object, new: list[object]) -> list[str]:
    names = [str(name) for name in known] if isinstance(known, list) else []
    return list(dict.fromkeys([*names, *(str(name) for name in new)]))


class TaskProcessPool:
    def __init__(
        self,
        worker_count: int,
        simulated_seconds: float = 1.5,
        poll_interval_seconds: float = 0.5,
        max_concurrent_backups: int | None = None,
    ) -> None:
        if worker_count < 1:
            raise ValueError("worker_count must be >= 1")
        # Backups are the heavy tasks (each spawns an abr-vmdk-tool subprocess that
        # reads a VMDK). On a small, MongoDB-co-located host, letting every worker
        # run a backup at once exhausts RAM/CPU and takes the service down. Cap the
        # number of *backup* tasks that may run concurrently, independently of the
        # general worker count (restores/light tasks still use the spare slots).
        if max_concurrent_backups is None:
            max_concurrent_backups = worker_count
        if max_concurrent_backups < 1:
            raise ValueError("max_concurrent_backups must be >= 1")
        self._worker_count = worker_count
        self._max_concurrent_backups = max_concurrent_backups
        self._simulated_seconds = simulated_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._executor: ThreadPoolExecutor | None = None
        # future -> (task_id, task_type, vm_key); task_type lets us count running
        # backups, vm_key lets us refuse a second backup of a VM already in flight.
        self._futures: dict[Future[dict[str, object]], tuple[str, str, tuple[str, str] | None]] = {}
        # future -> host of a backup whose data mover runs on that host, counted per host.
        self._backup_hosts: dict[Future[dict[str, object]], tuple[str, str]] = {}
        self._futures_lock = threading.Lock()
        self._session_ended = threading.Condition(self._futures_lock)
        self._stop_event = threading.Event()
        self._poller: threading.Thread | None = None
        self._catalog_outage_reported = False
        self._unrecorded: set[str] = set()
        self._unrecorded_lock = threading.Lock()
        self._unrecorded_retry_at = 0.0
        self._unrecorded_retry: threading.Thread | None = None

    def start(self) -> None:
        if self._executor is not None:
            logger.debug("TaskProcessPool is already running.")
            return
        logger.info("Starting TaskProcessPool with %d workers.", self._worker_count)
        self._stop_event.clear()
        self._executor = ThreadPoolExecutor(
            max_workers=self._worker_count,
            thread_name_prefix="task-worker",
        )
        self._poller = threading.Thread(
            target=self._poll_loop,
            name="task-poller",
            daemon=True,
        )
        self._poller.start()

    def submit(self, task_id: str) -> None:
        logger.debug("Submission requested for task '%s'.", task_id)
        claimed = claim_task(task_id)
        if claimed is None:
            logger.warning("Failed to claim task '%s' for manual submission.", task_id)
            return
        self._submit_claimed_task(claimed)

    def ask_sessions_to_stop(self) -> set[str]:
        """Start no more sessions and ask the running ones to stop, as the server does. Answers those to wait for."""
        self._stop_event.set()
        with self._futures_lock:
            running = {task_id for task_id, _type, _vm_key in self._futures.values()}
        return {task_id for task_id in running if session_records.stop_with_server(task_id)}

    def stop_with_server(self, seconds: float) -> set[str]:
        """Stop the running sessions and wait up to these seconds for their clean-up, such as the removal of the
        backup snapshot. Answers the sessions still running then: the next start of the server ends them, or follows
        their Proxmox VE task again."""
        deadline = time.monotonic() + seconds
        self._join_poller()
        while awaited := self.ask_sessions_to_stop():
            with self._session_ended:
                left = {task_id for task_id, _type, _vm_key in self._futures.values()}
                remaining = deadline - time.monotonic()
                if not awaited & left or remaining <= 0:
                    break
                self._session_ended.wait(min(remaining, 1.0))
        with self._futures_lock:
            left = {task_id for task_id, _type, _vm_key in self._futures.values()}
        if self._executor is not None:
            self._executor.shutdown(wait=not left, cancel_futures=True)
            self._executor = None
        if left:
            logger.warning(
                "The server stops with %d session(s) still running, which its next start takes up: %s",
                len(left), ", ".join(sorted(left)),
            )
        logger.info("TaskProcessPool stopped.")
        return left

    def _join_poller(self) -> None:
        self._stop_event.set()
        if self._poller is not None:
            self._poller.join(timeout=max(self._poll_interval_seconds * 2, 1.0))
            self._poller = None

    def stop(self, wait: bool = True) -> None:
        """Start no more sessions, and wait until the running ones have ended by themselves."""
        logger.info("Stopping TaskProcessPool (wait=%s)...", wait)
        self._join_poller()
        if self._executor is None:
            return
        self._executor.shutdown(wait=wait, cancel_futures=not wait)
        self._executor = None
        logger.info("TaskProcessPool stopped successfully.")

    def _poll_loop(self) -> None:
        logger.debug("Task poller thread started.")
        while not self._stop_event.is_set():
            try:
                self._dispatch_available_work()
            except Exception as exc:
                self._report_dispatch_error(exc)
            if self._catalog_outage_reported and db_manager.catalog_answers():
                self._catalog_outage_reported = False
            try:
                self._retry_unrecorded_outcomes()
            except Exception as exc:
                logger.exception("Could not start recording the outcomes left unrecorded: %s", exc)
            finally:
                self._stop_event.wait(self._poll_interval_seconds)
        logger.debug("Task poller thread exiting.")

    def _report_dispatch_error(self, exc: Exception) -> None:
        if not _catalog_unreachable(exc):
            logger.exception("Unexpected error in poll loop: %s", exc)
            return
        if self._catalog_outage_reported:
            return
        self._catalog_outage_reported = True
        logger.error(
            "The task pool cannot read the queued tasks: the catalog database is unreachable (%s). Queued tasks "
            "wait; it keeps trying and logs nothing more about it until the database answers again",
            type(exc).__name__,
        )

    def _dispatch_available_work(self) -> None:
        available_slots, running_backups, busy_vm_keys, busy_hosts = self._capacity_snapshot()
        if available_slots <= 0:
            return
        # Backups counted per host leave a worker free for restores and other tasks, together with the others.
        backups_cap = max(1, self._worker_count - 1)
        # Pull a window wide enough to skip over backups that are at the cap (or
        # whose VM is busy) and still reach any queued restores/light tasks behind
        # them.
        queued_tasks = load_queued_tasks()
        if queued_tasks:
            logger.debug("Found %d queued task(s). Attempting to dispatch...", len(queued_tasks))

        for queued_task in queued_tasks:
            if available_slots <= 0 or self._stop_event.is_set():
                break
            task_id = queued_task.get("id")
            if not isinstance(task_id, str):
                continue
            task_type = str(queued_task.get("task_type", ""))
            vm_key = vm_key_for_task(queued_task) if task_type == "backup" else None
            host_key = host_key_for_task(queued_task) if task_type == "backup" else None
            if task_type == "backup":
                if backup_copy.waits_for_window(queued_task):
                    logger.debug("Backup copy task '%s' held: its copy window is closed.", task_id)
                    continue
                if host_key is not None:
                    per_host = backups_per_host(host_key)
                    if busy_hosts.get(host_key, 0) >= per_host or sum(busy_hosts.values()) + running_backups >= backups_cap:
                        logger.debug(
                            "Backup task '%s' held: %d backup(s) already run on host %s, %d on all hosts and %d others.",
                            task_id, busy_hosts.get(host_key, 0), host_key[1] or host_key[0], sum(busy_hosts.values()),
                            running_backups,
                        )
                        continue
                elif running_backups >= self._max_concurrent_backups:
                    # Leave it queued; a later poll picks it up once a slot frees.
                    logger.debug(
                        "Backup task '%s' held: %d/%d backups already running.",
                        task_id, running_backups, self._max_concurrent_backups,
                    )
                    continue
                elif busy_hosts and sum(busy_hosts.values()) + running_backups >= backups_cap:
                    logger.debug("Backup task '%s' held: %d backup(s) already run on hosts.", task_id, sum(busy_hosts.values()))
                    continue
                if vm_key is not None and vm_key in busy_vm_keys:
                    # Another backup of this VM is already in flight. Running both
                    # at once corrupts the snapshot tree / exhausts the VM's lease
                    # limit and hangs both. Hold this one until the first finishes.
                    logger.info(
                        "Backup task '%s' held: VM %s already has a backup running.",
                        task_id, vm_key,
                    )
                    continue
            claimed = claim_task(task_id)
            if claimed is None:
                continue
            if task_type == "backup":
                claimed = _refresh_backup_decision(claimed)
            self._submit_claimed_task(claimed)
            available_slots -= 1
            if task_type == "backup":
                if host_key is not None:
                    busy_hosts[host_key] = busy_hosts.get(host_key, 0) + 1
                else:
                    running_backups += 1
                if vm_key is not None:
                    busy_vm_keys.add(vm_key)

    def _capacity_snapshot(self) -> tuple[int, int, set[tuple[str, str]], dict[tuple[str, str], int]]:
        with self._futures_lock:
            available = self._worker_count - len(self._futures)
            running_backups = 0
            busy_vm_keys: set[tuple[str, str]] = set()
            busy_hosts: dict[tuple[str, str], int] = {}
            for future, (_tid, ttype, vm_key) in self._futures.items():
                if ttype == "backup":
                    host_key = self._backup_hosts.get(future)
                    if host_key is not None:
                        busy_hosts[host_key] = busy_hosts.get(host_key, 0) + 1
                    else:
                        running_backups += 1
                    if vm_key is not None:
                        busy_vm_keys.add(vm_key)
        return available, running_backups, busy_vm_keys, busy_hosts

    def _available_slots(self) -> int:
        with self._futures_lock:
            return self._worker_count - len(self._futures)

    def _submit_claimed_task(self, task: dict[str, object]) -> None:
        if self._executor is None:
            raise RuntimeError("Task pool must be started before submitting work")

        task_id = str(task["id"])
        task_type = str(task.get("task_type", ""))
        vm_key = vm_key_for_task(task) if task_type == "backup" else None
        snapshot = dict(task)
        snapshot["status"] = "queued"
        logger.info("Dispatching task '%s' to worker pool.", task_id)

        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT.add(task_id)
        try:
            future = self._executor.submit(
                run_task,
                snapshot,
                self._simulated_seconds,
                lambda update: self._report_progress(task_id, update),
            )
        except BaseException:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT.discard(task_id)
            raise
        host_key = host_key_for_task(task) if task_type == "backup" else None
        with self._futures_lock:
            self._futures[future] = (task_id, task_type, vm_key)
            if host_key is not None:
                self._backup_hosts[future] = host_key
        future.add_done_callback(self._complete_task)

    def _report_progress(self, task_id: str, update: dict[str, object]) -> None:
        update = _normalize_record(update)
        with TASK_LOCK:
            stored = TASKS.get(task_id)
            if not stored:
                return
            task = dict(stored)
            cancel_requested = bool(task.get("cancel_requested"))
            task["status"] = "stopping" if cancel_requested else "running"
            log_entry = update.pop("log_entry", True)
            warning = update.pop("warning", None)
            log_level = str(update.pop("log_level", "") or ("warn" if warning else "info"))
            if "access_lock" in update:
                task["access_lock"] = update.pop("access_lock") or None
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            if isinstance(update.get("written_backup_names"), list):
                update["written_backup_names"] = _written_names(result.get("written_backup_names"), update["written_backup_names"])
            task["result"] = {**result, **update}
            logs = task.get("logs") if isinstance(task.get("logs"), list) else []
            if update.get("message") and log_entry:
                entry = {
                    "timestamp": utc_now(),
                    "level": log_level,
                    "component": "engine",
                    "message": str(update.get("message")),
                }
                logs = [*logs, entry]
                if log_level == "warn" and not isinstance(warning, dict):
                    warning = {"message": str(update.get("message"))}
            task["logs"] = logs
            if isinstance(warning, dict):
                task["warnings"] = [*(task.get("warnings") if isinstance(task.get("warnings"), list) else []), warning]
            task["updated_at"] = utc_now()
            TASKS[task_id] = task
        try:
            save_progress(task_id)
        except Exception as exc:
            logger.warning("Failed to persist progress for task '%s': %s", task_id, exc)
        if cancel_requested:
            raise TaskStopRequested(session_records.STOP_REQUESTED)

    def _complete_task(self, future: Future[dict[str, object]]) -> None:
        try:
            self._finish_task(future)
        finally:
            with self._futures_lock:
                entry = self._futures.pop(future, None)
                self._backup_hosts.pop(future, None)
                self._session_ended.notify_all()
            if entry is not None:
                with _IN_FLIGHT_LOCK:
                    _IN_FLIGHT.discard(entry[0])

    def _finish_task(self, future: Future[dict[str, object]]) -> None:
        with self._futures_lock:
            entry = self._futures.get(future)
        if not entry:
            logger.warning("Future completed but no task_id found in tracker.")
            return
        task_id, _task_type, _vm_key = entry

        try:
            outcome = future.result()
            logger.info("Task '%s' finished successfully with status: %s", task_id, outcome.get("status"))
        except Exception as exc:
            logger.exception("Task '%s' crashed with an unhandled exception: %s", task_id, exc)
            with TASK_LOCK:
                stored = TASKS.get(task_id)
                if not stored:
                    return
                task = dict(stored)
                previous_result = task.get("result") if isinstance(task.get("result"), dict) else {}
                task["status"] = "failed"
                task["result"] = {"message": str(exc), "finished_at": utc_now(), "progress": previous_result.get("progress")}
                _keep_backup_snapshot(task["result"], previous_result)
                _keep_unfinished_run_facts(task["result"], previous_result, task)
                task["updated_at"] = utc_now()
                TASKS[task_id] = task
                try:
                    persist_task(task)
                except Exception as persist_exc:
                    logger.error(
                        "Failed to persist crash outcome for task '%s': %s",
                        task_id,
                        persist_exc,
                    )
                crashed = dict(task)
            notification_detectors.task_finished(crashed)
            return

        with TASK_LOCK:
            task = TASKS.get(task_id)
            if not task:
                return
            final_status = str(outcome["status"])
            result = dict(outcome["result"]) if isinstance(outcome.get("result"), dict) else {}
            previous_result = task.get("result") if isinstance(task.get("result"), dict) else {}
            if result.get("progress") is None:
                result["progress"] = 100 if final_status == "completed" else previous_result.get("progress")
            _keep_backup_snapshot(result, previous_result)
            if final_status != "completed":
                _keep_unfinished_run_facts(result, previous_result, task)
                if session_records.stops_with_server(task):
                    # Failed and not stopped, so that the job's retry takes it up after the next start
                    final_status = "failed"
                    session_records.say_server_stopped(result)
            finished = dict(task)
            finished["status"] = final_status
            finished["result"] = result
            finished["updated_at"] = outcome["updated_at"]
            logs = list(task.get("logs") if isinstance(task.get("logs"), list) else [])
            logs.append(
                {
                    "timestamp": utc_now(),
                    "level": "info" if final_status == "completed" else "warn" if final_status == "stopped" else "error",
                    "component": "engine",
                    "message": str(result.get("message") or f"Task {final_status}"),
                }
            )
            if result.get("detail"):
                logs.append({"timestamp": utc_now(), "level": "error", "component": "engine", "message": f"Detail: {result['detail']}"})
            finished["logs"] = logs
        failure = self._register_backup(task_id, finished)
        if failure is not None:
            logger.error("Failed to persist final outcome for task '%s': %s", task_id, failure)
            if _catalog_unavailable(failure) and finished.get("task_type") == "backup":
                with self._unrecorded_lock:
                    self._unrecorded.add(task_id)
                if finished["status"] == "completed" and not result.get("restore_point_id"):
                    self._fail_unrecorded_backup(task_id, finished)
                    return
            with TASK_LOCK:
                TASKS[task_id] = finished
        notification_detectors.task_finished(dict(finished))
        try:
            backup_copy.on_session_finished(dict(finished))
        except Exception:
            logger.exception("Could not start the backup copies that follow task '%s'", task_id)
        try:
            replication_session.on_backup_session_finished(dict(finished))
        except Exception:
            logger.exception("Could not request the replication runs that follow task '%s'", task_id)

    def _register_backup(self, task_id: str, finished: dict[str, Any]) -> Exception | None:
        """Record the restore point of a finished backup, and add what that and retention said to the session.

        It runs without the lock of the sessions: retention, Object Lock and a hypervisor can take minutes, in which
        the other sessions report their progress and are stopped. The worker and the VM stay taken until it is done."""
        failures: list[Exception] = []
        saved: dict[str, int] = {}

        def save(point: dict[str, Any] | None) -> None:
            if isinstance(point, dict):
                finished["result"].update(restore_point_id=point.get("id"), backup_id=point.get("chain_id"))
            with TASK_LOCK:
                current = TASKS.get(task_id)
                if isinstance(current, dict):
                    finished.update({key: value for key, value in current.items() if key not in _FINISHED_FIELDS})
                    for key in ("logs", "warnings"):
                        known = {repr(entry) for entry in finished.get(key) or []}
                        added = [entry for entry in current.get(key) or [] if repr(entry) not in known]
                        if added:
                            finished[key] = [*(finished.get(key) or []), *added]
                    try:
                        persist_task(dict(finished))
                    except Exception as exc:
                        failures.append(exc)
            saved.update(logs=len(finished["logs"]), warnings=len(finished.get("warnings") or []))

        point = None
        try:
            point = register_backup_from_completed_task(finished, on_recorded=save)
        except BackupNotRecorded as exc:
            _fail_unusable_backup(finished, exc)
        except Exception as exc:
            failures.append(exc)
        if "logs" not in saved:
            save(point)
            return failures[0] if failures else None
        if failures:
            return failures[0]
        if (len(finished["logs"]), len(finished.get("warnings") or [])) == (saved["logs"], saved["warnings"]):
            return None
        with TASK_LOCK:
            try:
                stored = TASKS.get(task_id)
            except PyMongoError:
                stored = {**finished, "logs": finished["logs"][:saved["logs"]]}
            if not isinstance(stored, dict):
                return None
            updated = {**stored, "logs": [*(stored.get("logs") or []), *finished["logs"][saved["logs"]:]]}
            if finished.get("warnings"):
                updated["warnings"] = list(finished["warnings"])
            try:
                persist_task(updated)
            except Exception as exc:
                return exc
        return None

    def _fail_unrecorded_backup(self, task_id: str, snapshot: dict[str, object]) -> None:
        removed = False
        try:
            removed = discard_unregistered_output(snapshot)
        except Exception:
            logger.exception("Could not remove the data of backup task '%s', whose outcome was not recorded", task_id)
        parameters = snapshot.get("parameters") if isinstance(snapshot.get("parameters"), dict) else {}
        vm_name = parameters.get("vm_name") or snapshot.get("resource_external_id") or "the VM"
        message = (
            f"The backup of {vm_name} ran to the end, but its restore point could not be recorded because the "
            "catalog database is unavailable; "
            + ("its data was removed from the repository" if removed else "its data stays in the repository until it is removed by hand")
            + ". Run the job again once the database is back"
        )
        logger.error("Backup task '%s' failed: %s", task_id, message)
        failed = dict(snapshot)
        result = dict(snapshot.get("result") if isinstance(snapshot.get("result"), dict) else {})
        result.update({"message": message, "failure_kind": CATALOG_UNAVAILABLE})
        failed["status"] = "failed"
        failed["result"] = result
        failed["updated_at"] = utc_now()
        logs = list(snapshot.get("logs") if isinstance(snapshot.get("logs"), list) else [])
        logs.append({"timestamp": utc_now(), "level": "error", "component": "engine", "message": message})
        failed["logs"] = logs
        with TASK_LOCK:
            if task_id not in TASKS:
                return
            TASKS[task_id] = failed
            record = dict(failed)
        try:
            persist_task(record)
        except Exception:
            return
        with self._unrecorded_lock:
            self._unrecorded.discard(task_id)

    def _retry_unrecorded_outcomes(self) -> None:
        with self._unrecorded_lock:
            if not self._unrecorded:
                return
        now = time.monotonic()
        if now < self._unrecorded_retry_at:
            return
        if self._unrecorded_retry is not None and self._unrecorded_retry.is_alive():
            return
        self._unrecorded_retry_at = now + UNRECORDED_RETRY_SECONDS
        self._unrecorded_retry = threading.Thread(
            target=self._record_unrecorded_outcomes, name="unrecorded-outcomes", daemon=True
        )
        self._unrecorded_retry.start()

    def _record_unrecorded_outcomes(self) -> None:
        with self._unrecorded_lock:
            pending = sorted(self._unrecorded)
        for task_id in pending:
            with TASK_LOCK:
                task = TASKS.get(task_id)
                record = dict(task) if task is not None else None
            if record is not None:
                try:
                    persist_task(record)
                except Exception:
                    return
                logger.info("Recorded the outcome of task '%s' now that the catalog database answers again.", task_id)
            with self._unrecorded_lock:
                self._unrecorded.discard(task_id)
