# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from python.cli.commands import backup_commands
from python.srv import services
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import (
    DiskToolCorruptBackup,
    StorageToolError,
    verify_disk_tool_backup,
)
from python.srv.core.subprocess_util import CompletedProcess
from python.srv.services import backup_copy, notification_detectors
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    backup_tree,
    chain_retention,
    chain_verify,
    job_records,
    job_start,
    point_records,
    point_storage,
    repository_records,
    restore_start,
    verify_marks,
)
from python.srv.services.engine import chain_verify as engine_chain_verify

CORRUPT_RESULT = {
    "command": "verify",
    "status": "error",
    "intact": False,
    "data_ranges": 16,
    "corrupt_ranges": 1,
    "error": "backup is corrupt: 1 of 16 data ranges failed verification",
}


def _point(point_id: str, *, parent: str | None, day: int, job_id: str = "job-1", status: str = "available") -> dict:
    return point_records.normalize_backup_point(
        {
            "id": point_id,
            "job_id": job_id,
            "job_name": "Nightly",
            "vm_id": "vm-1",
            "vm_name": "VM-1",
            "repository_id": "repo-1",
            "repository_name": "Repo",
            "repository_type": "local",
            "execution_type": "Incremental" if parent else "ActiveFull",
            "full_backup": parent is None,
            "parent_point_id": parent,
            "status": status,
            "created_at": f"2026-06-{day:02d}T12:00:00+00:00",
            "artifact": {"disks": [{"disk_key": "disk-1", "abr_path": f"vm-1/{point_id}", "abr_backup_name": "01-disk.vmdk"}]},
        }
    )


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("python.srv.services.session_manifests.manifest_findings", return_value=([], [])))
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in (BACKUPS, JOBS, REPOSITORIES, TASKS)])
        self.root = tempfile.mkdtemp(prefix="abr-verify-marks-")
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo", "type": "local", "path": self.root}
        JOBS["job-1"] = {"id": "job-1", "name": "Nightly", "job_type": "backup", "repo_id": "repo-1", "vm_ids": ["vm-1"]}

    def store(self, *points: dict) -> None:
        for point in points:
            BACKUPS[point["id"]] = point

    def chain(self) -> None:
        self.store(
            _point("full-a", parent=None, day=1),
            _point("inc-a1", parent="full-a", day=2),
            _point("full-b", parent=None, day=3),
            _point("inc-b1", parent="full-b", day=4),
            _point("inc-b2", parent="inc-b1", day=5),
            _point("inc-b3", parent="inc-b2", day=6),
        )

    @staticmethod
    def statuses() -> dict[str, str]:
        return {point_id: str(point.get("status")) for point_id, point in BACKUPS.items()}

    def mark(self, outcomes: dict[str, str]) -> dict:
        return verify_marks.apply_verify_marks(
            {point_id: [{"status": status, "message": f"{point_id} {status}"}] for point_id, status in outcomes.items()},
            session_id="session-1",
            found_by="backup verify",
        )


