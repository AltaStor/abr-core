# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import contextlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, TASKS, USERS
from python.srv.core.storage_tool import StorageToolError
from python.srv.core.task_executor import run_task
from python.srv.plugins.pve import config_provider
from python.srv.plugins.pve.pve import PveNode
from python.srv.services import server_identity
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_admin, job_create, job_start, system_info
from python.srv.services.inventory_backup import envelope, job, sealing, service, store
from python.srv.services.inventory_backup.provider import provider_for
from python.srv.services.share_mount import ShareNotMountedError
from python.tests.srv.pve.fake_collect import StandInCluster

PASSWORD = "correct horse battery staple"


class FolderStorage:
    """The disk tool's metadata calls over the folders of file repositories."""

    def __init__(self) -> None:
        self.refuse: set[str] = set()

    def save(
        self, repository: dict[str, Any], abr_path: str, name: str, text: str, *, source=None, create_folder=False, **_
    ) -> None:
        if repository["id"] in self.refuse:
            raise StorageToolError("Failed to write metadata: No space left on device")
        if create_folder:
            Path(abr_path).mkdir(mode=0o750, exist_ok=True)
        (Path(abr_path) / f"{name}.abrm").write_bytes(Path(source).read_bytes() if source else text.encode())

    def names(self, repository: dict[str, Any], abr_path: str | None = None, **_: Any):
        return [], sorted(path.stem for path in Path(abr_path).glob("*.abrm"))

    def remove(self, repository: dict[str, Any], abr_path: str, name: str, **_: Any) -> None:
        (Path(abr_path) / f"{name}.abrm").unlink()


class JobTestCase(unittest.TestCase):
    def setUp(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES, TASKS, USERS, HYPERVISORS):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for repository_id, name in (("r1", "Main"), ("r2", "Offsite")):
            (self.root / repository_id).mkdir()
            REPOSITORIES[repository_id] = {
                "id": repository_id,
                "name": name,
                "type": "local",
                "path": str(self.root / repository_id),
            }
        HYPERVISORS["pve-1"] = {"id": "pve-1", "name": "lab cluster", "type": "proxmox-ve", "status": "online"}
        HYPERVISORS["vc-1"] = {"id": "vc-1", "name": "vcenter", "type": "vsphere", "status": "online"}
        JOBS["b1"] = {
            "id": "b1",
            "name": "Lab VMs",
            "job_type": "backup",
            "inventory_id": "pve-1",
            "repo_id": "r1",
        }
        self.storage = FolderStorage()
        self.enterContext(patch.object(store, "save_metadata", self.storage.save))
        self.enterContext(patch.object(store, "list_repository_names", self.storage.names))
        self.enterContext(patch.object(store, "remove_disk_tool_backup", self.storage.remove))
        self.cluster = StandInCluster()
        self.addCleanup(self.cluster.cleanup)
        self.enterContext(patch.object(PveNode, "from_record", lambda record: self.cluster))
        self.enterContext(patch.object(config_provider, "ensure_helper", return_value={}))
        self.enterContext(patch.object(config_provider, "package_path", return_value=None))
        self.enterContext(patch.object(server_identity, "server_id", return_value="server-1"))
        self.enterContext(patch.object(system_info, "product_version", return_value="1.4.0"))
        # A fast key derivation, as in the other tests of the sealing
        original = sealing.make_slots
        self.enterContext(
            patch.object(
                service.sealing,
                "make_slots",
                lambda *args, **options: original(*args, **{**options, "iterations": 1000}),
            )
        )

    @contextlib.contextmanager
    def refused(self, message: str):
        """The block must raise an ApiError whose message matches."""
        with self.assertRaises(ApiError) as raised:
            yield
        self.assertRegex(raised.exception.message, message)

    def create(self, **body: Any) -> dict[str, Any]:
        payload = {"name": "Lab config", "inventory": "lab cluster", "repos": ["Main", "Offsite"], "password": PASSWORD}
        payload.update(body)
        return job_create.create_inventory_backup_job(payload)

    def run_job(self, job_id: str, progress=None) -> dict[str, Any]:
        job_start.start_job_record(job_id)
        task = next(task for task in TASKS.values() if task.get("job_id") == job_id and task["status"] == "queued")
        finished = run_task(dict(task), progress_callback=progress)
        # What the executor's caller does with the answer: the session is over
        TASKS[task["id"]] = {**task, "status": finished["status"]}
        return finished

    def stored(self, repository_id: str) -> list[str]:
        return sorted(path.stem for path in (self.root / repository_id / ".abr-inventory").glob("abr-inventory-*.abrm"))


