# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The repository marker and the job definitions, and the rebuild and repo add that read them."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import catalog_folder, repository_catalog, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_records, repository_admin, session_records
from python.tests.srv.backup.test_repository_rebuild import (
    INVENTORY,
    JOB_DAILY,
    OLD_SERVER,
    OWN_SERVER,
    _Rebuild,
)

SECRETS = (
    "job-key-secret",
    "config-password-secret",
    "inventory-password-secret",
    "inventory-token-secret",
    "root-user-name",
    "host-account-name",
    "host-password-secret",
    "share-password-secret",
    "S3-ACCESS-KEY-ID",
    "s3-secret-key",
    "userinfo-password",
)


class _Catalog(_Rebuild):
    """A catalog with one job of every secret the definitions must leave out."""

    def setUp(self) -> None:
        super().setUp()
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)
        self.state: dict[str, dict[str, Any]] = {}
        for target in ("load_system_state", "persist_system_state"):
            replacement = self.state.get if target.startswith("load") else self._persist_state
            self.enterContext(patch.object(repository_catalog, target, replacement))

    def _persist_state(self, record: dict[str, Any]) -> None:
        self.state[record["id"]] = record

    def catalog(self) -> None:
        HYPERVISORS[INVENTORY] = {
            "id": INVENTORY,
            "name": "PVE-Lab",
            "kind": "proxmox-ve",
            "address": "https://root-user-name:userinfo-password@pve.lab:8006",
            "status": "available",
            "username": "root-user-name",
            "metadata": {
                "port": 8006,
                "token": "inventory-token-secret",
                "credentials": {"username": "root-user-name", "password": "inventory-password-secret"},
            },
        }
        RESOURCES_BY_HV[INVENTORY] = {("host", "pve-1"): {"resource_type": "host", "name": "pve-1"}}
        JOBS[JOB_DAILY] = {
            "id": JOB_DAILY,
            "name": "Daily",
            "job_type": "backup",
            "inventory_id": INVENTORY,
            "vm_ids": ["9500"],
            "vm_names": ["web-01"],
            "repo_id": "repo",
            "schedule": {"enabled": True, "type": "daily", "time": "01:00", "timezone": "UTC"},
            "retention_days": 30,
            "retention_min_fulls": 2,
            "gfs": {"weekly": 4, "monthly": 3, "yearly": 1, "enabled": True},
            "enabled": True,
            "description": "host-password-secret typed into a description",
            "task_parameters": {"compression_level": 5, "encryption_enabled": True, "encryption_key": "job-key-secret"},
            "created_at": "2026-11-01T00:00:00+00:00",
        }
        JOBS["config-job"] = {
            "id": "config-job",
            "name": "Catalog",
            "job_type": "config-backup",
            "config_backup": {"repository_ids": ["repo"], "encryption_key": "config-password-secret"},
            "enabled": True,
        }
        REPOSITORIES["smb"] = {
            "id": "smb",
            "name": "Share",
            "type": "smb",
            "path": str(self.root.parent / "share"),
            "metadata": {
                "server": "files01",
                "share": "backups",
                "username": "root-user-name",
                "password": "share-password-secret",
                "host_username": "host-account-name",
                "host_password": "host-password-secret",
            },
        }
        REPOSITORIES["s3"] = {
            "id": "s3",
            "name": "Bucket",
            "type": "s3",
            "metadata": {
                "s3": {
                    "bucket": "backups",
                    "prefix": "abr",
                    "access_key": "S3-ACCESS-KEY-ID",
                    "secret_key": "s3-secret-key",
                    "endpoint_url": "https://minio.lab:9000",
                }
            },
        }

    def definitions_files(self, server: str = OWN_SERVER) -> list[Path]:
        return sorted((self.root / ".abr-catalog" / server).glob("jobs-*.abrm"))