class ToolVerdictTests(unittest.TestCase):
    def run_verify(self, returncode: int, stdout: str) -> None:
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch(
            "python.srv.core.storage_tool.run_capped",
            return_value=CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="Error: data range 0 is corrupt"),
        ) as run:
            try:
                verify_disk_tool_backup({"type": "local", "path": "/repo"}, "vm-1/t", "01-disk.vmdk")
            finally:
                self.argv = run.call_args.args[0]

    def test_damaged_data_is_told_apart_from_a_failed_check(self) -> None:
        with self.assertRaises(DiskToolCorruptBackup) as caught:
            self.run_verify(1, "50%\n100%\n" + json.dumps(CORRUPT_RESULT))
        self.assertEqual((caught.exception.corrupt_ranges, caught.exception.data_ranges), (1, 16))
        self.assertEqual(self.argv[-1], "--json")

    def test_a_backup_that_cannot_be_opened_is_a_plain_failure(self) -> None:
        with self.assertRaises(StorageToolError) as caught:
            self.run_verify(1, json.dumps({"command": "verify", "status": "error", "error": "failed to open backup"}))
        self.assertNotIsInstance(caught.exception, DiskToolCorruptBackup)

    def test_a_failure_without_a_result_document_is_a_plain_failure(self) -> None:
        with self.assertRaises(StorageToolError) as caught:
            self.run_verify(1, "")
        self.assertNotIsInstance(caught.exception, DiskToolCorruptBackup)

    def test_a_damaged_first_block_that_fails_the_key_check_is_still_damage(self) -> None:
        key_refused = json.dumps({"command": "verify", "status": "error", "error": "the key does not decrypt backup"})
        results = iter([
            CompletedProcess(args=[], returncode=1, stdout=key_refused, stderr="CRC32C mismatch for restored chunk 0!"),
            CompletedProcess(args=[], returncode=1, stdout=json.dumps(CORRUPT_RESULT), stderr="Error: data range 0 is corrupt"),
        ])
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch("python.srv.core.storage_tool.run_capped", side_effect=lambda *a, **k: next(results)), self.assertRaises(DiskToolCorruptBackup):
            verify_disk_tool_backup({"type": "local", "path": "/repo"}, "vm-1/t", "01-disk.vmdk", encryption_key="placeholder-key-123")

    def test_a_wrong_key_on_intact_data_stays_a_key_failure(self) -> None:
        key_refused = json.dumps({"command": "verify", "status": "error", "error": "the key does not decrypt backup"})
        results = iter([
            CompletedProcess(args=[], returncode=1, stdout=key_refused, stderr="Error: the key does not decrypt backup"),
            CompletedProcess(args=[], returncode=0, stdout=json.dumps({"command": "verify", "status": "ok", "intact": True}), stderr=""),
        ])
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch("python.srv.core.storage_tool.run_capped", side_effect=lambda *a, **k: next(results)), self.assertRaises(StorageToolError) as caught:
            verify_disk_tool_backup({"type": "local", "path": "/repo"}, "vm-1/t", "01-disk.vmdk", encryption_key="placeholder-key-123")
        self.assertNotIsInstance(caught.exception, DiskToolCorruptBackup)
        self.assertIn("does not decrypt", str(caught.exception))

    def test_an_intact_backup_passes(self) -> None:
        self.run_verify(0, json.dumps({"command": "verify", "status": "ok", "intact": True}))


