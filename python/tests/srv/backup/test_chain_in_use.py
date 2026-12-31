# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from python.srv import services
from python.srv.core import task_pool
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, SYSTEM_STATE, TASKS
from python.srv.services import backup_catalog, deleted_backups
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import chain_deletion, job_start, point_records, point_storage, session_records

CHAIN = "backup::job-1::vm-1::repo-1"


class _Chain(unittest.TestCase):
    def setUp(self) -> None:
        stores = (BACKUPS, JOBS, REPOSITORIES, TASKS, SYSTEM_STATE)
        for store in stores:
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in stores])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Local", "type": "local", "path": str(self.root)}
        JOBS["job-1"] = {"id": "job-1", "name": "Nightly", "job_type": "backup", "repo_id": "repo-1", "retention_days": 3650, "gfs": {}}
        for day, (point_id, parent) in enumerate((("full-1", None), ("inc-1", "full-1"), ("full-2", None), ("inc-2", "full-2")), start=1):
            self._point(point_id, f"2026-12-0{day}T00:00:00+00:00", parent)
        self.removed: list[str] = []
        self.on_removal = lambda point_id: None

        def remove(point: dict) -> bool:
            self.removed.append(str(point["id"]))
            self.on_removal(str(point["id"]))
            return True

        self.enterContext(patch.object(point_storage, "_delete_backup_artifacts_from_point", side_effect=remove))
        self.enterContext(patch.object(point_storage, "_ensure_share_mounted", return_value=None))
        self.enterContext(patch.object(services.audit_service, "record_server_start", return_value=None))

    def _point(self, point_id: str, created_at: str, parent: str | None) -> None:
        BACKUPS[point_id] = {
            "id": point_id,
            "job_id": "job-1",
            "vm_id": "vm-1",
            "vm_name": "db-01",
            "repository_id": "repo-1",
            "status": "available",
            "full_backup": parent is None,
            "execution_type": "ActiveFull" if parent is None else "Incremental",
            "parent_point_id": parent,
            "segment_id": parent or point_id,
            "created_at": created_at,
            "origin": {"task_id": f"task-{point_id}", "job_id": "job-1"},
            "artifact": {"backup_root": str(self.root / "vm" / point_id), "disks": []},
        }

    def _session(self, status: str = "running", *, base: str | None = "inc-2", kind: str = "Incremental", **parameters) -> dict:
        TASKS["run-1"] = {
            "id": "run-1",
            "job_id": "job-1",
            "task_type": "backup",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-1",
            "status": status,
            "parameters": {"resolved_backup_type": kind, "repository_id": "repo-1", "parent_point_id": base, **parameters},
            "result": {},
            "logs": [],
            "created_at": "2026-12-05T00:00:00+00:00",
        }
        return TASKS["run-1"]

    def _refusal(self, **options) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            chain_deletion.delete_backup_chain_request(CHAIN, **options)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "backup_chain_in_use"))
        self.assertEqual(self.removed, [])
        self.assertEqual({point["status"] for point in BACKUPS.values()}, {"available"})
        self.assertEqual(list(TASKS), ["run-1"])
        return caught.exception


class DeleteDuringABackupTests(_Chain):
    def test_what_an_incremental_builds_on_is_not_deleted(self) -> None:
        for status in ("running", "stopping", "queued"):
            self._session(status)
            for options in ({}, {"force": True}, {"segment_id": "full-2"}):
                with self.subTest(status=status, **options):
                    refused = self._refusal(**options)
                    self.assertIn("Backup session run-1 is writing an incremental backup onto the restore points", refused.message)
                    self.assertEqual(refused.details["session_id"], "run-1")

    def test_the_full_backup_below_the_base_is_held_too(self) -> None:
        self._session(base="inc-1")

        self._refusal(segment_id="full-1")

    def test_a_segment_the_incremental_does_not_need_is_deleted(self) -> None:
        self._session()

        self.assertTrue(chain_deletion.delete_backup_chain_request(CHAIN, segment_id="full-1")["deleted"])

        self.assertEqual(self.removed, ["inc-1", "full-1"])
        self.assertEqual(set(BACKUPS), {"full-2", "inc-2"})

    def test_a_backup_that_builds_on_nothing_holds_nothing(self) -> None:
        for status, base, kind in (("running", None, "ActiveFull"), ("queued", None, "Incremental"), ("completed", "inc-2", "Incremental"), ("failed", "inc-2", "Incremental")):
            with self.subTest(status=status, kind=kind):
                self._session(status, base=base, kind=kind)
                self.assertEqual(session_records.sessions_building_on(point_records.grouped_backup_points()[CHAIN]), [])

        self._session("running", base=None, kind="ActiveFull")
        self.assertTrue(chain_deletion.delete_backup_chain_request(CHAIN)["deleted"])

    def test_a_copy_holds_the_chain_it_writes_onto(self) -> None:
        self._session(base=None, copy_job=True)["result"] = {"progress": 40, "parent_point_id": "inc-2"}

        self.assertIn("Backup copy session run-1", self._refusal().message)

    def test_the_recycle_bin_does_not_take_it_either(self) -> None:
        self._session()
        with patch.object(deleted_backups, "keep_days", return_value=7):
            self._refusal()

    def test_a_chain_that_names_itself_ends_the_search(self) -> None:
        BACKUPS["full-2"]["parent_point_id"] = "inc-2"
        self._session()

        self._refusal(segment_id="full-2")


