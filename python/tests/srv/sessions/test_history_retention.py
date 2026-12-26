# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from pymongo.errors import PyMongoError

from python.srv.core import mongo_db_wrapper
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import (
    AUDIT_RECORDS,
    BACKUPS,
    JOBS,
    REPOSITORIES,
    SESSIONS,
    SYSTEM_STATE,
    TASKS,
)
from python.srv.services import history_retention
from python.srv.services.api_errors import ApiError
from python.srv.services.audit_service import timestamp
from python.srv.services.backup_catalog import _interrupted_task_output_location

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=120)).isoformat()
RECENT = (NOW - timedelta(days=10)).isoformat()
NONE_REMOVED = {"sessions": 0, "audit": 0, "login_sessions": 0}


def _task(task_id: str, *, status: str = "completed", ended: str = OLD, created: str | None = None, **extra) -> dict:
    task = {
        "id": task_id,
        "task_type": "backup",
        "status": status,
        "job_id": "job-gone",
        "hypervisor_id": "inv-1",
        "resource_external_id": "vm-shared",
        "created_at": created or ended,
        "updated_at": ended,
        "parameters": {},
        "result": {"finished_at": ended},
    }
    result = extra.pop("result", {})
    task["result"].update(result)
    task.update(extra)
    return task


class FakeDatabase:
    def __init__(self, sessions: list[dict] | None = None) -> None:
        self.deleted: list[tuple[str, dict]] = []
        self.sessions = sessions or []
        self.audit_batches = [1000, 1000, 3, 0]
        self.fail_on_call = 0
        self.calls = 0

    def delete_many(self, collection: str, query: dict) -> int:
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise PyMongoError("connection lost")
        self.deleted.append((collection, query))
        if collection == "sessions":
            tokens = set(query["token"]["$in"])
            self.sessions = [item for item in self.sessions if item["token"] not in tokens]
            return len(tokens)
        return len(query["id"]["$in"])

    def delete_batch(self, collection: str, query: dict, limit: int) -> int:
        self.deleted.append((collection, {**query, "limit": limit}))
        return self.audit_batches.pop(0)

    def find(self, collection: str, query: dict) -> list[dict]:
        return [dict(item) for item in self.sessions] if collection == "sessions" else []

    def select(self, _collection: str, _query: dict, **_options) -> list[dict]:
        return []

    stream = select

    def get(self, collection: str, id_field: str, doc_id: str) -> dict | None:
        record = SYSTEM_STATE.get(doc_id)
        return dict(record) if record else None

    def upsert(self, collection: str, id_field: str, document: dict) -> None:
        pass

    def insert(self, collection: str, document: dict) -> None:
        self.inserted = [*getattr(self, "inserted", []), (collection, document)]

    def count(self, collection: str, query: dict) -> int:
        return 0

    def value_at_rank(self, collection: str, field: str, rank: int, *, descending: bool) -> None:
        return None


class _Stores(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, SESSIONS, TASKS, SYSTEM_STATE):
            self.enterContext(patch.dict(store, {}, clear=True))
        self.enterContext(patch("python.srv.services.clock_guard.retention_block", return_value=None))
        history_retention.take_sweep_request()
        self.addCleanup(history_retention.take_sweep_request)
        self.database: FakeDatabase | None = None
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", lambda: self.database))
        self.add(_task("anchor-backup", ended=RECENT), _task("anchor-restore", task_type="restore", ended=RECENT))

    def add(self, *tasks: dict) -> None:
        for task in tasks:
            TASKS[task["id"]] = task

    def limit(self, **values: int | None) -> None:
        SYSTEM_STATE["history"] = {"id": "history", **SYSTEM_STATE.get("history", {}), **values}

    def prune(self) -> set[str]:
        before = set(TASKS)
        history_retention.prune_sessions(history_retention.limits(), NOW, False)
        return before - set(TASKS)