class VerifyMarkTests(_Catalog):
    def test_a_damaged_incremental_marks_it_and_what_builds_on_it_only(self) -> None:
        self.chain()

        summary = self.mark({"inc-b2": "corrupt"})

        self.assertEqual(
            self.statuses(),
            {"full-a": "available", "inc-a1": "available", "full-b": "available", "inc-b1": "available", "inc-b2": "corrupt", "inc-b3": "corrupt"},
        )
        self.assertEqual(BACKUPS["inc-b2"]["corruption"]["kind"], "damaged")
        self.assertEqual(BACKUPS["inc-b3"]["corruption"], {**BACKUPS["inc-b3"]["corruption"], "kind": "dependent", "damaged_point_id": "inc-b2"})
        self.assertEqual((summary["damaged"], summary["dependent"], sorted(summary["corrupt_now"])), (["inc-b2"], ["inc-b3"], ["inc-b2", "inc-b3"]))

    def test_a_damaged_full_marks_its_segment_and_leaves_the_older_one(self) -> None:
        self.chain()

        self.mark({"full-b": "corrupt", "inc-b1": "ok", "inc-b2": "ok", "inc-b3": "ok"})

        self.assertEqual([BACKUPS[p]["status"] for p in ("full-a", "inc-a1")], ["available", "available"])
        self.assertEqual([BACKUPS[p]["status"] for p in ("full-b", "inc-b1", "inc-b2", "inc-b3")], ["corrupt"] * 4)

    def test_a_check_that_finds_the_data_intact_again_clears_the_marks(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})

        summary = self.mark({"inc-b2": "ok", "inc-b3": "ok"})

        self.assertEqual(set(self.statuses().values()), {"available"})
        self.assertIsNone(BACKUPS["inc-b2"]["corruption"])
        self.assertEqual(sorted(summary["cleared"]), ["inc-b2", "inc-b3"])

    def test_a_check_that_could_not_read_a_damaged_point_keeps_it_and_its_dependents_marked(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})

        self.mark({"inc-b2": "failed", "inc-b3": "ok"})

        self.assertEqual((BACKUPS["inc-b2"]["status"], BACKUPS["inc-b3"]["status"]), ("corrupt", "corrupt"))

    def test_a_failed_check_never_marks_a_point(self) -> None:
        self.chain()

        summary = self.mark({"inc-b2": "failed"})

        self.assertEqual(set(self.statuses().values()), {"available"})
        self.assertEqual(summary["corrupt_now"], [])

    def test_points_waiting_for_deletion_or_missing_keep_their_status(self) -> None:
        self.store(_point("full-a", parent=None, day=1), _point("inc-1", parent="full-a", day=2, status="deleting"))
        self.store(_point("inc-2", parent="inc-1", day=3, status="missing"))

        self.mark({"full-a": "corrupt"})

        self.assertEqual(self.statuses(), {"full-a": "corrupt", "inc-1": "deleting", "inc-2": "missing"})

    def test_a_corrupt_point_is_refused_for_restore_with_the_reason(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})

        self.assertFalse(point_records._restore_point_is_available(BACKUPS["inc-b3"]))
        message = backup_tree.corrupt_point_message(BACKUPS["inc-b3"])
        self.assertIn("builds on restore point inc-b2", message)
        self.assertIn("next run takes an active full", message)
        dto = point_records.restore_point_to_dto(BACKUPS["inc-b3"])
        self.assertEqual((dto["available"], dto["corruption"]["kind"]), (False, "dependent"))
        self.assertIsNone(point_records.restore_point_to_dto(BACKUPS["inc-b1"])["corruption"])

    def _refusal(self, payload: dict) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            restore_start.restore_start(payload)
        return caught.exception

    def test_restore_by_backup_of_a_chain_whose_only_point_is_corrupt_says_why_like_restore_by_point(self) -> None:
        self.store(_point("full-a", parent=None, day=1))
        self.mark({"full-a": "corrupt"})

        by_backup = self._refusal({"backup": BACKUPS["full-a"]["chain_id"], "vm": "VM-1"})
        by_point = self._refusal({"point_id": "full-a"})

        self.assertEqual((by_backup.status_code, by_backup.code), (409, "restore_point_unavailable"))
        self.assertEqual(by_backup.message, by_point.message)
        self.assertIn("found its data damaged", by_backup.message)
        self.assertEqual(by_backup.details["point_id"], "full-a")

    def test_restore_by_backup_when_every_point_is_corrupt_names_the_newest_points_reason(self) -> None:
        self.store(_point("full-a", parent=None, day=1), _point("inc-a1", parent="full-a", day=2))
        self.mark({"full-a": "corrupt"})

        refusal = self._refusal({"backup": BACKUPS["full-a"]["chain_id"]})

        self.assertEqual((refusal.status_code, refusal.details["point_id"]), (409, "inc-a1"))
        self.assertIn("builds on restore point full-a", refusal.message)

    def test_restore_by_backup_gives_the_reason_of_other_unavailable_points_too(self) -> None:
        cases = {
            "deleting": ({"status": "deleting", "deletion_requested_at": "2026-06-02T12:00:00+00:00"}, "being deleted"),
            "chain_broken": ({"status": "chain_broken", "missing_ancestor_id": "full-0"}, "builds on restore point full-0"),
        }
        for label, (fields, expected) in cases.items():
            with self.subTest(label):
                BACKUPS.clear()
                self.store(_point("full-a", parent=None, day=1))
                BACKUPS["full-a"].update(fields)

                by_backup = self._refusal({"backup": BACKUPS["full-a"]["chain_id"]})
                by_point = self._refusal({"point_id": "full-a"})

                self.assertEqual((by_backup.status_code, by_backup.message), (409, by_point.message))
                self.assertIn(expected, by_backup.message)

    def test_restore_by_backup_still_takes_the_newest_restorable_point_and_still_finds_nothing_for_an_unknown_chain(self) -> None:
        self.chain()
        self.mark({"inc-b3": "corrupt"})
        chain_id = BACKUPS["full-a"]["chain_id"]

        self.assertEqual(point_records._resolve_restore_source_point({"backup": chain_id})["id"], "inc-b2")
        for payload in ({"backup": "backup::no-such-chain"}, {"backup": chain_id, "vm": "another-vm"}):
            with self.subTest(payload=payload):
                refusal = self._refusal(payload)
                self.assertEqual((refusal.status_code, refusal.code), (404, "restore_point_not_found"))

    def test_a_restore_by_backup_that_skips_newer_points_warns_naming_each_and_why(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})
        payload = {"backup": BACKUPS["full-a"]["chain_id"]}
        point = point_records._resolve_restore_source_point(payload)

        skipped = restore_start._skipped_newer_points(payload, point)
        warning = restore_start.newer_points_warning(skipped, point)

        self.assertEqual(point["id"], "inc-b1")
        self.assertEqual((warning["code"], warning["restore_point_ids"]), ("newer_points_unavailable", ["inc-b3", "inc-b2"]))
        self.assertIn("Restoring restore point inc-b1", warning["message"])
        self.assertIn("2 newer restore point(s) cannot be restored", warning["message"])
        self.assertIn("inc-b3 (2026-06-06T12:00:00+00:00): it builds on restore point inc-b2, whose data is damaged", warning["message"])
        self.assertIn("inc-b2 (2026-06-05T12:00:00+00:00): backup verify on ", warning["message"])

    def test_the_reasons_of_skipped_points_that_are_not_corrupt(self) -> None:
        deleting = {"id": "p1", "status": "deleting"}
        broken = {"id": "p2", "status": "chain_broken", "missing_ancestor_id": "p0"}

        self.assertEqual(restore_start._unavailable_reason(deleting), "it is being deleted")
        self.assertEqual(restore_start._unavailable_reason(broken), "it builds on restore point p0, whose data is missing from the repository")

    def test_no_warning_when_the_newest_point_is_restored_or_a_point_is_named(self) -> None:
        self.chain()
        chain_id = BACKUPS["full-a"]["chain_id"]
        newest = point_records._resolve_restore_source_point({"backup": chain_id})

        self.assertEqual(newest["id"], "inc-b3")
        self.assertEqual(restore_start._skipped_newer_points({"backup": chain_id}, newest), [])
        self.mark({"inc-b3": "corrupt"})
        self.assertEqual(restore_start._skipped_newer_points({"point_id": "inc-b1"}, BACKUPS["inc-b1"]), [])
        self.assertEqual(restore_start._skipped_newer_points({"backup": chain_id, "vm": "VM-1"}, BACKUPS["inc-b2"])[0]["id"], "inc-b3")

    def test_the_chain_shows_how_many_points_are_corrupt(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})

        chain = backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]])

        self.assertEqual(chain["status"], "corrupt")
        self.assertEqual((chain["corrupt"]["restore_point_count"], chain["corrupt"]["damaged_point_ids"]), (2, ["inc-b2"]))

    def test_after_the_active_full_the_chain_is_available_and_still_counts_its_corrupt_points(self) -> None:
        self.chain()
        self.mark({"inc-b2": "corrupt"})
        self.store(_point("full-c", parent=None, day=7))

        chain = backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]])

        self.assertEqual(chain["status"], "available")
        self.assertEqual((chain["corrupt"]["restore_point_count"], chain["corrupt"]["damaged_point_ids"]), (2, ["inc-b2"]))
        self.assertEqual(backup_commands._chain_status(chain), "available, 2 point(s) corrupt")

    def test_a_corrupt_older_segment_leaves_the_chain_available(self) -> None:
        self.chain()
        self.mark({"inc-a1": "corrupt"})

        chain = backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]])

        self.assertEqual((chain["status"], chain["corrupt"]["restore_point_count"]), ("available", 1))

    def test_a_corrupt_newest_point_still_makes_the_chain_corrupt(self) -> None:
        self.chain()
        self.mark({"inc-b3": "corrupt"})

        chain = backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]])

        self.assertEqual(backup_commands._chain_status(chain), "corrupt, 1 point(s) corrupt")

    def test_other_broken_points_still_set_the_chain_status(self) -> None:
        self.chain()
        self.mark({"inc-a1": "corrupt"})
        BACKUPS["inc-b1"]["status"] = "missing"

        chain = backup_tree.backup_chain_to_dto(point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]])

        self.assertEqual(chain["status"], "missing")


