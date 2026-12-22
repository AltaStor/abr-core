# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.api.auth_guard import require_session
from python.srv.backup_server import app
from python.srv.core import mongo_db_wrapper
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS, USERS
from python.srv.core.secure_archive import decrypt_payload
from python.srv.core.storage_tool import StorageToolError
from python.srv.core.task_executor import run_task
from python.srv.services import config_backup_copies, config_backups, server_identity
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import catalog_snapshots, job_start, point_storage
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool

PASSWORD = "correct horse battery staple"
SERVER_A = "server-a"
SERVER_B = "server-b"


class _Catalog(unittest.TestCase):
    """An empty catalog with two file repositories, the disk tool replaced by files."""

    def setUp(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES, TASKS, USERS):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.enterContext(patch.object(server_identity, "_SERVER_ID", SERVER_A))
        self.enterContext(patch.object(server_identity, "server_name", lambda: "abr-01"))
        self.enterContext(patch.object(server_identity, "persist_system_state"))
        config_backup_copies.forget_summaries()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for repository_id, name in (("r1", "Main"), ("r2", "Offsite")):
            (self.root / repository_id).mkdir()
            (self.root / repository_id).chmod(0o750)
            REPOSITORIES[repository_id] = {
                "id": repository_id, "name": name, "type": "local", "path": str(self.root / repository_id)
            }
        self.tool = self.enterContext(FakeDiskTool(self.root / "bucket").installed())

    def export(self, repo: str = "Main") -> dict[str, Any]:
        answer = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": repo})
        return {**answer["config_backup"], "warnings": answer["warnings"]}

    def export_as_server_b(self, repo: str = "Main") -> dict[str, Any]:
        """An export of a second server that uses the same repository, with a job of its own."""
        jobs = dict(JOBS)
        with patch.object(server_identity, "_SERVER_ID", SERVER_B), patch.object(
            server_identity, "server_name", lambda: "abr-02"
        ):
            JOBS.clear()
            JOBS["job-of-b"] = {"id": "job-of-b", "name": "of server B"}
            try:
                return self.export(repo)
            finally:
                JOBS.clear()
                JOBS.update(jobs)

    def restore(self, repo: str = "Main", **options: Any) -> dict[str, Any]:
        return catalog_snapshots.import_catalog_snapshot({"password": PASSWORD, "repo": repo, **options})

    def refused(self, call: Callable[..., Any], *args: Any, **options: Any) -> ApiError:
        with self.assertRaises(ApiError) as raised:
            call(*args, **options)
        return raised.exception

    def names(self, server: str = SERVER_A, repository_id: str = "r1") -> list[str]:
        """The configuration backups a server has in a repository, oldest first."""
        return sorted(path.stem for path in (self.root / repository_id / ".abr-catalog" / server).glob("config-*.abrm"))