class SessionAgeTests(_Stores):
    def test_finished_sessions_older_than_the_setting_go_and_recent_ones_stay(self) -> None:
        self.add(
            *(_task(f"old-{status}", status=status) for status in ("completed", "failed", "stopped", "canceled", "cancelled")),
            _task("recent", ended=RECENT),
            _task("just-inside", ended=(NOW - timedelta(days=89, hours=23)).isoformat()),
        )

        self.assertEqual(self.prune(), {"old-completed", "old-failed", "old-stopped", "old-canceled", "old-cancelled"})

    def test_a_session_not_finished_stays_whatever_its_age(self) -> None:
        self.add(*(_task(f"s-{status}", status=status) for status in ("queued", "pending", "running", "stopping", "retrying", "")))

        self.assertEqual(self.prune(), set())

    def test_a_session_still_in_flight_stays(self) -> None:
        self.add(_task("in-flight"))
        with patch("python.srv.core.task_pool.task_in_flight", lambda task_id: task_id == "in-flight"):
            self.assertEqual(self.prune(), set())

    def test_age_counts_from_the_finish_or_else_the_creation_never_a_bookkeeping_update(self) -> None:
        self.add(
            _task("bookkept", updated_at=RECENT),
            _task("never-finished-old", ended=OLD, result={"finished_at": None}),
            _task("never-finished-recent", ended=RECENT, result={"finished_at": None}),
            _task("finished-recently-created-long-ago", ended=RECENT, created=OLD),
        )
        TASKS["never-finished-old"]["updated_at"] = RECENT

        self.assertEqual(self.prune(), {"bookkept", "never-finished-old"})

    def test_the_newest_finished_session_stays_while_a_newer_one_runs(self) -> None:
        self.add(
            _task("previous", job_id="job-1", resource_external_id="vm-1", created=(NOW - timedelta(days=200)).isoformat()),
            _task("older", job_id="job-1", resource_external_id="vm-1", created=(NOW - timedelta(days=300)).isoformat()),
            _task("running", status="running", job_id="job-1", resource_external_id="vm-1", ended=RECENT),
        )

        self.assertEqual(self.prune(), {"older"})

    def test_a_number_written_in_other_scripts_is_refused_not_a_crash(self) -> None:
        for value in ("²", "①", "٣٠"):
            with self.assertRaises(ApiError) as raised:
                history_retention.change_limits({"session_days": value}, user="admin", dry_run=True)
            self.assertEqual(raised.exception.code, "invalid_history_settings")

    def test_a_session_without_any_time_stays(self) -> None:
        self.add({"id": "timeless", "task_type": "backup", "status": "completed", "job_id": "job-gone",
                  "hypervisor_id": "inv-1", "resource_external_id": "vm-shared", "result": {}})

        self.assertEqual(self.prune(), set())

    def test_zero_days_leaves_only_the_count_limit(self) -> None:
        self.add(_task("old"))
        self.limit(session_days=0)

        self.assertEqual(self.prune(), set())

    def test_the_limits_are_read_at_each_clean_up(self) -> None:
        self.add(_task("forty-days", ended=(NOW - timedelta(days=40)).isoformat()))
        self.assertEqual(history_retention.sweep_history(NOW)["sessions"], 0)
        self.limit(session_days=30)
        self.assertEqual(history_retention.sweep_history(NOW)["sessions"], 1)

    def test_a_days_value_too_large_for_a_date_keeps_everything_by_age(self) -> None:
        self.add(_task("old"))
        with patch.dict(history_retention.RANGES, {"session_days": (7, 999999999), "audit_days": (30, 999999999)}):
            self.limit(session_days=999999999, audit_days=999999999)
            self.assertEqual(history_retention.sweep_history(NOW), NONE_REMOVED)

    def test_a_stored_value_out_of_range_falls_back_to_its_default(self) -> None:
        self.add(_task("old"), _task("fifty-days", ended=(NOW - timedelta(days=50)).isoformat()))
        self.limit(session_days=-5, session_count="many", audit_days=True, audit_count=5)

        self.assertEqual(history_retention.limits(), history_retention.DEFAULTS)
        self.assertEqual(history_retention.sweep_history(NOW)["sessions"], 1)
        self.assertIn("fifty-days", TASKS)

    def test_both_session_limits_stored_off_fall_back_to_the_defaults(self) -> None:
        self.limit(session_days=0, session_count=0)

        self.assertEqual(history_retention.limits()["session_days"], 90)
        self.assertEqual(history_retention.limits()["session_count"], 10_000)

    def test_a_catalog_failure_halfway_keeps_memory_and_database_in_step(self) -> None:
        self.database = FakeDatabase()
        self.database.fail_on_call = 2
        self.add(*(_task(f"old-{index}") for index in range(1400)))

        with self.assertRaises(ApiError) as raised:
            mongo_db_wrapper.remove_tasks({task_id: task for task_id, task in TASKS.items() if task_id.startswith("old-")})

        self.assertEqual(raised.exception.code, "catalog_unavailable")

        deleted = set(self.database.deleted[0][1]["id"]["$in"])
        self.assertEqual(len(deleted), 1000)
        self.assertFalse(deleted & set(TASKS))
        self.assertEqual(len([task_id for task_id in TASKS if task_id.startswith("old-")]), 400)

    def test_removed_sessions_leave_the_catalog_database_in_batches(self) -> None:
        self.database = FakeDatabase()
        self.add(*(_task(f"old-{index}") for index in range(2401)))

        self.assertEqual(len(self.prune()), 2401)
        self.assertEqual([len(query["id"]["$in"]) for _name, query in self.database.deleted], [1000, 1000, 401])

    def test_a_session_changed_while_the_clean_up_ran_is_not_removed(self) -> None:
        self.add(_task("changed"), _task("untouched"))
        chosen = {task_id: TASKS[task_id] for task_id in ("changed", "untouched")}
        TASKS["changed"] = {**TASKS["changed"], "updated_at": NOW.isoformat()}

        self.assertEqual(mongo_db_wrapper.remove_tasks(chosen), 1)
        self.assertEqual(set(TASKS), {"anchor-backup", "anchor-restore", "changed"})