class VerifyChainTests(_Catalog):
    def fake_artifact(self, damaged: set[str]):
        def verify(point, disk, **_kwargs):
            if point["id"] in damaged:
                return {"disk_key": "disk-1", "status": "corrupt", "message": "is CORRUPT", "corrupt_ranges": 1, "data_ranges": 4}
            return {"disk_key": "disk-1", "status": "ok", "message": "Verified"}

        return verify

    def test_verify_marks_what_it_found_and_reports_it(self) -> None:
        self.chain()
        with patch.object(chain_verify, "_verify_disk_artifact", side_effect=self.fake_artifact({"inc-b1"})):
            report = engine_chain_verify.verify_backup_chain(BACKUPS["full-a"]["chain_id"])

        self.assertEqual(report["result"], "invalid")
        self.assertEqual([(e["point_id"], e["damaged"]) for e in report["errors"]], [("inc-b1", True)])
        self.assertEqual(sorted(report["corrupt"]["corrupt_now"]), ["inc-b1", "inc-b2", "inc-b3"])

    def test_the_newest_point_scope_reads_only_that_point(self) -> None:
        self.chain()
        seen: list[str] = []

        def verify(point, disk, **_kwargs):
            seen.append(point["id"])
            return {"disk_key": "disk-1", "status": "ok", "message": "Verified"}

        with patch.object(chain_verify, "_verify_disk_artifact", side_effect=verify):
            report = engine_chain_verify.verify_backup_chain(BACKUPS["full-a"]["chain_id"], point_ids={"inc-b3"})

        self.assertEqual((seen, report["checked_restore_points"]), (["inc-b3"], 1))