class JobDefinitionsTests(_Catalog):
    def test_no_credential_key_or_user_name_reaches_the_definitions(self) -> None:
        self.catalog()

        text = json.dumps(repository_catalog.job_definitions())

        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertIn("https://pve.lab:8006", text)

    def test_they_name_the_jobs_their_policies_and_the_inventory(self) -> None:
        self.catalog()

        document = repository_catalog.job_definitions()

        daily = next(job for job in document["jobs"] if job["id"] == JOB_DAILY)
        self.assertEqual((daily["retention_days"], daily["gfs"]["weekly"], daily["enabled"]), (30, 4, True))
        self.assertEqual(daily["task_parameters"], {"compression_level": 5, "encryption_enabled": True})
        self.assertEqual(document["inventories"][0]["nodes"], ["pve-1"])
        share = next(item for item in document["repositories"] if item["id"] == "smb")
        self.assertTrue(share["has_host_account"])

    def test_the_states_of_marked_and_deleted_points_are_named_by_their_session(self) -> None:
        self.catalog()
        BACKUPS["p1"] = {
            "id": "p1",
            "repository_id": "repo",
            "origin": {"task_id": "t1"},
            "gfs_marks": {"weekly": True, "monthly": False, "yearly": False},
        }
        BACKUPS["p2"] = {
            "id": "p2",
            "repository_id": "repo",
            "origin": {"task_id": "t2"},
            "status": "deleted",
            "deleted_at": "2026-12-01T00:00:00+00:00",
            "deleted_by": "root-user-name",
            "purge_after": "2026-12-08T00:00:00+00:00",
        }
        BACKUPS["p3"] = {"id": "p3", "repository_id": "repo", "origin": {"task_id": "t3"}, "status": "available"}

        states = repository_catalog.job_definitions()["restore_points"]

        self.assertEqual([state["task_id"] for state in states], ["t1", "t2"])
        self.assertEqual(states[0]["gfs"], ["weekly"])
        self.assertNotIn("deleted_by", states[1])

    def test_the_newest_fourteen_are_kept(self) -> None:
        self.catalog()
        document = repository_catalog.job_definitions()

        names = [repository_catalog.write_job_definitions(REPOSITORIES["repo"], document) for _ in range(17)]

        self.assertEqual([path.stem for path in self.definitions_files()], sorted(names)[-14:])

    def locked_bucket(self, days: int = 1) -> dict[str, Any]:
        self.tool.bucket_root = self.root
        self.enterContext(patch.object(repository_catalog, "apply_repository_immutability"))
        REPOSITORIES["locked"] = {
            "id": "locked",
            "name": "Locked",
            "type": "s3",
            "s3": {"bucket": "backups", "immutability": {"mode": "governance", "retention_days": days}},
        }
        return REPOSITORIES["locked"]

    def write_at(self, repository: dict[str, Any], *moments: datetime) -> list[str]:
        document = repository_catalog.job_definitions()
        names = []
        for moment in moments:
            with patch.object(repository_catalog, "_now", return_value=moment):
                names.append(repository_catalog.write_job_definitions(repository, document))
        return names

    def test_one_object_lock_still_holds_is_not_tried_until_its_hold_ends(self) -> None:
        self.catalog()
        repository = self.locked_bucket(days=1)
        start = datetime(2026, 12, 24, tzinfo=timezone.utc)
        with patch.object(self.tool, "remove", wraps=self.tool.remove) as remove:
            names = self.write_at(repository, *(start + timedelta(minutes=15 * index) for index in range(20)))
            remove.assert_not_called()

            names += self.write_at(repository, start + timedelta(days=1, minutes=30))

        self.assertEqual(sorted(call.args[2] for call in remove.call_args_list), names[:3])
        self.assertEqual([path.stem for path in self.definitions_files()], names[3:])

    def test_only_a_refusal_by_a_hold_is_kept_out_of_the_warnings(self) -> None:
        self.catalog()
        start = datetime(2026, 12, 20, tzinfo=timezone.utc)
        worm = "deleteObject: InvalidRequest: Object is WORM protected and cannot be overwritten"
        denied = "deleteObject: AccessDenied: Access Denied."
        for repository, quiet in ((self.locked_bucket(), True), (REPOSITORIES["repo"], False)):
            with self.subTest(repository["name"]):
                for path in self.definitions_files():
                    path.unlink()
                moments = [start + timedelta(minutes=index) for index in range(14)]
                with patch.object(self.tool, "remove", side_effect=StorageToolError(worm)) as remove:
                    names = self.write_at(repository, *moments, start + timedelta(days=1, seconds=30))

                self.assertEqual([call.args[2] for call in remove.call_args_list], names[:1])
                self.assertEqual(len(self.definitions_files()), 15)
                expected = remove.call_args.kwargs["quiet_failure"]
                self.assertEqual((expected(worm), expected(denied)), (quiet, False))

    def test_they_are_written_at_once_after_a_backup_and_daily(self) -> None:
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        start = datetime.now(timezone.utc)
        write = repository_catalog.write_due_job_definitions

        self.assertEqual(write(start), {"repo": None})
        self.assertEqual(write(start + timedelta(minutes=30)), {})
        TASKS["t1"] = {"id": "t1", "result": {"point_id": "p1", "finished_at": (start + timedelta(hours=1)).isoformat()}}
        self.assertEqual(write(start + timedelta(hours=2)), {"repo": None})
        self.assertEqual(write(start + timedelta(hours=20)), {})
        self.assertEqual(write(start + timedelta(hours=27)), {"repo": None})
        self.assertEqual(len(self.definitions_files()), 3)
        self.assertTrue((self.root / ".abr-catalog" / "repository.abrm").is_file())

    def test_a_repository_whose_folder_is_gone_does_not_get_a_new_one(self) -> None:
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        start = datetime.now(timezone.utc)
        away = self.root.with_name("not-mounted")
        self.root.rename(away)

        problem = repository_catalog.write_due_job_definitions(start)["repo"]

        self.assertIn(f"The folder {self.root} of repository Main does not exist", problem)
        self.assertFalse(self.root.exists())

        away.rename(self.root)
        self.assertEqual(repository_catalog.write_due_job_definitions(start + timedelta(days=1)), {"repo": None})

    def test_a_last_write_ahead_of_the_clock_counts_as_long_ago(self) -> None:
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        start = datetime.now(timezone.utc)
        write = repository_catalog.write_due_job_definitions
        self.assertEqual(write(start + timedelta(days=2)), {"repo": None})

        with self.assertLogs(repository_catalog.logger, "WARNING") as logged:
            self.assertEqual(write(start), {"repo": None})

        self.assertIn("later than the server's clock", logged.output[0])
        self.assertEqual(write(start + timedelta(minutes=30)), {})
        TASKS["t1"] = {"id": "t1", "result": {"point_id": "p1", "finished_at": (start + timedelta(hours=1)).isoformat()}}
        self.assertEqual(write(start + timedelta(hours=2)), {"repo": None})

    def test_a_failed_write_dated_ahead_of_the_clock_is_tried_again(self) -> None:
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        start = datetime.now(timezone.utc)
        failed = {"at": (start + timedelta(days=2)).isoformat(), "error": "no room"}
        self.state[repository_catalog.STATE_ID] = {
            "id": repository_catalog.STATE_ID,
            "written_at": start.isoformat(),
            "repositories": {"repo": failed},
        }

        due = repository_catalog.due_repositories(start + timedelta(minutes=5))

        self.assertEqual([repository["id"] for repository in due], ["repo"])

    def test_a_backup_dated_ahead_of_the_clock_does_not_make_every_check_due(self) -> None:
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        start = datetime.now(timezone.utc)
        write = repository_catalog.write_due_job_definitions
        TASKS["t1"] = {"id": "t1", "result": {"point_id": "p1", "finished_at": (start + timedelta(days=4)).isoformat()}}

        self.assertEqual(write(start), {"repo": None})
        self.assertEqual(write(start + timedelta(minutes=20)), {})
        self.assertEqual(write(start + timedelta(minutes=40)), {})

    def test_definitions_dated_ahead_of_the_clock_are_read_after_the_others(self) -> None:
        self.catalog()
        start = datetime.now(timezone.utc)
        with patch.object(repository_catalog, "_now", lambda: start + timedelta(days=2)):
            repository_catalog.write_job_definitions(REPOSITORIES["repo"], repository_catalog.job_definitions())
        JOBS[JOB_DAILY]["retention_days"] = 7
        repository_catalog.write_job_definitions(REPOSITORIES["repo"], repository_catalog.job_definitions())

        newest = repository_catalog.show_job_definitions("repo")["servers"][0]["newest"]

        daily = next(job for job in newest["jobs"] if job["id"] == JOB_DAILY)
        self.assertEqual(daily["retention_days"], 7)

    def test_a_server_without_jobs_writes_none(self) -> None:
        self.assertEqual(repository_catalog.write_due_job_definitions(), {})

        JOBS["placeholder"] = {"id": "placeholder", "recovered": {"source": "manifest", "confirmed": False}}

        self.assertEqual(repository_catalog.write_due_job_definitions(), {})