class SessionCountTests(_Stores):
    def _days_ago(self, count: int) -> None:
        for index in range(count):
            self.add(_task(f"s-{index:05}", job_id=f"job-{index}", ended=(NOW - timedelta(minutes=index + 60)).isoformat()))

    def test_sessions_past_the_count_go_oldest_first_whatever_their_age(self) -> None:
        self.add(*(_task(f"r-{index:04}", ended=(NOW - timedelta(days=1, minutes=index)).isoformat()) for index in range(1003)))
        self.limit(session_count=1000)

        self.assertEqual(self.prune(), {"r-1000", "r-1001", "r-1002", "anchor-backup"})

    def test_a_session_is_removed_when_it_breaks_either_limit(self) -> None:
        self.add(*(_task(f"r-{index:04}", ended=(NOW - timedelta(minutes=index)).isoformat()) for index in range(1001)))
        self.add(_task("old"))
        self.limit(session_count=1000)

        self.assertEqual(self.prune(), {"r-1000", "anchor-backup", "old"})

    def test_a_protected_session_past_the_count_stays(self) -> None:
        self.add(*(_task(f"r-{index:04}", ended=(NOW - timedelta(minutes=index)).isoformat()) for index in range(1000)))
        self.add(
            _task("last-run", ended=(NOW - timedelta(days=1)).isoformat()),
            _task("running", status="running", ended=(NOW - timedelta(days=1)).isoformat()),
            _task("snapshot", result={"backup_snapshot": {"vm_name": "db-01", "name": "FullBackup_1"}}, ended=(NOW - timedelta(days=1)).isoformat()),
            _task("free", ended=(NOW - timedelta(days=1)).isoformat()),
        )
        JOBS["job-1"] = {"id": "job-1", "last_run": {"session_ids": ["last-run"]}}
        self.limit(session_count=1000, session_days=0)

        self.assertEqual(self.prune(), {"free", "anchor-backup"})
        self.assertEqual(len(TASKS), 1004)

    def test_zero_count_leaves_only_the_day_limit(self) -> None:
        self.add(*(_task(f"r-{index:04}", ended=RECENT) for index in range(1200)))
        self.limit(session_count=0)

        self.assertEqual(self.prune(), set())


