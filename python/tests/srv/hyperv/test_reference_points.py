# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, TASKS
from python.srv.plugins.hyperv import (
    HyperVError,
    HyperVNode,
    HyperVUnreachableError,
    HyperVVmGoneError,
    HyperVVmNotFoundError,
    hyperv,
)
from python.srv.services import backup_catalog, catalog_events, reference_points

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, TASKS)


def _point(point_id: str, reference: str, *, job: str = "job-1", vm: str = "vm-1", created: str = "", **extra) -> dict:
    return {
        "id": point_id,
        "job_id": job,
        "vm_id": vm,
        "vm_name": "web",
        "inventory_id": "inv-1",
        "hypervisor_kind": "hyper-v",
        "created_at": created or f"2026-12-19T10:00:0{point_id[-1]}+00:00",
        "details": {"platform": {"reference_point_id": reference}},
        **extra,
    }


class _Node:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.gone: set[str] = set()
        self.calls: list[tuple[str, list[str]]] = []

    def remove_reference_points(self, vm_id, reference_point_ids):
        self.calls.append((vm_id, list(reference_point_ids)))
        if self.error:
            raise self.error
        return {reference: reference not in self.gone for reference in reference_point_ids}


class _Catalogs(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in CATALOGS:
            catalog.clear()
        reference_points._MEMORY.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        self.addCleanup(reference_points._MEMORY.clear)
        HYPERVISORS["inv-1"] = {"id": "inv-1", "kind": "hyper-v"}
        JOBS["job-1"] = {"id": "job-1", "vm_ids": ["vm-1"]}
        self.node = _Node()
        def connect(_hypervisor):
            return contextlib.nullcontext(self.node)

        self.enterContext(patch("python.srv.plugins.build_hypervisor_plugin", side_effect=connect))

    def backed_up(self, *points: dict) -> None:
        """Points as registered backups leave them: in the catalog, with their reference points recorded."""
        for point in points:
            BACKUPS[point["id"]] = point
            reference_points.record_point(point)

    def left(self) -> list[str]:
        return sorted(document["reference_point_id"] for document in reference_points.recorded())


class WhatIsNeededTests(_Catalogs):
    def test_a_job_needs_only_the_newest_reference_point_of_each_vm(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p3", "rp-3"))

        stale = reference_points.unneeded()

        self.assertEqual([document["reference_point_id"] for document in stale[("inv-1", "vm-1")]], ["rp-1", "rp-2"])

    def test_a_deleted_job_needs_none(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        del JOBS["job-1"]

        self.assertEqual(list(reference_points.unneeded()), [("inv-1", "vm-1")])

    def test_a_vm_taken_out_of_the_job_needs_none(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        JOBS["job-1"] = {"id": "job-1", "vm_ids": ["vm-2"]}

        self.assertEqual(list(reference_points.unneeded()), [("inv-1", "vm-1")])

    def test_a_newest_point_whose_chain_was_deleted_is_not_needed(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        del BACKUPS["p1"]

        self.assertEqual(list(reference_points.unneeded()), [("inv-1", "vm-1")])

    def test_copies_and_other_platforms_are_not_recorded(self) -> None:
        copy = _point("p1", "rp-1", copy_source={"point_id": "p0"})
        vsphere = {**_point("p2", "rp-2"), "hypervisor_kind": "vcenter"}

        self.backed_up(copy, vsphere)

        self.assertEqual(self.left(), [])


class SweepTests(_Catalogs):
    def test_the_unneeded_reference_points_of_a_vm_go_in_one_call_and_are_forgotten(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p3", "rp-3"))

        report = reference_points.sweep()

        self.assertEqual(self.node.calls, [("vm-1", ["rp-1", "rp-2"])])
        self.assertEqual(report["removed"], [("vm-1", "rp-1"), ("vm-1", "rp-2")])
        self.assertEqual(self.left(), ["rp-3"])

    def test_a_vm_that_cannot_be_reached_keeps_its_records_for_the_next_sweep(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"))
        self.node.error = RuntimeError("WinRM refused")

        with self.assertLogs(reference_points.logger, level="WARNING"):
            report = reference_points.sweep()

        self.assertEqual(report["failures"][0]["references"], ["rp-1"])
        self.assertEqual(self.left(), ["rp-1", "rp-2"])

    def test_the_records_of_a_vm_no_node_has_any_more_are_forgotten(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"))
        del JOBS["job-1"]
        self.node.error = HyperVVmGoneError("Virtual machine vm-1 is not on any node of hv.example (node-a, node-b)")

        with self.assertNoLogs(reference_points.logger, level="WARNING"):
            report = reference_points.sweep()

        self.assertEqual((self.left(), report["failures"]), ([], []))
        self.assertEqual(report["forgotten"], [("vm-1", "rp-1"), ("vm-1", "rp-2")])

    def test_a_vm_not_found_while_a_node_did_not_answer_keeps_its_records(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        del JOBS["job-1"]
        self.node.error = HyperVVmNotFoundError("Virtual machine vm-1 is not on any node of hv.example (node-a)")

        with self.assertLogs(reference_points.logger, level="WARNING"):
            report = reference_points.sweep()

        self.assertEqual((self.left(), len(report["failures"])), (["rp-1"], 1))

    def test_the_records_of_a_removed_inventory_are_forgotten(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        del JOBS["job-1"], HYPERVISORS["inv-1"]

        reference_points.sweep()

        self.assertEqual((self.node.calls, self.left()), ([], []))

    def test_a_sweep_can_keep_to_one_vm(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"))
        self.backed_up(_point("q1", "rq-1", vm="vm-2"), _point("q2", "rq-2", vm="vm-2"))
        JOBS["job-1"] = {"id": "job-1", "vm_ids": ["vm-1", "vm-2"]}

        reference_points.sweep("inv-1", "VM-1")

        self.assertEqual(self.node.calls, [("vm-1", ["rp-1"])])


class LocateVmTests(unittest.TestCase):
    VM = "8c017902-be34-4036-90fc-dbbc60ac036c"

    def _node(self, unreachable: set[str] = frozenset(), refusing: set[str] = frozenset(), cluster=("NODE-A", "NODE-B")) -> HyperVNode:
        node = HyperVNode("hv.example.test", "user", "secret")
        node._nodes = ["NODE-A", "NODE-B"]

        def run(name, _args, target, **_kwargs):
            if target in unreachable:
                raise HyperVUnreachableError(target, [5985])
            if name == "vm_absent.ps1":
                if target in refusing:
                    raise HyperVError("The Virtual Machine Management service on the host is not running")
                return [{"absent": True, "computer": target, "cluster_nodes": list(cluster)}]
            return []

        node._run_script = run
        return node

    def test_a_vm_every_node_says_it_does_not_have_is_gone(self) -> None:
        with self.assertRaises(HyperVVmGoneError) as refused:
            self._node().locate_vm(self.VM)

        self.assertIn("is not on any node of hv.example.test (node-a, node-b)", str(refused.exception))

    def test_a_vm_looked_for_while_a_node_did_not_answer_is_only_not_found(self) -> None:
        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaises(HyperVVmNotFoundError) as refused:
            self._node(unreachable={"NODE-B"}).locate_vm(self.VM)

        self.assertNotIsInstance(refused.exception, HyperVVmGoneError)

    def test_a_node_that_cannot_say_whether_it_has_the_vm_keeps_it_only_not_found(self) -> None:
        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaises(HyperVVmNotFoundError) as refused:
            self._node(refusing={"NODE-B"}).locate_vm(self.VM)

        self.assertNotIsInstance(refused.exception, HyperVVmGoneError)

    def test_a_cluster_node_that_was_not_asked_keeps_it_only_not_found(self) -> None:
        with self.assertRaises(HyperVVmNotFoundError) as refused:
            self._node(cluster=("NODE-A", "NODE-B", "NODE-C")).locate_vm(self.VM)

        self.assertNotIsInstance(refused.exception, HyperVVmGoneError)


class SeedTests(_Catalogs):
    def test_earlier_versions_reference_points_are_taken_from_the_restore_points_once(self) -> None:
        for point in (_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p3", "")):
            BACKUPS[point["id"]] = point

        self.assertEqual(reference_points.seed_from_catalog(), 2)
        self.assertEqual(reference_points.seed_from_catalog(), 0)
        self.assertEqual(self.left(), ["rp-1", "rp-2"])


class RegistrationTests(_Catalogs):
    TASK = {"id": "task-3", "result": {"operation": "backup", "hypervisor_kind": "hyper-v"}}

    def _register(self, point: dict, result: dict | None = None) -> dict:
        task = {"id": "task-3", "result": dict(result or self.TASK["result"])}
        TASKS["task-3"] = {**task, "result": {**task["result"], "backup_reference": {"vm_id": "vm-1", "id": "rp-x"}}}
        BACKUPS[point["id"]] = point
        reference_points.install()
        self.addCleanup(catalog_events.remove_handlers)
        catalog_events.point_registered(task, point)
        return task

    def test_a_new_point_is_recorded_and_the_earlier_ones_of_its_vm_go(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"))

        task = self._register(_point("p3", "rp-3"))

        self.assertEqual(self.node.calls, [("vm-1", ["rp-1", "rp-2"])])
        self.assertEqual(self.left(), ["rp-3"])
        self.assertNotIn("backup_reference", TASKS["task-3"]["result"])
        self.assertIn("rp-1, rp-2", task["logs"][-1]["message"])

    def test_a_reference_point_that_cannot_be_removed_is_a_warning_of_the_session(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        self.node.error = RuntimeError("WinRM refused")

        with self.assertLogs(reference_points.logger, level="WARNING"):
            task = self._register(_point("p2", "rp-2"))

        self.assertEqual(task["warnings"][0]["code"], "reference_point_left")
        self.assertIn("rp-1", task["warnings"][0]["message"])

    def test_other_sessions_record_and_remove_nothing(self) -> None:
        self.backed_up(_point("p1", "rp-1"))

        self._register(_point("p2", "rp-2"), {"operation": "synthetic_full", "hypervisor_kind": "hyper-v"})

        self.assertEqual((self.node.calls, self.left()), ([], ["rp-1"]))


class ImportedCatalogTests(_Catalogs):
    def setUp(self) -> None:
        super().setUp()
        reference_points.seed_from_catalog()

    def _imported(self, *points: dict, records: dict | None = None) -> None:
        catalog = {"backups": {point["id"]: point for point in points}}
        if records is not None:
            catalog["reference_points"] = records
        BACKUPS.update(catalog["backups"])
        reference_points.points_restored(catalog)

    def test_the_first_backup_after_an_import_removes_the_reference_point_from_before_the_export(self) -> None:
        self._imported(_point("p1", "rp-1"))
        point = _point("p2", "rp-2")
        BACKUPS["p2"] = point
        task = {"id": "t", "result": {"operation": "backup", "hypervisor_kind": "hyper-v"}, "warnings": [], "logs": []}

        reference_points.point_registered(task, point)

        self.assertEqual(self.node.calls, [("vm-1", ["rp-1"])])
        self.assertEqual(self.left(), ["rp-2"])

    def test_the_newest_reference_point_of_a_job_is_kept_for_the_next_incremental(self) -> None:
        self._imported(_point("p1", "rp-1"), _point("p2", "rp-2"))

        reference_points.sweep()

        self.assertEqual((self.node.calls, self.left()), ([("vm-1", ["rp-1"])], ["rp-2"]))

    def test_an_export_carries_the_records_whose_restore_points_are_gone(self) -> None:
        self.backed_up(_point("p1", "rp-1"), _point("p2", "rp-2"))
        del BACKUPS["p1"]
        exported: dict = {}
        reference_points.add_to_export(exported)
        self.assertEqual(len(exported["reference_points"]), 2)
        reference_points._MEMORY.clear()

        self._imported(BACKUPS["p2"], records=exported["reference_points"])

        again: dict = {}
        reference_points.add_to_export(again)
        self.assertEqual(again, exported)

    def test_an_export_holds_nothing_that_json_cannot_write(self) -> None:
        self.backed_up(_point("p1", "rp-1"))
        for document in reference_points._MEMORY.values():
            document.update(updated_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc))
        exported: dict = {}

        reference_points.add_to_export(exported)

        self.assertEqual(json.loads(json.dumps(exported)), exported)

    def test_a_reference_point_that_a_newer_synthetic_full_also_names_is_kept(self) -> None:
        self._imported(_point("p1", "rp-1", created="2026-12-19T12:00:00+00:00"), _point("p2", "rp-1"))
        reference_points.record("inv-1", "vm-1", "job-1", "rp-1", "p2", "2026-12-19T10:00:00+00:00")

        for label, change, needed in (
            ("the merged incremental is deleted", lambda: BACKUPS.pop("p2"), True),
            ("the synthetic full is a copy", lambda: BACKUPS["p1"].update(copy_source={"point_id": "p2"}), False),
        ):
            with self.subTest(label):
                change()
                self.assertEqual(reference_points.unneeded() == {}, needed)

    def test_records_imported_while_a_sweep_starts_are_not_taken_for_those_of_a_missing_job(self) -> None:
        job = JOBS.pop("job-1")
        read = reference_points.recorded

        def import_then_read() -> list[dict]:
            JOBS["job-1"] = job
            self._imported(_point("p1", "rp-1"))
            return read()

        with patch.object(reference_points, "recorded", import_then_read):
            self.assertEqual(reference_points.unneeded(), {})
        self.assertEqual(self.left(), ["rp-1"])

    def test_points_imported_from_another_server_are_not_recorded(self) -> None:
        self._imported(_point("p1", "rp-1", recovered={"by": "import"}), _point("p2", "rp-2", recovered={"by": "rebuild"}))

        self.assertEqual(self.left(), ["rp-2"])

    def test_one_already_gone_is_forgotten_and_not_named_as_removed(self) -> None:
        self._imported(_point("p1", "rp-1"), _point("p2", "rp-2"), _point("p3", "rp-3"))
        self.node.gone = {"rp-1"}

        report = reference_points.sweep()

        self.assertEqual((report["removed"], report["forgotten"]), ([("vm-1", "rp-2")], [("vm-1", "rp-1")]))
        self.assertEqual(self.left(), ["rp-3"])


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


class RequestTests(unittest.TestCase):
    def test_only_a_hyperv_inventory_is_swept(self) -> None:
        HYPERVISORS["inv-v"] = {"id": "inv-v", "kind": "vcenter"}
        self.addCleanup(HYPERVISORS.pop, "inv-v", None)

        with patch.object(reference_points.threading, "Thread") as thread:
            reference_points.request_sweep("inv-v")

        thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
