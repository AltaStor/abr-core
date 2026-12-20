# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.api.auth_guard import require_session
from python.srv.backup_server import app
from python.srv.core import mongo_db_wrapper
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS, USERS
from python.srv.core.secure_archive import decrypt_payload
from python.srv.core.storage_tool import MetadataNotFound, StorageToolError
from python.srv.core.task_executor import run_task
from python.srv.services import config_backups
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import catalog_snapshots, job_start

PASSWORD = "correct horse battery staple"


class _RepositoryRoot:
    """Stands in for the disk tool's meta_save and meta_load on the root of file repositories."""

    def __init__(self) -> None:
        self.saved: list[tuple[str, str]] = []
        self.refuse: set[str] = set()

    def save(self, repository: dict[str, Any], abr_path: str, name: str, text: str, **_kwargs: Any) -> None:
        if repository["id"] in self.refuse:
            raise StorageToolError("Failed to write metadata: No space left on device")
        self.saved.append((repository["id"], name))
        (Path(abr_path) / f"{name}.abrm").write_text(text, encoding="utf-8")

    def load_to_file(self, repository: dict[str, Any], abr_path: str, name: str, target: Path, **_kwargs: Any) -> None:
        stored = Path(abr_path) / f"{name}.abrm"
        if not stored.is_file():
            raise MetadataNotFound(f"no metadata is stored under '{stored}'")
        target.write_text(stored.read_text(encoding="utf-8"), encoding="utf-8")


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES, TASKS, USERS):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for repository_id, name in (("r1", "Main"), ("r2", "Offsite")):
            (self.root / repository_id).mkdir()
            (self.root / repository_id).chmod(0o750)
            REPOSITORIES[repository_id] = {
                "id": repository_id, "name": name, "type": "local", "path": str(self.root / repository_id)
            }
        self.store = _RepositoryRoot()
        self.enterContext(patch.object(config_backups, "save_metadata", self.store.save))
        self.enterContext(patch.object(config_backups, "load_metadata_to_file", self.store.load_to_file))

    def envelope(self, repository_id: str, name: str = config_backups.CONFIG_BACKUP_NAME) -> dict:
        return json.loads((self.root / repository_id / f"{name}.abrm").read_text(encoding="utf-8"))