class KeptSessionTests(_Stores):
    def test_each_jobs_last_run_last_verify_and_replica_session_stay(self) -> None:
        self.add(*(_task(name) for name in ("last-session", "last-task", "run-a", "run-b", "verify-a", "replica", "other")))
        JOBS["job-1"] = {
            "id": "job-1",
            "last_session_id": "last-session",
            "last_task_id": "last-task",
            "last_run": {"session_ids": ["run-a", "run-b"]},
            "last_verify": {"session_ids": ["verify-a"]},
            "replica": {"created_by_session": "replica"},
        }

        self.assertEqual(self.prune(), {"other"})

    def test_the_session_a_restore_point_was_taken_by_stays(self) -> None:
        self.add(_task("origin"), _task("other"))
        BACKUPS["point-1"] = {"id": "point-1", "job_id": "job-1", "vm_id": "vm-1", "origin": {"task_id": "origin"}}

        self.assertEqual(self.prune(), {"other"})

    def test_the_newest_session_of_each_jobs_vm_stays(self) -> None:
        self.add(
            _task("older", job_id="job-1", resource_external_id="vm-1", created=(NOW - timedelta(days=200)).isoformat()),
            _task("newest", job_id="job-1", resource_external_id="vm-1"),
            _task("newest-restore", task_type="restore", job_id="job-1", resource_external_id="vm-1"),
            _task("other-vm", job_id="job-1", resource_external_id="vm-2", created=(NOW - timedelta(days=200)).isoformat()),
            _task("other-vm-newest", job_id="job-1", resource_external_id="vm-2"),
        )

        self.assertEqual(self.prune(), {"older", "other-vm"})

    def test_a_session_whose_clean_up_is_still_to_come_stays(self) -> None:
        self.add(
            _task("snapshot", result={"backup_snapshot": {"vm_name": "db-01", "name": "FullBackup_1"}}),
            _task("snapshot-gone", result={"backup_snapshot": {}}),
            _task("folder", result={"left_session_data": {"path": "/repo/job/vm/folder"}}),
            _task("folder-gone", result={"left_session_data": {"path": " "}}),
            _task("relocation", access_lock={"vm_name": "db-01", "vm_moref": "vm-42"}),
            _task("relocation-lifted", access_lock=None),
            _task("swap", task_type="restore", result={"swap_plan": {"changes": [{"new_path": "x"}]}}),
            _task("swap-done", task_type="restore", result={"swap_plan": {}}),
            _task("staging", task_type="restore", result={"staging_vm_id": "vm-77"}),
            _task("staging-done", task_type="restore", result={"staging_vm_id": ""}),
        )

        self.assertEqual(
            self.prune(), {"snapshot-gone", "folder-gone", "relocation-lifted", "swap-done", "staging-done"}
        )

    def test_a_session_whose_data_a_chain_delete_still_has_to_remove_stays(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        empty = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(REPOSITORIES, {
            "local": {"id": "local", "type": "local", "path": root},
            "not-mounted": {"id": "not-mounted", "type": "smb", "path": f"{root}/share-not-mounted-yet"},
            "empty-mount-point": {"id": "empty-mount-point", "type": "nfs", "path": empty},
            "wrong-share": {"id": "wrong-share", "type": "smb", "path": root},
            "s3": {"id": "s3", "type": "s3", "s3": {"bucket": "b"}},
        }, clear=True))

        def backup(name: str, repository: str, *, job: str = "job-1", folder: bool = False, **extra) -> None:
            task = _task(name, status="failed", job_id=job, resource_external_id="vm-1", parameters={"repository_id": repository, "vm_name": "db-01"}, **extra)
            self.add(task)
            if folder:
                Path(_interrupted_task_output_location(task)[1]).mkdir(parents=True)

        backup("left-folder", "local", folder=True)
        backup("registered-folder", "local", folder=True)
        backup("no-folder", "local", result={"failure_kind": "interrupted"})
        backup("chain-gone", "local", job="job-2", folder=True)
        backup("share-not-mounted", "not-mounted")
        backup("mount-point-still-empty", "empty-mount-point")
        backup("wrong-share-mounted", "wrong-share")
        backup("failed-before-it-wrote", "local", result={"backup_root": f"{root}/job-1/vm-1/failed-before-it-wrote"})
        backup("s3-interrupted", "s3", result={"failure_kind": "interrupted"})
        backup("s3-ended-by-import", "s3", result={"failure_kind": "ended_by_import"})
        backup("s3-failed", "s3")
        backup("repository-gone", "removed", result={"failure_kind": "interrupted"})
        for job in ("job-1", "job-2"):
            self.add(_task(f"newer-{job}", job_id=job, resource_external_id="vm-1", ended=RECENT))
        self.enterContext(patch(
            "python.srv.services.share_mount.unmounted_share_message",
            side_effect=lambda repository: "another share is mounted there" if repository["id"] == "wrong-share" else None,
        ))
        BACKUPS["point-1"] = {
            "id": "point-1", "job_id": "job-1", "vm_id": "vm-1", "origin": {"task_id": "newer-job-1"},
            "artifact": {"manifest_path": f"{root}/db-01/registered-folder/manifest.json"},
        }

        self.assertEqual(
            self.prune(), {"registered-folder", "no-folder", "failed-before-it-wrote", "chain-gone", "s3-failed", "repository-gone"}
        )

    def test_the_two_newest_runs_of_a_replication_job_stay(self) -> None:
        for job in ("repl-1", "repl-2"):
            for day in (300, 200, 100):
                self.add(_task(f"{job}-{day}", task_type="replication", job_id=job, ended=(NOW - timedelta(days=day)).isoformat()))

        self.assertEqual(self.prune(), {"repl-1-300", "repl-2-300"})

    def test_the_newest_successful_vzdump_of_each_proxmox_vm_stays(self) -> None:
        def vzdump(task_id: str, job_id: str, finished: str, ok: bool = True) -> dict:
            return _task(
                task_id,
                job_id=job_id,
                resource_external_id="103",
                result={"pve_run": {"vmid": "103", "vzdump_ok": ok, "finished_at": finished}},
            )

        self.add(
            vzdump("job-a-old", "job-a", "2026-07-01T00:00:00+00:00"),
            vzdump("job-b-newest-vzdump", "job-b", "2026-07-05T00:00:00+00:00"),
            vzdump("job-b-failed-vzdump", "job-b", "2026-07-06T00:00:00+00:00", ok=False),
            _task("job-a-newer", job_id="job-a", resource_external_id="103", ended=RECENT),
            _task("job-b-newer", job_id="job-b", resource_external_id="103", ended=RECENT),
        )

        self.assertEqual(self.prune(), {"job-a-old", "job-b-failed-vzdump"})

    def test_retries_and_the_run_a_session_waits_for_stay_with_what_keeps_them(self) -> None:
        self.add(
            _task("first-try", status="failed", retried_by="retry-1"),
            _task("retry-1", parameters={"retry_attempt": 1, "retry_of": "first-try"}),
            _task("first-b", status="failed", retried_by="retry-b"),
            _task("retry-b", status="failed", parameters={"retry_of": "first-b"}, result={"staging_vm_id": "vm-9"}),
            _task("needed"),
            _task("waiting", status="queued", parameters={"requires_task_id": "needed"}),
            _task("unlinked"),
        )
        JOBS["job-1"] = {"id": "job-1", "last_run": {"session_ids": ["first-try"]}}

        self.assertEqual(self.prune(), {"unlinked"})

    def test_a_recent_retry_keeps_its_old_first_try(self) -> None:
        self.add(
            _task("old-first-try", status="failed", retried_by="recent-retry"),
            _task("recent-retry", ended=RECENT, parameters={"retry_of": "old-first-try"}),
            _task("old-first-try-of-removed", status="failed", retried_by="old-retry"),
            _task("old-retry", parameters={"retry_of": "old-first-try-of-removed"}),
        )

        self.assertEqual(self.prune(), {"old-first-try-of-removed", "old-retry"})

    def test_a_failed_backup_waiting_for_its_retry_stays(self) -> None:
        JOBS["job-1"] = {"id": "job-1", "job_type": "backup", "retry_count": 3, "retry_interval_minutes": 10}
        self.add(
            _task("superseded", status="failed", job_id="job-1", resource_external_id="vm-1", created=(NOW - timedelta(days=130)).isoformat()),
            _task("waiting-retry", status="failed", job_id="job-1", resource_external_id="vm-1"),
        )

        from python.srv.services.backup_retries import retry_pending

        self.assertTrue(retry_pending(TASKS["waiting-retry"]))
        self.assertEqual(self.prune(), {"superseded"})


