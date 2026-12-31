# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv import services
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import backup_copy, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.backup_catalog import register_backup_from_completed_task
from python.srv.services.backup_copy import BackupCopyError, BackupCopyValidationError
from python.srv.services.engine import (
    chain_retention,
    job_admin,
    job_create,
    job_records,
    job_start,
    job_views,
    point_records,
    repository_admin,
)

FULL = {"type": "weekly", "days": ["sunday"], "time": "02:00"}
VM = "vm-1"


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)])
        HYPERVISORS["vc"] = {"id": "vc", "name": "vCenter", "kind": "vcenter", "type": "vsphere"}
        HYPERVISORS["hv"] = {"id": "hv", "name": "Hyper-V", "kind": "hyperv", "type": "hyper-v"}
        REPOSITORIES["src"] = {"id": "src", "name": "Source", "type": "local", "path": tempfile.mkdtemp()}
        REPOSITORIES["dst"] = {"id": "dst", "name": "Offsite", "type": "local", "path": tempfile.mkdtemp()}
        REPOSITORIES["smb"] = {
            "id": "smb",
            "name": "Share",
            "type": "smb",
            "path": tempfile.mkdtemp(),
            "metadata": {"server": "nas.example", "share": "copies"},
        }
        JOBS["nightly"] = job_records.normalize_job_record(
            {
                "id": "nightly",
                "name": "Nightly",
                "job_type": "backup",
                "inventory_id": "vc",
                "inventory_name": "vCenter",
                "vm_ids": [VM],
                "vm_names": ["sql-01"],
                "repo_id": "src",
                "repo_name": "Source",
                "task_parameters": {},
            }
        )
        self.clock = 0
        self.epoch = (datetime.now(timezone.utc) - timedelta(days=3)).replace(minute=0, second=0, microsecond=0)

    def _point(self, point_id: str, kind: str, *, job_id: str = "nightly", repo: str = "src", **extra) -> dict:
        self.clock += 1
        full = kind != "Incremental"
        point = {
            "id": point_id,
            "status": "available",
            "job_id": job_id,
            "job_name": (JOBS.get(job_id) or {}).get("name"),
            "vm_id": VM,
            "vm_name": "sql-01",
            "inventory_id": "vc",
            "repository_id": repo,
            "repository_name": REPOSITORIES[repo]["name"],
            "execution_type": kind,
            "full_backup": full,
            "created_at": (self.epoch + timedelta(hours=self.clock)).isoformat(),
            "chain_id": f"backup::{job_id}::{VM}::{repo}",
            "artifact": {"disks": [{"index": 0, "abr_backup_name": "disk-0.vmdk", "abr_path": f"/r/{point_id}"}]},
        }
        point.update(extra)
        BACKUPS[point_id] = point_records.normalize_backup_point(point)
        return BACKUPS[point_id]

    def _copy_job(self, **payload) -> dict:
        body = {
            "name": "Offsite copy",
            "source_jobs": ["Nightly"],
            "repo": "Offsite",
            "active_full_schedule": FULL,
            "copy_mode": "periodic",
        }
        body.update(payload)
        return job_create.create_backup_copy_job(body)

    def _copied(self, point_id: str, source_id: str, kind: str = "ActiveFull") -> dict:
        job = JOBS[self.copy["id"]]
        return self._point(
            point_id,
            kind,
            job_id=job["id"],
            repo="dst",
            copy_source={"job_id": "nightly", "repository_id": "src", "point_id": source_id},
        )

    def _refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception


class ImportedSourceTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["moved"] = {"id": "moved", "name": "Moved", "type": "local", "path": tempfile.mkdtemp()}
        self._point("m1", "ActiveFull", job_id="", repo="moved", chain_id=f"backup::-::{VM}::moved")
        self._point("m2", "Incremental", job_id="", repo="moved", chain_id=f"backup::-::{VM}::moved", parent_point_id="m1")

    def test_a_source_repository_brings_its_imported_chain_and_the_plan_copies_it_whole(self) -> None:
        copy = self._copy_job(source_jobs=[], source_repositories=["Moved"])
        job = job_records.normalize_job_record(JOBS[copy["id"]])

        plan = backup_copy.plan_copy(job, VM)

        self.assertEqual([point["id"] for point in backup_copy.source_points(job)], ["m1", "m2"])
        self.assertEqual((plan["kind"], [point["id"] for point in plan["points"]]), ("full", ["m1", "m2"]))

    def test_a_source_job_alone_still_brings_only_its_own_points(self) -> None:
        self._point("f1", "ActiveFull")
        copy = self._copy_job()

        points = backup_copy.source_points(job_records.normalize_job_record(JOBS[copy["id"]]))

        self.assertEqual([point["id"] for point in points], ["f1"])


class CopyPlanTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        self._point("i1", "Incremental")
        self._point("i2", "Incremental")
        self.copy = self._copy_job()

    def _plan(self, **kwargs):
        return backup_copy.plan_copy(job_records.normalize_job_record(JOBS[self.copy["id"]]), VM, **kwargs)

    def _ids(self, plan) -> list[str]:
        return [point["id"] for point in plan["points"]]

    def test_the_first_run_copies_the_newest_state_as_a_full(self) -> None:
        plan = self._plan(requested_type="ActiveFull")

        self.assertEqual((plan["kind"], self._ids(plan), plan["target"]["id"]), ("full", ["f1", "i1", "i2"], "i2"))

    def test_the_first_immediate_run_also_starts_from_the_newest_state(self) -> None:
        JOBS[self.copy["id"]]["copy_mode"] = "immediate"

        plan = self._plan(requested_type="ActiveFull")

        self.assertEqual((plan["kind"], plan["target"]["id"]), ("full", "i2"))

    def test_periodic_merges_everything_new_into_one_incremental(self) -> None:
        self._copied("c1", "f1")

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["parent"]["id"]), ("incremental", ["i1", "i2"], "c1"))

    def test_immediate_copies_the_next_point_alone_and_says_what_is_left(self) -> None:
        JOBS[self.copy["id"]]["copy_mode"] = "immediate"
        self._copied("c1", "f1")

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["remaining"]), ("incremental", ["i1"], 1))

    def test_nothing_new_plans_nothing(self) -> None:
        self._copied("c1", "i2")

        self.assertIsNone(self._plan())

    def test_an_active_full_with_nothing_new_copies_the_newest_state_again(self) -> None:
        self._copied("c1", "i2")

        plan = self._plan(requested_type="ActiveFull")

        self.assertEqual((plan["kind"], self._ids(plan)), ("full", ["f1", "i1", "i2"]))

    def test_a_new_chain_in_the_source_starts_a_new_full_in_the_destination(self) -> None:
        self._copied("c1", "i2")
        self._point("f2", "ActiveFull")
        self._point("i3", "Incremental")

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan)), ("full", ["f2", "i3"]))

    def test_immediate_copies_a_new_source_full_on_its_own_first(self) -> None:
        JOBS[self.copy["id"]]["copy_mode"] = "immediate"
        self._copied("c1", "i2")
        self._point("f2", "ActiveFull")
        self._point("i3", "Incremental")

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["remaining"]), ("full", ["f2"], 1))

    def test_a_copied_point_the_source_no_longer_holds_makes_the_next_copy_a_full(self) -> None:
        self._copied("c1", "i1")
        del BACKUPS["i1"]

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan)), ("full", ["f1", "i2"]))

    def test_the_copy_job_own_points_are_never_a_source(self) -> None:
        self._copied("c1", "i2")

        sources = [point["id"] for point in backup_copy.source_points(JOBS[self.copy["id"]])]

        self.assertEqual(sources, ["f1", "i1", "i2"])
        self.assertIsNone(self._plan())

    def _synthetic(self, point_id: str, merged: list[str], *, recorded: bool = True) -> dict:
        merged_points = [BACKUPS[point] for point in merged]
        extra = {"copy_source": backup_copy.synthetic_copy_source(merged_points)} if recorded else {}
        return self._point(point_id, "SyntheticFull", job_id=self.copy["id"], repo="dst", **extra)

    def test_a_copy_after_a_synthetic_full_is_an_incremental_on_it_with_only_what_is_new(self) -> None:
        self._copied("c1", "f1")
        self._copied("c2", "i1", kind="Incremental")
        self._synthetic("s1", ["c1", "c2"])

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["parent"]["id"]), ("incremental", ["i2"], "s1"))

    def test_a_synthetic_full_made_before_this_fix_without_a_copy_source_is_still_built_on(self) -> None:
        self._copied("c1", "f1")
        self._copied("c2", "i1", kind="Incremental")
        self._synthetic("s1", ["c1", "c2"], recorded=False)

        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["parent"]["id"]), ("incremental", ["i2"], "s1"))

    def test_the_synthetic_full_records_the_source_point_whose_state_it_holds(self) -> None:
        self._copied("c1", "f1")
        self._copied("c2", "i1", kind="Incremental")

        source = backup_copy.synthetic_copy_source([BACKUPS["c1"], BACKUPS["c2"]])

        self.assertEqual((source["job_id"], source["repository_id"], source["point_id"]), ("nightly", "src", "i1"))
        self.assertEqual(source["point_ids"], ["f1", "i1"])
        self.assertIsNone(backup_copy.synthetic_copy_source([BACKUPS["f1"]]))

    def test_after_a_synthetic_full_nothing_new_or_a_new_source_chain_behave_as_before(self) -> None:
        self._copied("c1", "f1")
        self._copied("c2", "i2", kind="Incremental")
        self._synthetic("s1", ["c1", "c2"])
        self.assertIsNone(self._plan())

        self._point("f2", "ActiveFull")
        plan = self._plan()

        self.assertEqual((plan["kind"], self._ids(plan), plan["parent"]), ("full", ["f2"], None))

    def test_every_vm_of_the_sources_is_copied_unless_the_job_picks_some(self) -> None:
        BACKUPS["x1"] = dict(BACKUPS["i2"], id="x1", vm_id="vm-9", vm_name="web-09")
        job = JOBS[self.copy["id"]]

        self.assertEqual([target["vm_id"] for target in backup_copy.copy_targets(job)], [VM, "vm-9"])
        job["vm_ids"] = [VM]
        self.assertEqual([target["vm_id"] for target in backup_copy.copy_targets(job)], [VM])


class SeveralJobsOfOneVmTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        JOBS["nightly"]["created_at"] = "2026-01-01T00:00:00+00:00"
        JOBS["weekly"] = job_records.normalize_job_record(
            {**JOBS["nightly"], "id": "weekly", "name": "Weekly", "created_at": "2026-02-01T00:00:00+00:00"}
        )
        self._point("n1", "ActiveFull")
        self._point("w1", "ActiveFull", job_id="weekly")

    def _followed(self, **payload) -> tuple[str, str, list[str]]:
        self.copy = self._copy_job(**payload)
        job = job_records.normalize_job_record(JOBS[self.copy["id"]])
        plan = backup_copy.plan_copy(job, VM, requested_type="ActiveFull")
        followed, others = backup_copy.followed_source_job(job, VM)
        return plan["target"]["job_id"], followed, others

    def test_from_a_repository_the_job_created_first_is_copied_even_when_another_has_the_newest_point(self) -> None:
        self.assertEqual(self._followed(source_jobs=None, source_repositories=["Source"]), ("nightly", "Nightly", ["Weekly"]))

    def test_the_order_of_the_source_jobs_comes_first(self) -> None:
        self.assertEqual(self._followed(source_jobs=["Weekly", "Nightly"])[0], "weekly")
        self.assertEqual(self._followed(name="Mixed copy", source_jobs=["Weekly"], source_repositories=["Source"])[0], "weekly")

    def test_a_job_that_no_longer_exists_comes_after_every_job_that_does(self) -> None:
        self._point("g1", "ActiveFull", job_id="gone", job_name="Gone")
        JOBS["nightly"]["created_at"] = "2026-03-01T00:00:00+00:00"

        self.assertEqual(self._followed(source_jobs=None, source_repositories=["Source"])[:2], ("weekly", "Weekly"))

    def test_the_copy_stays_on_the_job_it_has_copied_from(self) -> None:
        self.copy = self._copy_job(source_jobs=None, source_repositories=["Source"])
        self._point("c1", "ActiveFull", job_id=self.copy["id"], repo="dst", copy_source={"job_id": "weekly", "repository_id": "src", "point_id": "w1"})
        self._point("n2", "Incremental")
        job = job_records.normalize_job_record(JOBS[self.copy["id"]])

        self.assertIsNone(backup_copy.plan_copy(job, VM))
        self.assertEqual(backup_copy.followed_source_job(job, VM), ("Weekly", ["Nightly"]))

    def test_the_copy_stays_on_its_job_after_a_synthetic_full_made_before_this_fix(self) -> None:
        self.copy = self._copy_job(source_jobs=None, source_repositories=["Source"])
        self._point("c1", "ActiveFull", job_id=self.copy["id"], repo="dst", copy_source={"job_id": "weekly", "repository_id": "src", "point_id": "w1"})
        self._point("s1", "SyntheticFull", job_id=self.copy["id"], repo="dst")
        job = job_records.normalize_job_record(JOBS[self.copy["id"]])

        self.assertEqual(backup_copy.followed_source_job(job, VM), ("Weekly", ["Nightly"]))
        self.assertIsNone(backup_copy.plan_copy(job, VM))

    def test_nothing_new_names_the_job_it_follows_and_the_jobs_it_does_not_copy(self) -> None:
        self.copy = self._copy_job(source_jobs=None, source_repositories=["Source"])
        self._point("c1", "ActiveFull", job_id=self.copy["id"], repo="dst", copy_source={"job_id": "nightly", "repository_id": "src", "point_id": "n1"})
        self._point("w2", "Incremental", job_id="weekly")
        task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]

        result = backup_copy.run_backup_copy(task)

        self.assertTrue(result["nothing_copied"])
        self.assertTrue(result["message"].startswith("Nothing new to copy for sql-01: the newest restore point of job Nightly is already in Offsite. "))
        self.assertIn("Job(s) Weekly also back up sql-01 in the sources, and their restore points of it are not copied", result["message"])
        self.assertNotIn("its newest restore point", result["message"])

    def test_nothing_new_with_one_source_job_has_no_note(self) -> None:
        del BACKUPS["w1"]
        self.copy = self._copy_job(source_jobs=None, source_repositories=["Source"])
        self._point("c1", "ActiveFull", job_id=self.copy["id"], repo="dst", copy_source={"job_id": "nightly", "repository_id": "src", "point_id": "n1"})
        task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]

        self.assertEqual(
            backup_copy.run_backup_copy(task)["message"],
            "Nothing new to copy for sql-01: the newest restore point of job Nightly is already in Offsite",
        )