class ExportIntoARepositoryTests(_Catalog):
    def test_each_export_is_an_object_of_its_own_in_the_folder_of_the_server(self) -> None:
        first = self.export()
        JOBS["j1"] = {"id": "j1", "name": "added later"}
        second = self.export()

        self.assertEqual(self.names(), [first["name"], second["name"]])
        self.assertEqual((first["previous_kept"], second["earlier_kept"]), (False, 1))
        self.assertEqual(second["location"], f"{self.root}/r1/.abr-catalog/{SERVER_A}/{second['name']}.abrm")
        self.assertEqual([path.name for path in (self.root / "r1").iterdir()], [".abr-catalog"])
        envelope = json.loads(Path(second["location"]).read_text(encoding="utf-8"))
        self.assertEqual((envelope["server_id"], envelope["server_name"]), (SERVER_A, "abr-01"))
        self.assertEqual((envelope["format"], envelope["counts"]["jobs"]), ("altastor-config-backup", 1))
        archive = decrypt_payload(base64.b64decode(envelope["archive_base64"]), PASSWORD)
        self.assertIn("j1", archive["catalog"]["jobs"])
        self.assertEqual(archive["server"]["server_id"], SERVER_A)

    def test_the_exports_of_a_second_server_leave_those_of_the_first(self) -> None:
        kept = self.export()["name"]

        for _ in range(config_backups.DEFAULT_KEEP + 2):
            self.export_as_server_b()

        self.assertEqual(self.names(SERVER_A), [kept])
        self.assertEqual(len(self.names(SERVER_B)), config_backups.DEFAULT_KEEP)

    def test_the_newest_fourteen_exports_by_hand_are_kept(self) -> None:
        made = [self.export() for _ in range(16)]

        self.assertEqual(self.names(), [entry["name"] for entry in made[2:]])
        self.assertEqual(made[-1]["removed"], [made[1]["name"]])

    def test_the_mode_of_the_repository_folder_is_left_alone(self) -> None:
        (self.root / "r1").chmod(0o755)

        self.assertEqual(self.export()["name"], self.names()[0])

        self.assertEqual((self.root / "r1").stat().st_mode & 0o777, 0o755)

    def test_the_answer_never_carries_the_archive(self) -> None:
        answer = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})

        self.assertNotIn("archive_base64", json.dumps(answer))
        self.assertEqual(answer["warnings"], [])

    def test_a_repository_that_is_not_mounted_is_refused_before_anything_is_written(self) -> None:
        with patch.object(point_storage, "unmounted_share_message", return_value="The disk is not mounted"):
            refused = self.refused(self.export)

        self.assertEqual((refused.status_code, refused.code), (409, "repository_disk_not_mounted"))
        self.assertEqual(self.tool.saved, {})

    def test_a_short_password_is_refused_before_the_repository_is_touched(self) -> None:
        refused = self.refused(catalog_snapshots.export_catalog_snapshot, {"password": "short", "repo": "Main"})

        self.assertEqual(refused.code, "invalid_argument")
        self.assertEqual(self.tool.saved, {})

    def test_a_repository_that_takes_nothing_fails_the_export(self) -> None:
        self.tool.full.add("r1")

        refused = self.refused(self.export)

        self.assertEqual((refused.status_code, refused.code), (502, "config_backup_failed"))
        self.assertIn("No space left", refused.message)


class ObjectLockTests(_Catalog):
    """An S3 repository with Object Lock holds each configuration backup for its retention."""

    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["s3"] = {
            "id": "s3", "name": "Locked S3", "type": "s3",
            "s3": {
                "bucket": "abr", "prefix": "lab", "access_key": "AK", "secret_key": "the-secret",
                "immutability": {"mode": "compliance", "retention_days": 30},
            },
        }
        self.held: list[tuple] = []
        self.enterContext(patch.object(config_backup_copies, "apply_repository_immutability", side_effect=self.hold))

    def hold(self, repository: dict[str, Any], path: str, name: str, **kwargs: Any) -> dict[str, str]:
        self.assertEqual(repository["s3"]["secret_key"], "the-secret")
        self.held.append((path, name, kwargs.get("retention_days")))
        return {"held_until": "2027-01-11T00:00:00Z"}

    def test_each_backup_is_held_once(self) -> None:
        written = self.export("Locked S3")

        self.assertEqual(self.held, [(f"lab/.abr-catalog/{SERVER_A}", written["name"], 30)])
        self.assertEqual(
            written["object_lock"], {"mode": "compliance", "retention_days": 30, "held_until": "2027-01-11T00:00:00Z"}
        )
        self.assertEqual(written["location"], f"s3://abr/lab/.abr-catalog/{SERVER_A}/{written['name']}.abrm")

    def test_an_older_one_still_held_stays_and_is_no_warning(self) -> None:
        refusal = StorageToolError("Object is WORM protected and cannot be overwritten")
        with patch.object(self.tool, "remove", side_effect=refusal):
            made = [self.export("Locked S3") for _ in range(config_backups.DEFAULT_KEEP + 1)]

        self.assertEqual((made[-1]["held"], made[-1]["removed"], made[-1]["warnings"]), ([made[0]["name"]], [], []))

    def test_a_backup_the_bucket_does_not_lock_fails_the_export(self) -> None:
        denied = StorageToolError("AccessDenied: retention refused")
        with patch.object(config_backup_copies, "apply_repository_immutability", side_effect=denied):
            refused = self.refused(self.export, "Locked S3")

        self.assertEqual((refused.status_code, refused.code), (502, "config_backup_not_locked"))

    def test_a_repository_without_object_lock_holds_nothing(self) -> None:
        self.assertIsNone(self.export()["object_lock"])
        self.assertEqual(self.held, [])