class RunDuringADeleteTests(_Chain):
    def _decided(self) -> dict:
        task = self._session("running", base=None, resolved_backup_reason="StandardIncremental")
        return job_start.bind_backup_parent(job_start.refresh_queued_backup_decision(task))["parameters"]

    def test_a_run_that_starts_while_the_chain_is_deleted_is_a_full(self) -> None:
        seen: list[dict] = []
        self.on_removal = lambda _point_id: seen.append(self._decided()) if not seen else None

        chain_deletion.delete_backup_chain_request(CHAIN)

        self.assertEqual((seen[0]["resolved_backup_type"], seen[0]["parent_point_id"]), ("ActiveFull", None))

    def test_a_run_that_starts_while_the_newest_segment_is_deleted_builds_on_the_older_one(self) -> None:
        seen: list[dict] = []
        self.on_removal = lambda _point_id: seen.append(self._decided()) if not seen else None

        chain_deletion.delete_backup_chain_request(CHAIN, segment_id="full-2")

        self.assertEqual((seen[0]["resolved_backup_type"], seen[0]["parent_point_id"]), ("Incremental", "inc-1"))

    def test_a_base_that_goes_while_it_is_chosen_is_chosen_again(self) -> None:
        saved = session_records.save_claimed_task
        newer = [BACKUPS["full-2"], BACKUPS["inc-2"]]
        everything = list(BACKUPS.values())

        def delete_begins(points: list[dict]):
            held = point_records.held_for_deletion(points)
            held.__enter__()
            self.addCleanup(held.__exit__, None, None, None)

        def delete_ends(points: list[dict]) -> None:
            for point in points:
                BACKUPS[point["id"]] = {**point, "status": "deleted"}

        for name, going, act, expected in (
            ("ended", newer, delete_ends, ("Incremental", "inc-1")),
            ("began", everything, delete_begins, ("ActiveFull", None)),
        ):
            with self.subTest(name):
                task = self._session(base=None, resolved_backup_reason="StandardIncremental")
                started = [going]

                def save(record: dict, started=started, act=act) -> None:
                    saved(record)
                    if record["parameters"]["parent_point_id"] and started:
                        act(started.pop())

                with patch.object(session_records, "save_claimed_task", side_effect=save):
                    job_start.bind_backup_parent(task)

                kept = TASKS["run-1"]["parameters"]
                self.assertEqual((kept["resolved_backup_type"], kept["parent_point_id"]), expected)

    def test_the_points_are_free_again_after_a_delete_that_was_refused(self) -> None:
        self._session()
        with self.assertRaises(ApiError):
            chain_deletion.delete_backup_chain(CHAIN)

        self.assertFalse(any(point_records.being_deleted(point_id) for point_id in BACKUPS))

    def test_two_deletes_of_one_point_hold_it_until_the_last_ends(self) -> None:
        points = point_records.grouped_backup_points()[CHAIN]
        with point_records.held_for_deletion(points):
            with point_records.held_for_deletion(points[:1]):
                pass
            self.assertTrue(point_records.being_deleted("full-1"))
        self.assertFalse(point_records.being_deleted("full-1"))