class DamagedChainRunTests(_Catalog):
    def test_the_next_run_after_damage_is_an_active_full(self) -> None:
        self.chain()
        job = job_records.normalize_job_record(JOBS["job-1"])
        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False), ("Incremental", "StandardIncremental"))

        self.mark({"inc-b2": "corrupt"})

        self.assertEqual(point_records.damaged_chain_points("job-1", "vm-1", "repo-1"), ["inc-b2"])
        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False), ("ActiveFull", "DamagedChain"))

    def test_a_chain_damaged_from_its_only_full_is_repaired_as_damaged_chain_not_a_first_run(self) -> None:
        self.store(_point("full-a", parent=None, day=1), _point("inc-a1", parent="full-a", day=2))
        job = job_records.normalize_job_record(JOBS["job-1"])
        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False), ("Incremental", "StandardIncremental"))

        self.mark({"full-a": "corrupt"})

        self.assertEqual(self.statuses(), {"full-a": "corrupt", "inc-a1": "corrupt"})
        for scheduled in (None, "Incremental", "SyntheticFull", "ActiveFull"):
            with self.subTest(scheduled=scheduled):
                self.assertEqual(
                    job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False, scheduled_type=scheduled),
                    ("ActiveFull", "DamagedChain"),
                )
        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=True), ("ActiveFull", "ForceFull"))

    def test_a_job_without_points_and_a_repaired_chain_are_not_taken_for_damage(self) -> None:
        job = job_records.normalize_job_record(JOBS["job-1"])
        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False), ("ActiveFull", "FirstRun"))

        self.store(_point("full-a", parent=None, day=1), _point("inc-a1", parent="full-a", day=2))
        self.mark({"full-a": "corrupt"})
        self.store(_point("full-b", parent=None, day=3))

        self.assertEqual(job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False), ("Incremental", "StandardIncremental"))

    def test_a_session_queued_as_a_first_run_starts_as_damaged_chain_with_the_warning(self) -> None:
        self.store(_point("full-a", parent=None, day=1), _point("inc-a1", parent="full-a", day=2))
        self.mark({"full-a": "corrupt"})
        task = {
            "id": "task-1",
            "task_type": "backup",
            "job_id": "job-1",
            "resource_external_id": "vm-1",
            "parameters": {"resolved_backup_type": "ActiveFull", "resolved_backup_reason": "FirstRun"},
            "logs": [],
        }
        TASKS["task-1"] = task

        refreshed = job_start.refresh_queued_backup_decision(task)

        params = refreshed["parameters"]
        self.assertEqual((params["resolved_backup_type"], params["resolved_backup_reason"]), ("ActiveFull", "DamagedChain"))
        self.assertEqual([(w["code"], w["restore_point_ids"]) for w in refreshed["warnings"]], [("damaged_chain", ["full-a"])])
        self.assertEqual(refreshed["result"]["resolved_backup_reason"], "DamagedChain")

    def test_a_forced_synthetic_full_on_a_damaged_chain_is_refused(self) -> None:
        self.chain()
        self.mark({"inc-b3": "corrupt"})
        job = job_records.normalize_job_record(JOBS["job-1"])

        with patch.object(repository_records, "repository_supports_synthetic", return_value=True), self.assertRaises(ApiError) as caught:
            job_start.resolve_job_execution(job, vm_id="vm-1", force_full=False, force_synthetic=True)

        self.assertIn("Run an active full instead", caught.exception.message)

    def test_a_damaged_older_segment_does_not_force_a_full(self) -> None:
        self.chain()
        self.mark({"inc-a1": "corrupt"})

        self.assertEqual(point_records.damaged_chain_points("job-1", "vm-1", "repo-1"), [])

    def test_a_queued_incremental_becomes_an_active_full_with_a_warning(self) -> None:
        self.chain()
        self.mark({"inc-b3": "corrupt"})
        task = {
            "id": "task-1",
            "task_type": "backup",
            "job_id": "job-1",
            "resource_external_id": "vm-1",
            "parameters": {"resolved_backup_type": "Incremental", "resolved_backup_reason": "StandardIncremental"},
            "logs": [],
        }
        TASKS["task-1"] = task

        refreshed = job_start.refresh_queued_backup_decision(task)

        params = refreshed["parameters"]
        self.assertEqual((params["resolved_backup_type"], params["resolved_backup_reason"], params["backup_mode_request"]), ("ActiveFull", "DamagedChain", "full"))
        self.assertEqual([w["code"] for w in refreshed["warnings"]], ["damaged_chain"])

    def test_a_copy_job_whose_own_chain_is_damaged_copies_a_full(self) -> None:
        self.chain()
        self.mark({"inc-b3": "corrupt"})
        job = {"id": "job-1", "repo_id": "repo-1"}
        source = [_point(f"src-{i}", parent=None if i == 1 else f"src-{i - 1}", day=10 + i, job_id="src-job") for i in (1, 2)]
        with patch.object(backup_copy, "_source_chain", return_value=source):
            plan = backup_copy.plan_copy(job, "vm-1")

        self.assertEqual((plan["kind"], plan["damaged"]), ("full", True))