class CreatingTest(JobTestCase):
    def test_a_job_is_made_for_an_inventory_with_its_repositories_and_never_shows_its_password(self) -> None:
        created = self.create()
        self.assertEqual(created["job_type"], "inventory-backup")
        view = created["inventory_backup"]
        self.assertEqual(view["inventory"], {"id": "pve-1", "name": "lab cluster"})
        self.assertEqual([repository["name"] for repository in view["repositories"]], ["Main", "Offsite"])
        self.assertEqual((view["password_set"], view["recovery_key"], view["keep"]), (True, False, 14))
        self.assertNotIn(PASSWORD, json.dumps(created))
        self.assertNotIn("new_recovery_key", created)

    def test_it_runs_daily_unless_the_schedule_says_otherwise(self) -> None:
        self.assertEqual(self.create()["schedule"]["type"], "daily")
        other = self.create(name="Weekly", schedule={"type": "periodic", "every": "7d"})
        self.assertEqual(other["schedule"]["type"], "periodic")

    def test_the_repositories_of_the_inventorys_backup_jobs_are_the_default(self) -> None:
        created = self.create(repos=None)
        self.assertEqual([repository["name"] for repository in created["inventory_backup"]["repositories"]], ["Main"])

    def test_without_a_repository_to_take_the_job_asks_for_one(self) -> None:
        JOBS.clear()
        with self.refused("needs at least one repository"):
            self.create(repos=None)

    def test_a_recovery_key_is_shown_once_in_the_answer_and_only_its_public_half_is_kept(self) -> None:
        created = self.create(recovery_key=True)
        key = created["new_recovery_key"]
        self.assertTrue(key.startswith("abrk1-"))
        self.assertTrue(created["inventory_backup"]["recovery_key"])
        stored = json.dumps(JOBS[created["id"]])
        self.assertNotIn(key, stored)
        public = JOBS[created["id"]]["inventory_backup"]["recovery_public"]
        self.assertEqual(base64.b64decode(public), sealing.recovery_public_key(key))
        listed = json.dumps(job_admin.edit_job_record(created["id"], {"description": "again"}))
        self.assertNotIn(key, listed)

    def test_refusals_say_what_is_wrong(self) -> None:
        for body, message in (
            ({"inventory": None}, "needs the inventory it backs up"),
            ({"inventory": "vcenter"}, "not available for vsphere"),
            ({"password": "short"}, "at least 8 characters"),
            ({"password": None}, "needs the password"),
            ({"keep": 0}, "from 1 to 3650"),
            ({"keep": "many"}, "from 1 to 3650"),
            ({"recovery_key": "yes"}, "true to make a recovery key"),
            ({"repos": []}, "needs at least one repository"),
        ):
            with self.subTest(body=body):
                with self.refused(message):
                    self.create(**body)

    def test_a_name_is_used_once(self) -> None:
        self.create()
        with self.assertRaises(ApiError) as raised:
            self.create()
        self.assertEqual(raised.exception.status_code, 409)

    def test_a_repository_the_job_uses_cannot_be_taken_away_unnoticed(self) -> None:
        from python.srv.services.engine import repository_records

        created = self.create(repos=["Offsite"])
        linked = repository_records._jobs_referencing_repository_id("r2")
        self.assertEqual([entry["id"] for entry in linked], [created["id"]])