class BaseGoneAtTheEndTests(_Chain):
    def _finished(self, *, base: str | None = "inc-2", kind: str = "Incremental") -> dict:
        task = dict(self._session(base=base, kind=kind))
        folder = self.root / "job-1" / "vm-1" / "run-1"
        folder.mkdir(parents=True, exist_ok=True)
        task.update(
            status="completed",
            updated_at="2026-12-05T01:00:00+00:00",
            result={
                "vm_name": "db-01",
                "vm_external_id": "vm-1",
                "backup_mode": "incremental" if kind == "Incremental" else "full",
                "resolved_backup_type": kind,
                "parent_point_id": base,
                "backup_root": str(folder),
                "finished_at": "2026-12-05T01:00:00+00:00",
            },
        )
        return task

    def _is_not_recorded(self) -> None:
        with self.assertRaises(backup_catalog.BackupNotRecorded) as caught:
            backup_catalog.register_backup_from_completed_task(self._finished())
        self.assertIn("restore point inc-2 that this incremental backup was taken against was deleted", str(caught.exception))
        self.assertFalse(any((point.get("origin") or {}).get("task_id") == "run-1" for point in BACKUPS.values()))

    def test_an_incremental_is_never_linked_to_another_point(self) -> None:
        for status in (None, "deleting", "deleted"):
            with self.subTest(status=status):
                if status is None:
                    kept = BACKUPS.pop("inc-2")
                else:
                    BACKUPS["inc-2"] = {**kept, "status": status}
                self._is_not_recorded()

    def test_a_point_that_is_being_deleted_is_no_base(self) -> None:
        with point_records.held_for_deletion([BACKUPS["inc-2"]]):
            self._is_not_recorded()

    def test_an_incremental_on_a_lone_chain_is_not_left_without_a_full(self) -> None:
        BACKUPS.clear()

        self._is_not_recorded()

    def test_the_base_of_an_older_record_is_found_as_it_was_at_the_start(self) -> None:
        BACKUPS["inc-2"]["origin"] = {"task_id": "task-inc-2"}
        BACKUPS["inc-2"]["placements"] = [{"status": "available"}]
        task = self._session(base=None, resolved_backup_reason="StandardIncremental")
        self.assertEqual(job_start.bind_backup_parent(task)["parameters"]["parent_point_id"], "inc-2")

        self.assertEqual(backup_catalog.register_backup_from_completed_task(self._finished())["parent_point_id"], "inc-2")

    def test_a_base_that_is_there_and_a_full_backup_are_recorded_as_before(self) -> None:
        recorded = backup_catalog.register_backup_from_completed_task(self._finished())
        self.assertEqual((recorded["parent_point_id"], recorded["segment_id"]), ("inc-2", "full-2"))
        BACKUPS.pop(recorded["id"])

        BACKUPS.pop("inc-2")
        full = backup_catalog.register_backup_from_completed_task(self._finished(kind="ActiveFull"))
        self.assertIsNone(full["parent_point_id"])

    def _finish_in_the_pool(self) -> dict:
        task = self._finished()
        TASKS["run-1"] = {**task, "status": "running", "result": {"progress": 90, "pve_run": {"vzdump_ok": True}}}
        pool = task_pool.TaskProcessPool(worker_count=1)
        future: Future = Future()
        future.set_result({"task_id": "run-1", "status": "completed", "result": task["result"], "updated_at": "2026-12-05T01:00:00+00:00"})
        pool._futures[future] = ("run-1", "backup", None)
        self.told: list[dict] = []
        with patch.object(task_pool.notification_detectors, "task_finished", self.told.append):
            pool._complete_task(future)
        return TASKS["run-1"]

    def test_the_session_fails_says_why_and_removes_its_data(self) -> None:
        BACKUPS.pop("inc-2")
        states: list[str] = []
        with patch.object(task_pool, "discard_unregistered_output", side_effect=lambda _task: states.append(TASKS["run-1"]["status"]) or True) as discarded:
            session = self._finish_in_the_pool()

        self.assertEqual(session["status"], "failed")
        self.assertTrue(session["result"]["message"].endswith("so it is not kept. Its data was removed from the repository"))
        self.assertNotIn("restore_point_id", session["result"])
        self.assertEqual(session["result"]["pve_run"], {"vzdump_ok": True})
        self.assertEqual([(entry["level"], entry["message"]) for entry in session["logs"]], [("error", session["result"]["message"])])
        self.assertEqual([task["status"] for task in self.told], ["failed"])
        self.assertEqual(states, ["running"])
        discarded.assert_called_once()

    def test_data_that_could_not_be_removed_is_said_to_stay(self) -> None:
        BACKUPS.pop("inc-2")
        for outcome in ({"return_value": False}, {"side_effect": OSError("share is gone")}):
            with self.subTest(**outcome), patch.object(task_pool, "discard_unregistered_output", **outcome):
                session = self._finish_in_the_pool()
                self.assertEqual(session["status"], "failed")
                self.assertTrue(session["result"]["message"].endswith("Its data stays in the repository until it is removed by hand"))

    def test_a_run_whose_base_is_there_completes(self) -> None:
        session = self._finish_in_the_pool()

        self.assertEqual(session["status"], "completed")
        self.assertEqual(BACKUPS[session["result"]["restore_point_id"]]["parent_point_id"], "inc-2")


if __name__ == "__main__":
    unittest.main()
