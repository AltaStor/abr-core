# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import pathlib
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import StorageToolError, retention_till_text
from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.core.task_executor import TaskStopRequested
from python.srv.services import session_manifests, synthetic_full
from python.srv.services.engine import chain_verify, session_records
from python.srv.services.synthetic_full import (
    SyntheticFullError,
    SyntheticFullValidationError,
    build_disk_merges,
    is_synthetic_full_task,
    validate_chain,
)
from python.tests.srv.s3_keys import S3_KEYS

REPO_ID = "repo-1"
JOB_ID = "job-1"
VM_ID = "vm-1"


def _disk(
    task_id: str,
    name: str = "01-disk.vmdk",
    disk_key: str = "2000",
    change_id: str | None = None,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "index": 0,
        "disk_key": disk_key,
        "disk_label": "Hard disk 1",
        "abr_path": f"lab/web01/{task_id}",
        "abr_backup_name": name,
        "source_disk_type_code": 5,
        "source_disk_type_name": "thin",
    }
    if change_id is not None:
        entry["change_id"] = change_id
    return entry


def _point(point_id: str, execution_type: str, created_at: str, disks: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": point_id,
        "job_id": JOB_ID,
        "vm_id": VM_ID,
        "vm_name": "web01",
        "repository_id": REPO_ID,
        "status": "success",
        "execution_type": execution_type,
        "created_at": created_at,
        "artifact": {"disks": disks},
    }


def _chain() -> list[dict[str, object]]:
    return [
        _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_disk("task-a")]),
        _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_disk("task-b")]),
        _point("p3", "Incremental", "2026-01-03T00:00:00Z", [_disk("task-c")]),
    ]


def _pve(task_id: str, drive: str, store_mode: str) -> dict[str, object]:
    return {
        "index": int(drive[-1]),
        "disk_label": drive,
        "drive": drive,
        "abr_path": f"lab/web01/{task_id}",
        "abr_backup_name": drive,
        "store_mode": store_mode,
        "change_id": f"{drive}/{task_id}",
    }


def _added_disk_chain() -> list[dict[str, object]]:
    return [
        _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_pve("task-a", "scsi0", "full"), _pve("task-a", "scsi1", "full")]),
        _point("p2", "Incremental", "2026-01-02T00:00:00Z",
               [_pve("task-b", "scsi0", "incremental"), _pve("task-b", "scsi2", "full"), _pve("task-b", "scsi1", "incremental")]),
        _point("p3", "Incremental", "2026-01-03T00:00:00Z",
               [_pve("task-c", "scsi0", "incremental"), _pve("task-c", "scsi1", "incremental"), _pve("task-c", "scsi2", "incremental")]),
    ]


def _removed_disk_chain() -> list[dict[str, object]]:
    return [
        _point("p1", "ActiveFull", "2026-01-01T00:00:00Z",
               [_pve("task-a", "scsi0", "full"), _pve("task-a", "scsi1", "full"), _pve("task-a", "scsi2", "full")]),
        _point("p2", "Incremental", "2026-01-02T00:00:00Z",
               [_pve("task-b", "scsi0", "incremental"), _pve("task-b", "scsi1", "incremental"), _pve("task-b", "scsi2", "incremental")]),
        _point("p3", "Incremental", "2026-01-03T00:00:00Z", [_pve("task-c", "scsi0", "incremental"), _pve("task-c", "scsi1", "incremental")]),
    ]


class SyntheticFullDetectionTests(unittest.TestCase):
    def test_task_is_recognised_by_flag_or_resolved_type(self) -> None:
        self.assertTrue(is_synthetic_full_task({"parameters": {"synthetic_full": True}}))
        self.assertTrue(is_synthetic_full_task({"parameters": {"resolved_backup_type": "SyntheticFull"}}))
        self.assertFalse(is_synthetic_full_task({"parameters": {"resolved_backup_type": "ActiveFull"}}))
        self.assertFalse(is_synthetic_full_task({}))


class SyntheticFullValidationTests(unittest.TestCase):
    def test_valid_chain_passes(self) -> None:
        validate_chain(_chain())

    def test_empty_chain_is_rejected(self) -> None:
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain([])
        self.assertIn("run a full backup first", str(error.exception))

    def test_chain_not_starting_with_a_full_is_rejected(self) -> None:
        chain = _chain()
        chain[0]["execution_type"] = "Incremental"
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain(chain)
        self.assertIn("start with a full backup", str(error.exception))

    def test_full_in_the_middle_is_rejected(self) -> None:
        chain = _chain()
        chain[2]["execution_type"] = "ActiveFull"
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain(chain)
        self.assertIn("must be incremental", str(error.exception))

    def test_chain_without_incrementals_is_rejected(self) -> None:
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain(_chain()[:1])
        self.assertIn("no incrementals", str(error.exception))

    def test_a_disk_missing_from_a_point_it_chains_through_is_rejected_by_name(self) -> None:
        chain = _chain()
        chain[1]["artifact"]["disks"] = [_disk("task-b", name="09-other.vmdk")]
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain(chain)
        self.assertEqual(
            str(error.exception),
            "Disk Hard disk 1 of restore point p3 is missing from restore point p2 and no later backup of it holds the "
            "whole disk, so its chain cannot be merged; the next active full starts it again",
        )

    def test_a_disk_added_within_the_chain_starts_from_its_own_full(self) -> None:
        validate_chain(_added_disk_chain())

    def test_a_disk_removed_within_the_chain_is_left_out(self) -> None:
        validate_chain(_removed_disk_chain())

    def test_a_disk_added_without_a_backup_of_the_whole_disk_is_rejected(self) -> None:
        chain = _added_disk_chain()
        del chain[1]["artifact"]["disks"][1]["store_mode"]
        with self.assertRaisesRegex(SyntheticFullValidationError, "Disk scsi2 of restore point p3 is missing from restore point p1"):
            validate_chain(chain)

    def test_a_disk_back_after_a_gap_needs_a_backup_of_the_whole_disk(self) -> None:
        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_pve("task-a", "scsi0", "full"), _pve("task-a", "scsi1", "full")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_pve("task-b", "scsi0", "incremental")]),
            _point("p3", "Incremental", "2026-01-03T00:00:00Z", [_pve("task-c", "scsi0", "incremental"), _pve("task-c", "scsi1", "incremental")]),
        ]
        with self.assertRaisesRegex(SyntheticFullValidationError, "Disk scsi1 of restore point p3 is missing from restore point p2"):
            validate_chain(chain)

        chain[2]["artifact"]["disks"][1]["store_mode"] = "full"
        validate_chain(chain)

    def test_another_disk_that_took_a_removed_disks_name_is_not_merged_onto_its_full(self) -> None:
        def disk(task_id: str, index: int, uuid: str, mode: str) -> dict[str, object]:
            return {**_pve(task_id, f"scsi{index}", mode), "abr_backup_name": f"0{index}-web.vmdk", "uuid": uuid}

        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z",
                   [disk("task-a", 1, "uuid-1", "full"), disk("task-a", 2, "uuid-2", "full"), disk("task-a", 3, "uuid-3", "full")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z",
                   [disk("task-b", 1, "uuid-1", "incremental"), disk("task-b", 2, "uuid-3", "incremental")]),
        ]
        with self.assertRaisesRegex(SyntheticFullValidationError, "is another disk than the one restore point p1 holds"):
            validate_chain(chain)

        chain[1]["artifact"]["disks"][1]["store_mode"] = "full"
        validate_chain(chain)

    def test_placeholder_uuids_do_not_tell_disks_apart(self) -> None:
        chain = _added_disk_chain()
        chain[0]["artifact"]["disks"][0]["uuid"] = "n/a"
        chain[2]["artifact"]["disks"][0]["uuid"] = "uuid-0"
        validate_chain(chain)

    def test_disks_told_apart_only_by_position_still_need_the_same_disks(self) -> None:
        chain = _chain()
        for point in chain:
            for disk in point["artifact"]["disks"]:
                disk["abr_backup_name"] = ""
        chain[2]["artifact"]["disks"].append({**chain[2]["artifact"]["disks"][0], "index": 1, "store_mode": "full"})
        with self.assertRaisesRegex(SyntheticFullValidationError, "p3 describes different disks"):
            validate_chain(chain)

    def test_point_without_artifacts_is_rejected(self) -> None:
        chain = _chain()
        chain[1]["artifact"] = {"disks": []}
        with self.assertRaises(SyntheticFullValidationError) as error:
            validate_chain(chain)
        self.assertIn("no backup artifacts", str(error.exception))