class CorruptRetentionTests(_Catalog):
    def test_retention_deletes_expired_corrupt_points_like_any_other(self) -> None:
        self.chain()
        self.store(_point("full-c", parent=None, day=28))
        for point_id in ("full-c",):
            BACKUPS[point_id]["created_at"] = datetime.now(timezone.utc).isoformat()
        self.mark({"inc-a1": "corrupt"})
        JOBS["job-1"].update({"retention_days": 7, "retention_min_fulls": 0, "gfs": {}})

        with patch.object(point_storage, "_delete_backup_artifacts_from_point", return_value=True), patch.object(
            services.clock_guard, "retention_block", return_value=None
        ):
            chain_retention.run_job_retention("job-1")

        self.assertEqual(sorted(BACKUPS), ["full-c"])


class VerifyNotificationTests(unittest.TestCase):
    def test_a_failed_verify_sends_the_event_naming_the_damage(self) -> None:
        report = {
            "id": "chain-1",
            "result": "invalid",
            "checked_artifacts": 4,
            "checked_restore_points": 4,
            "errors": [{"point_id": "inc-2", "damaged": True, "message": "Error: data range 0 is corrupt"}],
            "corrupt": {"corrupt_now": ["inc-2", "inc-3"]},
        }
        task = {"id": "s-1", "parameters": {"vm_name": "VM-1", "job_name": "Nightly", "repository_name": "Repo", "backup_id": "chain-1"}}
        with patch.object(notification_detectors, "notify") as notify:
            notification_detectors.verify_finished(task, report)

        event, subject, body = notify.call_args.args
        self.assertEqual((event, subject), ("backup.verify_failed", "Backup verification of VM-1 found damaged data"))
        self.assertIn("2 restore point(s) of the chain are marked corrupt", body)
        self.assertIn("Job:           Nightly", body)

    def test_a_passing_or_stopped_verify_sends_nothing(self) -> None:
        with patch.object(notification_detectors, "notify") as notify:
            notification_detectors.verify_finished({"id": "s"}, {"result": "valid"})
            notification_detectors.verify_finished({"id": "s"}, {"result": "invalid", "canceled": True})
        notify.assert_not_called()

    def test_a_repo_verify_that_found_damage_sends_the_event(self) -> None:
        health = {"status": "failed", "message": "1 of 3 failed", "errors": [{"point_id": "p", "damaged": True}], "corrupt": {"corrupt_now": ["p"]}}
        with patch.object(notification_detectors, "notify") as notify:
            notification_detectors.repository_verify_failed({"id": "r", "name": "Repo"}, health)
            notification_detectors.repository_verify_failed({"id": "r", "name": "Repo"}, {"status": "ok"})
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(notify.call_args.args[1], "Repo verify of Repo found damaged data")


    def test_a_manifest_no_restore_could_use_sends_the_event_from_both_verifies(self) -> None:
        error = {"point_id": "p", "disk_key": None, "manifest": True, "message": "The manifest of restore point p cannot be read"}
        manifests = {"name": "manifests", "status": "failed", "message": "The manifest of restore point p cannot be read"}
        with patch.object(notification_detectors, "notify") as notify:
            notification_detectors.verify_finished({"id": "s", "parameters": {"vm_name": "VM-1"}}, {"result": "invalid", "errors": [error]})
            notification_detectors.repository_verify_failed({"id": "r", "name": "Repo"}, {"status": "ok", "message": "Verified", "manifest_check": manifests})
            notification_detectors.repository_verify_failed({"id": "r", "name": "Repo"}, {"status": "ok", "manifest_check": {**manifests, "status": "warning"}})

        self.assertEqual(
            [call.args[1] for call in notify.call_args_list],
            ["Backup verification of VM-1 found a manifest no restore could use", "Repo verify of Repo found a manifest no restore could use"],
        )
        self.assertIn("The manifest of restore point p cannot be read", notify.call_args_list[1].args[2])