class ExportIntoARepositoryTests(_Catalog):
    def test_the_export_narrows_a_repository_folder_the_tool_would_refuse_and_says_so(self) -> None:
        (self.root / "r1").chmod(0o755)

        with self.assertLogs("python.srv.services.engine.repository_checks", "INFO"):
            narrowed = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})
        again = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})

        self.assertEqual((self.root / "r1").stat().st_mode & 0o777, 0o750)
        self.assertEqual(len(narrowed["warnings"]), 1)
        self.assertIn(f"Repository path {self.root / 'r1'} had mode 0755 and has 0750 now", narrowed["warnings"][0])
        self.assertNotIn("warnings", narrowed["config_backup"])
        self.assertEqual(again["warnings"], [])

    def test_the_export_goes_into_the_repository_root_and_keeps_the_copy_it_replaces(self) -> None:
        first = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})
        self.assertFalse(first["config_backup"]["previous_kept"])
        self.assertNotIn("archive_base64", first)
        JOBS["j1"] = {"id": "j1", "name": "added later"}

        second = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})

        self.assertTrue(second["config_backup"]["previous_kept"])
        self.assertEqual(
            sorted(path.name for path in (self.root / "r1").iterdir()),
            ["abr-config-backup-previous.abrm", "abr-config-backup.abrm"],
        )
        current = self.envelope("r1")
        previous = self.envelope("r1", config_backups.PREVIOUS_CONFIG_BACKUP_NAME)
        self.assertEqual((current["counts"]["jobs"], previous["counts"]["jobs"]), (1, 0))
        self.assertEqual(current["format"], "altastor-config-backup")
        archive = decrypt_payload(base64.b64decode(current["archive_base64"]), PASSWORD)
        self.assertIn("j1", archive["catalog"]["jobs"])
        self.assertEqual(archive["server"]["server_id"], current["server_id"])

    def test_the_copies_are_listed_without_the_password(self) -> None:
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo_id": "r1"})

        listed = catalog_snapshots.list_catalog_snapshots({"repo": "Main"})

        self.assertEqual([item["copy"] for item in listed["copies"]], ["current"])
        self.assertEqual(listed["missing"], ["previous"])
        self.assertNotIn("archive_base64", json.dumps(listed))

    def test_the_tool_gets_the_stored_credentials_of_an_s3_repository(self) -> None:
        REPOSITORIES["s3"] = {
            "id": "s3", "name": "Offsite S3", "type": "s3",
            "s3": {"bucket": "abr", "prefix": "lab", "access_key": "AK", "secret_key": "the-secret"},
        }
        given: list[dict] = []
        with patch.object(config_backups, "save_metadata", lambda repository, *args, **kwargs: given.append(repository)), patch.object(
            config_backups, "load_metadata_to_file", side_effect=MetadataNotFound("none")
        ):
            catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Offsite S3"})

        self.assertEqual(given[0]["s3"]["secret_key"], "the-secret")

    def s3_with_object_lock(self) -> None:
        REPOSITORIES["s3"] = {
            "id": "s3", "name": "Locked S3", "type": "s3",
            "s3": {"bucket": "abr", "prefix": "lab", "immutability": {"mode": "compliance", "retention_days": 30}},
        }
        stored = {config_backups.CONFIG_BACKUP_NAME: "{}"}
        self.enterContext(patch.object(config_backups, "save_metadata", lambda repository, path, name, text, **kw: stored.update({name: text})))
        self.enterContext(
            patch.object(
                config_backups,
                "load_metadata_to_file",
                lambda repository, path, name, target, **kw: target.write_text(stored[name]),
            )
        )

    def test_both_copies_are_held_for_the_retention_of_an_object_lock_repository(self) -> None:
        self.s3_with_object_lock()
        held: list[tuple] = []

        def hold(repository, path, name, **kwargs):
            held.append((path, name, kwargs.get("retention_days")))
            return {"held_until": "2027-01-11T00:00:00Z"}

        with patch.object(config_backups, "apply_repository_immutability", side_effect=hold):
            written = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Locked S3"})["config_backup"]

        self.assertEqual(
            held,
            [("lab", config_backups.PREVIOUS_CONFIG_BACKUP_NAME, 30), ("lab", config_backups.CONFIG_BACKUP_NAME, 30)],
        )
        self.assertEqual(
            written["object_lock"], {"mode": "compliance", "retention_days": 30, "held_until": "2027-01-11T00:00:00Z"}
        )

    def test_a_copy_the_bucket_does_not_lock_fails_the_backup(self) -> None:
        self.s3_with_object_lock()
        refused = StorageToolError("AccessDenied: retention refused")

        with patch.object(config_backups, "apply_repository_immutability", side_effect=refused), self.assertRaises(ApiError) as raised:
            catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Locked S3"})

        self.assertEqual((raised.exception.status_code, raised.exception.code), (502, "config_backup_not_locked"))

    def test_a_repository_without_object_lock_holds_nothing(self) -> None:
        with patch.object(config_backups, "apply_repository_immutability") as hold:
            written = catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})["config_backup"]

        hold.assert_not_called()
        self.assertIsNone(written["object_lock"])

    def test_a_short_password_is_refused_before_the_repository_is_touched(self) -> None:
        with self.assertRaises(ApiError) as raised:
            catalog_snapshots.export_catalog_snapshot({"password": "short", "repo": "Main"})

        self.assertEqual(raised.exception.code, "invalid_argument")
        self.assertEqual(self.store.saved, [])