class RetentionTests(_Catalog):
    """What a config-backup job removes: the oldest it made itself, and never what others made."""

    def run_job(self, job_id: str, *, keep: int = 2, repositories: tuple[str, ...] = ("r1",)) -> dict[str, Any]:
        JOBS[job_id] = {
            "id": job_id, "name": f"Job {job_id}", "job_type": "config-backup",
            "config_backup": {"repository_ids": list(repositories), "keep": keep, "encryption_key": PASSWORD},
        }
        return config_backups.write_config_backup(REPOSITORIES["r1"], PASSWORD, job=JOBS[job_id])

    def test_a_job_keeps_the_newest_it_made(self) -> None:
        made = [self.run_job("a")["name"] for _ in range(4)]

        self.assertEqual(self.names(), made[2:])
        self.assertTrue(all(name.endswith("-job-a") for name in made))

    def test_two_jobs_and_exports_by_hand_never_remove_each_others(self) -> None:
        by_hand = self.export()["name"]
        first = [self.run_job("a", keep=1)["name"] for _ in range(1)]
        second = [self.run_job("b", keep=1)["name"] for _ in range(3)]

        self.assertEqual(self.names(), [by_hand, *first, second[-1]])

    def test_the_backups_of_a_deleted_job_count_for_the_only_job_left(self) -> None:
        self.run_job("gone")
        del JOBS["gone"]
        by_hand = self.export()["name"]

        made = [self.run_job("a")["name"] for _ in range(2)]

        self.assertEqual(self.names(), [by_hand, *made])

    def test_a_backup_dated_later_than_the_new_one_is_not_taken_for_an_older_one(self) -> None:
        ahead = datetime.now(timezone.utc) + timedelta(days=2)
        with patch.object(config_backup_copies, "_now", lambda: ahead):
            later = self.run_job("a", keep=1)["name"]

        made = self.run_job("a", keep=1)

        self.assertEqual((self.names(), made["removed"]), ([made["name"], later], []))

    def test_a_refusal_to_delete_is_a_warning_with_its_cause(self) -> None:
        old = self.run_job("a", keep=1)["name"]
        with patch.object(self.tool, "remove", side_effect=StorageToolError("Permission denied")):
            made = self.run_job("a", keep=1)

        self.assertEqual(len(made["warnings"]), 1)
        self.assertIn(f"{old} could not be removed: Permission denied", made["warnings"][0])

    def test_a_listing_that_does_not_show_the_new_backup_removes_nothing(self) -> None:
        old = self.run_job("a", keep=1)["name"]
        with patch.object(config_backup_copies, "list_repository_names", return_value=([], [old])):
            made = self.run_job("a", keep=1)

        self.assertEqual(self.names(), [old, made["name"]])
        self.assertIn("not in the repository's listing", made["warnings"][0])