class AuditTests(_Stores):
    def setUp(self) -> None:
        super().setUp()
        AUDIT_RECORDS.clear()
        self.addCleanup(AUDIT_RECORDS.clear)

    def prune_audit(self) -> int:
        return history_retention.prune_audit(history_retention.limits(), NOW, False)[0]

    def test_records_older_than_the_limit_go(self) -> None:
        for days in (400, 366, 364, 1):
            AUDIT_RECORDS.append({"id": f"a-{days}", "timestamp": timestamp(NOW - timedelta(days=days))})

        self.assertEqual(self.prune_audit(), 2)
        self.assertEqual([record["id"] for record in AUDIT_RECORDS], ["a-364", "a-1"])

    def test_the_database_removes_by_the_timestamp_index_in_bounded_batches(self) -> None:
        self.database = FakeDatabase()

        self.assertEqual(self.prune_audit(), 2003)
        query = {"timestamp": {"$lt": timestamp(NOW - timedelta(days=365))}, "limit": 1000}
        self.assertEqual(self.database.deleted, [("audit", query)] * 4)

    def test_records_older_than_the_nth_newest_go(self) -> None:
        self.enterContext(patch.dict(history_retention.RANGES, {"audit_count": (3, 10)}))
        for minute in range(15):
            AUDIT_RECORDS.append({"id": f"a-{minute}", "timestamp": timestamp(NOW - timedelta(minutes=15 - minute))})
        self.limit(audit_count=10)

        self.assertEqual(self.prune_audit(), 5)
        self.assertEqual(AUDIT_RECORDS[0]["id"], "a-5")
        self.assertEqual(len(AUDIT_RECORDS), 10)

    def test_the_count_and_the_age_both_apply(self) -> None:
        self.enterContext(patch.dict(history_retention.RANGES, {"audit_count": (3, 10)}))
        AUDIT_RECORDS.append({"id": "older-than-a-year", "timestamp": timestamp(NOW - timedelta(days=400))})
        for minute in range(11):
            AUDIT_RECORDS.append({"id": f"a-{minute}", "timestamp": timestamp(NOW - timedelta(minutes=11 - minute))})
        self.limit(audit_count=10)

        self.assertEqual(self.prune_audit(), 2)
        self.assertEqual(AUDIT_RECORDS[0]["id"], "a-1")

    def test_both_limits_off_keep_every_record(self) -> None:
        AUDIT_RECORDS.append({"id": "old", "timestamp": timestamp(NOW - timedelta(days=4000))})
        self.limit(audit_days=0, audit_count=0)

        self.assertEqual(history_retention.sweep_history(NOW)["audit"], 0)
        self.assertEqual(len(AUDIT_RECORDS), 1)

    def test_a_clean_up_that_removed_audit_records_writes_one_of_its_own(self) -> None:
        for days in (400, 380, 1):
            AUDIT_RECORDS.append({"id": f"a-{days}", "timestamp": timestamp(NOW - timedelta(days=days))})
        self.add(_task("old"))

        history_retention.sweep_history(NOW)

        own = [record for record in AUDIT_RECORDS if record.get("function_id") == "system.history"]
        self.assertEqual(len(own), 1)
        self.assertEqual((own[0]["user"], own[0]["interface"], own[0]["result"]), ("system", "scheduler", "allowed"))
        self.assertEqual(
            own[0]["details"],
            {"trigger": "history-sweep", "audit_removed": 2, "audit_cutoff": timestamp(NOW - timedelta(days=365)),
             "sessions_removed": 1, "login_sessions_removed": 0},
        )
        history_retention.sweep_history(NOW)
        self.assertEqual(len([record for record in AUDIT_RECORDS if record.get("function_id") == "system.history"]), 1)

    def test_a_clean_up_that_removed_no_audit_record_writes_none(self) -> None:
        self.add(_task("old"))

        history_retention.sweep_history(NOW)

        self.assertEqual(list(AUDIT_RECORDS), [])