class ImportFromARepositoryTests(_Catalog):
    def test_the_current_or_the_previous_copy_comes_back_and_a_wrong_password_is_refused(self) -> None:
        JOBS["j1"] = {"id": "j1", "name": "first"}
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})
        JOBS["j2"] = {"id": "j2", "name": "second"}
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})
        JOBS.clear()

        with self.assertRaises(ApiError) as raised:
            catalog_snapshots.import_catalog_snapshot({"password": "a wrong password", "repo": "Main"})
        self.assertEqual(raised.exception.code, "wrong_password")

        restored = catalog_snapshots.import_catalog_snapshot({"password": PASSWORD, "repo": "Main", "which": "previous"})

        self.assertEqual(restored["config_backup"]["copy"], "previous")
        self.assertEqual(sorted(JOBS), ["j1"])

    def test_a_repository_without_a_configuration_backup_says_so(self) -> None:
        with self.assertRaises(ApiError) as raised:
            catalog_snapshots.import_catalog_snapshot({"password": PASSWORD, "repo": "Offsite"})

        self.assertEqual((raised.exception.status_code, raised.exception.code), (404, "config_backup_not_found"))

    def test_the_repository_added_to_read_the_backup_gives_way_to_the_restored_record(self) -> None:
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo": "Main"})
        REPOSITORIES.clear()
        REPOSITORIES["added"] = {"id": "added", "name": "Read it", "type": "local", "path": str(self.root / "r1")}

        restored = catalog_snapshots.import_catalog_snapshot({"password": PASSWORD, "repo": "Read it"})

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
        self.assertNotIn(PASSWORD, json.dumps(job))
        self.assertNotIn(PASSWORD, json.dumps(self.client.get("/api/v1/jobs").json()))

    def test_a_job_needs_a_repository_and_a_long_enough_password(self) -> None:
        for body in ({"repos": []}, {"password": "short"}, {"password": None}):
            with self.subTest(body=body):
                response = self.client.post(
                    "/api/v1/jobs/config-backup", json={"name": "Catalog", "repos": ["Main"], "password": PASSWORD, **body}
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_an_edit_takes_repositories_and_password_and_refuses_backup_settings(self) -> None:
        job = self.create()

        edited = self.client.patch(f"/api/v1/jobs/{job['id']}", json={"repos": ["Offsite"], "password": "another password"})
        refused = self.client.patch(f"/api/v1/jobs/{job['id']}", json={"retention_days": 7})

        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual([item["name"] for item in edited.json()["config_backup"]["repositories"]], ["Offsite"])
        self.assertEqual(JOBS[job["id"]]["config_backup"]["encryption_key"], "another password")
        self.assertEqual(refused.status_code, 422, refused.text)
        self.assertIn("retention_days", refused.text)

    def test_a_run_stores_the_backup_in_each_repository_and_names_one_that_failed(self) -> None:
        job = self.create()
        self.store.refuse.add("r2")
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
        self.assertTrue((self.root / "r1" / "abr-config-backup.abrm").is_file())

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

    def test_a_run_that_narrowed_a_repository_folder_says_so_in_its_warnings(self) -> None:
        job = self.create()
        (self.root / "r2").chmod(0o755)
        job_start.start_job_record(job["id"])

        reported: list[dict] = []
        finished = run_task(dict(next(iter(TASKS.values()))), progress_callback=reported.append)

        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual((self.root / "r2").stat().st_mode & 0o777, 0o750)
        warnings = [update["warning"] for update in reported if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["repository_folder_mode"])
        note = f"Repository path {self.root / 'r2'} had mode 0755 and has 0750 now"
        self.assertIn(note, warnings[0]["message"])
        self.assertEqual(len(finished["result"]["warnings"]), 1)
        self.assertIn(note, finished["result"]["warnings"][0])
        self.assertEqual([entry["status"] for entry in finished["result"]["repositories"]], ["ok", "ok"])

    def test_a_run_that_no_repository_took_fails(self) -> None:
        job = self.create(repos=["Main"])
        self.store.refuse.add("r1")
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