class ListingTests(_Catalog):
    def test_every_server_is_listed_with_its_name_and_only_its_own_are_current_and_previous(self) -> None:
        mine = [self.export()["name"] for _ in range(3)]
        other = self.export_as_server_b()["name"]

        listed = catalog_snapshots.list_catalog_snapshots({"repo": "Main"})

        self.assertEqual(
            [(item["copy"], item["name"], item["server_name"], item["this_server"]) for item in listed["copies"]],
            [
                ("current", mine[2], "abr-01", True),
                ("previous", mine[1], "abr-01", True),
                (None, mine[0], "abr-01", True),
                (None, other, "abr-02", False),
            ],
        )
        self.assertEqual(
            [(server["server_id"], server["server_name"], server["count"]) for server in listed["servers"]],
            [(SERVER_A, "abr-01", 3), (SERVER_B, "abr-02", 1)],
        )
        self.assertEqual(listed["missing"], [])
        self.assertNotIn("archive_base64", json.dumps(listed))

    def test_one_that_cannot_be_read_is_listed_with_the_reason(self) -> None:
        damaged = self.export()
        config_backup_copies.forget_summaries()
        Path(damaged["location"]).write_text("not json", encoding="utf-8")

        listed = catalog_snapshots.list_catalog_snapshots({"repo": "Main"})

        self.assertEqual((listed["copies"][0]["name"], listed["missing"]), (damaged["name"], ["previous"]))
        self.assertIn("is not a configuration backup", listed["copies"][0]["error"])

    def test_a_repository_without_any_lists_none(self) -> None:
        listed = catalog_snapshots.list_catalog_snapshots({"repo": "Main"})

        self.assertEqual((listed["copies"], listed["servers"]), ([], []))
        self.assertEqual(listed["missing"], ["current", "previous"])


class ImportFromARepositoryTests(_Catalog):
    def test_the_current_the_previous_or_a_named_one_comes_back(self) -> None:
        names = []
        for job in ("j1", "j2", "j3"):
            JOBS[job] = {"id": job, "name": job}
            names.append(self.export()["name"])

        for which, jobs in ((None, ["j1", "j2", "j3"]), ("previous", ["j1", "j2"]), (names[0], ["j1"])):
            with self.subTest(which=which):
                JOBS.clear()
                restored = self.restore(**({"which": which} if which else {}))
                self.assertEqual(sorted(JOBS), jobs)
                self.assertEqual(restored["config_backup"]["name"], names[len(jobs) - 1])

    def test_a_wrong_password_and_a_name_of_something_else_are_refused(self) -> None:
        self.export()
        JOBS["mine"] = {"id": "mine", "name": "mine"}

        wrong = self.refused(self.restore, password="a wrong password")
        other = self.refused(self.restore, which="../../jobs-20261201T000000Z")

        self.assertEqual((wrong.code, other.code), ("wrong_password", "invalid_argument"))
        self.assertEqual(sorted(JOBS), ["mine"])

    def test_a_repository_without_a_configuration_backup_says_so(self) -> None:
        refused = self.refused(self.restore, "Offsite")

        self.assertEqual((refused.status_code, refused.code), (404, "config_backup_not_found"))

    def test_the_own_backup_is_taken_though_another_server_wrote_later(self) -> None:
        JOBS["job-of-a"] = {"id": "job-of-a", "name": "of server A"}
        self.export()
        self.export_as_server_b()
        JOBS.clear()

        restored = self.restore()

        self.assertEqual((sorted(JOBS), restored["config_backup"]["server_id"]), (["job-of-a"], SERVER_A))
        self.assertEqual(server_identity.server_id(), SERVER_A)

    def test_a_server_in_use_takes_the_backup_of_another_only_when_that_is_named(self) -> None:
        name = self.export_as_server_b()["name"]
        BACKUPS["p1"] = {"id": "p1", "repository_id": "r2"}

        for options in ({}, {"which": "previous"}, {"which": name}):
            with self.subTest(options=options):
                refused = self.refused(self.restore, **options)
                self.assertEqual((refused.status_code, refused.code), (409, "config_backup_server_needed"))
                self.assertIn(f"abr-02 ({SERVER_B})", refused.message)
                self.assertEqual([server["server_id"] for server in refused.details["servers"]], [SERVER_B])
        self.assertEqual((sorted(JOBS), server_identity.server_id()), ([], SERVER_A))

        self.restore(from_server="ABR-02")

        self.assertEqual((sorted(JOBS), server_identity.server_id()), (["job-of-b"], SERVER_B))

    def test_a_new_server_takes_the_backup_of_the_only_server_it_replaces(self) -> None:
        self.export_as_server_b()

        self.assertEqual(self.restore()["config_backup"]["server_name"], "abr-02")
        self.assertEqual(server_identity.server_id(), SERVER_B)

    def test_a_new_server_is_asked_which_when_several_wrote_there(self) -> None:
        self.export()
        named = self.export_as_server_b()["name"]
        with patch.object(server_identity, "_SERVER_ID", "server-new"):
            refused = self.refused(self.restore)
            unknown = self.refused(self.restore, from_server="abr-09")
            by_name = self.restore(which=named)

        self.assertEqual(refused.code, "config_backup_server_needed")
        self.assertIn(f"abr-01 ({SERVER_A})", refused.message)
        self.assertIn(f"abr-02 ({SERVER_B})", refused.message)
        self.assertEqual((unknown.status_code, unknown.code), (404, "config_backup_not_found"))
        self.assertEqual(by_name["config_backup"]["server_id"], SERVER_B)

    def test_an_archive_of_another_server_put_into_the_folder_changes_nothing(self) -> None:
        planted = Path(self.export()["location"])
        planted.write_bytes(Path(self.export_as_server_b()["location"]).read_bytes())

        refused = self.refused(self.restore)

        self.assertEqual((refused.status_code, refused.code), (422, "invalid_config_backup"))
        self.assertEqual((sorted(JOBS), server_identity.server_id()), ([], SERVER_A))

    def test_the_repository_added_to_read_the_backup_gives_way_to_the_restored_record(self) -> None:
        self.export()
        REPOSITORIES.clear()
        REPOSITORIES["added"] = {"id": "added", "name": "Read it", "type": "local", "path": str(self.root / "r1")}

        restored = self.restore("Read it")

        self.assertEqual(restored["config_backup"]["read_through_repository_replaced_by"], "r1")
        self.assertEqual(sorted(REPOSITORIES), ["r1", "r2"])


class ConfigBackupJobTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        app.dependency_overrides[require_session] = lambda: {"user_id": "u", "user_name": "admin", "role": "administrator"}
        self.addCleanup(app.dependency_overrides.pop, require_session, None)
        saved = dict(REPOSITORIES)
        self.client = self.enterContext(TestClient(app))
        # The server's start loads the catalog afresh
        REPOSITORIES.clear()
        REPOSITORIES.update(saved)

    def create(self, **body: Any) -> dict:
        response = self.client.post(
            "/api/v1/jobs/config-backup",
            json={"name": "Catalog", "repos": ["Main", "Offsite"], "password": PASSWORD, **body},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_a_job_is_created_with_its_repositories_and_never_shows_its_password(self) -> None:
        job = self.create(schedule={"type": "daily", "time": "01:00"})

        self.assertEqual(job["job_type"], "config-backup")
        self.assertEqual([repository["name"] for repository in job["config_backup"]["repositories"]], ["Main", "Offsite"])
        self.assertTrue(job["config_backup"]["password_set"])
        self.assertEqual(job["config_backup"]["keep"], 14)
        self.assertNotIn(PASSWORD, json.dumps(job))
        self.assertNotIn(PASSWORD, json.dumps(self.client.get("/api/v1/jobs").json()))

    def test_a_job_needs_a_repository_a_long_enough_password_and_a_count_in_range(self) -> None:
        for body in ({"repos": []}, {"password": "short"}, {"password": None}, {"keep": 0}, {"keep": 3651}):
            with self.subTest(body=body):
                response = self.client.post(
                    "/api/v1/jobs/config-backup", json={"name": "Catalog", "repos": ["Main"], "password": PASSWORD, **body}
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_an_edit_takes_repositories_password_and_count_and_refuses_backup_settings(self) -> None:
        job = self.create()

        edited = self.client.patch(
            f"/api/v1/jobs/{job['id']}", json={"repos": ["Offsite"], "password": "another password", "keep": 30}
        )
        refused = self.client.patch(f"/api/v1/jobs/{job['id']}", json={"retention_days": 7})

        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual([item["name"] for item in edited.json()["config_backup"]["repositories"]], ["Offsite"])
        self.assertEqual(JOBS[job["id"]]["config_backup"]["encryption_key"], "another password")
        self.assertEqual(edited.json()["config_backup"]["keep"], 30)
        self.assertEqual(refused.status_code, 422, refused.text)
        self.assertIn("retention_days", refused.text)

    def test_a_run_stores_the_backup_in_each_repository_and_names_one_that_failed(self) -> None:
        job = self.create()
        self.tool.full.add("r2")
        started = job_start.start_job_record(job["id"])
        task = TASKS[started["session_ids"][0]] if "session_ids" in started else next(iter(TASKS.values()))

        reported: list[dict] = []
        finished = run_task(dict(task), progress_callback=reported.append)

        self.assertEqual(finished["status"], "completed", finished)
        warnings = [update["warning"] for update in reported if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["config_backup_failed"])
        self.assertIn("No space left", warnings[0]["message"])
        results = {entry["repository_id"]: entry["status"] for entry in finished["result"]["repositories"]}
        self.assertEqual(results, {"r1": "ok", "r2": "failed"})
        self.assertIn("No space left", finished["result"]["warnings"][0])
        self.assertEqual([name.rpartition("-job-")[2] for name in self.names()], [job["id"]])

    def test_a_restore_on_a_new_server_records_the_session_that_wrote_the_backup_as_completed(self) -> None:
        job = self.create()
        started = job_start.start_job_record(job["id"])
        task = TASKS[started["session_ids"][0]] if "session_ids" in started else next(iter(TASKS.values()))
        run_task(dict(task), progress_callback=None)
        TASKS.clear()

        restored = catalog_snapshots.import_catalog_snapshot({"password": PASSWORD, "repo": "Main"})

        self.assertEqual((restored["sessions_ended"], restored["sessions_kept"]), ([task["id"]], []))
        self.assertEqual(TASKS[task["id"]]["status"], "completed")
        self.assertIn("wrote the configuration backup that was imported", TASKS[task["id"]]["result"]["message"])

    def test_a_run_keeps_the_count_of_the_job_and_warns_of_one_it_could_not_remove(self) -> None:
        job = self.create(repos=["Main"], keep=1)
        old = config_backups.write_config_backup(REPOSITORIES["r1"], PASSWORD, job=JOBS[job["id"]])["name"]
        job_start.start_job_record(job["id"])

        reported: list[dict] = []
        with patch.object(self.tool, "remove", side_effect=StorageToolError("Permission denied")):
            finished = run_task(dict(next(iter(TASKS.values()))), progress_callback=reported.append)

        self.assertEqual(finished["status"], "completed", finished)
        warnings = [update["warning"] for update in reported if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["config_backup_warning"])
        message = warnings[0]["message"]
        self.assertIn(f"Repository Main: The older configuration backup {old} could not be removed", message)

    def test_a_run_that_no_repository_took_fails(self) -> None:
        job = self.create(repos=["Main"])
        self.tool.full.add("r1")
        job_start.start_job_record(job["id"])

        finished = run_task(dict(next(iter(TASKS.values()))))

        self.assertEqual(finished["status"], "failed")

    def test_the_scheduler_starts_a_due_job_once(self) -> None:
        job = self.create(schedule={"type": "periodic", "interval_minutes": 60})
        stored = dict(JOBS[job["id"]])
        stored["next_incremental_run_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        JOBS[job["id"]] = stored

        scheduler = JobScheduler()
        scheduler._dispatch_due_jobs()
        scheduler._dispatch_due_jobs()

        sessions = [task for task in TASKS.values() if task.get("job_id") == job["id"]]
        self.assertEqual(len(sessions), 1)
        self.assertEqual((sessions[0]["task_type"], sessions[0]["trigger"]), ("config-backup", "schedule"))


if __name__ == "__main__":
    unittest.main()