class CopiedDiskTests(unittest.TestCase):
    def test_a_copied_disk_tells_restore_whether_it_starts_a_chain_or_continues_one(self) -> None:
        merge = {
            "template": {"abr_backup_name": "disk-0.vmdk", "index": 0},
            "newest": {"change_id": "52 2"},
            "first": {"previous_change_id": "52 1"},
            "source_names": ["a/disk-0.vmdk", "b/disk-0.vmdk"],
        }
        result = {"raw_data_size": 100, "stored_data_size": 40}

        full = backup_copy._disk_entry(dict(merge, kind="full"), result)
        incremental = backup_copy._disk_entry(dict(merge, kind="incremental"), result)

        self.assertEqual((full["store_mode"], incremental["store_mode"]), ("full", "incremental"))
        self.assertTrue(full["copied"])
        self.assertEqual((incremental["change_id"], incremental["previous_change_id"]), ("52 2", "52 1"))


class SourceKeyTests(unittest.TestCase):
    def _points(self, *keys) -> list[dict]:
        return [
            {"id": f"p{index}", "encryption_enabled": bool(key), "encryption_key": key}
            for index, key in enumerate(keys)
        ]

    def test_a_chain_under_one_key_is_read_with_it(self) -> None:
        with patch("python.srv.services.engine.encryption_keys._resolve_restore_encryption_key", side_effect=lambda p: p["encryption_key"]):
            self.assertEqual(backup_copy._source_encryption_key(self._points("key-b", "key-b")), "key-b")
            self.assertEqual(backup_copy._source_encryption_key(self._points("", "")), "")

    def test_a_chain_mixing_keys_or_plain_and_encrypted_points_is_refused(self) -> None:
        with patch("python.srv.services.engine.encryption_keys._resolve_restore_encryption_key", side_effect=lambda p: p["encryption_key"]):
            for keys in (("key-a", "key-b"), ("", "key-b")):
                with self.subTest(keys=keys), self.assertRaises(BackupCopyValidationError):
                    backup_copy._source_encryption_key(self._points(*keys))


class CopyJobSettingsTests(_Catalog):
    def test_a_copy_job_is_made_with_its_own_settings(self) -> None:
        job = self._copy_job(retry_count=2, retry_interval_minutes=15, retention_days=90)

        self.assertEqual(job["job_type"], "backup-copy")
        self.assertEqual(job["repository"]["name"], "Offsite")
        self.assertEqual(job["retention_days"], 90)
        self.assertEqual(job["backup_copy"]["copy_mode"], "periodic")
        self.assertEqual(job["backup_copy"]["source_jobs"], [{"id": "nightly", "name": "Nightly"}])
        self.assertEqual(job["backup_copy"]["retry"], {"count": 2, "interval_minutes": 15})

    def test_a_new_copy_job_keeps_the_two_newest_fulls_unless_told_otherwise(self) -> None:
        self.assertEqual(self._copy_job()["retention_min_fulls"], 2)
        self.assertEqual(self._copy_job(name="By age", retention_min_fulls=0)["retention_min_fulls"], 0)

    def test_retry_defaults_follow_the_copy_mode(self) -> None:
        self.assertEqual(self._copy_job()["backup_copy"]["retry"], {"count": 5, "interval_minutes": 0})
        immediate = self._copy_job(name="Immediate copy", copy_mode="immediate")

        self.assertEqual(immediate["backup_copy"]["retry"], {"count": 3, "interval_minutes": 10})

    def test_the_destination_cannot_be_a_source(self) -> None:
        for payload in ({"repo": "Source"}, {"source_jobs": None, "source_repositories": ["Offsite"]}):
            with self.subTest(payload=payload):
                error = self._refused(lambda payload=payload: self._copy_job(**payload))

                self.assertEqual((error.status_code, error.code), (422, "backup_copy_same_repository"))
        self.assertEqual([job for job in JOBS.values() if job["job_type"] == "backup-copy"], [])

    def test_a_copy_job_needs_a_source_and_a_known_mode(self) -> None:
        self.assertIn("at least one source", self._refused(lambda: self._copy_job(source_jobs=[])).message)
        self.assertIn("periodic or immediate", self._refused(lambda: self._copy_job(copy_mode="hourly")).message)

    def test_an_immediate_copy_takes_no_schedule_and_no_run_after(self) -> None:
        daily = {"type": "daily", "time": "03:00"}

        self.assertIn("takes no schedule", self._refused(lambda: self._copy_job(copy_mode="immediate", schedule=daily)).message)
        self.assertIn(
            "run-after-job is for periodic",
            self._refused(lambda: self._copy_job(copy_mode="immediate", run_after_job="Nightly")).message,
        )

    def test_a_periodic_copy_can_run_after_another_job(self) -> None:
        job = self._copy_job(run_after_job="Nightly")

        self.assertEqual(job["backup_copy"]["run_after_job"], {"id": "nightly", "name": "Nightly"})

    def test_encrypted_sources_need_a_key_of_the_copy_job(self) -> None:
        JOBS["nightly"]["task_parameters"] = {"encryption_enabled": True, "encryption_key": "placeholder-key-123456"}

        self.assertIn("encryption key", self._refused(self._copy_job).message)
        keyed = self._copy_job(
            task_parameters={"encryption_enabled": True, "encryption_key": "placeholder-copy-key-1"}
        )
        self.assertTrue(keyed["encryption"]["enabled"])

    def test_encrypted_points_of_vms_the_job_does_not_copy_need_no_key(self) -> None:
        self._point("f1", "ActiveFull")
        self._point("x1", "ActiveFull", vm_id="vm-9", vm_name="web-09", encryption_enabled=True)

        job = self._copy_job(source_jobs=None, source_repositories=["Source"], vms=["sql-01"])
        self.assertEqual(job["vm_ids"], [VM])
        self.assertIn("encryption key", self._refused(lambda: self._copy_job(name="All", source_jobs=None, source_repositories=["Source"])).message)

    def test_hyperv_sources_need_a_destination_their_hosts_reach(self) -> None:
        JOBS["nightly"]["inventory_id"] = "hv"

        self.assertEqual(self._refused(self._copy_job).code, "hyperv_repository_unreachable")
        self.assertEqual(self._copy_job(repo="Share")["repository"]["name"], "Share")

    def test_only_vms_the_sources_back_up_can_be_picked(self) -> None:
        self.assertEqual(self._copy_job(vms=["sql-01"])["vm_ids"], [VM])
        self.assertIn("not backed up", self._refused(lambda: self._copy_job(name="Other", vms=["web-09"])).message)

    def test_an_edit_keeps_the_same_rules(self) -> None:
        job = self._copy_job()

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"repo": "Source"}))
        self.assertEqual(error.code, "backup_copy_same_repository")
        edited = job_admin.edit_job_record(job["id"], {"copy_mode": "immediate", "retry_count": 1})
        self.assertEqual(edited["backup_copy"]["copy_mode"], "immediate")
        self.assertEqual(edited["backup_copy"]["retry"]["count"], 1)

    def test_cloning_a_copy_job_keeps_its_copy_settings(self) -> None:
        job = self._copy_job(run_after_job="Nightly", retry_count=4)

        clone = job_create.create_copy_job({"name": "Offsite copy 2", "source_id": job["id"]})

        self.assertEqual(clone["job_type"], "backup-copy")
        self.assertEqual(clone["backup_copy"]["source_jobs"], job["backup_copy"]["source_jobs"])
        self.assertEqual(clone["backup_copy"]["retry"]["count"], 4)


class CopyCycleTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        for repo_id, name in (("dst2", "Second"), ("dst3", "Third"), ("dst4", "Fourth")):
            REPOSITORIES[repo_id] = {"id": repo_id, "name": name, "type": "local", "path": tempfile.mkdtemp()}
        self.a = self._copy_job(name="A")
        self.c2 = self._copy_job(name="C2", source_jobs=["A"], repo="Second")

    def _cycle(self, call) -> str:
        error = self._refused(call)
        self.assertEqual(error.code, "backup_copy_cycle")
        return error.message

    def test_a_copy_job_cannot_copy_from_a_copy_job_that_copies_it(self) -> None:
        message = self._cycle(lambda: job_admin.edit_job_record(self.a["id"], {"source_jobs": ["C2"]}))

        self.assertIn("A backup copy job cannot copy its own restore points, also not through other jobs: A copies from C2; C2 copies from A", message)
        self.assertEqual(JOBS[self.a["id"]]["source_job_ids"], ["nightly"])

    def test_a_longer_cycle_is_refused_and_named(self) -> None:
        self._copy_job(name="C3", source_jobs=["C2"], repo="Third")

        message = self._cycle(lambda: job_admin.edit_job_record(self.a["id"], {"source_jobs": ["C3"]}))

        self.assertIn("A copies from C3; C3 copies from C2; C2 copies from A", message)

    def test_a_cycle_through_a_source_repository_is_refused(self) -> None:
        message = self._cycle(lambda: job_admin.edit_job_record(self.a["id"], {"source_jobs": [], "source_repositories": ["Second"]}))

        self.assertIn("A reads repository Second, which C2 writes to; C2 copies from A", message)

    def test_a_new_copy_job_that_closes_a_cycle_is_refused(self) -> None:
        job_admin.edit_job_record(self.a["id"], {"source_repositories": ["Fourth"]})

        self._cycle(lambda: self._copy_job(name="C5", source_jobs=["A"], repo="Fourth"))

        self.assertNotIn("C5", [job.get("name") for job in JOBS.values()])

    def test_moving_a_copy_into_a_repository_its_source_reads_is_refused(self) -> None:
        job_admin.edit_job_record(self.a["id"], {"source_repositories": ["Fourth"]})

        message = self._cycle(lambda: job_admin.edit_job_record(self.c2["id"], {"repo": "Fourth"}))

        self.assertIn("C2 copies from A; A reads repository Fourth, which C2 writes to", message)
        self.assertEqual(JOBS[self.c2["id"]]["repo_id"], "dst2")

    def test_a_cycle_made_before_this_check_can_still_be_switched_off_and_broken(self) -> None:
        JOBS[self.a["id"]] = {**JOBS[self.a["id"]], "source_job_ids": [self.c2["id"]], "source_job_names": ["C2"]}

        switched_off = job_admin.edit_job_record(self.a["id"], {"enabled": False, "description": "stop the cycle"})
        self.assertFalse(switched_off["enabled"])
        self._cycle(lambda: job_admin.edit_job_record(self.a["id"], {"source_jobs": ["C2", "Nightly"]}))
        broken = job_admin.edit_job_record(self.a["id"], {"source_jobs": ["Nightly"]})
        self.assertEqual(broken["backup_copy"]["source_jobs"], [{"id": "nightly", "name": "Nightly"}])

    def test_copies_of_copies_without_a_cycle_are_accepted(self) -> None:
        self._copy_job(name="C4", source_jobs=["A"], repo="Third")
        edited = job_admin.edit_job_record(self.c2["id"], {"source_repositories": ["Offsite"]})

        self.assertEqual([item["name"] for item in edited["backup_copy"]["source_repositories"]], ["Offsite"])


class CopyRetentionTests(_Catalog):
    def test_copy_retention_drops_old_copies_and_never_a_source_point(self) -> None:
        old = "2026-01-0{}T01:00:00+00:00"
        for index, (point_id, kind) in enumerate((("f1", "ActiveFull"), ("i1", "Incremental")), start=1):
            self._point(point_id, kind, created_at=old.format(index))
        self.copy = self._copy_job(retention_days=7, retention_min_fulls=0)
        self._copied("c1", "i1")
        BACKUPS["c1"]["created_at"] = old.format(3)
        self._copied("c2", "i1")

        with patch.object(services.clock_guard, "retention_block", return_value=None):
            report = chain_retention.run_job_retention(self.copy["id"], dry_run=True)

        removed = [item["restore_point_id"] if isinstance(item, dict) else item for chain in report["chains"] for item in chain["removed"]]
        self.assertEqual(removed, ["c1"])
        self.assertEqual({chain["repository_id"] for chain in report["chains"]}, {"dst"})


class CopyTriggerTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")

    def _finished_backup(self, **extra) -> dict:
        task = {
            "id": "t-backup",
            "job_id": "nightly",
            "task_type": "backup",
            "status": "completed",
            "resource_external_id": VM,
            "run_id": "run-1",
            "result": {"restore_point_id": "f1", "repository_id": "src"},
        }
        task.update(extra)
        TASKS[task["id"]] = task
        return task

    def _copy_sessions(self, job_id: str) -> list[dict]:
        return [task for task in TASKS.values() if task.get("job_id") == job_id]

    def test_an_immediate_copy_starts_when_a_source_backup_adds_a_point(self) -> None:
        job = self._copy_job(copy_mode="immediate")

        backup_copy.on_session_finished(self._finished_backup())

        sessions = self._copy_sessions(job["id"])
        self.assertEqual(len(sessions), 1)
        self.assertEqual((sessions[0]["trigger"], sessions[0]["resource_external_id"]), ("immediate", VM))
        self.assertTrue(sessions[0]["parameters"]["copy_job"])

    def test_a_periodic_copy_does_not_start_on_a_source_backup(self) -> None:
        job = self._copy_job()

        backup_copy.on_session_finished(self._finished_backup())

        self.assertEqual(self._copy_sessions(job["id"]), [])

    def test_a_periodic_copy_runs_after_its_job_once_the_whole_run_is_over(self) -> None:
        job = self._copy_job(run_after_job="Nightly")
        TASKS["t-other"] = {"id": "t-other", "job_id": "nightly", "task_type": "backup", "status": "running", "run_id": "run-1"}

        backup_copy.on_session_finished(self._finished_backup())
        self.assertEqual(self._copy_sessions(job["id"]), [])

        TASKS["t-other"]["status"] = "failed"
        backup_copy.on_session_finished(self._finished_backup())
        self.assertEqual([task["trigger"] for task in self._copy_sessions(job["id"])], ["after-job"])

    def test_an_up_to_date_copy_still_runs_after_its_job_whatever_the_run_ended_with(self) -> None:
        for status in ("stopped", "failed", "completed"):
            with self.subTest(status=status):
                TASKS.clear()
                for point_id in [key for key in BACKUPS if key != "f1"]:
                    del BACKUPS[point_id]
                for job_id in [key for key in JOBS if key != "nightly"]:
                    del JOBS[job_id]
                self.copy = self._copy_job(run_after_job="Nightly")
                self._copied("c1", "f1")

                backup_copy.on_session_finished(self._finished_backup(status=status, result={}))

                [session] = self._copy_sessions(self.copy["id"])
                self.assertEqual((session["trigger"], session["resource_external_id"]), ("after-job", VM))
                self.assertEqual(
                    backup_copy.run_backup_copy(session)["message"],
                    "Nothing new to copy for sql-01: the newest restore point of job Nightly is already in Offsite",
                )
                self.assertEqual(len([point for point in BACKUPS.values() if point["job_id"] == self.copy["id"]]), 1)

    def test_a_disabled_copy_does_not_run_after_its_job(self) -> None:
        job = self._copy_job(run_after_job="Nightly", enabled=False)

        backup_copy.on_session_finished(self._finished_backup(status="stopped", result={}))

        self.assertEqual(self._copy_sessions(job["id"]), [])

    def test_a_copy_that_runs_after_another_job_does_not_start_on_its_sources_run(self) -> None:
        JOBS["weekly"] = job_records.normalize_job_record({**JOBS["nightly"], "id": "weekly", "name": "Weekly"})
        job = self._copy_job(run_after_job="Weekly")

        backup_copy.on_session_finished(self._finished_backup(status="stopped", result={}))

        self.assertEqual(self._copy_sessions(job["id"]), [])

    def test_a_failed_backup_starts_no_immediate_copy(self) -> None:
        job = self._copy_job(copy_mode="immediate")

        backup_copy.on_session_finished(self._finished_backup(status="failed", result={}))

        self.assertEqual(self._copy_sessions(job["id"]), [])

    def test_a_disabled_immediate_copy_does_not_start_and_starts_again_once_enabled(self) -> None:
        job = self._copy_job(copy_mode="immediate")

        job_admin.edit_job_record(job["id"], {"enabled": False})
        backup_copy.on_session_finished(self._finished_backup())
        self.assertEqual(self._copy_sessions(job["id"]), [])

        job_admin.edit_job_record(job["id"], {"enabled": True})
        backup_copy.on_session_finished(self._finished_backup())
        self.assertEqual(len(self._copy_sessions(job["id"])), 1)

    def test_a_switched_off_source_job_does_not_stop_its_points_being_copied(self) -> None:
        job = self._copy_job()
        job_admin.edit_job_record("nightly", {"enabled": False})

        started = job_start.start_job_record(job["id"])

        self.assertEqual([task["resource_external_id"] for task in started["items"]], [VM])
        self.assertEqual(backup_copy.plan_copy(job_records.normalize_job_record(JOBS[job["id"]]), VM)["target"]["id"], "f1")

    def test_a_vm_with_a_copy_already_queued_gets_no_second_one(self) -> None:
        job = self._copy_job(copy_mode="immediate")

        backup_copy.on_session_finished(self._finished_backup())
        backup_copy.on_session_finished(self._finished_backup(id="t-backup-2"))

        self.assertEqual(len(self._copy_sessions(job["id"])), 1)

    def test_a_manual_start_queues_a_copy_per_vm(self) -> None:
        job = self._copy_job()

        started = job_start.start_job_record(job["id"])

        self.assertEqual([task["resource_external_id"] for task in started["items"]], [VM])
        self.assertEqual(started["items"][0]["parameters"]["resolved_backup_type"], "ActiveFull")


class CopyScheduleTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        self.scheduler = JobScheduler(poll_interval_seconds=0.1)

    def _due(self, job: dict) -> None:
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        JOBS[job["id"]].update({"created_at": past, "next_incremental_run_at": past})

    def test_a_periodic_copy_runs_when_its_schedule_comes_round(self) -> None:
        job = self._copy_job(schedule={"type": "daily", "time": "03:00"})
        self._due(job)

        self.scheduler._dispatch_due_jobs()

        sessions = [task for task in TASKS.values() if task.get("job_id") == job["id"]]
        self.assertEqual([(task["trigger"], task["resource_external_id"]) for task in sessions], [("schedule", VM)])
        self.assertTrue(sessions[0]["parameters"]["copy_job"])
        self.assertGreater(datetime.fromisoformat(JOBS[job["id"]]["next_incremental_run_at"]), datetime.now(timezone.utc))

    def test_a_scheduled_run_with_nothing_new_queues_a_session_and_moves_last_run_at(self) -> None:
        job = self._copy_job(schedule={"type": "daily", "time": "03:00"})
        self.copy = job
        self._copied("c1", "f1")
        self._due(job)
        before = JOBS[job["id"]].get("last_run_at")

        self.scheduler._dispatch_due_jobs()

        sessions = [task for task in TASKS.values() if task.get("job_id") == job["id"]]
        self.assertEqual([(task["trigger"], task["resource_external_id"]) for task in sessions], [("schedule", VM)])
        self.assertIsNone(backup_copy.plan_copy(job_records.normalize_job_record(JOBS[job["id"]]), VM))
        self.assertEqual(JOBS[job["id"]]["last_run_at"], sessions[0]["created_at"])
        self.assertNotEqual(JOBS[job["id"]]["last_run_at"], before)
        self.assertEqual(JOBS[job["id"]]["last_run"]["trigger"], "schedule")
        self.assertGreater(datetime.fromisoformat(JOBS[job["id"]]["next_incremental_run_at"]), datetime.now(timezone.utc))

    def test_a_scheduled_tick_while_the_last_one_is_still_queued_adds_no_second_session(self) -> None:
        job = self._copy_job(schedule={"type": "daily", "time": "03:00"})
        self.copy = job
        self._copied("c1", "f1")
        self._due(job)
        self.scheduler._dispatch_due_jobs()
        self._due(job)

        self.scheduler._dispatch_due_jobs()

        self.assertEqual(len([task for task in TASKS.values() if task.get("job_id") == job["id"]]), 1)

    def test_a_disabled_copy_job_is_not_run_by_the_schedule(self) -> None:
        job = self._copy_job(schedule={"type": "daily", "time": "03:00", "enabled": False})
        self._due(job)

        self.scheduler._dispatch_due_jobs()

        self.assertEqual([task for task in TASKS.values() if task.get("job_id") == job["id"]], [])


class CopySourceInUseTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        JOBS["weekly"] = job_records.normalize_job_record({**JOBS["nightly"], "id": "weekly", "name": "Weekly"})
        REPOSITORIES["spare"] = {"id": "spare", "name": "Spare", "type": "local", "path": tempfile.mkdtemp()}

    def test_a_source_or_run_after_job_of_a_copy_cannot_be_deleted_and_the_refusal_names_the_copies(self) -> None:
        self._copy_job(name="Offsite copy", run_after_job="Weekly")
        self._copy_job(name="Second copy", source_jobs=["Weekly", "Nightly"], repo="Spare")

        nightly = self._refused(lambda: job_admin.delete_job_record("nightly"))
        weekly = self._refused(lambda: job_admin.delete_job_record("weekly"))

        self.assertEqual((nightly.status_code, nightly.code), (409, "backup_copy_source_in_use"))
        self.assertIn("Job Nightly is used by backup copy job(s) Offsite copy (source), Second copy (source)", nightly.message)
        self.assertIn("Offsite copy (run after), Second copy (source)", weekly.message)
        self.assertEqual(weekly.details["backup_copy_jobs"], ["Offsite copy", "Second copy"])
        self.assertIn("nightly", JOBS)

    def test_a_copy_job_itself_and_a_job_no_copy_uses_can_still_be_deleted(self) -> None:
        copy = self._copy_job()

        self.assertTrue(job_admin.delete_job_record("weekly")["deleted"])
        self.assertTrue(job_admin.delete_job_record(copy["id"])["deleted"])
        self.assertTrue(job_admin.delete_job_record("nightly")["deleted"])

    def test_a_source_repository_of_a_copy_cannot_be_removed(self) -> None:
        copy = self._copy_job(source_jobs=None, source_repositories=["Spare", "Source"])

        refused = self._refused(lambda: repository_admin.remove_repository_record("spare"))

        self.assertEqual((refused.status_code, refused.code), (409, "backup_copy_source_in_use"))
        self.assertIn("Repository Spare is a source of backup copy job(s) Offsite copy", refused.message)
        job_admin.edit_job_record(copy["id"], {"source_repositories": ["Source"]})
        self.assertTrue(repository_admin.remove_repository_record("spare")["removed"])

    def test_a_repository_a_job_writes_into_is_still_refused_as_before(self) -> None:
        self._copy_job()

        refused = self._refused(lambda: repository_admin.remove_repository_record("dst"))

        self.assertEqual(refused.code, "repository_in_use")


class MissingCopySourceTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        JOBS["weekly"] = job_records.normalize_job_record({**JOBS["nightly"], "id": "weekly", "name": "Weekly"})

    def test_a_copy_whose_only_source_is_gone_is_marked_and_refuses_to_start(self) -> None:
        copy = self._copy_job()
        JOBS.pop("nightly")

        view = backup_copy.copy_job_view(JOBS[copy["id"]])
        refused = self._refused(lambda: job_start.start_job_record(copy["id"]))

        self.assertEqual(view["source_jobs"], [{"id": "nightly", "name": "Nightly", "missing": True}])
        self.assertEqual((refused.status_code, refused.code), (409, "backup_copy_no_source"))
        self.assertIn("Backup copy job Offsite copy: source job Nightly was deleted. It has no source left", refused.message)
        self.assertEqual([task for task in TASKS.values() if task.get("job_id") == copy["id"]], [])

    def test_a_removed_source_repository_is_marked_and_refuses_to_start(self) -> None:
        REPOSITORIES["spare"] = {"id": "spare", "name": "Spare", "type": "local", "path": tempfile.mkdtemp()}
        copy = self._copy_job(source_jobs=None, source_repositories=["Spare"])
        REPOSITORIES.pop("spare")

        refused = self._refused(lambda: job_start.start_job_record(copy["id"]))

        self.assertEqual(backup_copy.copy_job_view(JOBS[copy["id"]])["source_repositories"][0]["missing"], True)
        self.assertIn("source repository Spare was removed", refused.message)

    def test_a_scheduled_run_with_no_source_left_is_recorded_as_failed_with_the_reason(self) -> None:
        copy = self._copy_job(schedule={"type": "daily", "time": "03:00"})
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        JOBS[copy["id"]].update({"created_at": past, "next_incremental_run_at": past})
        JOBS.pop("nightly")

        JobScheduler(poll_interval_seconds=0.1)._dispatch_due_jobs()

        summary = job_views.job_run_summary(JOBS[copy["id"]])
        self.assertEqual([task for task in TASKS.values() if task.get("job_id") == copy["id"]], [])
        self.assertEqual((summary["result"], summary["vm_count"]), ("failed", 0))
        self.assertIn("source job Nightly was deleted", summary["message"])
        self.assertGreater(datetime.fromisoformat(JOBS[copy["id"]]["next_incremental_run_at"]), datetime.now(timezone.utc))

    def test_a_copy_that_lost_one_of_its_sources_runs_and_every_session_warns(self) -> None:
        copy = self._copy_job(source_jobs=["Weekly", "Nightly"])
        JOBS.pop("weekly")

        started = job_start.start_job_record(copy["id"])

        warnings = [task.get("warnings") for task in started["items"]]
        self.assertEqual([[item["code"] for item in found] for found in warnings], [["copy_source_missing"]])
        self.assertIn("source job Weekly was deleted", warnings[0][0]["message"])
        self.assertEqual(warnings[0][0]["source_jobs"], ["Weekly"])

    def test_a_deleted_run_after_job_is_named_but_the_copy_still_runs(self) -> None:
        copy = self._copy_job(run_after_job="Weekly")
        JOBS.pop("weekly")

        started = job_start.start_job_record(copy["id"])

        self.assertEqual(backup_copy.copy_job_view(JOBS[copy["id"]])["run_after_job"]["missing"], True)
        self.assertIn("run-after job Weekly was deleted, so nothing starts this job after it", started["items"][0]["warnings"][0]["message"])

    def test_a_copy_with_every_source_in_place_carries_no_warning(self) -> None:
        copy = self._copy_job()

        started = job_start.start_job_record(copy["id"])

        self.assertNotIn("warnings", started["items"][0])
        self.assertNotIn("missing", backup_copy.copy_job_view(JOBS[copy["id"]])["source_jobs"][0])


class DoubleStartTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        self.copy = self._copy_job()

    def test_a_second_start_while_a_copy_session_is_queued_or_running_is_refused(self) -> None:
        first = job_start.start_job_record(self.copy["id"])["items"][0]
        for status in ("queued", "running"):
            with self.subTest(status=status):
                TASKS[first["id"]]["status"] = status
                refused = self._refused(lambda: job_start.start_job_record(self.copy["id"]))
                self.assertEqual((refused.status_code, refused.code), (409, "job_already_running"))
                self.assertEqual(refused.details["session_id"], first["id"])
                self.assertIn("Backup copy job Offsite copy already has a session queued or running", refused.message)

        TASKS[first["id"]]["status"] = "completed"
        self.assertEqual(len(job_start.start_job_record(self.copy["id"])["items"]), 1)

    def test_a_session_queued_as_a_first_run_that_starts_after_the_first_copy_copies_nothing(self) -> None:
        late = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="schedule", include_idle=True)[0]
        self.assertEqual(late["parameters"]["resolved_backup_reason"], "FirstRun")
        copy = self._copied("c1", "f1")
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "disk-0.vmdk.abri").write_bytes(b"index")
            copy["artifact"]["disks"][0]["abr_path"] = folder
            started = job_start.refresh_queued_backup_decision(late)
        result = backup_copy.run_backup_copy(started)

        self.assertEqual((started["parameters"]["resolved_backup_type"], started["parameters"]["resolved_backup_reason"]), ("Incremental", "StandardIncremental"))
        self.assertTrue(result["nothing_copied"])
        self.assertEqual([point["id"] for point in BACKUPS.values() if point["job_id"] == self.copy["id"]], ["c1"])

    def test_a_forced_full_queued_behind_a_copy_still_copies_a_full(self) -> None:
        self._copied("c1", "f1")
        forced = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", force_full=True, include_idle=True)[0]

        started = job_start.refresh_queued_backup_decision(forced)

        self.assertEqual((started["parameters"]["resolved_backup_type"], started["parameters"]["resolved_backup_reason"]), ("ActiveFull", "ForceFull"))
        self.assertEqual(backup_copy.plan_copy(job_records.normalize_job_record(JOBS[self.copy["id"]]), VM, requested_type="ActiveFull")["kind"], "full")


class CopyToggleTests(_Catalog):
    def test_a_periodic_copy_switched_off_skips_its_slot_and_resumes_its_chain_once_back_on(self) -> None:
        self._point("f1", "ActiveFull")
        self.copy = self._copy_job(schedule={"type": "daily", "time": "03:00"})
        self._copied("c1", "f1")
        self._point("i1", "Incremental")
        scheduler = JobScheduler(poll_interval_seconds=0.1)
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

        job_admin.edit_job_record(self.copy["id"], {"enabled": False})
        JOBS[self.copy["id"]].update({"created_at": past, "next_incremental_run_at": past})
        scheduler._dispatch_due_jobs()
        self.assertEqual([task for task in TASKS.values() if task.get("job_id") == self.copy["id"]], [])

        job_admin.edit_job_record(self.copy["id"], {"enabled": True})
        JOBS[self.copy["id"]]["next_incremental_run_at"] = past
        scheduler._dispatch_due_jobs()
        sessions = [task for task in TASKS.values() if task.get("job_id") == self.copy["id"]]
        self.assertEqual([task["trigger"] for task in sessions], ["schedule"])
        plan = backup_copy.plan_copy(job_records.normalize_job_record(JOBS[self.copy["id"]]), VM)
        self.assertEqual((plan["kind"], [point["id"] for point in plan["points"]], plan["parent"]["id"]), ("incremental", ["i1"], "c1"))


class CopyRunsToTheEndTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        self.copy = self._copy_job(retry_count=0)
        self.task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]
        self.removed: list[str] = []
        for target, value in (
            ("copy_disk_tool_chain", {"raw_data_size": 10, "stored_data_size": 4, "merged_from": 1}),
            ("_source_manifest", {"format_version": 1, "vm_config": {}}),
        ):
            self.enterContext(patch.object(backup_copy, target, return_value=value))
        self.enterContext(patch("python.srv.services.session_manifests.save_metadata"))
        self.enterContext(patch("python.srv.services.session_manifests.apply_repository_immutability"))
        self.enterContext(
            patch(
                "python.srv.services.synthetic_full.remove_disk_tool_backup",
                side_effect=lambda repository, path, name, **kwargs: self.removed.append(name),
            )
        )

    def test_a_copy_writes_its_manifest_and_completes(self) -> None:
        result = backup_copy.run_backup_copy(self.task)

        # The copy's manifest names the copy job and its session, and goes to the tool, not into a file
        manifest = session_manifests.stored_manifest(result["point_id"])
        self.assertEqual((manifest["point_id"], manifest["format_version"]), (result["point_id"], 2))
        self.assertFalse((Path(result["backup_root"]) / "manifest.json").exists())
        self.assertEqual(self.removed, [])

    def test_a_copy_that_cannot_be_flushed_removes_its_disks_and_its_manifest(self) -> None:
        with patch.object(backup_copy, "make_durable", side_effect=OSError(5, "Input/output error")), self.assertRaises(
            BackupCopyError
        ):
            backup_copy.run_backup_copy(self.task)

        self.assertEqual(self.removed, ["disk-0.vmdk", "manifest"])

    def _left_in_the_destination(self) -> list[str]:
        root = Path(REPOSITORIES["dst"]["path"])
        return sorted(str(path.relative_to(root)) for path in root.rglob("*"))

    def test_a_copy_whose_manifest_the_repository_does_not_take_is_kept_with_its_manifest_pending(self) -> None:
        refused = StorageToolError("Failed to write metadata: No space left on device")
        updates: list[dict] = []
        with patch("python.srv.services.session_manifests.save_metadata", side_effect=refused):
            result = backup_copy.run_backup_copy(self.task, updates.append)

        self.assertTrue(result["manifest_pending"])
        self.assertEqual(self.removed, [])
        self.assertIsNotNone(session_manifests.stored_manifest(result["point_id"]))
        warnings = [update["warning"] for update in updates if isinstance(update.get("warning"), dict)]
        self.assertEqual([warning["code"] for warning in warnings], ["manifest_pending"])
        self.assertIn("No space left", warnings[0]["message"])

    def test_a_copy_whose_manifest_the_repository_takes_gives_no_warning(self) -> None:
        updates: list[dict] = []

        backup_copy.run_backup_copy(self.task, updates.append)

        self.assertEqual([update["warning"] for update in updates if isinstance(update.get("warning"), dict)], [])

    def test_an_unexpected_error_after_the_disks_were_copied_removes_them(self) -> None:
        with patch.object(backup_copy, "_source_manifest", side_effect=RuntimeError("catalog gone")), self.assertRaises(
            RuntimeError
        ):
            backup_copy.run_backup_copy(self.task)

        self.assertEqual(self.removed, ["disk-0.vmdk"])
        self.assertEqual(self._left_in_the_destination(), [])


class CopiedDiskSetTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self.copied = self.enterContext(
            patch.object(
                backup_copy, "copy_disk_tool_chain", return_value={"raw_data_size": 10, "stored_data_size": 4, "merged_from": 1}
            )
        )
        self.enterContext(patch.object(backup_copy, "_source_manifest", return_value={"format_version": 1, "vm_config": {}}))
        self.enterContext(patch("python.srv.services.session_manifests.save_metadata"))
        self.enterContext(patch("python.srv.services.session_manifests.apply_repository_immutability"))

    def _disks(self, point_id: str, *names: str, full: tuple[str, ...] = ()) -> dict:
        return {
            "artifact": {
                "disks": [
                    {
                        "index": index,
                        "abr_backup_name": name,
                        "abr_path": f"/r/{point_id}",
                        "store_mode": "full" if name in full else "incremental",
                    }
                    for index, name in enumerate(names)
                ]
            }
        }

    def _copy(self) -> dict:
        self.copy = self._copy_job(retry_count=0)
        task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]
        return backup_copy.run_backup_copy(task)

    def test_a_disk_removed_from_the_vm_within_the_chain_is_not_copied(self) -> None:
        self._point("f1", "ActiveFull", **self._disks("f1", "disk-0.vmdk", "disk-1.vmdk", full=("disk-0.vmdk", "disk-1.vmdk")))
        self._point("i1", "Incremental", **self._disks("i1", "disk-0.vmdk"))

        result = self._copy()

        self.assertEqual([disk["abr_backup_name"] for disk in result["disks"]], ["disk-0.vmdk"])
        self.assertEqual([call.kwargs["source_names"] for call in self.copied.call_args_list], [["f1/disk-0.vmdk", "i1/disk-0.vmdk"]])

    def test_each_disk_name_is_recorded_before_its_copy_starts(self) -> None:
        self._point("f1", "ActiveFull", **self._disks("f1", "disk-0.vmdk", "disk-1.vmdk", full=("disk-0.vmdk", "disk-1.vmdk")))
        updates: list[dict] = []
        recorded: list[list[str]] = []
        self.copied.side_effect = lambda **kwargs: (
            recorded.append(next((update["written_backup_names"] for update in reversed(updates) if "written_backup_names" in update), []))
            or {"raw_data_size": 10, "stored_data_size": 4, "merged_from": 1}
        )
        self.copy = self._copy_job(retry_count=0)
        task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]

        backup_copy.run_backup_copy(task, progress_callback=updates.append)

        self.assertEqual(recorded, [["disk-0.vmdk"], ["disk-0.vmdk", "disk-1.vmdk"]])

    def test_a_disk_added_within_the_chain_is_copied_from_its_own_full(self) -> None:
        self._point("f1", "ActiveFull", **self._disks("f1", "disk-0.vmdk", full=("disk-0.vmdk",)))
        self._point("i1", "Incremental", **self._disks("i1", "disk-0.vmdk", "disk-1.vmdk", full=("disk-1.vmdk",)))

        result = self._copy()

        self.assertEqual([disk["abr_backup_name"] for disk in result["disks"]], ["disk-0.vmdk", "disk-1.vmdk"])
        self.assertEqual(
            [call.kwargs["source_names"] for call in self.copied.call_args_list],
            [["f1/disk-0.vmdk", "i1/disk-0.vmdk"], ["disk-1.vmdk"]],
        )


    def test_a_copy_starts_its_chain_under_the_copy_job_and_vm_and_an_incremental_follows_its_previous_copy(self) -> None:
        destination = Path(REPOSITORIES["dst"]["path"]).resolve()
        self._point("f1", "ActiveFull", **self._disks("f1", "disk-0.vmdk", full=("disk-0.vmdk",)))
        first = self._copy()
        chain = Path(first["backup_root"]).parent
        self.assertEqual(chain, destination / self.copy["id"] / VM)

        for name, folder in (("by id", chain), ("by name", destination / "sql-01")):
            with self.subTest(name):
                for queued in TASKS.values():
                    queued["status"] = "completed"
                BACKUPS.pop("c-prev", None)
                session = folder / "task-prev"
                session.mkdir(parents=True, exist_ok=True)
                self._point(
                    "c-prev",
                    "ActiveFull",
                    job_id=self.copy["id"],
                    repo="dst",
                    copy_source={"job_id": "nightly", "repository_id": "src", "point_id": "f1"},
                    artifact={
                        "backup_root": str(session),
                        "manifest_path": str(session / "manifest.json"),
                        "disks": [{"index": 0, "abr_backup_name": "disk-0.vmdk", "abr_path": str(session), "store_mode": "full"}],
                    },
                )
                self._point(f"i-{name}", "Incremental", **self._disks(f"i-{name}", "disk-0.vmdk"))
                task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]

                updates: list[dict] = []
                result = backup_copy.run_backup_copy(task, updates.append)

                self.assertEqual(result["resolved_backup_type"], "Incremental")
                self.assertEqual(Path(result["backup_root"]).parent, folder)
                self.assertEqual(updates[0]["parent_point_id"], "c-prev")
                BACKUPS.pop(f"i-{name}")


class CopyRetryTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self._point("f1", "ActiveFull")
        self.copy = self._copy_job(retry_count=2, retry_interval_minutes=0)
        self.task = backup_copy.create_copy_sessions(JOBS[self.copy["id"]], trigger="manual", include_idle=True)[0]
        self.messages: list[dict] = []

    def _run(self, effects):
        with patch.object(backup_copy, "_copy_once", side_effect=effects) as copy_once:
            try:
                return backup_copy.run_backup_copy(self.task, progress_callback=self.messages.append), copy_once
            finally:
                self.calls = copy_once.call_count

    def _done(self) -> dict:
        return {"logical_bytes": 10, "transferred_bytes": 4}

    def test_a_transient_failure_is_retried_and_reported(self) -> None:
        result, _ = self._run([BackupCopyError("network glitch"), self._done()])

        self.assertEqual((self.calls, result["copy_attempts"]), (2, 2))
        self.assertTrue(any("Attempt 1/3" in str(item.get("message")) and item.get("log_level") == "warn" for item in self.messages))

    def test_retries_stop_at_the_configured_count(self) -> None:
        with self.assertRaises(BackupCopyError):
            self._run([BackupCopyError("down")] * 5)

        self.assertEqual(self.calls, 3)

    def test_a_configuration_error_is_not_retried(self) -> None:
        with self.assertRaises(BackupCopyValidationError):
            self._run([BackupCopyValidationError("repository gone"), self._done()])

        self.assertEqual(self.calls, 1)

    def test_a_share_that_is_not_mounted_is_not_retried_and_named(self) -> None:
        with patch.object(backup_copy, "unmounted_share_message", return_value="The share is not mounted"), patch.object(
            backup_copy, "_copy_once", wraps=backup_copy._copy_once
        ) as copy_once, self.assertRaises(BackupCopyValidationError) as caught:
            backup_copy.run_backup_copy(self.task, progress_callback=self.messages.append)

        self.assertEqual(str(caught.exception), "The share is not mounted")
        self.assertEqual(copy_once.call_count, 1)

    def test_a_run_with_nothing_new_records_no_restore_point(self) -> None:
        with patch.object(backup_copy, "plan_copy", return_value=None):
            result = backup_copy.run_backup_copy(self.task)
        finished = dict(self.task, status="completed", result=result)

        self.assertTrue(result["nothing_copied"])
        self.assertIsNone(register_backup_from_completed_task(finished))


if __name__ == "__main__":
    unittest.main()