class RebuildWithJobDefinitionsTests(_Catalog):
    def lost_catalog(self, *, server: str = OWN_SERVER) -> None:
        """Two sessions of the job, its definitions with GFS marks and a deleted point, and then an empty catalog."""
        self.catalog()
        del REPOSITORIES["smb"], REPOSITORIES["s3"]
        BACKUPS["p-t1"] = {
            "id": "p-t1",
            "repository_id": "repo",
            "origin": {"task_id": "t1"},
            "gfs_marks": {"weekly": True},
        }
        BACKUPS["p-t2"] = {
            "id": "p-t2",
            "repository_id": "repo",
            "origin": {"task_id": "t2"},
            "status": "deleted",
            "deleted_at": "2026-12-03T00:00:00+00:00",
            "purge_after": "2026-12-04T00:00:00+00:00",
        }
        with patch.object(repository_catalog.server_identity, "server_id", lambda: server):
            repository_catalog.write_job_definitions(REPOSITORIES["repo"], repository_catalog.job_definitions())
        for table in (BACKUPS, JOBS, HYPERVISORS, TASKS):
            table.clear()
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", server_id=server)
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), server_id=server)

    def test_jobs_come_back_with_their_schedules_and_policies_and_stay_disabled(self) -> None:
        self.lost_catalog()

        report = self.rebuild()

        self.assertEqual(report["jobs"][0]["source"], "job-definitions")
        daily = JOBS[JOB_DAILY]
        self.assertFalse(daily["enabled"])
        self.assertEqual((daily["retention_days"], daily["gfs"]["monthly"]), (30, 3))
        self.assertEqual(daily["schedule"]["time"], "01:00")
        self.assertTrue(job_records.recovered_job_unconfirmed(daily))
        inventory = HYPERVISORS[INVENTORY]
        self.assertEqual((inventory["status"], inventory["address"]), ("placeholder", "https://pve.lab:8006"))
        self.assertTrue(report["job_definitions"]["used"])

    def test_definitions_dated_ahead_of_the_clock_give_way_to_the_ones_written_since(self) -> None:
        self.lost_catalog()
        document = json.loads(self.definitions_files()[0].read_text())
        next(job for job in document["jobs"] if job["id"] == JOB_DAILY)["schedule"]["time"] = "05:00"
        ahead = datetime.now(timezone.utc) + timedelta(days=2)
        with patch.object(repository_catalog, "_now", lambda: ahead):
            repository_catalog.write_job_definitions(REPOSITORIES["repo"], document)

        self.rebuild()

        self.assertEqual(JOBS[JOB_DAILY]["schedule"]["time"], "01:00")

    def test_points_get_their_gfs_marks_and_the_recycle_bin_back_with_time_to_undelete(self) -> None:
        self.lost_catalog()

        report = self.rebuild()

        self.assertEqual(report["restore_point_states"], {"gfs": 1, "recycle_bin": 1})
        self.assertTrue(BACKUPS["p-t1"]["gfs_marks"]["weekly"])
        deleted = BACKUPS["p-t2"]
        self.assertEqual((deleted["status"], deleted["status_before_delete"]), ("deleted", "available"))
        self.assertGreater(deleted["purge_after"], (datetime.now(timezone.utc) + timedelta(days=6)).isoformat())

    def test_the_definitions_of_an_adopted_server_are_used(self) -> None:
        self.lost_catalog(server=OLD_SERVER)

        report = self.rebuild(dry_run=True, adopt_server_id=OLD_SERVER)

        self.assertEqual(report["jobs"][0]["source"], "job-definitions")
        self.assertEqual(report["job_definitions"]["server_id"], OLD_SERVER)
        self.assertEqual(JOBS, {})

    def test_a_new_server_takes_the_definitions_of_the_lost_one_for_sessions_that_name_no_server(self) -> None:
        self.lost_catalog(server=OLD_SERVER)
        for folder in (self.root / JOB_DAILY / "9500").iterdir():
            manifest = json.loads((folder / "manifest.abrm").read_text(encoding="utf-8"))
            del manifest["server_id"]
            (folder / "manifest.abrm").write_text(json.dumps(manifest), encoding="utf-8")

        report = self.rebuild()

        self.assertEqual(report["jobs"][0]["source"], "job-definitions")
        self.assertEqual(report["job_definitions"]["server_id"], OLD_SERVER)

    def test_the_rebuild_session_answers_with_the_report(self) -> None:
        self.lost_catalog()

        report = self.rebuild()

        session = session_records.session_to_dto(TASKS[report["session_id"]], include_logs=False)
        self.assertEqual(session["rebuild"]["registered"]["points"], 2)

    def test_a_job_the_newest_definitions_lack_comes_from_an_older_document(self) -> None:
        self.lost_catalog()
        newer = repository_catalog.job_definitions()
        repository_catalog.write_job_definitions(REPOSITORIES["repo"], newer)

        report = self.rebuild()

        self.assertEqual(report["jobs"][0]["source"], "job-definitions")