class LoginSessionTests(_Stores):
    def test_expired_login_sessions_go_and_live_ones_stay(self) -> None:
        stored = [
            {"token": "a" * 64, "expires_at": (NOW - timedelta(minutes=1)).isoformat()},
            {"token": "b" * 64, "expires_at": (NOW + timedelta(minutes=30)).isoformat()},
            {"token": "c" * 64, "expires_at": None},
            {"token": "d" * 64, "expires_at": NOW.isoformat()},
        ]
        self.database = FakeDatabase(stored)
        for item in stored:
            SESSIONS[item["token"]] = dict(item)

        self.assertEqual(history_retention.prune_login_sessions(NOW), 3)
        self.assertEqual([item["token"] for item in self.database.sessions], ["b" * 64])
        self.assertEqual(set(SESSIONS), {"b" * 64})

    def test_a_session_past_its_absolute_lifetime_goes(self) -> None:
        SESSIONS["a" * 64] = {"token": "a" * 64, "expires_at": (NOW + timedelta(minutes=30)).isoformat(),
                              "absolute_expires_at": (NOW - timedelta(seconds=1)).isoformat()}
        SESSIONS["b" * 64] = {"token": "b" * 64, "expires_at": (NOW + timedelta(minutes=30)).isoformat(),
                              "absolute_expires_at": (NOW + timedelta(hours=8)).isoformat()}

        self.assertEqual(history_retention.prune_login_sessions(NOW), 1)
        self.assertEqual(set(SESSIONS), {"b" * 64})

    def test_the_server_neither_loads_nor_keeps_expired_sessions_at_start(self) -> None:
        live = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        gone = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        stored = [
            {"token": "a" * 64, "expires_at": live},
            {"token": "b" * 64, "expires_at": gone},
            {"token": "c" * 64, "expires_at": live, "absolute_expires_at": gone},
            {"token": "d" * 64},
        ]
        self.database = FakeDatabase(stored)
        self.database.rehash_legacy_session_tokens = lambda digest: 0

        with self.assertLogs("python.srv.core.mongo_db_wrapper", level="INFO") as logs:
            loaded = mongo_db_wrapper.load_sessions()

        self.assertEqual(set(loaded), {"a" * 64})
        self.assertEqual([item["token"] for item in self.database.sessions], ["a" * 64])
        self.assertIn("Removed 3 expired login session(s)", logs.output[-1])

    def test_without_a_database_the_memory_is_cleaned(self) -> None:
        SESSIONS["x" * 64] = {"token": "x" * 64, "expires_at": (NOW - timedelta(days=1)).isoformat()}
        SESSIONS["y" * 64] = {"token": "y" * 64, "expires_at": (NOW + timedelta(days=1)).isoformat()}

        self.assertEqual(history_retention.prune_login_sessions(NOW), 1)
        self.assertEqual(set(SESSIONS), {"y" * 64})


class SweepTests(_Stores):
    def test_one_failing_part_does_not_stop_the_others(self) -> None:
        self.add(_task("old"))
        with (
            patch.object(history_retention, "prune_audit", side_effect=RuntimeError("catalog down")),
            self.assertLogs("python.srv.services.history_retention", level="INFO") as logs,
        ):
            removed = history_retention.sweep_history(NOW)

        self.assertEqual(removed, {"sessions": 1, "audit": 0, "login_sessions": 0})
        self.assertTrue(any("Could not remove the old audit history" in line for line in logs.output))
        self.assertTrue(any("History clean-up removed 1 session(s)" in line for line in logs.output))

    def test_a_clock_that_jumped_forward_stops_removal_by_age_but_not_by_count(self) -> None:
        self.add(_task("old"))
        self.add(*(_task(f"r-{index:04}", ended=(NOW - timedelta(minutes=index)).isoformat()) for index in range(1001)))
        AUDIT_RECORDS.clear()
        self.addCleanup(AUDIT_RECORDS.clear)
        AUDIT_RECORDS.append({"id": "old-audit", "timestamp": timestamp(NOW - timedelta(days=400))})
        self.limit(session_count=1000)
        with (
            patch("python.srv.services.clock_guard.retention_block", return_value="Retention is blocked: the server clock moved forward"),
            self.assertLogs("python.srv.services.history_retention", level="WARNING") as logs,
        ):
            removed = history_retention.sweep_history(NOW)

        self.assertEqual(removed["sessions"], 3)
        self.assertIn("r-0999", TASKS)
        self.assertNotIn("old", TASKS)
        self.assertNotIn("r-1000", TASKS)
        self.assertEqual(removed["audit"], 0)
        self.assertIn("removes nothing by age, only above the record counts: Retention is blocked", logs.output[0])

    def test_a_clock_block_keeps_old_sessions_inside_the_count(self) -> None:
        self.add(_task("old"))
        with patch("python.srv.services.clock_guard.retention_block", return_value="Retention is blocked"):
            self.assertEqual(history_retention.sweep_history(NOW)["sessions"], 0)
        self.assertIn("old", TASKS)

    def test_expired_login_sessions_go_even_while_the_clock_is_blocked(self) -> None:
        SESSIONS["e" * 64] = {"token": "e" * 64, "expires_at": (NOW - timedelta(days=1)).isoformat()}
        with patch("python.srv.services.clock_guard.retention_block", return_value="Retention is blocked"):
            self.assertEqual(history_retention.sweep_history(NOW)["login_sessions"], 1)

    def test_nothing_to_remove_logs_nothing(self) -> None:
        with self.assertNoLogs("python.srv.services.history_retention", level="INFO"):
            self.assertEqual(history_retention.sweep_history(NOW), NONE_REMOVED)

    def test_each_clean_up_is_remembered_for_the_api(self) -> None:
        self.add(_task("old"))
        history_retention.sweep_history(NOW)

        self.assertEqual(
            SYSTEM_STATE["history_sweep"],
            {"id": "history_sweep", "at": NOW.isoformat(), "sessions_removed": 1, "audit_removed": 0,
             "audit_cutoff": timestamp(NOW - timedelta(days=365)), "login_sessions_removed": 0},
        )

    def test_limits_that_cannot_be_read_remove_nothing(self) -> None:
        self.add(_task("old"))
        with (
            patch.object(history_retention, "load_system_state", side_effect=RuntimeError("catalog down")),
            self.assertLogs("python.srv.services.history_retention", level="ERROR"),
        ):
            self.assertEqual(history_retention.sweep_history(NOW), NONE_REMOVED)
        self.assertIn("old", TASKS)