class EditingTest(JobTestCase):
    def test_an_edit_takes_the_repositories_password_count_and_recovery_key(self) -> None:
        created = self.create()
        edited = job_admin.edit_job_record(
            created["id"], {"repos": ["Offsite"], "password": "another password", "keep": 3, "recovery_key": True}
        )
        self.assertEqual([item["name"] for item in edited["inventory_backup"]["repositories"]], ["Offsite"])
        self.assertEqual((edited["inventory_backup"]["keep"], edited["inventory_backup"]["recovery_key"]), (3, True))
        self.assertTrue(edited["new_recovery_key"].startswith("abrk1-"))
        self.assertEqual(JOBS[created["id"]]["inventory_backup"]["encryption_key"], "another password")

    def test_turning_the_recovery_key_off_forgets_its_public_half(self) -> None:
        created = self.create(recovery_key=True)
        edited = job_admin.edit_job_record(created["id"], {"recovery_key": False})
        self.assertFalse(edited["inventory_backup"]["recovery_key"])
        self.assertNotIn("new_recovery_key", edited)
        self.assertEqual(JOBS[created["id"]]["inventory_backup"]["recovery_public"], "")

    def test_a_setting_of_another_kind_of_job_is_refused_by_name(self) -> None:
        created = self.create()
        with self.refused("retention_days do not apply to inventory-backup job"):
            job_admin.edit_job_record(created["id"], {"retention_days": 7})

    def test_the_inventory_cannot_be_changed_by_an_edit(self) -> None:
        created = self.create()
        with self.refused("inventory do not apply"):
            job_admin.edit_job_record(created["id"], {"inventory": "vcenter"})

    def test_a_full_cannot_be_started(self) -> None:
        created = self.create()
        with self.refused("no active or synthetic full to start"):
            job_start.start_job_record(created["id"], force_full=True)