class VerifyScheduleSettingsTests(unittest.TestCase):
    def test_a_schedule_its_state_and_the_whole_chain_cycle_are_read(self) -> None:
        updates = job_records.verify_settings_from_request(
            {"verify_schedule": {"type": "daily", "time": "05:00"}, "verify_whole_chain_every": 3}
        )
        self.assertEqual((updates["verify_schedule"]["kind"], updates["verify_whole_chain_every"]), ("daily", 3))
        self.assertIsNotNone(updates["verify_next_run_at"])

        off = job_records.verify_settings_from_request({"verify_enabled": False}, {"verify_schedule": updates["verify_schedule"]})
        self.assertFalse(off["verify_schedule"]["enabled"])
        self.assertIsNone(off["verify_next_run_at"])
        self.assertIsNone(job_records.verify_settings_from_request({"verify_schedule": "none"}, updates)["verify_schedule"])
        self.assertIsNone(job_records.verify_settings_from_request({"verify_schedule": {"type": "daily", "time": "05:00"}}, job_enabled=False)["verify_next_run_at"])

    def test_bad_settings_are_refused(self) -> None:
        for payload in (
            {"verify_whole_chain_every": 0},
            {"verify_whole_chain_every": 101},
            {"verify_whole_chain_every": "2"},
            {"verify_enabled": True},
            {"verify_schedule": {"type": "weekly", "time": "05:00"}},
        ):
            with self.subTest(payload=payload), self.assertRaises(ApiError):
                job_records.verify_settings_from_request(payload)


class _ImmediateThread:
    def __init__(self, target, args=(), **_kwargs) -> None:
        self.target, self.args = target, args

    def start(self) -> None:
        self.target(*self.args)