class SourceStorageArgsTests(unittest.TestCase):
    def test_a_local_source_never_inherits_the_destination_path(self) -> None:
        from python.srv.core.storage_tool import disk_tool_source_storage_args

        args = disk_tool_source_storage_args({"type": "local", "path": "/srv/backups"}, abr_path="/srv/backups/web01")

        self.assertIn("--source-path", args)
        self.assertEqual(args[args.index("--source-path") + 1], "")

    def test_an_s3_source_keeps_its_own_path(self) -> None:
        from python.srv.core.storage_tool import disk_tool_source_storage_args

        repository = {"type": "s3", "s3": {"bucket": "b", **S3_KEYS, "prefix": "lab", "region": "us-east-1"}}
        args = disk_tool_source_storage_args(repository, abr_path="lab/web01")

        self.assertEqual(args[args.index("--source-path") + 1], "lab/web01")
        self.assertEqual(args.count("--source-path"), 1)


class SyntheticFullDiskMergeTests(unittest.TestCase):
    def test_names_are_qualified_against_the_common_source_path(self) -> None:
        merges = build_disk_merges(_chain())

        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]["source_path"], "lab/web01")
        self.assertEqual(
            merges[0]["source_names"],
            ["task-a/01-disk.vmdk", "task-b/01-disk.vmdk", "task-c/01-disk.vmdk"],
        )

    def test_each_disk_gets_its_own_chain(self) -> None:
        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z",
                   [_disk("task-a", "01-disk.vmdk", "2000"), _disk("task-a", "02-disk.vmdk", "2001")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z",
                   [_disk("task-b", "01-disk.vmdk", "2000"), _disk("task-b", "02-disk.vmdk", "2001")]),
        ]

        merges = {merge["identity"]: merge for merge in build_disk_merges(chain)}

        self.assertEqual(len(merges), 2)
        self.assertEqual(
            merges["abr_backup_name:01-disk.vmdk"]["source_names"], ["task-a/01-disk.vmdk", "task-b/01-disk.vmdk"]
        )
        self.assertEqual(
            merges["abr_backup_name:02-disk.vmdk"]["source_names"], ["task-a/02-disk.vmdk", "task-b/02-disk.vmdk"]
        )

    def test_a_disk_backed_up_in_full_within_an_incremental_starts_its_chain_there(self) -> None:
        def disks(task_id: str, tpm_mode: str, data_mode: str) -> list[dict[str, object]]:
            data = {**_disk(task_id, "scsi0", "2000"), "store_mode": data_mode}
            tpm = {**_disk(task_id, "tpmstate0", "2001"), "store_mode": tpm_mode}
            return [data, tpm]

        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", disks("task-a", "full", "full")),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", disks("task-b", "full", "incremental")),
            _point("p3", "Incremental", "2026-01-03T00:00:00Z", disks("task-c", "full", "full-new-disk")),
        ]

        merges = {merge["identity"]: merge for merge in build_disk_merges(chain)}

        self.assertEqual(merges["abr_backup_name:tpmstate0"]["source_names"], ["tpmstate0"])
        self.assertEqual(merges["abr_backup_name:tpmstate0"]["source_path"], "lab/web01/task-c")
        self.assertEqual(merges["abr_backup_name:scsi0"]["source_names"], ["scsi0"])
        self.assertTrue(merges["abr_backup_name:scsi0"]["starts_full"])

    def test_entries_without_a_store_mode_continue_the_chain_as_before(self) -> None:
        merges = build_disk_merges(_chain())

        self.assertEqual(len(merges[0]["source_names"]), 3)
        self.assertFalse(merges[0]["starts_full"])

    def test_a_full_without_a_cbt_disk_key_still_pairs_with_its_incremental(self) -> None:
        full_disk = {**_disk("task-a"), "disk_key": None}
        incremental_disk = {**_disk("task-b"), "disk_key": "2000"}
        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [full_disk]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [incremental_disk]),
        ]

        validate_chain(chain)
        merges = build_disk_merges(chain)

        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]["source_names"], ["task-a/01-disk.vmdk", "task-b/01-disk.vmdk"])

    def test_local_repository_paths_keep_their_absolute_root(self) -> None:
        chain = [
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [{**_disk("task-a"), "abr_path": "/srv/backups/web01/task-a"}]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [{**_disk("task-b"), "abr_path": "/srv/backups/web01/task-b"}]),
        ]

        merges = build_disk_merges(chain)

        self.assertEqual(merges[0]["source_path"], "/srv/backups/web01")
        self.assertEqual(merges[0]["source_names"], ["task-a/01-disk.vmdk", "task-b/01-disk.vmdk"])

    def test_missing_storage_location_is_rejected(self) -> None:
        chain = _chain()
        chain[1]["artifact"]["disks"][0]["abr_path"] = ""
        with self.assertRaises(SyntheticFullValidationError) as error:
            build_disk_merges(chain)
        self.assertIn("missing stored backup locations", str(error.exception))


class SyntheticFullRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("python.srv.services.session_manifests.INDEX_READ_PAUSE_SECONDS", 0))
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
        self._root = tempfile.mkdtemp(prefix="abr-synthetic-test-")
        self.addCleanup(shutil.rmtree, self._root, ignore_errors=True)
        self._manifest_patch = patch(
            "python.srv.services.synthetic_full._source_manifest",
            return_value={"format_version": 1, "vm_config": {"firmware": "efi"}, "parent_point_id": "p2"},
        )
        self._manifest_patch.start()
        self.addCleanup(self._manifest_patch.stop)
        self._tool_patch = patch("python.srv.services.session_manifests.save_metadata")
        self.save_metadata = self._tool_patch.start()
        self.addCleanup(self._tool_patch.stop)
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": self._root}
        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID, "retention_days": 14}
        for point in _chain():
            BACKUPS[str(point["id"])] = point

    def tearDown(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    def _task(self) -> dict[str, object]:
        return {
            "id": "task-new",
            "job_id": JOB_ID,
            "task_type": "backup",
            "resource_type": "virtual_machine",
            "resource_external_id": VM_ID,
            "status": "queued",
            "parameters": {"repository_id": REPO_ID, "synthetic_full": True,
                           "resolved_backup_type": "SyntheticFull"},
        }

    def test_a_merge_waiting_on_an_increment_refuses_when_it_did_not_complete(self) -> None:
        from python.srv.core.mongo_db_wrapper import TASKS

        task = self._task()
        task["parameters"]["requires_task_id"] = "task-increment"
        self.addCleanup(TASKS.pop, "task-increment", None)

        for status in ("failed", "stopped", "running"):
            TASKS["task-increment"] = {"id": "task-increment", "status": status}
            with self.assertRaises(synthetic_full.SyntheticFullValidationError) as ctx:
                synthetic_full.run_synthetic_full(task)
            self.assertIn(status, str(ctx.exception))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_chain_holding_another_backups_files_is_not_merged(self, copy_mock) -> None:
        from python.srv.services import session_manifests

        found = "The backup files of disk Hard disk 1 are not the ones restore point p2 wrote"
        with (
            patch.object(session_manifests, "foreign_chain_files", return_value=[found]) as check,
            self.assertRaises(synthetic_full.SyntheticFullValidationError) as ctx,
        ):
            synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(str(ctx.exception), f"The chain cannot be merged: {found}")
        self.assertEqual([point["id"] for point in check.call_args.args[0]], [point["id"] for point in _chain()])
        copy_mock.assert_not_called()

    def test_a_merge_waiting_on_a_vanished_increment_refuses(self) -> None:
        from python.srv.core.mongo_db_wrapper import TASKS

        TASKS.pop("task-increment", None)
        task = self._task()
        task["parameters"]["requires_task_id"] = "task-increment"

        with self.assertRaises(synthetic_full.SyntheticFullValidationError):
            synthetic_full.run_synthetic_full(task)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_runs_once_its_increment_has_completed(self, copy_mock) -> None:
        from python.srv.core.mongo_db_wrapper import TASKS

        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        TASKS["task-increment"] = {"id": "task-increment", "status": "completed"}
        self.addCleanup(TASKS.pop, "task-increment", None)
        task = self._task()
        task["parameters"]["requires_task_id"] = "task-increment"

        result = synthetic_full.run_synthetic_full(task)

        self.assertTrue(result["synthetic_full"])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_disk_name_is_recorded_before_the_merge_writes_it(self, copy_mock) -> None:
        updates: list[dict[str, object]] = []
        recorded: list[list[str]] = []
        copy_mock.side_effect = lambda **kwargs: (
            recorded.append(next((update["written_backup_names"] for update in reversed(updates) if "written_backup_names" in update), []))
            or {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        )

        synthetic_full.run_synthetic_full(self._task(), progress_callback=updates.append)

        self.assertEqual(recorded, [["01-disk.vmdk"]])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_merge_produces_a_synthetic_full_result(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        updates: list[dict[str, object]] = []

        result = synthetic_full.run_synthetic_full(self._task(), progress_callback=updates.append)

        self.assertEqual(result["resolved_backup_type"], "SyntheticFull")
        self.assertTrue(result["synthetic_full"])
        self.assertEqual(result["merged_from"], 3)
        self.assertEqual(result["merged_restore_point_ids"], ["p1", "p2", "p3"])
        self.assertEqual(result["disk_count"], 1)
        self.assertEqual(result["disks"][0]["abr_backup_name"], "01-disk.vmdk")
        self.assertEqual(result["disks"][0]["source_disk_type_code"], 5)
        self.assertEqual(result["disks"][0]["disk_label"], "Hard disk 1")
        self.assertEqual(result["worker_mode"], "synthetic-full")
        self.assertEqual(updates[-1]["progress"], 100)
        manifest = session_manifests.stored_manifest(result["point_id"])
        self.assertEqual(manifest["resolved_backup_type"], "SyntheticFull")
        self.assertFalse(manifest["incremental"])
        self.assertEqual(manifest["merged_restore_point_ids"], ["p1", "p2", "p3"])
        self.assertEqual(manifest["vm_config"], {"firmware": "efi"})
        self.assertIsNone(manifest["parent_point_id"])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_keeps_the_consistency_of_the_newest_point_it_merges(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        newest = {"format_version": 1, "vm_config": {}, "consistency": "crash_consistent", "consistency_reason": "tools_not_running"}

        with patch("python.srv.services.synthetic_full._source_manifest", return_value=newest):
            result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(result["consistency"], "crash_consistent")
        self.assertEqual(result["consistency_reason"], "tools_not_running")
        manifest = session_manifests.stored_manifest(result["point_id"])
        self.assertEqual(manifest["consistency"], "crash_consistent")

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_is_flushed_to_stable_storage_before_it_is_reported(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}

        with patch("python.srv.services.synthetic_full.make_durable") as flushed:
            result = synthetic_full.run_synthetic_full(self._task())

        flushed.assert_called_once()
        self.assertEqual(Path(flushed.call_args.args[0]), Path(result["backup_root"]))

    @patch("python.srv.services.synthetic_full._discard_partial_merge")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_that_cannot_be_flushed_is_discarded(self, copy_mock, discard_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}

        with patch("python.srv.services.synthetic_full.make_durable", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(synthetic_full.SyntheticFullError) as ctx:
                synthetic_full.run_synthetic_full(self._task())

        self.assertIn("could not be flushed to stable storage", str(ctx.exception))
        discard_mock.assert_called_once()

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_local_merge_falls_back_to_the_written_size(self, copy_mock) -> None:
        def _write(**kwargs: object) -> dict[str, object]:
            destination = Path(str(kwargs["destination_abr_path"]))
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "01-disk.vmdk.abrd").write_bytes(b"x" * 4096)
            return {"raw_data_size": 0, "stored_data_size": 0, "merged_from": 3}

        copy_mock.side_effect = _write

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertGreaterEqual(result["transferred_bytes"], 4096)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_target_repository_receives_the_merge_while_the_chain_is_read_from_its_own(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        target = tempfile.mkdtemp(prefix="abr-synthetic-target-")
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        REPOSITORIES["repo-2"] = {"id": "repo-2", "name": "Archive", "type": "local", "path": target}
        task = self._task()
        task["parameters"]["repository_id"] = "repo-2"
        task["parameters"]["source_repository_id"] = REPO_ID

        result = synthetic_full.run_synthetic_full(task)

        kwargs = copy_mock.call_args.kwargs
        self.assertEqual(kwargs["source_repository"]["id"], REPO_ID)
        self.assertEqual(kwargs["destination_repository"]["id"], "repo-2")
        self.assertEqual(result["repository_id"], "repo-2")
        self.assertEqual(result["source_repository_id"], REPO_ID)
        self.assertTrue(result["backup_root"].startswith(target))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_flagged_jobs_merge_is_written_under_its_job_and_vm(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        JOBS[JOB_ID]["storage_layout"] = "by_id"

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(
            pathlib.Path(result["backup_root"]).parent,
            pathlib.Path(self._root).resolve() / JOB_ID / VM_ID,
        )
        self.assertEqual(result["storage_layout"], "by_id")

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_an_unflagged_jobs_merge_starts_its_chain_by_id_while_reading_the_old_folder(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        updates: list[dict[str, object]] = []

        result = synthetic_full.run_synthetic_full(self._task(), progress_callback=updates.append)

        self.assertEqual(result["storage_layout"], "by_id")
        self.assertEqual(
            pathlib.Path(result["backup_root"]).parent,
            pathlib.Path(self._root).resolve() / JOB_ID / VM_ID,
        )
        self.assertEqual(copy_mock.call_args.kwargs["source_abr_path"], "lab/web01")
        self.assertEqual(updates[0]["backup_root"], result["backup_root"])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_renamed_vms_merge_is_not_written_under_its_new_name(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        for point in BACKUPS.values():
            point["vm_name"] = "web01-renamed"

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(pathlib.Path(result["backup_root"]).parent.name, VM_ID)
        self.assertFalse((pathlib.Path(self._root) / "web01-renamed").exists())

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_chain_is_read_from_its_own_location(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}

        synthetic_full.run_synthetic_full(self._task())

        kwargs = copy_mock.call_args.kwargs
        self.assertEqual(kwargs["source_abr_path"], "lab/web01")
        self.assertEqual(kwargs["source_names"], ["task-a/01-disk.vmdk", "task-b/01-disk.vmdk", "task-c/01-disk.vmdk"])
        self.assertNotEqual(kwargs["destination_abr_path"], kwargs["source_abr_path"])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_invalid_chain_is_rejected_before_anything_is_written(self, copy_mock) -> None:
        BACKUPS["p3"]["artifact"]["disks"] = [_disk("task-c", name="09-other.vmdk")]

        with self.assertRaises(SyntheticFullValidationError):
            synthetic_full.run_synthetic_full(self._task())

        copy_mock.assert_not_called()

    def _lone_full(self, job_type: str, reason: str) -> dict[str, object]:
        BACKUPS.pop("p2")
        BACKUPS.pop("p3")
        JOBS[JOB_ID]["job_type"] = job_type
        task = self._task()
        task["parameters"]["resolved_backup_reason"] = reason
        return task

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_copy_jobs_merge_of_a_lone_full_has_nothing_to_do(self, copy_mock) -> None:
        for reason in ("SyntheticFullSchedule", "SyntheticFullWindow", "ForceSynthetic"):
            with self.subTest(reason=reason):
                self.setUp()
                result = synthetic_full.run_synthetic_full(self._lone_full("backup-copy", reason))

                self.assertTrue(result["nothing_copied"])
                self.assertEqual(
                    result["message"],
                    "Nothing to merge for web01: its newest restore point in Local is already a full backup",
                )
        copy_mock.assert_not_called()

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_backup_jobs_synthetic_full_asked_for_by_hand_still_refuses_a_lone_full(self, copy_mock) -> None:
        with self.assertRaises(SyntheticFullValidationError) as ctx:
            synthetic_full.run_synthetic_full(self._lone_full("backup", "ForceSynthetic"))

        self.assertIn("only a full backup with no incrementals", str(ctx.exception))
        copy_mock.assert_not_called()

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_copy_jobs_chain_with_increments_is_still_merged_by_hand(self, copy_mock) -> None:
        JOBS[JOB_ID]["job_type"] = "backup-copy"
        task = self._task()
        task["parameters"]["resolved_backup_reason"] = "ForceSynthetic"

        self.assertFalse(synthetic_full._nothing_to_merge(JOBS[JOB_ID], task["parameters"], synthetic_full.resolve_source_chain(JOB_ID, task["resource_external_id"], None)))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_backup_jobs_scheduled_merge_of_a_lone_full_still_refuses(self, copy_mock) -> None:
        with self.assertRaises(SyntheticFullValidationError):
            synthetic_full.run_synthetic_full(self._lone_full("backup", "SyntheticFullSchedule"))

        copy_mock.assert_not_called()

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_copy_jobs_scheduled_merge_with_incrementals_still_merges(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        JOBS[JOB_ID]["job_type"] = "backup-copy"
        task = self._task()
        task["parameters"]["resolved_backup_reason"] = "SyntheticFullSchedule"

        result = synthetic_full.run_synthetic_full(task)

        self.assertNotIn("nothing_copied", result)
        self.assertEqual(result["merged_restore_point_ids"], ["p1", "p2", "p3"])

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_newer_full_starts_a_fresh_chain_to_merge(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 2}
        BACKUPS["p2"]["execution_type"] = "ActiveFull"

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(result["merged_restore_point_ids"], ["p2", "p3"])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_failure_part_way_through_discards_every_disk_it_had_started(self, copy_mock, remove_mock) -> None:
        for point_id in ("p1", "p2", "p3"):
            BACKUPS[point_id]["artifact"]["disks"] = [_disk("task-x", "01-disk.vmdk"), _disk("task-x", "02-disk.vmdk")]
        copy_mock.side_effect = [
            {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3},
            StorageToolError("disk full"),
        ]

        with self.assertRaises(SyntheticFullError):
            synthetic_full.run_synthetic_full(self._task())

        removed = [call.args[2] for call in remove_mock.call_args_list]
        self.assertEqual(removed, ["01-disk.vmdk", "02-disk.vmdk"])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_log_names_each_disk_it_merges_and_the_one_that_failed(self, copy_mock, _remove) -> None:
        for point_id, mode in (("p1", "full"), ("p2", "incremental"), ("p3", "incremental")):
            task_id = f"task-{point_id}"
            BACKUPS[point_id]["artifact"]["disks"] = [_pve(task_id, "scsi0", mode), _pve(task_id, "scsi1", mode)]
        copy_mock.side_effect = lambda **options: options["on_progress"](50, 0) or {
            "raw_data_size": 1, "stored_data_size": 1, "merged_from": 3
        }
        updates: list[dict[str, object]] = []

        synthetic_full.run_synthetic_full(self._task(), progress_callback=updates.append)

        merging = [str(update["message"]) for update in updates if str(update["message"]).startswith("Merging disk")]
        self.assertEqual(
            merging,
            ["Merging disk 1/2 (scsi0)", "Merging disk 1/2 (scsi0): 50%", "Merging disk 2/2 (scsi1)", "Merging disk 2/2 (scsi1): 50%"],
        )

        copy_mock.side_effect = [{"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}, StorageToolError("disk full")]
        with self.assertRaises(SyntheticFullError) as caught:
            synthetic_full.run_synthetic_full(self._task())
        self.assertEqual(str(caught.exception), "Merging disk 2/2 (scsi1) failed: disk full")

    def test_a_merged_disk_without_a_label_is_named_by_its_backup_name(self) -> None:
        self.assertEqual(synthetic_full.merged_disk(0, 2, {"abr_backup_name": "02-disk.vmdk"}), "disk 1/2 (02-disk.vmdk)")
        self.assertEqual(synthetic_full.merged_disk(1, 2, {}), "disk 2/2")

    def _available_chain(self) -> None:
        for point_id, parent in (("p1", None), ("p2", "p1"), ("p3", "p2")):
            BACKUPS[point_id]["status"] = "available"
            BACKUPS[point_id]["parent_point_id"] = parent

    def _damaged_artifact(self, point, disk, **_kwargs):
        if point["id"] == "p1":
            return {"disk_key": "2000", "status": "corrupt", "message": "CRC32C mismatch for restored chunk 0!", "corrupt_ranges": 1, "data_ranges": 4}
        return {"disk_key": "2000", "status": "ok", "message": "Verified"}

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_that_reads_damaged_data_marks_the_damaged_point_as_verify_does(self, copy_mock, _remove) -> None:
        self._available_chain()
        copy_mock.side_effect = StorageToolError("CRC32C mismatch for restored chunk 0!")

        with patch.object(chain_verify, "_verify_disk_artifact", side_effect=self._damaged_artifact), self.assertRaises(SyntheticFullError) as caught:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("CRC32C mismatch for restored chunk 0!", str(caught.exception))
        self.assertIn("damaged data in restore point(s) p1", str(caught.exception))
        self.assertIn("marked corrupt", str(caught.exception))
        self.assertEqual(BACKUPS["p1"]["status"], "corrupt")
        self.assertEqual((BACKUPS["p1"]["corruption"]["kind"], BACKUPS["p1"]["corruption"]["found_by"]), ("damaged", "synthetic full"))
        self.assertEqual(BACKUPS["p1"]["corruption"]["session_id"], "task-new")
        self.assertEqual([BACKUPS[point_id]["corruption"]["kind"] for point_id in ("p2", "p3")], ["dependent", "dependent"])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_failure_that_is_not_damaged_data_verifies_nothing(self, copy_mock, _remove) -> None:
        self._available_chain()
        copy_mock.side_effect = StorageToolError("connection reset by peer")

        with patch.object(chain_verify, "_verify_disk_artifact") as verify, self.assertRaises(SyntheticFullError) as caught:
            synthetic_full.run_synthetic_full(self._task())

        verify.assert_not_called()
        self.assertIn("connection reset by peer", str(caught.exception))
        self.assertNotEqual(BACKUPS["p1"]["status"], "corrupt")

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_damaged_data_the_verify_does_not_find_again_marks_nothing_and_says_so(self, copy_mock, _remove) -> None:
        self._available_chain()
        copy_mock.side_effect = StorageToolError("backup is corrupt: chunk 3")
        intact = {"disk_key": "2000", "status": "ok", "message": "Verified"}

        with patch.object(chain_verify, "_verify_disk_artifact", return_value=intact), self.assertRaises(SyntheticFullError) as caught:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("found no damaged restore point", str(caught.exception))
        self.assertTrue(all(BACKUPS[point_id]["status"] != "corrupt" for point_id in ("p1", "p2", "p3")))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_share_that_is_not_mounted_refuses_the_merge_before_anything_is_written(self, copy_mock) -> None:
        with patch.object(synthetic_full, "unmounted_share_message", return_value="The share is not mounted"), self.assertRaises(
            SyntheticFullValidationError
        ) as caught:
            synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(str(caught.exception), "The share is not mounted")
        copy_mock.assert_not_called()

    def _merge_into_files(self, copy_mock, remove_mock) -> None:
        def _write(**kwargs: object) -> dict[str, object]:
            destination = Path(str(kwargs["destination_abr_path"]))
            destination.mkdir(parents=True, exist_ok=True)
            (destination / f"{kwargs['backup_name']}.abrd").write_bytes(b"x" * 4096)
            (destination / f"{kwargs['backup_name']}.abri").write_bytes(b"")
            return {"raw_data_size": 4096, "stored_data_size": 4096, "merged_from": 3}

        def _remove(repository, abr_path, backup_name, **kwargs) -> None:
            for stored in Path(str(abr_path)).glob(f"{backup_name}.*"):
                stored.unlink()

        copy_mock.side_effect = _write
        remove_mock.side_effect = _remove

    def _left_in_the_repository(self) -> list[str]:
        return sorted(str(path.relative_to(self._root)) for path in Path(self._root).rglob("*"))

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_manifest_the_repository_does_not_take_keeps_the_merge_with_its_manifest_pending(self, copy_mock, remove_mock) -> None:
        self._merge_into_files(copy_mock, remove_mock)
        refused = StorageToolError("Failed to write metadata: No space left on device")

        updates: list[dict] = []
        with patch("python.srv.services.session_manifests.save_metadata", side_effect=refused) as save:
            result = synthetic_full.run_synthetic_full(self._task(), progress_callback=updates.append)

        self.assertEqual(save.call_count, 3)
        self.assertTrue(result["manifest_pending"])
        warnings = [update["warning"] for update in updates if isinstance(update.get("warning"), dict)]
        self.assertEqual([warning["code"] for warning in warnings], ["manifest_pending"])
        self.assertIn("No space left", warnings[0]["message"])
        self.assertIn("No space left", result["manifest_error"])
        remove_mock.assert_not_called()
        self.assertEqual(session_manifests.stored_manifest(result["point_id"])["point_id"], result["point_id"])
        self.assertNotIn("manifest", " ".join(self._left_in_the_repository()))

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_an_unexpected_error_after_the_merge_discards_it(self, copy_mock, remove_mock) -> None:
        self._merge_into_files(copy_mock, remove_mock)

        with patch("python.srv.services.synthetic_full._source_manifest", side_effect=RuntimeError("catalog gone")):
            with self.assertRaises(RuntimeError):
                synthetic_full.run_synthetic_full(self._task())

        self.assertEqual([call.args[2] for call in remove_mock.call_args_list], ["01-disk.vmdk"])
        self.assertEqual(self._left_in_the_repository(), [])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_that_cannot_be_flushed_removes_its_manifest_from_the_tool_storage_too(self, copy_mock, remove_mock) -> None:
        self._merge_into_files(copy_mock, remove_mock)

        with patch("python.srv.services.synthetic_full.make_durable", side_effect=OSError(errno.EIO, "Input/output error")):
            with self.assertRaises(SyntheticFullError):
                synthetic_full.run_synthetic_full(self._task())

        self.assertEqual([call.args[2] for call in remove_mock.call_args_list], ["01-disk.vmdk", "manifest"])
        self.assertEqual(self._left_in_the_repository(), [])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_the_share_could_not_hold_is_found_at_the_flush_and_named_as_out_of_space(self, copy_mock, remove_mock) -> None:
        self._merge_into_files(copy_mock, remove_mock)

        with patch("python.srv.services.synthetic_full.make_durable", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(SyntheticFullError) as error:
                synthetic_full.run_synthetic_full(self._task())

        self.assertIn("ran out of space", str(error.exception))
        self.assertIn("'Local'", str(error.exception))
        self.assertEqual(self._left_in_the_repository(), [])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_completed_merge_keeps_everything_it_wrote(self, copy_mock, remove_mock) -> None:
        self._merge_into_files(copy_mock, remove_mock)

        result = synthetic_full.run_synthetic_full(self._task())

        remove_mock.assert_not_called()
        task_root = Path(result["backup_root"])
        # The manifest goes to the disk tool on its standard input: the server writes no file of its own
        self.assertEqual(sorted(path.name for path in task_root.iterdir()), ["01-disk.vmdk.abrd", "01-disk.vmdk.abri"])
        self.assertEqual(self.save_metadata.call_args.args[2], "manifest")

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    def test_a_merge_into_a_new_chain_that_fails_leaves_no_folder_behind(self, remove_mock) -> None:
        root = Path(self._root) / "target"
        task_root = root / "job-1" / "vm-1" / "task-new"
        task_root.mkdir(parents=True)

        synthetic_full._discard_partial_merge(REPOSITORIES[REPO_ID], str(task_root), [], task_root, below=root)

        self.assertEqual(list(root.iterdir()), [])
        remove_mock.assert_not_called()

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    def test_a_merge_next_to_an_existing_chain_keeps_its_folder(self, remove_mock) -> None:
        root = Path(self._root) / "target"
        (root / "vm-1" / "task-old").mkdir(parents=True)
        task_root = root / "vm-1" / "task-new"
        task_root.mkdir()

        synthetic_full._discard_partial_merge(REPOSITORIES[REPO_ID], str(task_root), [], task_root, below=root)

        self.assertEqual([path.name for path in (root / "vm-1").iterdir()], ["task-old"])

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_an_object_lock_that_blocks_cleanup_is_reported(self, copy_mock, remove_mock) -> None:
        for point_id in ("p1", "p2", "p3"):
            BACKUPS[point_id]["artifact"]["disks"] = [_disk("task-x", "01-disk.vmdk"), _disk("task-x", "02-disk.vmdk")]
        copy_mock.side_effect = [
            {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3},
            StorageToolError("disk full"),
        ]
        remove_mock.side_effect = StorageToolError("WORM protected")

        with self.assertLogs("python.srv.services.synthetic_full", level="ERROR") as logs:
            with self.assertRaises(SyntheticFullError):
                synthetic_full.run_synthetic_full(self._task())

        self.assertTrue(any("left 1 merged disk(s) behind" in line for line in logs.output))

    @patch("python.srv.services.synthetic_full.remove_disk_tool_backup")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_cancellation_discards_the_disk_it_was_merging_too(self, copy_mock, remove_mock) -> None:
        for point_id in ("p1", "p2", "p3"):
            BACKUPS[point_id]["artifact"]["disks"] = [_disk("task-x", "01-disk.vmdk"), _disk("task-x", "02-disk.vmdk")]
        copy_mock.side_effect = [
            {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3},
            ProcessCancelled("cancellation requested"),
        ]

        with self.assertRaises(TaskStopRequested):
            synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(
            [call.args[2] for call in remove_mock.call_args_list],
            ["01-disk.vmdk", "02-disk.vmdk"],
        )

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_cancellation_is_surfaced_as_a_stop_request(self, copy_mock) -> None:
        copy_mock.side_effect = ProcessCancelled("cancellation requested")

        with self.assertRaises(TaskStopRequested) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("discarded", str(error.exception))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_storage_failure_is_reported_as_a_runtime_error(self, copy_mock) -> None:
        from python.srv.core.storage_tool import StorageToolError

        copy_mock.side_effect = StorageToolError("disk full")

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertNotIsInstance(error.exception, SyntheticFullValidationError)
        self.assertIn("disk full", str(error.exception))

    TOOL_WRITE_FAILURE = (
        "Write error, expected 4194410 bytes, written 4265606425 bytes!\n"
        "Error: failed to save data range at offset 29360128"
    )

    def _size_the_chain(self, largest: int) -> None:
        for point in BACKUPS.values():
            point["size_bytes"] = largest if str(point.get("execution_type")) == "ActiveFull" else 0

    @patch("python.srv.services.synthetic_full._free_bytes_at_start", return_value=31_457_280)
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_too_big_for_the_free_space_says_the_repository_ran_out(
        self, copy_mock, free_mock
    ) -> None:
        from python.srv.core.storage_tool import StorageToolError

        self._size_the_chain(2_071_211_352)
        copy_mock.side_effect = StorageToolError(self.TOOL_WRITE_FAILURE)

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        message = str(error.exception)
        self.assertIn("ran out of space", message)
        self.assertIn("'Local'", message)
        self.assertIn(self._root, message)
        self.assertIn("needs about 1.9 GiB", message)
        self.assertIn("30.0 MiB were free", message)
        self.assertNotIn("4265606425", message)

    @patch("python.srv.services.synthetic_full._free_bytes_at_start", return_value=4_294_967_296)
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_merge_that_had_room_keeps_the_error_the_tool_reported(
        self, copy_mock, free_mock
    ) -> None:
        from python.srv.core.storage_tool import StorageToolError

        self._size_the_chain(2_071_211_352)
        copy_mock.side_effect = StorageToolError(self.TOOL_WRITE_FAILURE)

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("4265606425", str(error.exception))
        self.assertNotIn("ran out of space", str(error.exception))

    @patch("python.srv.services.synthetic_full._free_bytes_at_start", return_value=31_457_280)
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_chain_of_unknown_size_keeps_the_error_the_tool_reported(
        self, copy_mock, free_mock
    ) -> None:
        from python.srv.core.storage_tool import StorageToolError

        self._size_the_chain(0)
        copy_mock.side_effect = StorageToolError("the mover crashed")

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("the mover crashed", str(error.exception))
        self.assertNotIn("ran out of space", str(error.exception))

    @patch("python.srv.services.synthetic_full._free_bytes_at_start", return_value=None)
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_free_space_that_cannot_be_read_leaves_the_error_alone(
        self, copy_mock, free_mock
    ) -> None:
        from python.srv.core.storage_tool import StorageToolError

        copy_mock.side_effect = StorageToolError("disk full")

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("disk full", str(error.exception))

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_filesystem_that_fills_during_the_merge_is_named_with_its_free_space(
        self, copy_mock
    ) -> None:
        copy_mock.side_effect = OSError(errno.ENOSPC, "No space left on device")

        with self.assertRaises(SyntheticFullError) as error:
            synthetic_full.run_synthetic_full(self._task())

        message = str(error.exception)
        self.assertIn("ran out of space", message)
        self.assertIn("'Local'", message)
        self.assertIn(self._root, message)
        self.assertIn("free", message)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_another_oserror_during_the_merge_is_not_called_a_space_problem(
        self, copy_mock
    ) -> None:
        copy_mock.side_effect = OSError(errno.EACCES, "Permission denied")

        with self.assertRaises(OSError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(error.exception.errno, errno.EACCES)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_manifest_is_locked_for_the_same_period_as_the_data(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 30}}},
        }

        synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(copy_mock.call_args.kwargs["retention_days"], 40)
        self.assertEqual(lock_mock.call_args.kwargs["retention_days"], 40)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_data_and_the_manifest_are_held_to_the_chain_date(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 30}}},
        }

        result = synthetic_full.run_synthetic_full(self._task())

        expected = retention_till_text(datetime.fromisoformat(result["immutability_generation"]["expires_at"]))
        self.assertEqual(copy_mock.call_args.kwargs["retention_till"], expected)
        self.assertEqual(lock_mock.call_args.kwargs["retention_till"], expected)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_minimum_scope_keeps_whole_days_for_a_synthetic_full(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 30,
                                                 "retention_scope": "minimum_only"}}},
        }

        synthetic_full.run_synthetic_full(self._task())

        self.assertIsNone(copy_mock.call_args.kwargs["retention_till"])
        self.assertIsNone(lock_mock.call_args.kwargs["retention_till"])
        self.assertEqual(copy_mock.call_args.kwargs["retention_days"], 30)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_synthetic_full_opens_a_block_generation_of_its_own(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 30}}},
        }

        result = synthetic_full.run_synthetic_full(self._task())

        generation = result["immutability_generation"]
        self.assertTrue(generation["starts_new_generation"])
        self.assertEqual(generation["lock_days"], 40)
        self.assertTrue(generation["expires_at"])

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_synthetic_full_lands_on_the_cycle_instant_not_its_own_clock(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 30}}},
        }
        JOBS[JOB_ID]["active_full_schedule"] = {
            "kind": "weekly", "enabled": True, "weekdays": ["wednesday"],
            "time": "02:00", "timezone": "UTC",
        }

        result = synthetic_full.run_synthetic_full(self._task())

        expires = datetime.fromisoformat(result["immutability_generation"]["expires_at"])
        self.assertEqual((expires.hour, expires.minute, expires.second), (2, 0, 0))
        self.assertEqual(expires.microsecond, 0)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_synthetic_full_is_locked_for_the_job_retention_when_that_is_longer(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 5}}},
        }

        synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(copy_mock.call_args.kwargs["retention_days"], 24)
        self.assertEqual(lock_mock.call_args.kwargs["retention_days"], 24)

    @patch("python.srv.services.session_manifests.apply_repository_immutability")
    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_synthetic_full_ignores_the_job_retention_under_minimum_scope(self, copy_mock, lock_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID, "name": "S3", "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "region": "us-east-1",
                                "immutability": {"mode": "governance", "retention_days": 5,
                                                 "retention_scope": "minimum_only"}}},
        }

        synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(copy_mock.call_args.kwargs["retention_days"], 5)
        self.assertEqual(lock_mock.call_args.kwargs["retention_days"], 5)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_an_unreadable_source_manifest_stops_the_merge(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1, "stored_data_size": 1, "merged_from": 3}
        self._manifest_patch.stop()
        with patch("python.srv.services.synthetic_full._source_manifest", return_value={}):
            with self.assertRaises(SyntheticFullError) as error:
                synthetic_full.run_synthetic_full(self._task())
        self._manifest_patch.start()
        self.assertIn("would not be restorable", str(error.exception))

    def test_unsupported_repository_type_is_rejected(self) -> None:
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Export", "type": "nfs", "path": "host:/export"}

        with self.assertRaises(SyntheticFullValidationError) as error:
            synthetic_full.run_synthetic_full(self._task())

        self.assertIn("cannot merge a chain", str(error.exception))


