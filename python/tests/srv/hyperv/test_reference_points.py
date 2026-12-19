# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, TASKS
from python.srv.services import backup_catalog

CATALOGS = (BACKUPS, HYPERVISORS, TASKS)


def _point(point_id: str, reference: str, *, job: str = "job-1", vm: str = "vm-1", **extra) -> dict:
    return {
        "id": point_id,
        "job_id": job,
        "vm_id": vm,
        "vm_name": "web",
        "inventory_id": "inv-1",
        "hypervisor_kind": "hyper-v",
        "details": {"platform": {"reference_point_id": reference}},
        **extra,
    }


class _Node:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.removed: list[tuple[str, str]] = []
        self.calls = 0

    def remove_reference_points(self, vm_id, reference_point_ids):
        self.calls += 1
        if self.error:
            raise self.error
        self.removed.extend((vm_id, reference) for reference in reference_point_ids)
        return {reference: True for reference in reference_point_ids}


class _Catalogs(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in CATALOGS:
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])

    def add(self, *points: dict) -> None:
        for point in points:
            BACKUPS[point["id"]] = point


class SupersededTests(_Catalogs):
    def test_the_reference_points_of_the_jobs_earlier_backups_of_the_vm_are_superseded(self) -> None:
        self.add(_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p2b", "rp-2"))

        self.assertEqual(backup_catalog.superseded_reference_points(_point("p3", "rp-3")), ["rp-1", "rp-2"])

    def test_those_of_other_jobs_vms_copies_and_removed_ones_are_not(self) -> None:
        self.add(
            _point("other-job", "rp-a", job="job-2"),
            _point("other-vm", "rp-b", vm="vm-2"),
            _point("copy", "rp-c", copy_source={"point_id": "p1"}),
            _point("gone", "rp-d", reference_point_retired=True),
            _point("same", "rp-3"),
        )

        self.assertEqual(backup_catalog.superseded_reference_points(_point("p3", "rp-3")), [])

    def test_a_point_without_a_reference_point_supersedes_nothing(self) -> None:
        self.add(_point("p1", "rp-1"))

        self.assertEqual(backup_catalog.superseded_reference_points(_point("p2", "")), [])


class RetireTests(_Catalogs):
    TASK = {
        "id": "task-3",
        "result": {
            "operation": "backup",
            "hypervisor_kind": "hyper-v",
            "backup_reference": {"vm_id": "vm-1", "id": "rp-3"},
        },
    }

    def _retire(self, node: _Node, point: dict, task: dict | None = None) -> dict:
        task = {**(task or self.TASK), "result": dict((task or self.TASK)["result"])}
        TASKS[task["id"]] = dict(task)
        HYPERVISORS["inv-1"] = {"id": "inv-1", "kind": "hyper-v"}
        with patch("python.srv.plugins.build_hypervisor_plugin", return_value=contextlib.nullcontext(node)):
            backup_catalog._retire_reference_points(task, point)
        return task

    def test_after_registration_the_earlier_points_go_and_are_marked(self) -> None:
        self.add(_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p3", "rp-3"))
        node = _Node()

        task = self._retire(node, BACKUPS["p3"])

        self.assertEqual(node.removed, [("vm-1", "rp-1"), ("vm-1", "rp-2")])
        self.assertEqual(node.calls, 1)
        self.assertTrue(BACKUPS["p1"].get("reference_point_retired") and BACKUPS["p2"].get("reference_point_retired"))
        self.assertFalse(BACKUPS["p3"].get("reference_point_retired"))
        self.assertNotIn("backup_reference", task["result"])
        self.assertNotIn("backup_reference", TASKS["task-3"]["result"])

    def test_a_second_pass_removes_nothing_more(self) -> None:
        self.add(_point("p1", "rp-1"), _point("p2", "rp-2"))
        self._retire(_Node(), BACKUPS["p2"])
        node = _Node()

        self._retire(node, BACKUPS["p2"])

        self.assertEqual(node.removed, [])

    def test_a_point_that_cannot_be_removed_is_a_warning_and_stays_for_the_next_backup(self) -> None:
        self.add(_point("p1", "rp-1"), _point("p2", "rp-2"))

        with self.assertLogs(backup_catalog.logger, level="WARNING"):
            task = self._retire(_Node(RuntimeError("WinRM refused")), BACKUPS["p2"])

        self.assertEqual(task["warnings"][0]["code"], "reference_point_left")
        self.assertIn("rp-1", task["warnings"][0]["message"])
        self.assertFalse(BACKUPS["p1"].get("reference_point_retired"))

    def test_other_sessions_touch_no_reference_point(self) -> None:
        self.add(_point("p1", "rp-1"), _point("p2", "rp-2"))
        node = _Node()

        synthetic = {"id": "task-4", "result": {"operation": "synthetic_full", "hypervisor_kind": "hyper-v"}}

        self._retire(node, BACKUPS["p2"], synthetic)

        self.assertEqual(node.removed, [])


class StrandedTests(_Catalogs):
    def _task(self, task_id: str, status: str = "failed", vm: str = "vm-1") -> None:
        TASKS[task_id] = {
            "id": task_id,
            "status": status,
            "hypervisor_id": "inv-1",
            "result": {"backup_reference": {"vm_id": vm, "id": f"rp-{task_id}"}},
        }

    def test_a_reference_point_of_an_ended_session_without_a_restore_point_is_stranded(self) -> None:
        self._task("t1")
        self._task("t2", status="running")
        self._task("t3", vm="vm-2")

        stranded = backup_catalog.stranded_backup_references("inv-1", "VM-1", exclude_task_id="t9")

        self.assertEqual(stranded, [("t1", "rp-t1")])

    def test_one_whose_restore_point_was_registered_is_only_let_go(self) -> None:
        self._task("t1")
        BACKUPS["p1"] = {"id": "p1", "artifact": {"manifest_path": "/repo/web/t1/manifest.json"}}

        self.assertEqual(backup_catalog.stranded_backup_references("inv-1", "vm-1"), [])
        self.assertNotIn("backup_reference", TASKS["t1"]["result"])


if __name__ == "__main__":
    unittest.main()