class RepoAddTests(_Catalog):
    def location(
        self, *, server: str = OLD_SERVER, age: timedelta = timedelta(days=7), marker_id: str = "repo-old"
    ) -> Path:
        """A folder another server wrote sessions and its marker into."""
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", server_id=server)
        folder = self.root / ".abr-catalog"
        folder.mkdir()
        marker = {
            "format": "altastor-repository",
            "repository_id": marker_id,
            "repository_name": "Main",
            "server_id": server,
            "written_at": (datetime.now(timezone.utc) - age).isoformat(),
        }
        (folder / "repository.abrm").write_text(json.dumps(marker), encoding="utf-8")
        REPOSITORIES.clear()
        return self.root

    def add(self, **extra: Any) -> dict[str, Any]:
        return repository_admin.create_repository_record({"name": "Again", "type": "local", "path": str(self.root), **extra})

    def marker(self) -> dict[str, Any]:
        return json.loads((self.root / ".abr-catalog" / "repository.abrm").read_text(encoding="utf-8"))

    def test_the_repository_takes_the_id_and_the_marker_names_this_server(self) -> None:
        self.location()

        created = self.add()

        self.assertEqual(created["id"], "repo-old")
        self.assertEqual((created["found"]["sessions"], created["found"]["vms"]), (1, 1))
        self.assertTrue(created["found"]["adopted"])
        self.assertIn("abr repo rebuild", created["found"]["summary"])
        self.assertEqual(self.marker()["server_id"], OWN_SERVER)

    def test_without_a_marker_the_id_comes_from_the_manifests(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1)
        REPOSITORIES.clear()

        self.assertEqual(self.add()["id"], "repo-old")

    def test_the_manifests_name_the_id_when_the_marker_names_another(self) -> None:
        self.location(marker_id="repo-forged")

        created = self.add()

        self.assertEqual(created["id"], "repo-old")
        self.assertEqual(created["found"]["repository_id"], "repo-old")
        self.assertTrue(created["found"]["adopted"])

    def name_in_manifest(self, folder: Path, repository_id: str | None) -> None:
        path = folder / "manifest.abrm"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["repository_id"] = repository_id
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_the_marker_names_the_id_when_a_manifest_names_it_too(self) -> None:
        self.location(marker_id="repo-new")
        newer = self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", server_id=OLD_SERVER)
        self.name_in_manifest(newer, "repo-new")

        self.assertEqual(self.add()["id"], "repo-new")

    def test_no_id_is_taken_when_the_manifests_name_others_than_the_marker(self) -> None:
        self.location(marker_id="repo-forged")
        newer = self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", server_id=OLD_SERVER)
        self.name_in_manifest(newer, "repo-other")

        created = self.add()

        self.assertNotIn(created["id"], {"repo-forged", "repo-old", "repo-other"})
        self.assertFalse(created["found"]["adopted"])

    def test_the_marker_names_the_id_when_the_manifests_name_none(self) -> None:
        self.location(marker_id="repo-marked")
        self.name_in_manifest(self.root / JOB_DAILY / "9500" / "t1", None)

        self.assertEqual(self.add()["id"], "repo-marked")

    def test_the_marker_names_the_id_when_the_manifests_cannot_be_read(self) -> None:
        self.location(marker_id="repo-marked")
        (self.root / JOB_DAILY / "9500" / "t1" / "manifest.abrm").write_text("{not json", encoding="utf-8")

        self.assertEqual(self.add()["id"], "repo-marked")

    def test_with_a_marker_only_the_newest_manifests_are_read(self) -> None:
        self.location()

        fetch = session_manifests.fetch_repository_manifests
        with patch.object(session_manifests, "fetch_repository_manifests", wraps=fetch) as whole:
            self.assertEqual(self.add()["id"], "repo-old")

        whole.assert_not_called()

    def test_without_a_marker_the_manifests_are_read_whole(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        REPOSITORIES.clear()

        fetch = session_manifests.fetch_repository_manifests
        with patch.object(session_manifests, "fetch_repository_manifests", wraps=fetch) as whole:
            self.assertEqual(self.add()["id"], "repo-old")

        whole.assert_called()

    def test_a_location_another_server_wrote_lately_needs_force(self) -> None:
        self.location(age=timedelta(hours=3))

        with self.assertRaises(ApiError) as refused:
            self.add()

        self.assertEqual(refused.exception.code, "repository_used_by_another_server")
        self.assertEqual(REPOSITORIES, {})
        self.assertEqual(self.marker()["server_id"], OLD_SERVER)
        self.assertEqual(self.add(force=True)["id"], "repo-old")

    def definitions_of(self, server: str, age: timedelta, name: str | None = None) -> None:
        folder = self.root / ".abr-catalog" / server
        folder.mkdir(parents=True, exist_ok=True)
        stamp = (datetime.now(timezone.utc) - age).strftime(repository_catalog.STAMP_FORMAT)
        document = {"format": repository_catalog.DEFINITIONS_FORMAT, "server_id": server, "server_name": name}
        (folder / f"jobs-{stamp}.abrm").write_text(json.dumps(document), encoding="utf-8")

    def test_a_server_the_marker_no_longer_names_still_needs_force(self) -> None:
        # The first server goes on writing after this one was added by force, which put its own ID into the marker
        self.location(age=timedelta(hours=3))
        self.definitions_of(OLD_SERVER, timedelta(minutes=5), "abr-01")
        self.add(force=True)
        self.assertEqual(self.marker()["server_id"], OWN_SERVER)
        REPOSITORIES.clear()

        with self.assertRaises(ApiError) as refused:
            self.add()

        self.assertEqual(refused.exception.code, "repository_used_by_another_server")
        self.assertIn(f"written by server abr-01 ({OLD_SERVER})", refused.exception.message)

    def test_a_server_that_only_wrote_a_configuration_backup_is_seen(self) -> None:
        self.location(age=timedelta(days=30))
        name = catalog_folder.config_backup_name(datetime.now(timezone.utc) - timedelta(hours=1))
        folder = self.root / ".abr-catalog" / "server-third"
        folder.mkdir(parents=True)
        (folder / f"{name}.abrm").write_text("{}", encoding="utf-8")

        with self.assertRaises(ApiError) as refused:
            self.add()

        self.assertEqual(refused.exception.details["server_id"], "server-third")

    def test_a_server_that_wrote_long_ago_needs_no_force(self) -> None:
        self.location(age=timedelta(days=30))
        self.definitions_of("server-third", timedelta(days=3))

        found = self.add()["found"]

        self.assertEqual((found["server_id"], [server["server_id"] for server in found["servers"]]), (
            OLD_SERVER, ["server-third", OLD_SERVER]
        ))

    def test_verify_names_the_other_servers_that_write_into_the_repository(self) -> None:
        self.location(age=timedelta(days=30))
        created = self.add()
        self.definitions_of(OWN_SERVER, timedelta(minutes=1))
        alone = repository_catalog.shared_with_other_servers(REPOSITORIES[created["id"]])
        self.definitions_of(OLD_SERVER, timedelta(hours=2), "abr-01")

        checked = {"status": "success"}
        with patch.object(
            repository_admin.repository_checks, "_repository_verification_result", return_value=checked
        ):
            warnings = repository_admin.verify_repository(created["id"])["warnings"]

        self.assertEqual(alone, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"Server abr-01 ({OLD_SERVER}) uses this repository too", warnings[0])

    def test_an_id_the_catalog_has_already_is_not_taken_twice(self) -> None:
        self.location()
        REPOSITORIES["repo-old"] = {"id": "repo-old", "name": "Other", "type": "local", "path": "/elsewhere"}

        created = self.add()

        self.assertNotEqual(created["id"], "repo-old")
        self.assertFalse(created["found"]["adopted"])

    def test_an_empty_folder_gets_the_marker_and_reports_nothing(self) -> None:
        (self.root.parent / "empty").mkdir(mode=0o750)
        REPOSITORIES.clear()

        created = repository_admin.create_repository_record(
            {"name": "Fresh", "type": "local", "path": str(self.root.parent / "empty")}
        )

        self.assertNotIn("found", created)
        self.assertEqual(created["warnings"], [])
        self.assertTrue((self.root.parent / "empty" / ".abr-catalog" / "repository.abrm").is_file())


if __name__ == "__main__":
    unittest.main()