class RunningTest(JobTestCase):
    def test_a_run_stores_the_backup_in_each_repository_and_keeps_the_result(self) -> None:
        created = self.create()
        finished = self.run_job(created["id"])
        self.assertEqual(finished["status"], "completed", finished)
        result = finished["result"]
        self.assertEqual(result["operation"], "inventory-backup")
        self.assertFalse(result["partial"])
        self.assertEqual([entry["status"] for entry in result["repositories"]], ["ok", "ok"])
        self.assertEqual(len(self.stored("r1")), 1)
        self.assertEqual(self.stored("r1"), self.stored("r2"))
        self.assertEqual(result["backup"]["cluster_name"], "abrc0")
        self.assertEqual(result["backup"]["node_names"], ["pve-a", "pve-b"])
        self.assertEqual([(n["node"], n["part"], n["status"]) for n in result["nodes"]][0], ("pve-a", "cluster", "ok"))
        remembered = JOBS[created["id"]]["inventory_backup"]["last_results"]
        self.assertEqual([entry["repository_id"] for entry in remembered], ["r1", "r2"])

    def test_the_stored_object_is_the_one_the_envelope_describes_and_opens_with_the_password(self) -> None:
        created = self.create()
        self.run_job(created["id"])
        path = self.root / "r1" / ".abr-inventory" / f"{self.stored('r1')[0]}.abrm"
        described = envelope.read_envelope(path)
        self.assertEqual(
            (described["inventory_id"], described["inventory_name"], described["platform"]),
            ("pve-1", "lab cluster", "proxmox-ve"),
        )
        self.assertEqual((described["server_id"], described["product_version"]), ("server-1", "1.4.0"))
        opened = service.open_backup(path, PASSWORD, provider_for("proxmox-ve"), self.root / "opened")
        self.assertEqual(opened.problems, [])
        self.assertIn("cluster/config.db", opened.manifest.by_path)

    def test_a_job_with_a_recovery_key_gives_backups_the_key_opens_at_every_run(self) -> None:
        created = self.create(recovery_key=True)
        key = created["new_recovery_key"]
        self.run_job(created["id"])
        self.run_job(created["id"])
        for name in self.stored("r1"):
            opened = service.open_backup(
                self.root / "r1" / ".abr-inventory" / f"{name}.abrm",
                key,
                provider_for("proxmox-ve"),
                self.root / f"opened-{name}",
            )
            self.assertEqual(opened.envelope["inventory_id"], "pve-1")

    def test_a_repository_that_fails_is_named_while_the_other_gets_its_copy(self) -> None:
        created = self.create()
        self.storage.refuse.add("r2")
        reported: list[dict] = []
        finished = self.run_job(created["id"], reported.append)
        self.assertEqual(finished["status"], "completed", finished)
        warnings = [update["warning"] for update in reported if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["inventory_backup_failed"])
        self.assertIn("No space left", warnings[0]["message"])
        self.assertEqual(
            {e["repository_id"]: e["status"] for e in finished["result"]["repositories"]}, {"r1": "ok", "r2": "failed"}
        )
        self.assertEqual((len(self.stored("r1")), len(self.stored("r2"))), (1, 0))

    def test_a_share_that_is_not_mounted_gets_no_copy_and_is_named(self) -> None:
        def mounted(repository: dict[str, Any]) -> None:
            if repository["id"] == "r2":
                raise ShareNotMountedError("The share of repository Offsite is not mounted at /mnt/offsite")

        created = self.create()
        with patch("python.srv.services.share_mount.ensure_share_mounted", mounted):
            finished = self.run_job(created["id"])
        self.assertEqual(finished["status"], "completed", finished)
        self.assertIn(
            "Repository Offsite: The share of repository Offsite is not mounted", finished["result"]["warnings"][0]
        )
        self.assertEqual((len(self.stored("r1")), (self.root / "r2" / ".abr-inventory").exists()), (1, False))

    def test_a_run_that_no_repository_took_fails(self) -> None:
        created = self.create(repos=["Main"])
        self.storage.refuse.add("r1")
        self.assertEqual(self.run_job(created["id"])["status"], "failed")

    def test_a_node_that_is_offline_makes_the_backup_partial_and_the_session_says_so(self) -> None:
        created = self.create()
        self.cluster.nodes["pve-b"].online = False
        reported: list[dict] = []
        finished = self.run_job(created["id"], reported.append)
        self.assertEqual(finished["status"], "completed", finished)
        self.assertTrue(finished["result"]["partial"])
        self.assertIn("(partial)", finished["result"]["message"])
        warned = [update["warning"]["message"] for update in reported if update.get("warning")]
        self.assertTrue(any("Node pve-b is offline" in message for message in warned))
        self.assertTrue(
            envelope.read_envelope(self.root / "r1" / ".abr-inventory" / f"{self.stored('r1')[0]}.abrm")["partial"]
        )

    def test_a_cluster_that_gives_no_cluster_part_fails_the_run_and_stores_nothing(self) -> None:
        from python.srv.plugins.pve.ssh import SshUnreachableError

        created = self.create()
        for node in self.cluster.nodes.values():
            node.answers["cluster"] = SshUnreachableError("broke")
        finished = self.run_job(created["id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIn("could not be collected", json.dumps(finished))
        self.assertEqual((self.stored("r1"), self.stored("r2")), ([], []))

    def test_only_the_newest_keep_backups_stay_in_a_repository(self) -> None:
        created = self.create(keep=2)
        times = iter(f"2026-12-15T0{hour}:00:00Z" for hour in range(1, 6))
        with patch.object(job, "_object_time", lambda: next(times)):
            for _ in range(4):
                self.run_job(created["id"])
        self.assertEqual(
            self.stored("r1"),
            [f"abr-inventory-pve-1-20261215T0{hour}0000Z-job-{created['id']}" for hour in (3, 4)],
        )

    def test_a_job_never_removes_the_backups_another_job_of_the_inventory_keeps(self) -> None:
        keeping = self.create(name="Keeps five", repos=["Main"], keep=5)
        short = self.create(name="Keeps one", repos=["Main"], keep=1)
        times = iter(f"2026-12-15T0{hour}:00:00Z" for hour in range(1, 6))
        with patch.object(job, "_object_time", lambda: next(times)):
            for _ in range(3):
                self.run_job(keeping["id"])
            first = self.run_job(short["id"])
            self.run_job(short["id"])
        self.assertEqual(first["result"]["repositories"][0]["removed"], [])
        self.assertEqual(
            self.stored("r1"),
            [f"abr-inventory-pve-1-20261215T0{hour}0000Z-job-{keeping['id']}" for hour in (1, 2, 3)]
            + [f"abr-inventory-pve-1-20261215T050000Z-job-{short['id']}"],
        )

    def test_the_backups_of_a_deleted_job_go_with_the_keep_of_the_only_job_left(self) -> None:
        gone = self.create(name="Gone", repos=["Main"], keep=5)
        left = self.create(name="Left", repos=["Main"], keep=1)
        times = iter(f"2026-12-15T0{hour}:00:00Z" for hour in range(1, 6))
        with patch.object(job, "_object_time", lambda: next(times)):
            for _ in range(2):
                self.run_job(gone["id"])
            JOBS.pop(gone["id"])
            self.run_job(left["id"])
        self.assertEqual(self.stored("r1"), [f"abr-inventory-pve-1-20261215T030000Z-job-{left['id']}"])

    def test_backups_that_object_lock_holds_stay_and_the_run_says_so_without_a_warning(self) -> None:
        def refuse(repository: dict[str, Any], abr_path: str, name: str, **_: Any) -> None:
            raise StorageToolError("Object is WORM protected")

        created = self.create(keep=1, repos=["Main"])
        times = iter(f"2026-12-15T0{hour}:00:00Z" for hour in range(1, 4))
        messages: list[str] = []
        lock = {"mode": "governance", "retention_days": 1}
        with (
            patch.object(job, "_object_time", lambda: next(times)),
            patch.object(store, "object_lock", lambda repository: lock),
            patch.object(
                store, "apply_repository_immutability", lambda *a, **k: {"held_until": "2026-12-17T00:00:00Z"}
            ),
            patch.object(store, "remove_disk_tool_backup", refuse),
        ):
            for _ in range(3):
                finished = self.run_job(created["id"], progress=lambda update: messages.append(update["message"]))
        self.assertEqual(len(self.stored("r1")), 3)
        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(finished["result"]["warnings"], [])
        self.assertTrue(any("2 older backup(s) stay under Object Lock until their holds end" in m for m in messages))

    def test_a_job_whose_inventory_is_gone_fails_with_a_message(self) -> None:
        created = self.create()
        HYPERVISORS.pop("pve-1")
        finished = self.run_job(created["id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIn("no longer in the catalog", json.dumps(finished))

    def test_a_second_start_while_a_run_is_queued_is_refused(self) -> None:
        created = self.create()
        job_start.start_job_record(created["id"])
        with self.assertRaises(ApiError) as raised:
            job_start.start_job_record(created["id"])
        self.assertEqual(raised.exception.status_code, 409)

    def test_no_secret_is_in_the_session_or_its_result(self) -> None:
        created = self.create(recovery_key=True)
        finished = self.run_job(created["id"])
        text = json.dumps([finished, list(TASKS.values())], default=str)
        for secret in (PASSWORD, created["new_recovery_key"], "authorized_keys"):
            self.assertNotIn(secret, text)


class SchedulingTest(JobTestCase):
    def test_the_scheduler_starts_a_due_job_once(self) -> None:
        created = self.create(schedule={"type": "periodic", "interval_minutes": 60})
        stored = dict(JOBS[created["id"]])
        stored["next_incremental_run_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        JOBS[created["id"]] = stored
        scheduler = JobScheduler()
        scheduler._dispatch_due_jobs()
        scheduler._dispatch_due_jobs()
        sessions = [task for task in TASKS.values() if task.get("job_id") == created["id"]]
        self.assertEqual(len(sessions), 1)
        self.assertEqual((sessions[0]["task_type"], sessions[0]["trigger"]), ("inventory-backup", "schedule"))
        self.assertEqual(sessions[0]["hypervisor_id"], "pve-1")

    def test_a_disabled_job_is_left_alone(self) -> None:
        created = self.create(enabled=False)
        stored = dict(JOBS[created["id"]])
        stored["next_incremental_run_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        JOBS[created["id"]] = stored
        JobScheduler()._dispatch_due_jobs()
        self.assertEqual([task for task in TASKS.values() if task.get("job_id") == created["id"]], [])


if __name__ == "__main__":
    unittest.main()