class JobVerifyRunTests(_Catalog):
    def run_verify(self) -> list[tuple[str, object]]:
        calls: list[tuple[str, object]] = []

        def session(chain_id, task_id, **kwargs):
            calls.append((TASKS[task_id]["parameters"]["scope"], kwargs.get("point_ids")))
            return {"result": "valid"}

        with patch.object(chain_verify.threading, "Thread", _ImmediateThread), patch.object(chain_verify, "_run_verify_session", side_effect=session):
            engine_chain_verify.run_job_verify("job-1")
        return calls

    def test_every_nth_run_checks_whole_chains_and_the_others_the_newest_point(self) -> None:
        self.chain()
        JOBS["job-1"]["verify_whole_chain_every"] = 2

        runs = [self.run_verify() for _ in range(3)]

        newest = {"full-b", "inc-b1", "inc-b2", "inc-b3"}
        self.assertEqual(runs, [[("newest_points", newest)], [("whole_chains", None)], [("newest_points", newest)]])
        last = JOBS["job-1"]["last_verify"]
        self.assertEqual((last["run"], last["scope"], last["result"]), (3, "newest_points", "success"))
        sessions = [task for task in TASKS.values() if task["task_type"] == "verify"]
        self.assertEqual({(task["job_id"], task["trigger"]) for task in sessions}, {("job-1", "schedule")})
        self.assertFalse(engine_chain_verify.job_verify_running("job-1"))

    def test_a_newest_point_run_finds_damage_in_the_full_it_builds_on_and_leaves_older_chains_unread(self) -> None:
        self.chain()
        read: list[str] = []

        def verify(point, disk, **_kwargs):
            read.append(point["id"])
            if point["id"] == "full-b":
                return {"disk_key": "disk-1", "status": "corrupt", "message": "is CORRUPT", "corrupt_ranges": 1, "data_ranges": 4}
            return {"disk_key": "disk-1", "status": "ok", "message": "Verified"}

        with patch.object(chain_verify, "threading", SimpleNamespace(**{**vars(threading), "Thread": _ImmediateThread})), patch.object(chain_verify, "_verify_disk_artifact", side_effect=verify):
            engine_chain_verify.run_job_verify("job-1")

        self.assertEqual(sorted(read), ["full-b", "inc-b1", "inc-b2", "inc-b3"])
        self.assertEqual(JOBS["job-1"]["last_verify"]["result"], "failed")
        self.assertEqual(
            self.statuses(),
            {"full-a": "available", "inc-a1": "available", "full-b": "corrupt", "inc-b1": "corrupt", "inc-b2": "corrupt", "inc-b3": "corrupt"},
        )
        log = [entry["message"] for task in TASKS.values() if task["task_type"] == "verify" for entry in task["logs"]]
        self.assertTrue(any("the newest restore point (inc-b3) and the points it builds on" in message for message in log))

    def test_the_newest_restore_path_is_the_newest_point_back_to_its_full(self) -> None:
        self.chain()
        points = point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]]

        self.assertEqual(engine_chain_verify.newest_restore_path(points), {"full-b", "inc-b1", "inc-b2", "inc-b3"})
        self.assertEqual(engine_chain_verify.newest_restore_path(points[:3]), {"full-b"})
        self.assertEqual(engine_chain_verify.newest_restore_path([]), set())

    def test_points_without_recorded_parents_fall_back_to_everything_since_the_last_full(self) -> None:
        self.chain()
        points = [dict(point, parent_point_id=None) for point in point_records.grouped_backup_points()[BACKUPS["full-a"]["chain_id"]]]

        self.assertEqual(engine_chain_verify.newest_restore_path(points), {"full-b", "inc-b1", "inc-b2", "inc-b3"})

    def test_a_job_already_verifying_is_not_started_again(self) -> None:
        self.chain()
        engine_chain_verify._VERIFY_RUNS.add("job-1")
        self.addCleanup(engine_chain_verify._VERIFY_RUNS.discard, "job-1")

        self.assertIsNone(engine_chain_verify.run_job_verify("job-1"))


class VerifyDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        JOBS.clear()
        TASKS.clear()
        self.addCleanup(JOBS.clear)
        self.addCleanup(TASKS.clear)
        self.scheduler = JobScheduler(poll_interval_seconds=0.1)
        self.now = datetime.now(timezone.utc)

    def job(self, due_in: timedelta) -> dict:
        schedule = job_records.verify_settings_from_request({"verify_schedule": {"type": "daily", "time": "05:00"}})["verify_schedule"]
        JOBS["job-1"] = {"id": "job-1", "name": "Nightly", "job_type": "backup", "verify_schedule": schedule, "verify_next_run_at": (self.now + due_in).isoformat()}
        return JOBS["job-1"]

    def test_a_due_verify_starts_and_moves_its_next_run(self) -> None:
        job = self.job(timedelta(minutes=-1))
        with patch("python.srv.services.engine.chain_verify.run_job_verify", return_value={"run": 1, "scope": "newest_points"}) as start:
            self.scheduler._dispatch_due_verify(job, job_records.normalize_job_record(job), self.now)

        start.assert_called_once_with("job-1", trigger="schedule")
        self.assertGreater(datetime.fromisoformat(JOBS["job-1"]["verify_next_run_at"]), self.now)

    def test_a_verify_that_is_not_due_or_switched_off_waits(self) -> None:
        job = self.job(timedelta(minutes=5))
        with patch("python.srv.services.engine.chain_verify.run_job_verify") as start:
            self.scheduler._dispatch_due_verify(job, job_records.normalize_job_record(job), self.now)
            job = self.job(timedelta(minutes=-1))
            job["verify_schedule"] = dict(job["verify_schedule"], enabled=False)
            self.scheduler._dispatch_due_verify(job, job_records.normalize_job_record(job), self.now)
        start.assert_not_called()

    def test_a_job_that_is_verifying_starts_no_backup(self) -> None:
        self.job(timedelta(minutes=-1))
        with patch.object(JobScheduler, "_is_supported_backup_job", return_value=True), patch(
            "python.srv.services.engine.chain_verify.job_verify_running", return_value=True
        ), patch.object(JobScheduler, "_due_slots") as due:
            self.scheduler._dispatch_due_jobs()
        due.assert_not_called()


if __name__ == "__main__":
    unittest.main()
