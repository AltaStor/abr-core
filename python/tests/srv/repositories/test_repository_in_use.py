# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from python.srv.core import task_pool
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS
from python.srv.plugins.hyperv import hyperv_backup
from python.srv.plugins.vcenter import vcenter_backup
from python.srv.services import backup_catalog, backup_copy
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_start, repository_admin


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        stores = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
        for store in stores:
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in stores])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("a", "b", "new"):
            (self.root / name).mkdir(mode=0o750)
        for name in ("a", "b"):
            REPOSITORIES[f"repo-{name}"] = {
                "id": f"repo-{name}", "name": f"Repo {name.upper()}", "type": "local", "path": str(self.root / name), "metadata": {},
            }
        HYPERVISORS["vc"] = {
            "id": "vc", "name": "vCenter", "kind": "vcenter",
            "metadata": {"host": "vc.example", "credentials": {"username": "user", "password": "placeholder"}},
        }
        RESOURCES_BY_HV["vc"] = {
            ("virtual_machine", "vm-1"): {"external_id": "vm-1", "name": "db-01", "resource_type": "virtual_machine", "payload": {}}
        }
        JOBS["job-1"] = {
            "id": "job-1", "name": "Nightly", "job_type": "backup", "inventory_id": "vc", "repo_id": "repo-b", "repo_name": "Repo B",
            "retention_days": 3650, "gfs": {},
        }

    def session(self, status: str = "running", *, repository: str = "repo-a", kind: str = "ActiveFull", **parameters) -> dict:
        TASKS["run-1"] = {
            "id": "run-1",
            "job_id": "job-1",
            "task_type": "backup",
            "hypervisor_id": "vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-1",
            "status": status,
            "parameters": {
                "repository_id": repository, "repository_name": f"Repo {repository[-1].upper()}", "vm_name": "db-01",
                "resolved_backup_type": kind, "resolved_backup_reason": "StandardIncremental" if kind == "Incremental" else "FirstRun",
                **parameters,
            },
            "result": {},
            "logs": [],
            "created_at": "2026-12-05T00:00:00+00:00",
        }
        return TASKS["run-1"]

    def point(self, point_id: str, repository: str, day: int, parent: str | None = None) -> None:
        BACKUPS[point_id] = {
            "id": point_id, "job_id": "job-1", "vm_id": "vm-1", "vm_name": "db-01", "repository_id": repository, "status": "available",
            "full_backup": parent is None, "execution_type": "Incremental" if parent else "ActiveFull", "parent_point_id": parent,
            "created_at": f"2026-12-0{day}T00:00:00+00:00", "origin": {"task_id": f"task-{point_id}", "job_id": "job-1"},
            "artifact": {"backup_root": str(self.root / repository[-1] / point_id), "disks": []},
        }


class RepositoryOfASessionTests(_Catalog):
    def refused(self, action, *arguments) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            action(*arguments)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "repository_in_use"))
        self.assertEqual(REPOSITORIES["repo-a"]["path"], str(self.root / "a"))
        return caught.exception

    def test_it_is_neither_removed_nor_moved_while_a_session_writes_into_it_or_waits_to(self) -> None:
        for status in ("queued", "running", "stopping"):
            with self.subTest(status):
                self.session(status)
                removal = self.refused(repository_admin.remove_repository_record, "repo-a")
                move = self.refused(repository_admin.edit_repository_record, "repo-a", {"path": str(self.root / "new")})
                self.assertIn("Repository Repo A cannot be removed while 1 session(s) use it or wait to", removal.message)
                self.assertIn("Repository Repo A cannot be moved to another folder while 1 session(s)", move.message)
                self.assertEqual((removal.details["sessions"], move.details["sessions"]), (["run-1"], ["run-1"]))

    def test_a_configuration_backup_and_a_merge_from_it_hold_it_too(self) -> None:
        for parameters in ({"repository_ids": ["repo-b", "repo-a"]}, {"source_repository_id": "repo-a"}):
            with self.subTest(**parameters):
                self.session(repository="repo-b", **parameters)
                self.refused(repository_admin.remove_repository_record, "repo-a")

    def test_an_s3_repository_keeps_its_bucket_but_may_change_its_prefix(self) -> None:
        settings = {"bucket": "one", "prefix": "a", "region": "us-east-1", "access_key": "key", "secret_key": "placeholder"}
        REPOSITORIES["repo-s"] = {"id": "repo-s", "name": "Cloud", "type": "s3", "path": "s3://one/a", "metadata": {"s3": settings}}
        self.session(repository="repo-s")
        self.enterContext(patch.object(repository_admin.repository_checks, "_assert_repository_is_usable", return_value=None))

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record("repo-s", {"bucket": "two"})

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "repository_in_use"))
        self.assertIn("cannot be moved to another bucket while 1 session(s)", caught.exception.message)
        self.assertEqual(repository_admin.edit_repository_record("repo-s", {"prefix": "b"})["path"], "s3://one/b")
        TASKS["run-1"]["status"] = "completed"
        self.assertEqual(repository_admin.edit_repository_record("repo-s", {"bucket": "two"})["path"], "s3://two/b")

    def test_other_changes_go_through_while_it_is_used(self) -> None:
        self.session()

        edited = repository_admin.edit_repository_record("repo-a", {"description": "main", "path": str(self.root / "a")})

        self.assertEqual((edited["id"], REPOSITORIES["repo-a"]["metadata"]["description"]), ("repo-a", "main"))

    def test_ended_sessions_and_those_of_other_repositories_hold_nothing(self) -> None:
        for status, repository in (("completed", "repo-a"), ("failed", "repo-a"), ("stopped", "repo-a"), ("running", "repo-b")):
            with self.subTest(status=status, repository=repository):
                self.session(status, repository=repository)
                kept = dict(REPOSITORIES["repo-a"])
                moved = repository_admin.edit_repository_record("repo-a", {"path": str(self.root / "new")})
                self.assertEqual(moved["path"], str(self.root / "new"))
                self.assertTrue(repository_admin.remove_repository_record("repo-a")["removed"])
                REPOSITORIES["repo-a"] = kept


class RemovedRepositoryTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        del REPOSITORIES["repo-a"]
        self.server_disk = self.root / "server"
        self.enterContext(patch.dict("os.environ", {"BACKUPSERVER_STORAGE_ROOT": str(self.server_disk)}))

    def test_a_waiting_session_fails_and_writes_nothing_to_the_disk_of_the_server(self) -> None:
        HYPERVISORS["hv"] = {**HYPERVISORS["vc"], "id": "hv", "kind": "hyper-v"}
        RESOURCES_BY_HV["hv"] = RESOURCES_BY_HV["vc"]
        for run, error, inventory in (
            (vcenter_backup.run_vcenter_backup, vcenter_backup.VCenterBackupError, "vc"),
            (hyperv_backup.run_hyperv_backup, hyperv_backup.HyperVBackupError, "hv"),
        ):
            with self.subTest(inventory), self.assertRaisesRegex(error, "Repository Repo A is no longer registered: it was removed"):
                run({**self.session(), "hypervisor_id": inventory})
        self.assertFalse(self.server_disk.exists())

    def finished(self) -> dict:
        written = self.root / "a" / "job-1" / "vm-1" / "run-1"
        written.mkdir(parents=True)
        (written / "disk.abrd").write_bytes(b"data")
        self.written = written
        task = dict(self.session())
        task.update(status="completed", result={
            "vm_name": "db-01", "vm_external_id": "vm-1", "backup_mode": "full", "resolved_backup_type": "ActiveFull",
            "backup_root": str(written), "repository_id": "repo-a", "finished_at": "2026-12-05T01:00:00+00:00",
        })
        return task

    def test_the_point_is_not_put_into_the_repository_the_job_has_now(self) -> None:
        with self.assertRaises(backup_catalog.BackupNotRecorded) as caught:
            backup_catalog.register_backup_from_completed_task(self.finished())

        self.assertEqual(BACKUPS, {})
        self.assertFalse(caught.exception.data_is_removed)

    def test_the_session_fails_and_says_where_its_data_is(self) -> None:
        task = self.finished()
        TASKS["run-1"] = {**task, "status": "running", "result": {}}
        pool = task_pool.TaskProcessPool(worker_count=1)
        future: Future = Future()
        future.set_result({"task_id": "run-1", "status": "completed", "result": task["result"], "updated_at": "2026-12-05T01:00:00+00:00"})
        pool._futures[future] = ("run-1", "backup", None)

        pool._complete_task(future)

        session = TASKS["run-1"]
        self.assertEqual(session["status"], "failed")
        self.assertEqual(
            session["result"]["message"],
            "Repository Repo A was removed while the backup ran, so the backup gets no restore point. Its data stays in "
            f"{self.written}. Add the repository again, then abr repo rebuild registers it",
        )
        self.assertTrue((self.written / "disk.abrd").exists())

    def test_a_backup_into_a_repository_that_is_there_is_recorded_in_it_whatever_the_job_says(self) -> None:
        REPOSITORIES["repo-a"] = {"id": "repo-a", "name": "Repo A", "type": "local", "path": str(self.root / "a"), "metadata": {}}

        point = backup_catalog.register_backup_from_completed_task(self.finished())

        self.assertEqual(point["repository_id"], "repo-a")


class JobMovedWhileASessionWaitsTests(_Catalog):
    def started(self, **parameters) -> dict:
        task = self.session(**parameters)
        return job_start.bind_backup_parent(job_start.refresh_queued_backup_decision(task))["parameters"]

    def test_the_session_builds_on_the_chain_of_the_repository_it_writes_into(self) -> None:
        self.point("a1", "repo-a", 1)
        self.point("b1", "repo-b", 2)

        parameters = self.started(kind="Incremental")

        self.assertEqual((parameters["resolved_backup_type"], parameters["parent_point_id"]), ("Incremental", "a1"))

    def test_the_chain_of_the_new_repository_does_not_make_it_an_incremental(self) -> None:
        self.point("b1", "repo-b", 2)

        parameters = self.started(kind="Incremental")

        self.assertEqual((parameters["resolved_backup_type"], parameters.get("parent_point_id")), ("ActiveFull", None))

    def test_a_copy_goes_where_it_was_queued_for(self) -> None:
        JOBS["job-1"].update({"job_type": "backup-copy", "source_job_ids": ["job-0"], "copy_mode": "periodic"})
        planned: list[str] = []
        with patch.object(backup_copy, "plan_copy", side_effect=lambda job, *_args, **_kwargs: planned.append(job["repo_id"])):
            result = backup_copy.run_backup_copy(self.session(copy_job=True))

        self.assertEqual(planned, ["repo-a"])
        self.assertTrue(result["nothing_copied"])


if __name__ == "__main__":
    unittest.main()