class LimitTests(_Stores):
    def change(self, dry_run: bool = False, **body):
        return history_retention.change_limits(body, user="admin", dry_run=dry_run)

    def refused(self, **body) -> ApiError:
        with self.assertRaises(ApiError) as raised:
            self.change(**body)
        self.assertEqual((raised.exception.status_code, raised.exception.code), (422, "invalid_history_settings"))
        return raised.exception

    def test_with_nothing_stored_the_defaults_apply_and_are_reported_as_defaults(self) -> None:
        view = history_retention.settings_view()

        self.assertEqual({name: view[name] for name in history_retention.DEFAULTS}, history_retention.DEFAULTS)
        self.assertEqual(view["defaults"], {"session_days": 90, "session_count": 10_000, "audit_days": 365, "audit_count": 500_000})
        self.assertTrue(view["is_default"])

    def test_each_limit_takes_zero_and_its_range_and_nothing_else(self) -> None:
        for name, (low, high) in history_retention.RANGES.items():
            for value in (0, low, high, str(low)):
                if name == "session_days" and value == 0:
                    continue
                self.assertEqual(self.change(**{name: value})[2][name], int(value))
            for value in (low - 1, high + 1, -1, 1.5, True, "ten", [], {}):
                message = self.refused(**{name: value}).message
                self.assertIn(f"{name} must be 0 or a whole number from {low:,} to {high:,}", message)

    def test_sessions_cannot_lose_both_limits_but_the_audit_log_can(self) -> None:
        self.refused(session_days=0, session_count=0)
        self.change(session_count=0)
        self.assertIn("cannot both be 0", self.refused(session_days=0).message)
        self.assertEqual(self.change(audit_days=0, audit_count=0)[2]["audit_days"], 0)

    def test_a_change_needs_a_limit_and_keeps_those_not_given(self) -> None:
        self.refused()
        self.refused(session_days=None)
        self.change(session_days=30)
        self.change(audit_count=20_000)

        self.assertEqual(history_retention.limits(), {"session_days": 30, "session_count": 10_000, "audit_days": 365, "audit_count": 20_000})
        self.assertFalse(history_retention.settings_view()["is_default"])

    def test_use_defaults_goes_back_to_the_defaults(self) -> None:
        self.change(session_days=30, audit_count=20_000)
        view, old, new = self.change(use_defaults=True)

        self.assertEqual(new, history_retention.DEFAULTS)
        self.assertEqual(old["session_days"], 30)
        self.assertTrue(view["is_default"])
        self.assertTrue(history_retention.settings_view()["is_default"])
        self.refused(use_defaults=True, session_days=30)
        for value in ("yes", 1, 0, 1.0):
            self.refused(use_defaults=value)

    def test_a_dry_run_reports_what_the_change_removes_and_saves_nothing(self) -> None:
        AUDIT_RECORDS.clear()
        self.addCleanup(AUDIT_RECORDS.clear)
        # The limits count from the real clock here, and the sessions of setUp have fixed dates that grow older than them
        TASKS.clear()
        self.add(_task("forty-days", ended=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat()), _task("recent", ended=datetime.now(timezone.utc).isoformat()))
        for days in (100, 50, 1):
            AUDIT_RECORDS.append({"id": f"a-{days}", "timestamp": timestamp(datetime.now(timezone.utc) - timedelta(days=days))})
        SESSIONS["e" * 64] = {"token": "e" * 64, "expires_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}

        view, _old, _new = self.change(dry_run=True, session_days=30, audit_days=30)

        self.assertEqual(view["to_remove"], {"sessions": 1, "audit": 2, "login_sessions": 1})
        self.assertTrue(view["dry_run"])
        self.assertEqual(view["session_days"], 30)
        self.assertNotIn("history", SYSTEM_STATE)
        self.assertFalse(history_retention.sweep_requested())
        self.assertIn("forty-days", TASKS)

        view, _old, _new = self.change(session_days=30, audit_days=30)
        self.assertEqual(view["to_remove"], {"sessions": 1, "audit": 2, "login_sessions": 1})
        self.assertTrue(history_retention.take_sweep_request())
        removed = history_retention.sweep_history()
        self.assertEqual(removed, {"sessions": 1, "audit": 2, "login_sessions": 1})

    def test_the_view_reports_records_oldest_and_last_clean_up(self) -> None:
        AUDIT_RECORDS.clear()
        self.addCleanup(AUDIT_RECORDS.clear)
        AUDIT_RECORDS.append({"id": "a", "timestamp": timestamp(NOW - timedelta(days=3))})
        SESSIONS["e" * 64] = {"token": "e" * 64, "created_at": RECENT, "expires_at": (NOW + timedelta(days=1)).isoformat()}
        self.add(_task("old"))
        history_retention.sweep_history(NOW)

        view = history_retention.settings_view()

        self.assertEqual(view["last_sweep_at"], NOW.isoformat())
        self.assertEqual(view["collections"]["sessions"], {"records": 2, "oldest_at": RECENT, "last_sweep_at": NOW.isoformat(), "last_removed": 1})
        self.assertEqual(view["collections"]["audit"]["records"], 1)
        self.assertEqual(view["collections"]["audit"]["oldest_at"], timestamp(NOW - timedelta(days=3)))
        self.assertEqual(view["collections"]["login_sessions"]["records"], 1)
        self.assertEqual(view["collections"]["login_sessions"]["oldest_at"], RECENT)
        self.assertEqual(view["sweep_interval_seconds"], 3600)


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        history_retention.take_sweep_request()
        self.addCleanup(history_retention.take_sweep_request)

    def scheduler(self, **env: str) -> JobScheduler:
        with patch.dict(os.environ, env):
            return JobScheduler()

    def run_clean_up(self, scheduler: JobScheduler, started: list[str]) -> None:
        with patch("python.srv.services.history_retention.sweep_history", lambda: started.append("sweep")):
            scheduler._clean_history()
            if scheduler._history_sweep is not None:
                scheduler._history_sweep.join(5)

    def test_the_first_clean_up_waits_after_the_start_then_runs_once_per_interval(self) -> None:
        scheduler = self.scheduler(BACKUPSERVER_HISTORY_PURGE_SECONDS="3600", BACKUPSERVER_HISTORY_PURGE_DELAY_SECONDS="300")
        started: list[str] = []
        self.run_clean_up(scheduler, started)
        self.assertEqual(started, [])
        scheduler._history_sweep_at -= 300
        self.run_clean_up(scheduler, started)
        self.run_clean_up(scheduler, started)
        self.assertEqual(started, ["sweep"])
        scheduler._history_sweep_at -= 3600
        self.run_clean_up(scheduler, started)
        self.assertEqual(started, ["sweep", "sweep"])

    def test_a_change_of_the_limits_starts_a_clean_up_at_once(self) -> None:
        scheduler = self.scheduler()
        started: list[str] = []
        history_retention.request_sweep()
        self.run_clean_up(scheduler, started)
        self.run_clean_up(scheduler, started)

        self.assertEqual(started, ["sweep"])

    def test_a_clean_up_still_running_is_not_started_again_and_a_request_waits_for_it(self) -> None:
        release = threading.Event()
        started: list[str] = []

        def slow_sweep() -> None:
            started.append("sweep")
            release.wait(5)

        scheduler = self.scheduler(BACKUPSERVER_HISTORY_PURGE_SECONDS="1", BACKUPSERVER_HISTORY_PURGE_DELAY_SECONDS="0")
        with patch("python.srv.services.history_retention.sweep_history", slow_sweep):
            scheduler._clean_history()
            history_retention.request_sweep()
            scheduler._history_sweep_at -= 10
            scheduler._clean_history()
            self.assertEqual(started, ["sweep"])
            release.set()
            scheduler._history_sweep.join(5)
            scheduler._clean_history()
            scheduler._history_sweep.join(5)

        self.assertEqual(started, ["sweep", "sweep"])
        self.assertFalse(history_retention.sweep_requested())

    def test_a_wrong_interval_warns_once_and_falls_back_to_an_hour(self) -> None:
        with self.assertLogs("python.srv.core.server_defaults", level="WARNING") as logs:
            scheduler = self.scheduler(BACKUPSERVER_HISTORY_PURGE_SECONDS="often")
            started: list[str] = []
            for _ in range(3):
                self.run_clean_up(scheduler, started)

        self.assertEqual(scheduler._history_sweep_seconds, 3600)
        self.assertEqual(len(logs.output), 1)

    def test_every_setting_has_a_default(self) -> None:
        from python.srv.core.server_defaults import DEFAULTS_ENV_PATH

        lines = DEFAULTS_ENV_PATH.read_text().splitlines()
        for line in ("BACKUPSERVER_HISTORY_PURGE_SECONDS=3600", "BACKUPSERVER_HISTORY_PURGE_DELAY_SECONDS=300"):
            self.assertIn(line, lines)
        self.assertFalse([line for line in lines if line.startswith("ALTASTOR_") and "HISTORY" in line or "AUDIT_RETENTION" in line])


if __name__ == "__main__":
    unittest.main()