class SyntheticFullCliTests(unittest.TestCase):
    def _parse(self, argv: list[str]):
        from python.cli.parsing.parser_builder import build_parser

        return build_parser().parse_args(argv)

    def test_synthetic_flag_is_accepted(self) -> None:
        args = self._parse(["job", "start", "--name", "Nightly", "--synthetic"])
        self.assertTrue(args.synthetic)
        self.assertFalse(args.full)

    def test_full_and_synthetic_are_mutually_exclusive(self) -> None:
        from python.cli.parsing.parser_builder import build_parser

        with self.assertRaises(SystemExit):
            build_parser().parse_args(["job", "start", "--name", "N", "--full", "--synthetic"])

    def test_validation_failure_gets_its_own_exit_code(self) -> None:
        from python.cli.commands.job_commands import _session_failure_exit_code
        from python.cli.exit_codes import INVALID_STATE, VALIDATION_FAILED

        self.assertEqual(_session_failure_exit_code({"failure_kind": "validation"}), VALIDATION_FAILED)
        self.assertEqual(_session_failure_exit_code({"failure_kind": "runtime"}), INVALID_STATE)
        self.assertEqual(_session_failure_exit_code({}), INVALID_STATE)


class SyntheticFullJobStartTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    def tearDown(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    def test_synthetic_run_resolves_to_a_synthetic_full(self) -> None:
        from python.srv.services.engine import job_start

        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": "/srv/backups"}
        job = {"id": JOB_ID, "repo_id": REPO_ID}

        self.assertEqual(
            job_start.resolve_job_execution(job, vm_id=VM_ID, force_full=False, force_synthetic=True),
            ("SyntheticFull", "ForceSynthetic"),
        )

    def _seed_chain(self, *, incrementals: int, vm_ids: tuple[str, ...] = (VM_ID,)) -> None:
        from python.srv.services.engine import point_records

        for vm in vm_ids:
            points = [("ActiveFull", "2026-01-01T00:00:00+00:00")] + [
                ("Incremental", f"2026-01-0{index + 2}T00:00:00+00:00") for index in range(incrementals)
            ]
            for index, (execution_type, created_at) in enumerate(points):
                point_id = f"seed-{vm}-{index}"
                BACKUPS[point_id] = point_records.normalize_backup_point(
                    {
                        "id": point_id,
                        "job_id": JOB_ID,
                        "vm_id": vm,
                        "vm_name": f"web-{vm}",
                        "repository_id": REPO_ID,
                        "status": "available",
                        "execution_type": execution_type,
                        "created_at": created_at,
                        "artifact": {"disks": [_disk(point_id)]},
                    }
                )

    def _job(self, *vm_ids: str) -> None:
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": "/srv/backups"}
        ids = list(vm_ids or (VM_ID,))
        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID,
                        "vm_ids": ids, "vm_names": [f"web-{vm}" for vm in ids]}

    def test_a_manual_synthetic_run_is_refused_on_a_chain_with_no_incrementals(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import job_start

        self._job()
        self._seed_chain(incrementals=0)

        with self.assertRaises(ApiError) as error:
            job_start.start_job_record(JOB_ID, force_synthetic=True)

        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(error.exception.code, "chain_cannot_be_merged")
        self.assertIn("no incrementals", error.exception.message)
        self.assertEqual(TASKS, {})

    def test_a_manual_synthetic_run_is_refused_when_there_is_no_chain_at_all(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import job_start

        self._job()

        with self.assertRaises(ApiError) as error:
            job_start.start_job_record(JOB_ID, force_synthetic=True)

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("run a full backup first", error.exception.message)
        self.assertEqual(TASKS, {})

    def test_a_manual_synthetic_run_is_accepted_once_an_increment_exists(self) -> None:
        from python.srv.services.engine import job_start

        self._job()
        self._seed_chain(incrementals=1)

        items = job_start.start_job_record(JOB_ID, force_synthetic=True)["items"]

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["resolved_backup_type"], "SyntheticFull")
        self.assertEqual(items[0]["resolved_backup_reason"], "ForceSynthetic")

    def test_one_vm_without_increments_refuses_the_whole_request(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import job_start

        self._job(VM_ID, "vm-2")
        self._seed_chain(incrementals=1, vm_ids=(VM_ID,))
        self._seed_chain(incrementals=0, vm_ids=("vm-2",))

        with self.assertRaises(ApiError) as error:
            job_start.start_job_record(JOB_ID, force_synthetic=True)

        self.assertEqual(error.exception.details.get("vm_id"), "vm-2")
        self.assertEqual(TASKS, {})

    def test_a_target_repository_needs_the_synthetic_flag(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import job_start

        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": "/srv/backups"}
        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID,
                        "vm_ids": [VM_ID], "vm_names": ["web01"]}

        with self.assertRaises(ApiError) as error:
            job_start.start_job_record(JOB_ID, target_repository_id=REPO_ID)
        self.assertIn("only used by a synthetic full", error.exception.message)

    def test_synthetic_run_is_refused_on_a_repository_that_cannot_merge(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import job_start

        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Export", "type": "nfs", "path": "host:/export"}
        job = {"id": JOB_ID, "repo_id": REPO_ID, "repo_name": "Export"}

        with self.assertRaises(ApiError) as error:
            job_start.resolve_job_execution(job, vm_id=VM_ID, force_full=False, force_synthetic=True)
        self.assertIn("cannot merge a backup chain", error.exception.message)


class FullBackupParentTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    def tearDown(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    @staticmethod
    def _stamp(task_id: str) -> str:
        days_ago = 5 - int(task_id[-1])
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()

    def _register(self, execution_type: str, task_id: str) -> dict[str, object]:
        from python.srv.services.backup_catalog import (
            register_backup_from_completed_task,
        )

        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID,
                        "repo_name": "Local", "vm_ids": [VM_ID], "vm_names": ["web01"]}
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": "/srv/backups"}
        task = {
            "id": task_id,
            "job_id": JOB_ID,
            "task_type": "backup",
            "status": "completed",
            "resource_type": "virtual_machine",
            "resource_external_id": VM_ID,
            "updated_at": self._stamp(task_id),
            "parameters": {"repository_id": REPO_ID},
            "result": {
                "resolved_backup_type": execution_type,
                "repository_id": REPO_ID,
                "repository_type": "local",
                "finished_at": self._stamp(task_id),
                "disks": [{"index": 1, "abr_path": f"/srv/backups/web01/{task_id}",
                           "abr_backup_name": "01-disk.vmdk"}],
                "manifest_path": f"/srv/backups/web01/{task_id}/manifest.json",
            },
        }
        return register_backup_from_completed_task(task) or {}

    def test_a_full_backup_never_records_a_parent(self) -> None:
        self._register("ActiveFull", "task-1")
        self._register("Incremental", "task-2")
        synthetic = self._register("SyntheticFull", "task-3")
        second_full = self._register("ActiveFull", "task-4")

        self.assertIsNone(synthetic.get("parent_point_id"))
        self.assertIsNone(second_full.get("parent_point_id"))

    def test_a_completed_backup_session_names_the_restore_point_it_created(self) -> None:
        from concurrent.futures import Future

        from python.srv.core.task_pool import TaskProcessPool

        task = {"id": "task-1", "task_type": "backup", "status": "queued", "result": {}, "logs": []}
        TASKS["task-1"] = task
        self.addCleanup(TASKS.pop, "task-1", None)
        outcome = {
            "task_id": "task-1",
            "status": "completed",
            "result": {"operation": "backup"},
            "updated_at": "2026-09-14T00:00:00+00:00",
        }
        pool = TaskProcessPool(worker_count=1)

        future: Future = Future()
        future.set_result(outcome)
        pool._futures[future] = ("task-1", "backup", None)

        with patch(
            "python.srv.core.task_pool.register_backup_from_completed_task",
            return_value={"id": "point-9", "chain_id": "chain-9"},
        ):
            pool._complete_task(future)

        self.assertEqual(TASKS["task-1"]["result"]["restore_point_id"], "point-9")
        self.assertEqual(TASKS["task-1"]["result"]["backup_id"], "chain-9")

    def test_the_session_passes_the_created_restore_point_through(self) -> None:
        task = {
            "id": "task-1",
            "task_type": "backup",
            "status": "completed",
            "result": {"restore_point_id": "point-9", "backup_id": "chain-9"},
        }

        dto = session_records.session_to_dto(task)

        self.assertEqual(dto["restore_point_id"], "point-9")
        self.assertEqual(dto["backup_id"], "chain-9")

    def test_a_synthetic_full_session_reports_what_it_merged(self) -> None:
        REPOSITORIES["repo-src"] = {"id": "repo-src", "name": "Nightly", "type": "local"}
        REPOSITORIES["repo-dst"] = {"id": "repo-dst", "name": "Archive", "type": "s3"}
        self.addCleanup(REPOSITORIES.pop, "repo-src", None)
        self.addCleanup(REPOSITORIES.pop, "repo-dst", None)
        task = {
            "id": "task-1",
            "task_type": "backup",
            "status": "completed",
            "result": {
                "synthetic_full": True,
                "resolved_backup_type": "SyntheticFull",
                "merged_from": 3,
                "merged_restore_point_ids": ["p1", "p2", "p3"],
                "source_repository_id": "repo-src",
                "repository_id": "repo-dst",
                "disk_count": 2,
                "logical_bytes": 2048,
                "transferred_bytes": 512,
            },
        }

        report = session_records.session_to_dto(task)["synthetic_full"]

        self.assertEqual(report["merged_from"], 3)
        self.assertEqual(report["merged_restore_point_ids"], ["p1", "p2", "p3"])
        self.assertEqual(report["source_repository_name"], "Nightly")
        self.assertEqual(report["target_repository_name"], "Archive")
        self.assertEqual(report["disk_count"], 2)
        self.assertEqual(report["stored_bytes"], 512)

    def test_a_merge_inside_one_repository_reports_it_as_both_source_and_target(self) -> None:
        previous = REPOSITORIES.get("repo-1")
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Nightly", "type": "local"}
        self.addCleanup(lambda: REPOSITORIES.__setitem__("repo-1", previous) if previous else REPOSITORIES.pop("repo-1", None))
        task = {
            "id": "task-1",
            "task_type": "backup",
            "status": "completed",
            "result": {
                "synthetic_full": True,
                "merged_from": 2,
                "repository_id": "repo-1",
                "source_repository_id": "",
            },
        }

        report = session_records.session_to_dto(task)["synthetic_full"]

        self.assertEqual(report["source_repository_id"], "repo-1")
        self.assertEqual(report["target_repository_id"], "repo-1")

    def test_an_ordinary_backup_session_carries_no_synthetic_report(self) -> None:
        task = {
            "id": "task-1",
            "task_type": "backup",
            "status": "completed",
            "result": {"resolved_backup_type": "ActiveFull"},
        }

        self.assertNotIn("synthetic_full", session_records.session_to_dto(task))

    def test_a_synthetic_full_registers_as_a_full_and_opens_its_own_segment(self) -> None:
        first = self._register("ActiveFull", "task-1")
        self._register("Incremental", "task-2")
        synthetic = self._register("SyntheticFull", "task-3")

        self.assertTrue(synthetic.get("full_backup"))
        self.assertEqual(synthetic.get("segment_id"), synthetic.get("id"))
        self.assertNotEqual(synthetic.get("segment_id"), first.get("segment_id"))

    def test_an_incremental_still_records_its_parent(self) -> None:
        first = self._register("ActiveFull", "task-1")
        incremental = self._register("Incremental", "task-2")

        self.assertEqual(incremental.get("parent_point_id"), first.get("id"))


if __name__ == "__main__":
    unittest.main()


class SyntheticFullChangeIdTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
        self._root = tempfile.mkdtemp(prefix="abr-synthetic-cbt-")
        self.addCleanup(shutil.rmtree, self._root, ignore_errors=True)
        self._manifest_patch = patch(
            "python.srv.services.synthetic_full._source_manifest",
            return_value={"format_version": 1, "vm_config": {"firmware": "efi"}},
        )
        self._manifest_patch.start()
        self.addCleanup(self._manifest_patch.stop)
        self._tool_patch = patch("python.srv.services.session_manifests.save_metadata")
        self.save_metadata = self._tool_patch.start()
        self.addCleanup(self._tool_patch.stop)
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": self._root}
        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID, "retention_days": 14}

    def tearDown(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()

    def _task(self) -> dict[str, object]:
        return {
            "id": "task-new",
            "job_id": JOB_ID,
            "task_type": "backup",
            "resource_type": "virtual_machine",
            "resource_external_id": VM_ID,
            "status": "queued",
            "parameters": {"repository_id": REPO_ID, "synthetic_full": True,
                           "resolved_backup_type": "SyntheticFull"},
        }

    def _load(self, chain: list[dict[str, object]]) -> None:
        for point in chain:
            BACKUPS[str(point["id"])] = point

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_proxmox_ve_or_hyper_v_synthetic_full_starts_its_chain_under_the_job_and_vm(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        for kind, disks in (
            ("proxmox-ve", lambda task: [_pve(task, "scsi0", "full" if task == "task-a" else "incremental")]),
            ("hyper-v", lambda task: [_disk(task)]),
        ):
            with self.subTest(kind=kind):
                JOBS[JOB_ID]["storage_layout"] = "by_name"
                self._load([
                    _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", disks("task-a")),
                    _point("p2", "Incremental", "2026-01-02T00:00:00Z", disks("task-b")),
                ])
                task = {**self._task(), "hypervisor_kind": kind}

                result = synthetic_full.run_synthetic_full(task)

                self.assertEqual(result["storage_layout"], "by_id")
                self.assertEqual(Path(result["backup_root"]).parent, Path(self._root).resolve() / JOB_ID / VM_ID)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_backup_copy_synthetic_full_of_a_proxmox_ve_chain_stays_under_the_copy_job_and_vm(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        JOBS[JOB_ID].update({"job_type": "backup-copy", "storage_layout": "by_id"})
        self._load([
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_pve("task-a", "scsi0", "full")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_pve("task-b", "scsi0", "incremental")]),
        ])
        task = {**self._task(), "hypervisor_kind": "proxmox-ve"}

        result = synthetic_full.run_synthetic_full(task)

        self.assertEqual(result["storage_layout"], "by_id")
        self.assertEqual(Path(result["backup_root"]).parent, Path(self._root).resolve() / JOB_ID / VM_ID)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_vsphere_synthetic_full_still_starts_its_chain_under_the_job_and_vm(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        self._load([
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_disk("task-a")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_disk("task-b")]),
        ])
        task = {**self._task(), "hypervisor_kind": "vcenter"}

        result = synthetic_full.run_synthetic_full(task)

        self.assertEqual(result["storage_layout"], "by_id")
        self.assertEqual(Path(result["backup_root"]).parent, Path(self._root).resolve() / JOB_ID / VM_ID)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_the_merge_carries_the_newest_change_id(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        self._load([
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_disk("task-a", change_id="cid/1")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_disk("task-b", change_id="cid/2")]),
            _point("p3", "Incremental", "2026-01-03T00:00:00Z", [_disk("task-c", change_id="cid/3")]),
        ])

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(result["disks"][0]["change_id"], "cid/3")
        self.assertEqual(result["disks"][0]["previous_change_id"], "")

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_each_disk_carries_its_own_newest_change_id(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        self._load([
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [
                _disk("task-a", name="01-disk.vmdk", disk_key="2000", change_id="a/1"),
                _disk("task-a", name="02-disk.vmdk", disk_key="2001", change_id="b/1"),
            ]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [
                _disk("task-b", name="01-disk.vmdk", disk_key="2000", change_id="a/2"),
                _disk("task-b", name="02-disk.vmdk", disk_key="2001", change_id="b/2"),
            ]),
        ])

        result = synthetic_full.run_synthetic_full(self._task())

        carried = {disk["abr_backup_name"]: disk["change_id"] for disk in result["disks"]}
        self.assertEqual(carried, {"01-disk.vmdk": "a/2", "02-disk.vmdk": "b/2"})

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_disk_added_within_the_chain_is_merged_from_its_own_full_in_the_newest_order(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        self._load(_added_disk_chain())

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual([disk["drive"] for disk in result["disks"]], ["scsi0", "scsi1", "scsi2"])
        layers = [call.kwargs["source_names"] for call in copy_mock.call_args_list]
        self.assertEqual(
            layers,
            [
                ["task-a/scsi0", "task-b/scsi0", "task-c/scsi0"],
                ["task-a/scsi1", "task-b/scsi1", "task-c/scsi1"],
                ["task-b/scsi2", "task-c/scsi2"],
            ],
        )
        self.assertEqual({disk["drive"]: disk["change_id"] for disk in result["disks"]},
                         {"scsi0": "scsi0/task-c", "scsi1": "scsi1/task-c", "scsi2": "scsi2/task-c"})

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_disk_removed_within_the_chain_is_not_in_the_synthetic_full(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 3}
        self._load(_removed_disk_chain())

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual([disk["drive"] for disk in result["disks"]], ["scsi0", "scsi1"])
        self.assertEqual(copy_mock.call_count, 2)

    @patch("python.srv.services.synthetic_full.copy_disk_tool_chain")
    def test_a_chain_whose_newest_point_has_no_change_id_carries_none(self, copy_mock) -> None:
        copy_mock.return_value = {"raw_data_size": 1024, "stored_data_size": 512, "merged_from": 2}
        self._load([
            _point("p1", "ActiveFull", "2026-01-01T00:00:00Z", [_disk("task-a", change_id="cid/1")]),
            _point("p2", "Incremental", "2026-01-02T00:00:00Z", [_disk("task-b")]),
        ])

        result = synthetic_full.run_synthetic_full(self._task())

        self.assertEqual(result["disks"][0]["change_id"], "")
